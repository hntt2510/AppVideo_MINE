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
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import requests

CHUNK_SIZE_BYTES = 8 * 1024 * 1024  # 8 MiB (multiple of 256 KiB required by Drive API)

_DRIVE_TOKEN_CACHE_LOCK = threading.Lock()
_DRIVE_TOKEN_CACHE: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
_DRIVE_TOKEN_CACHE_TTL_SEC = 10 * 60.0
_ALLOW_TOKEN_CACHE_IN_TESTS = False
DEFAULT_AUTOPUB_API_URL = "https://appvideomine-production.up.railway.app/api"


def resolve_autopub_api_base(explicit: str = "") -> str:
    """Resolve active AutoPub API URL consistently across UI, Vault, and Reup workers."""
    val = str(explicit or "").strip().rstrip("/")
    if val:
        return val
    env_override = os.environ.get("AUTOPUB_API_URL", "").strip().rstrip("/")
    try:
        from autopub_proxy import autopub_api_base

        proxied = str(autopub_api_base() or "").strip().rstrip("/")
        if proxied and (proxied != "http://127.0.0.1:3000/api" or env_override == "http://127.0.0.1:3000/api"):
            return proxied
    except Exception:
        pass
    return env_override or DEFAULT_AUTOPUB_API_URL


def _railway_request_with_retry(
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    json_body: Optional[Dict[str, Any]] = None,
    timeout: int = 45,
    retries: int = 3,
    http: Any = None,
):
    """Call Railway/AutoPub endpoint with generous timeout and transient retry (handles cold-starts)."""
    caller = http or requests
    fn = getattr(caller, method.lower())
    last_exc: Optional[Exception] = None
    for attempt in range(1, max(1, retries) + 1):
        try:
            kwargs: Dict[str, Any] = {"headers": headers or {}, "timeout": timeout}
            if json_body is not None:
                kwargs["json"] = json_body
            resp = fn(url, **kwargs)
            if getattr(resp, "status_code", 200) in (429, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * attempt)
                continue
            return resp
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            last_exc = exc
            if attempt >= retries:
                raise
            time.sleep(1.5 * attempt)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"Railway request failed: {url}")


def _fetch_gdrive_upload_token(
    api_base: str,
    auth_headers: Dict[str, str],
    *,
    http: Any = None,
    force_refresh: bool = False,
    error_context: str = "Không lấy được token Google Drive từ AutoPub",
) -> Dict[str, Any]:
    """Fetch Google Drive accessToken/folderId from AutoPub with retry + 10-min session cache."""
    base = api_base.rstrip("/")
    auth_key = str((auth_headers or {}).get("Authorization") or (auth_headers or {}).get("x-user-id") or "")
    cache_key = (base, auth_key)
    allow_cache = http is None and (_ALLOW_TOKEN_CACHE_IN_TESTS or not bool(os.environ.get("PYTEST_CURRENT_TEST")))
    now = time.monotonic()

    if allow_cache and not force_refresh:
        with _DRIVE_TOKEN_CACHE_LOCK:
            cached = _DRIVE_TOKEN_CACHE.get(cache_key)
            if cached and now < cached[0]:
                return dict(cached[1])

    tok_resp = _railway_request_with_retry(
        "GET",
        f"{base}/media/gdrive/upload-token",
        headers=auth_headers,
        timeout=45,
        retries=3,
        http=http,
    )
    if tok_resp.status_code >= 400:
        try:
            err = tok_resp.json().get("message") or tok_resp.text[:240]
        except Exception:
            err = tok_resp.text[:240]
        raise RuntimeError(f"{error_context} ({tok_resp.status_code}): {err}")

    tok_data = tok_resp.json() or {}
    access_tok = str(tok_data.get("accessToken") or tok_data.get("access_token") or "").strip()
    if allow_cache and access_tok:
        ttl_sec = _DRIVE_TOKEN_CACHE_TTL_SEC
        raw_exp = tok_data.get("expiresIn") if tok_data.get("expiresIn") is not None else tok_data.get("expires_in")
        if raw_exp is not None:
            try:
                ttl_sec = min(ttl_sec, max(0.0, float(raw_exp) - 120.0))
            except (TypeError, ValueError):
                pass
        if ttl_sec > 0:
            with _DRIVE_TOKEN_CACHE_LOCK:
                _DRIVE_TOKEN_CACHE[cache_key] = (time.monotonic() + ttl_sec, dict(tok_data))
    return tok_data


def invalidate_gdrive_token_cache(api_base: str = "") -> None:
    with _DRIVE_TOKEN_CACHE_LOCK:
        if not api_base:
            _DRIVE_TOKEN_CACHE.clear()
        else:
            base = api_base.rstrip("/")
            for k in [k for k in _DRIVE_TOKEN_CACHE if k[0] == base]:
                _DRIVE_TOKEN_CACHE.pop(k, None)
        _SUBFOLDER_CACHE.clear()


def _is_drive_auth_or_scope_error(err_text: str) -> bool:
    low = str(err_text or "").lower()
    return any(
        tok in low
        for tok in (
            "insufficientpermissions",
            "insufficient authentication scopes",
            "permission_denied",
            "invalid credentials",
            "invalid_grant",
            "unauthorized",
            "(401)",
            "(403)",
            "chưa đăng nhập autopub",
        )
    )


