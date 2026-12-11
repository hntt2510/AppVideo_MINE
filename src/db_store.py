"""
SQLite Configuration & Multi-Key Rotation Store
===============================================
Lưu trữ nhiều GEMINI_API_KEY (tự động xoay vòng khi lỗi/hết quota) và cấu hình
Python Video Studio vào SQLite (`config/studio_config.db`), tự động fallback về `.env`
khi DB chưa có dữ liệu.
"""

import os
import sqlite3
import datetime
from typing import List, Dict, Optional

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(SRC_DIR)
CONFIG_DIR = os.path.join(BASE_DIR, "config")
DB_PATH = os.path.join(CONFIG_DIR, "studio_config.db")
ENV_PATH = os.path.join(BASE_DIR, ".env")

STUDIO_SETTING_DEFAULTS = {
    "PLATFORM": "threads",
    "LAYOUT_PRESET": "center",
    "BG_MODE": "split_gameplay",
    "CARD_THEME": "light",
    "TTS_VOICE": "nam_hai",
    "TTS_RATE": "+0%",
    "BGM_CHOICE": "gentle_piano_satie.mp3",
    "BGM_VOLUME": "25",
    "video_lifecycle_registry": "{}",
    "vault_profiles": "{}",
}


def _get_conn(db_path: str = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    _init_tables(conn)
    return conn


def _init_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS gemini_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            label TEXT NOT NULL DEFAULT '',
            api_key TEXT NOT NULL UNIQUE,
            is_active INTEGER NOT NULL DEFAULT 1,
            error_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            last_used_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS studio_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS proxies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            label TEXT NOT NULL DEFAULT '',
            proxy_url TEXT NOT NULL UNIQUE,
            is_active INTEGER NOT NULL DEFAULT 1,
            error_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            last_used_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def _read_env_vars() -> Dict[str, str]:
    result: Dict[str, str] = {}
    if os.path.exists(ENV_PATH):
        try:
            with open(ENV_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if s and not s.startswith("#") and "=" in s:
                        k, v = s.split("=", 1)
                        result[k.strip()] = v.strip().strip('"').strip("'")
        except Exception:
            pass
    for k in list(STUDIO_SETTING_DEFAULTS.keys()) + ["GEMINI_API_KEY", "PROXY_URL", "PROXY_LIST", "HTTP_PROXY", "HTTPS_PROXY"]:
        if k not in result and os.environ.get(k):
            result[k] = os.environ[k]
    return result


def mask_key(api_key: str) -> str:
    if not api_key:
        return ""
    if len(api_key) <= 10:
        return "*" * len(api_key)
    return f"{api_key[:6]}...{api_key[-4:]}"


def _sb_client():
    try:
        import supabase_store
        if supabase_store.is_configured():
            return supabase_store.get_client(), supabase_store.get_workspace()
    except Exception:
        pass
    return None, "default"


def _local_list_gemini_keys(db_path: str = None) -> List[Dict]:
    with _get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT id, label, api_key, is_active, error_count, last_error, last_used_at, created_at "
            "FROM gemini_keys ORDER BY error_count ASC, id ASC"
        ).fetchall()
        return [
            {
                "id": r["id"],
                "label": r["label"] or f"Key #{r['id']}",
                "masked_key": mask_key(r["api_key"]),
                "is_active": bool(r["is_active"]),
                "error_count": r["error_count"],
                "last_error": r["last_error"],
                "last_used_at": r["last_used_at"],
                "created_at": r["created_at"],
                "source": "DATABASE",
            }
            for r in rows
        ]


def list_gemini_keys(db_path: str = None) -> List[Dict]:
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                rows = client.select(
                    "studio_gemini_keys",
                    {"workspace": f"eq.{ws}", "order": "error_count.asc,id.asc"},
                )
                return [
                    {
                        "id": r["id"],
                        "label": r.get("label") or f"Key #{r['id']}",
                        "masked_key": mask_key(r.get("api_key", "")),
                        "is_active": bool(r.get("is_active", True)),
                        "error_count": int(r.get("error_count") or 0),
                        "last_error": r.get("last_error") or "",
                        "last_used_at": r.get("last_used_at") or "",
                        "created_at": r.get("created_at") or "",
                        "source": "SUPABASE",
                    }
                    for r in rows
                ]
            except Exception:
                pass
    return _local_list_gemini_keys(db_path)


def _local_add_gemini_key(api_key: str, label: str = "", db_path: str = None) -> Dict:
    clean_key = (api_key or "").strip()
    if not clean_key:
        raise ValueError("GEMINI_API_KEY không được rỗng.")
    now = datetime.datetime.now().isoformat(timespec="seconds")
    clean_label = (label or "").strip() or f"Gemini Key ({mask_key(clean_key)})"
    with _get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO gemini_keys (label, api_key, is_active, error_count, created_at)
            VALUES (?, ?, 1, 0, ?)
            ON CONFLICT(api_key) DO UPDATE SET
                label = excluded.label,
                is_active = 1,
                error_count = 0,
                last_error = ''
            """,
            (clean_label, clean_key, now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT id, label, api_key, is_active, error_count, created_at FROM gemini_keys WHERE api_key = ?",
            (clean_key,),
        ).fetchone()
        return {
            "id": row["id"],
            "label": row["label"],
            "masked_key": mask_key(row["api_key"]),
            "is_active": bool(row["is_active"]),
            "error_count": row["error_count"],
            "created_at": row["created_at"],
            "source": "DATABASE",
        }


def add_gemini_key(api_key: str, label: str = "", db_path: str = None) -> Dict:
    clean_key = (api_key or "").strip()
    if not clean_key:
        raise ValueError("GEMINI_API_KEY không được rỗng.")
    clean_label = (label or "").strip() or f"Gemini Key ({mask_key(clean_key)})"
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                saved = client.upsert(
                    "studio_gemini_keys",
                    [{
                        "workspace": ws,
                        "label": clean_label,
                        "api_key": clean_key,
                        "is_active": True,
                        "error_count": 0,
                        "last_error": "",
                    }],
                    on_conflict="workspace,api_key",
                )
                if saved:
                    row = saved[0]
                    return {
                        "id": row["id"],
                        "label": row["label"],
                        "masked_key": mask_key(row["api_key"]),
                        "is_active": bool(row["is_active"]),
                        "error_count": int(row.get("error_count") or 0),
                        "created_at": row.get("created_at") or datetime.datetime.now().isoformat(timespec="seconds"),
                        "source": "SUPABASE",
                    }
            except Exception:
                pass
    return _local_add_gemini_key(api_key, label=label, db_path=db_path)


def toggle_gemini_key(key_id: int, is_active: bool, db_path: str = None) -> bool:
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                payload: Dict[str, object] = {"is_active": bool(is_active)}
                if is_active:
                    payload["error_count"] = 0
                    payload["last_error"] = ""
                rows = client.patch(
                    "studio_gemini_keys",
                    {"workspace": f"eq.{ws}", "id": f"eq.{int(key_id)}"},
                    payload,
                )
                if rows:
                    return True
            except Exception:
                pass
    with _get_conn(db_path) as conn:
        cur = conn.execute(
            "UPDATE gemini_keys SET is_active = ?, error_count = CASE WHEN ? = 1 THEN 0 ELSE error_count END WHERE id = ?",
            (1 if is_active else 0, 1 if is_active else 0, key_id),
        )
        conn.commit()
        return cur.rowcount > 0


def delete_gemini_key(key_id: int, db_path: str = None) -> bool:
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                rows = client.delete("studio_gemini_keys", {"workspace": f"eq.{ws}", "id": f"eq.{int(key_id)}"})
                if rows:
                    return True
            except Exception:
                pass
    with _get_conn(db_path) as conn:
        cur = conn.execute("DELETE FROM gemini_keys WHERE id = ?", (key_id,))
        conn.commit()
        return cur.rowcount > 0


def check_gemini_key_live(api_key: str, *, timeout_ms: int = 12000) -> Dict:
    """Kiểm tra trực tiếp 1 GEMINI_API_KEY có dùng được không (hỗ trợ mock google.genai.Client trong test)."""
    clean_key = (api_key or "").strip()
    if not clean_key:
        return {"ok": False, "status": "invalid", "fatal": True, "model": "", "error": "API key rỗng."}
    try:
        from google import genai
    except Exception as exc:
        return {"ok": False, "status": "transient", "fatal": False, "model": "", "error": f"Thiếu google-genai: {exc}"}

    try:
        client = genai.Client(api_key=clean_key, http_options={"timeout": int(timeout_ms)})
    except TypeError:
        client = genai.Client(api_key=clean_key)
    except Exception as exc:
        return {"ok": False, "status": "invalid", "fatal": True, "model": "", "error": str(exc)[:200]}

    last_err = ""
    for m in ("gemini-3.5-flash-lite", "gemini-3.5-flash"):
        try:
            res = client.models.generate_content(model=m, contents="OK")
            _ = getattr(res, "text", None) or ""
            return {"ok": True, "status": "ok", "fatal": False, "model": m, "error": ""}
        except Exception as exc:
            err_s = str(exc or "").strip()
            low_e = err_s.lower()
            last_err = err_s.splitlines()[0][:200] if err_s else repr(exc)
            if "404" in err_s or "not_found" in low_e or "no longer available" in low_e:
                continue
            is_fatal = any(tok in low_e for tok in ("401", "403", "api_key_invalid", "api key not valid", "permission_denied"))
            if is_fatal:
                return {"ok": False, "status": "invalid", "fatal": True, "model": m, "error": last_err}
            is_quota = any(tok in low_e for tok in ("429", "resource_exhausted", "quota"))
            if is_quota:
                return {"ok": False, "status": "quota", "fatal": False, "model": m, "error": last_err}
            return {"ok": False, "status": "transient", "fatal": False, "model": m, "error": last_err}
    return {"ok": False, "status": "transient", "fatal": False, "model": "", "error": last_err or "Không có model khả dụng."}


def get_gemini_key_records(key_ids: Optional[List[int]] = None, db_path: str = None) -> List[Dict]:
    """Lấy danh sách key đầy đủ (kèm raw api_key ở server-side) để phục vụ check/xóa hàng loạt."""
    id_filter = {int(x) for x in (key_ids or []) if str(x).strip().isdigit()}
    records: List[Dict] = []
    sb_ok = False
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                rows = client.select(
                    "studio_gemini_keys",
                    {"workspace": f"eq.{ws}", "order": "id.asc"},
                )
                for r in rows:
                    rid = int(r["id"])
                    if id_filter and rid not in id_filter:
                        continue
                    records.append({
                        "id": rid,
                        "label": r.get("label") or f"Key #{rid}",
                        "api_key": str(r.get("api_key") or ""),
                        "masked_key": mask_key(r.get("api_key", "")),
                        "is_active": bool(r.get("is_active", True)),
                        "error_count": int(r.get("error_count") or 0),
                        "last_error": r.get("last_error") or "",
                    })
                sb_ok = True
            except Exception:
                records = []
    if not sb_ok:
        with _get_conn(db_path) as conn:
            rows = conn.execute(
                "SELECT id, label, api_key, is_active, error_count, last_error FROM gemini_keys ORDER BY id ASC"
            ).fetchall()
            for r in rows:
                rid = int(r["id"])
                if id_filter and rid not in id_filter:
                    continue
                records.append({
                    "id": rid,
                    "label": r["label"] or f"Key #{rid}",
                    "api_key": str(r["api_key"] or ""),
                    "masked_key": mask_key(r["api_key"] or ""),
                    "is_active": bool(r["is_active"]),
                    "error_count": int(r["error_count"] or 0),
                    "last_error": r["last_error"] or "",
                })
    return records


def check_gemini_keys_batch(
    key_ids: Optional[List[int]] = None,
    *,
    remove_invalid: bool = False,
    db_path: str = None,
) -> Dict:
    """Check 1, nhiều, hoặc toàn bộ Gemini key đang lưu; cập nhật trạng thái và tùy chọn xóa key lỗi nặng."""
    from concurrent.futures import ThreadPoolExecutor

    targets = get_gemini_key_records(key_ids=key_ids, db_path=db_path)
    if not targets:
        return {"checked_count": 0, "ok_count": 0, "error_count": 0, "removed_count": 0, "results": []}

    def _check_one(rec: Dict) -> Dict:
        chk = check_gemini_key_live(rec["api_key"])
        removed = False
        if chk["ok"]:
            report_key_success(rec["api_key"], db_path=db_path)
        else:
            if remove_invalid and chk.get("fatal"):
                removed = delete_gemini_key(int(rec["id"]), db_path=db_path)
            else:
                report_key_error(rec["api_key"], chk.get("error") or chk.get("status") or "error", db_path=db_path)
        return {
            "id": rec["id"],
            "masked_key": rec["masked_key"],
            "ok": bool(chk["ok"]),
            "status": chk["status"],
            "fatal": bool(chk.get("fatal")),
            "model": chk.get("model") or "",
            "error": chk.get("error") or "",
            "removed": removed,
        }

    max_w = min(4, len(targets))
    if max_w > 1:
        with ThreadPoolExecutor(max_workers=max_w) as ex:
            results = list(ex.map(_check_one, targets))
    else:
        results = [_check_one(targets[0])]

    return {
        "checked_count": len(results),
        "ok_count": sum(1 for r in results if r["ok"]),
        "error_count": sum(1 for r in results if not r["ok"]),
        "removed_count": sum(1 for r in results if r.get("removed")),
        "results": results,
    }


def delete_error_gemini_keys(key_ids: Optional[List[int]] = None, db_path: str = None) -> int:
    """Xóa các Gemini API key đang báo lỗi (hoặc theo danh sách key_ids đã chọn)."""
    targets = get_gemini_key_records(key_ids=key_ids, db_path=db_path)
    deleted = 0
    for rec in targets:
        if key_ids or int(rec.get("error_count") or 0) > 0 or bool(str(rec.get("last_error") or "").strip()):
            if delete_gemini_key(int(rec["id"]), db_path=db_path):
                deleted += 1
    return deleted


def get_active_gemini_keys(db_path: str = None) -> List[str]:
    """
    Trả về danh sách GEMINI_API_KEY đang hoạt động (ưu tiên key ít lỗi nhất trong DB).
    Nếu DB chưa có key active nào, tự động fallback về GEMINI_API_KEY trong `.env`.
    """
    keys: List[str] = []
    sb_ok = False
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                rows = client.select(
                    "studio_gemini_keys",
                    {
                        "workspace": f"eq.{ws}",
                        "is_active": "eq.true",
                        "select": "api_key",
                        "order": "error_count.asc,id.asc",
                    },
                )
                keys = [r["api_key"] for r in rows if r.get("api_key")]
                sb_ok = True
            except Exception:
                keys = []

    if not sb_ok:
        with _get_conn(db_path) as conn:
            rows = conn.execute(
                "SELECT api_key FROM gemini_keys WHERE is_active = 1 ORDER BY error_count ASC, id ASC"
            ).fetchall()
            keys = [r["api_key"] for r in rows if r["api_key"]]

    env_vars = _read_env_vars()
    env_key = (env_vars.get("GEMINI_API_KEY") or "").strip()
    if env_key and env_key not in keys:
        keys.append(env_key)
    return keys


def report_key_success(api_key: str, db_path: str = None) -> None:
    if not api_key:
        return
    now = datetime.datetime.now().isoformat(timespec="seconds")
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                client.patch(
                    "studio_gemini_keys",
                    {"workspace": f"eq.{ws}", "api_key": f"eq.{api_key}"},
                    {"error_count": 0, "last_error": "", "last_used_at": now},
                )
                return
            except Exception:
                pass
    with _get_conn(db_path) as conn:
        conn.execute(
            "UPDATE gemini_keys SET error_count = 0, last_error = '', last_used_at = ? WHERE api_key = ?",
            (now, api_key),
        )
        conn.commit()


def report_key_error(api_key: str, err_msg: str = "", db_path: str = None) -> None:
    if not api_key:
        return
    now = datetime.datetime.now().isoformat(timespec="seconds")
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                rows = client.select(
                    "studio_gemini_keys",
                    {"workspace": f"eq.{ws}", "api_key": f"eq.{api_key}", "select": "id,error_count"},
                )
                if rows:
                    cur_err = int(rows[0].get("error_count") or 0) + 1
                    client.patch(
                        "studio_gemini_keys",
                        {"workspace": f"eq.{ws}", "id": f"eq.{rows[0]['id']}"},
                        {"error_count": cur_err, "last_error": (err_msg or "")[:200], "last_used_at": now},
                    )
                return
            except Exception:
                pass
    with _get_conn(db_path) as conn:
        conn.execute(
            "UPDATE gemini_keys SET error_count = error_count + 1, last_error = ?, last_used_at = ? WHERE api_key = ?",
            ((err_msg or "")[:200], now, api_key),
        )
        conn.commit()


def get_studio_settings(db_path: str = None) -> Dict[str, str]:
    """Đọc cấu hình Studio từ DB (ưu tiên Supabase nếu đã cấu hình), fallback sang SQLite / `.env`."""
    env_vars = _read_env_vars()
    merged = {}
    for k, default_val in STUDIO_SETTING_DEFAULTS.items():
        merged[k] = env_vars.get(k, default_val)

    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                rows = client.select("studio_settings", {"workspace": f"eq.{ws}", "select": "key,value"})
                for r in rows:
                    if r.get("key") in STUDIO_SETTING_DEFAULTS and r.get("value") is not None:
                        merged[r["key"]] = str(r["value"])
                return merged
            except Exception:
                pass

    with _get_conn(db_path) as conn:
        rows = conn.execute("SELECT key, value FROM studio_settings").fetchall()
        for r in rows:
            if r["key"] in STUDIO_SETTING_DEFAULTS:
                merged[r["key"]] = r["value"]
    return merged


def _local_save_studio_settings(settings_dict: Dict[str, str], db_path: str = None) -> None:
    now = datetime.datetime.now().isoformat(timespec="seconds")
    with _get_conn(db_path) as conn:
        for k, v in settings_dict.items():
            if k in STUDIO_SETTING_DEFAULTS and v is not None:
                conn.execute(
                    """
                    INSERT INTO studio_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (k, str(v), now),
                )
        conn.commit()


