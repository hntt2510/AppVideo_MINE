"""Tests for Lean AI_WORKSPACE architecture (`06_Approved`, `07_Published`, `08_Analytics`, `09_Page_Profiles`),
instant Drive folder transition (06 -> 07), secret-safe in-place metadata upsert, and UI controls.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(SRC_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import app_ui
import gdrive_uploader
import reup_settings
import vault_manager
import video_lifecycle_store


def test_mark_published_moves_folder_from_06_to_07_without_reupload(tmp_path, monkeypatch):
    output_dir = tmp_path / "output"
    final_dir = output_dir / "final"
    vid_dir = final_dir / "reup" / "hay_ho_moi_ngay" / "clip_01"
    vid_dir.mkdir(parents=True, exist_ok=True)
    rel_vid = "reup/hay_ho_moi_ngay/clip_01/clip_01.mp4"
    (vid_dir / "clip_01.mp4").write_bytes(b"mp4bytes")
    (vid_dir / "meta.json").write_text(
        json.dumps({"vault": "reup", "profile_slug": "hay_ho_moi_ngay", "profile_name": "Hay Ho Mỗi Ngày", "title": "Clip 01"}),
        encoding="utf-8",
    )
    (vid_dir / "drive_meta.json").write_text(
        json.dumps({
            "fileName": rel_vid,
            "driveFileId": "drv_f_1",
            "driveVideoFolderId": "vid_fld_1",
            "driveFolderUrl": "https://drive.google.com/drive/folders/vid_fld_1",
            "driveStage": "approved",
        }),
        encoding="utf-8",
    )
    lc_path = output_dir / "video_lifecycle_registry.json"
    monkeypatch.setattr(video_lifecycle_store, "DEFAULT_REGISTRY_PATH", lc_path)
    monkeypatch.setattr(app_ui, "FINAL_DIR", str(final_dir))

    folder_calls = []
    monkeypatch.setattr(
        gdrive_uploader,
        "ensure_drive_subfolder",
        lambda tok, parent, name, session=None: folder_calls.append((parent, name)) or f"f_{len(folder_calls)}_{name}",
    )

    patch_calls = []

    def _fake_get(url, **kw):
        if "/media/gdrive/upload-token" in url:
            return MagicMock(status_code=200, json=lambda: {"accessToken": "at_1", "folderId": "root_ws"})
        if "/drive/v3/files/vid_fld_1" in url:
            return MagicMock(status_code=200, json=lambda: {"id": "vid_fld_1", "parents": ["old_06_prof"]})
        return MagicMock(status_code=404)

    def _fake_patch(url, **kw):
        patch_calls.append((url, kw.get("params") or {}))
        return MagicMock(status_code=200, json=lambda: {"id": "vid_fld_1"})

    monkeypatch.setattr(gdrive_uploader.requests, "get", _fake_get)
    monkeypatch.setattr(gdrive_uploader.requests, "patch", _fake_patch)

    client = app_ui.app.test_client()
    resp = client.post(
        "/api/vault/videos/mark_published_drive",
        json={"items": [{"rel_video": rel_vid, "folder": "reup/hay_ho_moi_ngay/clip_01"}], "token": "tok_jwt"},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert data["moved_count"] == 1

    # Verify folder hierarchy created under 07_Published -> Reup -> Hay Ho Mỗi Ngày
    assert folder_calls == [
        ("root_ws", "07_Published"),
        ("f_1_07_Published", "Reup"),
        ("f_2_Reup", "Hay Ho Mỗi Ngày"),
    ]
    assert len(patch_calls) == 1
    assert patch_calls[0][1]["addParents"] == "f_3_Hay Ho Mỗi Ngày"
    assert patch_calls[0][1]["removeParents"] == "old_06_prof"

    dm = json.loads((vid_dir / "drive_meta.json").read_text(encoding="utf-8"))
    assert dm["driveStage"] == "published"


def test_sync_workspace_metadata_to_drive_upserts_08_and_09_without_secrets(tmp_path, monkeypatch):
    output_dir = tmp_path / "output"
    final_dir = output_dir / "final"
    final_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(app_ui, "FINAL_DIR", str(final_dir))

    prof_path = tmp_path / "vault_profiles.json"
    prof_path.write_text(
        json.dumps({"threads": [], "reup": [{"slug": "hay_ho", "name": "Hay Ho"}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(vault_manager, "DEFAULT_PROFILES_PATH", prof_path)

    rpset_path = tmp_path / "reup_profile_settings.json"
    rpset_path.write_text(
        json.dumps({"hay_ho": {"voice": "capcut:BV074_streaming", "custom_cookie_secret": "SHOULD_BE_STRIPPED"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(reup_settings, "DEFAULT_PROFILE_SETTINGS_PATH", rpset_path)

    ensured = []
    monkeypatch.setattr(
        gdrive_uploader,
        "ensure_drive_subfolder",
        lambda tok, parent, name, session=None: ensured.append((parent, name)) or f"fld_{name}",
    )

    class _FakeSession:
        def __init__(self):
            self.patched = []
            self.created = []

        def get(self, url, **kw):
            if "/media/gdrive/upload-token" in url:
                return MagicMock(status_code=200, json=lambda: {"accessToken": "at_1", "folderId": "root_ws"})
            q = (kw.get("params") or {}).get("q", "")
            # Simulate profiles_registry.json already exists (update in-place), while analytics is new
            if "profiles_registry.json" in q:
                return MagicMock(status_code=200, json=lambda: {"files": [{"id": "existing_prof_file", "name": "profiles_registry.json"}]})
            return MagicMock(status_code=200, json=lambda: {"files": []})

        def patch(self, url, **kw):
            self.patched.append((url, kw.get("data")))
            return MagicMock(status_code=200, json=lambda: {"id": "existing_prof_file"})

    sess = _FakeSession()
    uploaded_bytes = []
    monkeypatch.setattr(
        gdrive_uploader,
        "upload_bytes_to_drive",
        lambda data, *, drive_name, folder_id=None, **kw: uploaded_bytes.append((drive_name, folder_id, json.loads(data.decode("utf-8")))) or {"id": f"new_{drive_name}"},
    )

    res = gdrive_uploader.sync_workspace_metadata_to_drive(
        final_dir=final_dir,
        api_base="https://api.example/api",
        auth_headers={"Authorization": "Bearer jwt"},
        session=sess,
    )
    assert ensured == [("root_ws", "09_Page_Profiles"), ("root_ws", "08_Analytics")]
    assert res["profiles_file"]["updated"] is True
    assert res["profiles_file"]["id"] == "existing_prof_file"

    # Secrets must be stripped from patched profiles_registry.json
    patched_payload = json.loads(sess.patched[0][1].decode("utf-8"))
    assert "custom_cookie_secret" not in patched_payload["reup_profile_settings"]["hay_ho"]
    assert patched_payload["reup_profile_settings"]["hay_ho"]["voice"] == "capcut:BV074_streaming"

    # Analytics created cleanly
    assert len(uploaded_bytes) == 1
    assert uploaded_bytes[0][0] == "workspace_inventory_snapshot.json"
    assert uploaded_bytes[0][1] == "fld_08_Analytics"


def test_app_ui_contains_lean_workspace_stage_and_sync_tokens():
    src = Path(app_ui.__file__).read_text(encoding="utf-8")
    for token in (
        "syncWorkspaceMetaToDrive",
        "markVaultVideoPublishedOnDrive",
        "/api/drive/sync_workspace_meta",
        "/api/vault/videos/mark_published_drive",
        "06_Approved",
        "07_Published",
        "Đồng bộ 08/09 Drive",
    ):
        assert token in src, f"Missing UI token: {token}"
