"""Tests for per-video Google Drive bundle upload (MP4 + thumbnail + caption/hashtags + Muse meta.json),
atomic Drive folder trash on full delete, and UI folder link visibility.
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
import vault_manager


def test_upload_studio_video_to_drive_creates_video_folder_with_full_bundle(tmp_path, monkeypatch):
    output_dir = tmp_path / "output"
    final_dir = output_dir / "final"
    vid_dir = final_dir / "reup" / "hay_ho_moi_ngay" / "2026-12-09_15h50_clip"
    vid_dir.mkdir(parents=True, exist_ok=True)

    mp4_name = "2026-12-09_15h50_clip.mp4"
    rel_vid = f"reup/hay_ho_moi_ngay/2026-12-09_15h50_clip/{mp4_name}"
    (vid_dir / mp4_name).write_bytes(b"mp4-binary-data")
    (vid_dir / "thumbnail.jpg").write_bytes(b"jpg-binary-data")
    (vid_dir / "caption.txt").write_text(
        "Mấy bà nhớ vệ sinh máy giặt định kỳ nha!\n\n#meohay #vesinhmaygiat #genz",
        encoding="utf-8",
    )
    (vid_dir / "meta.json").write_text(
        json.dumps({
            "folder": "reup/hay_ho_moi_ngay/2026-12-09_15h50_clip",
            "vault": "reup",
            "profile_slug": "hay_ho_moi_ngay",
            "profile_name": "Hay Ho Mỗi Ngày",
            "title": "VỆ SINH MÁY GIẶT",
            "duration_sec": 45.2,
            "video_file": mp4_name,
            "thumbnail_file": "thumbnail.jpg",
            "caption_file": "caption.txt",
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    registry_path = output_dir / "published_registry.json"

    tok_resp = MagicMock(status_code=200, json=lambda: {"accessToken": "tok-123", "folderId": "root_fld"})
    reg_resp = MagicMock(status_code=201, json=lambda: {"id": "media-77"})
    monkeypatch.setattr(gdrive_uploader.requests, "get", lambda *a, **k: tok_resp)
    monkeypatch.setattr(gdrive_uploader.requests, "post", lambda *a, **k: reg_resp)

    folder_calls = []

    def _fake_ensure(token, parent_id, name, session=None):
        folder_calls.append((parent_id, name))
        return f"fld_{len(folder_calls)}_{name}"

    monkeypatch.setattr(gdrive_uploader, "ensure_drive_subfolder", _fake_ensure)

    uploaded = []

    def _fake_resumable(*, file_path, access_token, folder_id=None, drive_name=None, mime_type="video/mp4", **kw):
        content = Path(file_path).read_bytes()
        fid = f"id_{drive_name}"
        uploaded.append({
            "drive_name": drive_name,
            "folder_id": folder_id,
            "mime_type": mime_type,
            "content": content,
            "id": fid,
        })
        return {"id": fid}

    monkeypatch.setattr(gdrive_uploader, "resumable_upload_to_drive", _fake_resumable)

    res = gdrive_uploader.upload_studio_video_to_drive(
        file_name=rel_vid,
        final_dir=final_dir,
        registry_path=registry_path,
        api_base="https://api.example/api",
        auth_headers={"Authorization": "Bearer jwt"},
        delete_local=False,
        upload_bundle=True,
        create_video_subfolder=True,
    )

    # Folder hierarchy: root -> 06_Approved -> Reup -> Hay Ho Mỗi Ngày -> 2026-12-09_15h50_clip
    assert folder_calls == [
        ("root_fld", "06_Approved"),
        ("fld_1_06_Approved", "Reup"),
        ("fld_2_Reup", "Hay Ho Mỗi Ngày"),
        ("fld_3_Hay Ho Mỗi Ngày", "2026-12-09_15h50_clip"),
    ]
    expected_vid_fld = "fld_4_2026-12-09_15h50_clip"

    # All 4 bundle files landed inside the EXACT per-video Drive folder!
    assert [u["drive_name"] for u in uploaded] == [mp4_name, "thumbnail.jpg", "caption.txt", "meta.json"]
    assert all(u["folder_id"] == expected_vid_fld for u in uploaded)

    # Verify uploaded meta.json is Muse-ready with parsed caption/hashtags + Drive links
    meta_uploaded = json.loads(uploaded[3]["content"].decode("utf-8"))
    assert meta_uploaded["title"] == "VỆ SINH MÁY GIẶT"
    assert meta_uploaded["caption_text"] == "Mấy bà nhớ vệ sinh máy giặt định kỳ nha!"
    assert meta_uploaded["hashtags"] == ["#meohay", "#vesinhmaygiat", "#genz"]
    assert meta_uploaded["drive"]["folder_id"] == expected_vid_fld
    assert meta_uploaded["drive"]["video_file_id"] == f"id_{mp4_name}"
    assert meta_uploaded["drive"]["thumbnail_file_id"] == "id_thumbnail.jpg"
    assert meta_uploaded["drive"]["caption_file_id"] == "id_caption.txt"

    # Returned summary + saved drive_meta.json + published_registry.json
    assert res["driveVideoFolderId"] == expected_vid_fld
    assert res["driveFolderUrl"] == f"https://drive.google.com/drive/folders/{expected_vid_fld}"
    assert res["bundleFiles"] == [mp4_name, "thumbnail.jpg", "caption.txt", "meta.json"]

    dm = json.loads((vid_dir / "drive_meta.json").read_text(encoding="utf-8"))
    assert dm["driveVideoFolderId"] == expected_vid_fld
    assert dm["driveFolderUrl"] == f"https://drive.google.com/drive/folders/{expected_vid_fld}"

    # scan_vault_videos exposes drive_folder_url & drive_folder_id
    scanned = vault_manager.scan_vault_videos(final_dir, vault="reup", include_lifecycle=False)
    assert len(scanned) == 1
    assert scanned[0]["drive_folder_id"] == expected_vid_fld
    assert scanned[0]["drive_folder_url"] == f"https://drive.google.com/drive/folders/{expected_vid_fld}"


def test_full_delete_trashes_entire_video_bundle_folder_atomically(tmp_path, monkeypatch):
    output_dir = tmp_path / "output"
    final_dir = output_dir / "final"
    vid_dir = final_dir / "reup" / "hay_ho" / "2026-12-09_bundle"
    vid_dir.mkdir(parents=True, exist_ok=True)
    rel_vid = "reup/hay_ho/2026-12-09_bundle/2026-12-09_bundle.mp4"
    (vid_dir / "2026-12-09_bundle.mp4").write_bytes(b"mp4")
    (vid_dir / "drive_meta.json").write_text(
        json.dumps({
            "fileName": rel_vid,
            "driveFileId": "vid_file_1",
            "driveVideoFolderId": "vid_folder_99",
            "driveFolderUrl": "https://drive.google.com/drive/folders/vid_folder_99",
        }),
        encoding="utf-8",
    )

    trashed_ids = []
    monkeypatch.setattr(
        gdrive_uploader,
        "trash_drive_file",
        lambda *, file_id, **kw: trashed_ids.append(file_id) or {"trashed": True, "file_id": file_id},
    )

    res = vault_manager.delete_vault_video(
        final_dir,
        rel_video=rel_vid,
        folder="reup/hay_ho/2026-12-09_bundle",
        delete_drive=True,
        sync_db=False,
        registry_path=output_dir / "video_lifecycle_registry.json",
    )
    assert res["deleted"] is True
    assert res["drive_trashed"] is True
    # Must trash the whole bundle folder ID so MP4 + thumb + caption + meta.json are deleted together!
    assert trashed_ids == ["vid_folder_99"]


def test_app_ui_shows_drive_folder_link_tokens():
    src = Path(app_ui.__file__).read_text(encoding="utf-8")
    assert "drive_folder_url" in src
    assert "Thư mục Drive" in src
