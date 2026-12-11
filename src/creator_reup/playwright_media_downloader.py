"""Playwright Authenticated Media Downloader for Bilibili & Douyin.

Uses an isolated Playwright Chrome/Edge BrowserContext with platform-isolated
cookies so parallel Reup workers never collide on a shared user_data_dir,
intercepts official player/detail responses, downloads media streams with
proper Referer/Origin headers, merges DASH video+audio with FFmpeg, and
verifies output with ffprobe.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
import requests.cookies

from .cookie_parser import CookieValidationError, parse_cookies_for_playwright
from .playwright_session import PlaywrightSessionManager

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _default_cookie_candidates(platform: str, cookies_file: Optional[str] = None) -> List[Path]:
    plat = (platform or "").strip().lower()
    candidates: List[Path] = []
    if cookies_file:
        candidates.append(Path(cookies_file))
    candidates.extend([
        _REPO_ROOT / "data" / f"reup_cookies_{plat}.txt",
        _REPO_ROOT / "data" / "reup_cookies.txt",
        _REPO_ROOT / "cookies.txt",
    ])
    return candidates


def load_platform_cookies_for_playwright(
    platform: str,
    *,
    custom_cookies: str = "",
    cookies_file: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Load and isolate Playwright cookies for a single platform without logging values."""
    plat = (platform or "").strip().lower()
    if custom_cookies and custom_cookies.strip():
        try:
            parsed = parse_cookies_for_playwright(
                custom_cookies,
                platform=plat,
                require_auth_key=False,
            )
            return list(parsed.get("cookies") or [])
        except CookieValidationError:
            return []

    for cand in _default_cookie_candidates(plat, cookies_file=cookies_file):
        try:
            if not cand.exists() or cand.stat().st_size <= 10:
                continue
            raw = cand.read_text(encoding="utf-8", errors="ignore")
            if not raw.strip():
                continue
            parsed = parse_cookies_for_playwright(
                raw,
                platform=plat,
                require_auth_key=False,
            )
            cookies = list(parsed.get("cookies") or [])
            if cookies:
                return cookies
        except (CookieValidationError, OSError):
            continue
    return []


def _default_storage_state_path(platform: str) -> Path:
    plat = (platform or "").strip().lower()
    return _REPO_ROOT / "data" / f"reup_storage_state_{plat}.json"


def load_platform_storage_state(platform: str) -> Optional[Dict[str, Any]]:
    """Load persisted localStorage origins (e.g. Douyin bd_ticket_guard keys) for isolated Playwright contexts."""
    path = _default_storage_state_path(platform)
    try:
        if not path.exists() or path.stat().st_size <= 2:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        origins = data.get("origins") if isinstance(data, dict) else None
        if isinstance(origins, list) and origins:
            return {"cookies": [], "origins": origins}
    except Exception:
        return None
    return None


def resolve_short_url(url: str, timeout: float = 8.0) -> str:
    """Resolve v.douyin.com / b23.tv short links and normalize Douyin modal_id URLs."""
    raw = (url or "").strip()
    if not raw:
        return raw
    low = raw.lower()
    resolved = raw
    if "v.douyin.com" in low or "b23.tv" in low:
        try:
            resp = requests.get(
                raw,
                headers={"User-Agent": PlaywrightSessionManager.DEFAULT_USER_AGENT},
                allow_redirects=True,
                stream=True,
                timeout=timeout,
            )
            if resp.url:
                resolved = resp.url
            resp.close()
        except Exception:
            resolved = raw

    parsed = urllib.parse.urlparse(resolved)
    qs = urllib.parse.parse_qs(parsed.query)
    if "douyin.com" in parsed.netloc.lower() and "modal_id" in qs and qs["modal_id"]:
        return f"https://www.douyin.com/video/{qs['modal_id'][0]}"
    return resolved


def _cookies_list_to_jar(cookies: List[Dict[str, Any]]) -> requests.cookies.RequestsCookieJar:
    jar = requests.cookies.RequestsCookieJar()
    for c in cookies or []:
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        jar.set(
            name,
            str(c.get("value") or ""),
            domain=str(c.get("domain") or ""),
            path=c.get("path") or "/",
        )
    return jar


