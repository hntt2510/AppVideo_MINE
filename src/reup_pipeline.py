"""
REUP & CRAWL VIDEO PIPELINE (v1.0)
==================================
Quy trình tự động:
  1. Crawl danh sách video từ link kênh/playlist/từ khóa (TikTok, YouTube, Douyin, Bilibili, FB...) qua yt-dlp.
  2. Tải video gốc từ link (hỗ trợ proxy xoay vòng từ proxy_manager & cookies.txt).
  3. Trích xuất âm thanh -> Gemini Multimodal Audio bóc thoại theo timeline + dịch/viết lại tiếng Việt viral + SEO caption.
     (Nếu video không có lời thoại, tự động lấy mẫu frame để Gemini Vision viết lời bình theo diễn biến).
  4. Tổng hợp giọng đọc tiếng Việt bằng OmniVoice (03_tts.text_to_speech).
  5. Trộn âm thanh Audio Ducking mượt (pydub: gộp khoảng lặng < 2.5s, crossfade 300ms/500ms).
  6. Render video 9:16 (1080x1920): tự chọn GPU encoder, che phụ đề gốc bằng dải blur mềm viền,
     áp bộ lọc chống trùng lặp (anti-reup), chuẩn màu bt709 và burn-in phụ đề ASS sắc nét.
"""

import hashlib
import html
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(SRC_DIR)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import pipeline_tracker as default_tracker
from pydub import AudioSegment

REUP_WORK_DIR = os.path.join(BASE_DIR, "output", "reup_work")
FINAL_DIR = os.path.join(BASE_DIR, "output", "final")
REUP_MANUAL_COOKIES_PATH = os.path.join(BASE_DIR, "data", "reup_cookies.txt")

_CACHED_ENCODER: Optional[str] = None
_GEMINI_STATE_LOCK = threading.Lock()
_GEMINI_COOLDOWN: Dict[Tuple[str, str], float] = {}
_GEMINI_DEAD_KEYS: Dict[str, float] = {}
_GEMINI_MODEL_FAILS: Dict[str, int] = {}
_GEMINI_MODEL_COOLDOWN: Dict[str, float] = {}
_GEMINI_RETIRED_MODELS: set = set()
_GEMINI_RR_CURSOR: int = 0


def get_ffmpeg_exe() -> str:
    sys_ffmpeg = shutil.which("ffmpeg")
    if sys_ffmpeg:
        return sys_ffmpeg
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


AudioSegment.converter = get_ffmpeg_exe()


def get_ffprobe_exe() -> str:
    sys_ffprobe = shutil.which("ffprobe")
    if sys_ffprobe:
        return sys_ffprobe
    ffmpeg_exe = get_ffmpeg_exe()
    candidate = ffmpeg_exe.replace("ffmpeg", "ffprobe")
    if candidate != ffmpeg_exe and os.path.exists(candidate):
        return candidate
    return "ffprobe"


def _get_ytdlp_base_cmd() -> List[str]:
    """Ưu tiên `python -m yt_dlp` để tránh lỗi Windows Application Control (WinError 4551) chặn yt-dlp.exe."""
    if importlib.util.find_spec("yt_dlp") is not None:
        return [sys.executable, "-m", "yt_dlp"]
    if shutil.which("yt-dlp"):
        return ["yt-dlp"]
    return [sys.executable, "-m", "yt_dlp"]


def _get_proxy_url() -> str:
    try:
        import proxy_manager
        return proxy_manager.get_next_proxy_url() or ""
    except Exception:
        return ""


def _get_gemini_keys() -> List[str]:
    keys = []
    try:
        import db_store
        keys.extend(db_store.get_active_gemini_keys() or [])
    except Exception:
        pass
    env_k = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_k and env_k not in keys:
        keys.append(env_k)
    if not keys:
        env_file = os.path.join(BASE_DIR, ".env")
        if os.path.exists(env_file):
            with open(env_file, "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("GEMINI_API_KEY="):
                        k = line.split("=", 1)[1].strip().strip('"').strip("'")
                        if k and k not in keys:
                            keys.append(k)
    return keys


def _make_gemini_client(api_key: str, timeout_ms: int = 45000):
    """Create a genai.Client with an HTTP timeout (falling back safely for test mocks)."""
    from google import genai

    try:
        return genai.Client(api_key=api_key, http_options={"timeout": int(timeout_ms)})
    except TypeError:
        return genai.Client(api_key=api_key)


def is_gemini_pair_cooled(api_key: str, model: str) -> bool:
    """Return True if `model` is retired/congested, `api_key` is dead, or `(api_key, model)` is cooled."""
    now = time.monotonic()
    with _GEMINI_STATE_LOCK:
        if model in _GEMINI_RETIRED_MODELS:
            return True
        dead_exp = _GEMINI_DEAD_KEYS.get(api_key)
        if dead_exp is not None:
            if now >= dead_exp:
                _GEMINI_DEAD_KEYS.pop(api_key, None)
            else:
                return True
        m_exp = _GEMINI_MODEL_COOLDOWN.get(model)
        if m_exp is not None:
            if now >= m_exp:
                _GEMINI_MODEL_COOLDOWN.pop(model, None)
                _GEMINI_MODEL_FAILS[model] = 0
            else:
                return True
        exp = _GEMINI_COOLDOWN.get((api_key, model))
        if exp is None:
            return False
        if now >= exp:
            _GEMINI_COOLDOWN.pop((api_key, model), None)
            return False
        return True


def should_skip_gemini_candidate(api_key: str, model: str, *, allow_cooled: bool = False) -> bool:
    """Mid-loop gate: immediately skip keys/models invalidated or demoted earlier in the loop."""
    now = time.monotonic()
    with _GEMINI_STATE_LOCK:
        if model in _GEMINI_RETIRED_MODELS:
            return True
        dead_exp = _GEMINI_DEAD_KEYS.get(api_key)
        if dead_exp is not None and now < dead_exp:
            return True
    if not allow_cooled and is_gemini_pair_cooled(api_key, model):
        return True
    return False


def _gemini_timeout_ms_for_request(model: str, has_audio_part: bool = False) -> int:
    """Pick per-model HTTP/server timeout: fast models fail fast; slow audio fallbacks get 90s."""
    m_low = str(model or "").lower()
    if "gemini-3-flash" in m_low:
        return 35000
    if has_audio_part:
        return 90000
    return 45000


def _build_gemini_gen_config(
    model: str,
    *,
    response_mime_type: str = "application/json",
    fast_audio: bool = False,
) -> Dict[str, Any]:
    """Build GenerateContent config; enable MINIMAL thinking on Gemini 3 Flash for ~3s audio latency."""
    cfg: Dict[str, Any] = {}
    if response_mime_type:
        cfg["response_mime_type"] = response_mime_type
    if fast_audio and "gemini-3-flash" in str(model or "").lower():
        cfg["thinking_config"] = {"thinking_level": "MINIMAL"}
    return cfg


def mark_gemini_pair_error(api_key: str, model: str, err: Exception) -> Tuple[bool, bool]:
    """Record Gemini error for `(api_key, model)` and return `(is_retired_model, is_transient)`."""
    err_s = str(err or "")
    low_e = err_s.lower()

    if "404" in err_s or "not_found" in low_e or "no longer available" in low_e:
        with _GEMINI_STATE_LOCK:
            _GEMINI_RETIRED_MODELS.add(model)
            _GEMINI_MODEL_COOLDOWN.pop(model, None)
        return True, False

    is_invalid = any(
        tok in low_e
        for tok in ("401", "403", "api_key_invalid", "api key not valid", "permission_denied")
    )
    if is_invalid:
        with _GEMINI_STATE_LOCK:
            _GEMINI_DEAD_KEYS[api_key] = time.monotonic() + 1800.0
            _GEMINI_COOLDOWN[(api_key, model)] = time.monotonic() + 1800.0
        try:
            import db_store
            db_store.report_key_error(api_key, err_s)
        except Exception:
            pass
        return False, False

    is_quota = any(tok in low_e for tok in ("429", "resource_exhausted", "quota"))
    is_transient_err = any(
        tok in low_e for tok in ("503", "504", "unavailable", "deadline", "timeout", "500")
    )
    if is_quota:
        retry_sec = 0
        m_retry = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+)", err_s)
        if m_retry:
            try:
                retry_sec = int(m_retry.group(1))
            except ValueError:
                retry_sec = 0
        is_daily = (
            retry_sec >= 300
            or "per day" in low_e
            or "generaterequestsperday" in low_e
            or "freetier" in low_e
        )
        cooldown_sec = 3600.0 if is_daily else 45.0
        with _GEMINI_STATE_LOCK:
            _GEMINI_COOLDOWN[(api_key, model)] = time.monotonic() + cooldown_sec
        if is_daily:
            try:
                import db_store
                db_store.report_key_error(api_key, err_s)
            except Exception:
                pass
            return False, False
        return False, True

    if is_transient_err:
        with _GEMINI_STATE_LOCK:
            # 120s cooldown prevents Chunk 2/3 from immediately re-hitting the same stalled (key, model) pair.
            _GEMINI_COOLDOWN[(api_key, model)] = time.monotonic() + 120.0
            fails = int(_GEMINI_MODEL_FAILS.get(model, 0)) + 1
            _GEMINI_MODEL_FAILS[model] = fails
            # If the same model stalls/congests (503/504/timeout) repeatedly across keys,
            # quarantine the entire model for 5 min so other keys skip straight to healthy models.
            if fails >= 2:
                _GEMINI_MODEL_COOLDOWN[model] = time.monotonic() + 300.0
        return False, True

    return False, False


def mark_gemini_pair_success(api_key: str, model: str) -> None:
    """Clear pair cooldown for `(api_key, model)` and reset error count in DB (preserve active model quarantine)."""
    now = time.monotonic()
    with _GEMINI_STATE_LOCK:
        _GEMINI_DEAD_KEYS.pop(api_key, None)
        _GEMINI_COOLDOWN.pop((api_key, model), None)
        _GEMINI_MODEL_FAILS[model] = 0
        m_exp = _GEMINI_MODEL_COOLDOWN.get(model)
        if m_exp is not None and now >= m_exp:
            _GEMINI_MODEL_COOLDOWN.pop(model, None)
    try:
        import db_store
        db_store.report_key_success(api_key)
    except Exception:
        pass


def iter_gemini_candidates(
    keys: List[str],
    models: List[str],
    *,
    include_cooled_fallback: bool = True,
) -> List[Tuple[str, str]]:
    """Build healthy `(api_key, model)` list, rotating across all active keys and demoting congested models."""
    global _GEMINI_RR_CURSOR
    clean_keys = [k for k in (keys or []) if k]
    if not clean_keys or not models:
        return []

    now = time.monotonic()
    with _GEMINI_STATE_LOCK:
        start = _GEMINI_RR_CURSOR % len(clean_keys)
        if len(clean_keys) > 1:
            _GEMINI_RR_CURSOR = (start + 1) % len(clean_keys)
        retired = set(_GEMINI_RETIRED_MODELS)
        for pair, exp in list(_GEMINI_COOLDOWN.items()):
            if now >= exp:
                _GEMINI_COOLDOWN.pop(pair, None)
        for dk, exp in list(_GEMINI_DEAD_KEYS.items()):
            if now >= exp:
                _GEMINI_DEAD_KEYS.pop(dk, None)
        for dm, exp in list(_GEMINI_MODEL_COOLDOWN.items()):
            if now >= exp:
                _GEMINI_MODEL_COOLDOWN.pop(dm, None)
                _GEMINI_MODEL_FAILS[dm] = 0
        cooled_pairs = set(_GEMINI_COOLDOWN.keys())
        dead_keys = set(_GEMINI_DEAD_KEYS.keys())
        cooled_models = set(_GEMINI_MODEL_COOLDOWN.keys())

    ordered_keys = clean_keys[start:] + clean_keys[:start]
    active_models = [m for m in models if m and m not in retired]
    if not active_models:
        active_models = list(models)

    healthy_models = [m for m in active_models if m not in cooled_models]
    congested_models = [m for m in active_models if m in cooled_models]
    prioritized_models = healthy_models + congested_models

    candidates: List[Tuple[str, str]] = []
    for m in prioritized_models:
        for k in ordered_keys:
            if k in dead_keys or m in cooled_models or (k, m) in cooled_pairs:
                continue
            candidates.append((k, m))

    if not candidates and include_cooled_fallback:
        for m in prioritized_models:
            for k in ordered_keys:
                if k in dead_keys:
                    continue
                candidates.append((k, m))
        if not candidates:
            for m in prioritized_models:
                for k in ordered_keys:
                    candidates.append((k, m))
    return candidates


def _test_encoder_works(ffmpeg_exe: str, encoder: str) -> bool:
    try:
        cmd = [
            ffmpeg_exe, "-y", "-nostdin",
            "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1",
            "-pix_fmt", "yuv420p",
            "-c:v", encoder,
            "-f", "null", "-"
        ]
        subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=6)
        return True
    except Exception:
        return False


def detect_best_encoder(ffmpeg_exe: str = "") -> str:
    """Tự động dò và cache encoder phần cứng nhanh nhất (NVENC/QSV/AMF/MF), fallback libx264."""
    global _CACHED_ENCODER
    if _CACHED_ENCODER is not None:
        return _CACHED_ENCODER
    exe = ffmpeg_exe or get_ffmpeg_exe()
    try:
        res = subprocess.run([exe, "-encoders"], capture_output=True, text=True, check=True, timeout=8)
        encoders_out = res.stdout
        for cand in ("h264_nvenc", "h264_qsv", "h264_amf", "h264_mf"):
            if cand in encoders_out and _test_encoder_works(exe, cand):
                _CACHED_ENCODER = cand
                return _CACHED_ENCODER
    except Exception:
        pass
    _CACHED_ENCODER = "libx264"
    return _CACHED_ENCODER


def _format_duration(seconds: float) -> str:
    if not seconds or seconds <= 0:
        return "0:00"
    sec = int(round(seconds))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _detect_platform_from_url(url: str) -> str:
    low = (url or "").lower()
    if "tiktok.com" in low:
        return "TikTok"
    if "douyin.com" in low or "iesdouyin.com" in low:
        return "Douyin"
    if "youtube.com" in low or "youtu.be" in low:
        return "YouTube"
    if "bilibili.com" in low or "b23.tv" in low:
        return "Bilibili"
    if "facebook.com" in low or "fb.watch" in low:
        return "Facebook"
    if "instagram.com" in low:
        return "Instagram"
    return "Web"


def normalize_video_url(raw_text: str) -> str:
    """
    Trích xuất URL sạch từ đoạn text chia sẻ (ví dụ text copy từ app Douyin/Bilibili)
    và chuẩn hóa dạng URL đặc biệt như ?modal_id=... thành /video/{id}.
    """
    txt = (raw_text or "").strip()
    if not txt:
        return ""
    m = re.search(r"https?://[^\s\u4e00-\u9fff\"'<>]+", txt)
    url = m.group(0).rstrip(".,;!?") if m else txt
    if not url.startswith(("http://", "https://")):
        return txt

    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    if "douyin.com" in parsed.netloc.lower() and "modal_id" in qs:
        vid = qs["modal_id"][0]
        return f"https://www.douyin.com/video/{vid}"
    return url


def _infer_cookie_domain(target_url: str = "", platform_source: str = "") -> str:
    """Infer default cookie domain from a target URL or selected platform."""
    hint = f"{target_url or ''} {platform_source or ''}".lower()
    if "bilibili" in hint or "b23.tv" in hint:
        return ".bilibili.com"
    if "tiktok" in hint:
        return ".tiktok.com"
    if "youtube" in hint or "youtu.be" in hint:
        return ".youtube.com"
    if "facebook" in hint or "fb.watch" in hint:
        return ".facebook.com"
    return ".douyin.com"


def _format_netscape_line(
    domain: str,
    name: str,
    value: str,
    *,
    path: str = "/",
    secure: bool = True,
    expires: Optional[int] = None,
) -> str:
    dom = (domain or ".douyin.com").strip()
    include_sub = "TRUE" if dom.startswith(".") else "FALSE"
    sec_flag = "TRUE" if secure else "FALSE"
    exp_ts = int(expires) if (expires is not None and int(expires) > 0) else (int(time.time()) + 30 * 86400)
    clean_path = (path or "/").strip() or "/"
    clean_name = name.replace("\t", " ").replace("\r", "").replace("\n", "").strip()
    clean_val = value.replace("\t", " ").replace("\r", "").replace("\n", "").strip()
    return f"{dom}\t{include_sub}\t{clean_path}\t{sec_flag}\t{exp_ts}\t{clean_name}\t{clean_val}"


def normalize_cookie_text_to_netscape(
    raw_text: str,
    target_url: str = "",
    platform_source: str = "",
):
    """
    Convert pasted cookie text (raw HTTP Cookie header, JSON Cookie-Editor export, or Netscape cookies.txt)
    into standard Netscape cookies.txt format without writing/reading secrets outside caller control.
    """
    txt = (raw_text or "").strip()
    if not txt:
        raise ValueError("Nội dung cookie trống.")

    default_domain = _infer_cookie_domain(target_url, platform_source)
    default_exp = int(time.time()) + 30 * 86400
    lines_out: List[str] = []
    domains_found = set()
    detected_format = "header"

    stripped = txt.lstrip()
    if stripped.startswith(("[", "{")):
        try:
            parsed = json.loads(stripped)
            cookie_objs = parsed.get("cookies") if isinstance(parsed, dict) else parsed
            if not isinstance(cookie_objs, list):
                raise ValueError("JSON cookie phải là mảng danh sách cookie.")
            detected_format = "json"
            for obj in cookie_objs:
                if not isinstance(obj, dict):
                    continue
                c_name = str(obj.get("name") or "").strip()
                if not c_name or obj.get("value") is None:
                    continue
                c_val = str(obj.get("value"))
                dom = str(obj.get("domain") or default_domain).strip() or default_domain
                if not dom.startswith(".") and obj.get("hostOnly") is False:
                    dom = f".{dom}"
                exp_raw = obj.get("expirationDate") or obj.get("expiry") or obj.get("expires")
                try:
                    exp_int = int(float(exp_raw)) if exp_raw else default_exp
                except (TypeError, ValueError):
                    exp_int = default_exp
                domains_found.add(dom)
                lines_out.append(
                    _format_netscape_line(
                        dom,
                        c_name,
                        c_val,
                        path=str(obj.get("path") or "/"),
                        secure=bool(obj.get("secure", True)),
                        expires=exp_int,
                    )
                )
        except json.JSONDecodeError as exc:
            raise ValueError(f"JSON cookie không hợp lệ: {exc}") from exc
    elif "\t" in txt:
        detected_format = "netscape"
        for raw_line in txt.splitlines():
            s = raw_line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split("\t")
            if len(parts) < 7:
                continue
            dom, include_sub, c_path, sec_flag, exp_str, c_name, c_val = parts[:7]
            c_name = c_name.strip()
            if not c_name:
                continue
            dom = dom.strip() or default_domain
            try:
                exp_int = int(float(exp_str)) if exp_str.strip() else default_exp
                if exp_int <= 0:
                    exp_int = default_exp
            except ValueError:
                exp_int = default_exp
            domains_found.add(dom)
            lines_out.append(
                f"{dom}\t{include_sub.strip().upper() or 'TRUE'}\t{c_path.strip() or '/'}\t"
                f"{sec_flag.strip().upper() or 'TRUE'}\t{exp_int}\t{c_name}\t{c_val.strip()}"
            )
    else:
        header_body = re.sub(r"^(?:cookie\s*:\s*)", "", txt, flags=re.IGNORECASE).strip()
        if (header_body.startswith('"') and header_body.endswith('"')) or (
            header_body.startswith("'") and header_body.endswith("'")
        ):
            header_body = header_body[1:-1].strip()
        skip_attrs = {"path", "domain", "expires", "max-age", "samesite"}
        segments = re.split(r"[;\r\n]+", header_body)
        for seg in segments:
            part = seg.strip()
            if not part or "=" not in part:
                continue
            c_name, c_val = part.split("=", 1)
            c_name = c_name.strip()
            if not c_name or c_name.lower() in skip_attrs:
                continue
            domains_found.add(default_domain)
            lines_out.append(_format_netscape_line(default_domain, c_name, c_val.strip(), expires=default_exp))

    if not lines_out:
        raise ValueError(
            "Không nhận diện được cookie hợp lệ (hỗ trợ chuỗi Cookie: a=b; c=d, JSON Cookie-Editor hoặc Netscape cookies.txt)."
        )

    # Deduplicate by (domain.lower(), path, name) keeping last occurrence so refreshed cookies override old ones
    dedup_lines: Dict[Tuple[str, str, str], str] = {}
    for ln in lines_out:
        parts = ln.split("\t")
        if len(parts) >= 7:
            dkey = (parts[0].strip().lower(), parts[2].strip() or "/", parts[5].strip())
            dedup_lines[dkey] = ln
    lines_out = list(dedup_lines.values())

    netscape_body = "# Netscape HTTP Cookie File\n# Generated by App_Video Reup Direct Cookie Input\n" + "\n".join(lines_out) + "\n"
    return netscape_body, {
        "cookie_count": len(lines_out),
        "domains": sorted(domains_found),
        "format": detected_format,
    }


_PLACEHOLDER_COOKIE_VALUES = {
    "abc123", "xyz999", "ok", "bili_sess", "bili_csrf", "b_sess", "b_jct",
    "546195", "test", "dummy", "placeholder",
}

_MIN_AUTH_COOKIE_LEN = {
    "douyin": {"ttwid": 12, "sessionid": 10, "sessionid_ss": 10, "odin_tt": 8},
    "bilibili": {"SESSDATA": 12, "DedeUserID": 5},
}


def is_placeholder_cookie_pairs(
    pairs: List[Tuple[str, str]],
    platform: str = "",
) -> Tuple[bool, str]:
    """Detect dummy/test placeholder or impossibly short auth cookie values."""
    plat = (platform or "").strip().lower()
    clean_pairs = [(str(k or "").strip(), str(v or "").strip()) for k, v in (pairs or []) if str(k or "").strip()]
    if not clean_pairs:
        return True, "Không tìm thấy cookie nào hợp lệ."

    for cname, cval in clean_pairs:
        if cval.lower() in _PLACEHOLDER_COOKIE_VALUES:
            return True, f"Phát hiện cookie giả/dữ liệu test ({cname}={cval}) — không dùng được trên nền tảng thật."

    min_map = _MIN_AUTH_COOKIE_LEN.get(plat, {})
    for cname, cval in clean_pairs:
        req_len = min_map.get(cname)
        if req_len and len(cval) < req_len:
            return True, f"Cookie {plat or 'nền tảng'} không hợp lệ ({cname} quá ngắn: {len(cval)} ký tự)."

    if plat == "douyin":
        names = {k for k, _ in clean_pairs}
        if not (names & {"ttwid", "sessionid", "sessionid_ss", "odin_tt", "s_v_web_id", "passport_csrf_token"}):
            return True, "Cookie Douyin thiếu key xác thực (ttwid/sessionid)."

    return False, ""


def _is_mock_supabase_in_test() -> bool:
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    try:
        import supabase_store
        cfg = supabase_store.get_supabase_config() or {}
        url = str(cfg.get("url") or os.environ.get("SUPABASE_URL") or "").lower()
    except Exception:
        url = str(os.environ.get("SUPABASE_URL") or "").lower()
    return any(tok in url for tok in ("mock", "demo", "test", "example", "localhost", "127.0.0.1"))


def _allow_supabase_cookie_sync() -> bool:
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    if os.environ.get("ALLOW_SUPABASE_COOKIE_SYNC_IN_TEST") == "1":
        return True
    return _is_mock_supabase_in_test()


def _parse_netscape_cookie_pairs(text: str) -> List[Tuple[str, str]]:
    pairs: List[Tuple[str, str]] = []
    for raw in str(text or "").splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split("\t")
        if len(parts) >= 7 and parts[5].strip():
            pairs.append((parts[5].strip(), parts[6].strip()))
    return pairs


def _inspect_netscape_cookie_file(path: str, platform_hint: str = "") -> Optional[Dict]:
    if not os.path.exists(path) or os.path.getsize(path) <= 10:
        return None
    count = 0
    domains = set()
    pairs: List[Tuple[str, str]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                parts = s.split("\t")
                if len(parts) >= 7 and parts[5].strip():
                    count += 1
                    domains.add(parts[0].strip())
                    pairs.append((parts[5].strip(), parts[6].strip()))
        mtime = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(os.path.getmtime(path)))
        inferred_plat = platform_hint or next((_domain_to_platform(d) for d in domains if _domain_to_platform(d)), "")
        is_bad, warn_msg = is_placeholder_cookie_pairs(pairs, platform=inferred_plat or "")
        return {
            "cookie_count": count,
            "domains": sorted(d for d in domains if d),
            "updated_at": mtime,
            "is_valid_auth": not is_bad,
            "warning": warn_msg if is_bad else "",
        }
    except OSError:
        return None


def _domain_to_platform(domain: str) -> Optional[str]:
    dom = (domain or "").strip().lower()
    if "douyin" in dom:
        return "douyin"
    if "bilibili" in dom or "b23.tv" in dom:
        return "bilibili"
    if "tiktok" in dom:
        return "tiktok"
    if "youtube" in dom or "youtu.be" in dom:
        return "youtube"
    if "facebook" in dom or "fb.watch" in dom:
        return "facebook"
    return None


def _platform_cookie_path(platform: str) -> str:
    plat = (platform or "douyin").strip().lower()
    return os.path.join(os.path.dirname(REUP_MANUAL_COOKIES_PATH), f"reup_cookies_{plat}.txt")


def _cookie_file_has_domain(path: str, target_domain: str) -> bool:
    if not path or not os.path.exists(path) or os.path.getsize(path) <= 10:
        return False
    want = (target_domain or "").lstrip(".").lower()
    now_ts = int(time.time())
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                parts = s.split("\t")
                if len(parts) < 7 or not parts[5].strip():
                    continue
                dom = parts[0].strip().lstrip(".").lower()
                try:
                    exp = int(float(parts[4].strip() or "0"))
                except ValueError:
                    exp = 0
                if exp > 0 and exp < now_ts:
                    continue
                if not want or dom == want or dom.endswith("." + want) or want.endswith("." + dom):
                    return True
    except OSError:
        return False
    return False


def _hydrate_cookies_from_supabase() -> bool:
    """Pull platform cookies from Supabase `studio_platform_cookies` into runtime cookie paths."""
    if not _allow_supabase_cookie_sync():
        return False
    try:
        import supabase_store
        if not supabase_store.is_configured():
            return False
        rows = supabase_store.list_platform_cookies()
    except Exception:
        return False
    if not rows:
        return False

    header = "# Netscape HTTP Cookie File\n# Hydrated from Supabase Cloud Vault\n"
    combined_lines: List[str] = []
    allow_mock = _is_mock_supabase_in_test()
    with _cookie_write_lock:
        for row in rows:
            plat = str(row.get("platform") or "").strip().lower()
            text = str(row.get("netscape_text") or "")
            if not plat or not text.strip():
                continue
            if not allow_mock:
                is_bad, _ = is_placeholder_cookie_pairs(_parse_netscape_cookie_pairs(text), platform=plat)
                if is_bad:
                    continue
            _atomic_write_text(_platform_cookie_path(plat), text)
            for ln in text.splitlines():
                s = ln.strip()
                if s and not s.startswith("#"):
                    combined_lines.append(s)
        if combined_lines:
            _atomic_write_text(REUP_MANUAL_COOKIES_PATH, header + "\n".join(combined_lines) + "\n")
            return True
    return False


def get_manual_cookies_status(cookies_path: Optional[str] = None) -> Dict:
    """Return non-sensitive metadata for saved manual/root cookie files."""
    if cookies_path is None:
        _hydrate_cookies_from_supabase()
    target_path = cookies_path or REUP_MANUAL_COOKIES_PATH
    manual_info = _inspect_netscape_cookie_file(target_path)
    platform_status: Dict[str, Dict] = {}
    if cookies_path is None:
        for plat in ("douyin", "bilibili", "tiktok", "youtube", "facebook"):
            pinfo = _inspect_netscape_cookie_file(_platform_cookie_path(plat), platform_hint=plat)
            if pinfo:
                platform_status[plat] = pinfo
    warnings = [
        f"[{pl.upper()}] {pinfo['warning']}"
        for pl, pinfo in platform_status.items()
        if not pinfo.get("is_valid_auth", True) and pinfo.get("warning")
    ]
    if not warnings and manual_info and not manual_info.get("is_valid_auth", True) and manual_info.get("warning"):
        warnings.append(manual_info["warning"])
    has_invalid = bool(warnings)
    top_warn = " | ".join(warnings)
    if manual_info:
        return {
            "has_cookies": True,
            "source": "manual",
            "platforms": platform_status,
            "has_invalid_cookies": has_invalid,
            "warning": top_warn,
            **manual_info,
        }
    if platform_status:
        total_cnt = sum(int(v.get("cookie_count") or 0) for v in platform_status.values())
        all_doms = sorted({d for v in platform_status.values() for d in (v.get("domains") or [])})
        return {
            "has_cookies": True,
            "source": "manual",
            "cookie_count": total_cnt,
            "domains": all_doms,
            "platforms": platform_status,
            "has_invalid_cookies": has_invalid,
            "warning": top_warn,
            "updated_at": None,
        }
    root_cookies = os.path.join(BASE_DIR, "cookies.txt")
    root_info = _inspect_netscape_cookie_file(root_cookies)
    if root_info:
        return {
            "has_cookies": True,
            "source": "root_file",
            "platforms": platform_status,
            "has_invalid_cookies": not root_info.get("is_valid_auth", True),
            "warning": root_info.get("warning") or "",
            **root_info,
        }
    return {
        "has_cookies": False,
        "source": None,
        "cookie_count": 0,
        "domains": [],
        "platforms": platform_status,
        "has_invalid_cookies": False,
        "warning": "",
        "updated_at": None,
    }


_cookie_write_lock = threading.Lock()

_PLATFORM_AUTH_COOKIE_NAMES = {
    "douyin": ("ttwid", "sessionid", "s_v_web_id", "odin_tt"),
    "bilibili": ("SESSDATA", "bili_jct", "DedeUserID"),
    "tiktok": ("ttwid", "sessionid", "msToken"),
    "youtube": ("SAPISID", "SID", "HSID", "__Secure-3PSID"),
    "facebook": ("c_user", "xs"),
}


def _atomic_write_text(path: str, content: str) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    os.replace(tmp_path, path)


def _inspect_platform_cookie_auth(path: str, platform: str) -> Dict[str, Any]:
    """Inspect Netscape cookie file for a platform without ever returning cookie values."""
    result: Dict[str, Any] = {"exists": False, "valid_count": 0, "expired_count": 0, "has_auth_key": False}
    if not path or not os.path.exists(path) or os.path.getsize(path) <= 10:
        return result
    result["exists"] = True
    auth_keys = set(_PLATFORM_AUTH_COOKIE_NAMES.get((platform or "").lower(), ()))
    now_ts = int(time.time())
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for ln in f:
                s = ln.strip()
                if not s or s.startswith("#"):
                    continue
                parts = s.split("\t")
                if len(parts) < 7 or not parts[5].strip():
                    continue
                cname = parts[5].strip()
                try:
                    exp = int(float(parts[4].strip() or "0"))
                except ValueError:
                    exp = 0
                if exp > 0 and exp < now_ts:
                    result["expired_count"] += 1
                    continue
                result["valid_count"] += 1
                if cname in auth_keys:
                    result["has_auth_key"] = True
    except OSError:
        pass
    return result


def _classify_ytdlp_error(err_text: str, clean_url: str, auth_args: List[str]) -> Tuple[bool, str]:
    """Classify yt-dlp error into expired cookie / missing auth / blocked_authorized_source vs transient format error."""
    low = (err_text or "").lower()
    plat = _domain_to_platform(_infer_cookie_domain(clean_url)) or "nền tảng"
    is_auth_like = any(
        k in low
        for k in ("fresh cookies", "cookies", "sign in", "login", "logged in", "403", "forbidden", "unauthorized")
    )
    if not is_auth_like:
        return False, err_text[-300:]

    cookie_file = None
    if "--cookies" in auth_args:
        idx = auth_args.index("--cookies")
        if idx + 1 < len(auth_args):
            cookie_file = auth_args[idx + 1]

    if not cookie_file:
        return True, (
            f"blocked_authorized_source: Thiếu cookie/nguồn ủy quyền hợp lệ cho {plat}. "
            f"Vui lòng dán cookie {plat} hoặc cung cấp nguồn video được cấp quyền."
        )

    info = _inspect_platform_cookie_auth(cookie_file, plat)
    if info["valid_count"] == 0 and info["expired_count"] > 0:
        return True, (
            f"Cookie {plat} đã hết hạn ({info['expired_count']} cookie hết hạn). "
            f"Vui lòng lấy cookie {plat} mới và bấm 'Lưu và sử dụng'."
        )
    if not info["has_auth_key"] and plat in _PLATFORM_AUTH_COOKIE_NAMES:
        return True, (
            f"Cookie {plat} thiếu cookie xác thực cần thiết ({', '.join(_PLATFORM_AUTH_COOKIE_NAMES[plat][:2])}). "
            f"Vui lòng copy đầy đủ cookie khi đã đăng nhập {plat} và bấm 'Lưu và sử dụng'."
        )
    return True, (
        f"blocked_authorized_source: Lỗi extractor yt-dlp cho {plat} (bị chặn HTTP 403 dù đã truyền {info['valid_count']} cookie hợp lệ). "
        f"Chi tiết: {err_text[-180:]}"
    )


