"""Regression tests for Drive metadata hydration and Creator Reup -> Studio Drive sync."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import app_ui
import reup_pipeline
import reup_studio
import vault_manager
import video_lifecycle_store as vls


def test_job_store_hydrates_drive_fields_from_drive_meta(tmp_path, monkeypatch):
    work_root = tmp_path / "reup_work"
    final_dir = tmp_path / "final"
    vid_dir = final_dir / "reup" / "hay_ho_moi_ngay" / "2026-12-14_clip"
    vid_dir.mkdir(parents=True, exist_ok=True)
    mp4_path = vid_dir / "clip.mp4"
    mp4_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
    (vid_dir / "drive_meta.json").write_text(
        json.dumps(
            {
                "driveFileId": "file_abc123",
                "driveUrl": "https://drive.google.com/file/d/file_abc123/view",
                "driveVideoFolderId": "folder_xyz789",
                "driveFolderUrl": "https://drive.google.com/drive/folders/folder_xyz789",
                "bundleFiles": ["clip.mp4", "thumbnail.jpg", "caption.txt", "meta.json"],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(reup_pipeline, "FINAL_DIR", str(final_dir))
    job = reup_studio.create_job(
        "https://www.douyin.com/video/7692046487273884928",
        title="Clip test",
        profile_slug="hay_ho_moi_ngay",
        work_root=work_root,
    )
    reup_studio.job_store.update_job(
        job["job_id"],
        {
            "status": "done",
            "step": "done",
            "progress": 100,
            "output_filename": "reup/hay_ho_moi_ngay/2026-12-14_clip/clip.mp4",
            "video_path": str(mp4_path),
        },
        work_root=work_root,
    )

    loaded = reup_studio.get_job(job["job_id"], work_root=work_root)
    assert loaded is not None
    assert loaded["drive_status"] == "uploaded"
    assert loaded["drive_file_id"] == "file_abc123"
    assert loaded["drive_url"] == "https://drive.google.com/file/d/file_abc123/view"
    assert loaded["drive_folder_url"] == "https://drive.google.com/drive/folders/folder_xyz789"

    listed = reup_studio.list_jobs(limit=10, work_root=work_root)
    assert len(listed) == 1
    assert listed[0]["drive_url"] == "https://drive.google.com/file/d/file_abc123/view"


def test_creator_reup_run_selected_mirrors_drive_result_and_logs(tmp_path, monkeypatch):
    from test_18_creator_reup_phase1 import _build_douyin_v1_payload

    app_ui.reset_creator_reup_runtime_for_tests(data_dir=str(tmp_path / "cr"))
    work_root = tmp_path / "reup_work"
    final_dir = tmp_path / "final"
    prof_path = tmp_path / "vault_profiles.json"
    rs_path = tmp_path / "reup_settings.json"
    final_dir.mkdir(parents=True, exist_ok=True)
    work_root.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("REUP_STUDIO_WORK_DIR", str(work_root))
    monkeypatch.setattr(app_ui, "FINAL_DIR", str(final_dir))
    monkeypatch.setattr(app_ui, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(reup_pipeline, "REUP_WORK_DIR", str(work_root))
    monkeypatch.setattr(reup_pipeline, "FINAL_DIR", str(final_dir))
    monkeypatch.setattr(vault_manager, "DEFAULT_PROFILES_PATH", prof_path)
    monkeypatch.setattr(vls, "DEFAULT_REGISTRY_PATH", tmp_path / "lifecycle.json")
    monkeypatch.setattr(vls, "_load_db_registry_payload", lambda: None)
    monkeypatch.setattr(vls, "_save_db_registry_payload", lambda *_a, **_kw: None)
    rs_mod = app_ui.load_mod("reup_settings", "reup_settings.py")
    monkeypatch.setattr(rs_mod, "DEFAULT_REUP_SETTINGS_PATH", rs_path)

    def _fake_auto_push(*_a, log_fn=None, **_kw):
        if callable(log_fn):
            log_fn("☁️ Đã lưu trên Google Drive: test_clip.mp4")
        return {
            "driveFileId": "drv_123",
            "driveUrl": "https://drive.google.com/file/d/drv_123/view",
            "driveVideoFolderId": "fld_456",
            "driveFolderUrl": "https://drive.google.com/drive/folders/fld_456",
            "bundleFiles": ["test_clip.mp4", "meta.json"],
        }

    monkeypatch.setattr(app_ui, "_auto_push_rendered_to_drive", _fake_auto_push)

    done_ev = threading.Event()

    def _fake_pipeline(**kwargs):
        out_rel = "reup/hay_ho_moi_ngay/2026-12-14_test/test_clip.mp4"
        out_p = final_dir / out_rel
        out_p.parent.mkdir(parents=True, exist_ok=True)
        ffmpeg_exe = reup_pipeline.get_ffmpeg_exe()
        subprocess.run(
            [
                ffmpeg_exe, "-y", "-nostdin",
                "-f", "lavfi", "-i", "color=c=black:s=360x640:d=1.0",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=1.0",
                "-c:v", "libx264", "-t", "1.0", "-c:a", "aac", "-shortest",
                str(out_p),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        done_ev.set()
        return {
            "video_filename": out_rel,
            "video_path": str(out_p),
            "title": "Test Drive Sync",
            "duration_sec": 1.0,
        }

    fake_mod = types.SimpleNamespace(run_reup_pipeline=_fake_pipeline, REUP_WORK_DIR=str(work_root))
    real_load = app_ui.load_mod
    monkeypatch.setattr(app_ui, "load_mod", lambda n, f: fake_mod if n == "reup_pipeline" else real_load(n, f))

    client = app_ui.app.test_client()
    payload = _build_douyin_v1_payload(
        creator_id="c_hayho",
        items=[
            {
                "video_id": "7692046487273889999",
                "creator_id": "c_hayho",
                "creator_name": "Hay Ho Mỗi Ngày",
                "video_url": "https://www.douyin.com/video/7692046487273889999",
                "content_type": "video",
                "title": "Test Drive Sync",
                "likes": 25000,
                "duration_seconds": 30,
                "published_at": "2026-12-13 22:00",
            }
        ],
    )
    payload["creator"]["creator_name"] = "Hay Ho Mỗi Ngày"
    imp_resp = client.post(
        "/api/creator_reup/import_json",
        json={"json_text": json.dumps(payload), "file_name": "hh.json", "reference_time": "2026-12-14T00:01:00+07:00"},
    )
    assert imp_resp.status_code == 200, imp_resp.get_json()
    vkey = "douyin:7692046487273889999"
    assert client.post("/api/creator_reup/videos/rights", json={"video_keys": [vkey], "rights_status": "approved_for_reup"}).status_code == 200

    try:
        resp = client.post("/api/creator_reup/run_selected", json={"video_keys": [vkey]})
        assert resp.status_code == 200
        jids = resp.get_json()["reup_studio_job_ids"]
        assert len(jids) == 1
        assert done_ev.wait(timeout=10)
    finally:
        if getattr(app_ui, "_creator_reup_executor", None) is not None:
            app_ui._creator_reup_executor.shutdown(wait=True)
            app_ui._creator_reup_executor = None

    job = reup_studio.get_job(jids[0], work_root=work_root)
    assert job is not None
    assert job["status"] == "done", job.get("error") or job.get("message")
    assert job["drive_status"] == "uploaded"
    assert job["drive_file_id"] == "drv_123"
    assert job["drive_url"] == "https://drive.google.com/file/d/drv_123/view"
    assert job["drive_folder_url"] == "https://drive.google.com/drive/folders/fld_456"
    assert any("Google Drive" in ln for ln in (job.get("logs") or []))
