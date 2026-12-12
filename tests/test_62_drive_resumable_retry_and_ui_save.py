"""
TEST MODULE 62: DRIVE RESUMABLE UPLOAD SOCKET RETRY & EXPLICIT PREFS SAVE UI
============================================================================
Kiểm tra:
  - resumable_upload_to_drive tự mở lại Session + hỏi offset (bytes */total) khi gặp ConnectionResetError(10054)
  - recover_orphaned_jobs chuyển job `done` bị kẹt `drive_status='uploading'` về `failed`
  - UI AutoPub có nút `Cập nhật` (apSaveLocalDrivePrefs) và `Đẩy vid chưa lên Drive` (apPushPendingVideosToDrive)
"""

import os
import sys
from unittest.mock import patch

import requests

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(ROOT_DIR, "src")
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import app_ui
import gdrive_uploader
from reup_studio import job_store, service as reup_service


class _Resp:
    def __init__(self, status_code, headers=None, json_data=None, text=""):
        self.status_code = status_code
        self.headers = headers or {}
        self._json = json_data or {}
        self.text = text

    def json(self):
        return self._json


def test_resumable_upload_recovers_after_connection_reset(tmp_path):
    mp4 = tmp_path / "sample.mp4"
    mp4.write_bytes(b"A" * 1024)

    state = {"sessions": 0, "put_calls": 0}

    class _FakeSession:
        def __init__(self):
            state["sessions"] += 1
            self.sid = state["sessions"]

        def post(self, url, **kwargs):
            return _Resp(200, headers={"Location": "https://upload.example.com/session1"})

        def put(self, url, headers=None, data=None, **kwargs):
            state["put_calls"] += 1
            cr = (headers or {}).get("Content-Range", "")
            # Chunk 1 drops socket after Google actually received first 512 bytes
            if state["put_calls"] == 1:
                raise requests.exceptions.ConnectionError("ConnectionResetError(10054)")
            # Probe query returns 308 Range bytes=0-511
            if cr == "bytes */1024":
                return _Resp(308, headers={"Range": "bytes=0-511"})
            # Second chunk completes 512-1023/1024
            if cr == "bytes 512-1023/1024":
                return _Resp(200, json_data={"id": "drv_ok_123", "name": "sample.mp4"})
            raise AssertionError(f"Unexpected Content-Range: {cr}")

        def close(self):
            pass

    with (
        patch.object(gdrive_uploader.requests, "Session", side_effect=_FakeSession),
        patch.object(gdrive_uploader.time, "sleep", return_value=None),
    ):
        res = gdrive_uploader.resumable_upload_to_drive(
            file_path=mp4,
            access_token="ya29.test",
            chunk_size=512,
        )
    assert res["id"] == "drv_ok_123"
    assert state["sessions"] >= 2


def test_recover_orphaned_jobs_clears_stuck_drive_uploading(tmp_path):
    work_root = str(tmp_path / "reup_work")
    job = job_store.create_job(
        source_url="https://www.douyin.com/video/1234567890",
        work_root=work_root,
    )
    job_store.update_job(
        job["job_id"],
        {"status": "done", "drive_status": "uploading", "output_filename": "reup/demo/out.mp4"},
        work_root=work_root,
    )
    reup_service.recover_orphaned_jobs(work_root=work_root)
    updated = job_store.get_job(job["job_id"], work_root=work_root)
    assert updated["status"] == "done"
    assert updated["drive_status"] == "failed"
    assert "khởi động lại" in updated["drive_error"]


def test_autopub_drive_bar_has_update_and_push_pending_buttons():
    html = app_ui.app.test_client().get("/").get_data(as_text=True)
    assert "apSaveLocalDrivePrefs({ notifyUser: true, applyCleanup: true })" in html
    assert "apPushPendingVideosToDrive()" in html
    assert "Cập nhật" in html
    assert "Đẩy vid chưa lên Drive" in html
