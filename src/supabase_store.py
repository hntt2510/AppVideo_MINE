"""
Supabase PostgREST Cloud Store & SQLite Sync Bridge
===================================================
Lưu trữ dữ liệu Python Studio (Gemini API keys, Proxies, Studio Settings,
Reup Settings, Reup Jobs, Creator Crawler & Market Intelligence) trực tiếp
lên Supabase qua HTTPS PostgREST (`SUPABASE_URL` + `SUPABASE_SERVICE_ROLE_KEY`),
tự động fallback về SQLite/JSON local khi chưa cấu hình hoặc mất mạng.
"""

from __future__ import annotations

import atexit
import copy
import gzip
import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import requests

SRC_DIR = Path(__file__).resolve().parent
BASE_DIR = SRC_DIR.parent
ENV_PATH = BASE_DIR / ".env"
SCHEMA_SQL_PATH = BASE_DIR / "supabase" / "studio_schema.sql"
SNAPSHOT_BUCKET = "studio-snapshots"
DEFAULT_RAILWAY_ORIGIN = "https://appvideomine-production.up.railway.app"

_ENV_LOCK = threading.Lock()
_HTTP_LOCAL = threading.local()
_RUNTIME_LOCK = threading.Lock()
_RUNTIME_CONFIG: Optional[Dict[str, str]] = None
_RUNTIME_ACCOUNT: Dict[str, str] = {}
_RUNTIME_VAULT_CACHE: Dict[str, str] = {}
_RUNTIME_VAULT_WS: str = ""
_RUNTIME_LAST_FAIL_TS: float = 0.0
_RUNTIME_LAST_ERROR: str = ""
_BUCKET_READY: set = set()
_SNAPSHOT_LOCK = threading.Lock()
_SNAPSHOT_TIMERS: Dict[str, threading.Timer] = {}
_SNAPSHOT_SERIALIZERS: Dict[str, Callable[[], Optional[bytes]]] = {}
_SNAPSHOT_HASHES: Dict[str, str] = {}
_SNAPSHOT_DIRTY: set = set()

STUDIO_TABLES = (
    "studio_gemini_keys",
    "studio_proxies",
    "studio_settings",
    "studio_reup_settings",
    "studio_reup_jobs",
    "studio_creator_profiles",
    "studio_creator_videos",
    "studio_creator_reup_jobs",
    "studio_market_items",
    "studio_market_reports",
    "studio_platform_cookies",
    "studio_account_vault",
)


def _read_env_file(env_path: Path = ENV_PATH) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not env_path.exists():
        return out
    try:
        for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, _, v = s.partition("=")
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def _normalize_supabase_url(url: str) -> str:
    clean = (url or "").strip().rstrip("/")
    for suffix in ("/rest/v1", "/auth/v1", "/storage/v1"):
        if clean.lower().endswith(suffix):
            clean = clean[: -len(suffix)].rstrip("/")
            break
    return clean


def _normalize_railway_origin(url: str) -> str:
    clean = (url or "").strip().rstrip("/")
    if clean.lower().endswith("/api"):
        clean = clean[:-4].rstrip("/")
    return clean


def _write_env_updates(updates: Dict[str, str], *, remove_keys: tuple = ()) -> None:
    """Atomically update or remove keys in `.env` while preserving comments and other keys."""
    remove_set = set(remove_keys)
    with _ENV_LOCK:
        existing_lines = ENV_PATH.read_text(encoding="utf-8", errors="ignore").splitlines() if ENV_PATH.exists() else []
        seen = set()
        new_lines: List[str] = []
        for raw in existing_lines:
            s = raw.strip()
            if s and not s.startswith("#") and "=" in s:
                k = s.split("=", 1)[0].strip()
                if k in remove_set and k not in updates:
                    os.environ.pop(k, None)
                    continue
                if k in updates:
                    new_lines.append(f"{k}={updates[k]}")
                    seen.add(k)
                    continue
            new_lines.append(raw)

        for k, v in updates.items():
            if k not in seen:
                new_lines.append(f"{k}={v}")

        ENV_PATH.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        for k, v in updates.items():
            os.environ[k] = v


def cancel_pending_snapshots(*, flush_current: bool = True) -> None:
    """Flush optional dirty snapshots for the active workspace, then cancel all queued timers."""
    if flush_current:
        try:
            flush_all_snapshots(force=False)
        except Exception:
            pass
    with _SNAPSHOT_LOCK:
        for _name, timer in list(_SNAPSHOT_TIMERS.items()):
            try:
                timer.cancel()
            except Exception:
                pass
        _SNAPSHOT_TIMERS.clear()
        _SNAPSHOT_DIRTY.clear()


