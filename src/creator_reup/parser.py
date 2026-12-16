"""Muse Schema v1.0/v1.1 parser and Douyin discovery sample adapter."""

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from .models import (
    CREATOR_SCHEMA_VERSION,
    CREATOR_STOP_REASONS,
    SUPPORTED_CREATOR_SCHEMA_VERSIONS,
    SUPPORTED_PLATFORMS,
    canonicalize_video_url,
    coerce_exact_int,
    detect_platform_from_url,
    extract_video_id_from_url,
    normalize_bilibili_secondary_id,
    normalize_platform,
    parse_display_count,
    parse_duration_seconds,
    parse_profile_identifier,
    parse_published_at,
    utc_now_iso,
)


class CreatorParseError(ValueError):
    """Raised when an input JSON file violates Creator Crawler structural rules."""


def is_acceptance_sample(bundle: Dict[str, Any]) -> bool:
    """Muse marks the acceptance exports with the reserved manual_sample_ request ID."""
    return str(bundle.get("request_id") or "").strip().lower().startswith("manual_sample_")


def normalize_item_metrics(raw_item: Dict[str, Any]) -> Dict[str, Any]:
    """Keep exact counts, display labels, and estimates independently."""
    metrics = {}
    for field in ("views", "likes", "comments", "shares", "favorites"):
        exact = coerce_exact_int(raw_item.get(field))
        display = str(raw_item.get(f"{field}_display") or "").strip() or None
        estimate = parse_display_count(display)
        if estimate is None:
            estimate = coerce_exact_int(raw_item.get(f"{field}_approx"))
        metrics.update({field: exact, f"{field}_display": display, f"{field}_approx": estimate})
        if field in ("views", "likes"):
            metrics[f"effective_{field}"] = exact if exact is not None else estimate
    return metrics


def _is_note_entry(raw_url: str, content_type: Any, url_kind: Optional[str]) -> bool:
    ct = str(content_type or "").strip().lower()
    if url_kind == "note" or "/note/" in str(raw_url or "").lower():
        return True
    if ct in ("note", "note_image_text", "image_text", "article", "pic", "image"):
        return True
    return False


def _validate_item_identity(
    *,
    platform: str,
    creator_id: str,
    raw_item: Dict[str, Any],
    strict_identity: bool = False,
    strict_acceptance: bool = False,
) -> Tuple[bool, str, str, str]:
    """Validate URL/platform/video_id/creator_id consistency for one item.

    Returns `(is_valid_video, exclusion_reason, canonical_url, normalized_video_id)`.
    """
    raw_url = str(raw_item.get("video_url") or raw_item.get("url") or "").strip()
    raw_video_id = str(raw_item.get("video_id") or "").strip()
    item_creator_id = str(raw_item.get("creator_id") or "").strip()
    content_type = raw_item.get("content_type") if "content_type" in raw_item else raw_item.get("type")

    url_platform = detect_platform_from_url(raw_url)
    if strict_identity and raw_url and not url_platform:
        return False, "invalid_canonical_video_url", raw_url, raw_video_id
    url_kind, extracted_vid = extract_video_id_from_url(raw_url, platform)
    if _is_note_entry(raw_url, content_type, url_kind):
        return False, "note_excluded", raw_url, raw_video_id

    if not raw_url:
        return False, "missing_video_url", raw_url, raw_video_id

    if url_platform and url_platform != platform:
        return False, f"url_platform_mismatch:{url_platform}!={platform}", raw_url, raw_video_id

    if item_creator_id and creator_id and item_creator_id != creator_id:
        return False, "creator_id_mismatch", raw_url, raw_video_id
    if strict_identity and (url_kind != "video" or not extracted_vid):
        return False, "invalid_canonical_video_url", raw_url, raw_video_id
    if strict_acceptance and (not item_creator_id or not raw_video_id or content_type != "video"):
        return False, "missing_video_identity", raw_url, raw_video_id

    if not raw_video_id and not extracted_vid:
        return False, "missing_video_id", raw_url, ""

    if raw_video_id and extracted_vid and raw_video_id.lower() != extracted_vid.lower():
        secondary = str(raw_item.get("video_id_secondary") or "").strip()
        if not (secondary and extracted_vid.lower().lstrip("av") == secondary.lower()):
            return False, "video_id_url_mismatch", raw_url, raw_video_id

    final_vid = extracted_vid or raw_video_id
    if platform == "douyin" and not re.fullmatch(r"\d+", final_vid):
        return False, "invalid_douyin_video_id", raw_url, final_vid
    if platform == "bilibili" and not re.fullmatch(r"(?:BV[0-9A-Za-z]+|av\d+)", final_vid, flags=re.IGNORECASE):
        return False, "invalid_bilibili_video_id", raw_url, final_vid

    canonical = canonicalize_video_url(raw_url, platform=platform, video_id=final_vid)
    return True, "", canonical, final_vid


