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


def test_upload_invalidates_poisoned_403_cache_and_recovers_with_fresh_token(tmp_path, monkeypatch):
    import time as _time
    from unittest.mock import MagicMock

    final_dir = tmp_path / "final"
    vid_dir = final_dir / "reup" / "hay_ho" / "clip_403"
    vid_dir.mkdir(parents=True, exist_ok=True)
    rel = "reup/hay_ho/clip_403/clip_403.mp4"
    (vid_dir / "clip_403.mp4").write_bytes(b"mp4-binary-data")
    reg_path = tmp_path / "published_registry.json"
    api_base = "https://autopub.example/api"

    gdrive_uploader.invalidate_gdrive_token_cache()
    gdrive_uploader._SUBFOLDER_CACHE[("fld_root", "06_Approved")] = "stale_fld"
    gdrive_uploader._DRIVE_TOKEN_CACHE[(api_base, "Bearer jwt_1")] = (
        _time.monotonic() + 600.0,
        {"accessToken": "stale_scopeless_tok", "folderId": "fld_root"},
    )

    monkeypatch.setattr(gdrive_uploader, "_ALLOW_TOKEN_CACHE_IN_TESTS", True)

    tok_fetches = []

    def _fake_get(url, **kw):
        if "/media/gdrive/upload-token" in url:
            tok_fetches.append(url)
            return MagicMock(
                status_code=200,
                json=lambda: {"accessToken": "fresh_full_scope_tok", "folderId": "fld_root"},
            )
        return MagicMock(status_code=404)

    monkeypatch.setattr(gdrive_uploader.requests, "get", _fake_get)
    monkeypatch.setattr(
        gdrive_uploader.requests,
        "post",
        lambda url, **kw: MagicMock(status_code=201, json=lambda: {"id": "media_403_ok"}),
    )

    upload_tokens_seen = []

    def _fake_resumable(*, access_token, **kw):
        upload_tokens_seen.append(access_token)
        if access_token == "stale_scopeless_tok":
            raise RuntimeError(
                'Google Drive init upload failed (403): {"error":{"code":403,"message":"Request had insufficient authentication scopes.","errors":[{"reason":"insufficientPermissions"}]}}'
            )
        return {"id": "drv_403_recovered"}

    monkeypatch.setattr(gdrive_uploader, "resumable_upload_to_drive", _fake_resumable)

    res = gdrive_uploader.upload_studio_video_to_drive(
        file_name=rel,
        final_dir=final_dir,
        registry_path=reg_path,
        api_base=api_base,
        auth_headers={"Authorization": "Bearer jwt_1"},
        create_video_subfolder=False,
        upload_bundle=False,
    )
    assert res["driveFileId"] == "drv_403_recovered"
    assert upload_tokens_seen == ["stale_scopeless_tok", "fresh_full_scope_tok"]
    assert len(tok_fetches) == 1
    assert ("fld_root", "06_Approved") not in gdrive_uploader._SUBFOLDER_CACHE
    gdrive_uploader.invalidate_gdrive_token_cache()


