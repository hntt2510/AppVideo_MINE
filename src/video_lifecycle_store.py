"""Unified Video Lifecycle & 3-Layer Deduplication Registry.

Tracks every piece of content across the full pipeline:
  crawled -> editing -> rendered -> ready_on_drive -> scheduled -> published -> archived

Persists locally to `output/video_lifecycle_registry.json` AND optionally syncs via
`db_store` (`studio_settings` key `video_lifecycle_registry`, which automatically syncs
with Supabase across machines) so deduplication still works even after MP4 files are
deleted from both local disk and Google Drive.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

SRC_DIR = Path(__file__).resolve().parent
BASE_DIR = SRC_DIR.parent
DEFAULT_REGISTRY_PATH = BASE_DIR / "output" / "video_lifecycle_registry.json"

LIFECYCLE_STATUSES = (
    "crawled",
    "editing",
    "rendered",
    "ready_on_drive",
    "scheduled",
    "published",
    "archived",
)

STATUS_RANK = {status: idx for idx, status in enumerate(LIFECYCLE_STATUSES, start=1)}

STATUS_LABELS_VI = {
    "crawled": "Mới crawl",
    "editing": "Đang edit",
    "rendered": "Đã render local",
    "ready_on_drive": "Đã lên Drive",
    "scheduled": "Đã lên lịch",
    "published": "Đã đăng",
    "archived": "Lưu trữ / Đã xóa file",
}

PLATFORMS = ("facebook", "youtube", "tiktok", "threads")
VIDEO_TYPES = ("threads_meme", "reup_douyin", "reup_bilibili", "manual")

_LOCK = threading.RLock()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def normalize_post_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    raw = raw.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return raw.lower()


def compute_content_hash(title: str = "", text: str = "", author: str = "") -> str:
    """Compute a deterministic SHA-256 fingerprint from normalized post content."""
    parts = [
        re.sub(r"\s+", " ", str(author or "").strip().lstrip("@").lower()),
        re.sub(r"\s+", " ", str(title or "").strip().lower()),
        re.sub(r"\s+", " ", str(text or "").strip().lower()),
    ]
    joined = "|".join(p for p in parts if p)
    if not joined:
        return ""
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def _default_platforms_map(existing: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    base = {
        pl: {"status": "none", "url": "", "published_at": "", "task_id": "", "error": ""}
        for pl in PLATFORMS
    }
    if isinstance(existing, dict):
        for pl, val in existing.items():
            key = str(pl or "").strip().lower()
            if key in base and isinstance(val, dict):
                merged = dict(base[key])
                for field in ("status", "url", "published_at", "task_id", "error"):
                    if val.get(field) not in (None, ""):
                        merged[field] = str(val[field])
                base[key] = merged
    return base


def _merge_record(existing: Dict[str, Any], incoming: Dict[str, Any], *, force_status: bool = False) -> Dict[str, Any]:
    out = dict(existing or {})
    for field in (
        "id",
        "source_post_id",
        "post_url",
        "content_hash",
        "video_type",
        "title",
        "author",
        "file_name",
        "drive_file_id",
        "drive_url",
        "drive_video_folder_id",
        "drive_trashed_at",
        "local_purged_at",
        "sheet_status",
        "sheet_row_stt",
        "reel_url",
        "media_id",
        "content_id",
        "created_at",
    ):
        val = incoming.get(field)
        if val not in (None, ""):
            out[field] = val

    # Special booleans
    for bfield in ("local_deleted", "drive_deleted"):
        if bfield in incoming and incoming[bfield] is not None:
            out[bfield] = bool(incoming[bfield])

    # Status advancement (never downgrade unless force_status=True)
    inc_status = str(incoming.get("status") or "").strip().lower()
    cur_status = str(out.get("status") or "").strip().lower()
    if inc_status in STATUS_RANK:
        if force_status or cur_status not in STATUS_RANK or STATUS_RANK[inc_status] >= STATUS_RANK[cur_status]:
            out["status"] = inc_status
    elif cur_status not in STATUS_RANK:
        out["status"] = "crawled"

    # Merge per-platform state
    merged_platforms = _default_platforms_map(out.get("platforms"))
    inc_platforms = incoming.get("platforms")
    if isinstance(inc_platforms, dict):
        for pl, pinfo in inc_platforms.items():
            pkey = str(pl or "").strip().lower()
            if pkey not in merged_platforms or not isinstance(pinfo, dict):
                continue
            cur_p = dict(merged_platforms[pkey])
            for k in ("status", "url", "published_at", "task_id", "error"):
                if pinfo.get(k) not in (None, ""):
                    cur_p[k] = str(pinfo[k])
            merged_platforms[pkey] = cur_p
    out["platforms"] = merged_platforms

    # Auto-promote aggregate status if any platform is published/scheduled
    all_pl_statuses = [p.get("status", "none") for p in merged_platforms.values()]
    if "published" in all_pl_statuses and STATUS_RANK.get(out.get("status", ""), 0) < STATUS_RANK["published"]:
        if not force_status:
            out["status"] = "published"
    elif "scheduled" in all_pl_statuses and STATUS_RANK.get(out.get("status", ""), 0) < STATUS_RANK["scheduled"]:
        if not force_status:
            out["status"] = "scheduled"

    out["created_at"] = out.get("created_at") or _now_iso()
    out["updated_at"] = incoming.get("updated_at") or _now_iso()
    out["status_label"] = STATUS_LABELS_VI.get(out["status"], out["status"])
    return out


def _normalize_registry(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    if not isinstance(raw, dict):
        return {"version": 1, "updated_at": _now_iso(), "items": {}}
    items = raw.get("items")
    if not isinstance(items, dict):
        # Allow flat map fallback
        items = {k: v for k, v in raw.items() if isinstance(v, dict)}
    cleaned: Dict[str, Dict[str, Any]] = {}
    for k, v in items.items():
        if isinstance(v, dict):
            rec = _merge_record({"id": str(v.get("id") or k)}, v, force_status=True)
            cleaned[rec["id"]] = rec
    return {
        "version": int(raw.get("version") or 1),
        "updated_at": str(raw.get("updated_at") or _now_iso()),
        "items": cleaned,
    }


def _find_matching_key(items: Dict[str, Dict[str, Any]], candidate: Dict[str, Any]) -> Optional[str]:
    cid = str(candidate.get("id") or "").strip()
    if cid and cid in items:
        return cid
    src_id = str(candidate.get("source_post_id") or "").strip()
    norm_url = normalize_post_url(candidate.get("post_url") or "")
    chash = str(candidate.get("content_hash") or "").strip()
    fname = str(candidate.get("file_name") or "").strip()

    # Layer 1: exact source_post_id
    if src_id:
        for k, rec in items.items():
            if str(rec.get("source_post_id") or "").strip() == src_id:
                return k
    # Layer 2: normalized post_url
    if norm_url:
        for k, rec in items.items():
            if normalize_post_url(rec.get("post_url") or "") == norm_url:
                return k
    # Layer 3: content_hash
    if chash:
        for k, rec in items.items():
            if str(rec.get("content_hash") or "").strip() == chash:
                return k
    # Layer 4: rendered file_name
    if fname:
        for k, rec in items.items():
            if str(rec.get("file_name") or "").strip() == fname:
                return k
    return None


def _derive_record_id(candidate: Dict[str, Any]) -> str:
    for field, prefix in (
        ("id", ""),
        ("source_post_id", "post:"),
        ("content_hash", "hash:"),
        ("file_name", "file:"),
    ):
        val = str(candidate.get(field) or "").strip()
        if val:
            if field == "content_hash":
                val = val[:16]
            return f"{prefix}{val}"
    norm_url = normalize_post_url(candidate.get("post_url") or "")
    if norm_url:
        return f"url:{hashlib.sha256(norm_url.encode('utf-8')).hexdigest()[:16]}"
    return f"rec:{int(time.time() * 1000)}"


def _load_db_registry_payload() -> Optional[Dict[str, Any]]:
    try:
        import db_store

        settings = db_store.get_studio_settings()
        raw = settings.get("video_lifecycle_registry")
        if raw and raw != "{}":
            return _normalize_registry(raw)
    except Exception:
        pass
    return None


def _save_db_registry_payload(registry: Dict[str, Any]) -> None:
    try:
        import db_store

        # Keep serialized payload compact
        payload = json.dumps(registry, ensure_ascii=False, separators=(",", ":"))
        db_store.save_studio_settings({"video_lifecycle_registry": payload})
    except Exception:
        pass


def load_lifecycle_registry(
    registry_path: Optional[Path | str] = None,
    *,
    sync_db: bool = True,
) -> Dict[str, Any]:
    path = Path(registry_path) if registry_path else DEFAULT_REGISTRY_PATH
    with _LOCK:
        local_reg: Dict[str, Any] = {"version": 1, "updated_at": _now_iso(), "items": {}}
        if path.is_file():
            try:
                local_reg = _normalize_registry(json.loads(path.read_text(encoding="utf-8")))
            except Exception:
                pass

        if sync_db:
            remote_reg = _load_db_registry_payload()
            if remote_reg and remote_reg.get("items"):
                merged_items = dict(local_reg["items"])
                for _, rrec in remote_reg["items"].items():
                    match_key = _find_matching_key(merged_items, rrec)
                    if match_key:
                        merged_items[match_key] = _merge_record(merged_items[match_key], rrec)
                    else:
                        merged_items[rrec["id"]] = rrec
                local_reg["items"] = merged_items
        return local_reg


def save_lifecycle_registry(
    registry: Dict[str, Any],
    registry_path: Optional[Path | str] = None,
    *,
    sync_db: bool = True,
) -> Dict[str, Any]:
    path = Path(registry_path) if registry_path else DEFAULT_REGISTRY_PATH
    norm = _normalize_registry(registry)
    norm["updated_at"] = _now_iso()
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(norm, ensure_ascii=False, indent=2), encoding="utf-8")
        if sync_db:
            _save_db_registry_payload(norm)
    return norm


def upsert_lifecycle_record(
    record_data: Dict[str, Any],
    registry_path: Optional[Path | str] = None,
    *,
    force_status: bool = False,
    sync_db: bool = True,
) -> Dict[str, Any]:
    with _LOCK:
        reg = load_lifecycle_registry(registry_path, sync_db=sync_db)
        items = reg["items"]
        payload = dict(record_data or {})
        if not payload.get("content_hash") and (payload.get("title") or payload.get("text")):
            payload["content_hash"] = compute_content_hash(
                title=payload.get("title", ""),
                text=payload.get("text", ""),
                author=payload.get("author", ""),
            )
        match_key = _find_matching_key(items, payload)
        if match_key:
            updated = _merge_record(items[match_key], payload, force_status=force_status)
            items[match_key] = updated
        else:
            rec_id = _derive_record_id(payload)
            payload["id"] = rec_id
            updated = _merge_record({}, payload, force_status=True)
            items[rec_id] = updated
        save_lifecycle_registry(reg, registry_path, sync_db=sync_db)
        return updated


def upsert_lifecycle_records_batch(
    records: Iterable[Dict[str, Any]],
    registry_path: Optional[Path | str] = None,
    *,
    force_status: bool = False,
    sync_db: bool = True,
) -> Dict[str, Any]:
    """Batch upsert tombstone/lifecycle records in a single lock & single disk/DB write."""
    batch = [dict(r) for r in (records or []) if isinstance(r, dict)]
    if not batch:
        return {"upserted": 0}
    with _LOCK:
        reg = load_lifecycle_registry(registry_path, sync_db=sync_db)
        items = reg["items"]
        count = 0
        for payload in batch:
            if not payload.get("content_hash") and (payload.get("title") or payload.get("text")):
                payload["content_hash"] = compute_content_hash(
                    title=payload.get("title", ""),
                    text=payload.get("text", ""),
                    author=payload.get("author", ""),
                )
            match_key = _find_matching_key(items, payload)
            if match_key:
                items[match_key] = _merge_record(items[match_key], payload, force_status=force_status)
            else:
                rec_id = _derive_record_id(payload)
                payload["id"] = rec_id
                items[rec_id] = _merge_record({}, payload, force_status=True)
            count += 1
        save_lifecycle_registry(reg, registry_path, sync_db=sync_db)
        return {"upserted": count}


def _extract_tombstone_source_ref(raw_val: object, *, platform_hint: str = "") -> tuple[str, str]:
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


def get_all_dedup_tombstones(
    registry_path: Optional[Path | str] = None,
    *,
    sync_db: bool = False,
) -> Dict[str, Any]:
    """Return all durable dedup keys (including items already trashed on Drive or deleted locally)."""
    reg = load_lifecycle_registry(registry_path, sync_db=sync_db)
    items = reg.get("items") or {}
    video_keys = set()
    canonical_urls = set()
    source_ids = set()
    drive_folder_ids = set()
    records: List[Dict[str, Any]] = []

    tombstone_statuses = {"rendered", "ready_on_drive", "scheduled", "published", "archived", "local_deleted"}
    for rec in items.values():
        if not isinstance(rec, dict):
            continue
        st = str(rec.get("status") or "").strip().lower()
        sh_st = str(rec.get("sheet_status") or "").strip()
        is_tomb = (
            st in tombstone_statuses
            or bool(rec.get("drive_deleted"))
            or bool(rec.get("local_deleted"))
            or bool(str(rec.get("drive_file_id") or "").strip())
            or bool(str(rec.get("drive_video_folder_id") or "").strip())
            or bool(str(rec.get("reel_url") or "").strip())
            or sh_st in ("Đã đăng", "Đã xóa")
        )
        if not is_tomb or st == "deleted":
            continue

        plat_hint = str(rec.get("platform") or "").strip().lower()
        if not plat_hint:
            vt = str(rec.get("video_type") or "").strip().lower()
            if "douyin" in vt:
                plat_hint = "douyin"
            elif "bilibili" in vt:
                plat_hint = "bilibili"

        vfid = str(rec.get("drive_video_folder_id") or "").strip()
        if vfid:
            drive_folder_ids.add(vfid)

        rec_vkey = ""
        rec_canon = ""
        rec_sid = ""
        for raw in (rec.get("source_post_id"), rec.get("post_url")):
            val = str(raw or "").strip()
            if not val:
                continue
            plat, sid = _extract_tombstone_source_ref(val, platform_hint=plat_hint)
            if plat and sid:
                vk = f"{plat}:{sid}"
                video_keys.add(vk)
                source_ids.add(sid)
                if not rec_vkey:
                    rec_vkey = vk
                    rec_sid = sid
                if plat == "douyin":
                    canon = f"https://www.douyin.com/video/{sid}"
                    canonical_urls.add(canon)
                    rec_canon = rec_canon or canon
                elif plat == "bilibili":
                    canon = f"https://www.bilibili.com/video/{sid}"
                    canonical_urls.add(canon)
                    rec_canon = rec_canon or canon
            elif "://" in val:
                norm_u = normalize_post_url(val)
                if norm_u:
                    canonical_urls.add(norm_u)
                    rec_canon = rec_canon or norm_u

        if rec_vkey or rec_canon or vfid:
            records.append({
                "video_key": rec_vkey,
                "canonical_url": rec_canon,
                "source_video_id": rec_sid,
                "drive_video_folder_id": vfid,
                "reel_url": str(rec.get("reel_url") or ""),
                "sheet_status": sh_st,
                "status": st,
                "title": str(rec.get("title") or ""),
            })

    return {
        "video_keys": video_keys,
        "canonical_urls": canonical_urls,
        "source_ids": source_ids,
        "drive_folder_ids": drive_folder_ids,
        "records": records,
    }


def delete_lifecycle_records(
    file_names: Iterable[str],
    *,
    folders: Iterable[str] = (),
    registry_path: Optional[Path | str] = None,
    sync_db: bool = True,
) -> Dict[str, Any]:
    """Remove deleted vault items from lifecycle registry (local + DB) so they stay gone & unlock dedup."""
    norm_files = {
        str(fn or "").strip().replace("\\", "/").lstrip("/")
        for fn in (file_names or [])
        if str(fn or "").strip()
    }
    norm_folders = {
        str(fd or "").strip().replace("\\", "/").strip("/")
        for fd in (folders or [])
        if str(fd or "").strip()
    }
    if not norm_files and not norm_folders:
        return {"removed_count": 0, "removed_source_ids": [], "removed_post_urls": [], "removed_files": []}

    removed_source_ids: List[str] = []
    removed_post_urls: List[str] = []
    removed_files: List[str] = []
    removed_keys: List[str] = []

    with _LOCK:
        reg = load_lifecycle_registry(registry_path, sync_db=sync_db)
        items = reg.get("items") or {}
        for k, rec in list(items.items()):
            rec_fn = str(rec.get("file_name") or "").strip().replace("\\", "/").lstrip("/")
            rec_dir = rec_fn.rsplit("/", 1)[0] if "/" in rec_fn else ""
            matched = False
            if rec_fn and rec_fn in norm_files:
                matched = True
            elif rec_dir and rec_dir in norm_folders:
                matched = True
            elif rec_fn and any(rec_fn.startswith(fd + "/") for fd in norm_folders):
                matched = True
            if matched:
                removed_keys.append(k)
                if rec_fn:
                    removed_files.append(rec_fn)
                sid = str(rec.get("source_post_id") or "").strip()
                if sid:
                    removed_source_ids.append(sid)
                purl = str(rec.get("post_url") or "").strip()
                if purl:
                    removed_post_urls.append(purl)

        if removed_keys:
            for k in removed_keys:
                items.pop(k, None)
            reg["items"] = items
            save_lifecycle_registry(reg, registry_path, sync_db=sync_db)

    return {
        "removed_count": len(removed_keys),
        "removed_source_ids": list(dict.fromkeys(removed_source_ids)),
        "removed_post_urls": list(dict.fromkeys(removed_post_urls)),
        "removed_files": list(dict.fromkeys(removed_files)),
    }


def find_duplicate_match(
    *,
    source_post_id: str = "",
    post_url: str = "",
    content_hash: str = "",
    title: str = "",
    text: str = "",
    author: str = "",
    file_name: str = "",
    registry_path: Optional[Path | str] = None,
    sync_db: bool = False,
) -> Optional[Dict[str, Any]]:
    chash = content_hash or compute_content_hash(title=title, text=text, author=author)
    reg = load_lifecycle_registry(registry_path, sync_db=sync_db)
    items = reg["items"]
    key = _find_matching_key(
        items,
        {
            "source_post_id": source_post_id,
            "post_url": post_url,
            "content_hash": chash,
            "file_name": file_name,
        },
    )
    if key:
        return items[key]
    return None


def record_crawled_items(
    raw_items: Iterable[Dict[str, Any]],
    registry_path: Optional[Path | str] = None,
    *,
    sync_db: bool = True,
) -> int:
    """Register newly crawled market items with `crawled` baseline if unseen (no-op for existing)."""
    with _LOCK:
        reg = load_lifecycle_registry(registry_path, sync_db=sync_db)
        items = reg["items"]
        added = 0
        for item in raw_items or []:
            if not isinstance(item, dict):
                continue
            post_id = str(item.get("post_id") or item.get("id") or "").strip()
            post_url = str(item.get("post_url") or item.get("source_url") or item.get("url") or "").strip()
            title = str(item.get("title") or "").strip()
            text = str(item.get("caption") or item.get("text") or item.get("content") or "").strip()
            author = str(item.get("author_handle") or item.get("author") or "").strip()
            chash = str(item.get("content_hash") or "").strip() or compute_content_hash(
                title=title, text=text, author=author
            )
            candidate = {
                "source_post_id": post_id,
                "post_url": post_url,
                "content_hash": chash,
                "title": title or text[:90],
                "author": author,
                "video_type": str(item.get("video_type") or "threads_meme"),
                "status": "crawled",
            }
            if _find_matching_key(items, candidate):
                continue
            rec_id = _derive_record_id(candidate)
            candidate["id"] = rec_id
            items[rec_id] = _merge_record({}, candidate, force_status=True)
            added += 1
        if added:
            save_lifecycle_registry(reg, registry_path, sync_db=sync_db)
        return added


def enrich_market_items(
    market_items: List[Dict[str, Any]],
    registry_path: Optional[Path | str] = None,
    *,
    sync_db: bool = True,
) -> List[Dict[str, Any]]:
    """Annotate Market Intelligence items with lifecycle status & duplicate warning."""
    reg = load_lifecycle_registry(registry_path, sync_db=sync_db)
    items = reg["items"]
    enriched: List[Dict[str, Any]] = []
    for raw in market_items or []:
        item = dict(raw)
        post_id = str(item.get("post_id") or item.get("id") or "").strip()
        post_url = str(item.get("post_url") or item.get("source_url") or item.get("url") or "").strip()
        title = str(item.get("title") or "").strip()
        text = str(item.get("caption") or item.get("text") or "").strip()
        author = str(item.get("author_handle") or item.get("author") or "").strip()
        chash = compute_content_hash(title=title, text=text, author=author)
        match_key = _find_matching_key(
            items,
            {
                "source_post_id": post_id,
                "post_url": post_url,
                "content_hash": chash,
            },
        )
        rec = items.get(match_key) if match_key else None
        if rec:
            status = rec.get("status", "crawled")
            is_processed = STATUS_RANK.get(status, 0) >= STATUS_RANK["editing"]
            item["lifecycle_status"] = status
            item["lifecycle_label"] = STATUS_LABELS_VI.get(status, status)
            item["is_duplicate"] = is_processed
            item["lifecycle_record"] = {
                "id": rec.get("id"),
                "status": status,
                "file_name": rec.get("file_name", ""),
                "drive_url": rec.get("drive_url", ""),
                "platforms": rec.get("platforms", {}),
                "updated_at": rec.get("updated_at", ""),
            }
        else:
            item["lifecycle_status"] = "new"
            item["lifecycle_label"] = "Chưa làm"
            item["is_duplicate"] = False
            item["lifecycle_record"] = None
        enriched.append(item)
    return enriched


def sync_from_autopub_contents(
    contents: List[Dict[str, Any]],
    registry_path: Optional[Path | str] = None,
    *,
    sync_db: bool = True,
) -> Dict[str, Any]:
    """Pull platform task statuses & `externalPostUrl` from AutoPub `/content` rows into lifecycle store."""
    with _LOCK:
        reg = load_lifecycle_registry(registry_path, sync_db=sync_db)
        items = reg["items"]
        changed = False
        for post in contents or []:
            if not isinstance(post, dict):
                continue
            title = str(post.get("title") or post.get("caption") or "").strip()
            media_items = post.get("mediaItems") or []
            file_name = ""
            drive_url = ""
            drive_file_id = ""
            for m in media_items:
                if not isinstance(m, dict):
                    continue
                if m.get("fileName") and not file_name:
                    file_name = str(m["fileName"])
                meta = m.get("metadata") if isinstance(m.get("metadata"), dict) else {}
                if meta.get("gdriveFileId") and not drive_file_id:
                    drive_file_id = str(meta["gdriveFileId"])
                if meta.get("gdriveUrl") and not drive_url:
                    drive_url = str(meta["gdriveUrl"])
                url_str = str(m.get("url") or "")
                if url_str.startswith("gdrive:") and not drive_file_id:
                    parts = url_str.split(":", 2)
                    if len(parts) == 3:
                        drive_file_id = parts[2]

            plat_map: Dict[str, Dict[str, Any]] = {}
            for task in post.get("publishingTasks") or []:
                if not isinstance(task, dict):
                    continue
                pl = str(task.get("platform") or "").strip().lower()
                if pl not in PLATFORMS:
                    continue
                t_status = str(task.get("status") or "").strip().upper()
                mapped_status = "none"
                if t_status == "PUBLISHED":
                    mapped_status = "published"
                elif t_status in ("PENDING", "PROCESSING", "QUEUED"):
                    mapped_status = "scheduled"
                elif t_status == "FAILED":
                    mapped_status = "failed"
                plat_map[pl] = {
                    "status": mapped_status,
                    "url": str(task.get("externalPostUrl") or ""),
                    "published_at": str(task.get("publishedAt") or ""),
                    "task_id": str(task.get("id") or ""),
                    "error": str(task.get("errorMessage") or ""),
                }

            post_status = str(post.get("status") or "").upper()
            agg_status = ""
            if post_status in ("PUBLISHED", "PARTIALLY_PUBLISHED"):
                agg_status = "published"
            elif post_status == "SCHEDULED":
                agg_status = "scheduled"

            candidate = {
                "content_id": str(post.get("id") or ""),
                "file_name": file_name,
                "drive_file_id": drive_file_id,
                "drive_url": drive_url,
                "title": title,
                "platforms": plat_map,
            }
            if agg_status:
                candidate["status"] = agg_status

            match_key = _find_matching_key(items, candidate)
            if match_key:
                items[match_key] = _merge_record(items[match_key], candidate)
                changed = True
            elif file_name or plat_map:
                rec_id = _derive_record_id(candidate)
                candidate["id"] = rec_id
                if not candidate.get("status"):
                    candidate["status"] = "ready_on_drive" if drive_file_id else "rendered"
                items[rec_id] = _merge_record({}, candidate, force_status=True)
                changed = True

        if changed:
            save_lifecycle_registry(reg, registry_path, sync_db=sync_db)
        return reg


def build_lifecycle_stats(registry: Dict[str, Any]) -> Dict[str, Any]:
    items = list((registry.get("items") or {}).values())
    by_status = {st: 0 for st in LIFECYCLE_STATUSES}
    by_platform_published = {pl: 0 for pl in PLATFORMS}
    for rec in items:
        st = rec.get("status")
        if st in by_status:
            by_status[st] += 1
        plats = rec.get("platforms") or {}
        for pl in PLATFORMS:
            if (plats.get(pl) or {}).get("status") == "published":
                by_platform_published[pl] += 1
    return {
        "total": len(items),
        "by_status": by_status,
        "by_platform_published": by_platform_published,
    }