def _dedupe_urls(urls: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for u in urls:
        s = str(u or "").strip()
        if s.startswith(("http://", "https://")) and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _pick_bilibili_stream(playinfo: Dict[str, Any]) -> Tuple[List[str], List[str], Dict[str, Any]]:
    """Select best Bilibili DASH video+audio (preferring AVC <=1080p) or durl fallback."""
    data = (playinfo or {}).get("data") if isinstance((playinfo or {}).get("data"), dict) else (playinfo or {})
    dash = data.get("dash") if isinstance(data.get("dash"), dict) else {}
    videos = dash.get("video") or []
    audios = dash.get("audio") or []
    duration_sec = int((data.get("timelength") or 0) / 1000)

    if not videos:
        durl = data.get("durl") or []
        if durl and isinstance(durl[0], dict):
            cands = [durl[0].get("url") or ""]
            cands.extend(durl[0].get("backup_url") or [])
            clean_cands = _dedupe_urls(cands)
            if clean_cands:
                return clean_cands, [], {"duration": duration_sec, "title": "Bilibili Video"}
        raise RuntimeError("Bilibili playinfo does not contain a video stream.")

    def _video_rank(item: Dict[str, Any]) -> Tuple[int, int, int, int, int]:
        height = int(item.get("height") or 0)
        codecs = str(item.get("codecs") or "").lower()
        is_avc = 1 if (int(item.get("codecid") or 0) == 7 or "avc" in codecs) else 0
        under_1080 = 1 if (0 < height <= 1080) else 0
        return (
            under_1080,
            is_avc,
            height,
            int(item.get("bandwidth") or 0),
            int(item.get("id") or 0),
        )

    sorted_videos = sorted([v for v in videos if isinstance(v, dict)], key=_video_rank, reverse=True)
    sorted_audios = sorted(
        [a for a in audios if isinstance(a, dict)],
        key=lambda item: int(item.get("bandwidth") or 0),
        reverse=True,
    )

    video_urls: List[str] = []
    for v in sorted_videos:
        video_urls.append(v.get("baseUrl") or v.get("base_url") or "")
        video_urls.extend(v.get("backupUrl") or v.get("backup_url") or [])

    audio_urls: List[str] = []
    for a in sorted_audios:
        audio_urls.append(a.get("baseUrl") or a.get("base_url") or "")
        audio_urls.extend(a.get("backupUrl") or a.get("backup_url") or [])

    clean_video = _dedupe_urls(video_urls)
    clean_audio = _dedupe_urls(audio_urls)
    if not clean_video:
        raise RuntimeError("Could not find Bilibili video stream URL in playinfo.")

    return clean_video, clean_audio, {"duration": duration_sec, "title": "Bilibili Video"}


def _extract_douyin_cdn_urls(aweme: Dict[str, Any]) -> List[str]:
    """Extract watermark-free Douyin CDN URLs, prioritizing direct CDN over redirect URLs."""
    video = (aweme or {}).get("video") if isinstance((aweme or {}).get("video"), dict) else {}
    raw_urls: List[str] = []

    play_addr = video.get("play_addr") if isinstance(video.get("play_addr"), dict) else {}
    raw_urls.extend(play_addr.get("url_list") or [])

    bit_rates = video.get("bit_rate") or []
    if isinstance(bit_rates, list):
        sorted_br = sorted(
            [b for b in bit_rates if isinstance(b, dict)],
            key=lambda b: int(b.get("bit_rate") or 0),
            reverse=True,
        )
        for br in sorted_br:
            pa = br.get("play_addr") if isinstance(br.get("play_addr"), dict) else {}
            raw_urls.extend(pa.get("url_list") or [])

    clean_urls = [str(u).replace("playwm", "play").strip() for u in raw_urls if u]
    direct_cdn = [u for u in clean_urls if "douyin.com/aweme/v1/play" not in u]
    redirect_urls = [u for u in clean_urls if "douyin.com/aweme/v1/play" in u]
    return _dedupe_urls(direct_cdn + redirect_urls)


def _is_real_douyin_stream_url(url: str) -> bool:
    """Filter out Douyin player probe/placeholder assets like uuu_265.mp4."""
    u = str(url or "").strip()
    low = u.lower()
    if not low.startswith(("http://", "https://")) or low.startswith("blob:"):
        return False
    # Ignore Douyin H.265/codec capability test videos and static web assets
    if "uuu_265.mp4" in low or "douyinstatic.com/obj/douyin-pc-web" in low:
        return False
    return any(
        marker in low
        for marker in (
            "__vid=",
            "douyinvod.com",
            "zjcdn.com",
            "bytecdn",
            "tos-cn-ve",
            "aweme/v1/play",
            "mime_type=video_mp4",
        )
    )


def _aweme_matches_target(d: Dict[str, Any], target_vid: str = "") -> bool:
    if not isinstance(d, dict):
        return False
    if not target_vid:
        return True
    aid = str(d.get("aweme_id") or d.get("item_id") or d.get("id") or "").strip()
    if aid:
        return aid == target_vid
    return True


def _find_aweme_dict(obj: Any, depth: int = 0, target_vid: str = "") -> Optional[Dict[str, Any]]:
    """Recursively locate an aweme_detail dict containing video play_addr matching target_vid."""
    if depth > 6:
        return None
    if isinstance(obj, dict):
        ad = obj.get("aweme_detail")
        if isinstance(ad, dict) and isinstance(ad.get("video"), dict) and _aweme_matches_target(ad, target_vid):
            return ad
        alist = obj.get("aweme_list")
        if isinstance(alist, list):
            for item in alist[:20]:
                if isinstance(item, dict) and isinstance(item.get("video"), dict) and _aweme_matches_target(item, target_vid):
                    if not target_vid or str(item.get("aweme_id") or "").strip() == target_vid:
                        return item
        if isinstance(obj.get("video"), dict) and isinstance(obj["video"].get("play_addr"), dict) and _aweme_matches_target(obj, target_vid):
            return obj
        for val in obj.values():
            found = _find_aweme_dict(val, depth + 1, target_vid=target_vid)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj[:10]:
            found = _find_aweme_dict(item, depth + 1, target_vid=target_vid)
            if found is not None:
                return found
    return None


def _extract_douyin_ssr_aweme(page: Any, target_vid: str = "") -> Optional[Dict[str, Any]]:
    """Extract aweme_detail from Douyin SSR hydration globals (window._ROUTER_DATA / #RENDER_DATA)."""
    try:
        raw_payload = page.evaluate(
            """() => {
                try {
                    if (window._ROUTER_DATA) return { kind: 'router', data: window._ROUTER_DATA };
                } catch (e) {}
                try {
                    const el = document.getElementById('RENDER_DATA');
                    if (el && el.textContent) return { kind: 'render', text: el.textContent };
                } catch (e) {}
                return null;
            }"""
        )
        if not isinstance(raw_payload, dict):
            return None
        data_obj: Any = None
        if raw_payload.get("kind") == "router":
            data_obj = raw_payload.get("data")
        elif raw_payload.get("kind") == "render" and isinstance(raw_payload.get("text"), str):
            decoded = urllib.parse.unquote(raw_payload["text"])
            data_obj = json.loads(decoded)
        if data_obj is not None:
            return _find_aweme_dict(data_obj, target_vid=target_vid)
    except Exception:
        return None
    return None


def _clean_douyin_stream_candidates(raw_urls: List[str], target_vid: str = "") -> List[str]:
    clean_urls = [str(u).replace("playwm", "play").strip() for u in raw_urls if u]
    if target_vid:
        vid_matched = [u for u in clean_urls if target_vid in u]
        if vid_matched:
            clean_urls = vid_matched
    direct_cdn = [u for u in clean_urls if "douyin.com/aweme/v1/play" not in u]
    redirect_urls = [u for u in clean_urls if "douyin.com/aweme/v1/play" in u]
    return _dedupe_urls(direct_cdn + redirect_urls)


def _extract_douyin_dom_streams(page: Any, target_vid: str = "") -> Tuple[List[str], str]:
    """Extract watermark-free Douyin CDN URLs directly from DOM <video>/<source> tags when SSR skips XHR."""
    raw_urls: List[str] = []
    title = ""
    try:
        dom_urls = page.evaluate(
            """() => {
                const els = Array.from(document.querySelectorAll('video, video source'));
                const out = [];
                for (const el of els) {
                    const u = el.currentSrc || el.src || (el.getAttribute && el.getAttribute('src')) || '';
                    if (u && /^https?:\\/\\//i.test(u) && !u.startsWith('blob:')) {
                        out.push(u);
                    }
                }
                return out;
            }"""
        )
        if isinstance(dom_urls, list):
            raw_urls.extend(str(u) for u in dom_urls if _is_real_douyin_stream_url(u))
    except Exception:
        pass
    try:
        title = str(page.title() or "").strip()
    except Exception:
        title = ""

    return _clean_douyin_stream_candidates(raw_urls, target_vid=target_vid), title


def _stream_download_file(
    url_candidates: List[str],
    dest_path: Path,
    *,
    headers: Dict[str, str],
    jar: requests.cookies.RequestsCookieJar,
    min_bytes: int = 10240,
    timeout: int = 45,
    http_get: Optional[Callable[..., Any]] = None,
    progress_cb: Optional[Callable[[int, int, float], None]] = None,
    allow_slow_abort: bool = False,
    min_speed_bps: float = 40 * 1024,
) -> str:
    """Download from the first working candidate URL into dest_path atomically via .part."""
    if not url_candidates:
        raise RuntimeError("No stream candidate URLs provided.")
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(dest_path.name + ".part")
    getter = http_get or requests.get
    last_err = "unknown error"

    for candidate in url_candidates:
        try:
            if part_path.exists():
                part_path.unlink()
            start_ts = time.monotonic()
            last_report_ts = start_ts
            with getter(candidate, headers=headers, cookies=jar, stream=True, timeout=timeout) as resp:
                resp.raise_for_status()
                total_size = int(resp.headers.get("Content-Length") or 0)
                downloaded = 0
                with open(part_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
                            downloaded += len(chunk)
                            now_ts = time.monotonic()
                            elapsed = max(0.001, now_ts - start_ts)
                            speed_bps = downloaded / elapsed
                            if progress_cb and (now_ts - last_report_ts >= 5.0):
                                last_report_ts = now_ts
                                try:
                                    progress_cb(downloaded, total_size, speed_bps)
                                except Exception:
                                    pass
                            if (
                                allow_slow_abort
                                and elapsed >= 25.0
                                and speed_bps < min_speed_bps
                                and (total_size <= 0 or downloaded < int(total_size * 0.5))
                            ):
                                raise RuntimeError(
                                    f"CDN stream quá chậm ({speed_bps / 1024.0:.1f} KB/s < {min_speed_bps / 1024.0:.0f} KB/s)"
                                )
            if downloaded < min_bytes:
                raise RuntimeError(f"Downloaded stream too small ({downloaded} bytes)")
            if total_size > 0 and downloaded < int(total_size * 0.95):
                raise RuntimeError(f"Incomplete stream ({downloaded}/{total_size} bytes)")
            os.replace(part_path, dest_path)
            return candidate
        except Exception as exc:
            last_err = str(exc)
            try:
                if part_path.exists():
                    part_path.unlink()
            except OSError:
                pass

    raise RuntimeError(f"All stream candidates failed: {last_err}")


def _resolve_ffmpeg_exe(ffmpeg_exe: Optional[str] = None) -> str:
    if ffmpeg_exe:
        return ffmpeg_exe
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def _resolve_ffprobe_exe(ffmpeg_exe: Optional[str] = None) -> str:
    found = shutil.which("ffprobe")
    if found:
        return found
    ff = _resolve_ffmpeg_exe(ffmpeg_exe)
    cand = ff.replace("ffmpeg", "ffprobe")
    if cand != ff and os.path.exists(cand):
        return cand
    return "ffprobe"


def validate_downloaded_media(video_path: str, *, ffmpeg_exe: Optional[str] = None) -> Dict[str, Any]:
    """Verify downloaded MP4 has valid video stream and positive duration via ffprobe."""
    vp = Path(video_path)
    if not vp.exists() or vp.stat().st_size < 10240:
        raise RuntimeError(f"Downloaded media file missing or too small: {video_path}")

    ffprobe = _resolve_ffprobe_exe(ffmpeg_exe)
    info: Dict[str, Any] = {"width": 0, "height": 0, "duration": 0.0, "has_audio": False, "probed": False, "file_size": vp.stat().st_size}
    if shutil.which(ffprobe) or os.path.exists(ffprobe):
        res = subprocess.run(
            [ffprobe, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(vp)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode == 0 and res.stdout:
            data = json.loads(res.stdout)
            info["probed"] = True
            info["duration"] = float(data.get("format", {}).get("duration") or 0.0)
            for s in data.get("streams") or []:
                if s.get("codec_type") == "video":
                    info["width"] = int(s.get("width") or 0)
                    info["height"] = int(s.get("height") or 0)
                elif s.get("codec_type") == "audio":
                    info["has_audio"] = True
            if info["duration"] <= 0 or info["width"] <= 0 or info["height"] <= 0:
                raise RuntimeError(f"ffprobe rejected downloaded media (invalid video/duration): {info}")
    return info


def download_bilibili_with_playwright(
    url: str,
    work_dir: str,
    *,
    custom_cookies: str = "",
    cookies_file: Optional[str] = None,
    headless: bool = True,
    timeout_sec: float = 75.0,
    ffmpeg_exe: Optional[str] = None,
    playwright_factory: Optional[Callable[[], Any]] = None,
    http_get: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Download Bilibili video via authenticated Playwright Chrome session + DASH FFmpeg merge."""
    clean_url = resolve_short_url(url)
    work_path = Path(work_dir)
    work_path.mkdir(parents=True, exist_ok=True)
    dest_path = work_path / "source.mp4"
    video_part = work_path / "bilibili_video_part.m4s"
    audio_part = work_path / "bilibili_audio_part.m4s"

    cookies = load_platform_cookies_for_playwright(
        "bilibili",
        custom_cookies=custom_cookies,
        cookies_file=cookies_file,
    )

    playinfo: Optional[Dict[str, Any]] = None
    title = "Bilibili Video"
    ctx_cookies: List[Dict[str, Any]] = []

    with PlaywrightSessionManager(
        cookies=cookies,
        platform="bilibili",
        headless=headless,
        playwright_factory=playwright_factory,
    ) as session:
        page = session.page

        def _on_response(response: Any) -> None:
            nonlocal playinfo
            if playinfo is not None:
                return
            r_url = str(getattr(response, "url", "") or "")
            if "/x/player/wbi/playurl" in r_url or "/x/player/playurl" in r_url:
                try:
                    data = response.json()
                    if isinstance(data, dict) and isinstance(data.get("data"), dict):
                        d = data["data"]
                        if d.get("dash") or d.get("durl"):
                            playinfo = data
                except Exception:
                    pass

        page.on("response", _on_response)
        page.goto(clean_url, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))

        deadline = time.monotonic() + max(5.0, float(timeout_sec))
        while time.monotonic() < deadline:
            if playinfo is not None:
                break
            try:
                eval_info = page.evaluate("() => window.__playinfo__ || null")
                if isinstance(eval_info, dict) and (eval_info.get("data") or eval_info.get("dash") or eval_info.get("durl")):
                    playinfo = eval_info
                    break
            except Exception:
                pass
            page.wait_for_timeout(1500)

        try:
            title = str(page.title() or "").strip() or title
        except Exception:
            pass
        try:
            ctx_cookies = list(session.context.cookies() or [])
        except Exception:
            ctx_cookies = list(cookies)

    if not playinfo:
        raise RuntimeError(
            "Không đọc được Bilibili playinfo từ Playwright Chrome (kiểm tra cookie Bilibili hoặc trạng thái đăng nhập)."
        )

    video_cands, audio_cands, meta = _pick_bilibili_stream(playinfo)
    jar = _cookies_list_to_jar(ctx_cookies or cookies)
    headers = {
        "User-Agent": PlaywrightSessionManager.DEFAULT_USER_AGENT,
        "Referer": clean_url if clean_url.endswith("/") else f"{clean_url}/",
        "Range": "bytes=0-",
    }

    try:
        _stream_download_file(
            video_cands,
            video_part,
            headers=headers,
            jar=jar,
            min_bytes=10240,
            http_get=http_get,
        )
        if audio_cands:
            _stream_download_file(
                audio_cands,
                audio_part,
                headers=headers,
                jar=jar,
                min_bytes=2048,
                http_get=http_get,
            )
            ff = _resolve_ffmpeg_exe(ffmpeg_exe)
            kwargs: Dict[str, Any] = {"capture_output": True, "text": True, "timeout": 180}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            res = subprocess.run(
                [ff, "-y", "-i", str(video_part), "-i", str(audio_part), "-c", "copy", str(dest_path)],
                **kwargs,
            )
            if res.returncode != 0:
                raise RuntimeError(f"FFmpeg merge Bilibili DASH failed: {(res.stderr or '')[-250:]}")
        else:
            os.replace(video_part, dest_path)
    finally:
        for tmp_p in (video_part, audio_part):
            try:
                if tmp_p.exists():
                    tmp_p.unlink()
            except OSError:
                pass

    media_info = validate_downloaded_media(str(dest_path), ffmpeg_exe=ffmpeg_exe)
    return {
        "video_path": str(dest_path),
        "title": title,
        "duration": media_info["duration"] or meta.get("duration") or 0.0,
        "width": media_info["width"],
        "height": media_info["height"],
        "has_audio": media_info["has_audio"],
        "downloader": "playwright",
    }


def inspect_douyin_video_with_playwright(
    url: str,
    *,
    custom_cookies: str = "",
    cookies_file: Optional[str] = None,
    headless: bool = True,
    timeout_sec: float = 30.0,
    playwright_factory: Optional[Callable[[], Any]] = None,
) -> Dict[str, Any]:
    """Fetch single Douyin video metadata (title, thumbnail, duration, author) via Playwright without downloading."""
    clean_url = resolve_short_url(url)
    m_vid = re.search(r"/video/(\d+)", clean_url)
    target_vid = m_vid.group(1) if m_vid else ""

    cookies = load_platform_cookies_for_playwright(
        "douyin",
        custom_cookies=custom_cookies,
        cookies_file=cookies_file,
    )

    aweme_detail: Optional[Dict[str, Any]] = None
    dom_title = ""
    current_page_url = ""

    storage_state = None if (custom_cookies and custom_cookies.strip()) else load_platform_storage_state("douyin")
    with PlaywrightSessionManager(
        cookies=cookies,
        platform="douyin",
        headless=headless,
        playwright_factory=playwright_factory,
        storage_state=storage_state,
    ) as session:
        page = session.page

        def _on_response(response: Any) -> None:
            nonlocal aweme_detail
            r_url = str(getattr(response, "url", "") or "")
            status = int(getattr(response, "status", 0) or 0)
            if aweme_detail is None and (
                "aweme/v1/web/aweme/detail" in r_url or "aweme/detail/" in r_url or "aweme/iteminfo/" in r_url
            ) and status == 200:
                try:
                    data = response.json()
                    cand = _find_aweme_dict(data, target_vid=target_vid)
                    if isinstance(cand, dict):
                        aweme_detail = cand
                except Exception:
                    pass

        page.on("response", _on_response)
        page.goto(clean_url, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))

        deadline = time.monotonic() + min(12.0, float(timeout_sec) * 0.5)
        while time.monotonic() < deadline and aweme_detail is None:
            try:
                current_page_url = getattr(page, "url", "") or current_page_url
            except Exception:
                pass
            aweme_detail = _extract_douyin_ssr_aweme(page, target_vid=target_vid)
            if aweme_detail is not None:
                break
            _, dom_title = _extract_douyin_dom_streams(page, target_vid=target_vid)
            page.wait_for_timeout(1000)

    if aweme_detail is None and not dom_title:
        raise RuntimeError(
            f"Không lấy được thông tin video Douyin (ID={target_vid or '?'}). "
            "Cookie Douyin có thể hết hạn hoặc bị yêu cầu xác minh."
        )

    vid = str((aweme_detail or {}).get("aweme_id") or target_vid or "1")
    title = str((aweme_detail or {}).get("desc") or dom_title or f"Video Douyin {vid}").strip()
    dur_ms = float(((aweme_detail or {}).get("video") or {}).get("duration") or 0)
    dur_sec = dur_ms / 1000.0 if dur_ms > 300 else dur_ms
    cover_urls = ((((aweme_detail or {}).get("video") or {}).get("cover") or {}).get("url_list") or [])
    thumb = str(cover_urls[0]) if cover_urls else ""
    author = str(((aweme_detail or {}).get("author") or {}).get("nickname") or "").strip()
    stats = (aweme_detail or {}).get("statistics") or {}
    views = int(stats.get("play_count") or stats.get("digg_count") or 0)

    return {
        "id": vid,
        "title": title,
        "url": f"https://www.douyin.com/video/{vid}" if vid.isdigit() else clean_url,
        "thumbnail": thumb,
        "duration": dur_sec,
        "uploader": author,
        "view_count": views,
    }


def download_douyin_with_playwright(
    url: str,
    work_dir: str,
    *,
    custom_cookies: str = "",
    cookies_file: Optional[str] = None,
    headless: bool = True,
    timeout_sec: float = 75.0,
    ffmpeg_exe: Optional[str] = None,
    playwright_factory: Optional[Callable[[], Any]] = None,
    http_get: Optional[Callable[..., Any]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
) -> Dict[str, Any]:
    """Download watermark-free Douyin video via Playwright detail API intercept + strict target_vid CDN verification."""
    def _log(msg: str) -> None:
        if log_cb:
            try:
                log_cb(msg)
            except Exception:
                pass

    clean_url = resolve_short_url(url)
    m_vid = re.search(r"/video/(\d+)", clean_url)
    target_vid = m_vid.group(1) if m_vid else ""
    work_path = Path(work_dir)
    work_path.mkdir(parents=True, exist_ok=True)
    dest_path = work_path / "source.mp4"

    cookies = load_platform_cookies_for_playwright(
        "douyin",
        custom_cookies=custom_cookies,
        cookies_file=cookies_file,
    )
    if cookies:
        try:
            import reup_pipeline as _rp_cookie_chk
            pairs = [(str(c.get("name") or ""), str(c.get("value") or "")) for c in cookies]
            is_bad, warn_msg = _rp_cookie_chk.is_placeholder_cookie_pairs(pairs, platform="douyin")
            has_dummy_val = any(
                v.strip().lower() in _rp_cookie_chk._PLACEHOLDER_COOKIE_VALUES
                for _, v in pairs
            )
            if is_bad and (playwright_factory is None or has_dummy_val):
                _log(f"❌ [Douyin] {warn_msg}")
                raise RuntimeError(
                    f"Cookie Douyin không hợp lệ ({warn_msg}). Vui lòng bấm '🌐 Mở Chrome đăng nhập Douyin' hoặc dán cookie Douyin thật rồi thử lại."
                )
        except RuntimeError:
            raise
        except Exception:
            pass
    _log(f"🌐 [Douyin] Mở Playwright kiểm tra video ID={target_vid or '?'} (cookies={len(cookies)})")

    def _run_douyin_playwright_attempt(
        target_nav_url: str,
        attempt_cookies: List[Dict[str, Any]],
        attempt_storage_state: Optional[Dict[str, Any]],
    ) -> Tuple[Optional[Dict[str, Any]], List[str], str, str, List[Dict[str, Any]]]:
        aweme_detail: Optional[Dict[str, Any]] = None
        dom_cdn_urls: List[str] = []
        matched_network_urls: List[str] = []
        generic_network_urls: List[str] = []
        dom_title: str = ""
        current_page_url: str = ""
        ctx_cookies: List[Dict[str, Any]] = []

        with PlaywrightSessionManager(
            cookies=attempt_cookies,
            platform="douyin",
            headless=headless,
            playwright_factory=playwright_factory,
            storage_state=attempt_storage_state,
        ) as session:
            page = session.page

            def _on_response(response: Any) -> None:
                nonlocal aweme_detail
                r_url = str(getattr(response, "url", "") or "")
                status = int(getattr(response, "status", 0) or 0)
                if aweme_detail is None and (
                    "aweme/v1/web/aweme/detail" in r_url or "aweme/detail/" in r_url or "aweme/iteminfo/" in r_url
                ) and status == 200:
                    try:
                        data = response.json()
                        cand = _find_aweme_dict(data, target_vid=target_vid)
                        if isinstance(cand, dict):
                            aweme_detail = cand
                            return
                    except Exception:
                        pass
                if status in (200, 206) and _is_real_douyin_stream_url(r_url):
                    if target_vid and target_vid in r_url:
                        matched_network_urls.append(r_url)
                    else:
                        generic_network_urls.append(r_url)

            page.on("response", _on_response)
            try:
                page.goto(target_nav_url, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
            except Exception as goto_exc:
                err_low = str(goto_exc).lower()
                if "timeout" not in err_low:
                    raise
                _log(f"⚠️ [Douyin] Page.goto quá thời gian ({int(timeout_sec)}s), thử đọc dữ liệu SSR/API đã tải được...")

            def _page_url_str() -> str:
                try:
                    u = getattr(page, "url", "")
                    return u if isinstance(u, str) else ""
                except Exception:
                    return ""

            first_phase = time.monotonic() + min(12.0, float(timeout_sec) * 0.45)
            while time.monotonic() < first_phase and aweme_detail is None:
                current_page_url = _page_url_str() or current_page_url
                aweme_detail = _extract_douyin_ssr_aweme(page, target_vid=target_vid)
                if aweme_detail is not None:
                    break
                dom_cdn_urls, dom_title = _extract_douyin_dom_streams(page, target_vid=target_vid)
                matched_dom = [u for u in dom_cdn_urls if not target_vid or target_vid in u]
                if matched_dom or matched_network_urls or (not target_vid and generic_network_urls):
                    break
                page.wait_for_timeout(1200)

            if aweme_detail is None and not dom_cdn_urls and not matched_network_urls:
                aweme_detail = _extract_douyin_ssr_aweme(page, target_vid=target_vid)
                if aweme_detail is None:
                    dom_cdn_urls, dom_title = _extract_douyin_dom_streams(page, target_vid=target_vid)

            if aweme_detail is None and not dom_cdn_urls and not matched_network_urls and hasattr(page, "reload"):
                try:
                    page.reload(wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
                    second_phase = time.monotonic() + min(15.0, float(timeout_sec) * 0.5)
                    while time.monotonic() < second_phase and aweme_detail is None:
                        current_page_url = _page_url_str() or current_page_url
                        aweme_detail = _extract_douyin_ssr_aweme(page, target_vid=target_vid)
                        if aweme_detail is not None:
                            break
                        dom_cdn_urls, dom_title = _extract_douyin_dom_streams(page, target_vid=target_vid)
                        matched_dom = [u for u in dom_cdn_urls if not target_vid or target_vid in u]
                        if matched_dom or matched_network_urls:
                            break
                        page.wait_for_timeout(1200)
                except Exception:
                    pass

            current_page_url = _page_url_str() or current_page_url
            try:
                ctx_cookies = list(session.context.cookies() or [])
            except Exception:
                ctx_cookies = list(attempt_cookies)

        if aweme_detail:
            cand_urls = _extract_douyin_cdn_urls(aweme_detail)
        else:
            redirected_away = bool(
                target_vid
                and current_page_url.startswith("http")
                and target_vid not in current_page_url
                and not matched_network_urls
            )
            fallback_net = matched_network_urls if (target_vid and matched_network_urls) else (
                generic_network_urls if not redirected_away else []
            )
            cand_urls = _clean_douyin_stream_candidates(dom_cdn_urls + fallback_net, target_vid=target_vid)
        return aweme_detail, cand_urls, dom_title, current_page_url, ctx_cookies

    storage_state = None if (custom_cookies and custom_cookies.strip()) else load_platform_storage_state("douyin")
    aweme_detail = None
    cdn_urls = []
    dom_title = ""
    current_page_url = ""
    ctx_cookies = list(cookies)
    primary_pw_err = ""
    try:
        aweme_detail, cdn_urls, dom_title, current_page_url, ctx_cookies = _run_douyin_playwright_attempt(
            clean_url, cookies, storage_state
        )
    except Exception as pw_exc:
        primary_pw_err = str(pw_exc)
        _log(f"⚠️ [Douyin] Phiên chính gặp lỗi ({primary_pw_err[:140]}), chuyển sang fallback Playwright...")

    if playwright_factory is None and (not aweme_detail or not cdn_urls):
        fallback_targets = []
        if cookies or storage_state:
            fallback_targets.append(clean_url)
        if target_vid:
            fallback_targets.append(f"https://www.iesdouyin.com/share/video/{target_vid}/")
        for fb_url in fallback_targets:
            _log(f"🔄 [Douyin] Thử lại bằng phiên Playwright sạch (tự cấp ticket mới): {fb_url}")
            try:
                fb_aweme, fb_cdn, fb_title, fb_page_url, fb_cookies = _run_douyin_playwright_attempt(
                    fb_url, [], None
                )
                if fb_aweme and fb_cdn:
                    aweme_detail, cdn_urls, dom_title, current_page_url, ctx_cookies = (
                        fb_aweme, fb_cdn, fb_title, fb_page_url, fb_cookies
                    )
                    break
                if fb_cdn and not cdn_urls:
                    aweme_detail, cdn_urls, dom_title, current_page_url, ctx_cookies = (
                        fb_aweme, fb_cdn, fb_title, fb_page_url, fb_cookies
                    )
                    break
            except Exception:
                continue

    # Guard against Douyin redirecting to homepage/feed and trapping a recommended movie clip
    if (
        aweme_detail is None
        and not cdn_urls
        and target_vid
        and current_page_url.startswith("http")
        and target_vid not in current_page_url
    ):
        raise RuntimeError(
            f"Douyin chuyển hướng khỏi video mục tiêu (cần ID {target_vid}, trang hiện tại: {current_page_url[:90]}). "
            "Cookie Douyin có thể hết hạn hoặc bị xác minh — từ chối tải nhầm video đề xuất."
        )

    if not aweme_detail and not cdn_urls:
        if not cookies:
            raise RuntimeError(
                "Chưa có cookie Douyin hợp lệ (Playwright Chrome không có cookie nên bị Douyin chặn xác minh). "
                "Vui lòng dán cookie Douyin và bấm 'Lưu và sử dụng'."
            )
        extra_err = f" Chi tiết: {primary_pw_err[:180]}" if primary_pw_err else ""
        raise RuntimeError(
            "Không lấy được dữ liệu video Douyin đúng ID mục tiêu từ Playwright Chrome (có thể cookie hết hạn hoặc mạng tới Douyin bị timeout)." + extra_err
        )

    if not cdn_urls:
        raise RuntimeError("Không tìm thấy CDN URL phát video trong aweme_detail của Douyin.")

    jar = _cookies_list_to_jar(ctx_cookies or cookies)
    headers = {
        "User-Agent": PlaywrightSessionManager.DEFAULT_USER_AGENT,
        "Referer": "https://www.douyin.com/",
    }

    # Try candidates until we get a valid video WITH audio (avoiding 4K silent video-only streams if muxed exists)
    media_info: Dict[str, Any] = {}
    silent_fallback_path = work_path / "_silent_fallback.mp4"
    silent_fallback_info: Optional[Dict[str, Any]] = None
    last_dl_err = ""
    def _dl_progress(downloaded: int, total_size: int, speed_bps: float) -> None:
        mb_done = downloaded / (1024.0 * 1024.0)
        kb_s = speed_bps / 1024.0
        if total_size > 0:
            mb_tot = total_size / (1024.0 * 1024.0)
            ratio = min(1.0, downloaded / float(total_size))
            pct = 12 + int(round(ratio * 12.0))
            msg = f"⬇️ [Douyin CDN] Đang tải {mb_done:.1f}/{mb_tot:.1f} MB ({int(ratio * 100)}%) • {kb_s:.0f} KB/s"
        else:
            pct = 18
            msg = f"⬇️ [Douyin CDN] Đang tải {mb_done:.1f} MB • {kb_s:.0f} KB/s"
        if progress_cb:
            try:
                progress_cb(pct, msg)
                return
            except Exception:
                pass
        _log(msg)

    try:
        for cand_idx, cand_url in enumerate(cdn_urls):
            try:
                _stream_download_file(
                    [cand_url],
                    dest_path,
                    headers=headers,
                    jar=jar,
                    min_bytes=50 * 1024,
                    http_get=http_get,
                    progress_cb=_dl_progress,
                    allow_slow_abort=(cand_idx < len(cdn_urls) - 1),
                )
                probe_res = validate_downloaded_media(str(dest_path), ffmpeg_exe=ffmpeg_exe)
                if probe_res.get("probed") and not probe_res.get("has_audio") and cand_idx < len(cdn_urls) - 1:
                    _log(f"⚠️ Candidate #{cand_idx + 1} là luồng câm (has_audio=False, {probe_res.get('width')}x{probe_res.get('height')}), thử luồng khác có tiếng...")
                    if silent_fallback_info is None:
                        shutil.copy2(dest_path, silent_fallback_path)
                        silent_fallback_info = probe_res
                    continue
                media_info = probe_res
                break
            except Exception as exc:
                last_dl_err = str(exc)
                continue
        if not media_info:
            if silent_fallback_info is not None and silent_fallback_path.exists():
                os.replace(silent_fallback_path, dest_path)
                media_info = silent_fallback_info
            else:
                raise RuntimeError(f"Tải luồng CDN Douyin thất bại: {last_dl_err or 'unknown error'}")
    finally:
        if silent_fallback_path.exists():
            try:
                silent_fallback_path.unlink()
            except OSError:
                pass

    verified_aid = str((aweme_detail or {}).get("aweme_id") or target_vid)
    dur_raw = ((aweme_detail or {}).get("video") or {}).get("duration") or (aweme_detail or {}).get("duration") or 0
    dur_fallback = (float(dur_raw) / 1000.0) if float(dur_raw) > 1000 else float(dur_raw)
    raw_title = (aweme_detail or {}).get("desc") or dom_title or "Video Douyin"
    clean_title = re.sub(r"\s*-\s*抖音\s*$", "", str(raw_title)).strip() or "Video Douyin"
    _log(
        f"✅ [Douyin] Đã xác thực ID={verified_aid or '?'} | "
        f"{media_info.get('width', 0)}x{media_info.get('height', 0)} | "
        f"{round(float(media_info.get('duration') or dur_fallback), 1)}s | audio={media_info.get('has_audio')}"
    )
    return {
        "video_path": str(dest_path),
        "title": clean_title,
        "verified_aweme_id": verified_aid,
        "duration": media_info.get("duration") or dur_fallback,
        "width": media_info.get("width", 0),
        "height": media_info.get("height", 0),
        "has_audio": media_info.get("has_audio", False),
        "downloader": "playwright",
    }


_BROWSER_LOGIN_URLS = {
    "douyin": "https://www.douyin.com/",
    "bilibili": "https://www.bilibili.com/",
}

_BROWSER_LOGIN_SESSION_KEYS = {
    "douyin": ("sessionid", "sessionid_ss", "sid_tt", "uid_tt"),
    "bilibili": ("SESSDATA", "DedeUserID"),
}

_BROWSER_GUEST_AUTH_KEYS = {
    "douyin": ("ttwid", "s_v_web_id", "odin_tt"),
    "bilibili": ("buvid3", "bili_jct"),
}


def capture_platform_cookies_via_browser(
    platform: str = "douyin",
    *,
    timeout_sec: float = 180.0,
    poll_interval: float = 1.0,
    playwright_factory: Optional[Callable[[], Any]] = None,
) -> Dict[str, Any]:
    """Open an isolated visible Chromium window for the user to log in / verify, then capture platform cookies."""
    plat = (platform or "douyin").strip().lower()
    if plat not in _BROWSER_LOGIN_URLS:
        raise ValueError(f"Nền tảng chưa hỗ trợ đăng nhập trực tiếp: {platform}")

    login_url = _BROWSER_LOGIN_URLS[plat]
    login_keys = set(_BROWSER_LOGIN_SESSION_KEYS[plat])
    guest_keys = set(_BROWSER_GUEST_AUTH_KEYS[plat])

    latest_cookies: List[Dict[str, Any]] = []
    captured_storage_state: Optional[Dict[str, Any]] = None
    has_login_cookie = False
    user_closed = False

    with PlaywrightSessionManager(
        cookies=[],
        platform=plat,
        headless=False,
        playwright_factory=playwright_factory,
        timeout_ms=30000,
    ) as session:
        page = session.page
        try:
            page.goto(login_url, wait_until="domcontentloaded", timeout=30000)
        except Exception:
            pass

        deadline = time.monotonic() + max(10.0, float(timeout_sec))
        while time.monotonic() < deadline:
            try:
                if hasattr(page, "is_closed") and page.is_closed():
                    user_closed = True
                    break
            except Exception:
                user_closed = True
                break

            try:
                snap = list(session.context.cookies() or [])
                if snap:
                    latest_cookies = snap
            except Exception:
                user_closed = True
                break

            names = {str(c.get("name") or "").strip() for c in latest_cookies if c.get("value")}
            if names & login_keys:
                has_login_cookie = True
                time.sleep(min(1.5, max(0.2, float(poll_interval))))
                try:
                    snap2 = list(session.context.cookies() or [])
                    if snap2:
                        latest_cookies = snap2
                except Exception:
                    pass
                try:
                    if hasattr(session.context, "storage_state"):
                        st_raw = session.context.storage_state()
                        if isinstance(st_raw, dict) and isinstance(st_raw.get("origins"), list) and st_raw["origins"]:
                            captured_storage_state = {"cookies": [], "origins": st_raw["origins"]}
                except Exception:
                    pass
                break

            time.sleep(max(0.1, float(poll_interval)))

        if captured_storage_state is None and latest_cookies:
            try:
                if hasattr(session.context, "storage_state"):
                    st_raw = session.context.storage_state()
                    if isinstance(st_raw, dict) and isinstance(st_raw.get("origins"), list) and st_raw["origins"]:
                        captured_storage_state = {"cookies": [], "origins": st_raw["origins"]}
            except Exception:
                pass

    if not latest_cookies:
        raise RuntimeError(
            f"Chưa thu được cookie {plat} nào (trình duyệt đã đóng sớm hoặc hết thời gian chờ đăng nhập)."
        )

    names_final = {str(c.get("name") or "").strip() for c in latest_cookies if c.get("value")}
    has_login_cookie = bool(names_final & login_keys)
    has_guest_auth = bool(names_final & guest_keys)
    if not has_login_cookie and not has_guest_auth:
        raise RuntimeError(
            f"Chưa thấy cookie đăng nhập/xác thực {plat} hợp lệ. Vui lòng hoàn tất đăng nhập trước khi đóng trình duyệt."
        )
    if not has_login_cookie and not user_closed:
        raise RuntimeError(
            f"Hết thời gian chờ đăng nhập {plat} ({int(timeout_sec)}s). Vui lòng bấm mở lại và đăng nhập nhanh hơn."
        )

    return {
        "platform": plat,
        "cookies": latest_cookies,
        "cookie_count": len(latest_cookies),
        "has_login_cookie": has_login_cookie,
        "user_closed": user_closed,
        "storage_state": captured_storage_state,
    }