def _format_drive_auth_error(exc: Exception) -> Exception:
    msg = str(exc)
    low = msg.lower()
    if (
        ("insufficientpermissions" in low or "insufficient authentication scopes" in low or "permission_denied" in low)
        and "kết nối lại google drive" not in low
    ):
        return RuntimeError(
            f"{msg} — Hãy vào AutoPub → Ngắt kết nối rồi Kết nối lại Google Drive (nhớ tích chọn đầy đủ quyền truy cập Google Drive)."
        )
    return exc


def _run_with_fresh_drive_token(
    api_base: str,
    auth_headers: Dict[str, str],
    fn,
    *,
    http: Any = None,
    error_context: str = "Không lấy được token Google Drive từ AutoPub",
):
    """Run a Drive operation and automatically purge stale cache + retry once on 401/403/auth errors."""
    tok_data = _fetch_gdrive_upload_token(
        api_base,
        auth_headers,
        http=http,
        error_context=error_context,
    )
    try:
        return fn(tok_data)
    except Exception as first_exc:
        if not _is_drive_auth_or_scope_error(str(first_exc)):
            raise
        invalidate_gdrive_token_cache(api_base)
        try:
            fresh_tok = _fetch_gdrive_upload_token(
                api_base,
                auth_headers,
                http=http,
                force_refresh=True,
                error_context=error_context,
            )
            return fn(fresh_tok)
        except Exception as retry_exc:
            if _is_drive_auth_or_scope_error(str(retry_exc)):
                invalidate_gdrive_token_cache(api_base)
                raise _format_drive_auth_error(retry_exc) from retry_exc
            raise

AI_WORKSPACE_STAGE_FOLDERS: Dict[str, str] = {
    "approved": "06_Approved",
    "published": "07_Published",
    "analytics": "08_Analytics",
    "profiles": "09_Page_Profiles",
}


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
    owns_session = session is None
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
            resumed_offset = None
            max_attempts = 5
            for attempt in range(max_attempts):
                try:
                    resp = http.put(upload_url, headers=headers, data=chunk, timeout=120)
                    if resp.status_code in (200, 201, 308):
                        break
                    if resp.status_code < 500:
                        break
                except requests.RequestException:
                    if attempt == max_attempts - 1:
                        raise
                    if owns_session:
                        try:
                            http.close()
                        except Exception:
                            pass
                        http = requests.Session()
                        try:
                            probe = http.put(
                                upload_url,
                                headers={
                                    "Content-Length": "0",
                                    "Content-Range": f"bytes */{total_size}",
                                },
                                timeout=20,
                            )
                            if probe.status_code in (200, 201):
                                return probe.json()
                            if probe.status_code == 308:
                                r_hdr = probe.headers.get("Range", "")
                                if "-" in r_hdr:
                                    try:
                                        acked_end = int(r_hdr.split("-", 1)[1])
                                        if acked_end + 1 > offset:
                                            resumed_offset = acked_end + 1
                                            break
                                    except ValueError:
                                        pass
                        except Exception:
                            pass
                time.sleep(min(8.0, 1.5 * (attempt + 1)))

            if resumed_offset is not None:
                offset = resumed_offset
                continue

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
        if r_list.status_code in (401, 403):
            raise RuntimeError(f"Google Drive folder check failed ({r_list.status_code}): {r_list.text[:240]}")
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
        if r_create.status_code in (401, 403):
            raise RuntimeError(f"Google Drive folder create failed ({r_create.status_code}): {r_create.text[:240]}")
        if r_create.status_code in (200, 201):
            fid = str((r_create.json() or {}).get("id") or "")
            if fid:
                _SUBFOLDER_CACHE[cache_key] = fid
                return fid
    except Exception as exc:
        if _is_drive_auth_or_scope_error(str(exc)):
            raise
    return parent_folder_id