def save_manual_cookies(
    raw_text: str,
    target_url: str = "",
    platform_source: str = "",
    cookies_path: Optional[str] = None,
) -> Dict:
    """Validate, convert to Netscape format, and save pasted cookies atomically per platform."""
    target_path = cookies_path or REUP_MANUAL_COOKIES_PATH
    netscape_text, meta = normalize_cookie_text_to_netscape(
        raw_text,
        target_url=target_url,
        platform_source=platform_source,
    )
    with _cookie_write_lock:
        if cookies_path is None:
            header = "# Netscape HTTP Cookie File\n# Generated by App_Video Reup Direct Cookie Input\n"
            per_plat_lines: Dict[str, List[str]] = {}
            fallback_plat = _domain_to_platform(_infer_cookie_domain(target_url, platform_source)) or "douyin"
            for line in netscape_text.splitlines():
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                parts = s.split("\t")
                p = _domain_to_platform(parts[0]) if parts else None
                per_plat_lines.setdefault(p or fallback_plat, []).append(s)
            for plat_key, lines in per_plat_lines.items():
                plat_body = header + "\n".join(lines) + "\n"
                p_path = _platform_cookie_path(plat_key)
                _atomic_write_text(p_path, plat_body)
                try:
                    if _allow_supabase_cookie_sync():
                        import supabase_store
                        if supabase_store.is_configured():
                            doms = sorted({ln.split("\t")[0].strip().lstrip(".").lower() for ln in lines if "\t" in ln})
                            supabase_store.save_platform_cookie(plat_key, plat_body, cookie_count=len(lines), domains=doms)
                except Exception:
                    pass

            # Rebuild combined REUP_MANUAL_COOKIES_PATH cleanly from all per-platform files
            # so updated platform cookies completely replace stale ones without losing other platforms
            combined_lines: List[str] = []
            for pl in ("douyin", "bilibili", "tiktok", "youtube", "facebook"):
                pp = _platform_cookie_path(pl)
                if os.path.exists(pp):
                    try:
                        with open(pp, "r", encoding="utf-8", errors="ignore") as pf:
                            for ln in pf.read().splitlines():
                                st_ln = ln.strip()
                                if st_ln and not st_ln.startswith("#"):
                                    combined_lines.append(st_ln)
                    except OSError:
                        pass
            _atomic_write_text(target_path, header + ("\n".join(combined_lines) + "\n" if combined_lines else ""))
        else:
            _atomic_write_text(target_path, netscape_text)

    st = get_manual_cookies_status(cookies_path=target_path)
    return {**st, "format": meta["format"]}


def clear_manual_cookies(cookies_path: Optional[str] = None) -> Dict:
    """Delete saved manual cookie files if present and return updated status."""
    target_path = cookies_path or REUP_MANUAL_COOKIES_PATH
    with _cookie_write_lock:
        for p in ([target_path] + ([_platform_cookie_path(pl) for pl in ("douyin", "bilibili", "tiktok", "youtube", "facebook")] if cookies_path is None else [])):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
    if cookies_path is None and _allow_supabase_cookie_sync():
        try:
            import supabase_store
            if supabase_store.is_configured():
                supabase_store.delete_platform_cookies()
        except Exception:
            pass
    return get_manual_cookies_status(cookies_path=target_path)


def capture_and_save_platform_cookies(
    platform: str = "douyin",
    *,
    timeout_sec: float = 180.0,
    cookies_path: Optional[str] = None,
    playwright_factory: Optional[Any] = None,
) -> Dict:
    """Open visible isolated Chrome for manual platform login/verification and persist captured cookies."""
    from creator_reup.playwright_media_downloader import (
        _default_storage_state_path,
        capture_platform_cookies_via_browser,
    )

    plat = (platform or "douyin").strip().lower()
    res = capture_platform_cookies_via_browser(
        platform=plat,
        timeout_sec=timeout_sec,
        playwright_factory=playwright_factory,
    )
    target_url = f"https://www.{plat}.com/" if plat in ("douyin", "bilibili") else ""
    saved = save_manual_cookies(
        json.dumps({"cookies": res["cookies"]}, ensure_ascii=False),
        target_url=target_url,
        platform_source=plat,
        cookies_path=cookies_path,
    )
    st_state = res.get("storage_state")
    if isinstance(st_state, dict) and isinstance(st_state.get("origins"), list) and st_state["origins"]:
        try:
            st_path = _default_storage_state_path(plat)
            st_path.parent.mkdir(parents=True, exist_ok=True)
            st_path.write_text(
                json.dumps({"cookies": [], "origins": st_state["origins"]}, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass
    return {
        **saved,
        "platform": plat,
        "has_login_cookie": bool(res.get("has_login_cookie")),
    }


def _build_ytdlp_auth_and_net_args(
    url: str = "",
    browser_cookies: str = "",
    custom_cookies: str = "",
    platform_source: str = "",
) -> List[str]:
    """Tạo args proxy, cookies, referer phù hợp theo từng nền tảng (Douyin/Bilibili/TikTok/YT/FB)."""
    args = []
    target_domain = _infer_cookie_domain(url, platform_source)
    target_plat = _domain_to_platform(target_domain) or "douyin"
    plat_cookie_path = _platform_cookie_path(target_plat)
    if not os.path.exists(REUP_MANUAL_COOKIES_PATH) and not os.path.exists(plat_cookie_path):
        _hydrate_cookies_from_supabase()
    root_cookies = os.path.join(BASE_DIR, "cookies.txt")

    if custom_cookies and custom_cookies.strip():
        try:
            save_manual_cookies(custom_cookies, target_url=url, platform_source=platform_source)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        if _cookie_file_has_domain(plat_cookie_path, target_domain):
            args.extend(["--cookies", plat_cookie_path])
        elif _cookie_file_has_domain(REUP_MANUAL_COOKIES_PATH, target_domain):
            args.extend(["--cookies", REUP_MANUAL_COOKIES_PATH])
        else:
            args.extend(["--cookies", REUP_MANUAL_COOKIES_PATH])
    else:
        plat_exists = _cookie_file_has_domain(plat_cookie_path, target_domain)
        manual_matches = _cookie_file_has_domain(REUP_MANUAL_COOKIES_PATH, target_domain)
        manual_exists = os.path.exists(REUP_MANUAL_COOKIES_PATH) and os.path.getsize(REUP_MANUAL_COOKIES_PATH) > 10
        root_matches = _cookie_file_has_domain(root_cookies, target_domain)
        root_exists = os.path.exists(root_cookies) and os.path.getsize(root_cookies) > 10

        if browser_cookies == "manual":
            if plat_exists:
                args.extend(["--cookies", plat_cookie_path])
            elif manual_matches:
                args.extend(["--cookies", REUP_MANUAL_COOKIES_PATH])
            elif manual_exists:
                args.extend(["--cookies", REUP_MANUAL_COOKIES_PATH])
            elif root_matches or root_exists:
                args.extend(["--cookies", root_cookies])
            else:
                raise RuntimeError(
                    f"Chưa có cookie hợp lệ cho {target_plat}. Vui lòng dán cookie {target_plat} hoặc chuyển sang Chrome/Edge."
                )
        elif browser_cookies in ("chrome", "edge"):
            args.extend(["--cookies-from-browser", browser_cookies])
        else:
            if plat_exists:
                args.extend(["--cookies", plat_cookie_path])
            elif manual_matches:
                args.extend(["--cookies", REUP_MANUAL_COOKIES_PATH])
            elif root_matches:
                args.extend(["--cookies", root_cookies])

    proxy_url = _get_proxy_url()
    if proxy_url:
        args.extend(["--proxy", proxy_url])

    low = (url or "").lower()
    if "bilibili.com" in low or "b23.tv" in low:
        ref_url = url if low.startswith("http") else "https://www.bilibili.com/"
        args.extend(["--add-header", f"Referer:{ref_url}"])
        args.extend(["--add-header", "Origin:https://www.bilibili.com"])
    elif "douyin.com" in low:
        args.extend(["--add-header", "Referer:https://www.douyin.com/"])
    return args


def _translate_search_keyword_to_zh(keyword: str) -> str:
    """Dịch nhanh từ khóa tiếng Việt/Anh sang tiếng Trung ngắn gọn để tìm đúng video trên Bilibili/Douyin."""
    kw = (keyword or "").strip()
    if not kw:
        return kw
    if re.search(r"[\u4e00-\u9fff]", kw):
        return kw

    # 1. Dịch nhanh qua Google Translate public endpoint (không tốn quota Gemini)
    try:
        import urllib.request
        gt_url = (
            "https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=zh-CN&dt=t&q="
            + urllib.parse.quote(kw)
        )
        req = urllib.request.Request(gt_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as r:
            data = json.loads(r.read().decode("utf-8"))
        zh = "".join(p[0] for p in (data[0] or []) if p and p[0]).strip()
        if zh and re.search(r"[\u4e00-\u9fff]", zh):
            return zh
    except Exception:
        pass

    # 2. Fallback qua Gemini nếu endpoint trên lỗi
    keys = _get_gemini_keys()
    if keys:
        try:
            from google import genai
            prompt = (
                f"Translate this video search keyword to short Simplified Chinese (2-5 chars) for Bilibili/Douyin search.\n"
                f"Keyword: {kw}\nReturn ONLY the Chinese phrase."
            )
            kw_models = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.8-flash", "gemini-2.5-flash-lite", "gemini-2.5-flash"]
            clients: Dict[str, Any] = {}
            for key, m in iter_gemini_candidates(keys, kw_models):
                if should_skip_gemini_candidate(key, m):
                    continue
                try:
                    client = clients.get(key) or _make_gemini_client(key, timeout_ms=25000)
                    clients[key] = client
                    res = client.models.generate_content(model=m, contents=prompt)
                    zh = (getattr(res, "text", None) or "").strip().splitlines()[0].strip()
                    if zh and re.search(r"[\u4e00-\u9fff]", zh):
                        mark_gemini_pair_success(key, m)
                        return zh
                except Exception as e:
                    mark_gemini_pair_error(key, m, e)
                    continue
        except Exception:
            pass
    return kw


def crawl_bilibili_search(keyword: str, limit: int = 12) -> List[Dict]:
    """Tìm kiếm video Bilibili trực tiếp qua Web Search API (kèm buvid3/buvid4 từ finger/spi tránh 412)."""
    import requests
    search_kw = _translate_search_keyword_to_zh(keyword)
    s = requests.Session()
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "Referer": "https://www.bilibili.com/",
    })
    proxy_url = _get_proxy_url()
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    try:
        spi_resp = s.get("https://api.bilibili.com/x/frontend/finger/spi", timeout=6, proxies=proxies)
        if spi_resp.status_code == 200:
            spi_data = spi_resp.json().get("data") or {}
            if spi_data.get("b_3"):
                s.cookies.set("buvid3", spi_data["b_3"])
            if spi_data.get("b_4"):
                s.cookies.set("buvid4", spi_data["b_4"])
    except Exception:
        s.get("https://www.bilibili.com/", timeout=6, proxies=proxies)

    resp = s.get(
        "https://api.bilibili.com/x/web-interface/search/type",
        params={"search_type": "video", "keyword": search_kw, "page": 1, "page_size": max(1, min(limit, 30))},
        headers={"Referer": "https://search.bilibili.com/"},
        timeout=10,
        proxies=proxies,
    )
    resp.raise_for_status()
    data = resp.json()
    raw_items = data.get("data", {}).get("result", []) or []
    results = []
    for item in raw_items[:limit]:
        bvid = item.get("bvid") or ""
        if not bvid:
            continue
        title = html.unescape(re.sub(r"<[^>]+>", "", str(item.get("title") or ""))).strip()
        pic = str(item.get("pic") or "")
        if pic.startswith("//"):
            pic = "https:" + pic
        dur_raw = str(item.get("duration") or "0:00")
        dur_sec = 0.0
        if ":" in dur_raw:
            parts = dur_raw.split(":")
            try:
                dur_sec = sum(int(p) * (60 ** idx) for idx, p in enumerate(reversed(parts)))
            except Exception:
                dur_sec = 0.0
        results.append({
            "id": bvid,
            "title": title or bvid,
            "url": f"https://www.bilibili.com/video/{bvid}",
            "thumbnail": pic,
            "duration": dur_sec,
            "duration_str": _format_duration(dur_sec) if dur_sec > 0 else dur_raw,
            "uploader": item.get("author") or "Bilibili",
            "view_count": int(item.get("play") or 0),
            "platform": "Bilibili",
            "search_keyword": search_kw,
        })
    return results


def crawl_video_links(
    query_or_url: str,
    limit: int = 12,
    platform_source: str = "auto",
    browser_cookies: str = "",
    custom_cookies: str = "",
) -> List[Dict]:
    """
    Crawl danh sách video từ URL kênh/playlist/video (YouTube, Douyin, Bilibili, TikTok, FB)
    hoặc từ khóa tìm kiếm theo nguồn đã chọn (auto/youtube, bilibili, douyin).
    """
    raw = normalize_video_url(query_or_url)
    if not raw:
        return []

    is_url = raw.startswith("http://") or raw.startswith("https://")
    if not is_url:
        if platform_source == "bilibili":
            return crawl_bilibili_search(raw, limit=limit)
        if platform_source == "douyin":
            # Douyin không mở search API không cookie; thử tìm hoặc báo hướng dẫn rõ nếu không phải URL
            target = f"ytsearch{max(1, min(limit, 30))}:{raw} douyin"
        else:
            target = f"ytsearch{max(1, min(limit, 30))}:{raw}"
    else:
        target = raw
        if _detect_platform_from_url(target) == "Douyin":
            from creator_reup.playwright_media_downloader import inspect_douyin_video_with_playwright
            info = inspect_douyin_video_with_playwright(
                target,
                custom_cookies=custom_cookies,
            )
            dur = float(info.get("duration") or 0)
            return [{
                "id": str(info.get("id") or "1"),
                "title": str(info.get("title") or "Video Douyin").strip(),
                "url": str(info.get("url") or target),
                "thumbnail": str(info.get("thumbnail") or ""),
                "duration": dur,
                "duration_str": _format_duration(dur),
                "uploader": str(info.get("uploader") or ""),
                "view_count": int(info.get("view_count") or 0),
                "platform": "Douyin",
            }]

    cmd = _get_ytdlp_base_cmd() + [
        "--flat-playlist",
        "--dump-single-json",
        "--no-warnings",
        "--ignore-errors",
        "--playlist-end", str(max(1, min(limit, 30))),
    ] + _build_ytdlp_auth_and_net_args(
        target,
        browser_cookies=browser_cookies,
        custom_cookies=custom_cookies,
        platform_source=platform_source,
    ) + [target]

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45)
        if not res.stdout or not res.stdout.strip():
            err_msg = (res.stderr or "").strip()
            low_err = err_msg.lower()
            if "douyin.com" in target.lower() or "dpapi" in low_err or "could not find" in low_err or "cookies" in low_err:
                raise RuntimeError(
                    "Douyin/trình duyệt chưa lấy được cookie hợp lệ. Hãy dán trực tiếp chuỗi Cookie vào ô 'Nhập Cookie trực tiếp' ngay bên dưới (không cần tìm file cookies.txt)."
                )
            raise RuntimeError(err_msg or "Không lấy được dữ liệu từ link/từ khóa này.")
        data = json.loads(res.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Lỗi phân tích dữ liệu crawl: {e}")

    entries = data.get("entries") if isinstance(data, dict) and "entries" in data else [data]
    results = []
    for item in (entries or []):
        if not isinstance(item, dict):
            continue
        vid_url = item.get("webpage_url") or item.get("url") or ""
        if vid_url and not vid_url.startswith("http"):
            vid_id = item.get("id") or vid_url
            ext_key = str(data.get("extractor_key", "")).lower()
            if "bilibili" in ext_key or str(vid_id).startswith("BV"):
                vid_url = f"https://www.bilibili.com/video/{vid_id}"
            elif "douyin" in ext_key:
                vid_url = f"https://www.douyin.com/video/{vid_id}"
            elif ext_key.startswith("youtube") or not is_url:
                vid_url = f"https://www.youtube.com/watch?v={vid_id}"
        if not vid_url:
            continue

        thumbs = item.get("thumbnails") or []
        thumb_url = item.get("thumbnail") or (thumbs[-1].get("url") if thumbs and isinstance(thumbs[-1], dict) else "")
        dur = float(item.get("duration") or 0)
        results.append({
            "id": str(item.get("id") or len(results) + 1),
            "title": (item.get("title") or "Video không tiêu đề").strip(),
            "url": vid_url,
            "thumbnail": thumb_url,
            "duration": dur,
            "duration_str": _format_duration(dur),
            "uploader": item.get("uploader") or item.get("channel") or data.get("uploader") or "",
            "view_count": int(item.get("view_count") or 0),
            "platform": _detect_platform_from_url(vid_url),
        })
        if len(results) >= limit:
            break
    return results


def download_video_from_url(
    url: str,
    work_dir: str,
    browser_cookies: str = "",
    custom_cookies: str = "",
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
) -> str:
    """
    Tải video từ link (YouTube/TikTok/Douyin/Bilibili/FB) về work_dir/source.mp4.
    - Douyin: ưu tiên Playwright Authenticated Chrome (intercept API + CDN), fallback yt-dlp.
    - Bilibili: thử yt-dlp trước, nếu bị HTTP 403/chặn tự động chuyển sang Playwright Chrome + DASH FFmpeg merge.
    """
    def _emit(msg: str, level: str = "INFO") -> None:
        default_tracker.log(msg, level=level)
        if log_cb:
            try:
                log_cb(msg)
            except Exception:
                pass

    os.makedirs(work_dir, exist_ok=True)
    clean_url = normalize_video_url(url)
    out_tpl = os.path.join(work_dir, "source.%(ext)s")
    ffmpeg_exe = get_ffmpeg_exe()
    plat = _detect_platform_from_url(clean_url)
    _emit(f"⬇️ [Tải nguồn] Nền tảng={plat} | URL={clean_url}")

    auth_args = _build_ytdlp_auth_and_net_args(clean_url, browser_cookies=browser_cookies, custom_cookies=custom_cookies)

    douyin_pw_err = ""
    if plat == "Douyin":
        try:
            from creator_reup.playwright_media_downloader import download_douyin_with_playwright
            default_tracker.update_progress(12, "Đang mở Chrome Playwright lấy luồng Douyin...")
            pw_res = download_douyin_with_playwright(
                clean_url,
                work_dir,
                custom_cookies=custom_cookies,
                ffmpeg_exe=ffmpeg_exe,
                log_cb=log_cb,
                progress_cb=progress_cb,
            )
            default_tracker.update_progress(24, "Đã tải xong video Douyin qua Playwright.")
            _emit(
                f"Đã tải video Douyin (ID={pw_res.get('verified_aweme_id') or '?'}) "
                f"{pw_res.get('width', 0)}x{pw_res.get('height', 0)} | {round(float(pw_res.get('duration') or 0), 1)}s | audio={pw_res.get('has_audio')}"
            )
            return pw_res["video_path"]
        except Exception as pw_err:
            douyin_pw_err = str(pw_err)
            _emit(f"⚠️ Playwright Douyin chưa tải được ({pw_err}), thử fallback yt-dlp...", level="WARN")

    format_candidates = [
        "bv*[vcodec^=avc][height<=1080]+ba/bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b",
        "bv*[height<=720]+ba/b[height<=720]/b",
    ]

    last_err = ""
    fatal_auth_msg = ""
    for attempt_idx, fmt in enumerate(format_candidates):
        default_tracker.check_cancelled()
        for fn in os.listdir(work_dir):
            if fn.startswith("source."):
                try:
                    os.remove(os.path.join(work_dir, fn))
                except OSError:
                    pass

        cmd = _get_ytdlp_base_cmd() + [
            "-f", fmt,
            "--merge-output-format", "mp4",
            "--no-playlist",
            "--no-warnings",
            "--newline",
            "--socket-timeout", "12",
            "--retries", "2",
            "--ffmpeg-location", ffmpeg_exe,
            "-o", out_tpl,
        ] + auth_args + [clean_url]

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        default_tracker.register_process(proc)
        tail_lines = []
        last_activity = time.monotonic()
        last_pct_ui = -1
        try:
            while True:
                default_tracker.check_cancelled()
                line = proc.stdout.readline() if proc.stdout else ""
                if line:
                    last_activity = time.monotonic()
                    s_line = line.strip()
                    if s_line:
                        tail_lines.append(s_line)
                        if len(tail_lines) > 15:
                            tail_lines.pop(0)
                        m_pct = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%", s_line)
                        if m_pct:
                            dl_pct = float(m_pct.group(1))
                            ui_pct = 8 + int(dl_pct * 0.16)
                            if ui_pct > last_pct_ui:
                                last_pct_ui = ui_pct
                                default_tracker.update_progress(ui_pct, f"Đang tải video nguồn ({dl_pct:.0f}%)...")
                else:
                    if proc.poll() is not None:
                        break
                    if time.monotonic() - last_activity > 35:
                        proc.kill()
                        last_err = "Kết nối tải video bị treo quá 35s (0 bytes)."
                        break
                    time.sleep(0.15)

            if proc.returncode == 0:
                for fn in os.listdir(work_dir):
                    if fn.startswith("source.") and fn.lower().endswith((".mp4", ".mkv", ".webm", ".mov")) and not fn.endswith(".part"):
                        return os.path.join(work_dir, fn)
            else:
                last_err = "\n".join(tail_lines[-5:]) or f"Mã lỗi yt-dlp: {proc.returncode}"
                is_fatal_auth, classified_msg = _classify_ytdlp_error(last_err, clean_url, auth_args)
                if is_fatal_auth:
                    fatal_auth_msg = classified_msg
                    break
        finally:
            default_tracker.unregister_process(proc)

        default_tracker.log(f"⚠️ Thử tải lần {attempt_idx + 1} chưa thành công, chuyển sang định dạng nhẹ hơn...", level="WARN")

    if plat == "Bilibili":
        try:
            from creator_reup.playwright_media_downloader import download_bilibili_with_playwright
            default_tracker.log("⚠️ yt-dlp Bilibili bị chặn/lỗi, tự động chuyển sang Playwright Authenticated Chrome...", level="WARN")
            default_tracker.update_progress(14, "Đang mở Chrome Playwright lấy luồng DASH Bilibili...")
            pw_res = download_bilibili_with_playwright(
                clean_url,
                work_dir,
                custom_cookies=custom_cookies,
                ffmpeg_exe=ffmpeg_exe,
            )
            default_tracker.update_progress(24, "Đã tải & ghép DASH Bilibili qua Playwright.")
            default_tracker.log("Đã tải video Bilibili qua Playwright Authenticated Chrome + FFmpeg.")
            return pw_res["video_path"]
        except Exception as pw_err:
            raise RuntimeError(f"Tải video thất bại (yt-dlp + Playwright): {pw_err}") from pw_err

    if fatal_auth_msg:
        if douyin_pw_err:
            raise RuntimeError(f"Playwright Douyin lỗi: {douyin_pw_err} | Fallback yt-dlp: {fatal_auth_msg}")
        raise RuntimeError(fatal_auth_msg)
    _, final_msg = _classify_ytdlp_error(last_err, clean_url, auth_args)
    if douyin_pw_err:
        raise RuntimeError(f"Tải Douyin thất bại — Playwright: {douyin_pw_err} | yt-dlp: {final_msg}")
    raise RuntimeError(f"Tải video thất bại: {final_msg}")


def probe_video_info(video_path: str) -> Dict:
    """Lấy width, height, duration (seconds), has_audio của video nguồn (hỗ trợ cả ffmpeg fallback khi thiếu ffprobe)."""
    ffprobe_exe = get_ffprobe_exe()
    info = {"width": 1080, "height": 1920, "duration": 0.0, "has_audio": False}
    try:
        if shutil.which(ffprobe_exe) or os.path.exists(ffprobe_exe):
            cmd = [
                ffprobe_exe, "-v", "quiet", "-print_format", "json",
                "-show_format", "-show_streams", video_path
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if res.returncode == 0 and res.stdout:
                data = json.loads(res.stdout)
                info["duration"] = float(data.get("format", {}).get("duration") or 0)
                for s in data.get("streams", []):
                    if s.get("codec_type") == "video" and s.get("width") and s.get("height"):
                        info["width"] = int(s["width"])
                        info["height"] = int(s["height"])
                    elif s.get("codec_type") == "audio":
                        info["has_audio"] = True
                if info["duration"] > 0:
                    return info
    except Exception:
        pass

    # Fallback bằng ffmpeg -i khi máy không có ffprobe
    try:
        ffmpeg_exe = get_ffmpeg_exe()
        res = subprocess.run([ffmpeg_exe, "-i", video_path], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
        err = res.stderr or ""
        m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
        if m_dur:
            info["duration"] = int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))
        m_dim = re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})", err)
        if m_dim:
            info["width"] = int(m_dim.group(1))
            info["height"] = int(m_dim.group(2))
        if "Audio:" in err:
            info["has_audio"] = True
    except Exception:
        pass
    return info


DEFAULT_VOICE_ROLE_MAP: Dict[str, str] = {
    "narrator": "",
    "male_main": "capcut:BV075_streaming",
    "male_cocky": "capcut:BV560_streaming",
    "female_main": "capcut:BV074_streaming",
    "female_warm": "capcut:BV562_streaming",
    "cute_child": "capcut:BV421_vivn_streaming",
    "villain": "capcut:BV560_streaming",
}


def infer_voice_role(speaker: str = "", voice_role: str = "") -> str:
    """Normalize or infer a canonical speaker voice_role from Gemini metadata."""
    vr = str(voice_role or "").strip().lower()
    if vr in DEFAULT_VOICE_ROLE_MAP:
        return vr
    sp = str(speaker or "").strip().lower()
    if not sp:
        return "narrator"
    if any(tok in sp for tok in ("bánh bao", "thiếu gia", "cocky", "ngầu", "công tử")):
        return "male_cocky"
    if any(tok in sp for tok in ("bạo bạo", "bé", "nhỏ", "con", "em bé", "cháu", "child", "pup", "cute")):
        return "cute_child"
    if any(tok in sp for tok in ("mẹ", "bà", "cô lớn", "mom", "grandma", "warm")):
        return "female_warm"
    if any(tok in sp for tok in ("nữ", "chị", "em gái", "cô", "vợ", "female", "girl")):
        return "female_main"
    if any(tok in sp for tok in ("phản diện", "kẻ xấu", "trùm", "boss", "ác", "villain", "lão nhị")):
        return "villain"
    if any(tok in sp for tok in ("hắc tử", "thường ca", "đại ca", "anh", "nam", "bố", "chồng", "male")):
        return "male_main"
    return "narrator"


def resolve_segment_voice(
    seg: Dict[str, Any],
    default_voice: str = "capcut:BV075_streaming",
    *,
    multi_voice_enabled: bool = False,
    voice_role_map: Optional[Dict[str, str]] = None,
) -> str:
    """Resolve the concrete TTS voice ID for a segment cleanly."""
    explicit = str(seg.get("voice") or "").strip()
    if explicit:
        return explicit
    if not multi_voice_enabled:
        return default_voice
    role = infer_voice_role(str(seg.get("speaker") or ""), str(seg.get("voice_role") or ""))
    merged_map = dict(DEFAULT_VOICE_ROLE_MAP)
    if isinstance(voice_role_map, dict):
        for k, v in voice_role_map.items():
            if k and str(v or "").strip():
                merged_map[str(k).strip().lower()] = str(v).strip()
    chosen = str(merged_map.get(role) or "").strip()
    return chosen or default_voice