def _clean_optional_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _build_normalized_item(
    *,
    platform: str,
    creator_meta: Dict[str, Any],
    raw_item: Dict[str, Any],
    request_id: Optional[str],
    crawl_id: Optional[str],
    crawled_at_default: Optional[str],
    crawl_method: Optional[str] = None,
    strict_identity: bool = False,
    strict_acceptance: bool = False,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Normalize a single item, returning `(valid_video_or_none, excluded_entry_or_none)`."""
    creator_id = str(creator_meta.get("creator_id") or "").strip()
    is_valid, reason, canonical_url, final_vid = _validate_item_identity(
        platform=platform,
        creator_id=creator_id,
        raw_item=raw_item,
        strict_identity=strict_identity,
        strict_acceptance=strict_acceptance,
    )
    if not is_valid:
        return None, {
            "video_id": str(raw_item.get("video_id") or "").strip() or None,
            "video_url": str(raw_item.get("video_url") or raw_item.get("url") or "").strip() or None,
            "creator_id": creator_id,
            "reason": reason,
        }

    raw_secondary = raw_item.get("video_id_secondary")
    if platform == "bilibili":
        norm_sec = normalize_bilibili_secondary_id(raw_secondary)
        # Also retain original raw primary/secondary relationship if URL carried BV and JSON gave aid (or vice versa)
        raw_vid_str = normalize_bilibili_secondary_id(raw_item.get("video_id"))
        if not norm_sec and raw_vid_str and raw_vid_str.lower() != final_vid.lower():
            norm_sec = raw_vid_str
        secondary_video_key = f"bilibili:{norm_sec}" if (norm_sec and norm_sec.lower() != final_vid.lower()) else None
    else:
        norm_sec = str(raw_secondary or "").strip() or None
        secondary_video_key = None

    metrics = normalize_item_metrics(raw_item)

    raw_precision = str(raw_item.get("metrics_precision") or "").strip().lower()
    if raw_precision in ("exact", "display_rounded"):
        metrics_precision = raw_precision
    elif any(metrics[field] is None and metrics[f"{field}_approx"] is not None for field in ("likes", "views")):
        metrics_precision = "display_rounded"
    else:
        metrics_precision = "exact"

    dur_raw = raw_item.get("duration_seconds")
    if dur_raw is None and "duration_display" in raw_item:
        dur_raw = raw_item.get("duration_display")
    duration_seconds = parse_duration_seconds(dur_raw)

    published_at, published_at_display = parse_published_at(
        raw_item.get("published_at"),
        platform=platform,
        raw_display=raw_item.get("published_at_display"),
    )

    crawled_at_val, _ = parse_published_at(
        raw_item.get("crawled_at") or crawled_at_default,
        platform=platform,
    )

    norm_crawl_method = _clean_optional_text(crawl_method or raw_item.get("crawl_method"))
    if norm_crawl_method:
        norm_crawl_method = norm_crawl_method.lower()

    render_order = coerce_exact_int(raw_item.get("render_order"))
    grid_index = coerce_exact_int(raw_item.get("grid_index"))
    episode_number = coerce_exact_int(raw_item.get("episode_number"))
    episode_label = _clean_optional_text(raw_item.get("episode_label"))
    pair_id = _clean_optional_text(raw_item.get("pair_id"))
    series_id = _clean_optional_text(raw_item.get("series_id"))
    below_floor_kept_for_series = bool(raw_item.get("below_floor_kept_for_series") is True)

    normalized = {
        "video_key": f"{platform}:{final_vid}",
        "source_platform": platform,
        "source_video_id": final_vid,
        "video_id_secondary": norm_sec,
        "secondary_video_key": secondary_video_key,
        "creator_id": creator_id,
        "creator_handle": creator_meta.get("creator_handle"),
        "creator_name": creator_meta.get("creator_name"),
        "profile_url": creator_meta.get("profile_url"),
        "request_id": request_id,
        "crawl_id": crawl_id,
        "crawl_method": norm_crawl_method,
        "video_url": canonical_url,
        "raw_video_url": str(raw_item.get("video_url") or raw_item.get("url") or canonical_url).strip(),
        "content_type": "video",
        "title": (str(raw_item.get("title") or "").strip() or None),
        "thumbnail": (str(raw_item.get("thumbnail") or "").strip() or None),
        **metrics,
        "metrics_precision": metrics_precision,
        "duration_seconds": duration_seconds,
        "published_at": published_at,
        "published_at_display": published_at_display,
        "render_order": render_order,
        "grid_index": grid_index,
        "episode_number": episode_number,
        "episode_label": episode_label,
        "pair_id": pair_id,
        "series_id": series_id,
        "below_floor_kept_for_series": below_floor_kept_for_series,
        "metrics_source": str(raw_item.get("metrics_source") or "").strip() or None,
        "registry_status": str(raw_item.get("registry_status") or "unknown").strip().lower(),
        "crawled_at": crawled_at_val or utc_now_iso(),
        "raw_item": raw_item,
    }
    return normalized, None


def _normalize_creator_header(
    platform: str,
    creator: Dict[str, Any],
    *,
    strict_identity: bool = False,
    strict_acceptance: bool = False,
) -> Dict[str, Any]:
    if not isinstance(creator, dict):
        raise CreatorParseError("Thiếu object `creator`.")
    profile_url = str(creator.get("profile_url") or "").strip()
    creator_id = str(creator.get("creator_id") or creator.get("sec_uid") or "").strip()
    if strict_identity and (strict_acceptance or profile_url or not creator_id) and detect_platform_from_url(profile_url) != platform:
        raise CreatorParseError("Schema 1.1 cần profile_url chuẩn khớp nền tảng và creator_id.")
    if not profile_url and not creator_id:
        raise CreatorParseError("Thiếu cả `creator.creator_id` lẫn `creator.profile_url`.")

    if profile_url:
        prof_parsed = parse_profile_identifier(profile_url, platform)
        if strict_identity and not prof_parsed["creator_id"]:
            raise CreatorParseError("Schema 1.1 cần ID của creator trong profile_url.")
        if prof_parsed["platform"] and prof_parsed["platform"] != platform:
            raise CreatorParseError(
                f"Creator profile_url ({prof_parsed['platform']}) không khớp platform ({platform})."
            )
        if creator_id and prof_parsed["creator_id"] and creator_id != prof_parsed["creator_id"]:
            raise CreatorParseError(
                f"creator_id ({creator_id}) không khớp ID trong profile_url ({prof_parsed['creator_id']})."
            )
        creator_id = creator_id or str(prof_parsed["creator_id"] or "").strip()
    elif creator_id:
        profile_url = (
            f"https://space.bilibili.com/{creator_id}"
            if platform == "bilibili"
            else f"https://www.douyin.com/user/{creator_id}"
        )

    if not creator_id:
        raise CreatorParseError("Không xác định được `creator_id` (`sec_uid` hoặc Bilibili `mid`).")

    followers_display = str(creator.get("followers_display")).strip() if creator.get("followers_display") not in (None, "") else None
    followers = coerce_exact_int(creator.get("followers"))
    return {
        "profile_key": f"{platform}:{creator_id}",
        "platform": platform,
        "creator_id": creator_id,
        "creator_handle": (str(creator.get("creator_handle") or creator.get("douyin_id") or "").strip() or None),
        "creator_name": (str(creator.get("creator_name") or creator.get("name") or creator.get("display_name") or "").strip() or creator_id),
        "profile_url": profile_url,
        "followers_display": followers_display,
        "followers": followers,
    }


def _infer_crawled_at_fallback(
    crawl_id: Optional[str],
    raw_items: List[Any],
    platform: str,
) -> str:
    """Infer a valid crawled_at timestamp when manual/merged JSON omits `crawl.crawled_at`."""
    if crawl_id:
        m = re.search(r"(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])[_-]?([01]\d|2[0-3])([0-5]\d)", crawl_id)
        if m:
            y, mo, d, hh, mm = m.groups()
            return f"{y}-{mo}-{d}T{hh}:{mm}:00+07:00"
    for raw_item in raw_items:
        if isinstance(raw_item, dict) and raw_item.get("crawled_at"):
            ts, _ = parse_published_at(raw_item.get("crawled_at"), platform=platform)
            if ts:
                return ts
    return utc_now_iso()


_STOP_REASON_ALIASES = {
    "complete": "profile_exhausted",
    "completed": "profile_exhausted",
    "done": "profile_exhausted",
    "ok": "profile_exhausted",
    "finished": "profile_exhausted",
    "no_more": "profile_exhausted",
    "no_more_items": "profile_exhausted",
    "end_of_grid": "profile_exhausted",
    "all_loaded": "profile_exhausted",
    "exhausted": "profile_exhausted",
    "sources_exhausted": "profile_exhausted",
    "merged": "profile_exhausted",
    "manual": "profile_exhausted",
    "manual_curated": "profile_exhausted",
    "curated": "profile_exhausted",
    "incomplete": "partial",
    "truncated": "partial",
    "batch_limit": "href_extraction_batch_limit",
    "href_batch_limit": "href_extraction_batch_limit",
    "aged_out": "aged_out_streak",
    "scan_limit": "scan_limit_reached",
    "target_met": "target_reached",
}


def _normalize_stop_reason(
    crawl_stop: Any,
    stats_stop: Any,
    payload_stop: Any,
    *,
    crawl_meta: Dict[str, Any],
    valid_count: int = 0,
    explicit_target: Optional[int] = None,
) -> str:
    """Normalize nullable/variant Muse stop_reason values into canonical stop reasons."""
    raw_val = ""
    for cand in (crawl_stop, stats_stop, payload_stop):
        if cand is None:
            continue
        s = str(cand).strip()
        if s and s.lower() not in ("none", "null"):
            raw_val = s
            break
    if not raw_val:
        crawl_status = str(crawl_meta.get("crawl_status") or crawl_meta.get("status") or "").strip().lower()
        if crawl_status in ("partial", "incomplete", "truncated"):
            return "partial"
        if explicit_target and explicit_target > 0 and valid_count >= explicit_target:
            return "target_reached"
        return "profile_exhausted"
    slug = re.sub(r"[^a-z0-9]+", "_", raw_val.lower()).strip("_")
    mapped = _STOP_REASON_ALIASES.get(slug, slug)
    if mapped in CREATOR_STOP_REASONS:
        return mapped
    if re.fullmatch(r"[a-z][a-z0-9_]{1,63}", mapped):
        return mapped
    raise CreatorParseError(f"stop_reason không hợp lệ: {raw_val!r}.")


def _infer_platform_from_payload(payload: Dict[str, Any]) -> Optional[str]:
    direct = normalize_platform(payload.get("platform"))
    if direct in SUPPORTED_PLATFORMS:
        return direct
    for key in ("creator",):
        c = payload.get(key)
        if isinstance(c, dict):
            det = detect_platform_from_url(str(c.get("profile_url") or ""))
            if det in SUPPORTED_PLATFORMS:
                return det
    for c in (payload.get("creators") or []):
        if isinstance(c, dict):
            det = detect_platform_from_url(str(c.get("profile_url") or ""))
            if det in SUPPORTED_PLATFORMS:
                return det
    for it in (payload.get("items") or []):
        if isinstance(it, dict):
            det = detect_platform_from_url(str(it.get("video_url") or it.get("url") or ""))
            if det in SUPPORTED_PLATFORMS:
                return det
    return None


def _parse_v1_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    raw_ver = str(payload.get("schema_version") if payload.get("schema_version") is not None else "1.1").strip()
    schema_ver = raw_ver.lstrip("vV") or "1.1"
    if schema_ver not in SUPPORTED_CREATOR_SCHEMA_VERSIONS:
        raise CreatorParseError(f"schema_version không hỗ trợ: {schema_ver!r} (cần '1.0' hoặc '1.1').")

    platform = _infer_platform_from_payload(payload)
    if platform not in SUPPORTED_PLATFORMS:
        raise CreatorParseError(f"platform không hỗ trợ: {payload.get('platform')!r}.")

    strict_acceptance = (schema_ver == CREATOR_SCHEMA_VERSION and is_acceptance_sample(payload))
    strict_identity = schema_ver == CREATOR_SCHEMA_VERSION
    creators_map: Dict[str, Dict[str, Any]] = {}
    creators_list: List[Dict[str, Any]] = []
    raw_creator = payload.get("creator")
    raw_creators_arr = payload.get("creators")
    if isinstance(raw_creator, dict) and raw_creator:
        c_primary = _normalize_creator_header(platform, raw_creator, strict_identity=strict_identity, strict_acceptance=strict_acceptance)
        creators_map[c_primary["creator_id"]] = c_primary
        creators_list.append(c_primary)
    if isinstance(raw_creators_arr, list):
        for c_entry in raw_creators_arr:
            if not isinstance(c_entry, dict):
                continue
            c_norm = _normalize_creator_header(platform, c_entry, strict_identity=strict_identity, strict_acceptance=strict_acceptance)
            if c_norm["creator_id"] not in creators_map:
                creators_map[c_norm["creator_id"]] = c_norm
                creators_list.append(c_norm)
    if not creators_list:
        creator_meta = _normalize_creator_header(platform, raw_creator or {}, strict_identity=strict_identity, strict_acceptance=strict_acceptance)
        creators_map[creator_meta["creator_id"]] = creator_meta
        creators_list.append(creator_meta)
    else:
        creator_meta = creators_list[0]

    crawl_meta = payload.get("crawl") if isinstance(payload.get("crawl"), dict) else {}
    source_meta = payload.get("source") if isinstance(payload.get("source"), dict) else {}
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise CreatorParseError("Thiếu mảng `items` trong Creator Crawl JSON v1.")

    request_id = str(payload.get("request_id") or crawl_meta.get("request_id") or source_meta.get("request_id") or "").strip() or None
    crawl_id = str(payload.get("crawl_id") or crawl_meta.get("crawl_id") or source_meta.get("crawl_id") or "").strip() or None
    if strict_acceptance:
        for key in ("request_id", "crawl_id"):
            if payload.get(key) and crawl_meta.get(key) and str(payload[key]).strip() != str(crawl_meta[key]).strip():
                raise CreatorParseError(f"{key} trong root và crawl không khớp.")
    drive_folder_id = str(
        payload.get("drive_folder_id") or crawl_meta.get("drive_folder_id") or ""
    ).strip() or None
    raw_crawled_at = crawl_meta.get("crawled_at") or payload.get("crawled_at") or source_meta.get("captured_at")
    has_explicit_crawled_at = isinstance(raw_crawled_at, str) and bool(raw_crawled_at.strip())
    if has_explicit_crawled_at:
        parsed_crawled_at, _ = parse_published_at(raw_crawled_at, platform)
        if not parsed_crawled_at:
            if strict_acceptance:
                raise CreatorParseError("Schema 1.1 cần crawl.crawled_at hợp lệ.")
            crawled_at_default = _infer_crawled_at_fallback(crawl_id, raw_items, platform)
        else:
            crawled_at_default = parsed_crawled_at
    else:
        crawled_at_default = _infer_crawled_at_fallback(crawl_id, raw_items, platform)

    valid_items: List[Dict[str, Any]] = []
    excluded_items: List[Dict[str, Any]] = []
    notes_excluded = 0
    invalid_excluded = 0

    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            invalid_excluded += 1
            continue
        if strict_identity and platform == "douyin" and crawl_meta.get("method") == "douyin_web_ui":
            if any(raw_item.get(key) is not None for key in ("views", "views_display", "views_approx")):
                invalid_excluded += 1
                excluded_items.append({"video_id": raw_item.get("video_id"), "reason": "douyin_web_views_must_be_null"})
                continue
        item_cid = str(raw_item.get("creator_id") or "").strip()
        item_creator_meta = creators_map.get(item_cid) or creator_meta
        norm, exc = _build_normalized_item(
            platform=platform,
            creator_meta=item_creator_meta,
            raw_item=raw_item,
            request_id=request_id,
            crawl_id=crawl_id,
            crawled_at_default=crawled_at_default,
            crawl_method=str(crawl_meta.get("method") or "").strip() or None,
            strict_identity=strict_identity,
            strict_acceptance=strict_acceptance,
        )
        if norm is not None:
            valid_items.append(norm)
        elif exc is not None:
            excluded_items.append(exc)
            if exc["reason"] == "note_excluded":
                notes_excluded += 1
            else:
                invalid_excluded += 1

    raw_stats = payload.get("stats") if isinstance(payload.get("stats"), dict) else {}
    crawl_filters = crawl_meta.get("filters") if isinstance(crawl_meta.get("filters"), dict) else {}
    crawl_stop = crawl_meta.get("stop_reason")
    stats_stop = raw_stats.get("stop_reason")

    raw_target = raw_stats.get("target_count")
    if (
        schema_ver == CREATOR_SCHEMA_VERSION
        and isinstance(raw_target, (int, float))
        and not isinstance(raw_target, bool)
        and raw_target < 0
    ):
        raise CreatorParseError("Schema 1.1 cần stats.target_count là số dương.")

    def _first_positive_int(*candidates: Any, fallback: Optional[int] = None) -> Optional[int]:
        for cand in candidates:
            val = coerce_exact_int(cand)
            if val is not None and val > 0:
                return val
        return fallback

    def count(*keys: str, default: Optional[int] = None) -> Optional[int]:
        for key in keys:
            value = coerce_exact_int(raw_stats.get(key))
            if value is not None:
                return value
        return default

    listed_count = count("listed_count", "scanned_count", "grid_items_seen", "grid_total", default=len(raw_items))
    explicit_target = _first_positive_int(
        raw_stats.get("target_count"),
        crawl_meta.get("target_count"),
        crawl_filters.get("target_count"),
        payload.get("target_count"),
        fallback=None,
    )
    resolved_target_count = _first_positive_int(
        explicit_target,
        raw_stats.get("qualified_count"),
        raw_stats.get("qualified_in_file"),
        raw_stats.get("videos_kept"),
        raw_stats.get("listed_count"),
        raw_stats.get("grid_total"),
        len(valid_items),
        len(raw_items),
        fallback=(1 if schema_ver == CREATOR_SCHEMA_VERSION else count("target_count")),
    )
    stop_reason = _normalize_stop_reason(
        crawl_stop,
        stats_stop,
        payload.get("stop_reason"),
        crawl_meta=crawl_meta,
        valid_count=len(valid_items),
        explicit_target=explicit_target,
    )
    if any(it.get("render_order") is not None for it in valid_items):
        valid_items.sort(
            key=lambda it: (
                1 if it.get("render_order") is None else 0,
                int(it["render_order"]) if it.get("render_order") is not None else 0,
            )
        )

    render_policy = payload.get("render_policy") if isinstance(payload.get("render_policy"), dict) else {}

    return {
        "schema_version": schema_ver,
        "source_format": "muse_v1",
        "platform": platform,
        "request_id": request_id,
        "crawl_id": crawl_id,
        "drive_folder_id": drive_folder_id,
        "stop_reason": stop_reason,
        "crawl": crawl_meta,
        "render_policy": render_policy,
        "reference_time": (crawled_at_default if strict_identity else crawl_meta.get("crawled_at")) or payload.get("measured_at"),
        "filters_hint": crawl_meta.get("filters") if isinstance(crawl_meta.get("filters"), dict) else {},
        "creators": creators_list,
        "items": valid_items,
        "excluded_items": excluded_items,
        "stats": {
            "total_input_items": len(raw_items),
            "scanned_count": listed_count,
            "listed_count": listed_count,
            "enriched_count": count("enriched_count"),
            "qualified_count": count("qualified_count", "videos_kept", "qualified_in_file", "qualified_total_in_grid", default=len(valid_items)),
            "qualified_beyond_target": count("qualified_beyond_target"),
            "target_count": resolved_target_count,
            "filter_excluded": count("filter_excluded", "below_filter_excluded", "below_floor"),
            "filter_exclusion_reasons": {
                key: coerce_exact_int(value) for key, value in
                (raw_stats["filter_exclusion_reasons"].items() if isinstance(raw_stats.get("filter_exclusion_reasons"), dict) else ())
            },
            "duplicates_in_registry": count("duplicates_in_registry"),
            "valid_videos_count": len(valid_items),
            "notes_excluded": max(count("notes_excluded", default=0), notes_excluded),
            "invalid_excluded": invalid_excluded,
            "grid_items_diagnostic": count("grid_items_seen", "grid_total", default=0),
            "stop_reason": stop_reason,
        },
    }


def _parse_discovery_sample_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Adapt multi-creator discovery sample JSON (like `douyin_discovery_sample_20261128.json`).

    Explicitly ignores `grid_sample[]` for item matching because grid entries lack `video_id`.
    """
    platform = normalize_platform(payload.get("platform"))
    if platform not in SUPPORTED_PLATFORMS:
        raise CreatorParseError(f"Discovery sample có platform không hỗ trợ: {payload.get('platform')!r}.")

    creators_raw = payload.get("creators")
    if not isinstance(creators_raw, list) or not creators_raw:
        raise CreatorParseError("Discovery payload thiếu mảng `creators`.")

    measured_at = payload.get("measured_at")
    request_id = str(payload.get("request_id") or "").strip() or None
    crawl_id = str(payload.get("crawl_id") or "").strip() or None
    drive_folder_id = str(payload.get("drive_folder_id") or "").strip() or None

    creators: List[Dict[str, Any]] = []
    valid_items: List[Dict[str, Any]] = []
    excluded_items: List[Dict[str, Any]] = []
    notes_excluded = 0
    invalid_excluded = 0
    grid_diag_total = 0
    total_enriched = 0

    for raw_c in creators_raw:
        if not isinstance(raw_c, dict):
            continue
        creator_meta = _normalize_creator_header(platform, raw_c)
        creators.append(creator_meta)
        grid_diag_total += len(raw_c.get("grid_sample") or [])

        enriched = raw_c.get("enriched_items") or []
        for raw_item in enriched:
            if not isinstance(raw_item, dict):
                invalid_excluded += 1
                continue
            total_enriched += 1
            norm, exc = _build_normalized_item(
                platform=platform,
                creator_meta=creator_meta,
                raw_item=raw_item,
                request_id=request_id,
                crawl_id=crawl_id,
                crawled_at_default=measured_at,
            )
            if norm is not None:
                valid_items.append(norm)
            elif exc is not None:
                excluded_items.append(exc)
                if exc["reason"] == "note_excluded":
                    notes_excluded += 1
                else:
                    invalid_excluded += 1

    return {
        "schema_version": "discovery_adapter_1.0",
        "source_format": "discovery_sample",
        "platform": platform,
        "request_id": request_id,
        "crawl_id": crawl_id,
        "drive_folder_id": drive_folder_id,
        "reference_time": measured_at,
        "filters_hint": {},
        "creators": creators,
        "items": valid_items,
        "excluded_items": excluded_items,
        "stats": {
            "total_input_items": total_enriched,
            "valid_videos_count": len(valid_items),
            "notes_excluded": notes_excluded,
            "invalid_excluded": invalid_excluded,
            "grid_items_diagnostic": grid_diag_total,
        },
    }


def parse_creator_crawl_payload(raw_payload: Any) -> Dict[str, Any]:
    """Parse Muse Creator Crawler v1 JSON or adapt a discovery sample payload."""
    if isinstance(raw_payload, (bytes, bytearray)):
        raw_payload = raw_payload.decode("utf-8-sig")
    if isinstance(raw_payload, str):
        try:
            payload = json.loads(raw_payload)
        except json.JSONDecodeError as exc:
            raise CreatorParseError(f"JSON không hợp lệ: {exc}") from exc
    else:
        payload = raw_payload

    if not isinstance(payload, dict):
        raise CreatorParseError("Payload Creator Crawl phải là JSON object.")

    if "schema_version" in payload or (
        isinstance(payload.get("items"), list)
        and any(k in payload for k in ("creator", "platform", "creators"))
    ):
        return _parse_v1_payload(payload)
    if isinstance(payload.get("creators"), list):
        return _parse_discovery_sample_payload(payload)
    raise CreatorParseError("Không nhận diện được JSON Creator Crawler (cần schema_version 1.0/1.1 hoặc mẫu creators[]).")