def resolve_drive_target_folder(
    access_token: str,
    root_folder_id: Optional[str],
    rel_name: str,
    file_path: Path,
    session: Optional[requests.Session] = None,
    stage: str = "",
) -> Optional[str]:
    """Resolve `<Stage Folder?> / (Threads|Reup) / <Profile Name>` subfolder on Drive."""
    if not root_folder_id:
        return root_folder_id
    try:
        import vault_manager

        base_parent_id = str(root_folder_id)
        stage_key = str(stage or "").strip().lower()
        if stage_key and stage_key in AI_WORKSPACE_STAGE_FOLDERS:
            base_parent_id = ensure_drive_subfolder(
                access_token,
                root_folder_id,
                AI_WORKSPACE_STAGE_FOLDERS[stage_key],
                session=session,
            )

        local_meta: Dict[str, Any] = {}
        meta_p = file_path.parent / "meta.json"
        if meta_p.is_file():
            try:
                local_meta = json.loads(meta_p.read_text(encoding="utf-8"))
            except Exception:
                local_meta = {}
        vault, pslug = vault_manager.infer_vault_and_profile(rel_name, local_meta)
        vault_folder_name = "Reup" if vault == "reup" else "Threads"
        vault_fid = ensure_drive_subfolder(access_token, base_parent_id, vault_folder_name, session=session)
        prof_name = str(local_meta.get("profile_name") or "").strip()
        if not prof_name:
            prof = vault_manager.get_profile(vault, pslug)
            prof_name = str(prof.get("name") or pslug)
        return ensure_drive_subfolder(access_token, vault_fid, prof_name, session=session)
    except Exception as exc:
        if _is_drive_auth_or_scope_error(str(exc)):
            raise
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
    workspace_stage: str = "approved",
) -> Dict[str, Any]:
    safe_name, file_path = resolve_safe_studio_mp4(final_dir, file_name)
    if not file_path.is_file() or file_path.stat().st_size <= 0:
        raise FileNotFoundError(f"Video '{safe_name}' đã bị xóa hoặc file rỗng, bỏ qua upload Drive.")
    meta = probe_video_metadata(file_path)

    eff_stage = str(workspace_stage or "approved").strip().lower()
    if eff_stage not in ("approved", "published"):
        eff_stage = "approved"

    use_subfolders = (
        not bool(os.environ.get("PYTEST_CURRENT_TEST"))
        if create_video_subfolder is None
        else bool(create_video_subfolder)
    )

    def _run_drive_upload_flow(tok_data: Dict[str, Any]):
        tok_str = tok_data.get("accessToken") or tok_data.get("access_token")
        root_fid = tok_data.get("folderId") or tok_data.get("folder_id")
        if not tok_str:
            raise RuntimeError("AutoPub không trả về Google Drive accessToken.")
        vid_fld_id = ""
        if use_subfolders and root_fid:
            prof_fid = resolve_drive_target_folder(
                tok_str, root_fid, safe_name, file_path, stage=eff_stage
            )
            tgt_fid, _video_dir_name = resolve_drive_video_bundle_folder(
                tok_str, prof_fid, file_path, final_dir
            )
            if tgt_fid and tgt_fid != prof_fid:
                vid_fld_id = str(tgt_fid)
            fld_id = tgt_fid or prof_fid or root_fid
            disp_name = file_path.name
        else:
            fld_id = root_fid
            disp_name = safe_name.replace("/", "_")

        drv_file = resumable_upload_to_drive(
            file_path=file_path,
            access_token=tok_str,
            folder_id=fld_id,
            drive_name=disp_name,
            mime_type="video/mp4",
        )
        return tok_str, drv_file, fld_id, vid_fld_id, disp_name

    access_token, drive_file, folder_id, drive_video_folder_id, drive_display_name = _run_with_fresh_drive_token(
        api_base,
        auth_headers,
        _run_drive_upload_flow,
    )

    file_id = drive_file.get("id")
    if not file_id:
        raise RuntimeError("Google Drive upload succeeded but returned no file ID.")

    reg_resp = _railway_request_with_retry(
        "POST",
        f"{api_base}/media/register-gdrive",
        headers={**auth_headers, "Content-Type": "application/json"},
        json_body={
            "fileId": file_id,
            "fileName": safe_name,
            "mimeType": "video/mp4",
            "fileSize": meta["fileSize"],
            "duration": meta["duration"],
            "width": meta["width"],
            "height": meta["height"],
        },
        timeout=45,
        retries=3,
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
                    "workflow_stage": eff_stage,
                    "drive": {
                        "stage": eff_stage,
                        "stage_folder": AI_WORKSPACE_STAGE_FOLDERS.get(eff_stage, "06_Approved"),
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
        "gdriveStage": eff_stage,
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
        "driveStage": eff_stage,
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
        "driveStage": eff_stage,
        "driveThumbnailFileId": thumb_file_id,
        "driveCaptionFileId": caption_file_id,
        "driveMetaFileId": meta_file_id,
        "bundleFiles": bundle_files,
        "bundleWarnings": bundle_warnings,
        "deletedLocal": deleted_local,
    }


def _drive_prefs_path(final_dir: Path) -> Path:
    return final_dir.parent / ".drive_prefs.json"


DEFAULT_DRIVE_RETENTION_DAYS = 15
DEFAULT_DRIVE_RETENTION_SCOPE = "pending_only"
DEFAULT_LIFECYCLE_SHEET_ID = "1daQT5LFOy4XCo1qEIDDXvtUZxUAqH7o6tbHCyY1YCkA"


def _clamp_retention_days(raw: Any, default: int = DEFAULT_DRIVE_RETENTION_DAYS) -> int:
    try:
        val = int(raw)
    except Exception:
        return default
    return max(1, min(365, val))


def save_drive_prefs(final_dir: Path, prefs: Dict[str, Any]) -> Dict[str, Any]:
    path = _drive_prefs_path(final_dir)
    current = load_drive_prefs(final_dir)
    retention = str(prefs.get("retention_mode", current.get("retention_mode", "keep_all")) or "keep_all").strip().lower()
    if retention not in ("immediate", "keep_latest_5", "keep_24h", "keep_all"):
        retention = "keep_all"
    drive_retention_days = _clamp_retention_days(
        prefs.get("drive_retention_days", current.get("drive_retention_days", DEFAULT_DRIVE_RETENTION_DAYS))
    )
    drive_retention_scope = str(
        prefs.get("drive_retention_scope", current.get("drive_retention_scope", DEFAULT_DRIVE_RETENTION_SCOPE))
        or DEFAULT_DRIVE_RETENTION_SCOPE
    ).strip().lower()
    if drive_retention_scope not in ("pending_only", "all"):
        drive_retention_scope = DEFAULT_DRIVE_RETENTION_SCOPE
    lifecycle_sheet_id = str(
        prefs.get("lifecycle_sheet_id", current.get("lifecycle_sheet_id", DEFAULT_LIFECYCLE_SHEET_ID))
        or DEFAULT_LIFECYCLE_SHEET_ID
    ).strip()
    merged = {
        "auto_upload": bool(prefs.get("auto_upload", current.get("auto_upload", False))),
        "delete_local": bool(prefs.get("delete_local", current.get("delete_local", False))) or retention == "immediate",
        "retention_mode": retention,
        "drive_retention_days": drive_retention_days,
        "drive_retention_scope": drive_retention_scope,
        "lifecycle_sheet_id": lifecycle_sheet_id,
        "token": str(prefs.get("token", current.get("token", "")) or "").strip(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "auto_upload": merged["auto_upload"],
        "delete_local": merged["delete_local"],
        "retention_mode": merged["retention_mode"],
        "drive_retention_days": merged["drive_retention_days"],
        "drive_retention_scope": merged["drive_retention_scope"],
        "lifecycle_sheet_id": merged["lifecycle_sheet_id"],
        "has_token": bool(merged["token"]),
    }


def load_drive_prefs(final_dir: Path) -> Dict[str, Any]:
    path = _drive_prefs_path(final_dir)
    defaults = {
        "auto_upload": False,
        "delete_local": False,
        "retention_mode": "keep_all",
        "drive_retention_days": DEFAULT_DRIVE_RETENTION_DAYS,
        "drive_retention_scope": DEFAULT_DRIVE_RETENTION_SCOPE,
        "lifecycle_sheet_id": DEFAULT_LIFECYCLE_SHEET_ID,
        "token": "",
    }
    if not path.is_file():
        return defaults
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            retention = str(data.get("retention_mode") or ("immediate" if data.get("delete_local") else "keep_all")).strip().lower()
            if retention not in ("immediate", "keep_latest_5", "keep_24h", "keep_all"):
                retention = "keep_all"
            scope = str(data.get("drive_retention_scope") or DEFAULT_DRIVE_RETENTION_SCOPE).strip().lower()
            if scope not in ("pending_only", "all"):
                scope = DEFAULT_DRIVE_RETENTION_SCOPE
            return {
                "auto_upload": bool(data.get("auto_upload", False)),
                "delete_local": bool(data.get("delete_local", False)),
                "retention_mode": retention,
                "drive_retention_days": _clamp_retention_days(data.get("drive_retention_days", DEFAULT_DRIVE_RETENTION_DAYS)),
                "drive_retention_scope": scope,
                "lifecycle_sheet_id": str(data.get("lifecycle_sheet_id") or DEFAULT_LIFECYCLE_SHEET_ID).strip(),
                "token": str(data.get("token", "") or "").strip(),
            }
    except Exception:
        pass
    return defaults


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


def verify_drive_file_alive(
    file_id: str,
    *,
    api_base: str,
    auth_headers: Dict[str, str],
    session: Optional[requests.Session] = None,
) -> Dict[str, Any]:
    """Verify via Drive v3 API that `file_id` exists and `trashed == False`. Fail closed on network/auth errors."""
    fid = str(file_id or "").strip()
    if not fid:
        return {"alive": False, "reason": "no_file_id"}

    http = session or requests.Session()

    def _do_check(tok_data: Dict[str, Any]) -> Dict[str, Any]:
        access_token = tok_data.get("accessToken") or tok_data.get("access_token")
        if not access_token:
            return {"alive": False, "reason": "no_access_token", "uncertain": True}
        resp = http.get(
            f"https://www.googleapis.com/drive/v3/files/{fid}",
            params={"fields": "id,trashed", "supportsAllDrives": "true"},
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=15,
        )
        if resp.status_code == 200:
            data = resp.json() or {}
            trashed = bool(data.get("trashed"))
            return {"alive": not trashed, "trashed": trashed, "file_id": fid}
        if resp.status_code == 404:
            return {"alive": False, "trashed": True, "file_id": fid, "reason": "not_found"}
        if resp.status_code in (401, 403):
            raise RuntimeError(f"Drive verify failed ({resp.status_code}): {resp.text[:240]}")
        return {"alive": False, "uncertain": True, "reason": f"http_{resp.status_code}"}

    try:
        return _run_with_fresh_drive_token(
            api_base,
            auth_headers,
            _do_check,
            http=http if session is not None else None,
            error_context="Không lấy được token Google Drive để kiểm tra file",
        )
    except Exception as exc:
        return {"alive": False, "uncertain": True, "error": str(exc)}


def upload_missing_sidecars_to_drive_folder(
    *,
    local_dir: Path,
    video_folder_id: str,
    api_base: str,
    auth_headers: Dict[str, str],
    existing_names: Optional[set] = None,
    session: Optional[requests.Session] = None,
) -> Dict[str, Any]:
    """Upload missing `thumbnail.jpg`, `caption.txt`, and `meta.json` from `local_dir` into an existing Drive folder."""
    vfid = str(video_folder_id or "").strip()
    if not vfid or not local_dir.is_dir():
        return {"repaired": False, "uploaded": [], "reason": "invalid_args"}

    have = {str(x).lower() for x in (existing_names or set())}
    http = session or requests.Session()

    def _do_repair(tok_data: Dict[str, Any]) -> Dict[str, Any]:
        access_token = tok_data.get("accessToken") or tok_data.get("access_token")
        if not access_token:
            raise RuntimeError("AutoPub không trả về Google Drive accessToken.")

        uploaded: List[str] = []
        sidecar_ids: Dict[str, str] = {}
        for fname, mime in (
            ("thumbnail.jpg", "image/jpeg"),
            ("caption.txt", "text/plain; charset=utf-8"),
        ):
            fp = local_dir / fname
            if fname.lower() in have or not fp.is_file():
                continue
            up = upload_bytes_to_drive(
                fp.read_bytes(),
                drive_name=fname,
                mime_type=mime,
                access_token=access_token,
                folder_id=vfid,
                session=http,
            )
            fid = str((up or {}).get("id") or "").strip()
            if fid:
                uploaded.append(fname)
                sidecar_ids[fname] = fid

        meta_p = local_dir / "meta.json"
        if "meta.json" not in have and meta_p.is_file():
            raw_meta = json.loads(meta_p.read_text(encoding="utf-8"))
            if isinstance(raw_meta, dict):
                raw_meta.setdefault("drive", {})
                if isinstance(raw_meta["drive"], dict):
                    raw_meta["drive"]["folder_id"] = vfid
                    raw_meta["drive"]["folder_url"] = f"https://drive.google.com/drive/folders/{vfid}"
                    if sidecar_ids.get("thumbnail.jpg"):
                        raw_meta["drive"]["thumbnail_file_id"] = sidecar_ids["thumbnail.jpg"]
                    if sidecar_ids.get("caption.txt"):
                        raw_meta["drive"]["caption_file_id"] = sidecar_ids["caption.txt"]
                up_m = upload_bytes_to_drive(
                    json.dumps(raw_meta, ensure_ascii=False, indent=2).encode("utf-8"),
                    drive_name="meta.json",
                    mime_type="application/json; charset=utf-8",
                    access_token=access_token,
                    folder_id=vfid,
                    session=http,
                )
                mid = str((up_m or {}).get("id") or "").strip()
                if mid:
                    uploaded.append("meta.json")
                    sidecar_ids["meta.json"] = mid

        return {"repaired": bool(uploaded), "uploaded": uploaded, "sidecar_ids": sidecar_ids}

    return _run_with_fresh_drive_token(
        api_base,
        auth_headers,
        _do_repair,
        http=http if session is not None else None,
        error_context="Không lấy được token Google Drive để bổ sung file phụ",
    )


def cleanup_drive_by_lifecycle_policy(
    *,
    final_dir: Path,
    reup_work_dir: Optional[Path] = None,
    api_base: str,
    auth_headers: Dict[str, str],
    dry_run: bool = True,
    creator_store: Any = None,
    backup_dir: Optional[Path] = None,
    sheet_id: Optional[str] = None,
    drive_retention_days: Optional[int] = None,
    drive_retention_scope: Optional[str] = None,
    sync_db: bool = True,
    log_fn=None,
) -> Dict[str, Any]:
    """Run Sheet `Lịch đăng` ↔ Drive ↔ Local lifecycle sync & cleanup (trash published immediately, pending after 15d)."""
    import sheet_lifecycle_sync

    prefs = load_drive_prefs(final_dir)
    eff_sheet_id = str(sheet_id or prefs.get("lifecycle_sheet_id") or DEFAULT_LIFECYCLE_SHEET_ID).strip()
    eff_days = _clamp_retention_days(
        drive_retention_days if drive_retention_days is not None else prefs.get("drive_retention_days", DEFAULT_DRIVE_RETENTION_DAYS)
    )
    eff_scope = str(drive_retention_scope or prefs.get("drive_retention_scope") or DEFAULT_DRIVE_RETENTION_SCOPE).strip().lower()

    def _fetch_state(tok_data: Dict[str, Any]) -> Dict[str, Any]:
        access_token = tok_data.get("accessToken") or tok_data.get("access_token")
        root_fid = str(tok_data.get("folderId") or tok_data.get("folder_id") or "").strip()
        if not access_token or not root_fid:
            raise RuntimeError("Thiếu accessToken hoặc folderId gốc của Google Drive.")
        s_rows = sheet_lifecycle_sync.fetch_lich_dang_rows(access_token=access_token, sheet_id=eff_sheet_id)
        d_bundles = sheet_lifecycle_sync.list_drive_reup_bundles(access_token=access_token, root_folder_id=root_fid)
        return {
            "sheet_rows": s_rows,
            "drive_bundles": d_bundles,
            "plan": sheet_lifecycle_sync.build_lifecycle_cleanup_plan(
                final_dir=final_dir,
                reup_work_dir=reup_work_dir,
                sheet_rows=s_rows,
                drive_bundles=d_bundles,
                drive_retention_days=eff_days,
                drive_retention_scope=eff_scope,
                drive_meta_fetcher=lambda mfid: sheet_lifecycle_sync.fetch_drive_json_file(mfid, access_token),
            ),
        }

    fetched = _run_with_fresh_drive_token(
        api_base,
        auth_headers,
        _fetch_state,
        error_context="Không lấy được token Google Drive để đồng bộ vòng đời",
    )
    plan = fetched["plan"]

    def _repair_fn(item: Dict[str, Any]) -> Dict[str, Any]:
        ldir = Path(str(item.get("local_dir") or ""))
        exist_names = {str(f.get("name") or "") for f in (item.get("files") or [])}
        return upload_missing_sidecars_to_drive_folder(
            local_dir=ldir,
            video_folder_id=str(item.get("folder_id") or ""),
            api_base=api_base,
            auth_headers=auth_headers,
            existing_names=exist_names,
        )

    exec_res = sheet_lifecycle_sync.execute_lifecycle_cleanup_plan(
        plan,
        final_dir=final_dir,
        reup_work_dir=reup_work_dir,
        api_base=api_base,
        auth_headers=auth_headers,
        dry_run=dry_run,
        creator_store=creator_store,
        backup_dir=backup_dir,
        sync_db=sync_db,
        repair_fn=_repair_fn,
        log_fn=log_fn,
    )
    return {"plan": plan, "execution": exec_res}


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

    def _do_trash(tok_data: Dict[str, Any]) -> Dict[str, Any]:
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

    return _run_with_fresh_drive_token(
        api_base,
        auth_headers,
        _do_trash,
        http=http if session is not None else None,
        error_context="Không lấy được token Google Drive để xóa",
    )


def move_drive_folder_to_stage(
    *,
    video_folder_id: str,
    target_stage: str,
    vault: str,
    profile_name: str,
    api_base: str,
    auth_headers: Dict[str, str],
    root_folder_id: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> Dict[str, Any]:
    """Move a per-video Drive bundle folder cleanly between `06_Approved` and `07_Published`."""
    vfid = str(video_folder_id or "").strip()
    stage_key = str(target_stage or "published").strip().lower()
    if not vfid or stage_key not in ("approved", "published"):
        return {"moved": False, "reason": "invalid_args"}

    http = session or requests

    def _do_move(tok_data: Dict[str, Any]) -> Dict[str, Any]:
        access_token = tok_data.get("accessToken") or tok_data.get("access_token")
        eff_root = str(root_folder_id or tok_data.get("folderId") or tok_data.get("folder_id") or "").strip()
        if not access_token or not eff_root:
            raise RuntimeError("Thiếu accessToken hoặc folderId gốc của Drive.")

        stage_fld_name = AI_WORKSPACE_STAGE_FOLDERS[stage_key]
        stage_fid = ensure_drive_subfolder(access_token, eff_root, stage_fld_name, session=http)
        vault_name = "Reup" if str(vault or "").strip().lower() == "reup" else "Threads"
        vault_fid = ensure_drive_subfolder(access_token, stage_fid, vault_name, session=http)
        prof_fid = ensure_drive_subfolder(access_token, vault_fid, str(profile_name or "Default").strip() or "Default", session=http)

        meta_resp = http.get(
            f"https://www.googleapis.com/drive/v3/files/{vfid}",
            params={"fields": "id,parents", "supportsAllDrives": "true"},
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=15,
        )
        if meta_resp.status_code in (401, 403):
            raise RuntimeError(f"Đọc thông tin thư mục Drive thất bại ({meta_resp.status_code}): {meta_resp.text[:240]}")
        old_parents = []
        if meta_resp.status_code == 200:
            old_parents = [str(p) for p in ((meta_resp.json() or {}).get("parents") or []) if p and str(p) != str(prof_fid)]

        patch_params: Dict[str, Any] = {"addParents": prof_fid, "supportsAllDrives": "true"}
        if old_parents:
            patch_params["removeParents"] = ",".join(old_parents)

        patch_resp = http.patch(
            f"https://www.googleapis.com/drive/v3/files/{vfid}",
            params=patch_params,
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            json={},
            timeout=20,
        )
        if patch_resp.status_code not in (200, 204):
            raise RuntimeError(f"Chuyển thư mục Drive thất bại ({patch_resp.status_code}): {patch_resp.text[:240]}")

        return {
            "moved": True,
            "video_folder_id": vfid,
            "target_stage": stage_key,
            "stage_folder": stage_fld_name,
            "new_parent_id": prof_fid,
            "folder_url": f"https://drive.google.com/drive/folders/{vfid}",
        }

    return _run_with_fresh_drive_token(
        api_base,
        auth_headers,
        _do_move,
        http=session,
        error_context="Không lấy được token Google Drive",
    )


def upsert_json_file_in_drive_folder(
    *,
    folder_id: str,
    file_name: str,
    payload: Dict[str, Any],
    access_token: str,
    session: Optional[requests.Session] = None,
) -> Dict[str, Any]:
    """Create or update in-place a JSON metadata file inside a Drive folder (no duplicate files)."""
    http = session or requests.Session()
    clean_name = str(file_name or "").strip().replace("'", "")
    raw_bytes = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    q = f"name = '{clean_name}' and '{folder_id}' in parents and trashed = false"
    existing_id = ""
    try:
        r_list = http.get(
            "https://www.googleapis.com/drive/v3/files",
            params={
                "q": q,
                "fields": "files(id,name)",
                "pageSize": 5,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=15,
        )
        if r_list.status_code in (401, 403):
            raise RuntimeError(f"List Drive JSON failed ({r_list.status_code}): {r_list.text[:240]}")
        if r_list.status_code == 200:
            files = (r_list.json() or {}).get("files") or []
            if files and files[0].get("id"):
                existing_id = str(files[0]["id"])
    except Exception as exc:
        if _is_drive_auth_or_scope_error(str(exc)):
            raise
        existing_id = ""

    if existing_id:
        r_patch = http.patch(
            f"https://www.googleapis.com/upload/drive/v3/files/{existing_id}?uploadType=media&supportsAllDrives=true",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=utf-8",
            },
            data=raw_bytes,
            timeout=30,
        )
        if r_patch.status_code not in (200, 201):
            raise RuntimeError(f"Update Drive JSON failed ({r_patch.status_code}): {r_patch.text[:240]}")
        return {
            "id": existing_id,
            "file_name": clean_name,
            "updated": True,
            "url": f"https://drive.google.com/file/d/{existing_id}/view",
        }

    up = upload_bytes_to_drive(
        raw_bytes,
        drive_name=clean_name,
        mime_type="application/json; charset=utf-8",
        access_token=access_token,
        folder_id=folder_id,
        session=http,
    )
    fid = str((up or {}).get("id") or "").strip()
    return {
        "id": fid,
        "file_name": clean_name,
        "updated": False,
        "url": f"https://drive.google.com/file/d/{fid}/view" if fid else "",
    }


def _strip_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        secret_tokens = ("cookie", "token", "secret", "password", "api_key")
        return {
            k: _strip_secrets(v)
            for k, v in obj.items()
            if not any(tok in str(k).lower() for tok in secret_tokens)
        }
    if isinstance(obj, list):
        return [_strip_secrets(x) for x in obj]
    return obj


def sync_workspace_metadata_to_drive(
    *,
    final_dir: Path,
    api_base: str,
    auth_headers: Dict[str, str],
    session: Optional[requests.Session] = None,
) -> Dict[str, Any]:
    """Sync `profiles_registry.json` (`09_Page_Profiles`) & `workspace_inventory_snapshot.json` (`08_Analytics`)."""
    import reup_settings
    import vault_manager

    http = session or requests
    raw_profiles = vault_manager.load_profiles()
    raw_reup_cfg = reup_settings.list_profile_reup_settings()
    videos = vault_manager.scan_vault_videos(final_dir, vault="all", limit=500, include_lifecycle=True)
    runway = vault_manager.compute_profile_runway(videos, raw_profiles)
    on_drive = [v for v in videos if v.get("drive_url")]
    published = [v for v in videos if str(v.get("lifecycle_status") or "").lower() == "published"]
    local_only = [v for v in videos if not v.get("local_deleted") and not v.get("drive_url")]
    cloud_only = [v for v in videos if v.get("local_deleted") and v.get("drive_url")]
    local_mb = round(sum(int(v.get("file_size") or 0) for v in videos if not v.get("local_deleted")) / (1024 * 1024), 2)

    def _do_sync_meta(tok_data: Dict[str, Any]) -> Dict[str, Any]:
        access_token = tok_data.get("accessToken") or tok_data.get("access_token")
        root_folder_id = tok_data.get("folderId") or tok_data.get("folder_id")
        if not access_token or not root_folder_id:
            raise RuntimeError("Thiếu accessToken hoặc folderId gốc của Drive.")

        synced_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        # 1. 09_Page_Profiles/profiles_registry.json
        profiles_folder_id = ensure_drive_subfolder(
            access_token, root_folder_id, AI_WORKSPACE_STAGE_FOLDERS["profiles"], session=http
        )
        profiles_payload = {
            "schema_version": "1.0",
            "updated_at": synced_at,
            "vault_profiles": _strip_secrets(raw_profiles),
            "reup_profile_settings": _strip_secrets(raw_reup_cfg),
        }
        prof_res = upsert_json_file_in_drive_folder(
            folder_id=profiles_folder_id,
            file_name="profiles_registry.json",
            payload=profiles_payload,
            access_token=access_token,
            session=http,
        )

        # 2. 08_Analytics/workspace_inventory_snapshot.json
        analytics_folder_id = ensure_drive_subfolder(
            access_token, root_folder_id, AI_WORKSPACE_STAGE_FOLDERS["analytics"], session=http
        )
        analytics_payload = {
            "schema_version": "1.0",
            "updated_at": synced_at,
            "summary": {
                "total_videos": len(videos),
                "on_drive_count": len(on_drive),
                "published_count": len(published),
                "local_only_count": len(local_only),
                "cloud_only_light_pc_count": len(cloud_only),
                "local_disk_mb": local_mb,
            },
            "profile_runway": _strip_secrets(runway),
            "approved_inventory": [
                {
                    "vault": v.get("vault"),
                    "profile_slug": v.get("profile_slug"),
                    "profile_name": v.get("profile_name"),
                    "title": v.get("title"),
                    "rel_video": v.get("rel_video"),
                    "drive_stage": v.get("drive_stage") or ("published" if v.get("lifecycle_status") == "published" else ("approved" if v.get("drive_url") else "local")),
                    "drive_folder_url": v.get("drive_folder_url") or "",
                    "drive_url": v.get("drive_url") or "",
                    "lifecycle_status": v.get("lifecycle_status") or "",
                }
                for v in on_drive
            ],
        }
        analytics_res = upsert_json_file_in_drive_folder(
            folder_id=analytics_folder_id,
            file_name="workspace_inventory_snapshot.json",
            payload=analytics_payload,
            access_token=access_token,
            session=http,
        )

        return {
            "updated_at": synced_at,
            "profiles_folder_id": profiles_folder_id,
            "profiles_file": prof_res,
            "analytics_folder_id": analytics_folder_id,
            "analytics_file": analytics_res,
        }

    return _run_with_fresh_drive_token(
        api_base,
        auth_headers,
        _do_sync_meta,
        http=session,
        error_context="Không lấy được token Google Drive",
    )


def upload_insights_snapshot_to_drive(
    final_dir: Path,
    api_base: str,
    auth_headers: Dict[str, str],
    snapshot_payload: Dict[str, Any],
    session: Optional[requests.Session] = None,
) -> Dict[str, Any]:
    """Đẩy `insights_snapshot.json` vào thư mục `08_Analytics` trên AI_WORKSPACE Drive."""
    http = session or requests
    sanitized = _strip_secrets(dict(snapshot_payload or {}))
    sanitized.setdefault("schema_version", "1.0")

    def _do_upload_insights(tok_data: Dict[str, Any]) -> Dict[str, Any]:
        access_token = tok_data.get("accessToken") or tok_data.get("access_token")
        root_folder_id = tok_data.get("folderId") or tok_data.get("folder_id")
        if not access_token or not root_folder_id:
            raise RuntimeError("Thiếu accessToken hoặc folderId gốc của Drive.")

        synced_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        analytics_folder_id = ensure_drive_subfolder(
            access_token, root_folder_id, AI_WORKSPACE_STAGE_FOLDERS["analytics"], session=http
        )
        sanitized_copy = {**sanitized, "exported_at": synced_at}
        file_res = upsert_json_file_in_drive_folder(
            folder_id=analytics_folder_id,
            file_name="insights_snapshot.json",
            payload=sanitized_copy,
            access_token=access_token,
            session=http,
        )
        return {
            "analytics_folder_id": analytics_folder_id,
            "file_id": file_res.get("id") or "",
            "file_name": file_res.get("name") or "insights_snapshot.json",
            "updated_at": synced_at,
        }

    return _run_with_fresh_drive_token(
        api_base,
        auth_headers,
        _do_upload_insights,
        http=session,
        error_context="Không lấy được token Google Drive",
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


def _run_retention_cleanup(final_dir: Path, retention_mode: str, *, api_base: str = "", log_fn=None) -> None:
    try:
        import storage_cleaner

        verify_fn = None
        if api_base and retention_mode != "keep_all":
            headers = build_drive_auth_headers(final_dir)
            if headers.get("Authorization"):
                verify_fn = lambda fid: verify_drive_file_alive(fid, api_base=api_base, auth_headers=headers)
        clean_res = storage_cleaner.cleanup_uploaded_local_mp4s(
            final_dir,
            retention_mode=retention_mode,
            verify_drive_fn=verify_fn,
        )
        storage_cleaner.cleanup_reup_work_dirs(final_dir.parent / "reup_work")
        storage_cleaner.cleanup_temp_render_files(final_dir.parent, max_age_hours=24.0)
        if clean_res.get("deleted_files") and log_fn:
            log_fn(
                f"🧹 Đã dọn {len(clean_res['deleted_files'])} MP4 cũ đã lên Drive (giải phóng {clean_res['freed_mb']} MB)"
            )
    except Exception:
        pass


def maybe_auto_upload_rendered_video(
    *,
    final_dir: Path,
    file_name: Optional[str],
    api_base: str,
    log_fn=None,
) -> Optional[Dict[str, Any]]:
    prefs = load_drive_prefs(final_dir)
    retention_mode = prefs.get("retention_mode", "keep_all")
    if not file_name:
        _run_retention_cleanup(final_dir, retention_mode, api_base=api_base, log_fn=log_fn)
        return None
    try:
        _sn, _target_p = resolve_safe_studio_mp4(final_dir, file_name)
        if not _target_p.is_file() or _target_p.stat().st_size <= 0:
            _run_retention_cleanup(final_dir, retention_mode, api_base=api_base, log_fn=log_fn)
            return None
    except Exception:
        _run_retention_cleanup(final_dir, retention_mode, api_base=api_base, log_fn=log_fn)
        return None
    if not prefs.get("auto_upload"):
        _run_retention_cleanup(final_dir, retention_mode, api_base=api_base, log_fn=log_fn)
        return None
    headers: Dict[str, str] = {"x-user-id": "demo-user-id-00000000-0000-0000"}
    if prefs.get("token"):
        headers["Authorization"] = f"Bearer {prefs['token']}"
    try:
        if log_fn:
            log_fn(f"☁️ Đang tự động đẩy {file_name} lên Google Drive...")
        delete_now = bool(prefs.get("delete_local")) or retention_mode == "immediate"
        res = upload_studio_video_to_drive(
            file_name=file_name,
            final_dir=final_dir,
            registry_path=final_dir.parent / "published_registry.json",
            api_base=api_base,
            auth_headers=headers,
            delete_local=delete_now,
        )
        if log_fn:
            suffix = " (đã xóa bản local)" if res.get("deletedLocal") else ""
            log_fn(f"☁️ Đã lưu lên Google Drive thành công: {res.get('driveFileId')}{suffix}")
        return res
    except Exception as exc:
        if log_fn:
            log_fn(f"⚠️ Chưa tự đẩy lên Google Drive được: {exc}", level="WARN")
        return None
    finally:
        _run_retention_cleanup(final_dir, retention_mode, api_base=api_base, log_fn=log_fn)