def save_studio_settings(settings_dict: Dict[str, str], db_path: str = None) -> Dict[str, str]:
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                rows = [
                    {"workspace": ws, "key": k, "value": str(v)}
                    for k, v in settings_dict.items()
                    if k in STUDIO_SETTING_DEFAULTS and v is not None
                ]
                if rows:
                    client.upsert("studio_settings", rows, on_conflict="workspace,key", returning="minimal")
                return get_studio_settings(db_path)
            except Exception:
                pass
    _local_save_studio_settings(settings_dict, db_path=db_path)
    return get_studio_settings(db_path)


def reset_studio_settings(db_path: str = None) -> Dict[str, str]:
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                client.delete("studio_settings", {"workspace": f"eq.{ws}"})
                return get_studio_settings(db_path)
            except Exception:
                pass
    with _get_conn(db_path) as conn:
        conn.execute("DELETE FROM studio_settings")
        conn.commit()
    return get_studio_settings(db_path)


def normalize_proxy_url(raw: str) -> str:
    """Chuẩn hóa mọi định dạng proxy (ip:port, ip:port:user:pass, user:pass@ip:port, http://...) về URL chuẩn."""
    s = (raw or "").strip()
    if not s:
        return ""
    lower = s.lower()
    if lower.startswith(("http://", "https://", "socks4://", "socks5://")):
        return s
    if "@" not in s and s.count(":") == 3:
        host, port, user, pwd = s.split(":", 3)
        return f"http://{user}:{pwd}@{host}:{port}"
    return f"http://{s}"


