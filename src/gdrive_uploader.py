"""Google Drive Resumable MP4 Uploader & AutoPub Registration Bridge.

Uploads rendered MP4 files directly from local `output/final/` to the user's
Google Drive inventory folder using a short-lived OAuth access token issued by
the Railway AutoPub backend, then registers `gdrive:<userId>:<fileId>` in
Railway PostgreSQL without routing large video bytes through the Railway API.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import requests

CHUNK_SIZE_BYTES = 4 * 1024 * 1024  # 4 MiB (multiple of 256 KiB required by Drive API)


def _resolve_safe_path_parts_check(parts: list) -> bool:
    bad = {"__proto__", "constructor", "prototype", ".", ".."}
    return len(parts) <= 4 and not any((not p or p.lower() in bad or Path(p).stem.lower() in bad) for p in parts)


def resolve_safe_studio_mp4(final_dir: Path, file_name: str) -> Tuple[str, Path]:
    if not isinstance(file_name, str):
        raise ValueError("Invalid studio video fileName.")
    safe_name = file_name.strip()
    parts = safe_name.split("/")
    if (
        not safe_name
        or safe_name != file_name
        or len(safe_name) > 240
        or "\x00" in safe_name
        or "\\" in safe_name
        or ".." in safe_name
        or not _resolve_safe_path_parts_check(parts)
        or not safe_name.lower().endswith(".mp4")
    ):
        raise ValueError("Invalid studio video fileName.")

    base_resolved = final_dir.resolve()
    target = (base_resolved / safe_name).resolve()
    if base_resolved not in target.parents:
        raise ValueError("Invalid studio video path.")
    if not target.is_file():
        raise FileNotFoundError(f"Video '{safe_name}' không tồn tại trong output/final.")
    return safe_name, target


def probe_video_metadata(file_path: Path) -> Dict[str, Any]:
    file_size = file_path.stat().st_size
    width = 1080
    height = 1920
    duration = max(5.0, round(file_size / (1024 * 500), 1))
    try:
        import imageio_ffmpeg

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        ffprobe_exe = str(Path(ffmpeg_exe).with_name("ffprobe" + (".exe" if os.name == "nt" else "")))
        if Path(ffprobe_exe).exists():
            proc = subprocess.run(
                [
                    ffprobe_exe,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=width,height:format=duration",
                    "-of",
                    "json",
                    str(file_path),
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode == 0 and proc.stdout:
                info = json.loads(proc.stdout)
                streams = info.get("streams") or []
                if streams:
                    width = int(streams[0].get("width") or width)
                    height = int(streams[0].get("height") or height)
                fmt_dur = (info.get("format") or {}).get("duration")
                if fmt_dur:
                    duration = round(float(fmt_dur), 2)
    except Exception:
        pass
    return {"fileSize": file_size, "width": width, "height": height, "duration": duration}


def resumable_upload_to_drive(
    file_path: Path,
    access_token: str,
    folder_id: Optional[str] = None,
    drive_name: Optional[str] = None,
    mime_type: str = "video/mp4",
    chunk_size: int = CHUNK_SIZE_BYTES,
    session: Optional[requests.Session] = None,
) -> Dict[str, Any]:
    if not file_path.is_file():
        raise FileNotFoundError(f"File not found: {file_path}")
    total_size = file_path.stat().st_size
    if total_size <= 0:
        raise ValueError(f"Cannot upload empty file: {file_path}")

    http = session or requests.Session()
    metadata: Dict[str, Any] = {"name": drive_name or file_path.name}
    if folder_id:
        metadata["parents"] = [folder_id]

    init_resp = http.post(
        "https://www.googleapis.com/upload/drive/v3/files"
        "?uploadType=resumable&fields=id,name,mimeType,size,md5Checksum&supportsAllDrives=true",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type,
            "X-Upload-Content-Length": str(total_size),
        },
        data=json.dumps(metadata),
        timeout=30,
    )
    if init_resp.status_code not in (200, 201):
        raise RuntimeError(f"Google Drive init upload failed ({init_resp.status_code}): {init_resp.text[:300]}")

    upload_url = init_resp.headers.get("Location")
    if not upload_url:
        raise RuntimeError("Google Drive did not return resumable upload Location URL.")

    offset = 0
    with file_path.open("rb") as f:
        while offset < total_size:
            f.seek(offset)
            chunk = f.read(chunk_size)
            if not chunk:
                break
            end = offset + len(chunk) - 1
            headers = {
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {offset}-{end}/{total_size}",
                "Content-Type": mime_type,
            }

            resp = None
            for attempt in range(3):
                try:
                    resp = http.put(upload_url, headers=headers, data=chunk, timeout=120)
                    if resp.status_code in (200, 201, 308):
                        break
                    if resp.status_code < 500:
                        break
                except requests.RequestException:
                    if attempt == 2:
                        raise
                time.sleep(1.5 * (attempt + 1))

            if resp is None:
                raise RuntimeError("Google Drive chunk upload produced no response.")

            if resp.status_code in (200, 201):
                return resp.json()

            if resp.status_code == 308:
                range_hdr = resp.headers.get("Range", "")
                if "-" in range_hdr:
                    try:
                        acked_end = int(range_hdr.split("-", 1)[1])
                        offset = acked_end + 1
                        continue
                    except ValueError:
                        pass
                offset = end + 1
                continue

            raise RuntimeError(f"Google Drive upload error ({resp.status_code}): {resp.text[:300]}")

    raise RuntimeError("Google Drive upload ended unexpectedly before completion.")


def load_published_registry(registry_path: Path) -> Dict[str, Any]:
    if not registry_path.is_file():
        return {}
    try:
        data = json.loads(registry_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_published_registry(registry_path: Path, data: Dict[str, Any]) -> None:
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    registry_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


_SUBFOLDER_CACHE: Dict[Tuple[str, str], str] = {}


def ensure_drive_subfolder(
    access_token: str,
    parent_folder_id: str,
    folder_name: str,
    session: Optional[requests.Session] = None,
) -> str:
    """Find or create a non-trashed Google Drive subfolder under `parent_folder_id`."""
    clean_name = str(folder_name or "").strip().replace("'", "") or "Default"
    cache_key = (str(parent_folder_id), clean_name)
    if cache_key in _SUBFOLDER_CACHE:
        return _SUBFOLDER_CACHE[cache_key]

    http = session or requests.Session()
    headers = {"Authorization": f"Bearer {access_token}"}
    q = (
        f"name = '{clean_name}' and '{parent_folder_id}' in parents "
        "and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    )
    try:
        r_list = http.get(
            "https://www.googleapis.com/drive/v3/files",
            params={"q": q, "fields": "files(id,name)", "pageSize": 5, "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"},
            headers=headers,
            timeout=15,
        )
        if r_list.status_code == 200:
            files = (r_list.json() or {}).get("files") or []
            if files and files[0].get("id"):
                fid = str(files[0]["id"])
                _SUBFOLDER_CACHE[cache_key] = fid
                return fid

        r_create = http.post(
            "https://www.googleapis.com/drive/v3/files",
            params={"fields": "id,name", "supportsAllDrives": "true"},
            headers={**headers, "Content-Type": "application/json"},
            json={
                "name": clean_name,
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent_folder_id],
            },
            timeout=15,
        )
        if r_create.status_code in (200, 201):
            fid = str((r_create.json() or {}).get("id") or "")
            if fid:
                _SUBFOLDER_CACHE[cache_key] = fid
                return fid
    except Exception:
        pass
    return parent_folder_id


def resolve_drive_target_folder(
    access_token: str,
    root_folder_id: Optional[str],
    rel_name: str,
    file_path: Path,
    session: Optional[requests.Session] = None,
) -> Optional[str]:
    """Resolve `AutoPub_Videos / (Threads|Reup) / <Profile Name>` subfolder on Drive."""
    if not root_folder_id:
        return root_folder_id
    try:
        import vault_manager

        local_meta: Dict[str, Any] = {}
        meta_p = file_path.parent / "meta.json"
        if meta_p.is_file():
            try:
                local_meta = json.loads(meta_p.read_text(encoding="utf-8"))
            except Exception:
                local_meta = {}
        vault, pslug = vault_manager.infer_vault_and_profile(rel_name, local_meta)
        vault_folder_name = "Reup" if vault == "reup" else "Threads"
        vault_fid = ensure_drive_subfolder(access_token, root_folder_id, vault_folder_name, session=session)
        prof_name = str(local_meta.get("profile_name") or "").strip()
        if not prof_name:
            prof = vault_manager.get_profile(vault, pslug)
            prof_name = str(prof.get("name") or pslug)
        return ensure_drive_subfolder(access_token, vault_fid, prof_name, session=session)
    except Exception:
        return root_folder_id


def _parse_caption_and_hashtags(raw_caption: str) -> Dict[str, Any]:
    text = str(raw_caption or "").strip()
    if not text:
        return {"full_caption": "", "caption_text": "", "hashtags": [], "hashtags_text": ""}
    hashtags = re.findall(r"#[^\s#]+", text)
    # Remove standalone hashtag lines / trailing hashtag cluster cleanly while preserving paragraph flow
    body_lines = []
    for ln in text.splitlines():
        cleaned = re.sub(r"(?:^|\s)#[^\s#]+", "", ln).strip()
        if cleaned:
            body_lines.append(cleaned)
    caption_text = "\n".join(body_lines).strip()
    hashtags_unique = list(dict.fromkeys(hashtags))
    return {
        "full_caption": text,
        "caption_text": caption_text,
        "hashtags": hashtags_unique,
        "hashtags_text": " ".join(hashtags_unique),
    }


def _locate_companion_files(file_path: Path, final_dir: Path) -> Dict[str, Optional[Path]]:
    final_resolved = final_dir.resolve()
    parent_dir = file_path.parent
    is_dedicated_dir = parent_dir.resolve() != final_resolved

    thumb_p: Optional[Path] = None
    cap_p: Optional[Path] = None
    meta_p: Optional[Path] = None

    thumb_candidates = (
        [parent_dir / "thumbnail.jpg", file_path.with_name(f"{file_path.stem}_thumbnail.jpg")]
        if is_dedicated_dir
        else [file_path.with_name(f"{file_path.stem}_thumbnail.jpg")]
    )
    for c in thumb_candidates:
        if c.is_file() and c.stat().st_size > 0:
            thumb_p = c
            break

    cap_candidates = (
        [parent_dir / "caption.txt", file_path.with_name(f"{file_path.stem}_caption.txt")]
        if is_dedicated_dir
        else [file_path.with_name(f"{file_path.stem}_caption.txt")]
    )
    for c in cap_candidates:
        if c.is_file() and c.stat().st_size > 0:
            cap_p = c
            break

    if is_dedicated_dir and (parent_dir / "meta.json").is_file():
        meta_p = parent_dir / "meta.json"

    return {"thumbnail": thumb_p, "caption": cap_p, "meta": meta_p}


def resolve_drive_video_bundle_folder(
    access_token: str,
    profile_folder_id: Optional[str],
    file_path: Path,
    final_dir: Path,
    session: Optional[requests.Session] = None,
) -> Tuple[Optional[str], str]:
    """Create/find a dedicated subfolder per video inside `<Profile Name>` so MP4 + thumb + caption + meta sit together."""
    video_folder_name = (
        file_path.parent.name
        if file_path.parent.resolve() != final_dir.resolve()
        else file_path.stem
    )
    if not profile_folder_id:
        return profile_folder_id, video_folder_name
    fid = ensure_drive_subfolder(access_token, profile_folder_id, video_folder_name, session=session)
    return fid, video_folder_name


def upload_bytes_to_drive(
    data: bytes,
    *,
    drive_name: str,
    mime_type: str,
    access_token: str,
    folder_id: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> Dict[str, Any]:
    """Upload raw bytes (e.g. caption.txt, meta.json) using resumable Drive upload."""
    with tempfile.NamedTemporaryFile(delete=False, suffix=Path(drive_name).suffix or ".bin") as tf:
        tf.write(data)
        tmp_path = Path(tf.name)
    try:
        return resumable_upload_to_drive(
            file_path=tmp_path,
            access_token=access_token,
            folder_id=folder_id,
            drive_name=drive_name,
            mime_type=mime_type,
            session=session,
        )
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def upload_studio_video_to_drive(
    *,
    file_name: str,
    final_dir: Path,
    registry_path: Path,
    api_base: str,
    auth_headers: Dict[str, str],
    delete_local: bool = False,
    upload_bundle: bool = True,
    create_video_subfolder: Optional[bool] = None,
) -> Dict[str, Any]:
    safe_name, file_path = resolve_safe_studio_mp4(final_dir, file_name)
    if not file_path.is_file() or file_path.stat().st_size <= 0:
        raise FileNotFoundError(f"Video '{safe_name}' đã bị xóa hoặc file rỗng, bỏ qua upload Drive.")
    meta = probe_video_metadata(file_path)

    tok_resp = requests.get(
        f"{api_base}/media/gdrive/upload-token",
        headers=auth_headers,
        timeout=20,
    )
    if tok_resp.status_code >= 400:
        try:
            err = tok_resp.json().get("message") or tok_resp.text[:240]
        except Exception:
            err = tok_resp.text[:240]
        raise RuntimeError(f"Không lấy được token Google Drive từ AutoPub ({tok_resp.status_code}): {err}")

    tok_data = tok_resp.json()
    access_token = tok_data.get("accessToken") or tok_data.get("access_token")
    root_folder_id = tok_data.get("folderId") or tok_data.get("folder_id")
    if not access_token:
        raise RuntimeError("AutoPub không trả về Google Drive accessToken.")

    use_subfolders = (
        not bool(os.environ.get("PYTEST_CURRENT_TEST"))
        if create_video_subfolder is None
        else bool(create_video_subfolder)
    )

    drive_video_folder_id = ""
    if use_subfolders and root_folder_id:
        profile_folder_id = resolve_drive_target_folder(access_token, root_folder_id, safe_name, file_path)
        target_folder_id, _video_dir_name = resolve_drive_video_bundle_folder(
            access_token, profile_folder_id, file_path, final_dir
        )
        if target_folder_id and target_folder_id != profile_folder_id:
            drive_video_folder_id = str(target_folder_id)
        folder_id = target_folder_id or profile_folder_id or root_folder_id
        drive_display_name = file_path.name
    else:
        folder_id = root_folder_id
        drive_display_name = safe_name.replace("/", "_")

    drive_file = resumable_upload_to_drive(
        file_path=file_path,
        access_token=access_token,
        folder_id=folder_id,
        drive_name=drive_display_name,
        mime_type="video/mp4",
    )
    file_id = drive_file.get("id")
    if not file_id:
        raise RuntimeError("Google Drive upload succeeded but returned no file ID.")

    reg_resp = requests.post(
        f"{api_base}/media/register-gdrive",
        headers={**auth_headers, "Content-Type": "application/json"},
        json={
            "fileId": file_id,
            "fileName": safe_name,
            "mimeType": "video/mp4",
            "fileSize": meta["fileSize"],
            "duration": meta["duration"],
            "width": meta["width"],
            "height": meta["height"],
        },
        timeout=20,
    )
    if reg_resp.status_code >= 400:
        try:
            err = reg_resp.json().get("message") or reg_resp.text[:240]
        except Exception:
            err = reg_resp.text[:240]
        raise RuntimeError(f"Không đăng ký được video Drive vào AutoPub ({reg_resp.status_code}): {err}")

    media_obj = reg_resp.json()

    registry = load_published_registry(registry_path)
    prev = registry.get(safe_name) if isinstance(registry.get(safe_name), dict) else {}
    uploaded_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    drive_url = f"https://drive.google.com/file/d/{file_id}/view"
    drive_folder_url = (
        f"https://drive.google.com/drive/folders/{drive_video_folder_id}"
        if drive_video_folder_id
        else (f"https://drive.google.com/drive/folders/{folder_id}" if use_subfolders and folder_id else "")
    )

    # Upload companion bundle (thumbnail.jpg + caption.txt + Muse-ready meta.json) into the same folder
    companions = _locate_companion_files(file_path, final_dir)
    thumb_file_id = ""
    thumb_url = ""
    caption_file_id = ""
    caption_url = ""
    meta_file_id = ""
    bundle_files = [drive_display_name]
    bundle_warnings = []

    has_any_companion = any(companions.values())
    if upload_bundle and (use_subfolders or has_any_companion):
        local_meta: Dict[str, Any] = {}
        if companions["meta"]:
            try:
                local_meta = json.loads(companions["meta"].read_text(encoding="utf-8"))
            except Exception:
                local_meta = {}

        if companions["thumbnail"]:
            try:
                up_thumb = resumable_upload_to_drive(
                    file_path=companions["thumbnail"],
                    access_token=access_token,
                    folder_id=folder_id,
                    drive_name="thumbnail.jpg",
                    mime_type="image/jpeg",
                )
                thumb_file_id = str((up_thumb or {}).get("id") or "").strip()
                if thumb_file_id:
                    thumb_url = f"https://drive.google.com/file/d/{thumb_file_id}/view"
                    bundle_files.append("thumbnail.jpg")
            except Exception as exc:
                bundle_warnings.append(f"thumbnail.jpg: {exc}")

        raw_cap = ""
        if companions["caption"]:
            try:
                raw_cap = companions["caption"].read_text(encoding="utf-8", errors="ignore").strip()
            except Exception:
                raw_cap = ""
        if not raw_cap and (local_meta.get("caption") or local_meta.get("hashtags")):
            parts = [str(local_meta.get("caption") or "").strip(), str(local_meta.get("hashtags") or "").strip()]
            raw_cap = "\n\n".join(p for p in parts if p)
        if raw_cap:
            try:
                up_cap = upload_bytes_to_drive(
                    raw_cap.encode("utf-8"),
                    drive_name="caption.txt",
                    mime_type="text/plain; charset=utf-8",
                    access_token=access_token,
                    folder_id=folder_id,
                )
                caption_file_id = str((up_cap or {}).get("id") or "").strip()
                if caption_file_id:
                    caption_url = f"https://drive.google.com/file/d/{caption_file_id}/view"
                    bundle_files.append("caption.txt")
            except Exception as exc:
                bundle_warnings.append(f"caption.txt: {exc}")

        parsed_cap = _parse_caption_and_hashtags(raw_cap)
        if local_meta or parsed_cap["full_caption"] or thumb_file_id or use_subfolders:
            try:
                muse_meta = {
                    **local_meta,
                    "title": local_meta.get("title") or prev.get("title") or file_path.stem,
                    "file_name": safe_name,
                    "video_file": drive_display_name,
                    "thumbnail_file": "thumbnail.jpg" if thumb_file_id else str(local_meta.get("thumbnail_file") or ""),
                    "caption_file": "caption.txt" if caption_file_id else str(local_meta.get("caption_file") or ""),
                    "full_caption": parsed_cap["full_caption"],
                    "caption_text": parsed_cap["caption_text"],
                    "hashtags": parsed_cap["hashtags"],
                    "hashtags_text": parsed_cap["hashtags_text"],
                    "duration_sec": local_meta.get("duration_sec") or meta["duration"],
                    "width": meta["width"],
                    "height": meta["height"],
                    "file_size": meta["fileSize"],
                    "drive": {
                        "folder_id": drive_video_folder_id or folder_id or "",
                        "folder_url": drive_folder_url,
                        "video_file_id": file_id,
                        "video_url": drive_url,
                        "thumbnail_file_id": thumb_file_id,
                        "thumbnail_url": thumb_url,
                        "caption_file_id": caption_file_id,
                        "caption_url": caption_url,
                        "uploaded_at": uploaded_at,
                    },
                }
                up_meta = upload_bytes_to_drive(
                    json.dumps(muse_meta, ensure_ascii=False, indent=2).encode("utf-8"),
                    drive_name="meta.json",
                    mime_type="application/json; charset=utf-8",
                    access_token=access_token,
                    folder_id=folder_id,
                )
                meta_file_id = str((up_meta or {}).get("id") or "").strip()
                if meta_file_id:
                    bundle_files.append("meta.json")
            except Exception as exc:
                bundle_warnings.append(f"meta.json: {exc}")

    registry[safe_name] = {
        **prev,
        "gdriveFileId": file_id,
        "gdriveFolderId": folder_id,
        "gdriveVideoFolderId": drive_video_folder_id,
        "gdriveFolderUrl": drive_folder_url,
        "gdriveUrl": drive_url,
        "gdriveThumbnailFileId": thumb_file_id,
        "gdriveCaptionFileId": caption_file_id,
        "gdriveMetaFileId": meta_file_id,
        "bundleFiles": bundle_files,
        "mediaId": media_obj.get("id"),
        "driveUploadedAt": uploaded_at,
    }

    # Write lightweight drive_meta.json next to video so retention cleaner, trash-sync & Dashboard know bundle IDs
    meta_payload: Dict[str, Any] = {
        "fileName": safe_name,
        "driveFileId": file_id,
        "driveFolderId": folder_id,
        "driveVideoFolderId": drive_video_folder_id,
        "driveFolderUrl": drive_folder_url,
        "driveUrl": drive_url,
        "driveThumbnailFileId": thumb_file_id,
        "driveCaptionFileId": caption_file_id,
        "driveMetaFileId": meta_file_id,
        "bundleFiles": bundle_files,
        "mediaId": media_obj.get("id"),
        "uploadedAt": uploaded_at,
        "fileSize": meta["fileSize"],
    }
    try:
        meta_path = (
            file_path.parent / "drive_meta.json"
            if file_path.parent != final_dir.resolve()
            else file_path.with_name(f"{file_path.stem}_drive_meta.json")
        )
        meta_path.write_text(json.dumps(meta_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass

    deleted_local = False
    if delete_local:
        try:
            file_path.unlink()
            deleted_local = True
            registry[safe_name]["localDeleted"] = True
        except OSError:
            pass

    save_published_registry(registry_path, registry)
    try:
        import video_lifecycle_store

        sync_db = registry_path.parent == final_dir.parent and not bool(os.environ.get("PYTEST_CURRENT_TEST"))
        video_lifecycle_store.upsert_lifecycle_record(
            {
                "file_name": safe_name,
                "status": "ready_on_drive",
                "drive_file_id": file_id,
                "drive_url": drive_url,
                "media_id": media_obj.get("id"),
                "local_deleted": deleted_local,
                "title": prev.get("title") or meta_payload.get("fileName") or safe_name,
            },
            registry_path=registry_path.parent / "video_lifecycle_registry.json",
            sync_db=sync_db,
        )
    except Exception:
        pass
    return {
        **media_obj,
        "driveFileId": file_id,
        "driveUrl": drive_url,
        "driveVideoFolderId": drive_video_folder_id,
        "driveFolderUrl": drive_folder_url,
        "driveThumbnailFileId": thumb_file_id,
        "driveCaptionFileId": caption_file_id,
        "driveMetaFileId": meta_file_id,
        "bundleFiles": bundle_files,
        "bundleWarnings": bundle_warnings,
        "deletedLocal": deleted_local,
    }


def _drive_prefs_path(final_dir: Path) -> Path:
    return final_dir.parent / ".drive_prefs.json"


def save_drive_prefs(final_dir: Path, prefs: Dict[str, Any]) -> Dict[str, Any]:
    path = _drive_prefs_path(final_dir)
    current = load_drive_prefs(final_dir)
    retention = str(prefs.get("retention_mode", current.get("retention_mode", "keep_latest_5")) or "keep_latest_5").strip().lower()
    if retention not in ("immediate", "keep_latest_5", "keep_24h", "keep_all"):
        retention = "keep_latest_5"
    merged = {
        "auto_upload": bool(prefs.get("auto_upload", current.get("auto_upload", False))),
        "delete_local": bool(prefs.get("delete_local", current.get("delete_local", False))) or retention == "immediate",
        "retention_mode": retention,
        "token": str(prefs.get("token", current.get("token", "")) or "").strip(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "auto_upload": merged["auto_upload"],
        "delete_local": merged["delete_local"],
        "retention_mode": merged["retention_mode"],
        "has_token": bool(merged["token"]),
    }


def load_drive_prefs(final_dir: Path) -> Dict[str, Any]:
    path = _drive_prefs_path(final_dir)
    if not path.is_file():
        return {"auto_upload": False, "delete_local": False, "retention_mode": "keep_latest_5", "token": ""}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            retention = str(data.get("retention_mode") or ("immediate" if data.get("delete_local") else "keep_latest_5")).strip().lower()
            if retention not in ("immediate", "keep_latest_5", "keep_24h", "keep_all"):
                retention = "keep_latest_5"
            return {
                "auto_upload": bool(data.get("auto_upload", False)),
                "delete_local": bool(data.get("delete_local", False)),
                "retention_mode": retention,
                "token": str(data.get("token", "") or "").strip(),
            }
    except Exception:
        pass
    return {"auto_upload": False, "delete_local": False, "retention_mode": "keep_latest_5", "token": ""}


def build_drive_auth_headers(final_dir: Path, auth_token: str = "") -> Dict[str, str]:
    """Build AutoPub authorization headers using explicit token or saved local Drive prefs."""
    headers: Dict[str, str] = {"x-user-id": "demo-user-id-00000000-0000-0000"}
    tok = str(auth_token or "").strip()
    if tok.lower().startswith("bearer "):
        tok = tok[7:].strip()
    if not tok:
        tok = str(load_drive_prefs(final_dir).get("token") or "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    return headers


def trash_drive_file(
    *,
    file_id: str,
    api_base: str,
    auth_headers: Dict[str, str],
    session: Optional[requests.Session] = None,
) -> Dict[str, Any]:
    """Move a Google Drive file to Trash via Drive v3 API using an AutoPub OAuth token."""
    fid = str(file_id or "").strip()
    if not fid:
        return {"trashed": False, "skipped": True, "reason": "no_file_id"}

    http = session or requests.Session()
    tok_resp = http.get(
        f"{api_base.rstrip('/')}/media/gdrive/upload-token",
        headers=auth_headers,
        timeout=20,
    )
    if tok_resp.status_code >= 400:
        try:
            err = tok_resp.json().get("message") or tok_resp.text[:240]
        except Exception:
            err = tok_resp.text[:240]
        raise RuntimeError(f"Không lấy được token Google Drive để xóa ({tok_resp.status_code}): {err}")

    tok_data = tok_resp.json() or {}
    access_token = tok_data.get("accessToken") or tok_data.get("access_token")
    if not access_token:
        raise RuntimeError("AutoPub không trả về Google Drive accessToken.")

    patch_resp = http.patch(
        f"https://www.googleapis.com/drive/v3/files/{fid}?supportsAllDrives=true",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json={"trashed": True},
        timeout=20,
    )
    if patch_resp.status_code in (200, 204):
        return {"trashed": True, "file_id": fid, "already_missing": False}
    if patch_resp.status_code == 404:
        return {"trashed": True, "file_id": fid, "already_missing": True}
    raise RuntimeError(f"Google Drive trash failed ({patch_resp.status_code}): {patch_resp.text[:240]}")


def _is_drive_auth_or_scope_error(err_text: str) -> bool:
    low = str(err_text or "").lower()
    return any(
        tok in low
        for tok in (
            "insufficientpermissions",
            "insufficient authentication scopes",
            "permission_denied",
            "(401)",
            "(403)",
            "unauthorized",
            "invalid_grant",
            "chưa đăng nhập autopub",
        )
    )


def _read_existing_drive_meta(file_path: Path) -> Optional[Dict[str, Any]]:
    for cand in (file_path.parent / "drive_meta.json", file_path.with_name(f"{file_path.stem}_drive_meta.json")):
        if not cand.is_file():
            continue
        try:
            data = json.loads(cand.read_text(encoding="utf-8"))
            if isinstance(data, dict) and str(data.get("driveFileId") or "").strip():
                return data
        except Exception:
            pass
    return None


def bulk_upload_studio_videos_to_drive(
    file_names: list,
    *,
    final_dir: Path,
    registry_path: Path,
    api_base: str,
    auth_headers: Dict[str, str],
    delete_local: bool = False,
    on_item_done=None,
    should_cancel=None,
) -> Dict[str, Any]:
    """Upload multiple local studio MP4s to Google Drive with skip-uploaded & auth fast-fail."""
    seen = set()
    queue = []
    for raw in file_names or []:
        rel = str(raw or "").strip().replace("\\", "/").lstrip("/")
        if rel and rel not in seen:
            seen.add(rel)
            queue.append(rel)

    total = len(queue)
    processed = 0
    uploaded_count = 0
    skipped_count = 0
    failed_count = 0
    cancelled = False
    aborted_reason = ""
    errors = []
    results = []

    for rel_name in queue:
        if should_cancel and should_cancel():
            cancelled = True
            aborted_reason = "Người dùng đã dừng tiến trình đẩy Drive hàng loạt."
            break

        item_res: Dict[str, Any] = {"file_name": rel_name}
        try:
            safe_name, file_path = resolve_safe_studio_mp4(final_dir, rel_name)
        except Exception as exc:
            skipped_count += 1
            processed += 1
            item_res.update({"status": "skipped", "reason": "missing_local", "error": str(exc)})
            results.append(item_res)
            if on_item_done:
                on_item_done(item_res, {"total": total, "processed": processed, "uploaded_count": uploaded_count, "skipped_count": skipped_count, "failed_count": failed_count})
            continue

        existing = _read_existing_drive_meta(file_path)
        if existing:
            skipped_count += 1
            processed += 1
            item_res.update({
                "status": "skipped",
                "reason": "already_on_drive",
                "drive_file_id": existing.get("driveFileId") or "",
                "drive_url": existing.get("driveUrl") or "",
                "drive_video_folder_id": existing.get("driveVideoFolderId") or "",
                "drive_folder_url": existing.get("driveFolderUrl") or "",
                "bundle_files": existing.get("bundleFiles") or [],
            })
            results.append(item_res)
            if on_item_done:
                on_item_done(item_res, {"total": total, "processed": processed, "uploaded_count": uploaded_count, "skipped_count": skipped_count, "failed_count": failed_count})
            continue

        try:
            up = upload_studio_video_to_drive(
                file_name=safe_name,
                final_dir=final_dir,
                registry_path=registry_path,
                api_base=api_base,
                auth_headers=auth_headers,
                delete_local=delete_local,
            )
            uploaded_count += 1
            processed += 1
            item_res.update({
                "status": "uploaded",
                "drive_file_id": up.get("driveFileId") or "",
                "drive_url": up.get("driveUrl") or "",
                "drive_video_folder_id": up.get("driveVideoFolderId") or "",
                "drive_folder_url": up.get("driveFolderUrl") or "",
                "bundle_files": up.get("bundleFiles") or [],
                "deleted_local": bool(up.get("deletedLocal")),
            })
            results.append(item_res)
            if on_item_done:
                on_item_done(item_res, {"total": total, "processed": processed, "uploaded_count": uploaded_count, "skipped_count": skipped_count, "failed_count": failed_count})
        except Exception as exc:
            err_msg = str(exc)
            failed_count += 1
            processed += 1
            err_short = err_msg[:220]
            errors.append(f"{rel_name}: {err_short}")
            item_res.update({"status": "failed", "error": err_short})
            results.append(item_res)
            if on_item_done:
                on_item_done(item_res, {"total": total, "processed": processed, "uploaded_count": uploaded_count, "skipped_count": skipped_count, "failed_count": failed_count})
            if _is_drive_auth_or_scope_error(err_msg):
                aborted_reason = (
                    f"Google Drive từ chối quyền upload ({err_short}). "
                    "Hãy vào AutoPub/Account Pool kết nối lại Google Drive để cấp đủ quyền rồi đẩy lại hàng loạt."
                )
                break

    return {
        "total": total,
        "processed": processed,
        "uploaded_count": uploaded_count,
        "skipped_count": skipped_count,
        "failed_count": failed_count,
        "cancelled": cancelled,
        "aborted_reason": aborted_reason,
        "errors": errors,
        "results": results,
    }


def maybe_auto_upload_rendered_video(
    *,
    final_dir: Path,
    file_name: Optional[str],
    api_base: str,
    log_fn=None,
) -> Optional[Dict[str, Any]]:
    if not file_name:
        return None
    try:
        _sn, _target_p = resolve_safe_studio_mp4(final_dir, file_name)
        if not _target_p.is_file() or _target_p.stat().st_size <= 0:
            return None
    except Exception:
        return None
    prefs = load_drive_prefs(final_dir)
    if not prefs.get("auto_upload"):
        return None
    headers: Dict[str, str] = {"x-user-id": "demo-user-id-00000000-0000-0000"}
    if prefs.get("token"):
        headers["Authorization"] = f"Bearer {prefs['token']}"
    try:
        if log_fn:
            log_fn(f"☁️ Đang tự động đẩy {file_name} lên Google Drive...")
        retention_mode = prefs.get("retention_mode", "keep_latest_5")
        delete_now = bool(prefs.get("delete_local")) or retention_mode == "immediate"
        res = upload_studio_video_to_drive(
            file_name=file_name,
            final_dir=final_dir,
            registry_path=final_dir.parent / "published_registry.json",
            api_base=api_base,
            auth_headers=headers,
            delete_local=delete_now,
        )
        try:
            import storage_cleaner
            clean_res = storage_cleaner.cleanup_uploaded_local_mp4s(final_dir, retention_mode=retention_mode)
            storage_cleaner.cleanup_temp_render_files(final_dir.parent, max_age_hours=24.0)
            if clean_res.get("deleted_files") and log_fn:
                log_fn(f"🧹 Đã dọn {len(clean_res['deleted_files'])} MP4 cũ đã lên Drive (giải phóng {clean_res['freed_mb']} MB)")
        except Exception:
            pass
        if log_fn:
            suffix = " (đã xóa bản local)" if res.get("deletedLocal") else ""
            log_fn(f"☁️ Đã lưu lên Google Drive thành công: {res.get('driveFileId')}{suffix}")
        return res
    except Exception as exc:
        if log_fn:
            log_fn(f"⚠️ Chưa tự đẩy lên Google Drive được: {exc}", level="WARN")
        return None
