"""Cookie-injected Playwright Douyin Creator Collector (Schema 1.1).

Uses an isolated Playwright Chromium BrowserContext with user-supplied cookies
for a single crawl. Never forges a_bogus/X-Bogus/msToken, never uses yt-dlp for
metadata crawling, and never stores raw cookies in DB, JSON output, or logs.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol
from urllib.parse import urlparse

from .cookie_parser import CookieValidationError, parse_cookies_for_playwright
from .filters import evaluate_video_filters
from .models import (
    CREATOR_BLOCKED_STOP_REASONS,
    CREATOR_SCHEMA_VERSION,
    DEFAULT_CREATOR_FILTERS,
    parse_profile_identifier,
    utc_now_iso,
)
from .playwright_session import PlaywrightSessionManager
from .prompt_builder import build_creator_crawl_prompt
from .storage import CreatorReupStore


class DouyinSource(Protocol):
    """Protocol for Douyin crawl source (Playwright browser or offline test double)."""

    def fetch_profile_and_posts(
        self,
        *,
        profile_url: str,
        creator_id: str,
        max_scrolls: int,
        cookies: List[Dict[str, Any]],
        headless: bool,
        manual_verify_seconds: float,
    ) -> Dict[str, Any]:
        ...


def _normalize_aweme_item(raw: Dict[str, Any], creator_id: str) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    vid = str(raw.get("aweme_id") or raw.get("video_id") or "").strip()
    if not vid:
        return None
    author = raw.get("author") if isinstance(raw.get("author"), dict) else {}
    stats = raw.get("statistics") if isinstance(raw.get("statistics"), dict) else {}
    video = raw.get("video") if isinstance(raw.get("video"), dict) else {}

    dur_ms = video.get("duration")
    dur_sec = raw.get("duration_seconds")
    if dur_sec is None and isinstance(dur_ms, (int, float)) and dur_ms > 0:
        dur_sec = int(round(float(dur_ms) / 1000.0)) if dur_ms > 1000 else int(round(float(dur_ms)))

    create_ts = raw.get("create_time")
    pub_iso = raw.get("published_at")
    if not pub_iso and isinstance(create_ts, (int, float)) and create_ts > 0:
        pub_iso = datetime.fromtimestamp(int(create_ts), tz=timezone.utc).isoformat()

    likes = stats.get("digg_count") if stats.get("digg_count") is not None else raw.get("likes")
    comments = stats.get("comment_count") if stats.get("comment_count") is not None else raw.get("comments")
    shares = stats.get("share_count") if stats.get("share_count") is not None else raw.get("shares")
    collects = stats.get("collect_count") if stats.get("collect_count") is not None else raw.get("favorites")
    views = stats.get("play_count") if stats.get("play_count") is not None else raw.get("views")
    if views == 0:
        views = None

    aweme_type = raw.get("aweme_type")
    is_note = raw.get("content_type") == "note" or aweme_type in (68, 150)

    thumb = raw.get("thumbnail")
    if not thumb:
        for cov_key in ("cover", "origin_cover", "dynamic_cover"):
            cov = video.get(cov_key)
            if isinstance(cov, dict) and isinstance(cov.get("url_list"), list) and cov["url_list"]:
                thumb = str(cov["url_list"][0] or "").strip() or None
                if thumb:
                    break

    clean_title = str(raw.get("desc") or raw.get("title") or "").strip() or None

    return {
        "video_id": vid,
        "creator_id": str(author.get("sec_uid") or creator_id or "").strip(),
        "content_type": "note" if is_note else "video",
        "video_url": f"https://www.douyin.com/video/{vid}",
        "title": clean_title,
        "thumbnail": thumb,
        "duration_seconds": int(dur_sec) if dur_sec is not None else None,
        "published_at": pub_iso,
        "views": int(views) if views is not None else None,
        "likes": int(likes) if likes is not None else None,
        "likes_display": raw.get("likes_display"),
        "likes_approx": raw.get("likes_approx"),
        "comments": int(comments) if comments is not None else None,
        "shares": int(shares) if shares is not None else None,
        "favorites": int(collects) if collects is not None else None,
        "metrics_precision": "exact" if likes is not None else "approx_display",
        "metrics_source": "douyin_playwright_browser",
        "crawled_at": utc_now_iso(),
    }


class PlaywrightDouyinSource:
    """Cookie-injected Playwright Chromium source reading official browser responses & DOM."""

    def __init__(self, *, playwright_factory: Optional[Callable[[], Any]] = None) -> None:
        self._playwright_factory = playwright_factory

    def fetch_profile_and_posts(
        self,
        *,
        profile_url: str,
        creator_id: str,
        max_scrolls: int,
        cookies: List[Dict[str, Any]],
        headless: bool,
        manual_verify_seconds: float,
    ) -> Dict[str, Any]:
        captured_posts: List[Dict[str, Any]] = []
        captured_creator: Dict[str, Any] = {"creator_id": creator_id, "profile_url": profile_url}
        blocked_reason: Optional[str] = None
        last_status: Optional[int] = None
        has_more: Optional[bool] = None
        last_cursor: Optional[Any] = None
        post_pages_seen = 0

        with PlaywrightSessionManager(
            cookies=cookies,
            platform="douyin",
            headless=headless,
            playwright_factory=self._playwright_factory,
        ) as session:
            page = session.page

            def _on_response(resp: Any) -> None:
                nonlocal blocked_reason, last_status, has_more, last_cursor, post_pages_seen
                try:
                    url = str(resp.url or "")
                    status = int(resp.status)
                    if "/aweme/v1/web/aweme/post" in url:
                        last_status = status
                        if status in (403, 401):
                            blocked_reason = "login_required" if status == 401 else "access_blocked"
                            return
                        if status == 429:
                            blocked_reason = "rate_limited"
                            return
                        data = resp.json()
                        if isinstance(data, dict):
                            post_pages_seen += 1
                            if "has_more" in data:
                                has_more = bool(data.get("has_more"))
                            if data.get("max_cursor") is not None:
                                last_cursor = data.get("max_cursor")
                            if data.get("status_code") not in (None, 0):
                                sc = int(data.get("status_code") or 0)
                                if sc in (10000, 20000):
                                    blocked_reason = "captcha_required"
                            else:
                                # Clean 200 API response clears any earlier transient 403/401 pre-hydration error
                                blocked_reason = None
                            for item in data.get("aweme_list") or []:
                                if isinstance(item, dict):
                                    captured_posts.append(item)
                                    author = item.get("author") if isinstance(item.get("author"), dict) else {}
                                    if author.get("nickname") and not captured_creator.get("creator_name"):
                                        captured_creator["creator_name"] = author.get("nickname")
                                        captured_creator["creator_handle"] = author.get("unique_id") or author.get("short_id")
                                    if author.get("aweme_count") and not captured_creator.get("aweme_count"):
                                        captured_creator["aweme_count"] = author.get("aweme_count")
                    elif "/aweme/v1/web/user/profile/other" in url and status == 200:
                        udata = resp.json()
                        user = udata.get("user") if isinstance(udata, dict) else None
                        if isinstance(user, dict):
                            captured_creator["creator_name"] = user.get("nickname") or captured_creator.get("creator_name")
                            captured_creator["creator_handle"] = user.get("unique_id") or user.get("short_id")
                            captured_creator["followers"] = user.get("follower_count")
                            if user.get("aweme_count") is not None:
                                captured_creator["aweme_count"] = user.get("aweme_count")
                except Exception:
                    pass

            page.on("response", _on_response)
            page.goto(profile_url, wait_until="domcontentloaded")
            # Wait for initial aweme/post response or gate detection (up to 8s)
            wait_deadline = time.monotonic() + 8.0
            while time.monotonic() < wait_deadline:
                if post_pages_seen > 0 or blocked_reason:
                    break
                time.sleep(0.5)

            def _is_captcha_or_login(pg: Any) -> Optional[str]:
                try:
                    cur_url = str(pg.url or "").lower()
                    body_txt = str(pg.inner_text("body") or "")[:3000].lower()
                    if any(k in cur_url for k in ("verify", "captcha", "login")) or any(
                        k in body_txt for k in ("验证码", "滑块", "请先登录", "扫码登录", "verifycenter")
                    ):
                        return "captcha_required" if ("验证码" in body_txt or "滑块" in body_txt or "captcha" in cur_url or "verify" in cur_url) else "login_required"
                except Exception:
                    pass
                return None

            gate = _is_captcha_or_login(page) or blocked_reason
            if gate and manual_verify_seconds > 0 and not headless:
                ok = session.wait_for_manual_verification(
                    lambda pg: (_is_captcha_or_login(pg) is None) and (post_pages_seen > 0 or blocked_reason is None),
                    timeout_seconds=manual_verify_seconds,
                )
                if ok:
                    blocked_reason = None
                    gate = None
            if gate:
                return {
                    "creator": captured_creator,
                    "raw_posts": captured_posts,
                    "stop_reason": gate,
                    "http_status": last_status,
                    "has_more": has_more,
                    "max_cursor": last_cursor,
                    "post_pages_seen": post_pages_seen,
                }

            # Scroll pagination
            stagnant = 0
            prev_len = len(captured_posts)
            for _ in range(max(1, int(max_scrolls))):
                if blocked_reason or has_more is False:
                    break
                try:
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                except Exception:
                    break
                scroll_deadline = time.monotonic() + 3.5
                while time.monotonic() < scroll_deadline:
                    if len(captured_posts) > prev_len or has_more is False or blocked_reason:
                        break
                    time.sleep(0.35)
                cur_len = len(captured_posts)
                if cur_len == prev_len:
                    stagnant += 1
                    if stagnant >= 2:
                        break
                else:
                    stagnant = 0
                    prev_len = cur_len

        total_aweme = captured_creator.get("aweme_count")
        still_has_more = (has_more is True) or (
            has_more is None and isinstance(total_aweme, int) and total_aweme > len(captured_posts)
        )
        if blocked_reason:
            final_stop = blocked_reason
        elif post_pages_seen == 0 and not captured_posts:
            final_stop = "access_blocked"
        elif still_has_more:
            final_stop = "scan_limit_reached"
        else:
            final_stop = "profile_exhausted"
        return {
            "creator": captured_creator,
            "raw_posts": captured_posts,
            "stop_reason": final_stop,
            "http_status": last_status,
            "has_more": has_more,
            "max_cursor": last_cursor,
            "post_pages_seen": post_pages_seen,
        }


def run_douyin_local_crawl(
    store: CreatorReupStore,
    *,
    profile_url: str,
    cookies_text: str,
    requested_count: int = 20,
    filters: Optional[Dict[str, Any]] = None,
    mode: str = "full",
    max_scrolls: int = 12,
    headless: bool = False,
    manual_verify_seconds: float = 120.0,
    request_id: Optional[str] = None,
    resume_checkpoint_path: Optional[str] = None,
    source: Optional[DouyinSource] = None,
    playwright_factory: Optional[Callable[[], Any]] = None,
) -> Dict[str, Any]:
    """Run cookie-injected Playwright Douyin crawl, export Schema 1.1 JSON, and import into CreatorReupStore."""
    raw_url = str(profile_url or "").strip()
    if not raw_url:
        raise ValueError("profile_url không được để trống.")

    parsed_prof = parse_profile_identifier(raw_url, "douyin")
    creator_id = str(parsed_prof.get("creator_id") or "").strip()
    if not creator_id:
        raise ValueError(f"Không trích xuất được Douyin creator_id từ URL: {raw_url}")

    # Validate & isolate Douyin cookies (never logged or saved to DB/JSON)
    parsed_cookies = parse_cookies_for_playwright(
        cookies_text,
        platform="douyin",
        target_url=raw_url,
        require_auth_key=True,
    )

    dy_filters = dict(DEFAULT_CREATOR_FILTERS["douyin"])
    if isinstance(filters, dict):
        sub = filters.get("douyin") if isinstance(filters.get("douyin"), dict) else filters
        for k in dy_filters:
            if k in sub and sub[k] is not None:
                dy_filters[k] = sub[k]

    count = max(1, min(int(requested_count or 20), 200))
    req = store.get_crawl_request(request_id) if request_id else None
    if req is None:
        req_spec = build_creator_crawl_prompt(
            platform="douyin",
            profile_url=raw_url,
            requested_count=count,
            filter_overrides={"douyin": dy_filters},
        )
        req = store.create_crawl_request(req_spec)

    work_dir = Path(store.data_dir) / "douyin_local"
    work_dir.mkdir(parents=True, exist_ok=True)
    out_path = work_dir / f"creator_crawl_douyin_{creator_id}_{req['crawl_id']}.json"
    ckpt_path = Path(resume_checkpoint_path) if resume_checkpoint_path else (work_dir / f"ckpt_{creator_id}_{req['crawl_id']}.json")
    watermark_path = work_dir / f"watermark_{creator_id}.json"

    seen_ids: set[str] = set()
    items_all: List[Dict[str, Any]] = []
    if ckpt_path.exists():
        try:
            ckpt = json.loads(ckpt_path.read_text(encoding="utf-8"))
            for it in ckpt.get("items") or []:
                if isinstance(it, dict) and it.get("video_id") and it["video_id"] not in seen_ids:
                    seen_ids.add(it["video_id"])
                    items_all.append(it)
        except Exception:
            pass

    watermark_ids: set[str] = set()
    if str(mode).lower() == "incremental" and watermark_path.exists():
        try:
            wm = json.loads(watermark_path.read_text(encoding="utf-8"))
            watermark_ids = set(wm.get("video_ids") or [])
        except Exception:
            pass

    src = source or PlaywrightDouyinSource(playwright_factory=playwright_factory)
    crawl_res = src.fetch_profile_and_posts(
        profile_url=raw_url,
        creator_id=creator_id,
        max_scrolls=max_scrolls,
        cookies=parsed_cookies["cookies"],
        headless=headless,
        manual_verify_seconds=manual_verify_seconds,
    )

    listed_count = len(crawl_res.get("raw_posts") or [])
    qualified_count = 0
    excluded_count = 0
    exclusion_counts: Dict[str, int] = {}
    for raw_post in crawl_res.get("raw_posts") or []:
        norm = _normalize_aweme_item(raw_post, creator_id)
        if not norm:
            continue
        vid = norm["video_id"]
        if vid in seen_ids:
            continue
        if watermark_ids and vid in watermark_ids:
            continue
        seen_ids.add(vid)
        f_eval = evaluate_video_filters(norm, platform="douyin", filter_overrides={"douyin": dy_filters})
        norm["passed_filter"] = bool(f_eval.get("passed"))
        reasons = list(f_eval.get("exclusion_reasons") or [])
        norm["exclusion_reasons"] = reasons
        if norm["passed_filter"]:
            qualified_count += 1
        else:
            excluded_count += 1
            for r in reasons:
                exclusion_counts[r] = exclusion_counts.get(r, 0) + 1
        items_all.append(norm)
        if qualified_count >= count:
            break

    stop_reason = str(crawl_res.get("stop_reason") or "profile_exhausted")
    if qualified_count >= count and stop_reason not in CREATOR_BLOCKED_STOP_REASONS:
        stop_reason = "target_reached"

    # Save checkpoint (never stores cookies)
    ckpt_path.write_text(
        json.dumps({"request_id": req["request_id"], "crawl_id": req["crawl_id"], "stop_reason": stop_reason, "items": items_all}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    if items_all:
        watermark_path.write_text(
            json.dumps({"creator_id": creator_id, "video_ids": sorted(seen_ids), "updated_at": utc_now_iso()}, ensure_ascii=False),
            encoding="utf-8",
        )

    creator_meta = dict(crawl_res.get("creator") or {})
    creator_meta.setdefault("creator_id", creator_id)
    creator_meta.setdefault("profile_url", raw_url)

    doc = {
        "schema_version": CREATOR_SCHEMA_VERSION,
        "platform": "douyin",
        "request_id": req["request_id"],
        "crawl_id": req["crawl_id"],
        "creator": creator_meta,
        "crawl": {
            "crawled_at": utc_now_iso(),
            "method": "douyin_playwright_cookie",
            "mode": "incremental" if str(mode).lower() == "incremental" else "full",
            "stop_reason": stop_reason,
            "http_status": crawl_res.get("http_status"),
        },
        "stats": {
            "target_count": count,
            "listed_count": listed_count,
            "qualified_count": qualified_count,
            "filter_excluded": excluded_count,
            "filter_exclusion_reasons": exclusion_counts,
            "has_more": crawl_res.get("has_more"),
            "max_cursor": crawl_res.get("max_cursor"),
            "post_pages_seen": crawl_res.get("post_pages_seen"),
            "creator_aweme_count": creator_meta.get("aweme_count"),
            "stop_reason": stop_reason,
        },
        "items": items_all,
    }
    raw_json = json.dumps(doc, ensure_ascii=False, indent=2)
    out_path.write_text(raw_json, encoding="utf-8")

    ingest_res = None
    if items_all:
        ingest_res = store.ingest_creator_json(
            raw_payload=raw_json,
            file_name=out_path.name,
            file_id=f"douyin_local:{req['crawl_id']}",
            source_kind="douyin_playwright_collector",
            request_id=req["request_id"],
            crawl_id=req["crawl_id"],
            filter_overrides={"douyin": dy_filters},
        )

    return {
        "request": store.get_crawl_request(req["request_id"]) or req,
        "creator_id": creator_id,
        "stop_reason": stop_reason,
        "blocked": stop_reason in CREATOR_BLOCKED_STOP_REASONS,
        "output_path": str(out_path),
        "checkpoint_path": str(ckpt_path),
        "stats": doc["stats"],
        "ingest": ingest_res,
        "summary": store.get_summary(),
    }