def mask_proxy(proxy_url: str) -> str:
    """Ẩn mật khẩu proxy khi hiển thị trên giao diện Web."""
    if not proxy_url:
        return ""
    if "@" in proxy_url and "://" in proxy_url:
        scheme, rest = proxy_url.split("://", 1)
        creds, host = rest.rsplit("@", 1)
        user = creds.split(":", 1)[0]
        return f"{scheme}://{user}:***@{host}"
    return proxy_url


def _local_list_proxies(db_path: str = None) -> List[Dict]:
    with _get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT id, label, proxy_url, is_active, error_count, last_error, last_used_at, created_at "
            "FROM proxies ORDER BY error_count ASC, id ASC"
        ).fetchall()
        return [
            {
                "id": r["id"],
                "label": r["label"] or f"Proxy #{r['id']}",
                "masked_proxy": mask_proxy(r["proxy_url"]),
                "is_active": bool(r["is_active"]),
                "error_count": r["error_count"],
                "last_error": r["last_error"],
                "last_used_at": r["last_used_at"],
                "created_at": r["created_at"],
                "source": "DATABASE",
            }
            for r in rows
        ]


def list_proxies(db_path: str = None) -> List[Dict]:
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                rows = client.select(
                    "studio_proxies",
                    {"workspace": f"eq.{ws}", "order": "error_count.asc,id.asc"},
                )
                return [
                    {
                        "id": r["id"],
                        "label": r.get("label") or f"Proxy #{r['id']}",
                        "masked_proxy": mask_proxy(r.get("proxy_url") or ""),
                        "is_active": bool(r.get("is_active", True)),
                        "error_count": int(r.get("error_count") or 0),
                        "last_error": r.get("last_error") or "",
                        "last_used_at": r.get("last_used_at") or "",
                        "created_at": r.get("created_at") or "",
                        "source": "SUPABASE",
                    }
                    for r in rows
                ]
            except Exception:
                pass
    return _local_list_proxies(db_path)