def test_upload_403_retry_failure_purges_cache_and_surfaces_guidance(tmp_path, monkeypatch):
    import pytest
    import time as _time
    from unittest.mock import MagicMock

    final_dir = tmp_path / "final"
    vid_dir = final_dir / "reup" / "hay_ho" / "clip_bad"
    vid_dir.mkdir(parents=True, exist_ok=True)
    rel = "reup/hay_ho/clip_bad/clip_bad.mp4"
    (vid_dir / "clip_bad.mp4").write_bytes(b"mp4-binary-data")
    reg_path = tmp_path / "published_registry.json"
    api_base = "https://autopub.example/api"

    gdrive_uploader.invalidate_gdrive_token_cache()
    monkeypatch.setattr(gdrive_uploader, "_ALLOW_TOKEN_CACHE_IN_TESTS", True)

    monkeypatch.setattr(
        gdrive_uploader.requests,
        "get",
        lambda url, **kw: MagicMock(
            status_code=200,
            json=lambda: {"accessToken": "still_bad_tok", "folderId": "fld_root"},
        ),
    )
    monkeypatch.setattr(
        gdrive_uploader,
        "resumable_upload_to_drive",
        lambda **_kw: (_ for _ in ()).throw(
            RuntimeError("Google Drive init upload failed (403): Request had insufficient authentication scopes.")
        ),
    )

    with pytest.raises(RuntimeError) as exc_info:
        gdrive_uploader.upload_studio_video_to_drive(
            file_name=rel,
            final_dir=final_dir,
            registry_path=reg_path,
            api_base=api_base,
            auth_headers={"Authorization": "Bearer jwt_2"},
            create_video_subfolder=False,
            upload_bundle=False,
        )

    assert "(403)" in str(exc_info.value)
    assert "Kết nối lại Google Drive" in str(exc_info.value)
    assert gdrive_uploader._DRIVE_TOKEN_CACHE == {}


def test_subfolder_403_raises_and_trash_retries_with_fresh_token(monkeypatch):
    from unittest.mock import MagicMock

    calls = {"list": 0, "fetch": 0, "patch": 0}

    class _Sess:
        def get(self, url, **kw):
            if "/media/gdrive/upload-token" in url:
                calls["fetch"] += 1
                tok = "bad_tok" if calls["fetch"] == 1 else "good_tok"
                return MagicMock(status_code=200, json=lambda: {"accessToken": tok, "folderId": "fld"})
            calls["list"] += 1
            return MagicMock(status_code=403, text="insufficientPermissions")

        def patch(self, url, **kw):
            calls["patch"] += 1
            if kw["headers"]["Authorization"] == "Bearer bad_tok":
                return MagicMock(status_code=403, text="insufficientPermissions")
            return MagicMock(status_code=204, text="")

    sess = _Sess()
    try:
        gdrive_uploader.ensure_drive_subfolder("bad_tok", "root_1", "Reup", session=sess)
        raise AssertionError("Expected RuntimeError on 403 subfolder list")
    except RuntimeError as exc:
        assert "(403)" in str(exc)

    res = gdrive_uploader.trash_drive_file(
        file_id="drv_file_9",
        api_base="https://autopub.example/api",
        auth_headers={"Authorization": "Bearer jwt_3"},
        session=sess,
    )
    assert res["trashed"] is True
    assert calls["fetch"] == 2
    assert calls["patch"] == 2


def test_autopub_proxy_routes_invalidate_drive_token_cache(monkeypatch):
    import autopub_proxy
    import time as _time
    from unittest.mock import MagicMock

    api_base = autopub_proxy.autopub_api_base()
    gdrive_uploader._DRIVE_TOKEN_CACHE[(api_base, "Bearer jwt_4")] = (
        _time.monotonic() + 300.0,
        {"accessToken": "cached_old"},
    )
    client = app_ui.app.test_client()
    r = client.get("/accounts?status=success&platform=google_drive")
    assert r.status_code == 302
    assert (api_base, "Bearer jwt_4") not in gdrive_uploader._DRIVE_TOKEN_CACHE

    gdrive_uploader._DRIVE_TOKEN_CACHE[(api_base, "Bearer jwt_4")] = (
        _time.monotonic() + 300.0,
        {"accessToken": "cached_old_2"},
    )
    monkeypatch.setattr(
        autopub_proxy.requests,
        "request",
        lambda **kw: MagicMock(status_code=200, content=b'{"success":true}', headers={"Content-Type": "application/json"}),
    )
    r2 = client.delete("/api/autopub/proxy/media/gdrive/disconnect")
    assert r2.status_code == 200
    assert (api_base, "Bearer jwt_4") not in gdrive_uploader._DRIVE_TOKEN_CACHE