def _align_segments_to_speech_onsets(
    segments: List[Dict[str, Any]],
    wav_seg: Optional[AudioSegment],
    total_dur_ms: int,
) -> List[Dict[str, Any]]:
    """Snap Gemini start_ms slightly onto real vocal onset in `original_audio.wav` to prevent drift.

    Leaves uniform/synthetic audio (such as silence or steady test tones) untouched.
    """
    if not segments or wav_seg is None or len(wav_seg) < 600:
        return segments
    try:
        dur_ms = len(wav_seg)
        win = 40
        samples = [
            -95.0 if math.isinf(d) else max(-95.0, float(d))
            for d in (wav_seg[t:min(dur_ms, t + win)].dBFS for t in range(0, dur_ms, win))
        ]
        if len(samples) < 10 or max(samples) <= -70.0:
            return segments
        spread = max(samples) - min(samples)
        # Skip flat synthetic signals / constant noise
        if spread < 8.0:
            return segments
        sorted_db = sorted(samples)
        noise_floor = sorted_db[max(0, len(sorted_db) // 5)]
        speech_thresh = max(-42.0, noise_floor + 6.0)

        aligned: List[Dict[str, Any]] = []
        prev_end = 0
        for idx, seg in enumerate(segments):
            cur = dict(seg)
            st = int(cur.get("start_ms") or 0)
            en = int(cur.get("end_ms") or (st + 1000))
            next_st = int(segments[idx + 1].get("start_ms") or total_dur_ms) if idx + 1 < len(segments) else total_dur_ms

            st_idx = max(0, min(len(samples) - 1, st // win))
            # Only snap if Gemini's start_ms sits in silence while speech starts nearby (-280ms..+520ms)
            if samples[st_idx] < speech_thresh:
                lo_i = max(prev_end // win, max(0, (st - 280) // win))
                hi_i = min(len(samples) - 1, min((en - 250) // win, (st + 520) // win))
                best_i = None
                for wi in range(lo_i, hi_i + 1):
                    if samples[wi] >= speech_thresh:
                        best_i = wi
                        break
                if best_i is not None:
                    new_st = max(prev_end, min(best_i * win, en - 250))
                    shift = new_st - st
                    cur["start_ms"] = new_st
                    if shift > 0 and en + shift <= next_st:
                        cur["end_ms"] = min(total_dur_ms, en + shift)
            prev_end = int(cur.get("end_ms") or st)
            aligned.append(cur)
        return aligned
    except Exception:
        return segments


def _extract_chunk_contact_sheet(
    ffmpeg_exe: str,
    video_path: str,
    start_s: float,
    dur_s: float,
    out_jpg: str,
) -> Optional[bytes]:
    """Extract one lightweight 2x2 visual contact-sheet JPEG (~25KB) for multi-speaker scene grounding."""
    try:
        if not video_path or not os.path.exists(video_path) or os.path.getsize(video_path) < 10000:
            return None
        fps_expr = f"4/{max(2.0, dur_s):.2f}"
        subprocess.run(
            [
                ffmpeg_exe, "-y", "-nostdin",
                "-ss", f"{max(0.0, start_s):.3f}",
                "-t", f"{max(1.0, dur_s):.3f}",
                "-i", video_path,
                "-vf", f"fps={fps_expr},scale=320:-2,tile=2x2",
                "-frames:v", "1", "-q:v", "5",
                out_jpg,
            ],
            capture_output=True,
            timeout=20,
        )
        if os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 500:
            with open(out_jpg, "rb") as f:
                return f.read()
    except Exception:
        pass
    return None


_HALLUCINATION_PHRASE_RULES: List[Tuple[re.Pattern, Tuple[str, ...], str]] = [
    (
        re.compile(r"đoạn\s+cuối\s+mới\s+là\s+đỉnh\s+của\s+chóp(?:\s*,?\s*đừng\s+tua)?[!.,;:\s]*", re.IGNORECASE),
        ("最后", "结尾", "ending", "end"),
        "not_opening",
    ),
    (
        re.compile(r"(?:nhớ\s+|hãy\s+)?follow\s+để\s+xem\s+tập\s+sau[^.!?]*[.!?]?\s*", re.IGNORECASE),
        ("关注", "follow", "下集", "next", "subscribe"),
        "not_closing",
    ),
    (
        re.compile(r"mới\s+vào\s+game\s+đã\s+bị\s+đồng\s+đội\s+bán\s+đứng[^.!?]*[.!?]?\s*", re.IGNORECASE),
        ("队友", "坑", "出卖", "teammate", "betray"),
        "not_opening",
    ),
]


def _strip_mid_video_hallucinations(
    segments: List[Dict],
    *,
    is_opening: bool = False,
    is_closing: bool = False,
) -> List[Dict]:
    """Remove boilerplate hook/CTA/sample-story phrases injected mid-video when original_text does not support them."""
    cleaned_out: List[Dict] = []
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        vi = str(seg.get("vi_text") or "").strip()
        orig = str(seg.get("original_text") or "").lower()
        if not vi:
            continue
        for pat, orig_guards, scope in _HALLUCINATION_PHRASE_RULES:
            if scope == "not_opening" and is_opening:
                continue
            if scope == "not_closing" and is_closing:
                continue
            if any(g in orig for g in orig_guards):
                continue
            if pat.search(vi):
                vi = pat.sub("", vi).strip(" ,;:-")
        vi = re.sub(r"\s{2,}", " ", vi).strip()
        if not vi or not re.search(r"[0-9A-Za-zÀ-ỹ]", vi):
            continue
        seg_copy = dict(seg)
        seg_copy["vi_text"] = vi
        cleaned_out.append(seg_copy)
    return cleaned_out


_CLICHE_OPENING_PATTERNS: List[Tuple[re.Pattern, Tuple[str, ...], str]] = [
    (
        re.compile(r"^\s*sống\s+(?:gần\s+)?nửa\s+đời(?:\s+người)?\s+mới\s+biết\b[,:\s-]*", re.IGNORECASE),
        ("半辈子",),
        "Sống nửa đời (người) mới biết...",
    ),
    (
        re.compile(r"^\s*sống\s+\d+\s+năm\s+mới\s+biết\b[,:\s-]*", re.IGNORECASE),
        ("年才知道", "岁才知道"),
        "Sống [X] năm mới biết...",
    ),
    (
        re.compile(r"^\s*(?:99%|chín\s+mươi\s+chín\s+phần\s+trăm)\s+người(?:\s+việt)?\s+(?:chưa|không)\s+biết\b[,:\s-]*", re.IGNORECASE),
        ("99%", "百分之九十九"),
        "99% người chưa biết...",
    ),
]


def _normalize_vi_tokens(text: str) -> List[str]:
    """Normalize Vietnamese phrase into lowercase word tokens without punctuation for prefix matching."""
    raw = str(text or "").strip().lower()
    if not raw:
        return []
    cleaned = re.sub(r"[^\w\sÀ-ỹà-ỹđĐ]", " ", raw, flags=re.UNICODE)
    return [tok for tok in cleaned.split() if tok]


def collect_recent_channel_openings(
    profile_slug: str = "",
    translation_mode: str = "",
    *,
    limit: int = 8,
    exclude_job_id: str = "",
    work_root: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Collect recent opening lines and titles for a Page/profile to prevent repetitive hooks across videos."""
    empty_res: Dict[str, Any] = {
        "openings": [],
        "titles": [],
        "repeated_opening_prefixes": [],
        "repeated_title_prefixes": [],
    }
    if os.environ.get("PYTEST_CURRENT_TEST") and work_root is None:
        return empty_res

    slug_low = str(profile_slug or "").strip().lower()
    mode_low = str(translation_mode or "").strip().lower()
    if not slug_low and not mode_low:
        return empty_res

    max_items = max(1, min(int(limit or 8), 20))
    raw_openings: List[str] = []
    raw_titles: List[str] = []

    try:
        from reup_studio import job_store

        jobs = job_store.list_jobs(limit=180, work_root=work_root)
    except Exception:
        jobs = []

    for job in jobs or []:
        if not isinstance(job, dict):
            continue
        jid = str(job.get("job_id") or "").strip()
        if exclude_job_id and jid == exclude_job_id:
            continue
        j_slug = str(job.get("profile_slug") or "").strip().lower()
        snap = job.get("settings_snapshot") if isinstance(job.get("settings_snapshot"), dict) else {}
        j_mode = str(job.get("translation_mode") or snap.get("translation_mode") or "").strip().lower()

        if slug_low:
            if j_slug and j_slug != slug_low:
                continue
            if not j_slug and mode_low and j_mode != mode_low:
                continue
            if not j_slug and not j_mode:
                continue
        elif mode_low and j_mode != mode_low:
            continue

        segs = job.get("segments") or (job.get("result") or {}).get("segments") or []
        if isinstance(segs, list) and segs and isinstance(segs[0], dict):
            first_vi = str(segs[0].get("vi_text") or "").strip()
            if first_vi:
                raw_openings.append(first_vi)
        title_val = str(job.get("title") or (job.get("result") or {}).get("title") or "").strip()
        if title_val and re.search(r"[À-ỹà-ỹa-zA-Z]", title_val):
            raw_titles.append(title_val)
        if len(raw_openings) >= max_items * 2 and len(raw_titles) >= max_items * 2:
            break

    # Supplement recent titles from finalized output folders if needed
    if slug_low and len(raw_titles) < max_items:
        base_root = Path(work_root) if work_root is not None else Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        reup_dir = base_root / "output" / "final" / "reup" / slug_low
        if reup_dir.is_dir():
            try:
                meta_files = sorted(reup_dir.glob("*/meta.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            except Exception:
                meta_files = []
            for mp in meta_files[: max_items * 2]:
                try:
                    mdata = json.loads(mp.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(mdata, dict):
                    mt = str(mdata.get("title") or "").strip()
                    if mt and re.search(r"[À-ỹà-ỹa-zA-Z]", mt):
                        raw_titles.append(mt)

    opening_prefix_counts: Dict[str, int] = {}
    for op in raw_openings[: max_items * 2]:
        toks = _normalize_vi_tokens(op)
        if len(toks) >= 4:
            p4 = " ".join(toks[:4])
            opening_prefix_counts[p4] = opening_prefix_counts.get(p4, 0) + 1
        elif len(toks) >= 3:
            p3 = " ".join(toks[:3])
            opening_prefix_counts[p3] = opening_prefix_counts.get(p3, 0) + 1

    title_prefix_counts: Dict[str, int] = {}
    chuan_vi_count = 0
    for tt in raw_titles[: max_items * 2]:
        tt_toks = _normalize_vi_tokens(tt)
        if len(tt_toks) >= 2:
            t2 = " ".join(tt_toks[:2])
            title_prefix_counts[t2] = title_prefix_counts.get(t2, 0) + 1
        if "chuẩn vị" in tt.lower() or "tại nhà" in tt.lower():
            chuan_vi_count += 1

    repeated_openings = [
        pref for pref, cnt in sorted(opening_prefix_counts.items(), key=lambda kv: -kv[1]) if cnt >= 2
    ][:6]
    repeated_titles = [
        pref for pref, cnt in sorted(title_prefix_counts.items(), key=lambda kv: -kv[1]) if cnt >= 2
    ][:6]
    if chuan_vi_count >= 2 and "ngon chuẩn vị" not in repeated_titles:
        repeated_titles.append("ngon chuẩn vị")

    dedup_openings: List[str] = []
    seen_op = set()
    for op in raw_openings:
        k = " ".join(_normalize_vi_tokens(op))
        if k and k not in seen_op:
            seen_op.add(k)
            dedup_openings.append(op)
        if len(dedup_openings) >= max_items:
            break

    dedup_titles: List[str] = []
    seen_tt = set()
    for tt in raw_titles:
        k = " ".join(_normalize_vi_tokens(tt))
        if k and k not in seen_tt:
            seen_tt.add(k)
            dedup_titles.append(tt)
        if len(dedup_titles) >= max_items:
            break

    return {
        "openings": dedup_openings,
        "titles": dedup_titles,
        "repeated_opening_prefixes": repeated_openings,
        "repeated_title_prefixes": repeated_titles,
    }


def format_recent_channel_anti_repeat_block(
    history: Optional[Dict[str, Any]],
    *,
    sparse_visual_mode: bool = False,
) -> str:
    """Format a compact prompt section telling Gemini which recent openings and title patterns to avoid."""
    if not isinstance(history, dict):
        return ""
    openings = [str(x).strip() for x in (history.get("openings") or []) if str(x).strip()]
    titles = [str(x).strip() for x in (history.get("titles") or []) if str(x).strip()]
    rep_op = [str(x).strip() for x in (history.get("repeated_opening_prefixes") or []) if str(x).strip()]
    rep_tt = [str(x).strip() for x in (history.get("repeated_title_prefixes") or []) if str(x).strip()]
    if not openings and not titles and not rep_op and not rep_tt:
        return ""

    lines = [
        "- 🚫 CHỐNG LẶP MỞ BÀI & TIÊU ĐỀ VỚI CÁC VIDEO GẦN ĐÂY TRÊN KÊNH NÀY (BẮT BUỘC):"
    ]
    if openings:
        max_show = 3 if sparse_visual_mode else 6
        lines.append("  * Các câu mở đầu đã dùng gần đây (KHÔNG lặp lại câu hoặc 3–4 từ mở đầu giống các câu này):")
        for op in openings[:max_show]:
            lines.append(f'    + "{op[:110]}"')
    if titles:
        lines.append("  * Các tiêu đề đã dùng gần đây (đổi góc đặt tiêu đề mới, KHÔNG lặp cùng một khuôn chữ):")
        for tt in titles[:5]:
            lines.append(f'    + "{tt[:90]}"')
    if rep_op:
        lines.append(
            "  * Cụm mở đầu ĐANG BỊ LẶP NHIỀU LẦN — CẤM DÙNG LẠI Ở VIDEO NÀY: "
            + ", ".join(f'"{p}..."' for p in rep_op[:4])
        )
    if rep_tt:
        lines.append(
            "  * Khuôn tiêu đề ĐANG BỊ LẶP — CẤM DÙNG LẠI: "
            + ", ".join(f'"{p}"' for p in rep_tt[:4])
        )
    lines.append(
        "  -> Hãy viết câu mở đầu (segment 1) và video_title bằng cấu trúc câu & từ mở đầu MỚI HOÀN TOÀN, "
        "bám sát món/tình huống riêng của video này nhưng vẫn giữ chuẩn xưng hô và văn phong của Page."
    )
    return "\n".join(lines)


def _detect_repetitive_opening_or_title(
    first_vi: str,
    first_orig: str,
    video_title: str,
    history: Optional[Dict[str, Any]],
    *,
    sparse_visual_mode: bool = False,
) -> Dict[str, Any]:
    """Detect whether segment #1 or `video_title` fell back to a banned cliche or repeated a recent channel prefix."""
    vi_txt = str(first_vi or "").strip()
    orig_low = str(first_orig or "").lower()
    title_txt = str(video_title or "").strip()
    hist = history if isinstance(history, dict) else {}
    recent_openings = [str(x).strip() for x in (hist.get("openings") or []) if str(x).strip()]
    recent_titles = [str(x).strip() for x in (hist.get("titles") or []) if str(x).strip()]
    rep_op = [str(x).strip().lower() for x in (hist.get("repeated_opening_prefixes") or []) if str(x).strip()]
    rep_tt = [str(x).strip().lower() for x in (hist.get("repeated_title_prefixes") or []) if str(x).strip()]

    reasons: List[str] = []
    need_opening = False
    need_title = False

    if vi_txt:
        vi_toks = _normalize_vi_tokens(vi_txt)
        for pat, orig_guards, label in _CLICHE_OPENING_PATTERNS:
            if pat.search(vi_txt):
                has_orig_support = any(g in orig_low for g in orig_guards)
                already_overused = any(p in " ".join(vi_toks[:5]) for p in rep_op) or len(recent_openings) >= 1
                if (not has_orig_support) or already_overused:
                    need_opening = True
                    reasons.append(f"Mở đầu dính cụm sáo rỗng ({label})")
                    break

        if not need_opening and len(vi_toks) >= 3:
            check_pool = recent_openings[:2] if sparse_visual_mode else recent_openings[:6]
            p4 = " ".join(vi_toks[:4]) if len(vi_toks) >= 4 else " ".join(vi_toks)
            p3 = " ".join(vi_toks[:3])
            for prev_op in check_pool:
                prev_toks = _normalize_vi_tokens(prev_op)
                if not prev_toks:
                    continue
                if sparse_visual_mode:
                    if vi_toks == prev_toks or (len(vi_toks) >= 4 and len(prev_toks) >= 4 and vi_toks[:4] == prev_toks[:4]):
                        need_opening = True
                        reasons.append("Trùng mở đầu với video ngay trước đó")
                        break
                else:
                    if len(vi_toks) >= 4 and len(prev_toks) >= 4 and p4 == " ".join(prev_toks[:4]):
                        need_opening = True
                        reasons.append(f"Trùng 4 từ mở đầu với video gần đây ('{p4}...')")
                        break
            if not need_opening and not sparse_visual_mode and p3 in rep_op:
                need_opening = True
                reasons.append(f"Lặp cụm mở đầu nhiều video ('{p3}...')")

    if title_txt and recent_titles:
        tt_toks = _normalize_vi_tokens(title_txt)
        tt_low = title_txt.lower()
        t2 = " ".join(tt_toks[:2]) if len(tt_toks) >= 2 else ""
        if t2 and t2 in rep_tt:
            need_title = True
            reasons.append(f"Lặp khuôn tiêu đề '{t2}'")
        elif ("chuẩn vị" in tt_low or "tại nhà" in tt_low) and "ngon chuẩn vị" in rep_tt and "bí quyết" in tt_low:
            need_title = True
            reasons.append("Lặp khuôn tiêu đề 'BÍ QUYẾT ... NGON CHUẨN VỊ'")

    return {
        "needs_repair": bool(need_opening or need_title),
        "need_opening": need_opening,
        "need_title": need_title,
        "reasons": reasons,
    }


def _strip_cliche_prefix_deterministically(text: str) -> str:
    """Fallback deterministic cleanup when LLM opening rewrite fails: strip cliché lead-in and keep dish focus."""
    out = str(text or "").strip()
    for pat, _guards, _label in _CLICHE_OPENING_PATTERNS:
        out = pat.sub("", out).strip(" ,;:-")
    out = re.sub(r"\s{2,}", " ", out).strip()
    if out:
        out = out[0].upper() + out[1:]
        # Soften bare template ending if it came directly from stripped `'... nấu kiểu này mới ngon'`
        out = re.sub(
            r"\b(?:nấu|làm)\s+kiểu\s+này\s+mới\s+ngon(?=[.!?,]|$)",
            "làm theo cách này vừa thơm vừa đậm đà lắm nha",
            out,
            flags=re.IGNORECASE,
        )
    return out or str(text or "").strip()


def _repair_repetitive_opening_if_needed(
    *,
    segments: List[Dict],
    video_title: str,
    video_caption: str,
    history: Optional[Dict[str, Any]],
    translation_mode: str,
    prof_obj: Dict[str, Any],
    call_json_fn: Optional[Callable[[List[Any], str, bool], Dict]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Tuple[List[Dict], str, str, bool]:
    """Post-generation guard: micro-rewrite opening/title in 1 light text call if Gemini still repeated cliché."""
    if not segments or not isinstance(segments[0], dict):
        return segments, video_title, video_caption, False

    is_sparse = bool(prof_obj.get("sparse_visual_mode"))
    first_vi = str(segments[0].get("vi_text") or "").strip()
    first_orig = str(segments[0].get("original_text") or "").strip()
    diag = _detect_repetitive_opening_or_title(
        first_vi,
        first_orig,
        video_title,
        history,
        sparse_visual_mode=is_sparse,
    )
    if not diag.get("needs_repair"):
        return segments, video_title, video_caption, False

    import reup_translation_profiles
    import reup_tts_localizer

    need_opening = bool(diag.get("need_opening"))
    need_title = bool(diag.get("need_title"))
    hook_list = [str(h).strip() for h in (prof_obj.get("hook_list") or []) if str(h).strip()]
    rotated = reup_translation_profiles.next_rotated_hooks(
        str(prof_obj.get("id") or translation_mode),
        hook_list,
        advance=bool(hook_list),
    )
    chosen_angle = rotated[0] if rotated else "Đi thẳng vào điểm hấp dẫn thật của món ăn/tình huống."
    backup_angle = rotated[1] if len(rotated) > 1 else ""

    seg0 = segments[0]
    dur_s = max(1.0, (int(seg0.get("end_ms") or 3000) - int(seg0.get("start_ms") or 0)) / 1000.0)
    target_words = max(5, min(22, int(round(dur_s * 2.7))))
    next_ctx = "\n".join(
        f"- {str(s.get('vi_text') or '').strip()}"
        for s in segments[1:4]
        if isinstance(s, dict) and str(s.get("vi_text") or "").strip()
    )
    hist_block = format_recent_channel_anti_repeat_block(history, sparse_visual_mode=is_sparse)

    new_vi = first_vi
    new_title = video_title
    new_caption = video_caption
    repaired_via_llm = False

    if call_json_fn is not None:
        polish_prompt = (
            f"Bạn đang hiệu đính nhanh câu mở đầu & tiêu đề cho đúng văn phong Page '{prof_obj.get('label', translation_mode)}'.\n"
            f"- Vai trò & giọng văn: {prof_obj.get('persona', '')}\n"
            f"- Xưng hô cố định (giữ khớp 100% với các câu sau): {prof_obj.get('pronoun_policy', '')}\n"
            f"- Góc mở bài mới BẮT BUỘC dùng lần này: {chosen_angle}\n"
            + (f"- Góc dự phòng nếu góc trên lệch nội dung: {backup_angle}\n" if backup_angle else "")
            + (f"{hist_block}\n" if hist_block else "")
            + f"\nThông tin video hiện tại:\n"
            + f"- Lời gốc đoạn 1: {first_orig or '(không có)'}\n"
            + f"- Câu mở hiện tại (bị lỗi: {'; '.join(diag.get('reasons') or [])}): \"{first_vi}\"\n"
            + f"- 3 câu nối tiếp ngay sau đó (để giữ liền mạch & đúng món/nhân vật):\n{next_ctx or '(không có)'}\n"
            + f"- Tiêu đề hiện tại: \"{video_title}\"\n\n"
            + "YÊU CẦU:\n"
            + (
                f"1. Viết lại 'vi_text' cho câu mở đầu dài khoảng {target_words} từ (±3 từ) khớp đúng thời lượng {dur_s:.1f}s, "
                "bám sát đúng món ăn/tình huống thật của video, giọng tự nhiên ấm áp/đúng chất Page, TUYỆT ĐỐI KHÔNG dùng 'Sống nửa đời (người) mới biết...'.\n"
                if need_opening
                else "1. Giữ nguyên 'vi_text' hiện tại.\n"
            )
            + (
                "2. Viết lại 'video_title' (IN HOA 5–10 từ tiếng Việt mới mẻ, tránh lặp 'BÍ QUYẾT ... NGON CHUẨN VỊ') và 'video_caption' 1 câu tự nhiên.\n"
                if need_title
                else "2. Đặt 'video_title' và 'video_caption' giữ nguyên như cũ hoặc rỗng.\n"
            )
            + 'Trả về JSON chuẩn: {"vi_text": "...", "video_title": "...", "video_caption": "..."}'
        )
        try:
            res = call_json_fn([polish_prompt], "Hook Polish", False)
            if isinstance(res, dict):
                cand_vi = reup_tts_localizer.localize_text_for_reup_tts(
                    str(res.get("vi_text") or "").strip(),
                    translation_mode=translation_mode,
                )
                cand_title = str(res.get("video_title") or "").strip()
                cand_cap = str(res.get("video_caption") or "").strip()
                if need_opening and cand_vi:
                    recheck = _detect_repetitive_opening_or_title(
                        cand_vi,
                        first_orig,
                        cand_title or video_title,
                        history,
                        sparse_visual_mode=is_sparse,
                    )
                    if not recheck.get("need_opening"):
                        new_vi = cand_vi
                        repaired_via_llm = True
                if need_title and cand_title:
                    new_title = cand_title
                    repaired_via_llm = True
                if cand_cap and (need_title or need_opening):
                    new_caption = cand_cap
        except Exception:
            pass

    if need_opening and (not repaired_via_llm or _detect_repetitive_opening_or_title(
        new_vi, first_orig, new_title, history, sparse_visual_mode=is_sparse
    ).get("need_opening")):
        stripped = _strip_cliche_prefix_deterministically(first_vi)
        if stripped and stripped != first_vi:
            new_vi = stripped

    if need_title and new_title == video_title:
        tt_clean = re.sub(r"^\s*BÍ\s+QUYẾT\s+(?:LÀM\s+)?", "CÁCH LÀM ", new_title, flags=re.IGNORECASE).strip()
        if tt_clean != new_title:
            new_title = tt_clean

    changed = (new_vi != first_vi) or (new_title != video_title)
    if changed:
        out_segs = [dict(s) for s in segments]
        out_segs[0]["vi_text"] = new_vi
        if log_cb:
            try:
                log_cb(f"✨ [AI Hook Polish] Đã làm mới câu mở bài / tiêu đề tránh lặp khuôn ({'; '.join(diag.get('reasons') or [])}).")
            except Exception:
                pass
        return out_segs, new_title, new_caption, True

    return segments, video_title, video_caption, False


def extract_and_translate_segments(
    video_path: str,
    work_dir: str,
    translation_mode: str = "viral",
    custom_prompt: str = "",
    duration_sec: float = 0.0,
    progress_cb: Optional[Callable[[int, str], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    multi_voice_enabled: bool = False,
    align_to_audio_onsets: bool = True,
    profile_slug: str = "",
    exclude_job_id: str = "",
    recent_history: Optional[Dict[str, Any]] = None,
) -> Dict:
    """
    Trích audio (hoặc frame nếu không có audio) để Gemini Multimodal AI:
    - Bóc thoại / nhận diện diễn biến theo timeline (start_ms, end_ms)
    - Dịch & viết lại tiếng Việt tự nhiên/viral
    - Sinh tiêu đề + caption SEO + hashtags
    """
    from google import genai
    from google.genai import types

    keys = _get_gemini_keys()
    if not keys:
        raise RuntimeError("Thiếu GEMINI_API_KEY để bóc tách và dịch kịch bản Reup.")

    ffmpeg_exe = get_ffmpeg_exe()
    audio_mp3 = os.path.join(work_dir, "extracted_16k.mp3")
    audio_wav = os.path.join(work_dir, "original_audio.wav")

    # Trích audio gốc dạng WAV (để mix nền) & MP3 16kHz nhẹ (gửi Gemini nghe)
    has_audio = False
    try:
        subprocess.run(
            [ffmpeg_exe, "-y", "-nostdin", "-i", video_path, "-vn", "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2", audio_wav],
            capture_output=True, check=True, timeout=60
        )
        subprocess.run(
            [ffmpeg_exe, "-y", "-nostdin", "-i", audio_wav, "-ac", "1", "-ar", "16000", "-b:a", "32k", audio_mp3],
            capture_output=True, check=True, timeout=60
        )
        has_audio = os.path.exists(audio_mp3) and os.path.getsize(audio_mp3) > 2000
    except Exception:
        has_audio = False

    import reup_tts_localizer
    meta_rules = reup_tts_localizer.build_reup_metadata_prompt_guidelines(translation_mode)
    prof_obj: Dict[str, Any] = {}
    try:
        import reup_translation_profiles
        prof_obj = reup_translation_profiles.get_profile(translation_mode)
        mode_desc = f"{prof_obj.get('label', translation_mode)}: {prof_obj.get('persona', '')}"
    except Exception:
        mode_desc = "Bản địa hóa tự nhiên tiếng Việt, ngắn gọn, cuốn hút."
    is_sparse_visual = bool(prof_obj.get("sparse_visual_mode"))
    if recent_history is None:
        recent_history = collect_recent_channel_openings(
            profile_slug=profile_slug,
            translation_mode=translation_mode,
            limit=8,
            exclude_job_id=exclude_job_id,
        )
    anti_repeat_block = format_recent_channel_anti_repeat_block(
        recent_history,
        sparse_visual_mode=is_sparse_visual,
    )

    extra_note = f"\nYêu cầu thêm từ người dùng: {custom_prompt.strip()}" if custom_prompt and custom_prompt.strip() else ""
    # Audio multimodal: prioritize gemini-3-flash-preview (~3s with MINIMAL thinking) ahead of slower 3.5/3.8 fallbacks (~47-69s)
    audio_models = [
        "gemini-3-flash-preview",
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash",
        "gemini-3.8-flash",
        "gemini-2.5-flash-lite",
        "gemini-2.5-flash",
    ]
    text_models = [
        "gemini-3.5-flash-lite",
        "gemini-3-flash-preview",
        "gemini-3.5-flash",
        "gemini-3.8-flash",
        "gemini-2.5-flash-lite",
        "gemini-2.5-flash",
    ]
    preferred_audio_model: Dict[str, Optional[str]] = {"model": None}

    def _emit_script_progress(pct: int, msg: str, log_line: str = "") -> None:
        default_tracker.update_progress(pct, msg)
        if progress_cb:
            try:
                progress_cb(pct, msg)
            except Exception:
                pass
        elif log_line and log_cb:
            try:
                log_cb(log_line)
            except Exception:
                pass

    def _coerce_gemini_payload(raw_txt: str) -> Dict:
        txt = (raw_txt or "").strip()
        if txt.startswith("```"):
            txt = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", txt).strip()
        data = json.loads(txt)
        if isinstance(data, list):
            if len(data) == 1 and isinstance(data[0], dict) and ("segments" in data[0] or "video_title" in data[0]):
                data = data[0]
            else:
                data = {"segments": data}
        if not isinstance(data, dict):
            raise ValueError(f"Expected JSON object from Gemini, got {type(data).__name__}")
        return data

    def _ordered_models_for(base_models: List[str], sticky_model: Optional[str]) -> List[str]:
        if sticky_model and sticky_model in base_models:
            return [sticky_model] + [m for m in base_models if m != sticky_model]
        return list(base_models)

    def _call_gemini_json(
        req_parts: List,
        context_label: str = "",
        *,
        has_audio_part: Optional[bool] = None,
    ) -> Dict:
        if has_audio_part is None:
            has_audio_part = any(
                getattr(getattr(p, "inline_data", None), "mime_type", "") == "audio/mp3"
                or str(getattr(p, "mime_type", "") or "").startswith("audio/")
                for p in (req_parts or [])
                if not isinstance(p, str)
            )
        base_models = audio_models if has_audio_part else text_models
        sticky = preferred_audio_model["model"] if has_audio_part else None
        active_models = _ordered_models_for(base_models, sticky)

        primary_err = None
        last_err = None
        clients: Dict[Tuple[str, int], Any] = {}
        rot_logs = 0
        for round_idx in range(2):
            saw_transient = False
            pairs = iter_gemini_candidates(keys, active_models, include_cooled_fallback=True)
            has_uncooled = any(not is_gemini_pair_cooled(k, m) for k, m in pairs)
            for key, m in pairs:
                default_tracker.check_cancelled()
                # Immediately skip keys whose model was quarantined (fails >= 2) or key blacklisted earlier in this loop.
                if should_skip_gemini_candidate(key, m, allow_cooled=not has_uncooled):
                    continue
                timeout_ms = _gemini_timeout_ms_for_request(m, has_audio_part=has_audio_part)
                cfg = _build_gemini_gen_config(m, fast_audio=has_audio_part)
                try:
                    ckey = (key, timeout_ms)
                    client = clients.get(ckey) or _make_gemini_client(key, timeout_ms=timeout_ms)
                    clients[ckey] = client
                    try:
                        res = client.models.generate_content(
                            model=m,
                            contents=req_parts,
                            config=cfg,
                        )
                    except Exception as cfg_exc:
                        low_cfg = str(cfg_exc or "").lower()
                        if "thinking_config" in cfg and (
                            isinstance(cfg_exc, TypeError)
                            or "thinking" in low_cfg
                            or "invalid_argument" in low_cfg
                        ):
                            res = client.models.generate_content(
                                model=m,
                                contents=req_parts,
                                config={"response_mime_type": "application/json"},
                            )
                        else:
                            raise
                    raw_txt = getattr(res, "text", None) or ""
                    parsed_payload = _coerce_gemini_payload(raw_txt)
                    mark_gemini_pair_success(key, m)
                    if has_audio_part:
                        preferred_audio_model["model"] = m
                    return parsed_payload
                except Exception as e:
                    err_s = str(e)
                    _retired, transient = mark_gemini_pair_error(key, m, e)
                    if transient:
                        saw_transient = True
                    if primary_err is None and m in ("gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3-flash-preview"):
                        primary_err = f"{m}: {err_s}"
                    last_err = f"{m}: {err_s}"
                    if rot_logs < 3 and log_cb:
                        rot_logs += 1
                        short_reason = err_s.splitlines()[0][:100]
                        ctx_prefix = f"[{context_label}] " if context_label else ""
                        try:
                            log_cb(f"🔄 [Gemini Switch] {ctx_prefix}Key ...{key[-4:]} / {m} lỗi ({short_reason}) → xoay sang key/model khác")
                        except Exception:
                            pass
                    continue
            if not saw_transient or round_idx == 1:
                break
            default_tracker.check_cancelled()
            time.sleep(2.5)
        raise RuntimeError(f"Gemini không thể phân tích/dịch video Reup: {primary_err or last_err}")

    def _fallback_whisper_plus_gemini_text(
        audio_path: str,
        dur_ms: int,
        need_meta: bool,
        context_label: str = "",
        *,
        chunk_position: str = "full",
        story_context: str = "",
        prev_context: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        """Local faster-whisper CPU ASR (~2s) + fast Gemini text-only JSON translation (~0.4s) fallback."""
        try:
            from faster_whisper import WhisperModel
        except Exception:
            return None
        try:
            wm = WhisperModel("base", device="cpu", compute_type="int8")
            raw_iter, _ = wm.transcribe(audio_path, vad_filter=True)
            asr_items = []
            for idx, seg in enumerate(raw_iter, 1):
                txt_orig = (getattr(seg, "text", "") or "").strip()
                if not txt_orig:
                    continue
                st = max(0, int(round(float(seg.start) * 1000)))
                en = min(dur_ms, max(st + 250, int(round(float(seg.end) * 1000))))
                asr_items.append({"id": idx, "start_ms": st, "end_ms": en, "original_text": txt_orig})
            if not asr_items:
                return None
            if log_cb:
                try:
                    log_cb(f"🛟 [Whisper Fallback] {context_label or 'Audio'} tách được {len(asr_items)} câu thoại local, đang dịch nhanh qua Gemini Text...")
                except Exception:
                    pass
            chunk_guide = reup_tts_localizer.build_genz_reup_prompt_guidelines(
                translation_mode,
                chunk_position=chunk_position,
                rotate_hook=(chunk_position in ("full", "opening")),
                recent_history_block=anti_repeat_block if chunk_position in ("full", "opening") else "",
            )
            meta_line = (
                f"4. {meta_rules} Kèm 'story_context' (1-2 câu tóm tắt bối cảnh/nhân vật/xưng hô).\n"
                if need_meta
                else "4. Đặt 'video_title', 'video_caption', 'hashtags' là chuỗi rỗng \"\".\n"
            )
            fb_ctx = ""
            if story_context:
                fb_ctx += f"\nBối cảnh chung toàn video: {story_context}"
            if prev_context:
                fb_ctx += "\nCác câu ngay trước đó:\n- " + "\n- ".join(prev_context[-4:])
            speaker_instr = (
                "Kèm thêm 'speaker' (tên nhân vật/người nói) và 'voice_role' (chọn 1 trong: narrator, male_main, male_cocky, female_main, female_warm, cute_child, villain) cho từng câu.\n"
                if multi_voice_enabled
                else ""
            )
            speaker_schema = ', "speaker": "Hắc Tử", "voice_role": "male_main"' if multi_voice_enabled else ""
            txt_prompt = (
                f"Bạn là biên tập viên Reup Video chuyên nghiệp. Chế độ dịch/viết lại: {mode_desc}{extra_note}{fb_ctx}\n\n"
                f"{chunk_guide}\n\n"
                "Dưới đây là danh sách lời thoại đã tách mốc thời gian từ audio gốc (JSON). Hãy giữ nguyên id, start_ms, end_ms, original_text và dịch/bản địa hóa 'vi_text' sang tiếng Việt tự nhiên, đúng ngữ cảnh câu gốc, ngắn gọn (tỉ lệ ~2.5-3 từ/giây khớp thời lượng để TTS đọc không bị trễ sang cảnh sau).\n"
                f"{speaker_instr}"
                f"{meta_line}"
                f"Input ASR JSON:\n{json.dumps(asr_items, ensure_ascii=False)}\n\n"
                f'Trả về JSON chuẩn: {{"video_title": "...", "video_caption": "...", "hashtags": "...", "story_context": "...", "segments": [{{"id": 1, "start_ms": 0, "end_ms": 2000, "original_text": "...", "vi_text": "..."{speaker_schema}}}]}}'
            )
            return _call_gemini_json([txt_prompt], context_label=f"Text {context_label}".strip(), has_audio_part=False)
        except Exception:
            return None

    def _sanitize_segments(raw_segs: List, max_ms: int, offset_ms: int = 0) -> List[Dict]:
        cleaned: List[Dict] = []
        upper_ms = max(1000, int(max_ms))
        for item in raw_segs or []:
            if not isinstance(item, dict):
                continue
            vi_txt = reup_tts_localizer.localize_text_for_reup_tts(
                str(item.get("vi_text") or "").strip(),
                translation_mode=translation_mode,
            )
            if not vi_txt:
                continue
            try:
                st = int(float(item.get("start_ms") or 0))
            except (TypeError, ValueError):
                st = 0
            try:
                en = int(float(item.get("end_ms") or (st + 2500)))
            except (TypeError, ValueError):
                en = st + 2500
            st = max(0, min(st, max(0, upper_ms - 300)))
            en = max(st + 250, min(en, upper_ms))
            seg_item: Dict[str, Any] = {
                "start_ms": offset_ms + st,
                "end_ms": offset_ms + en,
                "original_text": str(item.get("original_text") or "").strip(),
                "vi_text": vi_txt,
            }
            sp = str(item.get("speaker") or "").strip()
            vr = str(item.get("voice_role") or "").strip().lower()
            if sp:
                seg_item["speaker"] = sp
            if vr in DEFAULT_VOICE_ROLE_MAP:
                seg_item["voice_role"] = vr
            elif sp and multi_voice_enabled:
                seg_item["voice_role"] = infer_voice_role(sp, "")
            if str(item.get("voice") or "").strip():
                seg_item["voice"] = str(item["voice"]).strip()
            cleaned.append(seg_item)
        return cleaned

    audio_dur_sec = float(duration_sec or 0.0)
    wav_seg = None
    if has_audio and os.path.exists(audio_wav):
        try:
            wav_seg = AudioSegment.from_wav(audio_wav)
            if len(wav_seg) > 0:
                audio_dur_sec = len(wav_seg) / 1000.0
        except Exception:
            wav_seg = None

    speaker_prompt_rule = (
        "4. PHÂN VAI ĐA GIỌNG ĐỌC (BẮT BUỘC): Tách riêng từng lượt nói của mỗi nhân vật thành câu riêng (không gộp 2 nhân vật vào 1 câu). "
        "Dựa vào âm sắc audio gốc + ảnh khung hình đính kèm (nếu có) + bảng nhân vật trong hướng dẫn để điền 'speaker' (tên nhân vật/người nói) và 'voice_role' "
        "(chọn ĐÚNG 1 trong: narrator, male_main, male_cocky, female_main, female_warm, cute_child, villain).\n"
        if multi_voice_enabled
        else ""
    )
    speaker_json_sample = ', "speaker": "Hắc Tử", "voice_role": "male_main"' if multi_voice_enabled else ""
    pacing_rule = (
        "ĐỘ DÀI KHỚP HÌNH & KHỚP GIỌNG ĐỌC: nhắm khoảng 2.5-3 từ tiếng Việt cho mỗi giây của (end_ms - start_ms) "
        "(câu nói nhanh 1-1.5s chỉ viết 3-6 từ cực gọn; câu 3s viết 8-11 từ) để TTS đọc vừa khít không trễ sang cảnh sau."
    )

    CHUNK_SEC = 45.0
    if has_audio and audio_dur_sec > 50.0:
        chunks_dir = os.path.join(work_dir, "audio_chunks")
        os.makedirs(chunks_dir, exist_ok=True)
        total_dur_ms = int(round(audio_dur_sec * 1000))
        num_chunks = max(1, math.ceil(audio_dur_sec / CHUNK_SEC))
        merged_segments: List[Dict] = []
        meta_title = ""
        meta_caption = ""
        meta_hashtags = ""
        meta_bgm_mood: List[str] = []
        meta_bgm_reason = ""
        story_context = ""
        prev_tail: List[str] = []

        for c_idx in range(num_chunks):
            default_tracker.check_cancelled()
            ch_start_s = c_idx * CHUNK_SEC
            ch_dur_s = min(CHUNK_SEC, max(0.5, audio_dur_sec - ch_start_s))
            ch_dur_ms = int(round(ch_dur_s * 1000))
            ch_offset_ms = int(round(ch_start_s * 1000))
            ch_mp3 = os.path.join(chunks_dir, f"chunk_{c_idx:03d}.mp3")

            subprocess.run(
                [
                    ffmpeg_exe, "-y", "-nostdin",
                    "-ss", f"{ch_start_s:.3f}",
                    "-t", f"{ch_dur_s:.3f}",
                    "-i", audio_wav if os.path.exists(audio_wav) else audio_mp3,
                    "-ac", "1", "-ar", "16000", "-b:a", "32k", ch_mp3,
                ],
                capture_output=True, check=True, timeout=45,
            )
            if not os.path.exists(ch_mp3) or os.path.getsize(ch_mp3) < 800:
                continue

            # Bỏ qua chunk im lặng hoàn toàn
            is_silent = False
            try:
                if wav_seg is not None:
                    seg_slice = wav_seg[ch_offset_ms:min(total_dur_ms, ch_offset_ms + ch_dur_ms)]
                    if len(seg_slice) > 0 and seg_slice.dBFS < -55.0:
                        is_silent = True
            except Exception:
                pass
            if is_silent:
                continue

            pct = 28 + int(((c_idx + 1) / num_chunks) * 17)
            _emit_script_progress(
                pct,
                f"Gemini AI đang bóc thoại & dịch phần {c_idx + 1}/{num_chunks}...",
                f"🧠 [AI Script] Đang xử lý phần {c_idx + 1}/{num_chunks} ({ch_dur_s:.0f}s audio)...",
            )

            chunk_pos = "opening" if c_idx == 0 else ("closing" if c_idx == num_chunks - 1 else "middle")
            ch_guide = reup_tts_localizer.build_genz_reup_prompt_guidelines(
                translation_mode,
                chunk_position=chunk_pos,
                rotate_hook=(c_idx == 0),
                recent_history_block=anti_repeat_block if c_idx == 0 else "",
            )

            ctx_hint = ""
            if story_context:
                ctx_hint += f"\nBối cảnh chung toàn video (giữ đồng nhất chủ đề/game, nhân vật & xưng hô): {story_context}"
            if prev_tail:
                ctx_hint += "\nNgữ cảnh 4 câu ngay trước đó (nối tiếp liền mạch, không lặp lại hook/cụm sáo rỗng):\n- " + "\n- ".join(prev_tail[-4:])

            sheet_bytes = _extract_chunk_contact_sheet(
                ffmpeg_exe,
                video_path,
                ch_start_s,
                ch_dur_s,
                os.path.join(chunks_dir, f"grid_{c_idx:03d}.jpg"),
            )
            visual_note = (
                "\nQuan sát thêm ảnh lưới khung hình 2x2 đính kèm để nắm chính xác bối cảnh trên màn hình "
                "(ví dụ: đang thi trắc nghiệm đáp án A/B/C/D hay đang bấm phím QTE W/A/S/D/E...), tuyệt đối không suy diễn sai ngữ cảnh."
                if sheet_bytes
                else ""
            )

            need_meta = (c_idx == 0)
            meta_step = "5." if multi_voice_enabled else "4."
            bgm_rule = (
                " Kèm 'story_context' (1-2 câu tiếng Việt tóm tắt bối cảnh/trò chơi/tình huống thật và xưng hô thống nhất), "
                "'bgm_mood' (mảng 1-2 tag trong: funny, upbeat, edm, tension, horror, epic, lofi, curious, gentle, sad, phonk — LƯU Ý: 'edm' và 'phonk' CHỈ dùng cho Game/Esport/Drift; video Nấu ăn/Gia đình/Đời sống/Mẹo vặt/Review đồ/Ảo thuật TUYỆT ĐỐI KHÔNG chọn 'edm' hay 'phonk') và 'bgm_reason' (lý do ngắn tiếng Việt) hợp concept nội dung."
                if need_meta
                else ""
            )
            meta_instr = (
                f"{meta_step} {meta_rules}{bgm_rule}\n"
                if need_meta
                else f"{meta_step} Đặt 'video_title', 'video_caption', 'hashtags' là chuỗi rỗng \"\".\n"
            )
            story_schema = '"story_context": "...", "bgm_mood": ["funny", "tension"], "bgm_reason": "...", ' if need_meta else ""
            ch_prompt = (
                f"Bạn là biên tập viên Reup Video chuyên nghiệp. Đây là PHẦN {c_idx + 1}/{num_chunks} ({chunk_pos}) của video, độ dài ĐÚNG {ch_dur_s:.1f} giây (0ms đến {ch_dur_ms}ms).\n"
                f"Chế độ dịch/viết lại: {mode_desc}{extra_note}{ctx_hint}{visual_note}\n\n"
                f"{ch_guide}\n\n"
                "NHIỆM VỤ BẮT BUỘC:\n"
                "1. Nghe KỸ TỪNG GIÂY đoạn audio đính kèm và bóc tách + dịch ĐẦY ĐỦ 100% MỌI LỜI THOẠI sang tiếng Việt đúng Ngữ cảnh & Tone đã chọn. TUYỆT ĐỐI KHÔNG ĐƯỢC tóm tắt, bỏ sót hoặc bịa câu ngoài nội dung gốc.\n"
                f"2. Mọi start_ms và end_ms PHẢI là thời gian CỤC BỘ trong đoạn {ch_dur_s:.1f} giây này (0 <= start_ms < end_ms <= {ch_dur_ms}), bám sát thời điểm người nói cất lời. Không được vượt quá {ch_dur_ms}.\n"
                f"3. Với mỗi câu thoại, điền 'original_text' (nguyên văn tiếng gốc) và 'vi_text'. {pacing_rule}\n"
                f"{speaker_prompt_rule}"
                f"{meta_instr}"
                "Trả về JSON chuẩn:\n"
                f'{{"video_title": "...", "video_caption": "...", "hashtags": "...", {story_schema}"segments": [{{"id": 1, "start_ms": 0, "end_ms": 2800, "original_text": "...", "vi_text": "..."{speaker_json_sample}}}]}}'
            )
            with open(ch_mp3, "rb") as f:
                ch_bytes = f.read()

            req_parts_ch: List[Any] = [ch_prompt, types.Part.from_bytes(data=ch_bytes, mime_type="audio/mp3")]
            if sheet_bytes:
                req_parts_ch.append(types.Part.from_bytes(data=sheet_bytes, mime_type="image/jpeg"))

            try:
                parsed_ch = _call_gemini_json(
                    req_parts_ch,
                    context_label=f"Phần {c_idx + 1}/{num_chunks}",
                    has_audio_part=True,
                )
            except Exception:
                fb_ch = _fallback_whisper_plus_gemini_text(
                    ch_mp3,
                    ch_dur_ms,
                    need_meta=need_meta,
                    context_label=f"Phần {c_idx + 1}/{num_chunks}",
                    chunk_position=chunk_pos,
                    story_context=story_context,
                    prev_context=prev_tail,
                )
                if fb_ch is None:
                    raise
                parsed_ch = fb_ch
            if need_meta:
                meta_title = str(parsed_ch.get("video_title") or "").strip()
                meta_caption = str(parsed_ch.get("video_caption") or "").strip()
                meta_hashtags = str(parsed_ch.get("hashtags") or "").strip()
                story_context = str(parsed_ch.get("story_context") or "").strip()
                raw_bm = parsed_ch.get("bgm_mood")
                if isinstance(raw_bm, list):
                    meta_bgm_mood = [str(x).strip() for x in raw_bm if str(x).strip()]
                elif isinstance(raw_bm, str) and raw_bm.strip():
                    meta_bgm_mood = [x.strip() for x in raw_bm.split(",") if x.strip()]
                meta_bgm_reason = str(parsed_ch.get("bgm_reason") or "").strip()

            ch_segs = _sanitize_segments(parsed_ch.get("segments") or [], ch_dur_ms, offset_ms=ch_offset_ms)
            if not ch_segs:
                # Thử lại 1 lần nếu Gemini bỏ trống chunk có âm thanh
                try:
                    parsed_retry = _call_gemini_json(
                        req_parts_ch,
                        context_label=f"Retry Phần {c_idx + 1}/{num_chunks}",
                        has_audio_part=True,
                    )
                    ch_segs = _sanitize_segments(parsed_retry.get("segments") or [], ch_dur_ms, offset_ms=ch_offset_ms)
                except Exception:
                    ch_segs = []

            ch_segs = _strip_mid_video_hallucinations(
                ch_segs,
                is_opening=(c_idx == 0),
                is_closing=(c_idx == num_chunks - 1),
            )

            for seg in ch_segs:
                merged_segments.append(seg)
                sp_prefix = f"[{seg['speaker']}] " if seg.get("speaker") else ""
                orig_short = str(seg.get("original_text") or "").strip()[:80]
                if orig_short:
                    prev_tail.append(f"{sp_prefix}{orig_short} -> {seg['vi_text']}")
                else:
                    prev_tail.append(f"{sp_prefix}{seg['vi_text']}")
            if not story_context and ch_segs:
                sample_ctx = "; ".join(str(s.get("vi_text") or "") for s in ch_segs[:3])[:180]
                if sample_ctx:
                    story_context = sample_ctx

        if merged_segments:
            merged_segments.sort(key=lambda s: (s["start_ms"], s["end_ms"]))
            if align_to_audio_onsets and not is_sparse_visual and wav_seg is not None:
                merged_segments = _align_segments_to_speech_onsets(merged_segments, wav_seg, total_dur_ms)
            for i_s, seg in enumerate(merged_segments, 1):
                seg["id"] = i_s
                seg["end_ms"] = min(total_dur_ms, max(seg["start_ms"] + 250, seg["end_ms"]))
            merged_segments, meta_title, meta_caption, _ = _repair_repetitive_opening_if_needed(
                segments=merged_segments,
                video_title=meta_title,
                video_caption=meta_caption,
                history=recent_history,
                translation_mode=translation_mode,
                prof_obj=prof_obj,
                call_json_fn=lambda r_parts, r_ctx, r_audio: _call_gemini_json(
                    r_parts, context_label=r_ctx, has_audio_part=r_audio
                ),
                log_cb=log_cb,
            )
            return {
                "video_title": meta_title,
                "video_caption": meta_caption,
                "hashtags": meta_hashtags,
                "story_context": story_context,
                "bgm_mood": meta_bgm_mood,
                "bgm_reason": meta_bgm_reason,
                "segments": merged_segments,
                "original_audio_wav": audio_wav if os.path.exists(audio_wav) else "",
            }

    dur_hint = f"{audio_dur_sec:.1f} giây" if audio_dur_sec > 0 else "tự xác định theo nội dung"
    max_total_ms = int(round(audio_dur_sec * 1000)) if audio_dur_sec > 0 else 600000

    genz_guide = reup_tts_localizer.build_genz_reup_prompt_guidelines(
        translation_mode,
        chunk_position="full",
        rotate_hook=True,
        recent_history_block=anti_repeat_block,
    )
    meta_step_full = "5." if multi_voice_enabled else "4."
    full_sheet_bytes = (
        _extract_chunk_contact_sheet(
            ffmpeg_exe,
            video_path,
            0.0,
            max(2.0, audio_dur_sec),
            os.path.join(work_dir, "vision_grid_full.jpg"),
        )
        if (has_audio and not is_sparse_visual)
        else None
    )
    full_visual_note = (
        "\nQuan sát thêm ảnh lưới khung hình 2x2 đính kèm để nắm chính xác bối cảnh thật trên màn hình, không suy diễn sai ngữ cảnh."
        if full_sheet_bytes
        else (
            "\nQuan sát KỸ 6 ảnh khung hình đính kèm theo trình tự thời gian để bắt đúng thao tác tay, biến hóa & khoảnh khắc reveal."
            if is_sparse_visual
            else ""
        )
    )
    task_1_instruction = (
        "1. CHẾ ĐỘ VIDEO VISUAL-ONLY / DẪN CHUYỆN TỐI GIẢN (BẮT BUỘC): Hình ảnh là nhân vật chính. Tổng toàn bộ video CHỈ ĐƯỢC TẠO 2–4 câu dẫn chuyện tiếng Việt cực ngắn (3–9 từ/câu): "
        "(a) 0–3s đầu: 1 câu Hook thách đố đúng mẫu xoay vòng ở trên; "
        "(b) Giữa video: giữ im lặng là chính cho khán giả tự nhìn, tối đa 1–2 câu đệm/cảm thán cực ngắn ('Rồi nè...', 'Thấy chưa?', 'Ủa?') đúng nhịp tay, TUYỆT ĐỐI KHÔNG nói đè lên khoảnh khắc biến hóa/reveal và TUYỆT ĐỐI KHÔNG giải thích bí mật hay mánh ảo thuật; "
        "(c) Cuối video: 1 câu CTA ngắn thách đoán hoặc rủ tua lại xem. Nếu bản gốc có giọng giải thích cách làm thì KHÔNG dịch phần giải thích đó, giữ đúng góc nhìn khán giả đang tò mò.\n"
        if is_sparse_visual
        else "1. Nghe toàn bộ lời thoại (hoặc quan sát các khung hình nếu không có thoại) trong file đính kèm và viết lại ĐẦY ĐỦ 100% MỌI CÂU THOẠI đúng Ngữ cảnh & Tone đã chọn. TUYỆT ĐỐI KHÔNG bỏ sót hoặc chỉ tóm tắt vài đoạn.\n"
    )
    prompt = (
        f"Bạn là biên tập viên Reup Video chuyên nghiệp. Tổng thời lượng video: {dur_hint} (0ms đến {max_total_ms}ms).\n"
        f"Chế độ dịch/viết lại: {mode_desc}{extra_note}{full_visual_note}\n\n"
        f"{genz_guide}\n\n"
        "NHIỆM VỤ BẮT BUỘC:\n"
        f"{task_1_instruction}"
        f"2. Mọi start_ms và end_ms PHẢI nằm trong khoảng [0, {max_total_ms}] khớp đúng thời điểm người nói cất lời (hoặc nhịp hình nếu ít thoại).\n"
        f"3. Với mỗi đoạn, điền 'original_text' (ngôn ngữ gốc hoặc mô tả cảnh ngắn) và 'vi_text'. {pacing_rule}\n"
        f"{speaker_prompt_rule}"
        f"{meta_step_full} {meta_rules} Kèm 'bgm_mood' (mảng 1-2 tag trong: funny, upbeat, edm, tension, horror, epic, lofi, curious, gentle, sad, phonk — LƯU Ý: 'edm' và 'phonk' CHỈ dùng cho Game/Esport/Drift; video Nấu ăn/Gia đình/Đời sống/Mẹo vặt/Review đồ/Ảo thuật TUYỆT ĐỐI KHÔNG chọn 'edm' hay 'phonk') và 'bgm_reason' (lý do ngắn tiếng Việt) hợp concept nội dung.\n"
        "Trả về JSON chuẩn theo cấu trúc:\n"
        f'{{"video_title": "...", "video_caption": "...", "hashtags": "...", "bgm_mood": ["funny", "tension"], "bgm_reason": "...", "segments": [{{"id": 1, "start_ms": 0, "end_ms": 3200, "original_text": "...", "vi_text": "..."{speaker_json_sample}}}]}}'
    )

    parts: List[Any] = [prompt]
    if has_audio:
        with open(audio_mp3, "rb") as f:
            parts.append(types.Part.from_bytes(data=f.read(), mime_type="audio/mp3"))
        if full_sheet_bytes:
            parts.append(types.Part.from_bytes(data=full_sheet_bytes, mime_type="image/jpeg"))
    if (not has_audio) or is_sparse_visual:
        # Trích 6 frame đại diện khi video câm hoặc video visual-only (ảo thuật/thị giác) để bắt chuẩn từng nhịp
        frames_dir = os.path.join(work_dir, "vision_frames")
        os.makedirs(frames_dir, exist_ok=True)
        fps_expr = f"6/{max(audio_dur_sec or duration_sec, 6.0):.2f}"
        subprocess.run(
            [ffmpeg_exe, "-y", "-nostdin", "-i", video_path, "-vf", f"fps={fps_expr},scale=960:-2", "-frames:v", "6", "-q:v", "4", os.path.join(frames_dir, "f_%02d.jpg")],
            capture_output=True, timeout=90
        )
        for fn in sorted(os.listdir(frames_dir)):
            fp = os.path.join(frames_dir, fn)
            with open(fp, "rb") as f:
                parts.append(types.Part.from_bytes(data=f.read(), mime_type="image/jpeg"))

    try:
        parsed = _call_gemini_json(parts, has_audio_part=has_audio)
    except Exception:
        if has_audio and os.path.exists(audio_mp3):
            fb_full = _fallback_whisper_plus_gemini_text(audio_mp3, max_total_ms, need_meta=True)
            if fb_full is None:
                raise
            parsed = fb_full
        else:
            raise
    raw_segs = parsed.get("segments") or []
    sanitized = _sanitize_segments(raw_segs, max_total_ms, offset_ms=0)
    if sanitized:
        if align_to_audio_onsets and not is_sparse_visual and wav_seg is not None:
            sanitized = _align_segments_to_speech_onsets(sanitized, wav_seg, max_total_ms)
        if is_sparse_visual and max_total_ms >= 8000 and len(sanitized) == 1:
            cta_start = max(int(sanitized[0]["end_ms"]) + 1500, max_total_ms - 2800)
            cta_end = max_total_ms - 250
            if cta_end - cta_start >= 1400:
                sanitized.append({
                    "id": 2,
                    "start_ms": int(cta_start),
                    "end_ms": int(cta_end),
                    "original_text": "",
                    "vi_text": "Tua lại xem lần hai coi bạn thấy chỗ giấu không nha!",
                    "speaker": str(sanitized[0].get("speaker") or "S1"),
                    "gender": str(sanitized[0].get("gender") or "female"),
                })
        for i_s, seg in enumerate(sanitized, 1):
            seg["id"] = i_s
        sanitized, repaired_title, repaired_cap, _ = _repair_repetitive_opening_if_needed(
            segments=sanitized,
            video_title=str(parsed.get("video_title") or "").strip(),
            video_caption=str(parsed.get("video_caption") or "").strip(),
            history=recent_history,
            translation_mode=translation_mode,
            prof_obj=prof_obj,
            call_json_fn=lambda r_parts, r_ctx, r_audio: _call_gemini_json(
                r_parts, context_label=r_ctx, has_audio_part=r_audio
            ),
            log_cb=log_cb,
        )
        parsed["segments"] = sanitized
        if repaired_title:
            parsed["video_title"] = repaired_title
        if repaired_cap:
            parsed["video_caption"] = repaired_cap
        parsed["original_audio_wav"] = audio_wav if has_audio and os.path.exists(audio_wav) else ""
        return parsed
    raise RuntimeError("Gemini trả về danh sách phân đoạn thoại trống.")


def regenerate_reup_metadata(
    segments: List[Dict],
    translation_mode: str = "genz_viet",
    original_title: str = "",
    custom_prompt: str = "",
    profile_slug: str = "",
    exclude_job_id: str = "",
    recent_history: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    """Generate tone-matched SEO Title, Caption & Hashtags from dialogue segments (Gemini + local fallback)."""
    import reup_tts_localizer
    import reup_translation_profiles

    prof = reup_translation_profiles.get_profile(translation_mode)
    meta_rules = reup_tts_localizer.build_reup_metadata_prompt_guidelines(translation_mode)
    if recent_history is None and (profile_slug or translation_mode):
        recent_history = collect_recent_channel_openings(
            profile_slug=profile_slug,
            translation_mode=translation_mode,
            limit=8,
            exclude_job_id=exclude_job_id,
        )
    anti_repeat_meta = format_recent_channel_anti_repeat_block(
        recent_history,
        sparse_visual_mode=bool(prof.get("sparse_visual_mode")),
    )
    lines = [str(s.get("vi_text") or "").strip() for s in (segments or []) if str(s.get("vi_text") or "").strip()]
    snippet = "\n".join(f"- {l}" for l in lines[:18])
    extra = f"\nYêu cầu thêm: {custom_prompt.strip()}" if custom_prompt and custom_prompt.strip() else ""
    extra_hist = f"\n{anti_repeat_meta}" if anti_repeat_meta else ""

    keys = _get_gemini_keys()
    if keys and (snippet or original_title):
        from google import genai
        prompt = (
            f"Bạn là chuyên gia sáng tạo tiêu đề & SEO TikTok/Reels/Shorts theo phong cách {prof.get('label', translation_mode)}.\n"
            f"{meta_rules}{extra}{extra_hist}\n\n"
            f"Tiêu đề nguồn tham khảo: {original_title or '(không có)'}\n"
            f"Lời thoại video:\n{snippet or '(video không lời)'}\n\n"
            'Trả về JSON chuẩn: {"video_title": "...", "video_caption": "...", "hashtags": "..."}'
        )
        models = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.8-flash", "gemini-2.5-flash"]
        clients: Dict[str, Any] = {}
        for key, m in iter_gemini_candidates(keys, models):
            if should_skip_gemini_candidate(key, m):
                continue
            try:
                client = clients.get(key) or _make_gemini_client(key, timeout_ms=30000)
                clients[key] = client
                res = client.models.generate_content(
                    model=m,
                    contents=[prompt],
                    config={"response_mime_type": "application/json"},
                )
                txt = (getattr(res, "text", None) or "").strip()
                if txt.startswith("```"):
                    txt = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", txt).strip()
                data = json.loads(txt)
                if isinstance(data, list) and data and isinstance(data[0], dict):
                    data = data[0]
                if isinstance(data, dict) and data.get("video_title"):
                    mark_gemini_pair_success(key, m)
                    return {
                        "video_title": str(data.get("video_title") or "").strip(),
                        "video_caption": str(data.get("video_caption") or "").strip(),
                        "hashtags": str(data.get("hashtags") or "").strip(),
                    }
            except Exception as e:
                mark_gemini_pair_error(key, m, e)
                continue

    # Clean deterministic fallback when Gemini keys unavailable or offline
    first_line = (lines[0] if lines else str(original_title or "Pha xử lý cực cháy không thể bỏ lỡ")).strip()
    words = [w for w in re.split(r"\s+", re.sub(r"[^\w\sÀ-ỹ]", " ", first_line)) if w]
    short_hook = " ".join(words[:9]).upper() or "PHA XỬ LÝ GÂY BÃO MẠNG"
    mode_norm = reup_translation_profiles.normalize_mode_key(translation_mode)
    default_tags_by_tone = {
        "genz_viet": "#genz #xuhuong #hottrend #shorts #viral #cuon",
        "cooking_home": "#nauan #congthuc #vaobep #comnha #xuhuong",
        "cleaning_makeover": "#dondep #caitaonhacua #cleanwithme #nghiensach #xuhuong",
        "science_explainer": "#khoahoc #nguyenly #giaithich #kienthuc #xuhuong",
        "pet_drama": "#chomeo #phimai #drama #thucung #xuhuong",
        "life_hacks": "#meovat #lifehack #meohay #giadinh #xuhuong",
        "gaming_comedy": "#game #gamehai #gamethu #shorts #xuhuong",
        "review_phim": "#reviewphim #tomtatphim #phimhay #shorts #xuhuong",
        "viral": "#viral #xuhuong #shorts #plottwist #trending",
        "funny": "#haihuoc #giaitri #funny #cakhia #shorts",
        "dramatic": "#khampha #suthat #kichtinh #shorts #xuhuong",
        "natural": "#chiaSe #cuocsong #xuhuong #shorts #video",
    }
    cap_prefix = {
        "genz_viet": "Tới đoạn này là xỉu ngang luôn mấy bà ơi 😭 ",
        "cooking_home": "Cả nhà lưu ngay công thức này để cuối tuần làm thử nha: ",
        "cleaning_makeover": "Đoạn cuối sạch bong đã con mắt luôn mấy bà ơi: ",
        "science_explainer": "Không phải phép màu đâu, đây mới là nguyên lý thật: ",
        "pet_drama": "Diễn biến căng đét hôm nay: ",
        "life_hacks": "Sống nửa đời mới biết mẹo hay này: ",
        "gaming_comedy": "Pha này cười xỉu thật sự anh em ơi: ",
        "review_phim": "Diễn biến bất ngờ khiến ai xem cũng thót tim: ",
        "viral": "Đoạn kết quay xe không ai ngờ tới: ",
        "funny": "Xem tới cuối mới thấy hết cứu nổi pha này 😂 ",
        "dramatic": "Khoảnh khắc quyết định không thể rời mắt: ",
        "natural": "",
    }.get(mode_norm, "")
    profile_tags = str(prof.get("default_hashtags") or "").strip()
    return {
        "video_title": short_hook,
        "video_caption": f"{cap_prefix}{first_line}".strip(),
        "hashtags": profile_tags or default_tags_by_tone.get(mode_norm, "#xuhuong #shorts #viral"),
    }


def _load_audio_via_ffmpeg(audio_path: str, tmp_wav_path: str = "") -> AudioSegment:
    """Đọc mọi định dạng audio bằng ffmpeg -> WAV rồi load qua AudioSegment.from_wav (không cần ffprobe)."""
    if audio_path.lower().endswith(".wav"):
        return AudioSegment.from_wav(audio_path)
    ffmpeg_exe = get_ffmpeg_exe()
    wav_tmp = tmp_wav_path or (os.path.splitext(audio_path)[0] + "_pcm.wav")
    subprocess.run(
        [ffmpeg_exe, "-y", "-nostdin", "-i", audio_path, "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2", wav_tmp],
        capture_output=True,
        check=True,
        timeout=60,
    )
    return AudioSegment.from_wav(wav_tmp)


def _fit_audio_to_duration(ffmpeg_exe: str, wav_path: str, ratio: float) -> bool:
    """Speed up WAV audio via FFmpeg atempo so TTS fits within the original segment slot."""
    if ratio <= 1.03 or not os.path.exists(wav_path):
        return False
    r = max(1.0, min(float(ratio), 2.0))
    tmp_out = f"{wav_path}.fit.wav"
    cmd = [ffmpeg_exe, "-y", "-nostdin", "-i", wav_path, "-af", f"atempo={r:.3f}", tmp_out]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode == 0 and os.path.exists(tmp_out) and os.path.getsize(tmp_out) > 400:
        os.replace(tmp_out, wav_path)
        return True
    elif os.path.exists(tmp_out):
        try:
            os.remove(tmp_out)
        except OSError:
            pass
    return False


def _trim_tts_silence(ffmpeg_exe: str, wav_path: str) -> bool:
    """Trim leading and trailing silence from synthesized TTS WAV so timing aligns crisply."""
    if not os.path.exists(wav_path):
        return False
    tmp_trim = f"{wav_path}.trim.wav"
    cmd = [
        ffmpeg_exe, "-y", "-nostdin", "-i", wav_path,
        "-af", "silenceremove=start_periods=1:start_threshold=-42dB:stop_periods=-1:stop_threshold=-42dB:stop_duration=0.08",
        tmp_trim,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    if res.returncode == 0 and os.path.exists(tmp_trim) and os.path.getsize(tmp_trim) > 4000:
        try:
            trimmed = AudioSegment.from_wav(tmp_trim)
            if len(trimmed) >= 200:
                os.replace(tmp_trim, wav_path)
                return True
        except Exception:
            pass
    if os.path.exists(tmp_trim):
        try:
            os.remove(tmp_trim)
        except OSError:
            pass
    return False


def compute_tts_segment_cache_key(
    spoken_text: str,
    voice: str,
    rate: str = "+15%",
) -> str:
    """Return a stable fingerprint for raw synthesized TTS audio before trimming/fitting."""
    payload = json.dumps(
        {
            "text": str(spoken_text or ""),
            "voice": str(voice or ""),
            "rate": str(rate or ""),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _load_tts_cache_manifest(manifest_path: str) -> Dict[str, Dict[str, Any]]:
    if not manifest_path or not os.path.isfile(manifest_path):
        return {}
    try:
        with open(manifest_path, "r", encoding="utf-8") as mf:
            data = json.load(mf)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_tts_cache_manifest(manifest_path: str, data: Dict[str, Dict[str, Any]]) -> None:
    if not manifest_path:
        return
    try:
        tmp = f"{manifest_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as mf:
            json.dump(data, mf, ensure_ascii=False, indent=2)
        os.replace(tmp, manifest_path)
    except Exception:
        pass


def synthesize_reup_tts(
    segments: List[Dict],
    work_dir: str,
    voice: str = "capcut:BV075_streaming",
    rate: str = "+15%",
    auto_fit_speed: bool = True,
    max_fit_speed: float = 1.35,
    on_segment_done: Optional[Callable[[int, int, int, str, float], None]] = None,
    on_log: Optional[Callable[[str], None]] = None,
    translation_mode: str = "genz_viet",
    multi_voice_enabled: bool = False,
    voice_role_map: Optional[Dict[str, str]] = None,
    video_duration_ms: int = 0,
) -> List[Dict]:
    """Tổng hợp giọng đọc (hỗ trợ đa vai TTS theo nhân vật + chống trễ nhịp + cache từng câu) cho từng phân đoạn Reup."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import reup_tts_localizer

    tts_mod = __import__("03_tts")
    tts_dir = os.path.join(work_dir, "tts_segments")
    os.makedirs(tts_dir, exist_ok=True)
    manifest_path = os.path.join(tts_dir, "tts_cache_manifest.json")
    manifest = _load_tts_cache_manifest(manifest_path)
    manifest_lock = threading.Lock()
    ffmpeg_exe = get_ffmpeg_exe()

    valid_items: List[Tuple[int, Dict, str, str, str, str, str, str]] = []
    for idx, seg in enumerate(segments, 1):
        raw_text = (seg.get("vi_text") or "").strip()
        text = reup_tts_localizer.localize_text_for_reup_tts(raw_text, translation_mode=translation_mode)
        if not text:
            continue
        seg_voice = resolve_segment_voice(
            seg,
            default_voice=voice,
            multi_voice_enabled=multi_voice_enabled,
            voice_role_map=voice_role_map,
        )
        spoken_text = reup_tts_localizer.prepare_text_for_tts_engine(
            text,
            voice=seg_voice,
            translation_mode=translation_mode,
        )
        cache_hash = compute_tts_segment_cache_key(spoken_text, seg_voice, rate)
        mp3_out = os.path.join(tts_dir, f"seg_{idx:03d}.mp3")
        wav_out = os.path.join(tts_dir, f"seg_{idx:03d}.wav")
        valid_items.append((idx, seg, text, spoken_text, cache_hash, mp3_out, wav_out, seg_voice))

    if not valid_items:
        return []

    cached_items: List[Tuple[int, Dict, str, str, str, str, str, str]] = []
    synth_items: List[Tuple[int, Dict, str, str, str, str, str, str]] = []
    for it in valid_items:
        idx, _seg, _text, _spoken, cache_hash, mp3_out, _wav, _sv = it
        seg_key = f"seg_{idx:03d}"
        entry = manifest.get(seg_key)
        if (
            isinstance(entry, dict)
            and entry.get("hash") == cache_hash
            and os.path.isfile(mp3_out)
            and os.path.getsize(mp3_out) >= 200
        ):
            cached_items.append(it)
        else:
            synth_items.append(it)

    use_parallel = all(not str(it[7] or "").strip().lower().startswith("vieneu:") for it in synth_items)

    def _synth_one(item: Tuple[int, Dict, str, str, str, str, str, str]) -> Tuple[int, Dict, str, str, str, float, str]:
        default_tracker.check_cancelled()
        idx, seg, text, spoken_text, cache_hash, mp3_out, wav_out, seg_voice = item
        if os.path.exists(mp3_out) and os.path.getsize(mp3_out) < 200:
            try:
                os.remove(mp3_out)
            except OSError:
                pass
        t0 = time.monotonic()
        tts_mod.text_to_speech(
            text=spoken_text,
            output_path=mp3_out,
            voice=seg_voice,
            rate=rate,
            expand_single_char_teencode=False,
        )
        if os.path.isfile(mp3_out) and os.path.getsize(mp3_out) >= 200:
            with manifest_lock:
                manifest[f"seg_{idx:03d}"] = {
                    "hash": cache_hash,
                    "voice": seg_voice,
                    "rate": str(rate),
                }
        return idx, seg, text, mp3_out, wav_out, max(0.0, time.monotonic() - t0), seg_voice

    def _emit_tts_log(done_cnt: int, total: int, seg_idx: int, seg: Dict, text: str, elapsed: float, seg_voice: str) -> None:
        preview = (text[:48] + "…") if len(text) > 48 else text
        pct = 48 + int((done_cnt / max(1, total)) * 16)
        sp_tag = f"[{seg.get('speaker')} · {seg_voice.split(':')[-1][:10]}] " if (multi_voice_enabled and seg.get("speaker")) else ""
        default_tracker.update_progress(pct, f"Đang tổng hợp giọng đọc ({done_cnt}/{total} câu)...")
        default_tracker.log(f'🎙️ [TTS {done_cnt}/{total}] {sp_tag}Xong câu #{seg_idx} ({elapsed:.1f}s): "{preview}"')
        if on_segment_done:
            try:
                on_segment_done(done_cnt, total, seg_idx, text, elapsed)
            except Exception:
                pass

    def _emit_tts_info(msg: str, level: str = "INFO") -> None:
        default_tracker.log(msg, level=level)
        if on_log:
            try:
                on_log(msg)
            except Exception:
                pass

    total = len(valid_items)
    done_cnt = len(cached_items)
    if cached_items:
        if not synth_items:
            _emit_tts_info(
                f"⚡ [TTS Cache] Dùng lại trọn bộ {done_cnt}/{total} câu thoại đã lồng tiếng sẵn — bỏ qua đọc lại, vào thẳng bước trộn audio & render!"
            )
            default_tracker.update_progress(64, f"Đã dùng lại {total}/{total} câu TTS sẵn...")
            if on_segment_done:
                try:
                    on_segment_done(total, total, total, "Dùng lại toàn bộ TTS sẵn", 0.0)
                except Exception:
                    pass
        else:
            _emit_tts_info(
                f"⚡ [TTS Cache] Dùng lại {done_cnt}/{total} câu không đổi, chỉ tổng hợp lại {len(synth_items)} câu mới/đã sửa..."
            )

    failed_items: List[Tuple[int, Dict, str, str, str, str, str, str]] = []
    if use_parallel and len(synth_items) > 1:
        max_w = min(2, len(synth_items))
        completed_ids = set()
        ex = ThreadPoolExecutor(max_workers=max_w)
        try:
            future_map = {ex.submit(_synth_one, it): it for it in synth_items}
            try:
                for fut in as_completed(future_map, timeout=max(90.0, total * 8.0)):
                    it = future_map[fut]
                    try:
                        seg_idx, _seg, text, _mp3, _wav, elapsed, seg_voice = fut.result(timeout=45.0)
                        completed_ids.add(it[0])
                        done_cnt += 1
                        _emit_tts_log(done_cnt, total, seg_idx, _seg, text, elapsed, seg_voice)
                    except Exception as exc:
                        if "PipelineCancelledError" in type(exc).__name__:
                            raise
                        _emit_tts_info(f"⚠️ [TTS] Câu #{it[0]} tạm lỗi ({str(exc)[:80]}), chuyển sang lượt phục hồi...", level="WARN")
                        completed_ids.add(it[0])
                        failed_items.append(it)
            except TimeoutError:
                pending_cnt = 0
                for fut, it in future_map.items():
                    if it[0] not in completed_ids:
                        fut.cancel()
                        failed_items.append(it)
                        pending_cnt += 1
                if pending_cnt:
                    _emit_tts_info(f"⚠️ [TTS] Pool đọc bị quá thời gian chờ ở {pending_cnt} câu cuối, chuyển sang lượt phục hồi tuần tự...", level="WARN")
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
    else:
        for it in synth_items:
            try:
                seg_idx, _seg, text, _mp3, _wav, elapsed, seg_voice = _synth_one(it)
                done_cnt += 1
                _emit_tts_log(done_cnt, total, seg_idx, _seg, text, elapsed, seg_voice)
            except Exception as exc:
                if "PipelineCancelledError" in type(exc).__name__:
                    raise
                _emit_tts_info(f"⚠️ [TTS] Câu #{it[0]} tạm lỗi ({str(exc)[:80]}), chuyển sang lượt phục hồi...", level="WARN")
                failed_items.append(it)

    if failed_items:
        _emit_tts_info(f"⚠️ {len(failed_items)} câu TTS bị nghẽn tạm thời, đang chạy lượt phục hồi tuần tự...", level="WARN")
        time.sleep(1.5)
        for it in failed_items:
            default_tracker.check_cancelled()
            try:
                seg_idx, _seg, text, _mp3, _wav, elapsed, seg_voice = _synth_one(it)
            except Exception as retry_exc:
                _emit_tts_info(f"❌ [TTS] Câu #{it[0]} vẫn lỗi ở lượt phục hồi: {retry_exc}", level="WARN")
                raise
            done_cnt += 1
            _emit_tts_log(done_cnt, total, seg_idx, _seg, text, elapsed, seg_voice)
            time.sleep(0.25)

    if synth_items:
        with manifest_lock:
            _save_tts_cache_manifest(manifest_path, manifest)

    cursor_ms = 0
    enriched = []
    for pos, (idx, seg, text, _spoken, _chash, mp3_out, wav_out, seg_voice) in enumerate(valid_items):
        default_tracker.check_cancelled()
        orig_start = int(seg.get("start_ms") or 0)
        start_ms = max(cursor_ms, orig_start)
        drift_ms = max(0, start_ms - orig_start)

        seg_audio = _load_audio_via_ffmpeg(mp3_out, wav_out)
        if _trim_tts_silence(ffmpeg_exe, wav_out):
            try:
                seg_audio = AudioSegment.from_wav(wav_out)
            except Exception:
                pass
        dur_ms = len(seg_audio)

        if auto_fit_speed:
            avail_ms: Optional[int] = None
            if pos + 1 < len(valid_items):
                next_orig_start = int(valid_items[pos + 1][1].get("start_ms") or 0)
                # Compute remaining budget from actual `start_ms` (not `orig_start`) so drift cannot snowball.
                avail_ms = max(450, next_orig_start - start_ms - 80)
            elif video_duration_ms > start_ms + 300:
                avail_ms = max(450, int(video_duration_ms) - start_ms - 80)

            if avail_ms is not None and dur_ms > avail_ms * 1.03:
                base_cap = float(max_fit_speed or 1.35)
                # Allow extra catch-up compression (up to 1.65x) if cumulative drift already started
                fit_cap = min(1.65, max(base_cap, 1.55)) if drift_ms > 250 else base_cap
                fit_ratio = min(fit_cap, dur_ms / avail_ms)
                if fit_ratio > 1.03 and _fit_audio_to_duration(ffmpeg_exe, wav_out, fit_ratio):
                    seg_audio = AudioSegment.from_wav(wav_out)
                    dur_ms = len(seg_audio)

        # Gentle loudness equalization toward -16 dBFS so adjacent sentences stay balanced
        try:
            if dur_ms > 250 and getattr(seg_audio, "dBFS", -99.0) > -55.0:
                gain = max(-6.0, min(6.0, -16.0 - float(seg_audio.dBFS)))
                if abs(gain) >= 1.0:
                    seg_audio = seg_audio + gain
                    seg_audio.export(wav_out, format="wav")
        except Exception:
            pass

        end_ms = start_ms + dur_ms
        gap_ms = 60 if drift_ms > 150 else 100
        cursor_ms = end_ms + gap_ms

        item_out: Dict[str, Any] = {
            "id": idx,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "duration_ms": dur_ms,
            "vi_text": text,
            "original_text": seg.get("original_text", ""),
            "tts_path": wav_out if os.path.exists(wav_out) else mp3_out,
            "voice": seg_voice,
        }
        if seg.get("speaker"):
            item_out["speaker"] = seg["speaker"]
        if seg.get("voice_role"):
            item_out["voice_role"] = seg["voice_role"]
        enriched.append(item_out)
    return enriched


def resolve_reup_memes(
    settings: Dict,
    segments: List[Dict],
    duration_sec: float,
) -> List[Dict]:
    """Resolve meme clips/GIFs + audio tracks for Reup overlay according to settings."""
    if not settings or not settings.get("enable_meme_inserts"):
        return []
    import meme_sound_manager

    pos = str(settings.get("meme_position") or "bottom_center")
    mode = str(settings.get("meme_mode") or "auto")
    resolved: List[Dict] = []

    if mode == "manual" and settings.get("manual_memes"):
        for item in settings.get("manual_memes") or []:
            if not isinstance(item, dict):
                continue
            entry = meme_sound_manager.resolve_meme_entry(str(item.get("meme_file") or ""))
            if not entry:
                continue
            t_sec = max(0.0, float(item.get("time_sec") or 0.0))
            d_sec = max(0.8, min(float(item.get("duration_sec") or 2.2), 6.0))
            resolved.append({**entry, "time_sec": t_sec, "duration_sec": d_sec, "position": pos})
        return resolved

    dur = max(float(duration_sec or 0.0), (segments[-1]["end_ms"] / 1000.0) if segments else 12.0)
    slots = [dur * 0.25, dur * 0.55, dur * 0.80] if dur >= 18 else [dur * 0.45]
    ai_segs: List[Dict[str, str]] = []
    for idx_s, slot in enumerate(slots):
        slot_ms = int(slot * 1000)
        seg_text = ""
        for seg in segments or []:
            if int(seg.get("start_ms") or 0) <= slot_ms <= int(seg.get("end_ms") or 0):
                seg_text = str(seg.get("vi") or seg.get("text") or "")
                break
        if not seg_text and segments:
            seg_text = str(segments[min(idx_s, len(segments) - 1)].get("vi") or "")
        ai_segs.append({"key": f"slot_{idx_s}", "text": seg_text, "emotion": "funny"})

    ai_picked = meme_sound_manager.pick_memes_for_script_ai(ai_segs, require_audio=True)
    for idx_s, slot in enumerate(slots):
        entry = ai_picked.get(f"slot_{idx_s}")
        if not entry:
            continue
        resolved.append({**entry, "time_sec": round(slot, 2), "duration_sec": 2.4, "position": pos})
    return resolved


def mix_reup_audio(
    segments: List[Dict],
    original_audio_wav: str,
    output_wav: str,
    video_duration_ms: int,
    original_volume: float = 0.0,
    tts_volume: float = 1.0,
    bgm_volume: float = 0.15,
    ducking_db: float = -7.0,
    bgm_choice: str = "none",
    meme_inserts: Optional[List[Dict]] = None,
    meme_volume: float = 0.85,
    bgm_file_override: Optional[str] = None,
) -> str:
    """
    Mix 3 kênh âm thanh (Gốc + BGM + Giọng đọc TTS) + âm thanh Meme tùy chọn với Audio Ducking mượt.
    """
    import random
    max_tts_end = max((s["end_ms"] for s in segments), default=0)
    total_ms = max(video_duration_ms, max_tts_end + 300, 1000)

    if original_audio_wav and os.path.exists(original_audio_wav) and original_volume > 0:
        orig = AudioSegment.from_wav(original_audio_wav)
        if len(orig) < total_ms:
            orig += AudioSegment.silent(duration=total_ms - len(orig))
        orig = orig[:total_ms] + (20 * math.log10(max(0.01, original_volume)))
    else:
        orig = AudioSegment.silent(duration=total_ms)

    # Tìm BGM từ file AI đã chọn trước, hoặc Drive Music Library (bgm_drive_sync)
    bgm = None
    if bgm_choice != "none" and bgm_volume > 0:
        bgm_file = ""
        if bgm_file_override and os.path.isfile(str(bgm_file_override)):
            bgm_file = str(bgm_file_override)
        if not bgm_file:
            try:
                import bgm_drive_sync
                bgm_file = bgm_drive_sync.resolve_bgm_file(bgm_choice or "auto_ai") or ""
            except Exception:
                bgm_file = ""
        if bgm_file:
            try:
                bgm_raw = _load_audio_via_ffmpeg(bgm_file, os.path.join(os.path.dirname(output_wav), "bgm_pcm.wav"))
                if len(bgm_raw) < total_ms:
                    bgm_raw = bgm_raw * ((total_ms // len(bgm_raw)) + 1)
                bgm = bgm_raw[:total_ms] + (20 * math.log10(max(0.01, bgm_volume)))
            except Exception:
                bgm = None

    tts_track = AudioSegment.silent(duration=total_ms)
    tts_gain_db = 20 * math.log10(max(0.05, float(tts_volume or 1.0)))
    speech_intervals = []
    for s in segments:
        if s.get("tts_path") and os.path.exists(s["tts_path"]):
            sp = _load_audio_via_ffmpeg(s["tts_path"])
            if abs(tts_gain_db) > 0.2:
                sp = sp + tts_gain_db
            tts_track = tts_track.overlay(sp, position=s["start_ms"])
            speech_intervals.append((s["start_ms"], s["start_ms"] + len(sp)))

    bg_track = orig.overlay(bgm) if bgm else orig

    if speech_intervals and ducking_db != 0:
        ducked_bg = bg_track + ducking_db
        speech_intervals.sort()
        merged = []
        for st, en in speech_intervals:
            if not merged:
                merged.append([st, en])
            elif st <= merged[-1][1] + 2500:
                merged[-1][1] = max(merged[-1][1], en)
            else:
                merged.append([st, en])

        first_st = merged[0][0]
        final_bg = bg_track[0:first_st] if first_st > 0 else AudioSegment.silent(duration=0)
        for idx, (st, en) in enumerate(merged):
            st = max(0, min(st, total_ms))
            en = max(0, min(en, total_ms))
            # Giữ nguyên tổng thời lượng total_ms khi crossfade (bù phần chồng lấn trước khi append)
            cf_in = 300 if (len(final_bg) > 300 and st >= 300 and (en - st) > 300) else 0
            ducked_chunk = ducked_bg[st - cf_in:en]
            if cf_in > 0:
                final_bg = final_bg.append(ducked_chunk, crossfade=cf_in)
            else:
                final_bg += ducked_chunk

            next_st = merged[idx + 1][0] if idx < len(merged) - 1 else total_ms
            next_st = max(0, min(next_st, total_ms))
            if next_st > en:
                cf_out = 500 if (len(final_bg) > 500 and en >= 500 and (next_st - en) > 500) else 0
                unducked_chunk = bg_track[en - cf_out:next_st]
                if cf_out > 0:
                    final_bg = final_bg.append(unducked_chunk, crossfade=cf_out)
                else:
                    final_bg += unducked_chunk

        if len(final_bg) < total_ms:
            final_bg += AudioSegment.silent(duration=total_ms - len(final_bg))
        final_bg = final_bg[:total_ms]
        # Overlay trên nền tts_track (giữ trọn vẹn 100% độ dài giọng đọc)
        final_audio = tts_track.overlay(final_bg)
    else:
        final_audio = tts_track.overlay(bg_track)

    if meme_inserts and meme_volume > 0:
        norm_mv = (float(meme_volume) / 100.0) if float(meme_volume) > 1.5 else float(meme_volume)
        eff_gain = (norm_mv ** 1.65) * 0.65 if norm_mv <= 1.0 else (norm_mv ** 1.30) * 0.65
        meme_gain_db = 20 * math.log10(max(0.002, eff_gain))
        for idx_m, m in enumerate(meme_inserts):
            aud_p = m.get("audio_path")
            if not aud_p or not os.path.exists(aud_p):
                continue
            try:
                tmp_m_wav = os.path.join(os.path.dirname(output_wav), f"meme_aud_{idx_m}.wav")
                m_seg = _load_audio_via_ffmpeg(aud_p, tmp_m_wav)
                max_m_ms = int(max(0.8, float(m.get("duration_sec") or 2.5)) * 1000)
                m_seg = m_seg[:max_m_ms] + meme_gain_db
                pos_ms = max(0, min(int(float(m.get("time_sec") or 0.0) * 1000), max(0, total_ms - 200)))
                final_audio = final_audio.overlay(m_seg, position=pos_ms)
            except Exception:
                pass

    final_audio.export(output_wav, format="wav")
    return output_wav


def _ms_to_ass_time(ms: int) -> str:
    ms = max(0, int(ms))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, cs = divmod(rem, 1000)
    return f"{h}:{m:02d}:{s:02d}.{cs // 10:02d}"


def _wrap_n_lines(text: str, n_lines: int = 2, max_chars: int = 34) -> str:
    """Wrap Vietnamese dialogue evenly into 1..3 balanced ASS lines separated by `\\N`."""
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return ""
    n_target = max(1, min(3, int(n_lines or 1)))
    words = clean.split()
    if n_target == 1 or len(words) <= 1 or len(clean) <= max(12, max_chars):
        return clean

    # Use greedy balanced partitioning so multi-line boxes stay rectangular and readable
    target_per_line = max(10, min(int(max_chars or 28), int(round(len(clean) / float(n_target))) + 3))
    lines: List[str] = []
    cur: List[str] = []
    for idx, w in enumerate(words):
        cand = " ".join(cur + [w]) if cur else w
        rem_lines = n_target - len(lines) - 1
        rem_words = len(words) - idx
        if rem_lines > 0 and cur and (len(cand) > target_per_line or rem_words <= rem_lines):
            lines.append(" ".join(cur))
            cur = [w]
        else:
            cur.append(w)
    if cur:
        lines.append(" ".join(cur))
    return "\\N".join(l for l in lines if l)


def _wrap_2_lines(text: str, max_chars: int = 34) -> str:
    return _wrap_n_lines(text, n_lines=2, max_chars=max_chars)


def _hex_to_ass_color(hex_color: str, default_ass: str = "&H00FFFFFF") -> str:
    h = (hex_color or "").strip().lstrip("#")
    if len(h) == 6:
        try:
            int(h, 16)
            r, g, b = h[0:2], h[2:4], h[4:6]
            return f"&H00{b}{g}{r}".upper()
        except ValueError:
            pass
    return default_ass


def _split_single_line_chunks(
    text: str,
    start_ms: int,
    end_ms: int,
    max_chars: int = 30,
) -> List[Tuple[str, int, int]]:
    """Split a long Vietnamese sentence into clean 1-line chunks aligned with [start_ms, end_ms]."""
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return []
    s_ms = max(0, int(start_ms))
    e_ms = max(s_ms + 250, int(end_ms))
    limit = max(16, min(int(max_chars or 30), 46))

    words = clean.split()
    chunks: List[str] = []
    cur: List[str] = []
    for idx, w in enumerate(words):
        cand = " ".join(cur + [w])
        if len(cand) <= limit or not cur:
            cur.append(w)
            # Soft clause break on strong punctuation if already a comfortable chunk
            if w[-1] in (",", ";", ".", "!", "?", ":") and len(cand) >= max(10, int(limit * 0.45)) and idx < len(words) - 1:
                chunks.append(" ".join(cur))
                cur = []
        else:
            chunks.append(" ".join(cur))
            cur = [w]
    if cur:
        chunks.append(" ".join(cur))

    # Avoid an orphan single-word tail by merging into previous chunk or borrowing its last word
    if len(chunks) >= 2 and len(chunks[-1].split()) == 1:
        if len(chunks[-2]) + 1 + len(chunks[-1]) <= limit + 6:
            chunks[-2] = f"{chunks[-2]} {chunks[-1]}"
            chunks.pop()
        else:
            prev_words = chunks[-2].split()
            if len(prev_words) >= 3:
                moved = prev_words.pop()
                chunks[-2] = " ".join(prev_words)
                chunks[-1] = f"{moved} {chunks[-1]}"

    if len(chunks) == 1:
        return [(chunks[0], s_ms, e_ms)]

    weights = [max(2, len(c.replace(" ", ""))) for c in chunks]
    total_w = float(sum(weights))
    total_dur = e_ms - s_ms
    out: List[Tuple[str, int, int]] = []
    cursor = s_ms
    for i, c in enumerate(chunks):
        if i == len(chunks) - 1:
            c_end = e_ms
        else:
            share = int(round(total_dur * (weights[i] / total_w)))
            c_end = min(e_ms - 180 * (len(chunks) - 1 - i), max(cursor + 220, cursor + share))
        out.append((c, cursor, max(cursor + 180, c_end)))
        cursor = out[-1][2]
    return out


def _build_progressive_1line_events(
    chunk_text: str,
    start_ms: int,
    end_ms: int,
    *,
    kinetic_pop: bool = True,
) -> List[Tuple[int, int, str]]:
    """Emit centered cumulative word-by-word ASS events synced to TTS (never off-center via alpha placeholders)."""
    tokens = [tok for tok in str(chunk_text or "").split() if tok]
    if not tokens:
        return []

    s_ms = max(0, int(start_ms))
    e_ms = max(s_ms + 240, int(end_ms))
    if len(tokens) == 1:
        tok = tokens[0]
        if kinetic_pop:
            dur_ms = e_ms - s_ms
            t_peak = min(80, max(35, dur_ms // 2))
            payload = (
                f"{{\\fscx92\\fscy92\\t(0,{t_peak},0.45,\\fscx108\\fscy108)"
                f"\\t({t_peak},{max(t_peak + 30, dur_ms)},\\fscx100\\fscy100)}}{tok}"
            )
        else:
            payload = tok
        return [(s_ms, e_ms, payload)]

    total_ms = e_ms - s_ms
    weights = [max(2, len(tok)) for tok in tokens]
    total_w = float(sum(weights))
    events: List[Tuple[int, int, str]] = []
    cursor = s_ms
    for idx in range(len(tokens)):
        if idx == len(tokens) - 1:
            t_next = e_ms
        else:
            share = int(round(total_ms * (weights[idx] / total_w)))
            rem_min = 65 * (len(tokens) - 1 - idx)
            t_next = min(e_ms - rem_min, max(cursor + 65, cursor + share))
        ev_dur = max(65, t_next - cursor)
        prefix = " ".join(tokens[:idx])
        cur_tok = tokens[idx]
        if kinetic_pop:
            t_peak = min(75, max(25, ev_dur // 2))
            t_settle = max(t_peak + 25, min(ev_dur, t_peak + 70))
            pop_tok = (
                f"{{\\r\\fscx92\\fscy92\\t(0,{t_peak},0.45,\\fscx108\\fscy108)"
                f"\\t({t_peak},{t_settle},\\fscx100\\fscy100)}}{cur_tok}"
            )
        else:
            pop_tok = cur_tok
        text_ev = f"{prefix} {pop_tok}".strip() if prefix else pop_tok
        events.append((cursor, max(cursor + 60, t_next), text_ev))
        cursor = events[-1][1]
    return events


def _build_progressive_1line_dialogue(
    chunk_text: str,
    start_ms: int,
    end_ms: int,
    *,
    kinetic_pop: bool = True,
) -> str:
    """Progressive word-by-word reveal synchronized to TTS duration (1-line only, zero pre-dump)."""
    tokens = [tok for tok in str(chunk_text or "").split() if tok]
    if not tokens:
        return ""

    total_ms = max(240, int(end_ms) - int(start_ms))
    weights = [max(2, len(tok)) for tok in tokens]
    total_w = float(sum(weights))

    parts: List[str] = []
    offset_ms = 0
    for idx, tok in enumerate(tokens):
        if idx == len(tokens) - 1:
            dur_ms = max(60, total_ms - offset_ms)
        else:
            dur_ms = max(60, int(round(total_ms * (weights[idx] / total_w))))
        t0 = max(0, offset_ms)
        fade_end = t0 + min(40, max(20, dur_ms // 3))
        if idx == 0:
            # First word appears immediately on chunk start
            if kinetic_pop:
                t_peak = min(80, max(35, dur_ms // 2))
                parts.append(
                    f"{{\\fscx92\\fscy92\\t(0,{t_peak},0.45,\\fscx110\\fscy110)"
                    f"\\t({t_peak},{max(t_peak + 30, dur_ms)},\\fscx100\\fscy100)}}"
                    f"{tok}{{\\r}}"
                )
            else:
                parts.append(tok)
        else:
            # Remaining words start hidden (alpha FF) and snap/pop in right when TTS reaches them
            if kinetic_pop:
                t_peak = fade_end + min(65, max(25, dur_ms // 3))
                t_settle = t_peak + min(90, max(40, dur_ms // 2))
                parts.append(
                    f"{{\\alpha&HFF&\\3a&HFF&\\4a&HFF&\\fscx90\\fscy90"
                    f"\\t({t0},{fade_end},\\alpha&H00&\\3a&H00&\\4a&H00&)"
                    f"\\t({t0},{t_peak},0.45,\\fscx110\\fscy110)"
                    f"\\t({t_peak},{t_settle},\\fscx100\\fscy100)}}"
                    f"{tok}{{\\r}}"
                )
            else:
                parts.append(
                    f"{{\\alpha&HFF&\\3a&HFF&\\4a&HFF&"
                    f"\\t({t0},{fade_end},\\alpha&H00&\\3a&H00&\\4a&H00&)}}"
                    f"{tok}{{\\r}}"
                )
        offset_ms += dur_ms
    return " ".join(parts)


def _build_karaoke_1line_dialogue(chunk_text: str, start_ms: int, end_ms: int) -> str:
    """1-line chunk with karaoke highlight sweep synced to TTS."""
    tokens = [tok for tok in str(chunk_text or "").split() if tok]
    if not tokens:
        return ""
    total_ms = max(240, int(end_ms) - int(start_ms))
    weights = [max(2, len(tok)) for tok in tokens]
    total_w = float(sum(weights))
    parts: List[str] = []
    offset_ms = 0
    for idx, tok in enumerate(tokens):
        dur_ms = max(60, total_ms - offset_ms) if idx == len(tokens) - 1 else max(60, int(round(total_ms * (weights[idx] / total_w))))
        dur_cs = max(5, dur_ms // 10)
        t0 = offset_ms
        t_peak = t0 + min(75, max(25, dur_ms // 2))
        t1 = t0 + dur_ms
        parts.append(
            f"{{\\k{dur_cs}\\fscx96\\fscy96"
            f"\\t({t0},{t_peak},0.5,\\fscx110\\fscy110)"
            f"\\t({t_peak},{t1},\\fscx100\\fscy100)}}"
            f"{tok}{{\\r}}"
        )
        offset_ms += dur_ms
    return " ".join(parts)


def _build_kinetic_dialogue_text(text: str, start_ms: int, end_ms: int, max_line_chars: int = 34) -> str:
    """
    Chuyển câu thoại thành hiệu ứng Kinetic Typography (.ass):
    - Line pop-in overshoot (124% -> 100%)
    - Word-level karaoke (\\k) + nảy to/nhỏ từng từ
    - Nhấn mạnh tối đa ~15% từ khóa dài/đắt giá bằng phóng to 132% + đổi màu Cyan/Vàng + nghiêng nhẹ
    """
    wrapped = _wrap_2_lines(text, max_line_chars)
    lines = wrapped.split("\\N")
    all_tokens = [tok for ln in lines for tok in ln.split() if tok]
    if not all_tokens:
        return wrapped

    total_ms = max(250, int(end_ms) - int(start_ms))
    step_ms = total_ms / len(all_tokens)
    max_key = max(1, int(len(all_tokens) * 0.15))
    # Pick longest words as key emphasis words (capped at 15%)
    ranked = sorted(range(len(all_tokens)), key=lambda i: len(all_tokens[i].strip(".,!?\"'()")), reverse=True)
    key_indices = set(ranked[:max_key])

    line_prefix = "{\\fad(55,75)\\fscx124\\fscy124\\t(0,95,0.4,\\fscx100\\fscy100)}"
    out_lines: List[str] = []
    global_idx = 0
    offset_ms = 0
    for ln in lines:
        parts: List[str] = []
        for tok in ln.split():
            dur_ms = max(60, int(round(step_ms)))
            dur_cs = max(5, dur_ms // 10)
            t0 = offset_ms
            t_peak = t0 + min(85, dur_ms // 2)
            t1 = t0 + dur_ms

            if global_idx in key_indices:
                color = "\\1c&H00F0FF&" if global_idx % 2 == 0 else "\\1c&H00D7FF&"
                tilt = -3 if global_idx % 2 == 0 else 3
                parts.append(
                    f"{{\\k{dur_cs}\\be1{color}\\fscx95\\fscy95"
                    f"\\t({t0},{t_peak},0.4,\\fscx136\\fscy136\\frz{tilt})"
                    f"\\t({t_peak},{t1},0.7,\\fscx118\\fscy118\\frz0)}}"
                    f"{tok}{{\\r}}"
                )
            else:
                parts.append(
                    f"{{\\k{dur_cs}\\fscx92\\fscy92"
                    f"\\t({t0},{t_peak},0.5,\\fscx112\\fscy112)"
                    f"\\t({t_peak},{t1},\\fscx100\\fscy100)}}"
                    f"{tok}{{\\r}}"
                )
            offset_ms += dur_ms
            global_idx += 1
        out_lines.append(" ".join(parts))

    return line_prefix + "\\N".join(out_lines)


def _estimate_track_line_count(tr: Dict[str, Any]) -> int:
    """Estimate number of stacked subtitle lines (1..3) covered by a dynamic OCR mask track."""
    raw_lc = tr.get("line_count")
    if raw_lc is not None:
        try:
            return max(1, min(3, int(raw_lc)))
        except Exception:
            pass
    h = float(tr.get("height_percent") or 0.0)
    if h >= 0.175:
        return 3
    if h >= 0.115:
        return 2
    return 1


def _partition_segment_by_tracks(
    text: str,
    start_ms: int,
    end_ms: int,
    tracks: List[Tuple[int, int, Dict[str, Any]]],
) -> List[Tuple[int, int, str, Optional[Dict[str, Any]]]]:
    """Split a long speech segment at overlapping dynamic track cuts (frame/line changes)."""
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return []
    s_ms = max(0, int(start_ms))
    e_ms = max(s_ms + 250, int(end_ms))
    overlapping = [
        (max(s_ms, ts), min(e_ms, te), tr)
        for ts, te, tr in tracks
        if te > s_ms and ts < e_ms
    ]
    if not overlapping:
        return [(s_ms, e_ms, clean, None)]

    # Build contiguous sub-windows covering [s_ms, e_ms] cut cleanly at track boundaries
    raw_windows: List[Tuple[int, int, Optional[Dict[str, Any]]]] = []
    cursor = s_ms
    for ts, te, tr in overlapping:
        if ts - cursor >= 240:
            raw_windows.append((cursor, ts, None))
        elif raw_windows and ts > cursor:
            # Absorb tiny <240ms unmasked micro-gap into preceding window
            ps, _pe, ptr = raw_windows[-1]
            raw_windows[-1] = (ps, ts, ptr)
        else:
            ts = cursor
        win_s = max(cursor, ts)
        if te > win_s:
            raw_windows.append((win_s, te, tr))
            cursor = te
    if e_ms - cursor >= 240:
        raw_windows.append((cursor, e_ms, None))
    elif raw_windows and e_ms > cursor:
        ps, _pe, ptr = raw_windows[-1]
        raw_windows[-1] = (ps, e_ms, ptr)
    elif not raw_windows:
        raw_windows.append((s_ms, e_ms, None))

    # Merge tiny (<260ms) windows with neighboring identical-line-count track if possible
    windows: List[Tuple[int, int, Optional[Dict[str, Any]]]] = []
    for ws, we, tr in raw_windows:
        if windows and (we - ws) < 260:
            ps, _pe, ptr = windows[-1]
            windows[-1] = (ps, we, ptr or tr)
        else:
            windows.append((ws, we, tr))

    if len(windows) <= 1:
        ws, we, tr = windows[0]
        return [(ws, we, clean, tr)]

    words = clean.split()
    total_dur = max(1, sum(max(1, we - ws) for ws, we, _ in windows))
    out: List[Tuple[int, int, str, Optional[Dict[str, Any]]]] = []
    w_cursor = 0
    for idx, (ws, we, tr) in enumerate(windows):
        rem_wins = len(windows) - 1 - idx
        if idx == len(windows) - 1:
            take = len(words) - w_cursor
        else:
            share = int(round(len(words) * ((we - ws) / float(total_dur))))
            take = max(1, min(len(words) - w_cursor - rem_wins, share))
            if w_cursor >= len(words):
                take = 0
        slice_txt = " ".join(words[w_cursor:w_cursor + take]).strip()
        w_cursor += take
        if slice_txt:
            out.append((ws, max(ws + 200, we), slice_txt, tr))
    return out or [(s_ms, e_ms, clean, windows[0][2])]


def _emit_1line_events(
    events: List[str],
    vtxt: str,
    s_ms: int,
    e_ms: int,
    *,
    dmode: str,
    max_chars: int,
    kinetic: bool,
    pos_prefix: str = "",
) -> None:
    """Emit standard 1-line progressive/karaoke/static ASS dialogue events."""
    chunks = _split_single_line_chunks(vtxt, s_ms, e_ms, max_chars=max_chars)
    for chunk_txt, cs_ms, ce_ms in chunks:
        if dmode == "progressive_1line":
            for ev_s, ev_e, ev_txt in _build_progressive_1line_events(chunk_txt, cs_ms, ce_ms, kinetic_pop=kinetic):
                events.append(f"Dialogue: 0,{_ms_to_ass_time(ev_s)},{_ms_to_ass_time(ev_e)},Sub,,0,0,0,,{pos_prefix}{ev_txt}")
            continue
        elif dmode == "karaoke_1line":
            payload = _build_karaoke_1line_dialogue(chunk_txt, cs_ms, ce_ms)
        else:
            payload = chunk_txt
        events.append(f"Dialogue: 0,{_ms_to_ass_time(cs_ms)},{_ms_to_ass_time(ce_ms)},Sub,,0,0,0,,{pos_prefix}{payload}")


def write_reup_ass_subtitles(
    segments: List[Dict],
    ass_path: str,
    video_title: str = "",
    *,
    subtitles_enabled: bool = True,
    subtitle_y_percent: float = 0.76,
    subtitle_font_size: int = 58,
    subtitle_color: str = "#FFFFFF",
    subtitle_outline_color: str = "#000000",
    play_res_y: int = 1920,
    margin_l: int = 60,
    margin_r: int = 60,
    kinetic: bool = True,
    subtitle_display_mode: str = "progressive_1line",
    subtitle_max_chars_per_line: int = 30,
    video_title_mode: str = "off",
    dynamic_mask_tracks: Optional[List[Dict[str, Any]]] = None,
    src_w: int = 1080,
    src_h: int = 1920,
    out_w: int = 1080,
    out_h: int = 1920,
    frame_mode: str = "white_bg",
    crop_ratio: float = 1.0,
    mirror_video: bool = False,
    subtitle_position_mode: str = "auto_by_aspect",
) -> str:
    """Xuất file phụ đề ASS sắc nét, hỗ trợ thích ứng 1/2/3 dòng đè chuẩn lên từng khung che OCR động."""
    prim = _hex_to_ass_color(subtitle_color, "&H00FFFFFF")
    outl = _hex_to_ass_color(subtitle_outline_color, "&H00000000")
    font_sz = max(24, min(int(subtitle_font_size or 58), 120))
    margin_v = max(60, min(int((1.0 - float(subtitle_y_percent or 0.76)) * play_res_y), play_res_y - 120))
    ml = max(40, min(int(margin_l or 60), 340))
    mr = max(40, min(int(margin_r or 60), 340))

    dmode = str(subtitle_display_mode or "progressive_1line").strip().lower()
    if dmode not in ("progressive_1line", "karaoke_1line", "static_1line", "kinetic_2line"):
        dmode = "progressive_1line"
    if not kinetic and dmode == "kinetic_2line":
        dmode = "static_1line"
    max_chars = max(18, min(int(subtitle_max_chars_per_line or 30), 44))
    wrap_style = "2" if dmode in ("progressive_1line", "karaoke_1line", "static_1line") else "0"

    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {int(out_w or 1080)}\n"
        f"PlayResY: {play_res_y}\n"
        f"WrapStyle: {wrap_style}\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Sub,Arial,{font_sz},{prim},&H0000FFFF,{outl},&HA0000000,-1,0,0,0,100,100,0,0,1,4,2,2,{ml},{mr},{margin_v},1\n"
        "Style: Title,Arial,54,&H0000D7FF,&H000000FF,&H00000000,&HC0000000,-1,0,0,0,100,100,0,0,3,6,0,8,60,60,130,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events = []
    t_mode = str(video_title_mode or "off").strip().lower()
    if t_mode not in ("off", "first_3s", "always"):
        t_mode = "off"
    if video_title and t_mode != "off":
        total_end = max((s["end_ms"] for s in segments), default=15000) + 500
        title_end_ms = min(total_end, 3000) if t_mode == "first_3s" else total_end
        safe_title = _wrap_2_lines(video_title.upper(), 28)
        events.append(f"Dialogue: 1,0:00:00.00,{_ms_to_ass_time(title_end_ms)},Title,,0,0,0,,{safe_title}")

    eff_pos_mode = _resolve_subtitle_position_mode(
        src_w, src_h, out_w, out_h, frame_mode, subtitle_position_mode
    )
    sorted_tracks: List[Tuple[int, int, Dict[str, Any]]] = []
    if eff_pos_mode == "at_old_sub" and dynamic_mask_tracks:
        for tr in dynamic_mask_tracks:
            if not isinstance(tr, dict):
                continue
            if tr.get("start_sec") is None or tr.get("end_sec") is None:
                continue
            ts_ms = max(0, int(round(float(tr["start_sec"]) * 1000.0)))
            te_ms = max(ts_ms + 80, int(round(float(tr["end_sec"]) * 1000.0)))
            sorted_tracks.append((ts_ms, te_ms, tr))
        sorted_tracks.sort(key=lambda x: (x[0], x[1]))

    if subtitles_enabled:
        for s in segments:
            s_ms = int(s.get("start_ms") or 0)
            e_ms = max(s_ms + 250, int(s.get("end_ms") or (s_ms + 1000)))
            vtxt = str(s.get("vi_text") or "").strip()
            if not vtxt:
                continue

            if sorted_tracks:
                sub_wins = _partition_segment_by_tracks(vtxt, s_ms, e_ms, sorted_tracks)
                for ws, we, wtxt, tr in sub_wins:
                    if tr is None:
                        if dmode in ("progressive_1line", "karaoke_1line", "static_1line"):
                            _emit_1line_events(events, wtxt, ws, we, dmode=dmode, max_chars=max_chars, kinetic=kinetic)
                        else:
                            payload = _build_kinetic_dialogue_text(wtxt, ws, we, 34) if kinetic else _wrap_2_lines(wtxt, 34)
                            events.append(f"Dialogue: 0,{_ms_to_ass_time(ws)},{_ms_to_ass_time(we)},Sub,,0,0,0,,{payload}")
                        continue

                    bx, by, bw, bh = _compute_subtitle_mask_rect(
                        src_w, src_h, int(out_w or 1080), int(play_res_y or 1920),
                        frame_mode, crop_ratio,
                        float(tr.get("y_percent") or 0.76),
                        float(tr.get("height_percent") or 0.08),
                        mask_x_percent=float(tr.get("x_percent") if tr.get("x_percent") is not None else 0.04),
                        mask_width_percent=float(tr.get("width_percent") if tr.get("width_percent") is not None else 0.92),
                        mirror_video=mirror_video,
                    )
                    eff_lines = _estimate_track_line_count(tr)
                    cx = int(round(bx + bw / 2.0))
                    cy = int(round(by + bh / 2.0))
                    cx_clamped = max(int((out_w or 1080) * 0.24), min(int((out_w or 1080) * 0.76), cx))
                    cy_clamped = max(int((play_res_y or 1920) * 0.08), min(int((play_res_y or 1920) * 0.94), cy))

                    if eff_lines >= 2:
                        # Stacked 2-3 Chinese lines: keep block inside tall frosted mask box, then auto-revert after
                        max_c_fit = max(14, min(max_chars, int(max(bw, (out_w or 1080) * 0.45) / max(12.0, font_sz * 0.44))))
                        wrapped_multi = _wrap_n_lines(wtxt, n_lines=eff_lines, max_chars=max_c_fit)
                        actual_lines = max(1, len(wrapped_multi.split("\\N")))
                        max_fs_h = max(22, int((bh * 0.88) / (actual_lines * 1.15)))
                        widest = max((len(ln) for ln in wrapped_multi.split("\\N")), default=1)
                        fit_w = max(bw * 0.94, (out_w or 1080) * 0.44)
                        max_fs_w = max(22, int(fit_w / max(1.0, widest * 0.50)))
                        eff_fs = max(22, min(font_sz, max_fs_h, max_fs_w))
                        fad = "{\\fad(45,60)}" if kinetic else ""
                        events.append(
                            f"Dialogue: 0,{_ms_to_ass_time(ws)},{_ms_to_ass_time(we)},Sub,,0,0,0,,"
                            f"{{\\an5\\pos({cx_clamped},{cy_clamped})\\fs{eff_fs}}}{fad}{wrapped_multi}"
                        )
                    else:
                        # Single line (or returned to 1 line after multi-line): standard 1-line mode centered on box
                        if dmode in ("progressive_1line", "karaoke_1line", "static_1line"):
                            _emit_1line_events(
                                events, wtxt, ws, we,
                                dmode=dmode, max_chars=max_chars, kinetic=kinetic,
                                pos_prefix=f"{{\\an5\\pos({cx_clamped},{cy_clamped})}}",
                            )
                        else:
                            payload = _build_kinetic_dialogue_text(wtxt, ws, we, 34) if kinetic else _wrap_2_lines(wtxt, 34)
                            events.append(
                                f"Dialogue: 0,{_ms_to_ass_time(ws)},{_ms_to_ass_time(we)},Sub,,0,0,0,,"
                                f"{{\\an5\\pos({cx_clamped},{cy_clamped})}}{payload}"
                            )
                continue

            if dmode in ("progressive_1line", "karaoke_1line", "static_1line"):
                _emit_1line_events(events, vtxt, s_ms, e_ms, dmode=dmode, max_chars=max_chars, kinetic=kinetic)
            else:
                if kinetic:
                    payload = _build_kinetic_dialogue_text(vtxt, s_ms, e_ms, 34)
                else:
                    payload = _wrap_2_lines(vtxt, 34)
                events.append(f"Dialogue: 0,{_ms_to_ass_time(s_ms)},{_ms_to_ass_time(e_ms)},Sub,,0,0,0,,{payload}")

    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(header + "\n".join(events) + "\n")
    return ass_path


def _escape_ffmpeg_sub_path(path: str) -> str:
    try:
        rel = os.path.relpath(path, start=os.getcwd()).replace("\\", "/")
        if ":" not in rel:
            return rel
    except Exception:
        pass
    p = os.path.abspath(path).replace("\\", "/")
    if ":" in p:
        d, r = p.split(":", 1)
        return f"{d}\\:{r}"
    return p


def compute_canvas_layout(
    src_w: int,
    src_h: int,
    out_w: int,
    out_h: int,
    frame_mode: str = "white_bg",
) -> Tuple[float, float, float, float]:
    """Return foreground rectangle `(fg_x0, fg_y0, fg_w, fg_h)` inside the rendered output canvas."""
    sw = max(1, int(src_w or out_w))
    sh = max(1, int(src_h or out_h))
    if frame_mode in ("fill_crop", "crop_fill", "ratio_4x5"):
        scale = max(out_w / float(sw), out_h / float(sh))
        fg_w = float(out_w)
        fg_h = sh * scale
        fg_x0 = 0.0
        fg_y0 = (out_h - fg_h) / 2.0
    else:
        scale = min(out_w / float(sw), out_h / float(sh))
        fg_w = sw * scale
        fg_h = sh * scale
        fg_x0 = (out_w - fg_w) / 2.0
        fg_y0 = (out_h - fg_h) / 2.0
    return fg_x0, fg_y0, fg_w, fg_h


def _compute_subtitle_mask_rect(
    src_w: int,
    src_h: int,
    out_w: int,
    out_h: int,
    frame_mode: str,
    crop_ratio: float,
    mask_y_percent: float,
    mask_height_percent: float,
    mask_x_percent: float = 0.03,
    mask_width_percent: float = 0.94,
    mirror_video: bool = False,
) -> Tuple[int, int, int, int]:
    """Map source-relative text/subtitle box (x%, y%, w%, h%) onto rendered foreground rectangle in (out_w, out_h)."""
    x_left_src = max(0.0, min(0.95, float(mask_x_percent if mask_x_percent is not None else 0.03)))
    w_src = max(0.05, min(1.0 - x_left_src, float(mask_width_percent if mask_width_percent is not None else 0.94)))
    y_top_src = max(0.0, min(0.95, float(mask_y_percent if mask_y_percent is not None else 0.76)))
    h_src = max(0.05, min(0.45, float(mask_height_percent if mask_height_percent is not None else 0.18)))
    y_bot_src = min(1.0, y_top_src + h_src)

    if crop_ratio < 0.999:
        margin = (1.0 - crop_ratio) / 2.0
        y_top_crop = max(0.0, min(1.0, (y_top_src - margin) / crop_ratio))
        y_bot_crop = max(y_top_crop + 0.04, min(1.0, (y_bot_src - margin) / crop_ratio))
        x_left_crop = max(0.0, min(0.96, (x_left_src - margin) / crop_ratio))
        x_right_crop = max(x_left_crop + 0.04, min(1.0, (x_left_src + w_src - margin) / crop_ratio))
        w_crop = max(0.05, x_right_crop - x_left_crop)
    else:
        y_top_crop, y_bot_crop = y_top_src, y_bot_src
        x_left_crop, w_crop = x_left_src, w_src

    if mirror_video:
        x_left_crop = max(0.0, min(0.96, 1.0 - x_left_crop - w_crop))

    fg_x0, fg_y0, fg_w, fg_h = compute_canvas_layout(src_w, src_h, out_w, out_h, frame_mode)

    raw_y1 = fg_y0 + fg_h * y_top_crop
    raw_y2 = fg_y0 + fg_h * y_bot_crop
    y1 = max(0, min(out_h - 32, int(round(raw_y1))))
    y2 = max(y1 + 32, min(out_h, int(round(raw_y2))))
    band_h = max(32, min(int(out_h * 0.45), y2 - y1))
    band_y = max(0, min(out_h - band_h, y1))
    raw_x1 = fg_x0 + fg_w * x_left_crop
    raw_w = fg_w * w_crop
    band_x = max(0, min(out_w - 64, int(round(raw_x1))))
    band_w = max(64, min(out_w - band_x, int(round(raw_w))))
    return band_x, band_y, band_w, band_h


def _resolve_subtitle_cover_mode(
    subtitle_cover_mode: str = "auto_by_aspect",
    src_w: int = 1080,
    src_h: int = 1920,
) -> str:
    """Resolve `auto_by_aspect` into `patch_clone` (vertical/portrait src_h > src_w) or `frosted_white` (landscape/square)."""
    cm = str(subtitle_cover_mode or "auto_by_aspect").strip().lower()
    if cm not in ("auto_by_aspect", "patch_clone", "frosted_white", "feathered_blur", "blur_band", "solid_box", "none"):
        cm = "auto_by_aspect"
    if cm == "auto_by_aspect":
        w = int(src_w or 0)
        h = int(src_h or 0)
        return "patch_clone" if (h > 0 and w > 0 and h > w) else "frosted_white"
    return cm


def _compute_patch_source_rect(
    src_w: int,
    src_h: int,
    out_w: int,
    out_h: int,
    frame_mode: str,
    crop_ratio: float,
    dst_x: int,
    dst_y: int,
    box_w: int,
    box_h: int,
    *,
    patch_src_x_percent: Optional[float] = None,
    patch_src_y_percent: Optional[float] = None,
    mirror_video: bool = False,
) -> Tuple[int, int]:
    """Compute even-aligned `(sx, sy)` of size `(box_w, box_h)` inside rendered foreground for Same-Frame Patch Clone."""
    fg_x0, fg_y0, fg_w, fg_h = compute_canvas_layout(src_w, src_h, out_w, out_h, frame_mode)
    fg_l = max(0, int(round(fg_x0)) + 2)
    fg_t = max(0, int(round(fg_y0)) + 2)
    fg_r = min(out_w, int(round(fg_x0 + fg_w)) - 2)
    fg_b = min(out_h, int(round(fg_y0 + fg_h)) - 2)
    if (fg_r - fg_l) < box_w:
        fg_l, fg_r = 0, out_w
    if (fg_b - fg_t) < box_h:
        fg_t, fg_b = 0, out_h

    max_sx = max(fg_l, fg_r - box_w)
    max_sy = max(fg_t, fg_b - box_h)

    has_explicit = (
        patch_src_x_percent is not None
        and patch_src_y_percent is not None
        and float(patch_src_x_percent) >= 0.0
        and float(patch_src_y_percent) >= 0.0
    )
    if has_explicit:
        w_src_pct = max(0.04, min(0.96, float(box_w) / max(1.0, float(fg_w) * max(0.5, float(crop_ratio or 1.0)))))
        h_src_pct = max(0.03, min(0.60, float(box_h) / max(1.0, float(fg_h) * max(0.5, float(crop_ratio or 1.0)))))
        raw_sx, raw_sy, _, _ = _compute_subtitle_mask_rect(
            src_w, src_h, out_w, out_h, frame_mode, crop_ratio,
            float(patch_src_y_percent),
            h_src_pct,
            mask_x_percent=float(patch_src_x_percent),
            mask_width_percent=w_src_pct,
            mirror_video=mirror_video,
        )
        sx = max(fg_l, min(max_sx, raw_sx)) & ~1
        sy = max(fg_t, min(max_sy, raw_sy)) & ~1
        return sx, sy

    # Clean fallback: directly above destination box inside foreground (never touching blurred border)
    sx = max(fg_l, min(max_sx, dst_x)) & ~1
    gap = max(10, int(round(box_h * 0.22)))
    cand_above = dst_y - box_h - gap
    cand_below = dst_y + box_h + gap
    if cand_above >= fg_t:
        sy = cand_above
    elif cand_below <= max_sy:
        sy = cand_below
    else:
        sy = fg_t
    sy = max(fg_t, min(max_sy, sy)) & ~1
    return sx, sy


def _resolve_subtitle_position_mode(
    src_w: int,
    src_h: int,
    out_w: int,
    out_h: int,
    frame_mode: str = "white_bg",
    subtitle_position_mode: str = "auto_by_aspect",
) -> str:
    """Resolve `auto_by_aspect` into `at_old_sub` or `below_video`."""
    pos_mode = str(subtitle_position_mode or "auto_by_aspect").strip().lower()
    if pos_mode not in ("auto_by_aspect", "at_old_sub", "below_video"):
        pos_mode = "auto_by_aspect"
    if pos_mode == "auto_by_aspect":
        _, fg_y0, _, fg_h = compute_canvas_layout(src_w, src_h, out_w, out_h, frame_mode)
        fg_bottom_pct = (fg_y0 + fg_h) / float(out_h or 1920)
        is_landscape_or_boxed = (
            frame_mode not in ("fill_crop", "crop_fill", "ratio_4x5")
            and ((src_w > src_h * 1.05) or fg_bottom_pct < 0.86)
        )
        pos_mode = "below_video" if is_landscape_or_boxed else "at_old_sub"
    return pos_mode


def compute_effective_subtitle_layout(
    src_w: int,
    src_h: int,
    out_w: int,
    out_h: int,
    frame_mode: str = "white_bg",
    crop_ratio: float = 1.0,
    *,
    subtitle_position_mode: str = "auto_by_aspect",
    subtitle_y_percent: float = 0.76,
    mask_boxes: Optional[List[Dict[str, Any]]] = None,
    mask_y_percent: float = 0.72,
    mask_height_percent: float = 0.14,
    mask_x_percent: float = 0.04,
    mask_width_percent: float = 0.92,
    mirror_video: bool = False,
    subtitle_font_size: int = 44,
) -> Dict[str, Any]:
    """Compute final ASS `subtitle_y_percent`, `margin_l`, `margin_r` on the output canvas.

    - `auto_by_aspect`: Places subtitles below foreground video on landscape/square `blur_bg` videos,
      and directly over the masked subtitle band on vertical/full-bleed videos.
    - `at_old_sub`: Centers new Vietnamese subtitles directly over the bottom-most masked band.
    - `below_video`: Keeps mask boxes on top of original video text, placing new subtitles cleanly below
      the foreground video area (or using user's `subtitle_y_percent` if already below the video).
    """
    raw_pos_mode = str(subtitle_position_mode or "auto_by_aspect").strip().lower()
    pos_mode = _resolve_subtitle_position_mode(
        src_w, src_h, out_w, out_h, frame_mode, raw_pos_mode
    )

    if pos_mode == "at_old_sub":
        valid_boxes = [
            b for b in (mask_boxes or [])
            if isinstance(b, dict) and b.get("y_percent") is not None and b.get("height_percent") is not None
        ]
        # Clean vertical video (no subtitle mask / note-only auto-skipped): place clean lower-center subs (like Image 3)
        if not valid_boxes and ((mask_boxes is not None and raw_pos_mode == "auto_by_aspect") or float(mask_y_percent or 0.76) < 0.60):
            return {"subtitle_y_percent": 0.875, "margin_l": 60, "margin_r": 60, "mode": "clean_lower_center"}
        # Prefer explicit bottom_sub (>= 45% height) and pick widest/most representative box
        target_box: Dict[str, Any]
        if valid_boxes:
            bottom_cands = [
                b for b in valid_boxes
                if str(b.get("region") or "").lower() == "bottom_sub"
                or (float(b.get("y_percent") or 0.0) + float(b.get("height_percent") or 0.0) / 2.0) >= 0.45
            ]
            pool = bottom_cands or valid_boxes
            target_box = max(
                pool,
                key=lambda b: (float(b.get("width_percent") or 0.0), float(b.get("y_percent") or 0.0)),
            )
        else:
            target_box = {
                "x_percent": mask_x_percent,
                "y_percent": mask_y_percent,
                "width_percent": mask_width_percent,
                "height_percent": mask_height_percent,
            }
        bx, by, bw, bh = _compute_subtitle_mask_rect(
            src_w, src_h, out_w, out_h, frame_mode, crop_ratio,
            float(target_box.get("y_percent") if target_box.get("y_percent") is not None else mask_y_percent),
            float(target_box.get("height_percent") if target_box.get("height_percent") is not None else mask_height_percent),
            mask_x_percent=float(target_box.get("x_percent") if target_box.get("x_percent") is not None else mask_x_percent),
            mask_width_percent=float(target_box.get("width_percent") if target_box.get("width_percent") is not None else mask_width_percent),
            mirror_video=mirror_video,
        )
        font_px = max(24, min(int(subtitle_font_size or 44), 90))
        eff_y = max(0.08, min(0.94, (by + bh * 0.50 + font_px * 0.40) / float(out_h)))
        # Keep subtitles balanced & centered; only hug mask edges when mask is centered & >= 55% wide
        is_centered_wide = bw >= (out_w * 0.55) and abs((bx + bw / 2.0) - (out_w / 2.0)) <= (out_w * 0.14)
        if is_centered_wide:
            ml = max(48, min(220, bx + 16))
            mr = max(48, min(220, (out_w - (bx + bw)) + 16))
            if (ml + mr) > (out_w - 420):
                ml, mr = 60, 60
        else:
            ml, mr = 60, 60
        return {"subtitle_y_percent": round(eff_y, 3), "margin_l": ml, "margin_r": mr, "mode": "at_old_sub"}

    # `below_video`
    _, fg_y0, _, fg_h = compute_canvas_layout(src_w, src_h, out_w, out_h, frame_mode)
    fg_bottom_pct = min(0.92, (fg_y0 + fg_h) / float(out_h))
    req_y = float(subtitle_y_percent if subtitle_y_percent is not None else 0.78)
    if frame_mode not in ("fill_crop", "crop_fill", "ratio_4x5") and fg_bottom_pct < 0.86:
        eff_y = max(fg_bottom_pct + 0.045, min(0.92, req_y))
    else:
        eff_y = max(0.10, min(0.94, req_y))
    return {"subtitle_y_percent": round(eff_y, 3), "margin_l": 60, "margin_r": 60, "mode": "below_video"}


def _build_feathered_alpha_mask_image(width: int, height: int, feather_px: int):
    """Build a soft-edge feathered grayscale Pillow `L` mask image with opaque center."""
    from PIL import Image, ImageDraw, ImageFilter

    w = max(32, int(width))
    h = max(32, int(height))
    pad_x = max(4, min(int(round((feather_px or 16) * 0.35)), w // 7))
    pad_y = max(2, min(int(round((feather_px or 16) * 0.20)), h // 7))
    # Keep a solid opaque center (>=55% width/height) so underlying text is 100% hidden
    if (w - 2 * pad_x) < int(w * 0.55):
        pad_x = max(3, int(w * 0.18))
    if (h - 2 * pad_y) < int(h * 0.55):
        pad_y = max(2, int(h * 0.16))

    mask = Image.new("L", (w, h), 0)
    draw = ImageDraw.Draw(mask)
    rad = max(6, min(pad_x + 2, max(5, pad_y * 2), 14))
    draw.rounded_rectangle([pad_x, pad_y, max(pad_x + 4, w - pad_x - 1), max(pad_y + 4, h - pad_y - 1)], radius=rad, fill=255)
    blur_r = max(2.8, min(float(max(pad_x, pad_y * 2)) * 0.50, 6.5))
    return mask.filter(ImageFilter.GaussianBlur(radius=blur_r))


def _create_feathered_alpha_mask_png(width: int, height: int, feather_px: int, out_path: str) -> str:
    """Create a soft-edge feathered grayscale alpha mask PNG for `alphamerge`."""
    mask = _build_feathered_alpha_mask_image(width, height, feather_px)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    mask.save(out_path, format="PNG")
    return out_path


def _build_timeline_alpha_matte_band(
    band_rects: List[Tuple[int, int, int, int, float, float]],
    *,
    out_w: int,
    out_h: int,
    feather_px: int,
    target_dur: float,
    mask_dir: str,
    band_id: int = 0,
) -> Tuple[int, int, int, int, str]:
    """Compress N timed mask boxes into ONE tight spatial bounding strip + quantized PNGs + ffconcat schedule.

    Reduces N per-frame `split`/`alphamerge`/`overlay` chains down to O(1) while preserving exact per-second geometry.
    """
    import hashlib
    import numpy as np
    from PIL import Image

    ux1 = max(0, min(r[0] for r in band_rects) & ~1)
    uy1 = max(0, min(r[1] for r in band_rects) & ~1)
    ux2 = min(out_w, (max(r[0] + r[2] for r in band_rects) + 1) & ~1)
    uy2 = min(out_h, (max(r[1] + r[3] for r in band_rects) + 1) & ~1)
    uw = max(32, (ux2 - ux1) & ~1)
    uh = max(32, (uy2 - uy1) & ~1)
    if ux1 + uw > out_w:
        ux1 = max(0, (out_w - uw) & ~1)
    if uy1 + uh > out_h:
        uy1 = max(0, (out_h - uh) & ~1)

    matte_subdir = os.path.join(os.path.abspath(mask_dir), f"timeline_matte_b{band_id}")
    os.makedirs(matte_subdir, exist_ok=True)
    for stale in os.listdir(matte_subdir):
        if stale.endswith(".ffconcat") or stale.startswith("matte_"):
            try:
                os.remove(os.path.join(matte_subdir, stale))
            except OSError:
                pass

    blank_name = f"matte_blank_{uw}x{uh}.png"
    blank_path = os.path.join(matte_subdir, blank_name)
    Image.new("L", (uw, uh), 0).save(blank_path, format="PNG")

    max_end = max([float(r[5]) for r in band_rects] + [float(target_dur or 10.0) + 1.0])
    total_dur = max(2.0, float(target_dur or max_end))
    raw_pts = {0.0, total_dur}
    for _x, _y, _w, _h, st, en in band_rects:
        s_cl = max(0.0, min(total_dur, float(st)))
        e_cl = max(0.0, min(total_dur, float(en)))
        if e_cl > s_cl + 0.02:
            raw_pts.add(round(s_cl, 3))
            raw_pts.add(round(e_cl, 3))
    pts = sorted(raw_pts)
    clean_pts: List[float] = [pts[0]]
    for pt in pts[1:]:
        if pt - clean_pts[-1] >= 0.025:
            clean_pts.append(pt)
    if clean_pts[-1] < total_dur:
        clean_pts[-1] = round(total_dur, 3)

    patch_cache: Dict[Tuple[int, int], np.ndarray] = {}
    combo_file_cache: Dict[Tuple[Any, ...], str] = {}

    def _q2(val: int) -> int:
        return int((val // 2) * 2)

    entries: List[Tuple[str, float]] = []
    for k in range(len(clean_pts) - 1):
        t0, t1 = clean_pts[k], clean_pts[k + 1]
        span = t1 - t0
        if span < 0.02:
            continue
        mid = (t0 + t1) * 0.5
        active = [r for r in band_rects if float(r[4]) <= mid <= float(r[5])]
        if not active:
            fname = blank_name
        else:
            rel_list = []
            for ex1, ey1, ew, eh, _st, _en in active:
                rx = max(0, min(uw - 32, _q2(ex1 - ux1)))
                ry = max(0, min(uh - 32, _q2(ey1 - uy1)))
                rw = max(32, min(uw - rx, _q2(ew) or ew))
                rh = max(32, min(uh - ry, _q2(eh) or eh))
                rel_list.append((rx, ry, rw, rh))
            key = tuple(sorted(set(rel_list)))
            fname = combo_file_cache.get(key)
            if not fname:
                digest = hashlib.md5(f"{uw}x{uh}:{feather_px}:{key}".encode("utf-8")).hexdigest()[:12]
                fname = f"matte_{uw}x{uh}_{digest}.png"
                canvas_arr = np.zeros((uh, uw), dtype=np.uint8)
                for rx, ry, rw, rh in key:
                    p_arr = patch_cache.get((rw, rh))
                    if p_arr is None:
                        p_arr = np.array(_build_feathered_alpha_mask_image(rw, rh, feather_px), dtype=np.uint8)
                        patch_cache[(rw, rh)] = p_arr
                    h_fit = min(rh, uh - ry)
                    w_fit = min(rw, uw - rx)
                    if h_fit > 0 and w_fit > 0:
                        np.maximum(
                            canvas_arr[ry:ry + h_fit, rx:rx + w_fit],
                            p_arr[:h_fit, :w_fit],
                            out=canvas_arr[ry:ry + h_fit, rx:rx + w_fit],
                        )
                Image.fromarray(canvas_arr, mode="L").save(os.path.join(matte_subdir, fname), format="PNG")
                combo_file_cache[key] = fname
        if entries and entries[-1][0] == fname:
            entries[-1] = (fname, entries[-1][1] + span)
        else:
            entries.append((fname, span))

    if not entries:
        entries.append((blank_name, total_dur))

    # Extend tail safely past encoding target_dur + repeat last file per FFmpeg ffconcat specification
    entries.append((blank_name, 120.0))
    ffconcat_lines = ["ffconcat version 1.0"]
    for fn, dur_s in entries:
        ffconcat_lines.append(f"file {fn}")
        ffconcat_lines.append(f"duration {max(0.03, dur_s):.3f}")
    ffconcat_lines.append(f"file {entries[-1][0]}")

    ffconcat_path = os.path.join(matte_subdir, f"mask_timeline_b{band_id}.ffconcat")
    with open(ffconcat_path, "w", encoding="utf-8") as cf:
        cf.write("\n".join(ffconcat_lines) + "\n")

    return ux1, uy1, uw, uh, ffconcat_path


def scale_timeline_for_video_speed(
    segments: Optional[List[Dict]] = None,
    mask_boxes: Optional[List[Dict]] = None,
    *,
    duration_sec: float = 0.0,
    original_audio_wav: str = "",
    work_dir: str = "",
    video_speed: float = 1.0,
    original_volume: float = 0.0,
) -> Tuple[List[Dict], List[Dict], float, str]:
    """Scale segment timings, OCR mask windows, duration, and original audio cleanly for `video_speed`."""
    import copy

    eff_speed = max(0.85, min(float(video_speed or 1.0), 1.25))
    scaled_segs = [copy.deepcopy(s) for s in (segments or []) if isinstance(s, dict)]
    scaled_boxes = [copy.deepcopy(b) for b in (mask_boxes or []) if isinstance(b, dict)]
    eff_dur = float(duration_sec or 0.0)
    eff_audio = str(original_audio_wav or "")

    if abs(eff_speed - 1.0) <= 0.005:
        return scaled_segs, scaled_boxes, eff_dur, eff_audio

    for seg in scaled_segs:
        st = max(0, int(round(float(seg.get("start_ms") or 0) / eff_speed)))
        en = max(st + 250, int(round(float(seg.get("end_ms") or (st + 250)) / eff_speed)))
        seg["start_ms"] = st
        seg["end_ms"] = en

    for box in scaled_boxes:
        if box.get("start_sec") is not None:
            box["start_sec"] = round(max(0.0, float(box["start_sec"]) / eff_speed), 3)
        if box.get("end_sec") is not None:
            box["end_sec"] = round(max(float(box.get("start_sec") or 0.0) + 0.05, float(box["end_sec"]) / eff_speed), 3)

    if eff_dur > 0.0:
        eff_dur = eff_dur / eff_speed

    if eff_audio and os.path.exists(eff_audio) and float(original_volume or 0.0) > 0.0:
        out_dir = work_dir or os.path.dirname(eff_audio)
        sped_wav = os.path.join(out_dir, f"original_audio_x{eff_speed:.2f}.wav")
        try:
            subprocess.run(
                [
                    get_ffmpeg_exe(), "-y", "-nostdin",
                    "-i", eff_audio,
                    "-af", f"atempo={eff_speed:.4f}",
                    "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2",
                    sped_wav,
                ],
                capture_output=True, check=True, timeout=60,
            )
            if os.path.exists(sped_wav) and os.path.getsize(sped_wav) > 512:
                eff_audio = sped_wav
        except Exception:
            pass

    return scaled_segs, scaled_boxes, eff_dur, eff_audio


def render_reup_video(
    source_video: str,
    mixed_audio_wav: str,
    ass_path: str,
    output_mp4: str,
    frame_mode: str = "white_bg",
    mask_old_sub: bool = True,
    anti_reup: bool = False,
    mirror_video: bool = False,
    duration_sec: float = 0.0,
    *,
    video_speed: float = 1.0,
    anti_reup_brightness: float = 0.02,
    anti_reup_contrast: float = 1.04,
    anti_reup_saturation: float = 1.07,
    subtitle_cover_mode: str = "auto_by_aspect",
    mask_y_percent: float = 0.76,
    mask_height_percent: float = 0.08,
    mask_bg_opacity: float = 0.75,
    mask_blur_strength: int = 18,
    mask_feather_px: int = 16,
    mask_frost_opacity: float = 0.22,
    mask_boxes: Optional[List[Dict]] = None,
    patch_src_x_percent: Optional[float] = None,
    patch_src_y_percent: Optional[float] = None,
    zoom_percent: int = 102,
    meme_inserts: Optional[List[Dict]] = None,
    logo_path: str = "",
    logo_opacity: float = 0.45,
    watermark_text: str = "",
    watermark_position: str = "top_right",
    watermark_text_size: int = 56,
    watermark_logo_size: int = 210,
    watermark_text_color: str = "#FFFFFF",
    watermark_circle_logo: bool = True,
    watermark_center_enabled: bool = True,
    watermark_center_opacity: float = 0.22,
) -> str:
    """
    Render video Reup (9:16 1080x1920 hoặc 4:5 1080x1350 @ 30fps):
    - Hỗ trợ nền mờ / fill crop / 4:5 + zoom anti-reup + mirror
    - Che phụ đề cũ (frosted_white / feathered_blur / blur_band / solid_box / none) theo tọa độ ánh xạ đúng vùng video gốc
    - Burn phụ đề ASS mới + chèn Meme overlay + Logo tùy chọn
    """
    ffmpeg_exe = get_ffmpeg_exe()
    os.makedirs(os.path.dirname(output_mp4), exist_ok=True)

    src_info = probe_video_info(source_video)
    src_w = int(src_info.get("width") or 1080)
    src_h = int(src_info.get("height") or 1920)
    eff_speed = max(0.85, min(float(video_speed or 1.0), 1.25))
    raw_vid_dur = src_info.get("duration") or 0.0
    vid_dur = (raw_vid_dur / eff_speed) if raw_vid_dur > 0 else 0.0

    aud_dur = probe_video_info(mixed_audio_wav).get("duration") or 0.0
    if vid_dur > 0 and aud_dur > 0:
        target_dur = min(vid_dur, aud_dur)
    else:
        target_dur = vid_dur or aud_dur or duration_sec
    if duration_sec <= 0 and target_dur > 0:
        duration_sec = target_dur

    out_w = 1080
    out_h = 1350 if frame_mode == "ratio_4x5" else 1920
    pts_expr = f"setpts=PTS/{eff_speed:.4f}," if abs(eff_speed - 1.0) > 0.005 else ""
    zoom_val = max(100, min(int(zoom_percent or (104 if anti_reup else 100)), 125))
    crop_ratio = 1.0 / (zoom_val / 100.0) if (anti_reup or zoom_val > 100) else 1.0
    crop_expr = f"crop=iw*{crop_ratio:.3f}:ih*{crop_ratio:.3f}:(iw-iw*{crop_ratio:.3f})/2:(ih-ih*{crop_ratio:.3f})/2," if crop_ratio < 0.999 else ""

    extra_inputs: List[str] = []
    next_idx = 2
    filters = []
    # 1. Tạo khung hình đầu ra (kèm setpts đổi tốc độ nếu video_speed != 1.0)
    if frame_mode in ("fill_crop", "crop_fill", "ratio_4x5"):
        filters.append(f"[0:v]{pts_expr}{crop_expr}scale={out_w}:{out_h}:force_original_aspect_ratio=increase:flags=lanczos,crop={out_w}:{out_h}[base_v]")
    elif frame_mode == "blur_bg":
        bg_w, bg_h = 270, max(320, int(round(out_h / 4)))
        filters.append(f"[0:v]{pts_expr}split=2[bg_src][fg_src]")
        filters.append(
            f"[bg_src]scale={bg_w}:{bg_h}:force_original_aspect_ratio=increase,crop={bg_w}:{bg_h},"
            f"boxblur=8:2,eq=brightness=-0.12,scale={out_w}:{out_h}:flags=bilinear[bg_blur]"
        )
        filters.append(f"[fg_src]{crop_expr}scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=lanczos[fg_fit]")
        filters.append("[bg_blur][fg_fit]overlay=(W-w)/2:(H-h)/2[base_v]")
    else:
        # white_bg (default): nền trắng sạch, giữ nguyên tỷ lệ video gốc bằng Lanczos sắc nét
        filters.append(
            f"[0:v]{pts_expr}{crop_expr}scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:color=white[base_v]"
        )

    cur = "[base_v]"

    # 2. Anti-reup nhẹ tự nhiên (hflip tùy chọn + chỉnh nhẹ màu/độ sáng/tương phản)
    anti_ops = []
    if mirror_video:
        anti_ops.append("hflip")
    if anti_reup:
        eff_br = max(-0.15, min(float(anti_reup_brightness if anti_reup_brightness is not None else 0.02), 0.15))
        eff_ct = max(0.85, min(float(anti_reup_contrast if anti_reup_contrast is not None else 1.04), 1.25))
        eff_sat = max(0.80, min(float(anti_reup_saturation if anti_reup_saturation is not None else 1.07), 1.35))
        anti_ops.append(f"eq=contrast={eff_ct:.2f}:saturation={eff_sat:.2f}:brightness={eff_br:.3f}")
    if anti_ops:
        filters.append(f"{cur}{','.join(anti_ops)}[anti_v]")
        cur = "[anti_v]"

    # 3. Che chữ / phụ đề cũ (hỗ trợ auto_by_aspect, patch_clone vá nền cùng khung, frosted_white, feathered_blur, blur_band, solid_box)
    cover_mode = _resolve_subtitle_cover_mode(subtitle_cover_mode, src_w, src_h)
    if mask_old_sub and cover_mode != "none":
        raw_boxes = [
            dict(b) for b in (mask_boxes or [])
            if isinstance(b, dict) and b.get("y_percent") is not None and b.get("height_percent") is not None
        ]
        # Respect explicit empty list `mask_boxes=[]` (e.g. AI OCR confirmed NO Chinese subtitles -> leave clean frame)
        if not raw_boxes and mask_boxes is None:
            raw_boxes = [{
                "x_percent": 0.03,
                "y_percent": mask_y_percent,
                "width_percent": 0.94,
                "height_percent": mask_height_percent,
            }]
        # Auto-attach timed blur cover for Douyin split-screen black Chinese epilogue outro (landscape/square sources)
        if src_w >= src_h and not any(str(b.get("region") or "") == "split_outro" for b in raw_boxes):
            try:
                from reup_studio import subtitle_detector as _sd_outro
                _outro_box = _sd_outro.detect_split_black_outro(source_video, duration_sec=raw_vid_dur or duration_sec, ffmpeg_exe=ffmpeg_exe)
                if _outro_box:
                    spd = float(eff_speed or 1.0)
                    _outro_box["start_sec"] = round(max(0.0, float(_outro_box["start_sec"]) / spd), 2)
                    _outro_box["end_sec"] = round(float(_outro_box["end_sec"]) / spd + 1.0, 2)
                    raw_boxes.append(_outro_box)
            except Exception:
                pass
        if not raw_boxes:
            mask_old_sub = False
        elif cover_mode == "patch_clone":
            # Apply explicit global patch_src override if provided on settings, or auto-pick cleanest background patch on source
            if (
                patch_src_x_percent is not None
                and patch_src_y_percent is not None
                and float(patch_src_x_percent) >= 0.0
                and float(patch_src_y_percent) >= 0.0
            ):
                for rb in raw_boxes:
                    if str(rb.get("region") or "") != "split_outro":
                        rb.setdefault("patch_src_x_percent", float(patch_src_x_percent))
                        rb.setdefault("patch_src_y_percent", float(patch_src_y_percent))
            try:
                from reup_studio import subtitle_detector as _sd_patch
                non_outro = [rb for rb in raw_boxes if str(rb.get("region") or "") != "split_outro"]
                if non_outro:
                    updated_no = _sd_patch.attach_clean_patch_sources(
                        source_video, non_outro, duration_sec=float(raw_vid_dur or duration_sec or 0.0), avoid_boxes=raw_boxes
                    )
                    it_no = iter(updated_no)
                    raw_boxes = [
                        rb if str(rb.get("region") or "") == "split_outro" else next(it_no)
                        for rb in raw_boxes
                    ]
            except Exception:
                pass
    if mask_old_sub and cover_mode != "none":
        if cover_mode == "solid_box":
            op = max(0.1, min(float(mask_bg_opacity or 0.75), 1.0))
            for idx_b, box in enumerate(raw_boxes):
                band_x, band_y, band_w, band_h = _compute_subtitle_mask_rect(
                    src_w, src_h, out_w, out_h, frame_mode, crop_ratio,
                    float(box.get("y_percent") or mask_y_percent),
                    float(box.get("height_percent") or mask_height_percent),
                    mask_x_percent=float(box.get("x_percent") if box.get("x_percent") is not None else 0.03),
                    mask_width_percent=float(box.get("width_percent") if box.get("width_percent") is not None else 0.94),
                    mirror_video=mirror_video,
                )
                s_t = box.get("start_sec")
                e_t = box.get("end_sec")
                en_part = (
                    f":enable='between(t,{float(s_t):.2f},{float(e_t):.2f})'"
                    if (s_t is not None and e_t is not None and float(e_t) > float(s_t))
                    else ""
                )
                out_lbl = f"[masked_v_{idx_b}]"
                filters.append(f"{cur}drawbox=x={band_x}:y={band_y}:w={band_w}:h={band_h}:color=black@{op:.2f}:t=fill{en_part}{out_lbl}")
                cur = out_lbl
        elif cover_mode in ("frosted_white", "feathered_blur", "blur_band", "patch_clone"):
            blur_strength = max(4, min(int(mask_blur_strength or 18), 35))
            if cover_mode == "blur_band":
                feather_px = 4
            elif cover_mode == "patch_clone":
                feather_px = max(6, min(int(mask_feather_px or 12), 16))
            else:
                feather_px = max(6, min(int(mask_feather_px or 16), 96))
            sigma = max(12.0, min(32.0, blur_strength * (0.95 if cover_mode == "frosted_white" else 0.80)))
            frost_op = max(0.10, min(float(mask_frost_opacity or 0.22), 0.70))
            keep = max(0.20, 1.0 - frost_op)
            add_w = min(230.0, 255.0 * frost_op)
            sat_keep = max(0.25, 1.0 - frost_op * 1.1)

            mask_dir = os.path.dirname(ass_path) if ass_path else os.path.dirname(output_mp4)
            os.makedirs(mask_dir, exist_ok=True)
            # Push feather border OUTWARD around the detected box so 100%-opaque center fully hugs glyph top/bottom/sides
            if cover_mode == "blur_band":
                exp_x_pad, exp_y_pad = 0, 0
            elif cover_mode == "patch_clone":
                exp_x_pad = max(6, min(int(round(feather_px * 0.55)), 10))
                exp_y_pad = max(5, min(int(round(feather_px * 0.45)), 8))
            else:
                exp_x_pad = max(8, min(int(round(feather_px * 0.65)), 14))
                exp_y_pad = max(7, min(int(round(feather_px * 0.50)), 12))

            # (ex1, ey1, ew, eh, s_f, e_f, region, sx1, sy1)
            resolved_rects: List[Tuple[int, int, int, int, Optional[float], Optional[float], str, int, int]] = []
            for box in raw_boxes:
                bx, by, bw, bh = _compute_subtitle_mask_rect(
                    src_w, src_h, out_w, out_h, frame_mode, crop_ratio,
                    float(box.get("y_percent") or mask_y_percent),
                    float(box.get("height_percent") or mask_height_percent),
                    mask_x_percent=float(box.get("x_percent") if box.get("x_percent") is not None else 0.03),
                    mask_width_percent=float(box.get("width_percent") if box.get("width_percent") is not None else 0.94),
                    mirror_video=mirror_video,
                )
                ex1 = max(0, (bx - exp_x_pad) & ~1)
                ey1 = max(0, (by - exp_y_pad) & ~1)
                ex2 = min(out_w, (bx + bw + exp_x_pad + 1) & ~1)
                ey2 = min(out_h, (by + bh + exp_y_pad + 1) & ~1)
                ew = max(32, (ex2 - ex1) & ~1)
                eh = max(32, (ey2 - ey1) & ~1)
                if ex1 + ew > out_w:
                    ex1 = max(0, (out_w - ew) & ~1)
                if ey1 + eh > out_h:
                    ey1 = max(0, (out_h - eh) & ~1)
                sx1, sy1 = ex1, ey1
                reg_name = str(box.get("region") or "bottom_sub").lower()
                if cover_mode == "patch_clone" and reg_name != "split_outro":
                    sx1, sy1 = _compute_patch_source_rect(
                        src_w, src_h, out_w, out_h, frame_mode, crop_ratio,
                        ex1, ey1, ew, eh,
                        patch_src_x_percent=box.get("patch_src_x_percent"),
                        patch_src_y_percent=box.get("patch_src_y_percent"),
                        mirror_video=mirror_video,
                    )
                s_v = box.get("start_sec")
                e_v = box.get("end_sec")
                s_f = float(s_v) if (s_v is not None and e_v is not None and float(e_v) > float(s_v)) else None
                e_f = float(e_v) if s_f is not None else None
                resolved_rects.append((ex1, ey1, ew, eh, s_f, e_f, reg_name, sx1, sy1))

            # Compress N (>=2) timed subtitle tracks inside the main subtitle strip into 1 Cropped Timeline Alpha Matte
            timed_cands = [r for r in resolved_rects if r[4] is not None and r[5] is not None and r[6] != "split_outro"]
            timeline_band: List[Tuple[int, int, int, int, float, float]] = []
            outlier_rects: List[Tuple[int, int, int, int, Optional[float], Optional[float], str, int, int]] = []
            band_patch_src: Optional[Tuple[int, int]] = None
            if len(timed_cands) >= 2:
                y_centers = sorted(r[1] + r[3] * 0.5 for r in timed_cands)
                med_yc = y_centers[len(y_centers) // 2]
                band_set: List[Tuple[int, int, int, int, Optional[float], Optional[float], str, int, int]] = []
                for r in resolved_rects:
                    yc = r[1] + r[3] * 0.5
                    if r[4] is not None and r[5] is not None and r[6] != "split_outro" and abs(yc - med_yc) <= (out_h * 0.16) and r[3] <= (out_h * 0.30):
                        band_set.append(r)
                    else:
                        outlier_rects.append(r)
                can_single_band = len(band_set) >= 2
                if can_single_band and cover_mode == "patch_clone":
                    # Single-pass union crop only works cleanly when all tracks share one coherent vertical/horizontal offset inside foreground
                    ux0 = min(r[0] for r in band_set) & ~1
                    uy0 = min(r[1] for r in band_set) & ~1
                    ux1 = min(out_w, max(r[0] + r[2] for r in band_set) + 1) & ~1
                    uy1 = min(out_h, max(r[1] + r[3] for r in band_set) + 1) & ~1
                    uw0 = max(32, (ux1 - ux0) & ~1)
                    uh0 = max(32, (uy1 - uy0) & ~1)
                    dxs = sorted(r[7] - r[0] for r in band_set)
                    dys = sorted(r[8] - r[1] for r in band_set)
                    med_dx = dxs[len(dxs) // 2]
                    med_dy = dys[len(dys) // 2]
                    fg_x0, fg_y0, fg_w, fg_h = compute_canvas_layout(src_w, src_h, out_w, out_h, frame_mode)
                    fg_l = max(0, int(round(fg_x0)) + 2)
                    fg_t = max(0, int(round(fg_y0)) + 2)
                    fg_r = min(out_w, int(round(fg_x0 + fg_w)) - 2)
                    fg_b = min(out_h, int(round(fg_y0 + fg_h)) - 2)
                    cand_sx = max(fg_l, min(max(fg_l, fg_r - uw0), ux0 + med_dx)) & ~1
                    cand_sy = max(fg_t, min(max(fg_t, fg_b - uh0), uy0 + med_dy)) & ~1
                    coherent = (
                        (max(ux0, cand_sx) >= min(ux0 + uw0, cand_sx + uw0) or max(uy0, cand_sy) >= min(uy0 + uh0, cand_sy + uh0))
                        and all(
                            abs((cand_sx - ux0) - (r[7] - r[0])) <= 16
                            and abs((cand_sy - uy0) - (r[8] - r[1])) <= 16
                            for r in band_set
                        )
                    )
                    if coherent:
                        band_patch_src = (cand_sx, cand_sy)
                    else:
                        # Group / render tracks individually so each narrow or custom White Box copies its exact target coordinates
                        can_single_band = False
                        outlier_rects = list(resolved_rects)
                if can_single_band:
                    timeline_band = [(r[0], r[1], r[2], r[3], float(r[4]), float(r[5])) for r in band_set]
                else:
                    outlier_rects = list(resolved_rects)
            else:
                outlier_rects = list(resolved_rects)

            def _cropped_patch_or_blur_filter(src_lbl: str, tx: int, ty: int, tw: int, th: int, out_blur_lbl: str, *, sx: int = 0, sy: int = 0, reg_name: str = "bottom_sub") -> str:
                tx = max(0, tx & ~1)
                ty = max(0, ty & ~1)
                tw = max(32, tw & ~1)
                th = max(32, th & ~1)
                if cover_mode == "patch_clone" and reg_name != "split_outro":
                    csx = max(0, min(out_w - tw, sx & ~1))
                    csy = max(0, min(out_h - th, sy & ~1))
                    return f"{src_lbl}crop={tw}:{th}:{csx}:{csy},format=rgba{out_blur_lbl}"
                pad_ctx = 40
                px0 = max(0, (tx - pad_ctx) & ~1)
                py0 = max(0, (ty - pad_ctx) & ~1)
                px1 = min(out_w, (tx + tw + pad_ctx + 1) & ~1)
                py1 = min(out_h, (ty + th + pad_ctx + 1) & ~1)
                pw = max(32, (px1 - px0) & ~1)
                ph = max(32, (py1 - py0) & ~1)
                dw = max(96, (pw // 4) & ~1)
                dh = max(72, (ph // 4) & ~1)
                loc_sigma = min(sigma, max(2.0, min(dw, dh) * 0.18))
                cx_off = max(0, min(pw - tw, (tx - px0) & ~1))
                cy_off = max(0, min(ph - th, (ty - py0) & ~1))
                if cover_mode == "blur_band":
                    return (
                        f"{src_lbl}crop={pw}:{ph}:{px0}:{py0},scale={dw}:{dh},boxblur=3:2,"
                        f"scale={pw}:{ph}:flags=bilinear,crop={tw}:{th}:{cx_off}:{cy_off},eq=brightness=-0.22,format=rgba{out_blur_lbl}"
                    )
                chain = (
                    f"{src_lbl}crop={pw}:{ph}:{px0}:{py0},scale={dw}:{dh},gblur=sigma={loc_sigma:.1f},"
                    f"scale={pw}:{ph}:flags=bicubic,crop={tw}:{th}:{cx_off}:{cy_off}"
                )
                if cover_mode == "frosted_white":
                    chain += (
                        f",eq=saturation={sat_keep:.2f}:contrast=0.90,"
                        f"format=rgb24,lutrgb=r='val*{keep:.3f}+{add_w:.1f}':g='val*{keep:.3f}+{add_w:.1f}':b='val*{keep:.3f}+{add_w:.1f}'"
                    )
                return f"{chain},format=rgba{out_blur_lbl}"

            n_blur_consumers = (1 if timeline_band else 0) + len(outlier_rects)
            split_targets = ["[cur_unblurred]"] + [f"[blur_src_{k}]" for k in range(n_blur_consumers)]
            filters.append(f"{cur}split={len(split_targets)}{''.join(split_targets)}")
            cur = "[cur_unblurred]"
            blur_src_idx = 0
            loop_dur = max(2.0, float(target_dur or duration_sec or 10.0) + 2.0)

            if timeline_band:
                ux, uy, uw, uh, ffconcat_path = _build_timeline_alpha_matte_band(
                    timeline_band,
                    out_w=out_w,
                    out_h=out_h,
                    feather_px=feather_px,
                    target_dur=loop_dur,
                    mask_dir=mask_dir,
                    band_id=0,
                )
                b_src = f"[blur_src_{blur_src_idx}]"
                blur_src_idx += 1
                bsx, bsy = band_patch_src if band_patch_src is not None else (ux, uy)
                filters.append(_cropped_patch_or_blur_filter(b_src, ux, uy, uw, uh, "[tblur_0]", sx=bsx, sy=bsy))
                extra_inputs.extend(["-f", "concat", "-safe", "0", "-i", ffconcat_path])
                tmatte_in = f"[{next_idx}:v]"
                next_idx += 1
                filters.append(f"{tmatte_in}fps=30,format=gray[tmatte_0]")
                filters.append("[tblur_0][tmatte_0]alphamerge[tpatch_0]")
                filters.append(f"{cur}[tpatch_0]overlay={ux}:{uy}:shortest=0:eof_action=pass[masked_t0]")
                cur = "[masked_t0]"

            if outlier_rects:
                size_counts: Dict[Tuple[int, int], int] = {}
                for r in outlier_rects:
                    size_counts[(r[2], r[3])] = size_counts.get((r[2], r[3]), 0) + 1
                mask_stream_pool: Dict[Tuple[int, int], List[str]] = {}
                if cover_mode != "blur_band":
                    for (ew, eh), cnt in size_counts.items():
                        mpng = os.path.join(mask_dir, f"feather_mask_{ew}x{eh}_{feather_px}.png")
                        _create_feathered_alpha_mask_png(ew, eh, feather_px, mpng)
                        extra_inputs.extend(["-loop", "1", "-framerate", "30", "-t", f"{loop_dur:.2f}", "-i", mpng])
                        raw_lbl = f"[{next_idx}:v]"
                        next_idx += 1
                        if cnt == 1:
                            lbl = f"[fmask_{ew}x{eh}_0]"
                            filters.append(f"{raw_lbl}format=gray{lbl}")
                            mask_stream_pool[(ew, eh)] = [lbl]
                        else:
                            split_lbls = [f"[fmask_{ew}x{eh}_{k}]" for k in range(cnt)]
                            filters.append(f"{raw_lbl}format=gray,split={cnt}{''.join(split_lbls)}")
                            mask_stream_pool[(ew, eh)] = split_lbls

                for idx_b, (ex1, ey1, ew, eh, s_t, e_t, reg_n, sx1, sy1) in enumerate(outlier_rects):
                    en_ov = (
                        f":enable='between(t,{float(s_t):.2f},{float(e_t):.2f})'"
                        if (s_t is not None and e_t is not None and float(e_t) > float(s_t))
                        else ""
                    )
                    b_src = f"[blur_src_{blur_src_idx}]"
                    blur_src_idx += 1
                    f_lbl = f"[fblur_{idx_b}]"
                    out_lbl = f"[masked_v_{idx_b}]"
                    filters.append(_cropped_patch_or_blur_filter(b_src, ex1, ey1, ew, eh, f_lbl, sx=sx1, sy=sy1, reg_name=reg_n))
                    if cover_mode == "blur_band":
                        filters.append(f"{cur}{f_lbl}overlay={ex1}:{ey1}{en_ov}{out_lbl}")
                    else:
                        p_lbl = f"[fpatch_{idx_b}]"
                        mask_in = mask_stream_pool[(ew, eh)].pop(0)
                        filters.append(f"{f_lbl}{mask_in}alphamerge{p_lbl}")
                        filters.append(f"{cur}{p_lbl}overlay={ex1}:{ey1}:shortest=0{en_ov}{out_lbl}")
                    cur = out_lbl

    # 4. Chuẩn bị input phụ (meme overlays + logo)
    for idx_m, m in enumerate(meme_inserts or []):
        vis_p = m.get("visual_path")
        if not vis_p or not os.path.exists(vis_p):
            continue
        is_gif = vis_p.lower().endswith(".gif")
        if is_gif:
            extra_inputs.extend(["-ignore_loop", "0", "-i", vis_p])
        else:
            extra_inputs.extend(["-stream_loop", "-1", "-i", vis_p])
        m_in = f"[{next_idx}:v]"
        next_idx += 1
        st = max(0.0, float(m.get("time_sec") or 0.0))
        en = st + max(0.8, float(m.get("duration_sec") or 2.2))
        pos = str(m.get("position") or "bottom_center")
        if pos == "top_right":
            xy = "W-w-40:180"
        elif pos == "center":
            xy = "(W-w)/2:(H-h)/2"
        else:
            xy = f"(W-w)/2:{int(out_h * 0.62)}"
        m_lbl = f"[meme_v_{idx_m}]"
        out_lbl = f"[after_meme_{idx_m}]"
        filters.append(f"{m_in}scale=360:-2:flags=bilinear{m_lbl}")
        filters.append(f"{cur}{m_lbl}overlay={xy}:enable='between(t,{st:.2f},{en:.2f})':eof_action=pass{out_lbl}")
        cur = out_lbl

    import watermark_helper

    eff_wm_text_color = watermark_text_color
    if frame_mode == "white_bg" and str(eff_wm_text_color or "").strip().upper() in ("", "#FFFFFF", "WHITE"):
        eff_wm_text_color = "#111827"

    wm_inputs, wm_filters, cur, next_idx = watermark_helper.build_watermark_filters(
        cur,
        next_idx,
        canvas_w=out_w,
        canvas_h=out_h,
        logo_path=logo_path,
        watermark_text=watermark_text,
        opacity=logo_opacity,
        position=watermark_position,
        logo_size=watermark_logo_size,
        text_size=watermark_text_size,
        text_color=eff_wm_text_color,
        circle_logo=watermark_circle_logo,
        center_watermark=watermark_center_enabled,
        center_opacity=watermark_center_opacity,
    )
    extra_inputs.extend(wm_inputs)
    filters.extend(wm_filters)

    # 5. Burn-in phụ đề ASS mới
    escaped_ass = _escape_ffmpeg_sub_path(ass_path)
    filters.append(f"{cur}subtitles='{escaped_ass}'[outv]")

    encoder = detect_best_encoder(ffmpeg_exe)

    def _build_enc_args(enc: str) -> List[str]:
        args = ["-c:v", enc]
        if enc == "libx264":
            args.extend(["-preset", "fast", "-crf", "18"])
        elif enc == "h264_nvenc":
            args.extend(["-preset", "fast", "-cq", "19"])
        elif enc == "h264_qsv":
            args.extend(["-preset", "fast", "-global_quality", "19"])
        elif enc == "h264_amf":
            args.extend(["-quality", "speed"])
        return args

    # target_dur & duration_sec already resolved before Section 3 above so loop inputs know stream length
    filter_str = ";".join(filters)
    if len(filters) > 10 or len(filter_str) > 1500:
        script_dir = os.path.dirname(ass_path) if ass_path else os.path.dirname(output_mp4)
        os.makedirs(script_dir, exist_ok=True)
        filter_script_path = os.path.join(script_dir, "ffmpeg_filter.txt")
        with open(filter_script_path, "w", encoding="utf-8") as ff_f:
            ff_f.write(filter_str)
        fc_args = ["-filter_complex_script", filter_script_path]
    else:
        fc_args = ["-filter_complex", filter_str]

    def _run_ffmpeg_encode(use_encoder: str, use_hwaccel: bool) -> None:
        hw_in_args = ["-hwaccel", "cuda"] if use_hwaccel else []
        cmd = [
            ffmpeg_exe, "-y", "-nostdin",
        ] + hw_in_args + [
            "-i", source_video,
            "-i", mixed_audio_wav,
        ] + extra_inputs + fc_args + [
            "-map", "[outv]",
            "-map", "1:a",
            "-map_metadata", "-1",
        ] + _build_enc_args(use_encoder) + [
            "-r", "30",
            "-pix_fmt", "yuv420p",
            "-colorspace", "bt709",
            "-color_trc", "bt709",
            "-color_primaries", "bt709",
            "-c:a", "aac", "-b:a", "192k",
        ]
        if target_dur > 0:
            cmd.extend(["-t", f"{target_dur:.2f}"])
        cmd.append(output_mp4)

        mode_lbl = f"{use_encoder} (GPU CUDA)" if use_hwaccel else (f"{use_encoder} (GPU)" if use_encoder != "libx264" else "libx264 (CPU)")
        default_tracker.log(f"🎞️ [Encoder] Đang render bằng {mode_lbl}")

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        default_tracker.register_process(proc)
        tail_lines = []
        start_ts = time.monotonic()
        last_ui_pct = 80
        try:
            while True:
                default_tracker.check_cancelled()
                line = proc.stderr.readline() if proc.stderr else ""
                if line:
                    s_line = line.strip()
                    if s_line:
                        tail_lines.append(s_line)
                        if len(tail_lines) > 20:
                            tail_lines.pop(0)
                        if duration_sec > 0:
                            m_t = re.search(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", s_line)
                            if m_t:
                                cur_s = int(m_t.group(1)) * 3600 + int(m_t.group(2)) * 60 + float(m_t.group(3))
                                pct = min(95, 80 + int((cur_s / duration_sec) * 15))
                                if pct > last_ui_pct:
                                    last_ui_pct = pct
                                    default_tracker.update_progress(pct, f"FFmpeg đang dựng video ({cur_s:.0f}s/{duration_sec:.0f}s)...")
                else:
                    if proc.poll() is not None:
                        break
                    if time.monotonic() - start_ts > max(900, int(duration_sec * 4)):
                        proc.kill()
                        raise RuntimeError("FFmpeg render Reup quá thời gian cho phép.")
                    time.sleep(0.1)

            if proc.returncode != 0:
                raise RuntimeError(f"FFmpeg render Reup lỗi ({proc.returncode}): {' | '.join(tail_lines[-6:])}")
        finally:
            default_tracker.unregister_process(proc)

    try:
        _run_ffmpeg_encode(encoder, encoder == "h264_nvenc")
    except Exception as hw_err:
        if encoder != "libx264":
            default_tracker.log(f"⚠️ Encoder {encoder} gặp lỗi ({hw_err}), tự fallback về libx264 (CPU)...", level="WARN")
            _run_ffmpeg_encode("libx264", False)
        else:
            raise

    return output_mp4


def _find_valid_cached_source(work_dir: str) -> Optional[str]:
    """Return an existing non-empty, probe-valid source media file in work_dir, if any."""
    if not work_dir or not os.path.isdir(work_dir):
        return None
    try:
        candidates = sorted(
            name
            for name in os.listdir(work_dir)
            if name.startswith("source.")
            and not name.endswith((".part", ".ytdl", ".tmp", ".json", ".txt", ".ass", ".wav"))
        )
    except OSError:
        return None
    for name in candidates:
        path = os.path.join(work_dir, name)
        try:
            if not os.path.isfile(path) or os.path.getsize(path) <= 0:
                continue
            info = probe_video_info(path)
            if float(info.get("duration") or 0.0) > 0.0:
                return path
        except Exception:
            continue
    return None


def _extract_platform_video_id(source_url: str) -> str:
    raw = str(source_url or "").strip()
    m_dy = re.search(r"/video/(\d+)", raw)
    if m_dy:
        return m_dy.group(1)
    m_modal = re.search(r"[?&]modal_id=(\d+)", raw)
    if m_modal:
        return m_modal.group(1)
    m_bv = re.search(r"(BV[0-9A-Za-z]+)", raw)
    if m_bv:
        return m_bv.group(1)
    return ""


def _url_cache_meta_path(source_url: str) -> str:
    clean = normalize_video_url(source_url) or str(source_url or "").strip()
    digest = hashlib.sha256(clean.encode("utf-8", errors="ignore")).hexdigest()[:16]
    return os.path.join(REUP_WORK_DIR, "_url_cache", f"{digest}.json")


def _find_cached_source_for_url(source_url: str) -> Optional[str]:
    meta_path = _url_cache_meta_path(source_url)
    if not os.path.isfile(meta_path):
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        cand = str((data or {}).get("source_video") or "").strip()
        if not cand or not os.path.isfile(cand) or os.path.getsize(cand) <= 10240:
            return None
        expected_vid = _extract_platform_video_id(source_url)
        cached_vid = str((data or {}).get("verified_video_id") or "").strip()
        if expected_vid and cached_vid and cached_vid != expected_vid:
            return None
        info = probe_video_info(cand)
        if float(info.get("duration") or 0.0) <= 0.0:
            return None
        # Reject suspiciously silent cached files for platforms that should carry narration/audio
        if _detect_platform_from_url(source_url) in ("Douyin", "Bilibili") and ("has_audio" in info and not info.get("has_audio")):
            return None
        return cand
    except Exception:
        return None


def _save_cached_source_for_url(source_url: str, source_video: str, *, verified_video_id: str = "") -> None:
    if not source_url or not source_video or not os.path.isfile(source_video):
        return
    try:
        if os.path.getsize(source_video) <= 10240:
            return
        info = probe_video_info(source_video)
        if _detect_platform_from_url(source_url) in ("Douyin", "Bilibili") and ("has_audio" in info and not info.get("has_audio")):
            return
        meta_path = _url_cache_meta_path(source_url)
        payload = {
            "url": normalize_video_url(source_url) or str(source_url).strip(),
            "verified_video_id": verified_video_id or _extract_platform_video_id(source_url),
            "has_audio": bool(info.get("has_audio")),
            "source_video": os.path.abspath(source_video),
            "saved_at": int(time.time()),
        }
        _atomic_write_text(meta_path, json.dumps(payload, ensure_ascii=False, indent=2))
    except Exception:
        pass


def run_reup_pipeline(
    source_url: str,
    voice: Optional[str] = None,
    rate: Optional[str] = None,
    translation_mode: Optional[str] = None,
    frame_mode: Optional[str] = None,
    mask_old_sub: Optional[bool] = None,
    anti_reup: Optional[bool] = None,
    mirror_video: Optional[bool] = None,
    original_volume: Optional[float] = None,
    custom_prompt: str = "",
    output_filename: str = "",
    browser_cookies: str = "",
    bgm_choice: Optional[str] = None,
    custom_cookies: str = "",
    work_dir: str = "",
    stage_cb: Optional[Callable[[str, Optional[str]], None]] = None,
    reup_settings: Optional[Dict] = None,
    profile_slug: str = "default",
    profile_name: str = "",
    log_cb: Optional[Callable[[str, Optional[int], Optional[str]], None]] = None,
) -> Dict:
    """Chạy trọn vẹn quy trình Reup 1 video từ URL theo Reup Settings độc lập (hỗ trợ Profile & Dynamic OCR)."""
    import reup_settings as rs_mod

    def _emit_log(msg: str, progress: Optional[int] = None, step_msg: Optional[str] = None, level: str = "INFO") -> None:
        default_tracker.log(msg, level=level)
        if log_cb:
            try:
                log_cb(msg, progress, step_msg)
            except Exception:
                pass

    cfg = rs_mod.merge_with_defaults(reup_settings if reup_settings is not None else rs_mod.load_profile_reup_settings(profile_slug))
    if voice is not None:
        cfg["voice"] = voice
    if rate is not None:
        cfg["rate"] = rate
    if translation_mode is not None:
        cfg["translation_mode"] = translation_mode
    if frame_mode is not None:
        cfg["frame_mode"] = frame_mode
    if mask_old_sub is not None:
        cfg["mask_old_sub"] = bool(mask_old_sub)
    if anti_reup is not None:
        cfg["anti_reup"] = bool(anti_reup)
    if mirror_video is not None:
        cfg["mirror_video"] = bool(mirror_video)
    if original_volume is not None:
        cfg["original_volume"] = float(original_volume)
    if bgm_choice is not None:
        cfg["bgm_choice"] = bgm_choice

    voice = str(cfg["voice"])
    rate = str(cfg["rate"])
    translation_mode = str(cfg["translation_mode"])
    frame_mode = str(cfg["frame_mode"])
    mask_old_sub = bool(cfg["mask_old_sub"])
    anti_reup = bool(cfg["anti_reup"])
    mirror_video = bool(cfg["mirror_video"])
    original_volume = float(cfg["original_volume"])
    bgm_choice = str(cfg["bgm_choice"])

    if work_dir:
        work_dir = os.path.abspath(work_dir)
        job_slug = os.path.basename(os.path.normpath(work_dir)) or f"reup_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    else:
        job_slug = f"reup_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        work_dir = os.path.join(REUP_WORK_DIR, job_slug)
    os.makedirs(work_dir, exist_ok=True)
    os.makedirs(FINAL_DIR, exist_ok=True)

    _emit_log(
        f"⚙️ [Profile={profile_slug}] Voice={voice} | Tone={translation_mode} | Frame={frame_mode} | "
        f"OCR={cfg.get('ocr_tracking_mode', 'dynamic_sub_only')} | SubPos={cfg.get('subtitle_position_mode', 'at_old_sub')}",
        progress=10,
    )

    source_video = _find_valid_cached_source(work_dir) or _find_cached_source_for_url(source_url)
    if source_video:
        default_tracker.start_step("script", f"Tái sử dụng video nguồn đã tải sẵn ({os.path.basename(source_video)})...", percent=18)
        _emit_log(f"📦 [Cache] Tái sử dụng video nguồn hợp lệ: {source_video}", progress=18, step_msg="Đã nạp video từ cache")
        if stage_cb:
            stage_cb("downloaded", source_video)
    else:
        default_tracker.start_step("script", f"Đang tải video nguồn từ link: {source_url[:60]}...", percent=8)
        _emit_log(f"🌐 [Download] Bắt đầu tải nguồn: {source_url}", progress=12, step_msg="Đang tải video nguồn...")
        if stage_cb:
            stage_cb("downloading", None)
        source_video = download_video_from_url(
            source_url,
            work_dir,
            browser_cookies=browser_cookies,
            custom_cookies=custom_cookies,
            log_cb=lambda m: _emit_log(m),
            progress_cb=lambda pct, smsg: _emit_log(smsg, progress=pct, step_msg=smsg),
        )
        _save_cached_source_for_url(source_url, source_video, verified_video_id=_extract_platform_video_id(source_url))
        if stage_cb:
            stage_cb("downloaded", source_video)

    vinfo = probe_video_info(source_video)
    dur_sec = vinfo.get("duration") or 0.0
    _emit_log(
        f"🎬 [Nguồn OK] {vinfo.get('width', 0)}x{vinfo.get('height', 0)} | {dur_sec:.1f}s | has_audio={vinfo.get('has_audio')} | dir={os.path.basename(work_dir)}",
        progress=24,
        step_msg=f"Đã tải xong ({dur_sec:.0f}s)",
    )

    # Extract preview_frame.jpg early so Reup Editor always has source preview frame
    preview_frame_path = os.path.join(work_dir, "preview_frame.jpg")
    try:
        from reup_studio.service import _extract_preview_frame
        preview_frame_path = _extract_preview_frame(get_ffmpeg_exe(), source_video, preview_frame_path, float(dur_sec or 0.0))
    except Exception:
        preview_frame_path = ""

    if stage_cb:
        stage_cb("processing", source_video)

    default_tracker.start_step("cards", "Gemini AI đang nghe bóc thoại & dịch/viết lại kịch bản...", percent=28)
    _emit_log(f"🧠 [AI Script] Bóc thoại & dịch theo tone `{translation_mode}`...", progress=30, step_msg="Đang bóc thoại & dịch kịch bản...")
    multi_voice_enabled = bool(cfg.get("multi_voice_enabled", False))
    align_to_audio_onsets = bool(cfg.get("align_to_audio_onsets", True))
    voice_role_map = cfg.get("voice_role_map") if isinstance(cfg.get("voice_role_map"), dict) else None
    script_data = extract_and_translate_segments(
        source_video,
        work_dir,
        translation_mode=translation_mode,
        custom_prompt=custom_prompt,
        duration_sec=dur_sec,
        progress_cb=lambda pct, smsg: _emit_log(smsg, progress=pct, step_msg=smsg),
        log_cb=lambda m: _emit_log(m),
        multi_voice_enabled=multi_voice_enabled,
        align_to_audio_onsets=align_to_audio_onsets,
        profile_slug=str(profile_slug or ""),
    )
    default_tracker.finish_step("script")
    default_tracker.finish_step("cards")

    segments_in = list(script_data.get("segments", []))
    _emit_log(f"✍️ [AI Script OK] Bóc được {len(segments_in)} câu thoại | Title: {script_data.get('video_title', '')[:60]}", progress=45)
    if cfg.get("enable_voice_cta") and cfg.get("voice_cta_text"):
        last_end = max((int(s.get("end_ms") or 0) for s in segments_in), default=0)
        segments_in.append({
            "start_ms": last_end + 300,
            "end_ms": last_end + 4000,
            "vi_text": str(cfg["voice_cta_text"]).strip(),
            "original_text": "[CTA]",
        })

    orig_dur_sec = float(dur_sec or 0.0)
    eff_speed = max(0.85, min(float(cfg.get("video_speed", 1.04) if anti_reup else (cfg.get("video_speed") or 1.0)), 1.25))
    segments_for_tts, _, dur_sec, eff_orig_audio = scale_timeline_for_video_speed(
        segments_in,
        [],
        duration_sec=orig_dur_sec,
        original_audio_wav=script_data.get("original_audio_wav", ""),
        work_dir=work_dir,
        video_speed=eff_speed,
        original_volume=original_volume,
    )

    default_tracker.start_step("tts", f"Đang lồng tiếng ({voice}) cho {len(segments_for_tts)} câu...", percent=48)
    _emit_log(f"🎙️ [TTS] Lồng tiếng giọng `{voice}` cho {len(segments_for_tts)} câu (speed={eff_speed:.2f}x)...", progress=50, step_msg=f"Đang đọc TTS {len(segments_for_tts)} câu...")

    def _on_tts_sentence(done_cnt: int, total_cnt: int, seg_idx: int, text: str, elapsed: float) -> None:
        preview = (text[:48] + "…") if len(text) > 48 else text
        pct = 50 + int((done_cnt / max(1, total_cnt)) * 14)
        _emit_log(
            f'🎙️ [TTS {done_cnt}/{total_cnt}] Xong câu #{seg_idx} ({elapsed:.1f}s): "{preview}"',
            progress=pct,
            step_msg=f"Đang đọc TTS {done_cnt}/{total_cnt} câu...",
        )

    enriched_segs = synthesize_reup_tts(
        segments_for_tts,
        work_dir,
        voice=voice,
        rate=rate,
        auto_fit_speed=bool(cfg.get("auto_fit_speed", True)),
        max_fit_speed=float(cfg.get("max_fit_speed", 1.6)),
        on_segment_done=_on_tts_sentence,
        on_log=lambda m: _emit_log(m),
        translation_mode=translation_mode,
        multi_voice_enabled=multi_voice_enabled,
        voice_role_map=voice_role_map,
        video_duration_ms=int(float(dur_sec or 0.0) * 1000),
    )
    if not enriched_segs:
        raise RuntimeError("Không tạo được đoạn giọng đọc nào từ kịch bản Reup.")
    default_tracker.finish_step("tts")
    _emit_log(f"✅ [TTS OK] Tạo xong {len(enriched_segs)} đoạn audio.", progress=64)

    meme_inserts = resolve_reup_memes(cfg, enriched_segs, dur_sec)

    bgm_sel: Optional[Dict[str, Any]] = None
    bgm_file_override: Optional[str] = None
    if str(bgm_choice or "none").strip().lower() != "none" and float(cfg.get("bgm_volume", 0.15)) > 0:
        try:
            import bgm_drive_sync
            bgm_sel = bgm_drive_sync.select_bgm_for_script(
                bgm_choice=bgm_choice,
                title=str(script_data.get("video_title") or ""),
                caption=str(script_data.get("video_caption") or ""),
                story_context=str(script_data.get("story_context") or ""),
                segments=enriched_segs,
                translation_mode=translation_mode,
                profile_slug=str(profile_slug or "default"),
                script_bgm_mood=script_data.get("bgm_mood"),
                script_bgm_reason=str(script_data.get("bgm_reason") or ""),
            )
            if bgm_sel and bgm_sel.get("path"):
                bgm_file_override = bgm_sel["path"]
                cat_lbl = bgm_drive_sync.BGM_CATEGORY_LABELS.get(bgm_sel.get("category") or "", bgm_sel.get("category") or "bgm")
                _emit_log(
                    f"🎵 [AI BGM] Mood={bgm_sel.get('mood_tags')} ({bgm_sel.get('reason')}) → Chọn: [{cat_lbl}] {bgm_sel.get('display_name')}",
                    progress=65,
                )
        except Exception as bgm_exc:
            _emit_log(f"⚠️ [AI BGM] Lỗi chọn nhạc theo concept ({bgm_exc}), dùng fallback.", level="WARN")

    default_tracker.start_step("audio", "Đang trộn 3 kênh âm thanh, nhạc nền & Meme...", percent=65)
    mixed_wav = os.path.join(work_dir, "mixed_reup.wav")
    mix_reup_audio(
        enriched_segs,
        eff_orig_audio,
        mixed_wav,
        video_duration_ms=int(dur_sec * 1000),
        original_volume=original_volume,
        tts_volume=float(cfg.get("tts_volume", 1.0)),
        bgm_volume=float(cfg.get("bgm_volume", 0.15)),
        ducking_db=float(cfg.get("ducking_db", -8.0)),
        bgm_choice=bgm_choice,
        meme_inserts=meme_inserts,
        meme_volume=float(cfg.get("meme_volume", 0.85)),
        bgm_file_override=bgm_file_override,
    )
    default_tracker.finish_step("audio")

    default_tracker.start_step("composite", "FFmpeg đang dựng khung hình, AI OCR che chữ cũ, meme & burn phụ đề...", percent=80)
    mask_mode = str(cfg.get("mask_mode") or ("auto_ocr" if cfg.get("auto_detect_sub_box", True) else "manual")).lower()
    detected_band: Dict = {}
    detected_boxes: List[Dict] = []
    dynamic_tracks: List[Dict] = []
    if mask_old_sub and mask_mode != "manual" and cfg.get("auto_detect_sub_box", True) and str(cfg.get("subtitle_cover_mode", "blur_band")) != "none":
        try:
            from reup_studio.subtitle_detector import detect_subtitle_band
            det = detect_subtitle_band(
                source_video,
                work_dir,
                duration_sec=orig_dur_sec,
                ocr_engine=str(cfg.get("ocr_engine") or "auto"),
                ffmpeg_exe=get_ffmpeg_exe(),
                segments=enriched_segs,
                tracking_mode=str(cfg.get("ocr_tracking_mode") or "static_sub_only"),
                ignore_watermarks=bool(cfg.get("mask_ignore_watermarks", True)),
                max_sub_height_percent=float(cfg.get("mask_max_height_percent", 0.09)),
                src_w=int(vinfo.get("width") or 0),
                src_h=int(vinfo.get("height") or 0),
            )
            detected_band = det
            if det.get("detected"):
                detected_boxes = list(det.get("mask_boxes") or [])
                dynamic_tracks = list(det.get("dynamic_mask_tracks") or [])
                if det.get("mask_y_percent") is not None:
                    cfg["mask_y_percent"] = float(det["mask_y_percent"])
                    cfg["mask_height_percent"] = float(det["mask_height_percent"])
                _emit_log(
                    f"🎯 [AI OCR] Nguồn={det.get('source')} | {len(dynamic_tracks)} đoạn che động (bỏ qua {det.get('ignored_watermarks_count', 0)} logo góc) | Y={int(cfg['mask_y_percent']*100)}%",
                    progress=82,
                    step_msg=f"Đang render che {len(dynamic_tracks) or len(detected_boxes)} vùng sub...",
                )
            else:
                _emit_log(f"ℹ️ [AI OCR] Không phát hiện dải sub cũ cần che ({det.get('source', 'none')}).", progress=82)
        except Exception as det_exc:
            _emit_log(f"⚠️ AI OCR nhận diện chữ bỏ qua ({det_exc}), dùng tọa độ mặc định.", level="WARN")

    if mask_mode == "manual":
        prof_boxes = [b for b in (cfg.get("manual_mask_boxes") or []) if isinstance(b, dict)]
        render_boxes = prof_boxes or [
            {
                "x_percent": float(cfg.get("mask_x_percent", 0.04)),
                "y_percent": float(cfg.get("mask_y_percent", 0.72)),
                "width_percent": float(cfg.get("mask_width_percent", 0.92)),
                "height_percent": float(cfg.get("mask_height_percent", 0.14)),
                "region": "manual",
            }
        ]
        layout_boxes = render_boxes
    else:
        render_boxes = dynamic_tracks or detected_boxes
        layout_boxes = detected_boxes or dynamic_tracks

    out_w = 1080
    out_h = 1350 if frame_mode == "ratio_4x5" else 1920
    zoom_val = max(100, min(int(cfg.get("zoom_percent") or (104 if anti_reup else 100)), 125))
    crop_ratio = 1.0 / (zoom_val / 100.0) if (anti_reup or zoom_val > 100) else 1.0
    sub_layout = compute_effective_subtitle_layout(
        int(vinfo.get("width") or 1080),
        int(vinfo.get("height") or 1920),
        out_w,
        out_h,
        frame_mode=frame_mode,
        crop_ratio=crop_ratio,
        subtitle_position_mode=str(cfg.get("subtitle_position_mode") or "auto_by_aspect"),
        subtitle_y_percent=float(cfg.get("subtitle_y_percent", 0.76)),
        mask_boxes=layout_boxes,
        mask_y_percent=float(cfg.get("mask_y_percent", 0.76)),
        mask_height_percent=float(cfg.get("mask_height_percent", 0.08)),
        mask_x_percent=float(cfg.get("mask_x_percent", 0.04)),
        mask_width_percent=float(cfg.get("mask_width_percent", 0.92)),
        mirror_video=mirror_video,
        subtitle_font_size=int(cfg.get("subtitle_font_size", 44)),
    )
    if (
        mask_old_sub
        and mask_mode != "manual"
        and str(cfg.get("subtitle_cover_mode", "blur_band")) != "none"
        and bool(cfg.get("qa_verify_ocr_before_render", True))
    ):
        try:
            from reup_studio.subtitle_detector import qa_verify_and_refine_subtitle_mask
            _emit_log("🔍 [AI QA] Tự kiểm tra lại vị trí khung che & chữ Việt trên khung hình xem trước...", progress=79)
            qa_res = qa_verify_and_refine_subtitle_mask(
                source_video,
                work_dir,
                duration_sec=orig_dur_sec,
                src_w=int(vinfo.get("width") or 1080),
                src_h=int(vinfo.get("height") or 1920),
                out_w=out_w,
                out_h=out_h,
                frame_mode=frame_mode,
                crop_ratio=crop_ratio,
                mirror_video=mirror_video,
                subtitle_position_mode=str(cfg.get("subtitle_position_mode") or "auto_by_aspect"),
                subtitle_y_percent=float(cfg.get("subtitle_y_percent", 0.76)),
                subtitle_font_size=int(cfg.get("subtitle_font_size", 44)),
                mask_boxes=layout_boxes,
                dynamic_tracks=dynamic_tracks,
                mask_frost_opacity=float(cfg.get("mask_frost_opacity", 0.22)),
                max_sub_height_percent=float(cfg.get("mask_max_height_percent", 0.09)),
                ignore_watermarks=bool(cfg.get("mask_ignore_watermarks", True)),
                segments=segments_in,
                use_gemini=(str(cfg.get("ocr_engine") or "auto").lower() != "easyocr"),
                use_easyocr=True,
                log_cb=lambda m: _emit_log(m),
            )
            if qa_res.get("healed") and qa_res.get("clear_all_masks"):
                detected_boxes = []
                dynamic_tracks = []
                render_boxes = []
                layout_boxes = []
            elif qa_res.get("healed") and (qa_res.get("mask_boxes") or qa_res.get("dynamic_mask_tracks")):
                if qa_res.get("mask_boxes"):
                    detected_boxes = list(qa_res["mask_boxes"])
                if qa_res.get("clear_dynamic_tracks"):
                    dynamic_tracks = []
                elif qa_res.get("dynamic_mask_tracks"):
                    dynamic_tracks = list(qa_res["dynamic_mask_tracks"])
                render_boxes = dynamic_tracks or detected_boxes
                layout_boxes = detected_boxes or dynamic_tracks
                if qa_res.get("mask_y_percent") is not None:
                    cfg["mask_y_percent"] = float(qa_res["mask_y_percent"])
                    cfg["mask_height_percent"] = float(qa_res["mask_height_percent"])
                    cfg["mask_x_percent"] = float(qa_res["mask_x_percent"] or cfg.get("mask_x_percent", 0.04))
                    cfg["mask_width_percent"] = float(qa_res["mask_width_percent"] or cfg.get("mask_width_percent", 0.92))
                sub_layout = compute_effective_subtitle_layout(
                    int(vinfo.get("width") or 1080),
                    int(vinfo.get("height") or 1920),
                    out_w,
                    out_h,
                    frame_mode=frame_mode,
                    crop_ratio=crop_ratio,
                    subtitle_position_mode=str(cfg.get("subtitle_position_mode") or "auto_by_aspect"),
                    subtitle_y_percent=float(cfg.get("subtitle_y_percent", 0.76)),
                    mask_boxes=layout_boxes,
                    mask_y_percent=float(cfg.get("mask_y_percent", 0.76)),
                    mask_height_percent=float(cfg.get("mask_height_percent", 0.08)),
                    mask_x_percent=float(cfg.get("mask_x_percent", 0.04)),
                    mask_width_percent=float(cfg.get("mask_width_percent", 0.92)),
                    mirror_video=mirror_video,
                    subtitle_font_size=int(cfg.get("subtitle_font_size", 44)),
                )
            else:
                _emit_log(f"✅ [AI QA] Đạt chuẩn ({qa_res.get('qa_reason', 'ok')})")
        except Exception as qa_exc:
            _emit_log(f"⚠️ [AI QA] Bỏ qua bước kiểm tra phụ ({qa_exc})")

    _, scaled_render_boxes, _, _ = scale_timeline_for_video_speed([], render_boxes, video_speed=eff_speed)
    scaled_dyn_tracks = [b for b in scaled_render_boxes if "start_sec" in b and "end_sec" in b]
    ass_path = os.path.join(work_dir, "reup_subs.ass")
    write_reup_ass_subtitles(
        enriched_segs,
        ass_path,
        video_title=script_data.get("video_title", ""),
        subtitles_enabled=bool(cfg.get("subtitles_enabled", True)),
        subtitle_y_percent=float(sub_layout["subtitle_y_percent"]),
        subtitle_font_size=int(cfg.get("subtitle_font_size", 44)),
        subtitle_color=str(cfg.get("subtitle_color", "#FFFFFF")),
        subtitle_outline_color=str(cfg.get("subtitle_outline_color", "#000000")),
        play_res_y=out_h,
        margin_l=int(sub_layout["margin_l"]),
        margin_r=int(sub_layout["margin_r"]),
        subtitle_display_mode=str(cfg.get("subtitle_display_mode") or "progressive_1line"),
        subtitle_max_chars_per_line=int(cfg.get("subtitle_max_chars_per_line") or 30),
        video_title_mode=str(cfg.get("video_title_mode") or "off"),
        dynamic_mask_tracks=scaled_dyn_tracks,
        src_w=int(vinfo.get("width") or 1080),
        src_h=int(vinfo.get("height") or 1920),
        out_w=out_w,
        out_h=out_h,
        frame_mode=frame_mode,
        crop_ratio=crop_ratio,
        mirror_video=mirror_video,
        subtitle_position_mode=str(cfg.get("subtitle_position_mode") or "auto_by_aspect"),
    )
    if not output_filename:
        p_slug = str(profile_slug or "default").strip() or "default"
        try:
            import vault_manager
            p_slug = vault_manager.slugify_profile(p_slug, fallback="default")
            folder_name = vault_manager.build_readable_video_folder_name(
                script_data.get("video_title") or job_slug,
                fallback="reup",
                existing_parent=os.path.join(FINAL_DIR, "reup", p_slug),
            )
            rel_folder, _vf = vault_manager.resolve_vault_output_dir(
                FINAL_DIR, "reup", p_slug, folder_name
            )
            file_base = os.path.basename(rel_folder)
            output_filename = f"{rel_folder}/{file_base}.mp4"
        except Exception:
            output_filename = f"reup/{p_slug}/{job_slug}/{job_slug}.mp4"
    out_mp4 = os.path.join(FINAL_DIR, output_filename)
    out_dir = os.path.dirname(out_mp4)
    os.makedirs(out_dir, exist_ok=True)
    eff_mask_old_sub = bool(mask_old_sub and (mask_mode == "manual" or bool(render_boxes)))
    enc_used = detect_best_encoder(get_ffmpeg_exe())
    if not eff_mask_old_sub and mask_old_sub:
        _emit_log(f"🎞️ [FFmpeg • {enc_used}] Video không có sub Trung gốc -> giữ khung hình sạch (0 hộp che | sub Y={int(sub_layout['subtitle_y_percent']*100)}%): {output_filename}", progress=86)
    else:
        _emit_log(f"🎞️ [FFmpeg • {enc_used}] Dựng MP4 ({len(render_boxes)} hộp che | sub Y={int(sub_layout['subtitle_y_percent']*100)}%): {output_filename}", progress=86)
    import watermark_helper
    eff_profile_slug = str(profile_slug or cfg.get("default_profile_slug") or "default").strip() or "default"
    _eff_logo, _eff_wm_text = watermark_helper.resolve_effective_watermark(
        vault="reup",
        profile_slug=eff_profile_slug,
        use_db=bool(cfg.get("use_db_channel_watermark", True)),
        manual_logo_path=str(cfg.get("logo_path") or ""),
        manual_text=str(cfg.get("watermark_text") or ""),
    )
    render_reup_video(
        source_video=source_video,
        mixed_audio_wav=mixed_wav,
        ass_path=ass_path,
        output_mp4=out_mp4,
        frame_mode=frame_mode,
        mask_old_sub=eff_mask_old_sub,
        anti_reup=anti_reup,
        mirror_video=mirror_video,
        duration_sec=dur_sec,
        video_speed=eff_speed,
        anti_reup_brightness=float(cfg.get("anti_reup_brightness", 0.02)),
        anti_reup_contrast=float(cfg.get("anti_reup_contrast", 1.04)),
        anti_reup_saturation=float(cfg.get("anti_reup_saturation", 1.07)),
        subtitle_cover_mode=str(cfg.get("subtitle_cover_mode", "auto_by_aspect")),
        mask_y_percent=float(cfg.get("mask_y_percent", 0.76)),
        mask_height_percent=float(cfg.get("mask_height_percent", 0.08)),
        mask_bg_opacity=float(cfg.get("mask_bg_opacity", 0.75)),
        mask_blur_strength=int(cfg.get("mask_blur_strength", 18)),
        mask_feather_px=int(cfg.get("mask_feather_px", 16)),
        mask_frost_opacity=float(cfg.get("mask_frost_opacity", 0.22)),
        mask_boxes=scaled_render_boxes,
        patch_src_x_percent=float(cfg.get("patch_src_x_percent")) if str(cfg.get("patch_src_mode") or "auto") == "manual" and float(cfg.get("patch_src_x_percent") or -1.0) >= 0.0 else None,
        patch_src_y_percent=float(cfg.get("patch_src_y_percent")) if str(cfg.get("patch_src_mode") or "auto") == "manual" and float(cfg.get("patch_src_y_percent") or -1.0) >= 0.0 else None,
        zoom_percent=int(cfg.get("zoom_percent", 102)),
        meme_inserts=meme_inserts,
        logo_path=_eff_logo,
        logo_opacity=float(cfg.get("logo_opacity", 0.45)),
        watermark_text=_eff_wm_text,
        watermark_position=str(cfg.get("watermark_position") or "top_right"),
        watermark_text_size=int(cfg.get("watermark_text_size", 56)),
        watermark_logo_size=int(cfg.get("watermark_logo_size", 210)),
        watermark_text_color=str(cfg.get("watermark_text_color") or "#FFFFFF"),
        watermark_circle_logo=bool(cfg.get("watermark_circle_logo", True)),
        watermark_center_enabled=bool(cfg.get("watermark_center_enabled", True)),
        watermark_center_opacity=float(cfg.get("watermark_center_opacity", 0.22)),
    )
    default_tracker.finish_step("composite")

    default_tracker.start_step("export", "Đang đóng gói video Reup, thumbnail & caption SEO...", percent=96)
    thumb_path = os.path.join(out_dir, "thumbnail.jpg")
    thumb_meta: Dict = {}
    cover_style = str(cfg.get("cover_style") or "yellow_pill").lower()
    try:
        if cover_style == "gemini_ai":
            import thumbnail_ai
            thumb_meta = thumbnail_ai.generate_gemini_thumbnail(
                str(script_data.get("video_title") or ""),
                thumb_path,
                video_path=out_mp4,
            )
        else:
            import reup_cover
            thumb_meta = reup_cover.generate_reup_cover(
                out_mp4,
                str(script_data.get("video_title") or ""),
                thumb_path,
                cover_style=cover_style,
                label_position=str(cfg.get("cover_label_position") or "upper"),
                label_bg_color=str(cfg.get("cover_label_bg_color") or "#FFE135"),
                ffmpeg_exe=get_ffmpeg_exe(),
                duration_sec=float(dur_sec or 0.0),
                sanitize_cjk=bool(cfg.get("thumbnail_sanitize_cjk", True)),
                fallback_to_gemini_on_cjk=bool(cfg.get("thumbnail_fallback_gemini_on_cjk", True)),
            )
    except Exception:
        try:
            from reup_studio.service import _extract_preview_frame
            _extract_preview_frame(get_ffmpeg_exe(), out_mp4, thumb_path, float(dur_sec or 0.0))
        except Exception:
            thumb_path = ""

    caption_full = f"{script_data.get('video_caption', '')}\n\n{script_data.get('hashtags', '')}".strip()
    try:
        with open(os.path.join(out_dir, "caption.txt"), "w", encoding="utf-8") as cf:
            cf.write(caption_full)
        if not os.path.exists(os.path.join(out_dir, "meta.json")):
            with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as mf:
                json.dump({
                    "folder": os.path.relpath(out_dir, FINAL_DIR).replace("\\", "/"),
                    "source": "reup",
                    "vault": "reup",
                    "profile_slug": str(profile_slug or "default"),
                    "profile_name": str(profile_name or profile_slug or "default"),
                    "title": str(script_data.get("video_title") or ""),
                    "duration_sec": round(float(dur_sec or 0.0), 2),
                    "video_file": os.path.basename(out_mp4),
                    "thumbnail_file": "thumbnail.jpg" if (thumb_path and os.path.exists(thumb_path)) else "",
                    "thumbnail_source": thumb_meta.get("source", ""),
                    "cover_style": thumb_meta.get("cover_style", cover_style),
                    "thumbnail_cjk_clean": thumb_meta.get("thumbnail_cjk_clean", True),
                    "thumbnail_cjk_healed_count": int(thumb_meta.get("thumbnail_cjk_healed_count") or 0),
                    "thumbnail_qa_reason": str(thumb_meta.get("thumbnail_qa_reason") or ""),
                    "subtitle_color": str(cfg.get("subtitle_color") or "#FFE135"),
                    "caption_file": "caption.txt",
                    "bgm_mood": script_data.get("bgm_mood") or [],
                    "bgm_reason": str(script_data.get("bgm_reason") or ""),
                    "selected_bgm": (
                        {
                            "filename": bgm_sel.get("filename", ""),
                            "display_name": bgm_sel.get("display_name", ""),
                            "category": bgm_sel.get("category", ""),
                            "reason": bgm_sel.get("reason", ""),
                        }
                        if bgm_sel
                        else None
                    ),
                }, mf, ensure_ascii=False, indent=2)
    except Exception:
        pass
    total_dur = max(dur_sec, (enriched_segs[-1]["end_ms"] / 1000.0) if enriched_segs else 0.0)
    default_tracker.finish_step("export")
    _emit_log(f"🎉 [Hoàn tất] Đã xuất: {output_filename} ({round(total_dur, 1)}s)", progress=100)

    clean_segs = [
        {
            "id": s.get("id", idx + 1),
            "start_ms": int(s.get("start_ms") or 0),
            "end_ms": int(s.get("end_ms") or 0),
            "original_text": str(s.get("original_text") or ""),
            "vi_text": str(s.get("vi_text") or ""),
        }
        for idx, s in enumerate(enriched_segs)
    ]

    return {
        "video_filename": output_filename,
        "video_path": out_mp4,
        "video_title": script_data.get("video_title", ""),
        "caption": caption_full,
        "duration_sec": total_dur,
        "segments_count": len(enriched_segs),
        "segments": clean_segs,
        "preview_frame": preview_frame_path,
        "thumbnail_path": thumb_path if (thumb_path and os.path.exists(thumb_path)) else "",
        "detected_subtitle_band": detected_band,
        "mask_boxes": detected_boxes,
        "dynamic_mask_tracks": dynamic_tracks,
        "bgm_mood": script_data.get("bgm_mood") or [],
        "bgm_reason": str(script_data.get("bgm_reason") or ""),
        "selected_bgm": bgm_sel,
        "source_video": source_video,
        "work_dir": work_dir,
    }
