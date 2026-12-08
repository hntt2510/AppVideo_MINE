"""Cookie parser and Playwright cookie normalizer with strict per-platform domain isolation.

Supports:
  1. Netscape cookies.txt
  2. Raw HTTP Cookie header (name=value; name2=value2)
  3. JSON cookie array or Playwright storage_state ({'cookies': [...]})

Security rules:
  - Never log or return raw cookie values in errors/metadata.
  - Strictly isolate domains per platform (Douyin vs Bilibili).
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse


class CookieValidationError(ValueError):
    """Raised when cookie input is malformed, expired, wrong-platform, or missing auth keys."""


_PLATFORM_ALLOWED_DOMAIN_SUFFIXES: Dict[str, tuple[str, ...]] = {
    "douyin": ("douyin.com", "iesdouyin.com"),
    "bilibili": ("bilibili.com", "b23.tv", "bilivideo.com"),
}

_PLATFORM_DEFAULT_DOMAINS: Dict[str, str] = {
    "douyin": ".douyin.com",
    "bilibili": ".bilibili.com",
}

_PLATFORM_AUTH_COOKIE_KEYS: Dict[str, tuple[str, ...]] = {
    "douyin": ("ttwid", "sessionid", "s_v_web_id", "odin_tt"),
    "bilibili": ("SESSDATA", "bili_jct", "DedeUserID"),
}


def _normalize_same_site(raw_val: Any) -> str:
    low = str(raw_val or "").strip().lower()
    if low in ("strict",):
        return "Strict"
    if low in ("none", "no_restriction", "unspecified"):
        return "None"
    return "Lax"


def _domain_matches_platform(domain: str, platform: str) -> bool:
    clean = (domain or "").strip().lstrip(".").lower()
    if not clean:
        return False
    suffixes = _PLATFORM_ALLOWED_DOMAIN_SUFFIXES.get(platform, ())
    return any(clean == suf or clean.endswith("." + suf) for suf in suffixes)


def _infer_platform(platform: Optional[str], target_url: str = "") -> str:
    p = (platform or "").strip().lower()
    if p in _PLATFORM_ALLOWED_DOMAIN_SUFFIXES:
        return p
    host = (urlparse(target_url).hostname or "").lower() if target_url else ""
    if "bilibili" in host or "b23.tv" in host:
        return "bilibili"
    if "douyin" in host or "iesdouyin" in host:
        return "douyin"
    raise CookieValidationError("Không xác định được nền tảng (chỉ hỗ trợ douyin hoặc bilibili).")


def _parse_raw_cookie_entries(raw_text: str, default_domain: str) -> tuple[str, List[Dict[str, Any]]]:
    text = (raw_text or "").strip()
    if not text:
        raise CookieValidationError("Cookie trống. Vui lòng dán cookie hợp lệ.")

    entries: List[Dict[str, Any]] = []
    # 1) JSON array or Playwright storage_state
    if text.startswith("[") or text.startswith("{"):
        try:
            parsed = json.loads(text)
            cookie_objs = parsed.get("cookies") if isinstance(parsed, dict) else parsed
            if isinstance(cookie_objs, list):
                for obj in cookie_objs:
                    if not isinstance(obj, dict):
                        continue
                    name = str(obj.get("name") or "").strip()
                    value = str(obj.get("value") if obj.get("value") is not None else "")
                    if not name:
                        continue
                    dom = str(obj.get("domain") or default_domain).strip() or default_domain
                    if not dom.startswith(".") and dom.count(".") == 1:
                        dom = "." + dom
                    exp_raw = obj.get("expires", obj.get("expirationDate", -1))
                    try:
                        exp = float(exp_raw) if exp_raw not in (None, "") else -1
                    except (TypeError, ValueError):
                        exp = -1
                    entries.append({
                        "name": name,
                        "value": value,
                        "domain": dom,
                        "path": str(obj.get("path") or "/").strip() or "/",
                        "expires": int(exp) if exp > 0 else -1,
                        "httpOnly": bool(obj.get("httpOnly", False)),
                        "secure": bool(obj.get("secure", True)),
                        "sameSite": _normalize_same_site(obj.get("sameSite")),
                    })
                return "json", entries
        except json.JSONDecodeError:
            pass

    # 2) Netscape cookies.txt (7 tab-separated columns)
    netscape_lines = [
        ln.strip()
        for ln in text.splitlines()
        if ln.strip() and not ln.strip().startswith("#") and "\t" in ln
    ]
    if netscape_lines:
        for ln in netscape_lines:
            parts = ln.split("\t")
            if len(parts) < 7:
                continue
            dom = parts[0].strip() or default_domain
            path = parts[2].strip() or "/"
            secure = parts[3].strip().upper() == "TRUE"
            try:
                exp = int(float(parts[4].strip() or "0"))
            except ValueError:
                exp = 0
            name = parts[5].strip()
            value = parts[6].strip()
            if not name:
                continue
            entries.append({
                "name": name,
                "value": value,
                "domain": dom,
                "path": path,
                "expires": exp if exp > 0 else -1,
                "httpOnly": False,
                "secure": secure,
                "sameSite": "Lax",
            })
        if entries:
            return "netscape", entries

    # 3) Raw HTTP Cookie header: "Cookie: a=1; b=2" or "a=1; b=2"
    header_body = text
    if header_body.lower().startswith("cookie:"):
        header_body = header_body.split(":", 1)[1].strip()
    for part in header_body.split(";"):
        chunk = part.strip()
        if "=" not in chunk:
            continue
        name, value = chunk.split("=", 1)
        name = name.strip()
        if not name or any(ch.isspace() for ch in name):
            continue
        entries.append({
            "name": name,
            "value": value.strip(),
            "domain": default_domain,
            "path": "/",
            "expires": -1,
            "httpOnly": False,
            "secure": True,
            "sameSite": "Lax",
        })
    if entries:
        return "header", entries

    raise CookieValidationError(
        "Không nhận diện được định dạng cookie (hỗ trợ Netscape cookies.txt, Cookie header name=value; ..., hoặc JSON/Playwright storage_state)."
    )


def parse_cookies_for_playwright(
    raw_text: str,
    *,
    platform: Optional[str] = None,
    target_url: str = "",
    require_auth_key: bool = True,
    now_ts: Optional[int] = None,
) -> Dict[str, Any]:
    """Parse, validate, and isolate cookies into Playwright-ready dicts (never exposes values in metadata)."""
    plat = _infer_platform(platform, target_url=target_url)
    default_domain = _PLATFORM_DEFAULT_DOMAINS[plat]
    fmt, raw_entries = _parse_raw_cookie_entries(raw_text, default_domain=default_domain)

    cur_ts = int(now_ts if now_ts is not None else time.time())
    valid_cookies: List[Dict[str, Any]] = []
    expired_count = 0
    other_domain_count = 0
    seen_names: set[str] = set()

    for entry in raw_entries:
        dom = str(entry.get("domain") or default_domain).strip()
        if not _domain_matches_platform(dom, plat):
            other_domain_count += 1
            continue
        exp = entry.get("expires", -1)
        if isinstance(exp, (int, float)) and exp > 0 and exp < cur_ts:
            expired_count += 1
            continue
        same_site = _normalize_same_site(entry.get("sameSite"))
        secure = bool(entry.get("secure", True))
        if same_site == "None":
            secure = True
        pw_cookie: Dict[str, Any] = {
            "name": entry["name"],
            "value": entry["value"],
            "domain": dom,
            "path": entry.get("path") or "/",
            "httpOnly": bool(entry.get("httpOnly", False)),
            "secure": secure,
            "sameSite": same_site,
        }
        if isinstance(exp, (int, float)) and exp > 0:
            pw_cookie["expires"] = int(exp)
        valid_cookies.append(pw_cookie)
        seen_names.add(entry["name"])

    # Deduplicate by (domain, path, name) keeping latest entry so fresh cookies override stale duplicates
    dedup_map: Dict[tuple, Dict[str, Any]] = {}
    for c in valid_cookies:
        key = (str(c.get("domain") or "").lower(), str(c.get("path") or "/"), str(c.get("name") or ""))
        dedup_map[key] = c
    valid_cookies = list(dedup_map.values())

    if not valid_cookies:
        if expired_count > 0:
            raise CookieValidationError(
                f"Cookie {plat} đã hết hạn ({expired_count} cookie hết hạn). Vui lòng lấy cookie mới."
            )
        if other_domain_count > 0:
            raise CookieValidationError(
                f"Cookie không khớp domain {plat} (đã chặn {other_domain_count} cookie từ nền tảng khác)."
            )
        raise CookieValidationError(f"Không có cookie {plat} hợp lệ.")

    auth_keys = _PLATFORM_AUTH_COOKIE_KEYS.get(plat, ())
    has_auth_key = any(k in seen_names for k in auth_keys)
    if require_auth_key and auth_keys and not has_auth_key:
        raise CookieValidationError(
            f"Cookie {plat} thiếu cookie xác thực cần thiết ({', '.join(auth_keys[:2])}). Vui lòng copy đầy đủ cookie khi đã đăng nhập."
        )

    return {
        "platform": plat,
        "format": fmt,
        "cookies": valid_cookies,
        "valid_count": len(valid_cookies),
        "expired_count": expired_count,
        "rejected_other_domain_count": other_domain_count,
        "cookie_names": sorted(seen_names),
        "has_auth_key": has_auth_key,
    }


def cookies_to_header_string(cookies: List[Dict[str, Any]]) -> str:
    """Build an HTTP Cookie header string from Playwright cookie objects (never log its return value)."""
    return "; ".join(f"{c['name']}={c['value']}" for c in (cookies or []) if c.get("name"))