def set_runtime_supabase_config(
    url: str,
    service_key: str,
    workspace: str = "default",
    *,
    account_info: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Store Supabase credentials in process RAM only (never written to local `.env`)."""
    global _RUNTIME_CONFIG, _RUNTIME_ACCOUNT, _RUNTIME_VAULT_CACHE, _RUNTIME_VAULT_WS
    global _RUNTIME_LAST_FAIL_TS, _RUNTIME_LAST_ERROR
    clean_url = _normalize_supabase_url(url)
    clean_key = (service_key or "").strip()
    clean_ws = (workspace or "").strip() or "default"
    try:
        prev_ws = get_workspace()
    except Exception:
        prev_ws = ""
    if prev_ws and prev_ws != clean_ws:
        cancel_pending_snapshots(flush_current=True)
    with _RUNTIME_LOCK:
        _RUNTIME_CONFIG = {"url": clean_url, "key": clean_key, "workspace": clean_ws}
        if account_info is not None:
            _RUNTIME_ACCOUNT = {
                "user_id": str(account_info.get("user_id") or ""),
                "email": str(account_info.get("email") or ""),
                "name": str(account_info.get("name") or ""),
                "jwt": str(account_info.get("jwt") or ""),
                "railway_url": str(account_info.get("railway_url") or ""),
            }
        if _RUNTIME_VAULT_WS != clean_ws:
            _RUNTIME_VAULT_CACHE = {}
            _RUNTIME_VAULT_WS = clean_ws
        _RUNTIME_LAST_FAIL_TS = 0.0
        _RUNTIME_LAST_ERROR = ""
        # Ensure RAM session overrides any stale process env from previous local `.env` saves
        for k in ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_WORKSPACE"):
            os.environ.pop(k, None)
        return dict(_RUNTIME_CONFIG)


def clear_runtime_supabase_config() -> None:
    global _RUNTIME_CONFIG, _RUNTIME_ACCOUNT, _RUNTIME_VAULT_CACHE, _RUNTIME_VAULT_WS
    global _RUNTIME_LAST_FAIL_TS, _RUNTIME_LAST_ERROR
    cancel_pending_snapshots(flush_current=False)
    with _RUNTIME_LOCK:
        _RUNTIME_CONFIG = None
        _RUNTIME_ACCOUNT = {}
        _RUNTIME_VAULT_CACHE = {}
        _RUNTIME_VAULT_WS = ""
        _RUNTIME_LAST_FAIL_TS = 0.0
        _RUNTIME_LAST_ERROR = ""


def get_runtime_account_info() -> Dict[str, Any]:
    with _RUNTIME_LOCK:
        acc = dict(_RUNTIME_ACCOUNT)
    return {
        "logged_in": bool(acc.get("user_id") and acc.get("jwt")),
        "user_id": acc.get("user_id", ""),
        "email": acc.get("email", ""),
        "name": acc.get("name", ""),
        "railway_url": acc.get("railway_url", ""),
    }


def _get_bootstrap_env() -> Dict[str, str]:
    file_env = _read_env_file()
    railway_url = _normalize_railway_origin(
        os.environ.get("RAILWAY_BOOTSTRAP_URL")
        or file_env.get("RAILWAY_BOOTSTRAP_URL")
        or os.environ.get("AUTOPUB_API_URL")
        or file_env.get("AUTOPUB_API_URL")
        or DEFAULT_RAILWAY_ORIGIN
    )
    password = (
        os.environ.get("STUDIO_BOOTSTRAP_PASSWORD")
        or file_env.get("STUDIO_BOOTSTRAP_PASSWORD")
        or ""
    ).strip()
    return {"railway_url": railway_url, "password": password}


def _load_vault_cache_locked() -> Dict[str, str]:
    global _RUNTIME_VAULT_CACHE, _RUNTIME_VAULT_WS
    ws = get_workspace()
    client = get_client()
    if client is None:
        return {}
    try:
        rows = client.select("studio_account_vault", {"workspace": f"eq.{ws}", "select": "key_name,value_text"})
        data = {str(r["key_name"]): str(r.get("value_text") or "") for r in rows if r.get("key_name")}
        with _RUNTIME_LOCK:
            _RUNTIME_VAULT_CACHE = data
            _RUNTIME_VAULT_WS = ws
        return dict(data)
    except Exception:
        return {}


def get_all_vault_items() -> Dict[str, str]:
    ws = get_workspace()
    with _RUNTIME_LOCK:
        if _RUNTIME_VAULT_WS == ws and _RUNTIME_VAULT_CACHE:
            return dict(_RUNTIME_VAULT_CACHE)
    return _load_vault_cache_locked()


def get_vault_item(key_name: str, default: str = "") -> str:
    clean_name = (key_name or "").strip()
    if not clean_name or not is_configured():
        return default
    ws = get_workspace()
    with _RUNTIME_LOCK:
        if _RUNTIME_VAULT_WS == ws and clean_name in _RUNTIME_VAULT_CACHE:
            return _RUNTIME_VAULT_CACHE[clean_name]
    data = _load_vault_cache_locked()
    return data.get(clean_name, default)


def set_vault_item(key_name: str, value_text: str) -> bool:
    global _RUNTIME_VAULT_WS
    clean_name = (key_name or "").strip()
    if not clean_name:
        return False
    client = get_client()
    if client is None:
        return False
    ws = get_workspace()
    client.upsert(
        "studio_account_vault",
        [{"workspace": ws, "key_name": clean_name, "value_text": str(value_text or "")}],
        on_conflict="workspace,key_name",
        returning="minimal",
    )
    with _RUNTIME_LOCK:
        if _RUNTIME_VAULT_WS != ws:
            _RUNTIME_VAULT_CACHE.clear()
            _RUNTIME_VAULT_WS = ws
        _RUNTIME_VAULT_CACHE[clean_name] = str(value_text or "")
    return True


def delete_vault_item(key_name: str) -> bool:
    clean_name = (key_name or "").strip()
    if not clean_name:
        return False
    client = get_client()
    if client is None:
        return False
    ws = get_workspace()
    client.delete("studio_account_vault", {"workspace": f"eq.{ws}", "key_name": f"eq.{clean_name}"})
    with _RUNTIME_LOCK:
        if _RUNTIME_VAULT_WS == ws:
            _RUNTIME_VAULT_CACHE.pop(clean_name, None)
    return True


def get_runtime_studio_api_token() -> str:
    if os.environ.get("APP_VIDEO_DISABLE_SUPABASE", "").strip() == "1":
        return ""
    if not is_configured():
        return ""
    return (get_vault_item("studio_api_token", "") or "").strip()


def list_platform_cookies() -> List[Dict[str, Any]]:
    client = get_client()
    if client is None:
        return []
    ws = get_workspace()
    try:
        return client.select("studio_platform_cookies", {"workspace": f"eq.{ws}", "order": "platform.asc"})
    except Exception:
        return []


def save_platform_cookie(
    platform: str,
    netscape_text: str,
    cookie_count: int = 0,
    domains: Optional[List[str]] = None,
) -> bool:
    clean_plat = (platform or "").strip().lower()
    if not clean_plat:
        return False
    client = get_client()
    if client is None:
        return False
    ws = get_workspace()
    client.upsert(
        "studio_platform_cookies",
        [{
            "workspace": ws,
            "platform": clean_plat,
            "netscape_text": str(netscape_text or ""),
            "cookie_count": int(cookie_count or 0),
            "domains_json": list(domains or []),
        }],
        on_conflict="workspace,platform",
        returning="minimal",
    )
    return True


def delete_platform_cookies(platform: Optional[str] = None) -> bool:
    client = get_client()
    if client is None:
        return False
    ws = get_workspace()
    filters = {"workspace": f"eq.{ws}"}
    if platform:
        filters["platform"] = f"eq.{platform.strip().lower()}"
    client.delete("studio_platform_cookies", filters)
    return True


def migrate_workspace_if_empty(source_ws: str = "default", target_ws: Optional[str] = None) -> Dict[str, Any]:
    """Copy existing Studio tables & storage snapshots from `source_ws` into `target_ws` when `target_ws` is empty."""
    client = get_client()
    if client is None:
        return {"migrated": False, "reason": "unconfigured", "counts": {}}
    dst = (target_ws or get_workspace()).strip() or "default"
    src = (source_ws or "default").strip() or "default"
    if dst == src:
        return {"migrated": False, "reason": "same_workspace", "counts": {}}

    check_tables = (
        ("studio_gemini_keys", "id"),
        ("studio_proxies", "id"),
        ("studio_settings", "id"),
        ("studio_reup_settings", "workspace"),
        ("studio_platform_cookies", "platform"),
        ("studio_account_vault", "key_name"),
    )
    for tbl, col in check_tables:
        try:
            if client.count(tbl, {"workspace": f"eq.{dst}", "select": col}) > 0:
                return {"migrated": False, "reason": "target_not_empty", "counts": {}}
        except Exception:
            pass
    for snap in ("market_intel", "creator_reup"):
        try:
            if client.download_object(SNAPSHOT_BUCKET, f"{dst}/{snap}.db.gz"):
                return {"migrated": False, "reason": "target_snapshot_exists", "counts": {}}
        except Exception:
            pass

    migrated_counts: Dict[str, int] = {}
    table_specs = (
        ("studio_gemini_keys", "workspace,api_key", True),
        ("studio_proxies", "workspace,proxy_url", True),
        ("studio_settings", "workspace,key", True),
        ("studio_reup_settings", "workspace", False),
        ("studio_reup_jobs", "job_id", False),
        ("studio_platform_cookies", "workspace,platform", False),
        ("studio_account_vault", "workspace,key_name", False),
    )
    for tbl, conflict, strip_id in table_specs:
        try:
            rows = client.select(tbl, {"workspace": f"eq.{src}"})
            if not rows:
                continue
            payload = []
            for r in rows:
                item = dict(r)
                if strip_id:
                    item.pop("id", None)
                item.pop("created_at", None)
                item.pop("updated_at", None)
                item["workspace"] = dst
                if tbl == "studio_reup_jobs" and item.get("job_id"):
                    item["job_id"] = f"{dst}_{item['job_id']}"
                payload.append(item)
            for batch in _chunks(payload, 100):
                client.upsert(tbl, batch, on_conflict=conflict, returning="minimal")
            migrated_counts[tbl] = len(payload)
        except Exception:
            pass

    for snap in ("creator_reup", "market_intel"):
        try:
            gz = client.download_object(SNAPSHOT_BUCKET, f"{src}/{snap}.db.gz")
            if gz:
                client.upload_object(SNAPSHOT_BUCKET, f"{dst}/{snap}.db.gz", gz, content_type="application/gzip")
                migrated_counts[f"snapshot_{snap}"] = 1
        except Exception:
            pass

    return {"migrated": bool(migrated_counts), "source": src, "target": dst, "counts": migrated_counts}


def unlock_from_railway_jwt(
    railway_url: str,
    jwt_token: str,
    *,
    user_info: Optional[Dict[str, Any]] = None,
    migrate_default: bool = True,
) -> Dict[str, Any]:
    """Unlock Supabase credentials and per-account workspace (`user_<id>`) in RAM via Railway JWT."""
    global _RUNTIME_LAST_FAIL_TS, _RUNTIME_LAST_ERROR
    origin = _normalize_railway_origin(railway_url or _get_bootstrap_env()["railway_url"])
    token = (jwt_token or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not origin or not origin.startswith(("http://", "https://")):
        raise ValueError("URL Railway không hợp lệ.")
    if not token:
        raise ValueError("Thiếu JWT đăng nhập tài khoản.")

    endpoint = f"{origin}/api/settings/supabase-session"
    try:
        resp = _get_session().get(
            endpoint,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=10.0,
        )
    except Exception as exc:
        with _RUNTIME_LOCK:
            _RUNTIME_LAST_FAIL_TS = time.time()
            _RUNTIME_LAST_ERROR = f"Không kết nối được tới Railway: {exc}"
        raise RuntimeError(_RUNTIME_LAST_ERROR) from exc

    if resp.status_code >= 400:
        msg = resp.text[:240]
        try:
            ej = resp.json()
            msg = str(ej.get("message") or ej.get("error") or msg)
        except Exception:
            pass
        raise ValueError(f"Railway ({resp.status_code}): {msg}")

    data = resp.json() if resp.text.strip() else {}
    sb_url = _normalize_supabase_url(str(data.get("url") or ""))
    sb_key = str(data.get("service_key") or data.get("key") or "").strip()
    uid = str(data.get("user_id") or (user_info or {}).get("id") or "").strip()
    sb_ws = str(data.get("workspace") or (f"user_{uid}" if uid else "default")).strip() or "default"
    if not sb_url or not sb_key:
        raise RuntimeError("Railway chưa cấu hình SUPABASE_URL hoặc SUPABASE_SERVICE_ROLE_KEY.")

    set_runtime_supabase_config(
        sb_url,
        sb_key,
        sb_ws,
        account_info={
            "user_id": uid,
            "email": str((user_info or {}).get("email") or ""),
            "name": str((user_info or {}).get("name") or ""),
            "jwt": token,
            "railway_url": origin,
        },
    )
    mig_res = {"migrated": False, "counts": {}}
    if migrate_default and sb_ws != "default":
        try:
            mig_res = migrate_workspace_if_empty("default", sb_ws)
        except Exception:
            pass
    _load_vault_cache_locked()

    return {
        "configured": True,
        "source": "railway_ram",
        "url": sb_url,
        "masked_key": mask_secret(sb_key),
        "workspace": sb_ws,
        "user": get_runtime_account_info(),
        "migration": mig_res,
    }


def login_with_railway_account(
    railway_url: str,
    email: str,
    password: str,
    *,
    migrate_default: bool = True,
) -> Dict[str, Any]:
    """Authenticate email/password against Railway and immediately unlock that account's Supabase workspace in RAM."""
    origin = _normalize_railway_origin(railway_url or _get_bootstrap_env()["railway_url"])
    clean_email = (email or "").strip()
    clean_pw = (password or "")
    if not origin or not origin.startswith(("http://", "https://")):
        raise ValueError("URL Railway không hợp lệ.")
    if not clean_email or not clean_pw:
        raise ValueError("Vui lòng nhập đầy đủ Email và Mật khẩu tài khoản.")

    try:
        resp = _get_session().post(
            f"{origin}/api/auth/login",
            json={"email": clean_email, "password": clean_pw},
            headers={"Content-Type": "application/json"},
            timeout=10.0,
        )
    except Exception as exc:
        raise RuntimeError(f"Không kết nối được tới Railway: {exc}") from exc

    if resp.status_code >= 400:
        msg = resp.text[:240]
        try:
            ej = resp.json()
            msg = str(ej.get("message") or ej.get("error") or msg)
        except Exception:
            pass
        raise ValueError(f"Đăng nhập thất bại ({resp.status_code}): {msg}")

    login_data = resp.json() if resp.text.strip() else {}
    jwt_token = str(login_data.get("accessToken") or login_data.get("access_token") or "").strip()
    user_info = login_data.get("user") if isinstance(login_data.get("user"), dict) else {"email": clean_email}
    if not jwt_token:
        raise RuntimeError("Railway không trả về accessToken khi đăng nhập.")

    unlocked = unlock_from_railway_jwt(
        origin,
        jwt_token,
        user_info=user_info,
        migrate_default=migrate_default,
    )
    return {
        **unlocked,
        "accessToken": jwt_token,
        "auth_user": user_info,
    }


def logout_account_session() -> None:
    flush_all_snapshots(force=False)
    clear_runtime_supabase_config()


def unlock_from_railway(
    railway_url: str = "",
    password: str = "",
    *,
    remember_in_env: bool = False,
    strip_local_supabase_keys: bool = False,
) -> Dict[str, Any]:
    """Fetch SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY into RAM from Railway using password."""
    global _RUNTIME_LAST_FAIL_TS, _RUNTIME_LAST_ERROR

    env_boot = _get_bootstrap_env()
    origin = _normalize_railway_origin(railway_url or env_boot["railway_url"])
    pwd = (password or env_boot["password"]).strip()
    if not origin or not origin.startswith(("http://", "https://")):
        raise ValueError("URL Railway không hợp lệ (phải bắt đầu bằng https:// hoặc http://).")
    if not pwd:
        raise ValueError("Vui lòng nhập mật khẩu Studio Bootstrap.")

    endpoint = f"{origin}/api/settings/supabase-bootstrap"
    try:
        resp = _get_session().post(
            endpoint,
            json={"password": pwd},
            headers={"Content-Type": "application/json", "x-studio-password": pwd},
            timeout=8.0,
        )
    except Exception as exc:
        with _RUNTIME_LOCK:
            _RUNTIME_LAST_FAIL_TS = time.time()
            _RUNTIME_LAST_ERROR = f"Không kết nối được tới Railway: {exc}"
        raise RuntimeError(_RUNTIME_LAST_ERROR) from exc

    if resp.status_code >= 400:
        msg = resp.text[:240]
        try:
            err_json = resp.json()
            msg = str(err_json.get("message") or err_json.get("error") or msg)
        except Exception:
            pass
        with _RUNTIME_LOCK:
            _RUNTIME_LAST_FAIL_TS = time.time()
            _RUNTIME_LAST_ERROR = f"Railway ({resp.status_code}): {msg}"
        raise ValueError(_RUNTIME_LAST_ERROR)

    data = resp.json() if resp.text.strip() else {}
    sb_url = _normalize_supabase_url(str(data.get("url") or ""))
    sb_key = str(data.get("service_key") or data.get("key") or "").strip()
    sb_ws = str(data.get("workspace") or "default").strip() or "default"
    if not sb_url or not sb_key:
        raise RuntimeError("Railway chưa cấu hình SUPABASE_URL hoặc SUPABASE_SERVICE_ROLE_KEY.")

    set_runtime_supabase_config(sb_url, sb_key, sb_ws)
    if remember_in_env:
        _write_env_updates(
            {
                "RAILWAY_BOOTSTRAP_URL": origin,
                "STUDIO_BOOTSTRAP_PASSWORD": pwd,
            },
            remove_keys=("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_KEY") if strip_local_supabase_keys else (),
        )
    elif strip_local_supabase_keys:
        _write_env_updates(
            {},
            remove_keys=("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_KEY", "RAILWAY_BOOTSTRAP_URL", "STUDIO_BOOTSTRAP_PASSWORD"),
        )

    return {
        "configured": True,
        "source": "railway_ram",
        "url": sb_url,
        "masked_key": mask_secret(sb_key),
        "workspace": sb_ws,
        "railway_url": origin,
    }


def get_supabase_config() -> Dict[str, str]:
    if os.environ.get("APP_VIDEO_DISABLE_SUPABASE", "").strip() == "1":
        return {"url": "", "key": "", "workspace": "default"}

    env_url = _normalize_supabase_url(os.environ.get("SUPABASE_URL") or "")
    env_key = (
        os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
        or os.environ.get("SUPABASE_KEY")
        or os.environ.get("SUPABASE_ANON_KEY")
        or ""
    ).strip()
    env_ws = (os.environ.get("SUPABASE_WORKSPACE") or "default").strip() or "default"
    if env_url and env_key:
        return {"url": env_url, "key": env_key, "workspace": env_ws}

    with _RUNTIME_LOCK:
        if _RUNTIME_CONFIG and _RUNTIME_CONFIG.get("url") and _RUNTIME_CONFIG.get("key"):
            return dict(_RUNTIME_CONFIG)
        too_soon = (time.time() - _RUNTIME_LAST_FAIL_TS) < 15.0

    file_env = _read_env_file()
    url = _normalize_supabase_url(file_env.get("SUPABASE_URL") or "")
    key = (
        file_env.get("SUPABASE_SERVICE_ROLE_KEY")
        or file_env.get("SUPABASE_KEY")
        or file_env.get("SUPABASE_ANON_KEY")
        or ""
    ).strip()
    workspace = (
        os.environ.get("SUPABASE_WORKSPACE")
        or file_env.get("SUPABASE_WORKSPACE")
        or "default"
    ).strip() or "default"
    if url and key:
        return {"url": url, "key": key, "workspace": workspace}

    boot = _get_bootstrap_env()
    if boot["railway_url"] and boot["password"] and not too_soon:
        try:
            unlock_from_railway(boot["railway_url"], boot["password"], remember_in_env=False)
            with _RUNTIME_LOCK:
                if _RUNTIME_CONFIG:
                    return dict(_RUNTIME_CONFIG)
        except Exception:
            pass

    return {"url": "", "key": "", "workspace": workspace}


def is_configured() -> bool:
    cfg = get_supabase_config()
    return bool(cfg["url"] and cfg["key"])


def mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 12:
        return "*" * len(s)
    return f"{s[:8]}...{s[-4:]}"


def save_supabase_config(url: str, service_key: str = "", workspace: str = "default") -> Dict[str, Any]:
    """Persist SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, SUPABASE_WORKSPACE into `.env` safely."""
    clean_url = _normalize_supabase_url(url)
    if clean_url and not clean_url.startswith(("http://", "https://")):
        raise ValueError("SUPABASE_URL phải bắt đầu bằng https://")
    clean_ws = (workspace or "").strip() or "default"
    clean_key = (service_key or "").strip()

    with _ENV_LOCK:
        cur_env = _read_env_file()
        final_key = clean_key or cur_env.get("SUPABASE_SERVICE_ROLE_KEY") or cur_env.get("SUPABASE_KEY") or ""

        updates = {
            "SUPABASE_URL": clean_url,
            "SUPABASE_WORKSPACE": clean_ws,
        }
        if final_key:
            updates["SUPABASE_SERVICE_ROLE_KEY"] = final_key

    _write_env_updates(updates)
    clear_runtime_supabase_config()

    return {
        "configured": bool(clean_url and final_key),
        "url": clean_url,
        "masked_key": mask_secret(final_key),
        "workspace": clean_ws,
    }


_SELECT_CACHE: Dict[Any, Any] = {}
_SELECT_CACHE_LOCK = threading.Lock()
_SELECT_CACHE_TTL = 15.0


def _invalidate_select_cache() -> None:
    with _SELECT_CACHE_LOCK:
        _SELECT_CACHE.clear()


def _get_session() -> requests.Session:
    sess = getattr(_HTTP_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        _HTTP_LOCAL.session = sess
    return sess


class SupabaseRestClient:
    """Lightweight PostgREST wrapper for Supabase tables."""

    def __init__(self, url: str, key: str, timeout: float = 8.0) -> None:
        self.url = _normalize_supabase_url(url)
        self.key = (key or "").strip()
        self.timeout = timeout

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        hdrs = {
            "apikey": self.key,
            "Content-Type": "application/json",
        }
        # New Supabase opaque keys (`sb_secret_...`, `sb_publishable_...`) are NOT JWTs;
        # sending them in `Authorization: Bearer` triggers JWT verification errors on PostgREST.
        if self.key and not self.key.startswith(("sb_secret_", "sb_publishable_")):
            hdrs["Authorization"] = f"Bearer {self.key}"
        if extra:
            hdrs.update(extra)
        return hdrs

    def _endpoint(self, table: str) -> str:
        return f"{self.url}/rest/v1/{table}"

    def select(self, table: str, params: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
        cache_key = (self.url, self.key, table, json.dumps(params or {}, sort_keys=True))
        now = time.monotonic()
        with _SELECT_CACHE_LOCK:
            hit = _SELECT_CACHE.get(cache_key)
            if hit and now - hit[0] < _SELECT_CACHE_TTL:
                return copy.deepcopy(hit[1])
        resp = _get_session().get(
            self._endpoint(table),
            headers=self._headers(),
            params=params or {},
            timeout=self.timeout,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Supabase SELECT {table} ({resp.status_code}): {resp.text[:240]}")
        data = resp.json()
        out = data if isinstance(data, list) else []
        with _SELECT_CACHE_LOCK:
            _SELECT_CACHE[cache_key] = (now, copy.deepcopy(out))
        return out

    def upsert(
        self,
        table: str,
        rows: Any,
        *,
        on_conflict: Optional[str] = None,
        returning: str = "representation",
    ) -> List[Dict[str, Any]]:
        params: Dict[str, str] = {}
        if on_conflict:
            params["on_conflict"] = on_conflict
        prefer = f"resolution=merge-duplicates,return={returning}"
        _invalidate_select_cache()
        resp = _get_session().post(
            self._endpoint(table),
            headers=self._headers({"Prefer": prefer}),
            params=params,
            data=json.dumps(rows, ensure_ascii=False),
            timeout=self.timeout,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Supabase UPSERT {table} ({resp.status_code}): {resp.text[:240]}")
        if returning == "minimal" or not resp.text.strip():
            return []
        data = resp.json()
        return data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])

    def patch(self, table: str, filters: Dict[str, str], payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        _invalidate_select_cache()
        resp = _get_session().patch(
            self._endpoint(table),
            headers=self._headers({"Prefer": "return=representation"}),
            params=filters,
            data=json.dumps(payload, ensure_ascii=False),
            timeout=self.timeout,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Supabase PATCH {table} ({resp.status_code}): {resp.text[:240]}")
        data = resp.json() if resp.text.strip() else []
        return data if isinstance(data, list) else []

    def delete(self, table: str, filters: Dict[str, str]) -> List[Dict[str, Any]]:
        _invalidate_select_cache()
        resp = _get_session().delete(
            self._endpoint(table),
            headers=self._headers({"Prefer": "return=representation"}),
            params=filters,
            timeout=self.timeout,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Supabase DELETE {table} ({resp.status_code}): {resp.text[:240]}")
        data = resp.json() if resp.text.strip() else []
        return data if isinstance(data, list) else []

    def count(self, table: str, filters: Optional[Dict[str, str]] = None) -> int:
        params = dict(filters or {})
        params.setdefault("select", "id")
        resp = _get_session().get(
            self._endpoint(table),
            headers=self._headers({"Prefer": "count=exact", "Range": "0-0"}),
            params=params,
            timeout=self.timeout,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Supabase COUNT {table} ({resp.status_code}): {resp.text[:240]}")
        cr = resp.headers.get("Content-Range", "")
        if "/" in cr:
            tail = cr.rsplit("/", 1)[-1].strip()
            if tail.isdigit():
                return int(tail)
        data = resp.json() if resp.text.strip() else []
        return len(data) if isinstance(data, list) else 0

    def _storage_headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        hdrs: Dict[str, str] = {"apikey": self.key}
        if self.key and not self.key.startswith(("sb_secret_", "sb_publishable_")):
            hdrs["Authorization"] = f"Bearer {self.key}"
        if extra:
            hdrs.update(extra)
        return hdrs

    def ensure_bucket(self, bucket: str = SNAPSHOT_BUCKET, *, public: bool = False) -> None:
        cache_key = (self.url, bucket)
        if cache_key in _BUCKET_READY:
            return
        resp = _get_session().get(
            f"{self.url}/storage/v1/bucket/{bucket}",
            headers=self._storage_headers(),
            timeout=self.timeout,
        )
        if resp.status_code == 200:
            _BUCKET_READY.add(cache_key)
            return
        if resp.status_code in (400, 404):
            cr = _get_session().post(
                f"{self.url}/storage/v1/bucket",
                headers=self._storage_headers({"Content-Type": "application/json"}),
                data=json.dumps({"id": bucket, "name": bucket, "public": bool(public)}),
                timeout=self.timeout,
            )
            if cr.status_code in (200, 201, 409):
                _BUCKET_READY.add(cache_key)
                return
            raise RuntimeError(f"Supabase CREATE BUCKET {bucket} ({cr.status_code}): {cr.text[:240]}")
        raise RuntimeError(f"Supabase GET BUCKET {bucket} ({resp.status_code}): {resp.text[:240]}")

    def upload_object(
        self,
        bucket: str,
        object_path: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> None:
        self.ensure_bucket(bucket)
        clean_path = object_path.lstrip("/")
        resp = _get_session().post(
            f"{self.url}/storage/v1/object/{bucket}/{clean_path}",
            headers=self._storage_headers({"Content-Type": content_type, "x-upsert": "true"}),
            data=data,
            timeout=max(self.timeout, 30.0),
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Supabase STORAGE UPLOAD {bucket}/{clean_path} ({resp.status_code}): {resp.text[:240]}")

    def download_object(self, bucket: str, object_path: str) -> Optional[bytes]:
        clean_path = object_path.lstrip("/")
        resp = _get_session().get(
            f"{self.url}/storage/v1/object/{bucket}/{clean_path}",
            headers=self._storage_headers(),
            timeout=max(self.timeout, 30.0),
        )
        if resp.status_code in (400, 404):
            low = (resp.text or "").lower()
            if resp.status_code == 404 or "not_found" in low or "not found" in low:
                return None
        if resp.status_code >= 400:
            raise RuntimeError(f"Supabase STORAGE DOWNLOAD {bucket}/{clean_path} ({resp.status_code}): {resp.text[:240]}")
        return resp.content


def _normalize_sqlite_bytes_for_memory(raw_bytes: bytes) -> bytes:
    """Clear WAL header flags (offsets 18-19) so SQLite deserialize() opens cleanly in :memory:."""
    if len(raw_bytes) >= 20 and raw_bytes[:16] == b"SQLite format 3\x00":
        if raw_bytes[18] == 2 or raw_bytes[19] == 2:
            buf = bytearray(raw_bytes)
            buf[18] = 1
            buf[19] = 1
            return bytes(buf)
    return raw_bytes


def upload_sqlite_bytes(
    name: str,
    raw_bytes: bytes,
    *,
    expected_workspace: Optional[str] = None,
) -> bool:
    """Compress raw SQLite bytes with gzip and upload to Supabase Storage if changed."""
    if not raw_bytes:
        return False
    raw_bytes = _normalize_sqlite_bytes_for_memory(raw_bytes)
    client = get_client()
    if client is None:
        return False
    ws = get_workspace()
    if expected_workspace and ws != expected_workspace:
        return False
    digest = hashlib.sha256(raw_bytes).hexdigest()
    cache_key = f"{ws}:{name}"
    with _SNAPSHOT_LOCK:
        if _SNAPSHOT_HASHES.get(cache_key) == digest:
            return False
    gz = gzip.compress(raw_bytes, compresslevel=6)
    client.upload_object(SNAPSHOT_BUCKET, f"{ws}/{name}.db.gz", gz, content_type="application/gzip")
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_HASHES[cache_key] = digest
    return True


def download_sqlite_bytes(name: str) -> Optional[bytes]:
    """Download and decompress a SQLite snapshot from Supabase Storage (returns None if 404/unconfigured, retries transient errors)."""
    client = get_client()
    if client is None:
        return None
    ws = get_workspace()
    last_exc: Optional[Exception] = None
    gz: Optional[bytes] = None
    for attempt in range(3):
        try:
            gz = client.download_object(SNAPSHOT_BUCKET, f"{ws}/{name}.db.gz")
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(0.45 * (attempt + 1))
    if last_exc is not None:
        raise last_exc
    if not gz:
        return None
    raw = _normalize_sqlite_bytes_for_memory(gzip.decompress(gz))
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_HASHES[f"{ws}:{name}"] = hashlib.sha256(raw).hexdigest()
    return raw


def register_snapshot_serializer(name: str, serialize_fn: Callable[[], Optional[bytes]]) -> None:
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_SERIALIZERS[name] = serialize_fn


def schedule_snapshot_upload(
    name: str,
    serialize_fn: Optional[Callable[[], Optional[bytes]]] = None,
    delay_sec: float = 6.0,
) -> None:
    """Schedule a debounced background snapshot upload to Supabase Storage pinned to the active workspace."""
    scheduled_ws = get_workspace()

    def _run():
        with _SNAPSHOT_LOCK:
            _SNAPSHOT_TIMERS.pop(name, None)
            _SNAPSHOT_DIRTY.discard(name)
            fn = _SNAPSHOT_SERIALIZERS.get(name)
        if fn is None:
            return
        if get_workspace() != scheduled_ws:
            return
        try:
            raw = fn()
            if raw:
                upload_sqlite_bytes(name, raw, expected_workspace=scheduled_ws)
        except Exception:
            if get_workspace() == scheduled_ws:
                with _SNAPSHOT_LOCK:
                    _SNAPSHOT_DIRTY.add(name)

    with _SNAPSHOT_LOCK:
        if serialize_fn is not None:
            _SNAPSHOT_SERIALIZERS[name] = serialize_fn
        _SNAPSHOT_DIRTY.add(name)
        prev = _SNAPSHOT_TIMERS.pop(name, None)
        if prev is not None:
            prev.cancel()
        t = threading.Timer(max(0.1, float(delay_sec)), _run)
        t.daemon = True
        _SNAPSHOT_TIMERS[name] = t
        t.start()


def flush_snapshot(name: str, *, force: bool = False) -> bool:
    """Immediately serialize and upload a registered snapshot."""
    with _SNAPSHOT_LOCK:
        t = _SNAPSHOT_TIMERS.pop(name, None)
        if t is not None:
            t.cancel()
        is_dirty = name in _SNAPSHOT_DIRTY
        _SNAPSHOT_DIRTY.discard(name)
        fn = _SNAPSHOT_SERIALIZERS.get(name)
    if fn is None or (not force and not is_dirty):
        return False
    raw = fn()
    if not raw:
        return False
    return upload_sqlite_bytes(name, raw)


def flush_all_snapshots(*, force: bool = False) -> Dict[str, bool]:
    with _SNAPSHOT_LOCK:
        names = list(_SNAPSHOT_SERIALIZERS.keys())
    results: Dict[str, bool] = {}
    for n in names:
        try:
            results[n] = flush_snapshot(n, force=force)
        except Exception:
            results[n] = False
    return results


atexit.register(flush_all_snapshots)


def get_client() -> Optional[SupabaseRestClient]:
    cfg = get_supabase_config()
    if not cfg["url"] or not cfg["key"]:
        return None
    return SupabaseRestClient(cfg["url"], cfg["key"])


def get_workspace() -> str:
    return get_supabase_config()["workspace"]


def get_schema_sql() -> str:
    if SCHEMA_SQL_PATH.exists():
        return SCHEMA_SQL_PATH.read_text(encoding="utf-8")
    return ""


def check_connection() -> Dict[str, Any]:
    cfg = get_supabase_config()
    boot = _get_bootstrap_env()
    with _RUNTIME_LOCK:
        is_ram = bool(_RUNTIME_CONFIG and _RUNTIME_CONFIG.get("url") == cfg.get("url") and _RUNTIME_CONFIG.get("key") == cfg.get("key") and cfg.get("key"))
        boot_err = _RUNTIME_LAST_ERROR
    status: Dict[str, Any] = {
        "configured": bool(cfg["url"] and cfg["key"]),
        "connected": False,
        "source": "railway_ram" if is_ram else ("env" if (cfg["url"] and cfg["key"]) else "none"),
        "railway_url": boot["railway_url"],
        "has_bootstrap_password": bool(boot["password"]),
        "account": get_runtime_account_info(),
        "url": cfg["url"],
        "masked_key": mask_secret(cfg["key"]),
        "workspace": cfg["workspace"],
        "counts": {},
        "missing_tables": [],
        "error": boot_err if (not cfg["key"] and boot_err) else "",
    }
    if not status["configured"]:
        return status

    client = SupabaseRestClient(cfg["url"], cfg["key"], timeout=6.0)
    ws = cfg["workspace"]
    table_select_col = {
        "studio_reup_settings": "workspace",
        "studio_reup_jobs": "job_id",
        "studio_creator_reup_jobs": "job_id",
        "studio_market_reports": "report_id",
        "studio_platform_cookies": "platform",
        "studio_account_vault": "key_name",
    }
    from concurrent.futures import ThreadPoolExecutor

    def _count_one(tbl: str):
        try:
            col = table_select_col.get(tbl, "id")
            return tbl, client.count(tbl, {"workspace": f"eq.{ws}", "select": col}), None
        except Exception as exc:
            return tbl, None, str(exc)

    with ThreadPoolExecutor(max_workers=len(STUDIO_TABLES)) as pool:
        results = list(pool.map(_count_one, STUDIO_TABLES))
    for tbl, cnt, msg in results:
        if msg is None:
            status["counts"][tbl] = cnt
        elif "404" in msg or "42P01" in msg or "Could not find the table" in msg or "relation" in msg:
            status["missing_tables"].append(tbl)
        else:
            status["error"] = msg
            return status

    status["connected"] = len(status["missing_tables"]) == 0
    if status["missing_tables"]:
        status["error"] = (
            f"Thiếu {len(status['missing_tables'])} bảng trên Supabase ({', '.join(status['missing_tables'][:3])}...). "
            "Hãy copy SQL Schema và chạy trong Supabase SQL Editor."
        )
    return status


def _chunks(seq: List[Any], size: int = 200):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw or not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def push_local_to_supabase() -> Dict[str, Any]:
    """Push existing local SQLite/JSON data (studio_config, reup_settings, reup_jobs, creator_reup, market_intel) to Supabase."""
    client = get_client()
    if client is None:
        raise RuntimeError("Chưa cấu hình SUPABASE_URL và SUPABASE_SERVICE_ROLE_KEY.")

    ws = get_workspace()
    pushed = {
        "gemini_keys": 0,
        "proxies": 0,
        "studio_settings": 0,
        "reup_settings": 0,
        "reup_jobs": 0,
        "creator_profiles": 0,
        "creator_videos": 0,
        "creator_reup_jobs": 0,
        "market_items": 0,
        "market_reports": 0,
    }

    # 0. Flush any active in-memory SQLite snapshots to Supabase Storage
    flush_all_snapshots(force=True)

    # 1. config/studio_config.db
    studio_db = BASE_DIR / "config" / "studio_config.db"
    if studio_db.exists():
        conn = sqlite3.connect(str(studio_db))
        conn.row_factory = sqlite3.Row
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "gemini_keys" in tables:
                rows = [
                    {
                        "workspace": ws,
                        "label": r["label"],
                        "api_key": r["api_key"],
                        "is_active": bool(r["is_active"]),
                        "error_count": int(r["error_count"] or 0),
                        "last_error": r["last_error"] or "",
                        "last_used_at": r["last_used_at"] or "",
                    }
                    for r in conn.execute("SELECT * FROM gemini_keys").fetchall()
                ]
                for batch in _chunks(rows):
                    client.upsert("studio_gemini_keys", batch, on_conflict="workspace,api_key", returning="minimal")
                pushed["gemini_keys"] = len(rows)

            if "proxies" in tables:
                rows = [
                    {
                        "workspace": ws,
                        "label": r["label"],
                        "proxy_url": r["proxy_url"],
                        "is_active": bool(r["is_active"]),
                        "error_count": int(r["error_count"] or 0),
                        "last_error": r["last_error"] or "",
                        "last_used_at": r["last_used_at"] or "",
                    }
                    for r in conn.execute("SELECT * FROM proxies").fetchall()
                ]
                for batch in _chunks(rows):
                    client.upsert("studio_proxies", batch, on_conflict="workspace,proxy_url", returning="minimal")
                pushed["proxies"] = len(rows)

            if "studio_settings" in tables:
                rows = [
                    {"workspace": ws, "key": r["key"], "value": str(r["value"])}
                    for r in conn.execute("SELECT key, value FROM studio_settings").fetchall()
                ]
                for batch in _chunks(rows):
                    client.upsert("studio_settings", batch, on_conflict="workspace,key", returning="minimal")
                pushed["studio_settings"] = len(rows)
        finally:
            conn.close()

    # 2. data/reup_settings.json
    reup_cfg_path = BASE_DIR / "data" / "reup_settings.json"
    if reup_cfg_path.exists():
        try:
            cfg_data = json.loads(reup_cfg_path.read_text(encoding="utf-8"))
            if isinstance(cfg_data, dict):
                client.upsert(
                    "studio_reup_settings",
                    [{"workspace": ws, "settings": cfg_data}],
                    on_conflict="workspace",
                    returning="minimal",
                )
                pushed["reup_settings"] = 1
        except Exception:
            pass

    # 3. output/reup_work/*/job.json
    reup_work = BASE_DIR / "output" / "reup_work"
    if reup_work.is_dir():
        job_rows = []
        for jp in reup_work.glob("*/job.json"):
            try:
                j = json.loads(jp.read_text(encoding="utf-8"))
                if not isinstance(j, dict) or not j.get("job_id"):
                    continue
                job_rows.append({
                    "job_id": str(j["job_id"]),
                    "workspace": ws,
                    "source_url": str(j.get("source_url") or ""),
                    "platform": str(j.get("platform") or ""),
                    "title": str(j.get("title") or ""),
                    "status": str(j.get("status") or "queued"),
                    "step": str(j.get("step") or "queued"),
                    "progress": int(j.get("progress") or 0),
                    "message": str(j.get("message") or ""),
                    "output_filename": str(j.get("output_filename") or ""),
                    "video_path": str(j.get("video_path") or ""),
                    "caption": str(j.get("caption") or ""),
                    "duration_sec": float(j.get("duration_sec") or 0.0),
                    "segments": j.get("segments") or [],
                    "settings_snapshot": j.get("settings_snapshot") or {},
                    "error": str(j.get("error") or ""),
                })
            except Exception:
                continue
        for batch in _chunks(job_rows, 50):
            client.upsert("studio_reup_jobs", batch, on_conflict="job_id", returning="minimal")
        pushed["reup_jobs"] = len(job_rows)

    # 4. data/creator_reup/creator_reup.db
    creator_db = BASE_DIR / "data" / "creator_reup" / "creator_reup.db"
    if creator_db.exists():
        conn = sqlite3.connect(str(creator_db))
        conn.row_factory = sqlite3.Row
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "creator_profiles" in tables:
                p_rows = []
                for r in conn.execute("SELECT * FROM creator_profiles").fetchall():
                    d = dict(r)
                    p_rows.append({
                        "workspace": ws,
                        "platform": str(d.get("platform") or ""),
                        "creator_id": str(d.get("creator_id") or d.get("profile_key") or ""),
                        "creator_name": str(d.get("creator_name") or ""),
                        "profile_url": str(d.get("profile_url") or ""),
                        "follower_count": int(d.get("followers") or 0),
                        "metadata": d,
                    })
                for batch in _chunks(p_rows, 150):
                    client.upsert("studio_creator_profiles", batch, on_conflict="workspace,platform,creator_id", returning="minimal")
                pushed["creator_profiles"] = len(p_rows)

            if "creator_videos" in tables:
                v_rows = []
                for r in conn.execute("SELECT * FROM creator_videos").fetchall():
                    d = dict(r)
                    v_rows.append({
                        "workspace": ws,
                        "video_key": str(d.get("video_key") or ""),
                        "platform": str(d.get("source_platform") or ""),
                        "creator_id": str(d.get("creator_id") or ""),
                        "video_id": str(d.get("source_video_id") or ""),
                        "title": str(d.get("title") or ""),
                        "video_url": str(d.get("video_url") or ""),
                        "duration_sec": float(d.get("duration_seconds") or 0.0),
                        "likes": int(d.get("likes") or 0),
                        "views": int(d.get("views") or 0),
                        "comments_count": int(d.get("comments") or 0),
                        "shares": int(d.get("shares") or 0),
                        "rights_status": str(d.get("rights_status") or ""),
                        "filter_status": str(d.get("filter_status") or ""),
                        "reup_status": str(d.get("dedup_status") or ""),
                        "metadata": d,
                    })
                for batch in _chunks(v_rows, 150):
                    client.upsert("studio_creator_videos", batch, on_conflict="workspace,video_key", returning="minimal")
                pushed["creator_videos"] = len(v_rows)

            if "creator_reup_jobs" in tables:
                j_rows = []
                for r in conn.execute("SELECT * FROM creator_reup_jobs").fetchall():
                    d = dict(r)
                    j_rows.append({
                        "job_id": str(d.get("job_id") or ""),
                        "workspace": ws,
                        "video_key": str(d.get("video_key") or ""),
                        "source_url": str(d.get("source_url") or ""),
                        "status": str(d.get("status") or ""),
                        "stage": str(d.get("job_stage") or ""),
                        "output_filename": str(d.get("output_filename") or ""),
                        "output_path": str(d.get("output_path") or ""),
                        "caption": str(d.get("caption") or ""),
                        "error_message": str(d.get("error_message") or ""),
                        "config": _safe_json_loads(d.get("config_json"), {}),
                        "created_at": str(d.get("created_at") or ""),
                        "updated_at": str(d.get("updated_at") or ""),
                    })
                for batch in _chunks(j_rows, 100):
                    client.upsert("studio_creator_reup_jobs", batch, on_conflict="job_id", returning="minimal")
                pushed["creator_reup_jobs"] = len(j_rows)
        finally:
            conn.close()

    # 5. data/market_intelligence/market_intel.db
    market_db = BASE_DIR / "data" / "market_intelligence" / "market_intel.db"
    if market_db.exists():
        conn = sqlite3.connect(str(market_db))
        conn.row_factory = sqlite3.Row
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "market_items" in tables:
                m_rows = []
                for r in conn.execute(
                    "SELECT id, dedup_key, platform, external_id, author_handle, author_name, title, "
                    "text_content, url, content_group, purchase_intent, published_at, likes_count, "
                    "comments_count, shares_count, views_count, metrics_json, extra_meta_json, updated_at "
                    "FROM market_items"
                ).fetchall():
                    d = dict(r)
                    m_rows.append({
                        "workspace": ws,
                        "item_key": str(d.get("dedup_key") or d.get("id") or ""),
                        "platform": str(d.get("platform") or ""),
                        "title": str(d.get("title") or d.get("text_content") or "")[:300],
                        "author": str(d.get("author_name") or d.get("author_handle") or ""),
                        "url": str(d.get("url") or ""),
                        "views": int(d.get("views_count") or 0),
                        "likes": int(d.get("likes_count") or 0),
                        "comments_count": int(d.get("comments_count") or 0),
                        "shares": int(d.get("shares_count") or 0),
                        "published_at": str(d.get("published_at") or ""),
                        "metadata": {
                            "id": d.get("id"),
                            "external_id": d.get("external_id"),
                            "content_group": d.get("content_group"),
                            "purchase_intent": d.get("purchase_intent"),
                            "metrics": _safe_json_loads(d.get("metrics_json"), {}),
                            "extra": _safe_json_loads(d.get("extra_meta_json"), {}),
                        },
                    })
                for batch in _chunks(m_rows, 150):
                    client.upsert("studio_market_items", batch, on_conflict="workspace,item_key", returning="minimal")
                pushed["market_items"] = len(m_rows)

            if "market_reports" in tables:
                r_rows = []
                for r in conn.execute("SELECT id, report_key, source_type, title, platform, report_json, created_at FROM market_reports").fetchall():
                    d = dict(r)
                    r_rows.append({
                        "report_id": str(d.get("report_key") or d.get("id") or ""),
                        "workspace": ws,
                        "run_key": str(d.get("source_type") or ""),
                        "platform": str(d.get("platform") or ""),
                        "title": str(d.get("title") or ""),
                        "summary": "",
                        "payload": _safe_json_loads(d.get("report_json"), {}),
                        "created_at": str(d.get("created_at") or ""),
                    })
                for batch in _chunks(r_rows, 50):
                    client.upsert("studio_market_reports", batch, on_conflict="report_id", returning="minimal")
                pushed["market_reports"] = len(r_rows)
        finally:
            conn.close()

    return {"success": True, "workspace": ws, "pushed": pushed}


def pull_supabase_to_local() -> Dict[str, Any]:
    """Pull cloud data from Supabase down to local cache (useful on a fresh PC)."""
    import db_store
    import reup_settings

    client = get_client()
    if client is None:
        raise RuntimeError("Chưa cấu hình SUPABASE_URL và SUPABASE_SERVICE_ROLE_KEY.")

    ws = get_workspace()
    pulled = {
        "gemini_keys": 0,
        "proxies": 0,
        "studio_settings": 0,
        "reup_settings": 0,
        "creator_profiles": 0,
        "creator_videos": 0,
    }

    # 1. Gemini keys
    keys = client.select("studio_gemini_keys", {"workspace": f"eq.{ws}", "order": "id.asc"})
    for k in keys:
        if k.get("api_key"):
            db_store._local_add_gemini_key(k["api_key"], label=k.get("label") or "")
            pulled["gemini_keys"] += 1

    # 2. Proxies
    proxies = client.select("studio_proxies", {"workspace": f"eq.{ws}", "order": "id.asc"})
    for p in proxies:
        if p.get("proxy_url"):
            db_store._local_add_proxy(p["proxy_url"], label=p.get("label") or "")
            pulled["proxies"] += 1

    # 3. Studio settings
    st_rows = client.select("studio_settings", {"workspace": f"eq.{ws}"})
    st_dict = {r["key"]: r["value"] for r in st_rows if r.get("key") is not None}
    if st_dict:
        db_store._local_save_studio_settings(st_dict)
        pulled["studio_settings"] = len(st_dict)

    # 4. Reup settings
    rs_rows = client.select("studio_reup_settings", {"workspace": f"eq.{ws}"})
    if rs_rows and isinstance(rs_rows[0].get("settings"), dict):
        reup_settings._local_save_reup_settings(rs_rows[0]["settings"])
        pulled["reup_settings"] = 1

    # 5. Creator profiles + videos (restore into local CreatorReupStore if metadata holds full SQLite row)
    c_profs = client.select("studio_creator_profiles", {"workspace": f"eq.{ws}"})
    c_vids = client.select("studio_creator_videos", {"workspace": f"eq.{ws}"})
    if c_profs or c_vids:
        from creator_reup.storage import CreatorReupStore

        store = CreatorReupStore()
        with store._connect() as conn:
            for cp in c_profs:
                meta = cp.get("metadata")
                if isinstance(meta, dict) and meta.get("profile_key"):
                    cols = [
                        "profile_key", "platform", "creator_id", "creator_handle", "creator_name",
                        "profile_url", "followers_display", "followers", "request_id", "last_crawled_at", "updated_at",
                    ]
                    vals = [meta.get(c) for c in cols]
                    conn.execute(
                        f"INSERT OR IGNORE INTO creator_profiles ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                        vals,
                    )
                    pulled["creator_profiles"] += 1
            for cv in c_vids:
                meta = cv.get("metadata")
                if isinstance(meta, dict) and meta.get("video_key"):
                    cols = [
                        "video_key", "source_platform", "source_video_id", "video_id_secondary",
                        "secondary_video_key", "creator_key", "creator_id", "creator_name",
                        "request_id", "crawl_id", "raw_file_id", "video_url", "canonical_url",
                        "content_type", "title", "thumbnail", "views", "views_display", "effective_views",
                        "likes", "likes_display", "effective_likes", "metrics_precision",
                        "comments", "shares", "favorites", "duration_seconds", "published_at",
                        "published_at_display", "registry_status", "filter_status", "passed_filter",
                        "age_exception_applied", "exclusion_reasons_json", "needs_verification",
                        "verification_reasons_json", "applied_filters_json", "rights_status",
                        "rights_note", "rights_updated_at", "dedup_status", "matched_job_id",
                        "first_seen_at", "last_seen_at", "raw_json",
                    ]
                    vals = [meta.get(c) for c in cols]
                    conn.execute(
                        f"INSERT OR IGNORE INTO creator_videos ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                        vals,
                    )
                    pulled["creator_videos"] += 1
            conn.commit()

    return {"success": True, "workspace": ws, "pulled": pulled}
