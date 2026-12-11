"""Tests for Reup Drive status/manual upload, Recreate-from-scratch for completed jobs,
safe local PC cleanup (keeping Drive & anti-dup locks), and full Delete + Drive Trash.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(SRC_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import app_ui
import gdrive_uploader
import reup_pipeline
import reup_settings
import reup_studio
import vault_manager
import video_lifecycle_store


def _setup_env(monkeypatch, tmp_path: Path):
    work_root = tmp_path / "reup_work"
    work_root.mkdir(parents=True, exist_ok=True)
    output_dir = tmp_path / "output"
    final_dir = output_dir / "final"
    final_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(reup_studio.job_store, "DEFAULT_REUP_WORK_DIR", work_root)
    monkeypatch.setattr(reup_settings, "DEFAULT_REUP_SETTINGS_PATH", tmp_path / "reup_settings.json")
    monkeypatch.setattr(reup_settings, "DEFAULT_PROFILE_SETTINGS_PATH", tmp_path / "reup_profile_settings.json")
    monkeypatch.setattr(reup_pipeline, "FINAL_DIR", final_dir)
    monkeypatch.setattr(app_ui, "FINAL_DIR", str(final_dir))
    monkeypatch.setattr(app_ui, "OUTPUT_DIR", str(output_dir))
    monkeypatch.setattr(
        video_lifecycle_store,
        "DEFAULT_REGISTRY_PATH",
        output_dir / "video_lifecycle_registry.json",
    )
    monkeypatch.setattr(video_lifecycle_store, "_load_db_registry_payload", lambda: None)
    return output_dir, final_dir, work_root


def test_manual_job_drive_upload_success_and_failure(tmp_path, monkeypatch):
    output_dir, final_dir, _ = _setup_env(monkeypatch, tmp_path)
    rel_vid = "reup/hay_ho/2026-12-09_clip/2026-12-09_clip.mp4"
    mp4_path = final_dir / rel_vid
    mp4_path.parent.mkdir(parents=True, exist_ok=True)
    mp4_path.write_bytes(b"mp4bytes" * 100)

    job = reup_studio.create_job("https://www.douyin.com/video/7400000000000000101")
    jid = job["job_id"]
    reup_studio.update_job(jid, {"status": "done", "output_filename": rel_vid, "video_path": str(mp4_path)})

    # 1. Failure records drive_status="failed" and explicit drive_error
    def _fail_upload(**kwargs):
        raise RuntimeError("Google Drive init upload failed (403): Insufficient Permission")

    monkeypatch.setattr(gdrive_uploader, "upload_studio_video_to_drive", _fail_upload)
    client = app_ui.app.test_client()
    r_fail = client.post(f"/api/reup/jobs/{jid}/upload_drive", json={})
    assert r_fail.status_code == 502
    d_fail = r_fail.get_json()
    assert d_fail["success"] is False
    assert d_fail["job"]["drive_status"] == "failed"
    assert "403" in d_fail["job"]["drive_error"]

    # 2. Retry upload succeeds and populates drive_url + drive_file_id
    def _ok_upload(**kwargs):
        return {
            "id": "media-1",
            "driveFileId": "drv_file_999",
            "driveUrl": "https://drive.google.com/file/d/drv_file_999/view",
        }

    monkeypatch.setattr(gdrive_uploader, "upload_studio_video_to_drive", _ok_upload)
    r_ok = client.post(f"/api/reup/jobs/{jid}/upload_drive", json={"token": "tok_abc"})
    assert r_ok.status_code == 200
    d_ok = r_ok.get_json()
    assert d_ok["success"] is True
    assert d_ok["drive_file_id"] == "drv_file_999"
    assert d_ok["job"]["drive_status"] == "uploaded"
    assert d_ok["job"]["drive_url"] == "https://drive.google.com/file/d/drv_file_999/view"
    assert d_ok["job"]["drive_error"] == ""


def test_recreate_done_job_from_scratch_reuses_same_job_id(tmp_path, monkeypatch):
    _setup_env(monkeypatch, tmp_path)
    calls = {"prepare": [], "render": []}
    monkeypatch.setattr(reup_studio.service, "start_job_async", lambda jid, **kw: calls["prepare"].append((jid, kw)))
    monkeypatch.setattr(reup_studio.service, "start_render_async", lambda jid, **kw: calls["render"].append((jid, kw)))

    job = reup_studio.create_job("https://www.douyin.com/video/7400000000000000102", auto_render=True)
    jid = job["job_id"]
    src_mp4 = Path(job["work_dir"]) / "source.mp4"
    src_mp4.write_bytes(b"source-mp4")
    reup_studio.update_job(
        jid,
        {
            "status": "done",
            "source_video": str(src_mp4),
            "segments": [{"start_ms": 0, "end_ms": 1000, "vi": "test"}],
            "drive_status": "uploaded",
            "drive_url": "https://drive.google.com/file/d/old_drv/view",
            "drive_file_id": "old_drv",
        },
    )

    client = app_ui.app.test_client()
    resp = client.post(
        f"/api/reup/jobs/{jid}/retry",
        json={"force_prepare": True, "auto_render": True},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert data["job_id"] == jid
    assert data["mode"] == "prepare_and_render"
    assert len(reup_studio.list_jobs(limit=20)) == 1
    assert len(calls["prepare"]) == 1 and calls["prepare"][0][0] == jid
    assert not calls["render"]
    updated = reup_studio.get_job(jid)
    assert updated["drive_status"] == ""
    assert updated["drive_url"] == ""
    assert updated["drive_file_id"] == ""


def test_clean_local_keeps_drive_and_prevents_unbacked_deletion(tmp_path, monkeypatch):
    output_dir, final_dir, _ = _setup_env(monkeypatch, tmp_path)
    vid_dir = final_dir / "reup" / "hay_ho" / "2026-12-09_clipA"
    vid_dir.mkdir(parents=True, exist_ok=True)
    rel_vid = "reup/hay_ho/2026-12-09_clipA/2026-12-09_clipA.mp4"
    mp4_p = vid_dir / "2026-12-09_clipA.mp4"
    mp4_p.write_bytes(b"x" * 2048)
    (vid_dir / "thumbnail.jpg").write_bytes(b"jpgdata")
    (vid_dir / "meta.json").write_text(
        json.dumps({"title": "Clip A", "vault": "reup", "profile_slug": "hay_ho", "video_file": "2026-12-09_clipA.mp4"}),
        encoding="utf-8",
    )

    client = app_ui.app.test_client()
    # Refuses to clean local PC file when Drive backup does not exist
    r_refuse = client.post("/api/vault/videos/clean_local", json={"items": [{"rel_video": rel_vid, "folder": "reup/hay_ho/2026-12-09_clipA"}]})
    assert r_refuse.status_code == 200
    d_refuse = r_refuse.get_json()
    assert d_refuse["cleaned_count"] == 0
    assert d_refuse["skipped_count"] == 1
    assert mp4_p.is_file()

    # Now add confirmed Drive metadata + published lifecycle record
    (vid_dir / "drive_meta.json").write_text(
        json.dumps({
            "fileName": rel_vid,
            "driveFileId": "drv_keep_123",
            "driveUrl": "https://drive.google.com/file/d/drv_keep_123/view",
        }),
        encoding="utf-8",
    )
    lc_path = output_dir / "video_lifecycle_registry.json"
    video_lifecycle_store.upsert_lifecycle_record(
        {
            "file_name": rel_vid,
            "status": "published",
            "drive_file_id": "drv_keep_123",
            "drive_url": "https://drive.google.com/file/d/drv_keep_123/view",
            "source_post_id": "src_key_1",
        },
        registry_path=lc_path,
        sync_db=False,
    )

    r_clean = client.post("/api/vault/videos/clean_local", json={"items": [{"rel_video": rel_vid, "folder": "reup/hay_ho/2026-12-09_clipA"}]})
    assert r_clean.status_code == 200
    d_clean = r_clean.get_json()
    assert d_clean["cleaned_count"] == 1
    assert not mp4_p.exists()
    assert (vid_dir / "thumbnail.jpg").is_file()
    assert (vid_dir / "drive_meta.json").is_file()

    # Vault scan still keeps the record with local_deleted=True, drive_url, and published status intact!
    scanned = vault_manager.scan_vault_videos(final_dir, vault="reup", include_lifecycle=True)
    assert len(scanned) == 1
    assert scanned[0]["local_deleted"] is True
    assert scanned[0]["drive_url"] == "https://drive.google.com/file/d/drv_keep_123/view"
    assert scanned[0]["lifecycle_status"] == "published"


def test_full_delete_moves_drive_file_to_trash_and_purges_local(tmp_path, monkeypatch):
    output_dir, final_dir, _ = _setup_env(monkeypatch, tmp_path)
    vid_dir = final_dir / "reup" / "hay_ho" / "2026-12-09_clipB"
    vid_dir.mkdir(parents=True, exist_ok=True)
    rel_vid = "reup/hay_ho/2026-12-09_clipB/2026-12-09_clipB.mp4"
    (vid_dir / "2026-12-09_clipB.mp4").write_bytes(b"mp4data")
    (vid_dir / "meta.json").write_text(
        json.dumps({"title": "Clip B", "vault": "reup", "profile_slug": "hay_ho", "creator_video_key": "ck_b"}),
        encoding="utf-8",
    )
    (vid_dir / "drive_meta.json").write_text(
        json.dumps({"fileName": rel_vid, "driveFileId": "drv_trash_456", "driveUrl": "https://drive.google.com/file/d/drv_trash_456/view"}),
        encoding="utf-8",
    )

    trashed_ids = []
    monkeypatch.setattr(
        gdrive_uploader,
        "trash_drive_file",
        lambda *, file_id, **kw: trashed_ids.append(file_id) or {"trashed": True, "file_id": file_id},
    )

    client = app_ui.app.test_client()
    resp = client.post(
        "/api/vault/videos/delete",
        json={
            "items": [{"rel_video": rel_vid, "folder": "reup/hay_ho/2026-12-09_clipB"}],
            "delete_drive": True,
            "unlock_dedup": True,
            "token": "tok_test",
        },
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert data["deleted_count"] == 1
    assert data["drive_trashed_count"] == 1
    assert trashed_ids == ["drv_trash_456"]
    assert not vid_dir.exists()


def test_app_ui_contains_drive_status_clean_local_and_recreate_tokens():
    src = Path(app_ui.__file__).read_text(encoding="utf-8")
    for token in (
        "recreateReupJobFromScratch",
        "uploadReupJobToDrive",
        "uploadVaultVideoToDrive",
        "cleanReupVaultLocal",
        "cleanSelectedReupVaultLocal",
        "/api/vault/videos/clean_local",
        "/api/vault/videos/upload_drive",
        "/upload_drive",
        "Tạo lại từ đầu",
        "Dọn nhẹ PC",
    ):
        assert token in src, f"Missing UI token: {token}"
