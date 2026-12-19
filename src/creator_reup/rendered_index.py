"""Durable index of already-rendered/uploaded videos across `reup_work`, `video_lifecycle_registry.json`, and `output/final`."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, Optional, Set, Tuple

from .models import canonicalize_video_url

_RENDERED_LIFECYCLE_STATUSES = {
    "rendered",
    "ready_on_drive",
    "scheduled",
    "published",
    "archived",
    "local_deleted",
}


def extract_source_ref(raw_val: object, *, platform_hint: str = "") -> Tuple[str, str]:
    """Extract normalized `(platform, source_video_id)` from a video_key, URL, or raw ID."""
    text = str(raw_val or "").strip()
    if not text:
        return "", ""

    low = text.lower()
    if low.startswith(("douyin:", "bilibili:")):
        plat, _, rest = text.partition(":")
        return plat.strip().lower(), rest.strip()

    plat = str(platform_hint or "").strip().lower()
    if not plat:
        if "douyin.com" in low or "iesdouyin.com" in low:
            plat = "douyin"
        elif "bilibili.com" in low or "b23.tv" in low:
            plat = "bilibili"

    if plat == "douyin" or "douyin.com" in low or "iesdouyin.com" in low:
        m = re.search(r"/(?:video|note)/(\d{8,})", text)
        if m:
            return "douyin", m.group(1)
        m2 = re.search(r"(?:modal_id|aweme_id)=(\d{8,})", text)
        if m2:
            return "douyin", m2.group(1)

    if plat == "bilibili" or "bilibili.com" in low:
        m = re.search(r"/(?:video)/(BV[0-9A-Za-z]+)", text, re.IGNORECASE)
        if m:
            return "bilibili", m.group(1)

    if plat in ("douyin", "bilibili") and re.fullmatch(r"\d{8,}|BV[0-9A-Za-z]+", text, re.IGNORECASE):
        return plat, text

    return "", ""


def collect_durable_rendered_refs(output_dir: Path) -> Dict[str, Set[str]]:
    """Collect durable rendered `video_keys`, `canonical_urls`, and `source_ids` from disk records."""
    video_keys: Set[str] = set()
    canonical_urls: Set[str] = set()
    source_ids: Set[str] = set()

    def _add_ref(raw_val: object, *, platform_hint: str = "") -> None:
        text = str(raw_val or "").strip()
        if not text:
            return
        plat, sid = extract_source_ref(text, platform_hint=platform_hint)
        if plat and sid:
            vkey = f"{plat}:{sid}"
            video_keys.add(vkey)
            source_ids.add(sid)
            canon = canonicalize_video_url(text if "://" in text else "", platform=plat, video_id=sid)
            if canon:
                canonical_urls.add(canon)
        elif "://" in text:
            canon = canonicalize_video_url(text, platform=platform_hint or None)
            if canon:
                canonical_urls.add(canon)

    if not output_dir.is_dir():
        return {"video_keys": video_keys, "canonical_urls": canonical_urls, "source_ids": source_ids}

    # 1. Final Vault bundles still present (either local MP4 or Drive backup exists)
    final_dir = output_dir / "final"
    if final_dir.is_dir():
        for meta_p in final_dir.rglob("meta.json"):
            parent = meta_p.parent
            has_backing = (parent / "drive_meta.json").is_file() or any(parent.glob("*.mp4"))
            if not has_backing:
                continue
            try:
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(meta, dict):
                continue
            plat_hint = str(meta.get("platform") or meta.get("source_platform") or "").strip().lower()
            for field in ("creator_video_key", "source_video_id", "source_post_id", "source_url", "post_url"):
                _add_ref(meta.get(field), platform_hint=plat_hint)

    # 2. Video Lifecycle Registry (`output/video_lifecycle_registry.json`)
    vlc_path = output_dir / "video_lifecycle_registry.json"
    if vlc_path.is_file():
        try:
            vlc_data = json.loads(vlc_path.read_text(encoding="utf-8"))
            items = vlc_data.get("items") if isinstance(vlc_data, dict) else None
            if isinstance(items, dict):
                for rec in items.values():
                    if not isinstance(rec, dict):
                        continue
                    st = str(rec.get("status") or "").strip().lower()
                    sh_st = str(rec.get("sheet_status") or "").strip()
                    has_asset = (
                        st in _RENDERED_LIFECYCLE_STATUSES
                        or bool(rec.get("drive_deleted"))
                        or bool(rec.get("local_deleted"))
                        or bool(str(rec.get("drive_file_id") or "").strip())
                        or bool(str(rec.get("drive_video_folder_id") or "").strip())
                        or bool(str(rec.get("file_name") or "").strip())
                        or bool(str(rec.get("reel_url") or "").strip())
                        or sh_st in ("Đã đăng", "Đã xóa")
                    )
                    if not has_asset or st == "deleted":
                        continue
                    plat_hint = str(rec.get("platform") or "").strip().lower()
                    if not plat_hint:
                        vt = str(rec.get("video_type") or "").strip().lower()
                        if "douyin" in vt:
                            plat_hint = "douyin"
                        elif "bilibili" in vt:
                            plat_hint = "bilibili"
                    _add_ref(rec.get("source_post_id"), platform_hint=plat_hint)
                    _add_ref(rec.get("post_url"), platform_hint=plat_hint)
        except Exception:
            pass

    # 3. Reup Studio durable job JSONs (`output/reup_work/<job_id>/job.json`)
    reup_work_dir = output_dir / "reup_work"
    if reup_work_dir.is_dir():
        for job_p in reup_work_dir.glob("*/job.json"):
            try:
                job = json.loads(job_p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(job, dict):
                continue
            if job.get("dedup_unlocked"):
                continue
            if str(job.get("status") or "").strip().lower() != "done":
                continue
            out_fn = str(job.get("output_filename") or "").strip().replace("\\", "/").lstrip("/")
            if not out_fn:
                continue
            out_path = final_dir / out_fn if final_dir.is_dir() else None
            backing_exists = (
                str(job.get("drive_status") or "").strip().lower() == "uploaded"
                or bool(str(job.get("drive_file_id") or "").strip())
                or (out_path is not None and (out_path.is_file() or (out_path.parent / "drive_meta.json").is_file()))
            )
            if not backing_exists:
                continue
            plat_hint = str(job.get("platform") or "").strip().lower()
            _add_ref(job.get("creator_video_key"), platform_hint=plat_hint)
            _add_ref(job.get("source_url"), platform_hint=plat_hint)

    return {"video_keys": video_keys, "canonical_urls": canonical_urls, "source_ids": source_ids}
