import sys
from pathlib import Path
from unittest.mock import patch


def _ensure_paths():
    root = Path(__file__).resolve().parents[1]
    for p in (str(root), str(root / "src")):
        if p not in sys.path:
            sys.path.insert(0, p)
    return root


def test_drive_prefs_default_manual_and_keep_all(tmp_path):
    _ensure_paths()
    import gdrive_uploader

    final_dir = tmp_path / "output" / "final"
    final_dir.mkdir(parents=True)

    defaults = gdrive_uploader.load_drive_prefs(final_dir)
    assert defaults["auto_upload"] is False
    assert defaults["delete_local"] is False
    assert defaults["retention_mode"] == "keep_all"

    saved = gdrive_uploader.save_drive_prefs(final_dir, {"token": "tok_abc"})
    assert saved["auto_upload"] is False
    assert saved["retention_mode"] == "keep_all"


def test_autopub_mixin_never_forces_auto_upload_drive():
    root = _ensure_paths()
    js_text = (root / "static" / "js" / "autopub_mixin.js").read_text(encoding="utf-8")

    assert "autoUploadDrive: false" in js_text
    assert "driveRetentionMode: 'keep_all'" in js_text
    assert "this.autopub.autoUploadDrive = true" not in js_text
    assert "localStorage.getItem('autopub_auto_upload_set')" not in js_text


def test_rehydrate_from_supabase_skips_when_active_jobs_or_same_workspace(tmp_path):
    _ensure_paths()
    import creator_reup.storage as cr_storage
    import supabase_store

    store = cr_storage.CreatorReupStore(data_dir=str(tmp_path / "cr"))
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO creator_reup_jobs (
                job_id, video_key, source_platform, source_video_id, source_url, canonical_url,
                status, config_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "crjob_active_1",
                "douyin:123456",
                "douyin",
                "123456",
                "https://www.douyin.com/video/123456",
                "https://www.douyin.com/video/123456",
                "queued",
                "{}",
                "2026-12-11T00:00:00Z",
                "2026-12-11T00:00:00Z",
            ),
        )

    # Simulate in-memory Supabase mode on active store
    import sqlite3

    mem = sqlite3.connect(":memory:", check_same_thread=False)
    mem.row_factory = sqlite3.Row
    with store._connect() as disk_conn:
        disk_conn.backup(mem)
    store._in_memory = True
    store._mem_conn = mem
    store._hydrated_workspace = "user_ws_1"

    try:
        with patch.object(cr_storage, "_should_use_supabase_memory", return_value=True), \
             patch.object(supabase_store, "get_supabase_config", return_value={"workspace": "user_ws_2"}), \
             patch.object(store, "_hydrate_memory_from_supabase") as mock_hydrate:
            store.rehydrate_from_supabase(force=True)
            # Active queued job MUST block destructive rehydrate even when force=True
            mock_hydrate.assert_not_called()

        # Mark job completed -> same workspace with force=False also skips redundant rehydrate
        with store._connect() as conn:
            conn.execute("UPDATE creator_reup_jobs SET status = 'completed' WHERE job_id = ?", ("crjob_active_1",))
        with patch.object(cr_storage, "_should_use_supabase_memory", return_value=True), \
             patch.object(supabase_store, "get_supabase_config", return_value={"workspace": "user_ws_1"}), \
             patch.object(store, "_hydrate_memory_from_supabase") as mock_hydrate:
            store.rehydrate_from_supabase(force=False)
            mock_hydrate.assert_not_called()
    finally:
        try:
            mem.close()
        except Exception:
            pass


def test_app_ui_handles_missing_job_record_and_auto_restarts_polling():
    root = _ensure_paths()
    ui_text = (root / "app_ui.py").read_text(encoding="utf-8")

    assert 'if pre_err == "job_not_found" and job.get("source_url"):' in ui_text
    assert "if (updated_job and updated_job[\"status\"] == \"completed\") or (updated_job is None and mp4_ok):" in ui_text
    assert "const freshLogs = Array.isArray(updated.logs) ? updated.logs.slice() : [];" in ui_text
    assert "if ((hasActiveReup || this.currentTab === 'reup_editor') && !this.reupPollTimer)" in ui_text