def _local_add_proxy(proxy_url: str, label: str = "", db_path: str = None) -> Dict:
    norm = normalize_proxy_url(proxy_url)
    if not norm:
        raise ValueError("Proxy URL không được rỗng.")
    now = datetime.datetime.now().isoformat(timespec="seconds")
    clean_label = (label or "").strip() or f"Proxy ({mask_proxy(norm)})"
    with _get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO proxies (label, proxy_url, is_active, error_count, created_at)
            VALUES (?, ?, 1, 0, ?)
            ON CONFLICT(proxy_url) DO UPDATE SET
                label = excluded.label,
                is_active = 1,
                error_count = 0,
                last_error = ''
            """,
            (clean_label, norm, now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT id, label, proxy_url, is_active, error_count, created_at FROM proxies WHERE proxy_url = ?",
            (norm,),
        ).fetchone()
        return {
            "id": row["id"],
            "label": row["label"],
            "masked_proxy": mask_proxy(row["proxy_url"]),
            "is_active": bool(row["is_active"]),
            "error_count": row["error_count"],
            "created_at": row["created_at"],
            "source": "DATABASE",
        }


def add_proxy(proxy_url: str, label: str = "", db_path: str = None) -> Dict:
    norm = normalize_proxy_url(proxy_url)
    if not norm:
        raise ValueError("Proxy URL không được rỗng.")
    clean_label = (label or "").strip() or f"Proxy ({mask_proxy(norm)})"
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                saved = client.upsert(
                    "studio_proxies",
                    [{
                        "workspace": ws,
                        "label": clean_label,
                        "proxy_url": norm,
                        "is_active": True,
                        "error_count": 0,
                        "last_error": "",
                    }],
                    on_conflict="workspace,proxy_url",
                )
                if saved:
                    row = saved[0]
                    return {
                        "id": row["id"],
                        "label": row["label"],
                        "masked_proxy": mask_proxy(row["proxy_url"]),
                        "is_active": bool(row["is_active"]),
                        "error_count": int(row.get("error_count") or 0),
                        "created_at": row.get("created_at") or datetime.datetime.now().isoformat(timespec="seconds"),
                        "source": "SUPABASE",
                    }
            except Exception:
                pass
    return _local_add_proxy(proxy_url, label=label, db_path=db_path)


def toggle_proxy(proxy_id: int, is_active: bool, db_path: str = None) -> bool:
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                payload: Dict[str, object] = {"is_active": bool(is_active)}
                if is_active:
                    payload["error_count"] = 0
                    payload["last_error"] = ""
                rows = client.patch(
                    "studio_proxies",
                    {"workspace": f"eq.{ws}", "id": f"eq.{int(proxy_id)}"},
                    payload,
                )
                if rows:
                    return True
            except Exception:
                pass
    with _get_conn(db_path) as conn:
        cur = conn.execute(
            "UPDATE proxies SET is_active = ?, error_count = CASE WHEN ? = 1 THEN 0 ELSE error_count END WHERE id = ?",
            (1 if is_active else 0, 1 if is_active else 0, proxy_id),
        )
        conn.commit()
        return cur.rowcount > 0


def delete_proxy(proxy_id: int, db_path: str = None) -> bool:
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                rows = client.delete("studio_proxies", {"workspace": f"eq.{ws}", "id": f"eq.{int(proxy_id)}"})
                if rows:
                    return True
            except Exception:
                pass
    with _get_conn(db_path) as conn:
        cur = conn.execute("DELETE FROM proxies WHERE id = ?", (proxy_id,))
        conn.commit()
        return cur.rowcount > 0


def get_active_proxies(db_path: str = None) -> List[str]:
    """Trả về danh sách proxy đang bật từ DB (ưu tiên ít lỗi), fallback sang biến môi trường / .env."""
    proxies: List[str] = []
    sb_ok = False
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                rows = client.select(
                    "studio_proxies",
                    {
                        "workspace": f"eq.{ws}",
                        "is_active": "eq.true",
                        "select": "proxy_url",
                        "order": "error_count.asc,id.asc",
                    },
                )
                proxies = [r["proxy_url"] for r in rows if r.get("proxy_url")]
                sb_ok = True
            except Exception:
                proxies = []

    if not sb_ok:
        with _get_conn(db_path) as conn:
            rows = conn.execute(
                "SELECT proxy_url FROM proxies WHERE is_active = 1 ORDER BY error_count ASC, id ASC"
            ).fetchall()
            proxies = [r["proxy_url"] for r in rows if r["proxy_url"]]

    env_vars = _read_env_vars()
    for k in ("PROXY_LIST", "PROXY_URL", "HTTPS_PROXY", "HTTP_PROXY"):
        raw = (env_vars.get(k) or "").strip()
        if not raw:
            continue
        for item in raw.split(","):
            norm = normalize_proxy_url(item)
            if norm and norm not in proxies:
                proxies.append(norm)
    return proxies


def report_proxy_success(proxy_url: str, db_path: str = None) -> None:
    if not proxy_url:
        return
    now = datetime.datetime.now().isoformat(timespec="seconds")
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                client.patch(
                    "studio_proxies",
                    {"workspace": f"eq.{ws}", "proxy_url": f"eq.{proxy_url}"},
                    {"error_count": 0, "last_error": "", "last_used_at": now},
                )
                return
            except Exception:
                pass
    with _get_conn(db_path) as conn:
        conn.execute(
            "UPDATE proxies SET error_count = 0, last_error = '', last_used_at = ? WHERE proxy_url = ?",
            (now, proxy_url),
        )
        conn.commit()


def report_proxy_error(proxy_url: str, err_msg: str = "", db_path: str = None) -> None:
    if not proxy_url:
        return
    now = datetime.datetime.now().isoformat(timespec="seconds")
    if db_path is None:
        client, ws = _sb_client()
        if client is not None:
            try:
                rows = client.select(
                    "studio_proxies",
                    {"workspace": f"eq.{ws}", "proxy_url": f"eq.{proxy_url}", "select": "id,error_count"},
                )
                if rows:
                    cur_err = int(rows[0].get("error_count") or 0) + 1
                    client.patch(
                        "studio_proxies",
                        {"workspace": f"eq.{ws}", "id": f"eq.{rows[0]['id']}"},
                        {"error_count": cur_err, "last_error": (err_msg or "")[:200], "last_used_at": now},
                    )
                return
            except Exception:
                pass
    with _get_conn(db_path) as conn:
        conn.execute(
            "UPDATE proxies SET error_count = error_count + 1, last_error = ?, last_used_at = ? WHERE proxy_url = ?",
            ((err_msg or "")[:200], now, proxy_url),
        )
        conn.commit()
