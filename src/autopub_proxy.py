"""Flask Blueprint proxying AutoPub NestJS API, uploads, studio outputs, and OAuth callbacks."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict

import requests
from flask import Blueprint, Response, current_app, jsonify, redirect, request, send_from_directory

autopub_bp = Blueprint("autopub_proxy", __name__)

DEFAULT_USER_ID = "demo-user-id-00000000-0000-0000"
_BASE_DIR = Path(__file__).resolve().parents[1]
_RUNTIME_API_BASE: str = ""


def set_runtime_api_base(origin_or_api_url: str) -> str:
    global _RUNTIME_API_BASE
    clean = (origin_or_api_url or "").strip().rstrip("/")
    if clean and not clean.lower().endswith("/api"):
        clean = f"{clean}/api"
    _RUNTIME_API_BASE = clean
    _invalidate_local_drive_cache(clean)
    return _RUNTIME_API_BASE


def _invalidate_local_drive_cache(api_url: str = "") -> None:
    try:
        import gdrive_uploader

        gdrive_uploader.invalidate_gdrive_token_cache(api_url)
    except Exception:
        pass


def _read_env_var(env_path: Path, key: str) -> str:
    if not env_path.exists():
        return ""
    try:
        for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def autopub_api_base() -> str:
    if _RUNTIME_API_BASE:
        return _RUNTIME_API_BASE.rstrip("/")
    env_file_val = _read_env_var(_BASE_DIR / ".env", "AUTOPUB_API_URL")
    if not os.environ.get("PYTEST_CURRENT_TEST") and env_file_val:
        return env_file_val.rstrip("/")
    val = os.environ.get("AUTOPUB_API_URL", "").strip()
    if not val:
        val = env_file_val
    return (val or "http://127.0.0.1:3000/api").rstrip("/")


def autopub_origin() -> str:
    base = autopub_api_base()
    if base.endswith("/api"):
        return base[:-4]
    return base


def _normalize_external_post_url(raw_url: object, platform: object = None, external_post_id: object = None) -> str:
    """Normalize relative Meta/social permalinks (e.g. '/reel/123/') into full https URLs."""
    u = str(raw_url or "").strip()
    plat = str(platform or "").strip().upper()
    base_by_platform = {
        "FACEBOOK": "https://www.facebook.com",
        "THREADS": "https://www.threads.com",
        "YOUTUBE": "https://www.youtube.com",
    }
    base = base_by_platform.get(plat, "https://www.facebook.com")
    if u:
        if u.lower().startswith(("http://", "https://")):
            return u
        if u.startswith("//"):
            return f"https:{u}"
        if u.startswith("/"):
            return f"{base}{u}"
        if "." in u.split("/", 1)[0] and "/" in u:
            return f"https://{u}"
    pid = str(external_post_id or "").strip()
    if plat == "FACEBOOK" and pid:
        return f"https://www.facebook.com/{pid}"
    if plat == "YOUTUBE" and pid:
        return f"https://www.youtube.com/watch?v={pid}"
    return u


def _normalize_autopub_response_urls(raw_bytes: bytes) -> bytes | None:
    """Recursively upgrade relative `externalPostUrl` values in proxied JSON payloads."""
    import json as _json

    try:
        data = _json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return None

    changed = False

    def _walk(node: object) -> None:
        nonlocal changed
        if isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, dict):
            if "externalPostUrl" in node:
                old_u = node.get("externalPostUrl")
                new_u = _normalize_external_post_url(old_u, node.get("platform"), node.get("externalPostId"))
                if new_u and new_u != old_u:
                    node["externalPostUrl"] = new_u
                    changed = True
            for val in node.values():
                if isinstance(val, (dict, list)):
                    _walk(val)

    _walk(data)
    if not changed:
        return None
    return _json.dumps(data, ensure_ascii=False).encode("utf-8")


def _forward_headers(include_content_type: bool = False) -> Dict[str, str]:
    headers: Dict[str, str] = {
        "x-user-id": (request.headers.get("x-user-id") or DEFAULT_USER_ID).strip(),
    }
    auth = request.headers.get("Authorization")
    if auth:
        headers["Authorization"] = auth
    if include_content_type and request.content_type:
        headers["Content-Type"] = request.content_type
    return headers


@autopub_bp.route("/api/autopub/health", methods=["GET"])
def api_autopub_health():
    api_url = autopub_api_base()
    try:
        r = requests.get(f"{api_url}/health", timeout=3.0)
        if r.status_code == 200:
            payload = r.json() if r.headers.get("Content-Type", "").startswith("application/json") else {}
            return jsonify({
                "success": True,
                "online": True,
                "db_ready": bool(payload.get("db_ready", True)),
                "api_url": api_url,
                **({"error": payload["db_error"]} if payload.get("db_error") else {}),
            })
        if r.status_code != 404:
            return jsonify({
                "success": True,
                "online": True,
                "db_ready": False,
                "api_url": api_url,
                "status_code": r.status_code,
                "error": r.text[:240],
            })

        # Fallback for older AutoPub server builds without /api/health
        r = requests.get(
            f"{api_url}/dashboard/overview",
            headers=_forward_headers(),
            timeout=2.5,
        )
        if r.status_code < 400:
            return jsonify({"success": True, "online": True, "db_ready": True, "api_url": api_url})
        err_msg = ""
        try:
            err_msg = r.json().get("message", "")
        except Exception:
            err_msg = r.text[:240]
        return jsonify({
            "success": True,
            "online": True,
            "db_ready": False,
            "api_url": api_url,
            "status_code": r.status_code,
            "error": err_msg,
        })
    except Exception as exc:
        return jsonify({
            "success": True,
            "online": False,
            "db_ready": False,
            "api_url": api_url,
            "error": str(exc),
        })


@autopub_bp.route("/api/autopub/proxy/<path:subpath>", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def api_autopub_proxy(subpath: str):
    api_url = autopub_api_base()
    target_url = f"{api_url}/{subpath.lstrip('/')}"
    qs = request.query_string.decode("utf-8", errors="ignore")
    if qs:
        target_url = f"{target_url}?{qs}"

    try:
        if request.mimetype == "multipart/form-data":
            files = []
            for key, file_storage in request.files.items(multi=True):
                files.append((
                    key,
                    (file_storage.filename, file_storage.stream, file_storage.mimetype or "application/octet-stream"),
                ))
            form_data = request.form.to_dict(flat=False)
            resp = requests.request(
                method=request.method,
                url=target_url,
                headers=_forward_headers(include_content_type=False),
                data=form_data,
                files=files,
                timeout=120.0,
            )
        else:
            raw_body = request.get_data()
            headers = _forward_headers(include_content_type=bool(raw_body))
            if raw_body and "Content-Type" not in headers:
                headers["Content-Type"] = "application/json"
            req_timeout = 180.0 if subpath.strip("/").startswith("insights/sync") else 30.0
            resp = requests.request(
                method=request.method,
                url=target_url,
                headers=headers,
                data=raw_body if raw_body else None,
                timeout=req_timeout,
            )

        if subpath.strip("/") == "social-accounts" and request.method == "GET" and resp.status_code < 400 and resp.content:
            try:
                import json as _json
                import watermark_helper
                import vault_manager

                parsed = _json.loads(resp.content.decode("utf-8", errors="replace"))
                lst = parsed if isinstance(parsed, list) else (
                    parsed.get("accounts") or parsed.get("data") or [] if isinstance(parsed, dict) else []
                )
                accs = [a for a in lst if isinstance(a, dict)]
                if accs:
                    watermark_helper.save_autopub_accounts_cache(accs)
                    vault_manager.sync_profiles_from_autopub_accounts(accs, force=True)
            except Exception:
                pass

        ct = resp.headers.get("Content-Type", "application/json; charset=utf-8")
        sub_norm = subpath.strip("/").lower()
        if sub_norm.startswith("media/gdrive/"):
            if sub_norm in ("media/gdrive/disconnect", "media/gdrive/connect", "media/gdrive/config") or request.method != "GET":
                _invalidate_local_drive_cache(api_url)
            elif sub_norm == "media/gdrive/status" and resp.status_code < 400 and resp.content:
                try:
                    import json as _json

                    st_obj = _json.loads(resp.content.decode("utf-8", errors="replace"))
                    if isinstance(st_obj, dict) and not st_obj.get("connected"):
                        _invalidate_local_drive_cache(api_url)
                except Exception:
                    pass
        if resp.status_code < 400 and resp.content and "json" in ct.lower():
            normalized_bytes = _normalize_autopub_response_urls(resp.content)
            if normalized_bytes is not None:
                return Response(normalized_bytes, status=resp.status_code, content_type=ct)
        return Response(resp.content, status=resp.status_code, content_type=ct)
    except requests.exceptions.RequestException as exc:
        return jsonify({
            "statusCode": 503,
            "message": f"AutoPub Server (cổng 3000) chưa phản hồi: {exc}",
        }), 503


@autopub_bp.route("/api/autopub/local-studio-videos", methods=["GET"])
def api_autopub_local_studio_videos():
    from gdrive_uploader import load_published_registry
    import vault_manager

    final_dir = Path(current_app.config.get("FINAL_DIR") or (_BASE_DIR / "output" / "final"))
    registry_path = final_dir.parent / "published_registry.json"
    local_registry = load_published_registry(registry_path)

    if not final_dir.exists():
        return jsonify([])

    vault_q = str(request.args.get("vault") or "all").strip().lower()
    profile_q = str(request.args.get("profile") or "all").strip().lower()
    scanned = vault_manager.scan_vault_videos(
        final_dir,
        vault=vault_q,
        profile_slug=profile_q,
        limit=200,
        include_lifecycle=False,
    )
    discovered = []
    for s in scanned:
        fpath = final_dir / s["rel_video"]
        if not fpath.is_file():
            continue
        discovered.append({
            "fileName": s["rel_video"],
            "fullPath": fpath,
            "caption": s.get("caption") or "",
            "relThumb": s.get("rel_thumbnail") or "",
            "thumbFile": (final_dir / s["rel_thumbnail"]) if s.get("rel_thumbnail") else None,
            "vault": s.get("vault") or "threads",
            "profileSlug": s.get("profile_slug") or "default",
            "profileName": s.get("profile_name") or "Threads Chung",
            "creatorName": s.get("creator_name") or "",
        })

    # Optional cross-reference with Railway media library
    remote_by_name: Dict[str, dict] = {}
    try:
        r = requests.get(
            f"{autopub_api_base()}/media?limit=100",
            headers=_forward_headers(),
            timeout=3.0,
        )
        if r.status_code == 200:
            items = (r.json() or {}).get("data") or []
            for m in items:
                oname = m.get("originalName")
                if oname and oname not in remote_by_name:
                    remote_by_name[oname] = m
    except Exception:
        pass

    result = []
    for item in discovered:
        fname = item["fileName"]
        stat = item["fullPath"].stat()
        caption = item["caption"].strip()
        reg = local_registry.get(fname) if isinstance(local_registry.get(fname), dict) else {}
        remote_m = remote_by_name.get(fname) or remote_by_name.get(fname.replace("/", "_")) or {}
        gdrive_file_id = reg.get("gdriveFileId") or (
            remote_m.get("storageKey", "").split(":")[-1]
            if str(remote_m.get("storageKey", "")).startswith("gdrive:")
            else None
        )
        result.append({
            "fileName": fname,
            "fileSize": stat.st_size,
            "createdAt": stat.st_mtime,
            "videoUrl": f"/output-final/{fname}",
            "thumbnailUrl": f"/output-final/{item['relThumb']}" if (item["thumbFile"] and item["thumbFile"].is_file()) else None,
            "caption": caption,
            "vault": item["vault"],
            "profileSlug": item["profileSlug"],
            "profileName": item["profileName"],
            "creatorName": item["creatorName"],
            "isPublished": bool(reg.get("isPublished")),
            "isScheduled": False,
            "publishedAt": reg.get("publishedAt"),
            "publishedPlatforms": reg.get("platforms") or [],
            "publishedAccounts": [],
            "postUrls": [],
            "gdriveFileId": gdrive_file_id,
            "driveUploaded": bool(gdrive_file_id),
            "mediaId": reg.get("mediaId") or remote_m.get("id"),
        })

    result.sort(key=lambda x: x["createdAt"], reverse=True)
    return jsonify(result)


@autopub_bp.route("/api/autopub/studio-videos/upload-drive", methods=["POST"])
def api_autopub_upload_studio_video_drive():
    from gdrive_uploader import upload_studio_video_to_drive

    body = request.get_json(silent=True) or {}
    file_name = body.get("fileName") or ""
    delete_local = bool(body.get("deleteLocal", False))
    final_dir = Path(current_app.config.get("FINAL_DIR") or (_BASE_DIR / "output" / "final"))
    registry_path = final_dir.parent / "published_registry.json"

    try:
        res = upload_studio_video_to_drive(
            file_name=file_name,
            final_dir=final_dir,
            registry_path=registry_path,
            api_base=autopub_api_base(),
            auth_headers=_forward_headers(),
            delete_local=delete_local,
        )
        return jsonify(res)
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400
    except FileNotFoundError as exc:
        return jsonify({"message": str(exc)}), 404
    except Exception as exc:
        return jsonify({"message": str(exc)}), 502


@autopub_bp.route("/api/autopub/studio-videos/upload-direct", methods=["POST"])
def api_autopub_upload_studio_video_direct():
    from gdrive_uploader import resolve_safe_studio_mp4

    body = request.get_json(silent=True) or {}
    file_name = body.get("fileName") or ""
    final_dir = Path(current_app.config.get("FINAL_DIR") or (_BASE_DIR / "output" / "final"))
    try:
        safe_name, file_path = resolve_safe_studio_mp4(final_dir, file_name)
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400
    except FileNotFoundError as exc:
        return jsonify({"message": str(exc)}), 404

    try:
        with file_path.open("rb") as f:
            resp = requests.post(
                f"{autopub_api_base()}/media/upload",
                headers=_forward_headers(include_content_type=False),
                files={"file": (safe_name.replace("/", "_"), f, "video/mp4")},
                timeout=180.0,
            )
        if subpath.strip("/") == "social-accounts" and request.method == "GET" and resp.status_code < 400 and resp.content:
            try:
                import json as _json
                import watermark_helper
                import vault_manager

                parsed = _json.loads(resp.content.decode("utf-8", errors="replace"))
                lst = parsed if isinstance(parsed, list) else (
                    parsed.get("accounts") or parsed.get("data") or [] if isinstance(parsed, dict) else []
                )
                accs = [a for a in lst if isinstance(a, dict)]
                if accs:
                    watermark_helper.save_autopub_accounts_cache(accs)
                    vault_manager.sync_profiles_from_autopub_accounts(accs, force=True)
            except Exception:
                pass

        ct = resp.headers.get("Content-Type", "application/json; charset=utf-8")
        sub_norm = subpath.strip("/").lower()
        if sub_norm.startswith("media/gdrive/"):
            if sub_norm in ("media/gdrive/disconnect", "media/gdrive/connect", "media/gdrive/config") or request.method != "GET":
                _invalidate_local_drive_cache(api_url)
            elif sub_norm == "media/gdrive/status" and resp.status_code < 400 and resp.content:
                try:
                    import json as _json

                    st_obj = _json.loads(resp.content.decode("utf-8", errors="replace"))
                    if isinstance(st_obj, dict) and not st_obj.get("connected"):
                        _invalidate_local_drive_cache(api_url)
                except Exception:
                    pass
        if resp.status_code < 400 and resp.content and "json" in ct.lower():
            normalized_bytes = _normalize_autopub_response_urls(resp.content)
            if normalized_bytes is not None:
                return Response(normalized_bytes, status=resp.status_code, content_type=ct)
        return Response(resp.content, status=resp.status_code, content_type=ct)
    except requests.RequestException as exc:
        return jsonify({"message": f"Không upload được lên AutoPub server: {exc}"}), 502


@autopub_bp.route("/api/autopub/studio-videos/toggle-published", methods=["POST"])
def api_autopub_toggle_studio_published():
    from gdrive_uploader import load_published_registry, resolve_safe_studio_mp4, save_published_registry

    body = request.get_json(silent=True) or {}
    file_name = body.get("fileName") or ""
    is_published = bool(body.get("isPublished"))
    final_dir = Path(current_app.config.get("FINAL_DIR") or (_BASE_DIR / "output" / "final"))
    registry_path = final_dir.parent / "published_registry.json"
    try:
        safe_name, _ = resolve_safe_studio_mp4(final_dir, file_name)
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400
    except FileNotFoundError as exc:
        return jsonify({"message": str(exc)}), 404

    reg = load_published_registry(registry_path)
    prev = reg.get(safe_name) if isinstance(reg.get(safe_name), dict) else {}
    reg[safe_name] = {
        **prev,
        "isPublished": is_published,
        "publishedAt": prev.get("publishedAt") if is_published else None,
    }
    save_published_registry(registry_path, reg)
    return jsonify({"success": True, "fileName": safe_name, "isPublished": is_published})


@autopub_bp.route("/api/autopub/local-drive-prefs", methods=["GET", "POST"])
def api_autopub_local_drive_prefs():
    from gdrive_uploader import load_drive_prefs, save_drive_prefs

    final_dir = Path(current_app.config.get("FINAL_DIR") or (_BASE_DIR / "output" / "final"))
    if request.method == "GET":
        p = load_drive_prefs(final_dir)
        return jsonify({
            "auto_upload": p["auto_upload"],
            "delete_local": p["delete_local"],
            "retention_mode": p.get("retention_mode", "keep_latest_5"),
            "drive_retention_days": p.get("drive_retention_days", 15),
            "drive_retention_scope": p.get("drive_retention_scope", "pending_only"),
            "lifecycle_sheet_id": p.get("lifecycle_sheet_id", ""),
            "has_token": bool(p["token"]),
        })
    body = request.get_json(silent=True) or {}
    saved = save_drive_prefs(final_dir, body)
    _invalidate_local_drive_cache(autopub_api_base())
    return jsonify({"success": True, **saved})


@autopub_bp.route("/uploads/<path:subpath>", methods=["GET"])
def proxy_autopub_uploads(subpath: str):
    origin = autopub_origin()
    target_url = f"{origin}/uploads/{subpath.lstrip('/')}"
    fwd_headers: Dict[str, str] = {}
    if request.headers.get("Range"):
        fwd_headers["Range"] = request.headers["Range"]
    try:
        upstream = requests.get(target_url, headers=fwd_headers, stream=True, timeout=30.0)
        resp_headers = {}
        for h in ("Content-Length", "Content-Range", "Accept-Ranges", "Cache-Control"):
            if h in upstream.headers:
                resp_headers[h] = upstream.headers[h]
        return Response(
            upstream.iter_content(chunk_size=65536),
            status=upstream.status_code,
            content_type=upstream.headers.get("Content-Type", "application/octet-stream"),
            headers=resp_headers,
        )
    except requests.exceptions.RequestException as exc:
        return jsonify({"error": f"Không tải được media từ AutoPub: {exc}"}), 502


@autopub_bp.route("/output-final/<path:subpath>", methods=["GET"])
def serve_output_final(subpath: str):
    final_dir = current_app.config.get("FINAL_DIR") or str(_BASE_DIR / "output" / "final")
    return send_from_directory(final_dir, subpath, conditional=True)


@autopub_bp.route("/accounts", methods=["GET"])
def autopub_oauth_callback_landing():
    _invalidate_local_drive_cache(autopub_api_base())
    qs = request.query_string.decode("utf-8", errors="ignore")
    dest = "/?tab=autopub&subtab=accounts"
    if qs:
        dest = f"{dest}&{qs}"
    return redirect(dest, code=302)
