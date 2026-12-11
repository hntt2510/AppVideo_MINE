"""Tests for admin-grade bulk Google Drive upload (vault/queue/job_ids, skip uploaded,
fast-fail on 403/auth error, status/cancel routes, and Vue admin vault UI contract).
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
    return output_dir, final_dir, work_root


def test_bulk_upload_vault_skips_uploaded_and_missing_and_syncs_reup_jobs(tmp_path, monkeypatch):
    _, final_dir, _ = _setup_env(monkeypatch, tmp_path)

    rel_1 = "reup/hay_ho/clip1/clip1.mp4"
    rel_2 = "reup/hay_ho/clip2/clip2.mp4"
    rel_done = "reup/hay_ho/clip_done/clip_done.mp4"
    rel_missing = "reup/hay_ho/missing/missing.mp4"

    for rel in (rel_1, rel_2, rel_done):
        p = final_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"mp4-content" * 50)

    # clip_done already has drive_meta.json -> must be skipped
    (final_dir / rel_done).with_name("drive_meta.json").write_text(
        json.dumps({"fileName": rel_done, "driveFileId": "already_1", "driveUrl": "https://drive.google.com/file/d/already_1/view"}),
        encoding="utf-8",
    )

    j1 = reup_studio.create_job("https://www.douyin.com/video/7400000000000000201")
    reup_studio.update_job(j1["job_id"], {"status": "done", "output_filename": rel_1})

    uploaded_calls = []

    def _fake_upload(*, file_name, **kwargs):
        uploaded_calls.append(file_name)
        fid = f"drv_{len(uploaded_calls)}"
        return {"id": fid, "driveFileId": fid, "driveUrl": f"https://drive.google.com/file/d/{fid}/view"}

    monkeypatch.setattr(gdrive_uploader, "upload_studio_video_to_drive", _fake_upload)

    client = app_ui.app.test_client()
    resp = client.post(
        "/api/vault/videos/bulk_upload_drive",
        json={"rel_videos": [rel_1, rel_done, rel_missing, rel_2], "async_mode": False, "token": "tok"},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert data["total"] == 4
    assert data["uploaded_count"] == 2
    assert data["skipped_count"] == 2
    assert data["failed_count"] == 0
    assert uploaded_calls == [rel_1, rel_2]

    # Check Reup job synced in-place
    synced = reup_studio.get_job(j1["job_id"])
    assert synced["drive_status"] == "uploaded"
    assert synced["drive_file_id"] == "drv_1"
    assert synced["drive_url"] == "https://drive.google.com/file/d/drv_1/view"

    # Check status & cancel endpoints respond cleanly
    r_st = client.get("/api/vault/videos/bulk_upload_drive/status")
    assert r_st.status_code == 200
    assert r_st.get_json()["state"]["running"] is False

    r_cancel = client.post("/api/vault/videos/bulk_upload_drive/cancel", json={})
    assert r_cancel.status_code == 200
    assert r_cancel.get_json()["state"]["cancel_requested"] is True


def test_bulk_upload_fast_fails_on_403_auth_scope_error(tmp_path, monkeypatch):
    _, final_dir, _ = _setup_env(monkeypatch, tmp_path)
    rels = []
    for i in (1, 2, 3):
        rel = f"reup/hay_ho/c{i}/c{i}.mp4"
        p = final_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"mp4bytes")
        rels.append(rel)

    attempts = []

    def _fail_403(*, file_name, **kwargs):
        attempts.append(file_name)
        raise RuntimeError("Google Drive init upload failed (403): Insufficient Permission")

    monkeypatch.setattr(gdrive_uploader, "upload_studio_video_to_drive", _fail_403)

    client = app_ui.app.test_client()
    resp = client.post(
        "/api/vault/videos/bulk_upload_drive",
        json={"rel_videos": rels, "async_mode": False},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    # Must stop immediately after item #1 instead of hammering Drive for c2 & c3!
    assert len(attempts) == 1
    assert data["processed"] == 1
    assert data["failed_count"] == 1
    assert "403" in data["aborted_reason"]


def test_bulk_upload_by_job_ids_and_vault_filter(tmp_path, monkeypatch):
    _, final_dir, _ = _setup_env(monkeypatch, tmp_path)
    rel_a = "reup/p1/va/va.mp4"
    rel_b = "reup/p1/vb/vb.mp4"
    for r in (rel_a, rel_b):
        p = final_dir / r
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"mp4bytes")

    ja = reup_studio.create_job("https://www.douyin.com/video/7400000000000000301")
    jb = reup_studio.create_job("https://www.douyin.com/video/7400000000000000302")
    reup_studio.update_job(ja["job_id"], {"status": "done", "output_filename": rel_a})
    reup_studio.update_job(jb["job_id"], {"status": "done", "output_filename": rel_b})

    seen = []

    def _ok(*, file_name, **kwargs):
        seen.append(file_name)
        fid = f"jid_drv_{len(seen)}"
        return {"id": fid, "driveFileId": fid, "driveUrl": f"https://drive.google.com/file/d/{fid}/view"}

    monkeypatch.setattr(gdrive_uploader, "upload_studio_video_to_drive", _ok)

    client = app_ui.app.test_client()
    resp = client.post(
        "/api/vault/videos/bulk_upload_drive",
        json={"job_ids": [ja["job_id"], jb["job_id"]], "async_mode": False},
    )
    assert resp.status_code == 200
    d = resp.get_json()
    assert d["uploaded_count"] == 2
    assert seen == [rel_a, rel_b]
    assert reup_studio.get_job(ja["job_id"])["drive_file_id"] == "jid_drv_1"
    assert reup_studio.get_job(jb["job_id"])["drive_file_id"] == "jid_drv_2"


def test_app_ui_contains_admin_bulk_drive_and_analytics_tokens():
    src = Path(app_ui.__file__).read_text(encoding="utf-8")
    for token in (
        "bulkUploadReupVaultToDrive",
        "bulkUploadThreadsVaultToDrive",
        "bulkUploadSelectedReupJobsToDrive",
        "cleanThreadsVaultLocal",
        "toggleSelectAllFilteredReupVault",
        "filteredReupVaultOutputs",
        "reupVaultStats",
        "bulkDriveUpload",
        "hydrateBulkDriveUploadStatus",
        "fixed bottom-20 right-6 z-50",
        "/api/vault/videos/bulk_upload_drive",
        "/api/vault/videos/bulk_upload_drive/status",
        "/api/vault/videos/bulk_upload_drive/cancel",
    ):
        assert token in src, f"Missing UI token: {token}"


def test_railway_token_and_register_retry_on_read_timeout(monkeypatch):
    import requests
    from unittest.mock import MagicMock

    calls = {"n": 0}
    monkeypatch.setattr(gdrive_uploader.time, "sleep", lambda _s: None)

    def _flaky_get(url, **kwargs):
        assert kwargs.get("timeout") == 45
        calls["n"] += 1
        if calls["n"] < 3:
            raise requests.exceptions.ReadTimeout("Read timed out. (read timeout=45)")
        return MagicMock(status_code=200, json=lambda: {"accessToken": "tok-retry", "folderId": "fld-1"})

    monkeypatch.setattr(gdrive_uploader.requests, "get", _flaky_get)
    tok = gdrive_uploader._fetch_gdrive_upload_token(
        "https://appvideomine-production.up.railway.app/api",
        {"Authorization": "Bearer jwt"},
    )
    assert tok["accessToken"] == "tok-retry"
    assert calls["n"] == 3
