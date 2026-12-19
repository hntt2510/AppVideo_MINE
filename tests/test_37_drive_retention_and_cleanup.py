import json
import os
import time
from pathlib import Path

import app_ui
import storage_cleaner


def _make_video_folder(final_dir: Path, name: str, uploaded: bool, age_offset_sec: int = 0) -> Path:
    folder = final_dir / name
    folder.mkdir(parents=True, exist_ok=True)
    mp4 = folder / f"{name}.mp4"
    mp4.write_bytes(b"MP4DATA" * 512)
    ts = time.time() - age_offset_sec
    os.utime(mp4, (ts, ts))
    if uploaded:
        (folder / "drive_meta.json").write_text(
            json.dumps({"driveFileId": f"drv_{name}", "fileName": f"{name}.mp4"}),
            encoding="utf-8",
        )
    return mp4


def test_cleanup_immediate_deletes_only_confirmed_drive_mp4s(tmp_path):
    final_dir = tmp_path / "final"
    uploaded_mp4 = _make_video_folder(final_dir, "vid_uploaded", uploaded=True)
    local_only_mp4 = _make_video_folder(final_dir, "vid_local_only", uploaded=False)

    res = storage_cleaner.cleanup_uploaded_local_mp4s(final_dir, retention_mode="immediate")
    assert res["deleted_files"] == ["vid_uploaded.mp4"]
    assert not uploaded_mp4.exists()
    assert (uploaded_mp4.parent / "drive_meta.json").is_file()
    assert local_only_mp4.is_file()


def test_cleanup_keep_latest_5_preserves_5_newest_and_removes_older(tmp_path):
    final_dir = tmp_path / "final"
    mp4s = []
    for i in range(7):
        mp4s.append(_make_video_folder(final_dir, f"vid_{i}", uploaded=True, age_offset_sec=(7 - i) * 60))

    res = storage_cleaner.cleanup_uploaded_local_mp4s(final_dir, retention_mode="keep_latest_5")
    assert len(res["deleted_files"]) == 2
    assert set(res["deleted_files"]) == {"vid_0.mp4", "vid_1.mp4"}
    for i in range(2, 7):
        assert mp4s[i].is_file()


def test_cleanup_temp_render_files_removes_only_stale_files(tmp_path):
    tmp_bg = tmp_path / "tmp_bg"
    tmp_bg.mkdir(parents=True, exist_ok=True)
    old_f = tmp_bg / "old_clip.mp4"
    old_f.write_bytes(b"123456")
    old_ts = time.time() - 48 * 3600
    os.utime(old_f, (old_ts, old_ts))

    fresh_f = tmp_bg / "fresh_clip.mp4"
    fresh_f.write_bytes(b"123456")

    res = storage_cleaner.cleanup_temp_render_files(tmp_path, max_age_hours=24.0)
    assert res["deleted_count"] == 1
    assert not old_f.exists()
    assert fresh_f.is_file()


def test_storage_api_stats_and_cleanup_endpoints(tmp_path, monkeypatch):
    monkeypatch.setattr(app_ui, "OUTPUT_DIR", str(tmp_path))
    final_dir = tmp_path / "final"
    _make_video_folder(final_dir, "vid_api", uploaded=True)

    client = app_ui.app.test_client()
    r_stats = client.get("/api/storage/stats")
    assert r_stats.status_code == 200
    d_stats = r_stats.get_json()
    assert d_stats["success"] is True
    assert d_stats["local_mp4_count"] == 1
    assert d_stats["drive_uploaded_count"] == 1

    r_clean = client.post("/api/storage/cleanup", json={"retention_mode": "immediate"})
    assert r_clean.status_code == 200
    d_clean = r_clean.get_json()
    assert d_clean["success"] is True
    assert d_clean["mp4_cleanup"]["deleted_files"] == ["vid_api.mp4"]
    assert d_clean["stats"]["local_mp4_count"] == 0


def test_cleanup_syncs_local_deleted_flags_and_maybe_auto_upload_runs_finally(tmp_path, monkeypatch):
    import gdrive_uploader

    final_dir = tmp_path / "final"
    rel = "reup/ngon_nhu_me_nau/2026-12-15_clip/2026-12-15_clip.mp4"
    old_mp4 = final_dir / rel
    old_mp4.parent.mkdir(parents=True, exist_ok=True)
    old_mp4.write_bytes(b"MP4" * 400)
    old_ts = time.time() - 36 * 3600
    os.utime(old_mp4, (old_ts, old_ts))
    (old_mp4.parent / "drive_meta.json").write_text(
        json.dumps({"driveFileId": "drv_old_1", "fileName": rel}),
        encoding="utf-8",
    )

    pub_path = tmp_path / "published_registry.json"
    pub_path.write_text(json.dumps({rel: {"gdriveFileId": "drv_old_1", "localDeleted": False}}), encoding="utf-8")
    vlc_path = tmp_path / "video_lifecycle_registry.json"
    vlc_path.write_text(
        json.dumps({"items": {"post:douyin:123": {"file_name": rel, "status": "ready_on_drive", "drive_file_id": "drv_old_1", "local_deleted": False}}}),
        encoding="utf-8",
    )

    fresh_mp4 = _make_video_folder(final_dir, "fresh_unbacked", uploaded=False)
    gdrive_uploader.save_drive_prefs(final_dir, {"auto_upload": True, "retention_mode": "keep_24h", "token": "jwt"})
    monkeypatch.setattr(
        gdrive_uploader,
        "upload_studio_video_to_drive",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("Drive error (403)")),
    )
    monkeypatch.setattr(
        gdrive_uploader,
        "verify_drive_file_alive",
        lambda fid, **_kw: {"alive": True, "trashed": False, "file_id": fid},
    )

    logs = []
    res = gdrive_uploader.maybe_auto_upload_rendered_video(
        final_dir=final_dir,
        file_name="fresh_unbacked/fresh_unbacked.mp4",
        api_base="https://api.example/api",
        log_fn=lambda msg, level="INFO": logs.append(msg),
    )
    assert res is None
    assert not old_mp4.exists()
    assert fresh_mp4.is_file()
    assert json.loads(pub_path.read_text(encoding="utf-8"))[rel]["localDeleted"] is True
    assert json.loads(vlc_path.read_text(encoding="utf-8"))["items"]["post:douyin:123"]["local_deleted"] is True
