"""Dual-Vault & Profile Storage Manager (Threads Vault vs Reup Vault).

Strictly separates rendered outputs into two independent vaults partitioned by Profile:
  - Threads Vault: `output/final/threads/<profile_slug>/<video_folder>/video.mp4`
                   Google Drive: `AutoPub_Videos/Threads/<profile_name>/`
  - Reup Vault:    `output/final/reup/<profile_slug>/<video_folder>/video.mp4`
                   Google Drive: `AutoPub_Videos/Reup/<profile_name>/`

Also keeps backward compatibility for legacy videos living directly in `output/final/`
and syncs Profile configs + AutoPub account bindings via `db_store` (`studio_settings`).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SRC_DIR = Path(__file__).resolve().parent
BASE_DIR = SRC_DIR.parent
DEFAULT_PROFILES_PATH = BASE_DIR / "data" / "vault_profiles.json"

VALID_VAULTS = ("threads", "reup")
_LOCK = threading.RLock()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def slugify_profile(text: str, *, fallback: str = "default") -> str:
    raw = str(text or "").strip()
    if not raw:
        return fallback
    raw = raw.replace("đ", "d").replace("Đ", "D")
    norm = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", norm).strip("_").lower()
    if not slug:
        # Preserve non-Latin creators deterministically
        h = hashlib.sha1(str(text).encode("utf-8")).hexdigest()[:8]
        return f"ch_{h}"
    if slug in VALID_VAULTS:
        slug = f"{slug}_ch"
    return slug[:48]


def slugify_vietnamese(
    text: str,
    *,
    max_len: int = 56,
    sep: str = "-",
    fallback: str = "video",
) -> str:
    """Turn a Vietnamese/Unicode title into a clean, readable hyphenated filename slug (preserving đ->d)."""
    raw = str(text or "").strip()
    if not raw:
        return fallback
    cleaned = re.sub(
        r"^(?:🎬\s*)?(?:TIÊU ĐỀ|Tiêu đề|Topic|Chủ đề)\s*:\s*",
        "",
        raw,
        flags=re.IGNORECASE,
    ).strip()
    cleaned = cleaned.replace("đ", "d").replace("Đ", "D")
    norm = unicodedata.normalize("NFKD", cleaned).encode("ascii", "ignore").decode("ascii")
    norm = re.sub(r"[^a-zA-Z0-9]+", sep, norm).strip(sep).lower()
    if not norm:
        h = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:6]
        return f"{fallback}-{h}"
    if len(norm) <= max_len:
        return norm
    cut = norm[:max_len].rstrip(sep)
    if sep in cut and len(cut) > int(max_len * 0.6):
        cut = cut.rsplit(sep, 1)[0].rstrip(sep)
    return cut or norm[:max_len]


def build_readable_video_folder_name(
    title: str = "",
    *,
    dt: Optional[datetime] = None,
    fallback: str = "video",
    existing_parent: Optional[Path | str] = None,
) -> str:
    """Build a human-readable folder/file stem `YYYY-MM-DD_HHhMM_<readable-slug>` with collision deduplication."""
    stamp = (dt or datetime.now()).strftime("%Y-%m-%d_%Hh%M")
    slug = slugify_vietnamese(title, max_len=56, sep="-", fallback=fallback)
    base_name = f"{stamp}_{slug}"
    if not existing_parent:
        return base_name
    parent_p = Path(existing_parent)
    cand = base_name
    suffix = 2
    while (parent_p / cand).exists():
        cand = f"{base_name}_{suffix}"
        suffix += 1
    return cand


def _find_video_mp4_in_dir(entry_dir: Path, meta: Optional[Dict[str, Any]] = None) -> Optional[Path]:
    """Resolve primary rendered MP4 inside a video folder (`<folder>.mp4`, `meta['video_file']`, or legacy `video.mp4`)."""
    if isinstance(meta, dict):
        vf = str(meta.get("video_file") or "").strip()
        if vf:
            cand = entry_dir / vf
            if cand.is_file():
                return cand
    same_name = entry_dir / f"{entry_dir.name}.mp4"
    if same_name.is_file():
        return same_name
    legacy_vid = entry_dir / "video.mp4"
    if legacy_vid.is_file():
        return legacy_vid
    for p in sorted(entry_dir.iterdir()):
        if p.is_file() and p.suffix.lower() == ".mp4" and not p.name.startswith("_"):
            return p
    return None


def _default_profiles_data() -> Dict[str, List[Dict[str, Any]]]:
    now = _now_iso()
    return {
        "threads": [
            {
                "id": "threads:default",
                "vault": "threads",
                "name": "Threads Chung",
                "slug": "default",
                "account_ids": [],
                "target_platforms": [],
                "default_hashtags": "#threads #story #xuhuong",
                "posts_per_day": 2,
                "post_times": ["11:30", "19:30"],
                "auto_cleanup_after_publish": True,
                "created_at": now,
                "updated_at": now,
            }
        ],
        "reup": [
            {
                "id": "reup:default",
                "vault": "reup",
                "name": "Reup Chung",
                "slug": "default",
                "account_ids": [],
                "target_platforms": [],
                "default_hashtags": "#review #shorts #viral",
                "posts_per_day": 2,
                "post_times": ["12:00", "20:00"],
                "auto_cleanup_after_publish": True,
                "created_at": now,
                "updated_at": now,
            }
        ],
    }


def _normalize_profile_item(vault: str, raw: Dict[str, Any]) -> Dict[str, Any]:
    name = str(raw.get("name") or raw.get("slug") or "Profile").strip()[:80]
    slug = slugify_profile(raw.get("slug") or name, fallback="default")
    if slug == "default" and vault == "threads" and not raw.get("name"):
        name = "Threads Chung"
    elif slug == "default" and vault == "reup" and not raw.get("name"):
        name = "Reup Chung"
    times_raw = raw.get("post_times")
    if isinstance(times_raw, str):
        times = [t.strip() for t in times_raw.split(",") if re.match(r"^\d{1,2}:\d{2}$", t.strip())]
    elif isinstance(times_raw, list):
        times = [str(t).strip() for t in times_raw if re.match(r"^\d{1,2}:\d{2}$", str(t).strip())]
    else:
        times = ["11:30", "19:30"] if vault == "threads" else ["12:00", "20:00"]
    if not times:
        times = ["11:30", "19:30"] if vault == "threads" else ["12:00", "20:00"]

    try:
        ppd = max(1, min(10, int(raw.get("posts_per_day") or len(times) or 2)))
    except (TypeError, ValueError):
        ppd = 2

    return {
        "id": f"{vault}:{slug}",
        "vault": vault,
        "name": name,
        "slug": slug,
        "creator_id": str(raw.get("creator_id") or "").strip(),
        "account_ids": [str(a).strip() for a in (raw.get("account_ids") or []) if str(a).strip()],
        "target_platforms": [str(p).strip().upper() for p in (raw.get("target_platforms") or []) if str(p).strip()],
        "default_hashtags": str(raw.get("default_hashtags") or "").strip(),
        "posts_per_day": ppd,
        "post_times": times,
        "auto_cleanup_after_publish": bool(raw.get("auto_cleanup_after_publish", True)),
        "created_at": str(raw.get("created_at") or _now_iso()),
        "updated_at": str(raw.get("updated_at") or _now_iso()),
    }


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _is_orphaned_cjk_creator_profile(profile: Dict[str, Any]) -> bool:
    """Return True for legacy auto-created Douyin/Bilibili creator profiles with no bound AutoPub accounts."""
    if profile.get("slug") == "default":
        return False
    if profile.get("account_ids"):
        return False
    return bool(_CJK_RE.search(str(profile.get("name") or "")))


def _merge_unique_str_list(existing: List[str], extra: List[str]) -> List[str]:
    out = list(existing)
    seen = set(out)
    for item in extra:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _normalize_profiles_payload(raw: Any) -> Dict[str, List[Dict[str, Any]]]:
    base = _default_profiles_data()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    if not isinstance(raw, dict):
        return base

    out: Dict[str, List[Dict[str, Any]]] = {"threads": [], "reup": []}
    for vault in VALID_VAULTS:
        seen_slugs = set()
        by_name: Dict[str, Dict[str, Any]] = {}
        for item in raw.get(vault) or []:
            if not isinstance(item, dict):
                continue
            norm = _normalize_profile_item(vault, item)
            if _is_orphaned_cjk_creator_profile(norm):
                continue
            if norm["slug"] in seen_slugs:
                continue
            name_key = norm["name"].strip().casefold()
            if norm["slug"] != "default" and name_key and name_key in by_name:
                target = by_name[name_key]
                target["account_ids"] = _merge_unique_str_list(target["account_ids"], norm["account_ids"])
                target["target_platforms"] = _merge_unique_str_list(target["target_platforms"], norm["target_platforms"])
                continue
            seen_slugs.add(norm["slug"])
            if norm["slug"] != "default" and name_key:
                by_name[name_key] = norm
            out[vault].append(norm)
        if "default" not in seen_slugs:
            out[vault].insert(0, base[vault][0])
    return out


def _load_db_profiles() -> Optional[Dict[str, Any]]:
    try:
        import db_store

        raw = db_store.get_studio_settings().get("vault_profiles")
        if raw and raw != "{}":
            return _normalize_profiles_payload(raw)
    except Exception:
        pass
    return None


def _save_db_profiles(payload: Dict[str, List[Dict[str, Any]]]) -> None:
    try:
        import db_store

        db_store.save_studio_settings({
            "vault_profiles": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        })
    except Exception:
        pass


def load_profiles(
    profiles_path: Optional[Path | str] = None,
    *,
    sync_db: bool = True,
) -> Dict[str, List[Dict[str, Any]]]:
    path = Path(profiles_path) if profiles_path else DEFAULT_PROFILES_PATH
    with _LOCK:
        local_data = _default_profiles_data()
        if path.is_file():
            try:
                local_data = _normalize_profiles_payload(json.loads(path.read_text(encoding="utf-8")))
            except Exception:
                pass
        if sync_db:
            remote_data = _load_db_profiles()
            if remote_data:
                merged: Dict[str, List[Dict[str, Any]]] = {"threads": [], "reup": []}
                for vault in VALID_VAULTS:
                    by_slug = {p["slug"]: p for p in local_data[vault]}
                    for rp in remote_data[vault]:
                        if rp["slug"] not in by_slug or str(rp.get("updated_at") or "") >= str(by_slug[rp["slug"]].get("updated_at") or ""):
                            by_slug[rp["slug"]] = rp
                    merged[vault] = list(by_slug.values())
                return _normalize_profiles_payload(merged)
        return local_data


def save_profiles(
    data: Dict[str, List[Dict[str, Any]]],
    profiles_path: Optional[Path | str] = None,
    *,
    sync_db: bool = True,
) -> Dict[str, List[Dict[str, Any]]]:
    path = Path(profiles_path) if profiles_path else DEFAULT_PROFILES_PATH
    norm = _normalize_profiles_payload(data)
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(norm, ensure_ascii=False, indent=2), encoding="utf-8")
        if sync_db:
            _save_db_profiles(norm)
    return norm


def get_profile(
    vault: str,
    profile_slug: str,
    *,
    profiles_path: Optional[Path | str] = None,
    sync_db: bool = True,
) -> Dict[str, Any]:
    v = vault if vault in VALID_VAULTS else "threads"
    slug = slugify_profile(profile_slug, fallback="default")
    data = load_profiles(profiles_path, sync_db=sync_db)
    for item in data[v]:
        if item["slug"] == slug:
            return item
    return data[v][0]


def upsert_profile(
    vault: str,
    profile_data: Dict[str, Any],
    *,
    profiles_path: Optional[Path | str] = None,
    sync_db: bool = True,
) -> Dict[str, Any]:
    if vault not in VALID_VAULTS:
        raise ValueError(f"Kho không hợp lệ: {vault}")
    with _LOCK:
        data = load_profiles(profiles_path, sync_db=sync_db)
        norm = _normalize_profile_item(vault, {**profile_data, "updated_at": _now_iso()})
        lst = data[vault]
        replaced = False
        for idx, cur in enumerate(lst):
            if cur["slug"] == norm["slug"]:
                norm["created_at"] = cur.get("created_at") or norm["created_at"]
                lst[idx] = norm
                replaced = True
                break
        if not replaced:
            lst.append(norm)
        save_profiles(data, profiles_path, sync_db=sync_db)
        return norm


_LAST_AUTOPUB_PROFILE_SYNC = 0.0


def sync_profiles_from_autopub_accounts(
    accounts: Optional[List[Dict[str, Any]]] = None,
    *,
    force: bool = False,
    profiles_path: Optional[Path | str] = None,
    sync_db: bool = True,
) -> Dict[str, List[Dict[str, Any]]]:
    """Ensure every connected channel in AutoPub Account Pool has a bound Vault Profile."""
    global _LAST_AUTOPUB_PROFILE_SYNC
    now_mono = time.monotonic()
    if accounts is None and not force and (now_mono - _LAST_AUTOPUB_PROFILE_SYNC) < 60.0:
        return load_profiles(profiles_path, sync_db=sync_db)

    if accounts is None:
        try:
            import watermark_helper
            accounts = watermark_helper._fetch_autopub_accounts()
        except Exception:
            accounts = []
    _LAST_AUTOPUB_PROFILE_SYNC = now_mono

    if not accounts:
        return load_profiles(profiles_path, sync_db=sync_db)

    with _LOCK:
        data = load_profiles(profiles_path, sync_db=sync_db)
        changed = False
        now_iso = _now_iso()

        for vault in VALID_VAULTS:
            lst = data[vault]
            by_slug = {p["slug"]: p for p in lst}
            by_name: Dict[str, Dict[str, Any]] = {}
            by_acc_id: Dict[str, Dict[str, Any]] = {}
            for p in lst:
                if p["slug"] != "default":
                    nkey = str(p.get("name") or "").strip().casefold()
                    if nkey and nkey not in by_name:
                        by_name[nkey] = p
                for aid in (p.get("account_ids") or []):
                    by_acc_id[str(aid).strip()] = p

            for acc in accounts:
                if not isinstance(acc, dict):
                    continue
                acc_id = str(acc.get("id") or "").strip()
                acc_name = str(acc.get("accountName") or acc.get("name") or "").strip()
                plat = str(acc.get("platform") or "").strip().upper()
                if not acc_id or not acc_name:
                    continue

                existing = by_acc_id.get(acc_id)
                if not existing:
                    cand_slug = slugify_profile(acc_name, fallback=f"ch_{acc_id[:8]}")
                    if cand_slug in by_slug and by_slug[cand_slug]["slug"] != "default":
                        existing = by_slug[cand_slug]
                if not existing:
                    existing = by_name.get(acc_name.casefold())

                if existing:
                    cur_ids = [str(x).strip() for x in (existing.get("account_ids") or []) if str(x).strip()]
                    if acc_id not in cur_ids:
                        cur_ids.append(acc_id)
                        existing["account_ids"] = cur_ids
                        existing["updated_at"] = now_iso
                        changed = True
                    cur_plats = [str(x).strip().upper() for x in (existing.get("target_platforms") or []) if str(x).strip()]
                    if plat and plat not in cur_plats:
                        cur_plats.append(plat)
                        existing["target_platforms"] = cur_plats
                        existing["updated_at"] = now_iso
                        changed = True
                else:
                    new_slug = slugify_profile(acc_name, fallback=f"ch_{acc_id[:8]}")
                    if new_slug == "default" or new_slug in by_slug:
                        new_slug = f"{new_slug}_{acc_id[:6]}"
                    new_prof = _normalize_profile_item(vault, {
                        "name": acc_name,
                        "slug": new_slug,
                        "account_ids": [acc_id],
                        "target_platforms": [plat] if plat else [],
                        "created_at": now_iso,
                        "updated_at": now_iso,
                    })
                    lst.append(new_prof)
                    by_slug[new_prof["slug"]] = new_prof
                    by_name[acc_name.casefold()] = new_prof
                    by_acc_id[acc_id] = new_prof
                    changed = True

        if changed:
            return save_profiles(data, profiles_path, sync_db=sync_db)
        return data


def delete_profile(
    vault: str,
    profile_slug: str,
    *,
    profiles_path: Optional[Path | str] = None,
    sync_db: bool = True,
) -> bool:
    if vault not in VALID_VAULTS:
        return False
    slug = slugify_profile(profile_slug, fallback="default")
    if slug == "default":
        raise ValueError("Không thể xóa Profile mặc định.")
    with _LOCK:
        data = load_profiles(profiles_path, sync_db=sync_db)
        before = len(data[vault])
        data[vault] = [p for p in data[vault] if p["slug"] != slug]
        if len(data[vault]) != before:
            save_profiles(data, profiles_path, sync_db=sync_db)
            return True
    return False


def resolve_vault_output_dir(
    final_dir: Path | str,
    vault: str,
    profile_slug: str,
    folder_name: str,
) -> Tuple[str, Path]:
    """Return `(rel_folder_from_final_dir, absolute_dir_path)` inside `<final_dir>/<vault>/<profile>/<folder>`."""
    v = vault if vault in VALID_VAULTS else "threads"
    slug = slugify_profile(profile_slug, fallback="default")
    safe_folder = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(folder_name or "").strip()).strip("_.") or f"vid_{int(time.time())}"
    rel_folder = f"{v}/{slug}/{safe_folder}"
    abs_dir = Path(final_dir).resolve() / v / slug / safe_folder
    abs_dir.mkdir(parents=True, exist_ok=True)
    return rel_folder, abs_dir


def infer_vault_and_profile(rel_video: str, meta: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    parts = [p for p in str(rel_video or "").replace("\\", "/").split("/") if p]
    if len(parts) >= 3 and parts[0] in VALID_VAULTS:
        return parts[0], slugify_profile(parts[1], fallback="default")
    m = meta if isinstance(meta, dict) else {}
    mv = str(m.get("vault") or "").strip().lower()
    if mv not in VALID_VAULTS:
        src = str(m.get("source") or "").strip().lower()
        mv = "reup" if (src.startswith("reup") or parts[0].startswith("reup_") or str(m.get("folder") or "").startswith("reup_")) else "threads"
    mslug = slugify_profile(str(m.get("profile_slug") or m.get("creator_name") or "default"), fallback="default")
    return mv, mslug


def _read_video_dir_record(
    entry_dir: Path,
    final_root: Path,
    *,
    vault_hint: Optional[str] = None,
    profile_slug_hint: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    meta: Dict[str, Any] = {}
    meta_p = entry_dir / "meta.json"
    if meta_p.is_file():
        try:
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    vid_p = _find_video_mp4_in_dir(entry_dir, meta)
    drive_meta: Dict[str, Any] = {}
    dm_p = entry_dir / "drive_meta.json"
    if dm_p.is_file():
        try:
            drive_meta = json.loads(dm_p.read_text(encoding="utf-8"))
        except Exception:
            pass

    has_drive_copy = bool(str(drive_meta.get("driveFileId") or "").strip())
    if not vid_p and not has_drive_copy:
        return None
    cap_txt = ""
    cap_p = entry_dir / "caption.txt"
    if cap_p.is_file():
        try:
            cap_txt = cap_p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            pass
    rel_dir = entry_dir.resolve().relative_to(final_root).as_posix()
    if vid_p:
        rel_video = f"{rel_dir}/{vid_p.name}"
        local_deleted = False
        mtime_val = vid_p.stat().st_mtime
        file_size_val = vid_p.stat().st_size
    else:
        dm_fn = str(drive_meta.get("fileName") or "").strip().replace("\\", "/").lstrip("/")
        vid_name = str(meta.get("video_file") or f"{entry_dir.name}.mp4").strip()
        rel_video = dm_fn or f"{rel_dir}/{vid_name}"
        local_deleted = True
        mtime_val = dm_p.stat().st_mtime if dm_p.is_file() else (meta_p.stat().st_mtime if meta_p.is_file() else 0)
        file_size_val = 0
    thumb_p = entry_dir / "thumbnail.jpg"
    rel_thumb = f"{rel_dir}/thumbnail.jpg" if thumb_p.is_file() else ""

    vault, pslug = infer_vault_and_profile(rel_video, meta)
    if vault_hint in VALID_VAULTS:
        vault = vault_hint
    if profile_slug_hint:
        pslug = slugify_profile(profile_slug_hint, fallback="default")

    return {
        "folder": rel_dir,
        "folder_name": entry_dir.name,
        "rel_video": rel_video,
        "rel_thumbnail": rel_thumb,
        "title": meta.get("title") or entry_dir.name,
        "source": "reup" if vault == "reup" else (meta.get("source") or "threads"),
        "vault": vault,
        "profile_slug": pslug,
        "profile_name": str(meta.get("profile_name") or meta.get("creator_name") or ("Threads Chung" if pslug == "default" and vault == "threads" else ("Reup Chung" if pslug == "default" else pslug))),
        "creator_name": str(meta.get("creator_name") or ""),
        "duration_sec": meta.get("duration_sec") or 0,
        "thumbnail_source": meta.get("thumbnail_source") or "",
        "thumbnail_cjk_clean": meta.get("thumbnail_cjk_clean", True),
        "thumbnail_qa_reason": str(meta.get("thumbnail_qa_reason") or ""),
        "caption": cap_txt,
        "local_deleted": local_deleted,
        "drive_url": drive_meta.get("driveUrl") or "",
        "drive_file_id": drive_meta.get("driveFileId") or "",
        "drive_folder_id": drive_meta.get("driveVideoFolderId") or "",
        "drive_folder_url": drive_meta.get("driveFolderUrl") or "",
        "drive_stage": drive_meta.get("driveStage") or ("approved" if drive_meta.get("driveFileId") else ""),
        "drive_bundle_files": drive_meta.get("bundleFiles") or [],
        "mtime": mtime_val,
        "file_size": file_size_val,
    }


def scan_vault_videos(
    final_dir: Path | str,
    *,
    vault: str = "all",
    profile_slug: str = "all",
    limit: int = 120,
    include_lifecycle: bool = True,
) -> List[Dict[str, Any]]:
    final_root = Path(final_dir)
    if not final_root.is_dir():
        return []
    final_resolved = final_root.resolve()
    items: List[Dict[str, Any]] = []

    # 1. Structured Dual Vault layout: output/final/{threads,reup}/<profile>/<video_folder>/video.mp4
    for v_name in VALID_VAULTS:
        v_dir = final_resolved / v_name
        if not v_dir.is_dir():
            continue
        for p_dir in v_dir.iterdir():
            if not p_dir.is_dir():
                continue
            pslug = p_dir.name
            for entry in p_dir.iterdir():
                if entry.is_dir():
                    rec = _read_video_dir_record(entry, final_resolved, vault_hint=v_name, profile_slug_hint=pslug)
                    if rec:
                        items.append(rec)
                elif entry.is_file() and entry.name.lower().endswith(".mp4") and not entry.name.startswith("_"):
                    rel_v = entry.resolve().relative_to(final_resolved).as_posix()
                    cap_p = entry.with_name(f"{entry.stem}_caption.txt")
                    thumb_p = entry.with_name(f"{entry.stem}_thumbnail.jpg")
                    cap_txt = cap_p.read_text(encoding="utf-8", errors="ignore") if cap_p.is_file() else ""
                    items.append({
                        "folder": f"{v_name}/{pslug}",
                        "folder_name": entry.stem,
                        "rel_video": rel_v,
                        "rel_thumbnail": thumb_p.resolve().relative_to(final_resolved).as_posix() if thumb_p.is_file() else "",
                        "title": entry.stem,
                        "source": v_name,
                        "vault": v_name,
                        "profile_slug": pslug,
                        "profile_name": pslug,
                        "creator_name": "",
                        "duration_sec": 0,
                        "thumbnail_source": "",
                        "caption": cap_txt,
                        "drive_url": "",
                        "drive_file_id": "",
                        "mtime": entry.stat().st_mtime,
                        "file_size": entry.stat().st_size,
                    })

    # 2. Backward-compatible legacy outputs directly under output/final/
    for entry in final_resolved.iterdir():
        if entry.name in VALID_VAULTS:
            continue
        if entry.is_dir():
            rec = _read_video_dir_record(entry, final_resolved)
            if rec:
                items.append(rec)
        elif entry.is_file() and entry.name.lower().endswith(".mp4") and not entry.name.startswith("_"):
            v_inf, p_inf = infer_vault_and_profile(entry.name, None)
            cap_p = entry.with_name(f"{entry.stem}_caption.txt")
            thumb_p = entry.with_name(f"{entry.stem}_thumbnail.jpg")
            cap_txt = cap_p.read_text(encoding="utf-8", errors="ignore") if cap_p.is_file() else ""
            items.append({
                "folder": "",
                "folder_name": entry.stem,
                "rel_video": entry.name,
                "rel_thumbnail": thumb_p.name if thumb_p.is_file() else "",
                "title": entry.name,
                "source": v_inf,
                "vault": v_inf,
                "profile_slug": p_inf,
                "profile_name": "Threads Chung" if v_inf == "threads" else "Reup Chung",
                "creator_name": "",
                "duration_sec": 0,
                "thumbnail_source": "",
                "caption": cap_txt,
                "drive_url": "",
                "drive_file_id": "",
                "mtime": entry.stat().st_mtime,
                "file_size": entry.stat().st_size,
            })

    # Attach lifecycle info & cloud-archived entries
    if include_lifecycle:
        try:
            import video_lifecycle_store
            reg = video_lifecycle_store.load_lifecycle_registry()
            by_fname = {}
            for _, lrec in (reg.get("items") or {}).items():
                fn = str(lrec.get("file_name") or "").strip()
                if fn:
                    by_fname[fn] = lrec
            seen_files = set()
            for it in items:
                fn = it["rel_video"]
                seen_files.add(fn)
                lrec = by_fname.get(fn)
                if lrec:
                    it["lifecycle_status"] = lrec.get("status", "rendered")
                    it["lifecycle_label"] = lrec.get("status_label") or video_lifecycle_store.STATUS_LABELS_VI.get(it["lifecycle_status"], it["lifecycle_status"])
                    it["video_type"] = lrec.get("video_type") or it["source"]
                    it["drive_url"] = it.get("drive_url") or lrec.get("drive_url", "")
                    it["platforms"] = lrec.get("platforms", {})
                    it["post_url"] = lrec.get("post_url", "")
                    if lrec.get("profile_slug"):
                        it["profile_slug"] = lrec["profile_slug"]
                else:
                    it["lifecycle_status"] = "ready_on_drive" if it.get("drive_url") else "rendered"
                    it["lifecycle_label"] = "Đã lên Drive" if it.get("drive_url") else "Đã render local"
                    it["video_type"] = "reup_douyin" if it["vault"] == "reup" else "threads_meme"
                    it["platforms"] = {}

            for fn, lrec in by_fname.items():
                if fn in seen_files:
                    continue
                v_inf, p_inf = infer_vault_and_profile(fn, lrec)
                items.append({
                    "folder": "",
                    "folder_name": fn,
                    "rel_video": fn,
                    "rel_thumbnail": "",
                    "title": lrec.get("title") or fn,
                    "source": v_inf,
                    "vault": v_inf,
                    "profile_slug": lrec.get("profile_slug") or p_inf,
                    "profile_name": lrec.get("profile_name") or p_inf,
                    "creator_name": "",
                    "duration_sec": 0,
                    "thumbnail_source": "",
                    "caption": "",
                    "mtime": 0,
                    "local_deleted": True,
                    "lifecycle_status": lrec.get("status", "ready_on_drive"),
                    "lifecycle_label": lrec.get("status_label") or video_lifecycle_store.STATUS_LABELS_VI.get(lrec.get("status", ""), lrec.get("status", "")),
                    "drive_url": lrec.get("drive_url", ""),
                    "platforms": lrec.get("platforms", {}),
                    "post_url": lrec.get("post_url", ""),
                })
        except Exception:
            pass

    # Enrich profile names from profile registry
    profiles_data = load_profiles()
    name_map = {
        (v, p["slug"]): p["name"]
        for v in VALID_VAULTS
        for p in profiles_data.get(v, [])
    }
    for it in items:
        key = (it["vault"], it["profile_slug"])
        if key in name_map:
            it["profile_name"] = name_map[key]

    v_filter = str(vault or "all").strip().lower()
    p_filter = str(profile_slug or "all").strip().lower()
    filtered = []
    for it in items:
        if v_filter in VALID_VAULTS and it.get("vault") != v_filter:
            continue
        if p_filter and p_filter != "all" and it.get("profile_slug", "").lower() != p_filter:
            continue
        filtered.append(it)

    filtered.sort(key=lambda x: float(x.get("mtime") or 0.0), reverse=True)
    return filtered[:max(1, int(limit or 120))]


def compute_profile_runway(
    videos: List[Dict[str, Any]],
    profiles: Any,
) -> List[Dict[str, Any]]:
    """Compute remaining unpublished stock & days of posting runway per Profile (Idea 3)."""
    by_key: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for v in videos or []:
        if not isinstance(v, dict):
            continue
        v_vault = str(
            v.get("vault")
            or ("reup" if str(v.get("source") or v.get("video_type") or "").lower().startswith("reup") else "threads")
        ).strip().lower()
        if v_vault not in ("threads", "reup"):
            v_vault = "threads"
        v_slug = str(v.get("profile_slug") or "default").strip() or "default"
        by_key.setdefault((v_vault, v_slug), []).append(v)

    flat_profiles: List[Tuple[str, Dict[str, Any]]] = []
    if isinstance(profiles, dict):
        for v_name in ("threads", "reup"):
            for prof in profiles.get(v_name) or []:
                if isinstance(prof, dict):
                    flat_profiles.append((v_name, prof))
    elif isinstance(profiles, list):
        for prof in profiles:
            if isinstance(prof, dict):
                v_name = str(prof.get("vault") or "reup").strip().lower()
                flat_profiles.append((v_name, prof))

    result = []
    for v_name, prof in flat_profiles:
        slug = str(prof.get("slug") or "default").strip() or "default"
        pvids = by_key.get((v_name, slug), [])
        published = sum(1 for x in pvids if x.get("lifecycle_status") == "published")
        scheduled = sum(1 for x in pvids if x.get("lifecycle_status") == "scheduled")
        ready = max(0, len(pvids) - published - scheduled)
        ppd = max(1, int(prof.get("posts_per_day") or 2))
        runway_days = round(ready / ppd, 1)
        if ready == 0:
            health = "empty"
            status_emoji = "🔴"
            health_label = "🔴 Hết kho chưa đăng"
        elif runway_days < 2.0:
            health = "low"
            status_emoji = "🟠"
            health_label = f"🟠 Còn {ready} bài (~{runway_days} ngày)"
        else:
            health = "healthy"
            status_emoji = "🟢"
            health_label = f"🟢 Đủ {runway_days} ngày ({ready} chờ đăng)"
        result.append({
            **prof,
            "vault": v_name,
            "slug": slug,
            "total_videos": len(pvids),
            "ready_count": ready,
            "stock_count": ready,
            "scheduled_count": scheduled,
            "published_count": published,
            "runway_days": runway_days,
            "health": health,
            "status_emoji": status_emoji,
            "health_label": health_label,
        })
    return result


def _extract_title_from_caption(cap_text: str) -> str:
    for line in str(cap_text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        s = re.sub(r"^(?:🎬\s*)?(?:TIÊU ĐỀ|Tiêu đề)\s*:\s*", "", s, flags=re.IGNORECASE).strip()
        if s and not s.startswith("#"):
            return s
    return ""


def _extract_title_from_ass(ass_path: Path) -> str:
    if not ass_path.is_file():
        return ""
    try:
        for line in ass_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("Dialogue:") and ",Title," in line:
                parts = line.split(",", 9)
                if len(parts) == 10:
                    return parts[9].replace("\\N", " ").strip()
    except Exception:
        pass
    return ""


def _parse_timestamp_from_legacy(name: str, created_at: str = "", mtime: float = 0.0) -> datetime:
    m = re.search(r"(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", str(name or ""))
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5)), int(m.group(6)))
        except ValueError:
            pass
    if created_at:
        try:
            return datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
        except Exception:
            pass
    if mtime and mtime > 0:
        return datetime.fromtimestamp(mtime)
    return datetime.now()


def _migrate_single_folder_into_vault(
    entry: Path,
    final_root: Path,
    *,
    vault: str,
    pslug: str,
    title: str,
    dt: datetime,
    meta: Dict[str, Any],
    old_rel: str,
    job_map: Dict[str, Path],
) -> Tuple[str, str]:
    vid_p = _find_video_mp4_in_dir(entry, meta)
    if not vid_p:
        raise FileNotFoundError(f"No MP4 found in {entry}")

    dest_parent = final_root / vault / pslug
    dest_parent.mkdir(parents=True, exist_ok=True)
    fallback = "reup" if vault == "reup" else "threads"
    # Skip move if already neatly inside dest_parent with exact readable folder + matching mp4 name
    readable_name = build_readable_video_folder_name(title, dt=dt, fallback=fallback, existing_parent=dest_parent)
    dest_dir = dest_parent / readable_name
    shutil.move(str(entry), str(dest_dir))

    moved_vid = _find_video_mp4_in_dir(dest_dir, meta)
    target_mp4 = dest_dir / f"{readable_name}.mp4"
    if moved_vid and moved_vid != target_mp4:
        moved_vid.replace(target_mp4)

    new_rel = f"{vault}/{pslug}/{readable_name}/{readable_name}.mp4"
    new_meta_p = dest_dir / "meta.json"
    meta.update({
        "folder": f"{vault}/{pslug}/{readable_name}",
        "source": "reup" if vault == "reup" else (meta.get("source") or "threads"),
        "vault": vault,
        "profile_slug": pslug,
        "title": title or meta.get("title") or readable_name,
        "video_file": f"{readable_name}.mp4",
    })
    new_meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    return old_rel, new_rel


def migrate_legacy_videos_to_vaults(
    final_dir: Path | str,
    *,
    reup_work_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Reorganize legacy flat folders & loose MP4s under `output/final/` into clean readable Dual-Vault folders."""
    final_root = Path(final_dir).resolve()
    if not final_root.is_dir():
        return {"moved": 0, "items": [], "errors": []}

    work_dir_p: Optional[Path] = None
    if reup_work_dir is not None:
        work_dir_p = Path(reup_work_dir)
    elif final_root == (BASE_DIR / "output" / "final").resolve():
        cand = BASE_DIR / "output" / "reup_work"
        if cand.is_dir():
            work_dir_p = cand

    # Build lookup from reup_work/<job_id>/job.json by output_filename or folder stem
    job_by_out: Dict[str, Tuple[Path, Dict[str, Any]]] = {}
    job_by_stem: Dict[str, Tuple[Path, Dict[str, Any]]] = {}
    if work_dir_p and work_dir_p.is_dir():
        for jp in work_dir_p.glob("*/job.json"):
            try:
                jdata = json.loads(jp.read_text(encoding="utf-8"))
                ofn = str(jdata.get("output_filename") or "").strip().replace("\\", "/")
                if ofn:
                    job_by_out[ofn] = (jp, jdata)
                job_by_stem[jp.parent.name] = (jp, jdata)
            except Exception:
                continue

    # Load lifecycle registry once so we can also recover titles & update file_name pointers
    reg = None
    reg_by_fname: Dict[str, Dict[str, Any]] = {}
    try:
        import video_lifecycle_store
        reg = video_lifecycle_store.load_lifecycle_registry()
        for _, lrec in (reg.get("items") or {}).items():
            fn = str(lrec.get("file_name") or "").strip().replace("\\", "/")
            if fn:
                reg_by_fname[fn] = lrec
    except Exception:
        reg = None

    moved_items: List[Dict[str, str]] = []
    errors: List[str] = []
    renames: Dict[str, Tuple[str, str]] = {}

    # 1. Migrate legacy flat folders directly under output/final/
    for entry in list(final_root.iterdir()):
        if entry.name in VALID_VAULTS or not entry.is_dir():
            continue
        meta: Dict[str, Any] = {}
        mp = entry / "meta.json"
        if mp.is_file() and mp.stat().st_size > 2:
            try:
                meta = json.loads(mp.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        vid_p = _find_video_mp4_in_dir(entry, meta)
        if not vid_p:
            continue
        old_rel = f"{entry.name}/{vid_p.name}"
        vault, pslug = infer_vault_and_profile(old_rel, meta)
        cap_txt = (entry / "caption.txt").read_text(encoding="utf-8", errors="ignore") if (entry / "caption.txt").is_file() else ""
        lrec = reg_by_fname.get(old_rel) or reg_by_fname.get(f"{entry.name}/video.mp4") or {}
        title = (
            str(meta.get("title") or "").strip()
            or _extract_title_from_caption(cap_txt)
            or str(lrec.get("title") or "").strip()
            or entry.name
        )
        dt = _parse_timestamp_from_legacy(entry.name, str(meta.get("created_at") or ""), vid_p.stat().st_mtime)
        try:
            o_rel, n_rel = _migrate_single_folder_into_vault(
                entry, final_root, vault=vault, pslug=pslug, title=title, dt=dt, meta=meta, old_rel=old_rel, job_map={}
            )
            renames[o_rel] = (n_rel, pslug)
            renames[f"{entry.name}/video.mp4"] = (n_rel, pslug)
            moved_items.append({"old": o_rel, "new": n_rel})
        except Exception as exc:
            errors.append(f"{entry.name}: {exc}")

    # 2. Migrate loose MP4 files directly under output/final/ (e.g. reup_*.mp4, final_doc_*.mp4, final_meme_pro_*.mp4)
    for mp4 in list(final_root.iterdir()):
        if not mp4.is_file() or mp4.suffix.lower() != ".mp4" or mp4.name.startswith("_"):
            continue
        old_rel = mp4.name
        stem = mp4.stem
        vault, pslug = infer_vault_and_profile(mp4.name, None)
        cap_p = mp4.with_name(f"{stem}_caption.txt")
        thumb_p = mp4.with_name(f"{stem}_thumbnail.jpg")
        dmeta_p = mp4.with_name(f"{stem}_drive_meta.json")
        cap_txt = cap_p.read_text(encoding="utf-8", errors="ignore") if cap_p.is_file() else ""

        # Check matching reup_work/<stem>/reup_subs.ass or job_dir/reup_subs.ass or job.json
        jpath, jdata = job_by_out.get(old_rel) or job_by_stem.get(stem) or (None, {})
        ass_title = ""
        if work_dir_p and (work_dir_p / stem / "reup_subs.ass").is_file():
            ass_title = _extract_title_from_ass(work_dir_p / stem / "reup_subs.ass")
        elif jpath and (jpath.parent / "reup_subs.ass").is_file():
            ass_title = _extract_title_from_ass(jpath.parent / "reup_subs.ass")
        lrec = reg_by_fname.get(old_rel) or {}
        if jdata.get("profile_slug"):
            pslug = slugify_profile(str(jdata["profile_slug"]), fallback=pslug)

        raw_j_title = str(jdata.get("title") or "").strip()
        if raw_j_title.startswith(("douyin:", "bilibili:", "reup_")):
            raw_j_title = ""
        title = (
            ass_title
            or _extract_title_from_caption(cap_txt)
            or raw_j_title
            or (str(lrec.get("title") or "").strip() if not str(lrec.get("title") or "").startswith(("douyin:", "bilibili:")) else "")
            or stem
        )
        dt = _parse_timestamp_from_legacy(stem, str(jdata.get("created_at") or lrec.get("created_at") or ""), mp4.stat().st_mtime)

        dest_parent = final_root / vault / pslug
        dest_parent.mkdir(parents=True, exist_ok=True)
        readable_name = build_readable_video_folder_name(title, dt=dt, fallback=vault, existing_parent=dest_parent)
        dest_dir = dest_parent / readable_name
        dest_dir.mkdir(parents=True, exist_ok=True)
        try:
            target_mp4 = dest_dir / f"{readable_name}.mp4"
            shutil.move(str(mp4), str(target_mp4))
            if cap_p.is_file():
                shutil.move(str(cap_p), str(dest_dir / "caption.txt"))
            if thumb_p.is_file():
                shutil.move(str(thumb_p), str(dest_dir / "thumbnail.jpg"))
            if dmeta_p.is_file():
                shutil.move(str(dmeta_p), str(dest_dir / "drive_meta.json"))
            meta_payload = {
                "folder": f"{vault}/{pslug}/{readable_name}",
                "source": "reup" if vault == "reup" else "threads",
                "vault": vault,
                "profile_slug": pslug,
                "title": title,
                "video_file": f"{readable_name}.mp4",
                "thumbnail_file": "thumbnail.jpg" if (dest_dir / "thumbnail.jpg").is_file() else "",
                "caption_file": "caption.txt" if (dest_dir / "caption.txt").is_file() else "",
                "migrated_from": old_rel,
                "created_at": dt.isoformat(),
            }
            (dest_dir / "meta.json").write_text(json.dumps(meta_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            new_rel = f"{vault}/{pslug}/{readable_name}/{readable_name}.mp4"
            renames[old_rel] = (new_rel, pslug)
            moved_items.append({"old": old_rel, "new": new_rel})
        except Exception as exc:
            errors.append(f"{mp4.name}: {exc}")

    # 3. Also normalize any ugly existing job_id/old dirs inside output/final/{threads,reup}/<profile>/<dir>/video.mp4
    for v_name in VALID_VAULTS:
        v_dir = final_root / v_name
        if not v_dir.is_dir():
            continue
        for p_dir in v_dir.iterdir():
            if not p_dir.is_dir():
                continue
            pslug = p_dir.name
            for entry in list(p_dir.iterdir()):
                if not entry.is_dir():
                    continue
                meta_p = entry / "meta.json"
                meta: Dict[str, Any] = {}
                if meta_p.is_file() and meta_p.stat().st_size > 2:
                    try:
                        meta = json.loads(meta_p.read_text(encoding="utf-8"))
                    except Exception:
                        meta = {}
                vid_p = _find_video_mp4_in_dir(entry, meta)
                if not vid_p:
                    continue
                is_ugly_dir = bool(re.match(r"^(?:reup_|final_doc_|vid_|story_|20\d{6}_\d{6}_)", entry.name))
                is_generic_mp4 = (vid_p.name == "video.mp4" and entry.name != "video")
                if not (is_ugly_dir or is_generic_mp4):
                    continue
                old_rel = f"{v_name}/{pslug}/{entry.name}/{vid_p.name}"
                cap_txt = (entry / "caption.txt").read_text(encoding="utf-8", errors="ignore") if (entry / "caption.txt").is_file() else ""
                lrec = reg_by_fname.get(old_rel) or {}
                _, jdata = job_by_out.get(old_rel) or job_by_stem.get(entry.name) or (None, {})
                title = (
                    str(meta.get("title") or "").strip()
                    or _extract_title_from_caption(cap_txt)
                    or str(jdata.get("title") or "").strip()
                    or str(lrec.get("title") or "").strip()
                    or entry.name
                )
                dt = _parse_timestamp_from_legacy(entry.name, str(meta.get("created_at") or ""), vid_p.stat().st_mtime)
                try:
                    if is_ugly_dir:
                        o_rel, n_rel = _migrate_single_folder_into_vault(
                            entry, final_root, vault=v_name, pslug=pslug, title=title, dt=dt, meta=meta, old_rel=old_rel, job_map={}
                        )
                    else:
                        # Folder name is already readable; just rename `video.mp4` -> `<entry.name>.mp4`
                        target_mp4 = entry / f"{entry.name}.mp4"
                        if vid_p != target_mp4 and not target_mp4.exists():
                            vid_p.replace(target_mp4)
                        n_rel = f"{v_name}/{pslug}/{entry.name}/{target_mp4.name}"
                        meta["video_file"] = target_mp4.name
                        meta["folder"] = f"{v_name}/{pslug}/{entry.name}"
                        meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
                        o_rel = old_rel
                    renames[o_rel] = (n_rel, pslug)
                    moved_items.append({"old": o_rel, "new": n_rel})
                except Exception as exc:
                    errors.append(f"{old_rel}: {exc}")

    # 4. Propagate renamed file paths back to video_lifecycle_store and job.json
    if renames and reg is not None:
        try:
            import video_lifecycle_store
            changed = False
            for _, rec in (reg.get("items") or {}).items():
                fn = str(rec.get("file_name") or "").strip().replace("\\", "/")
                if fn in renames:
                    new_rel, new_pslug = renames[fn]
                    rec["file_name"] = new_rel
                    rec["profile_slug"] = new_pslug
                    changed = True
            if changed:
                video_lifecycle_store.save_lifecycle_registry(reg)
        except Exception:
            pass

    if renames and work_dir_p and work_dir_p.is_dir():
        for jp, jdata in list(job_by_out.values()) + list(job_by_stem.values()):
            ofn = str(jdata.get("output_filename") or "").strip().replace("\\", "/")
            if ofn in renames:
                new_rel, _ = renames[ofn]
                jdata["output_filename"] = new_rel
                jdata["video_path"] = str(final_root / new_rel)
                try:
                    jp.write_text(json.dumps(jdata, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass

    return {"moved": len(moved_items), "items": moved_items, "errors": errors}


def _resolve_vault_entry(
    final_resolved: Path,
    clean_rel: str,
    clean_folder: str,
) -> Tuple[Optional[Path], str]:
    """Safely resolve a leaf video folder inside `final_resolved`."""

    def _is_safe_child(p: Path) -> bool:
        try:
            rp = p.resolve()
            return rp != final_resolved and os.path.commonpath([str(final_resolved), str(rp)]) == str(final_resolved)
        except Exception:
            return False

    def _is_video_leaf_dir(p: Path) -> bool:
        if not _is_safe_child(p) or not p.is_dir():
            return False
        rel_parts = p.resolve().relative_to(final_resolved).parts
        if len(rel_parts) == 1 and rel_parts[0] not in VALID_VAULTS:
            return True
        if len(rel_parts) >= 3 and rel_parts[0] in VALID_VAULTS:
            return True
        return False

    candidate_dir: Optional[Path] = None
    eff_folder = clean_folder
    if eff_folder:
        cand = final_resolved / eff_folder
        if _is_video_leaf_dir(cand):
            candidate_dir = cand
    if candidate_dir is None and clean_rel and "/" in clean_rel:
        cand = (final_resolved / clean_rel).parent
        if _is_video_leaf_dir(cand):
            candidate_dir = cand
            if not eff_folder:
                eff_folder = cand.resolve().relative_to(final_resolved).as_posix()
    return candidate_dir, eff_folder


def _find_confirmed_drive_info(
    final_resolved: Path,
    candidate_dir: Optional[Path],
    clean_rel: str,
    clean_folder: str,
    *,
    registry_path: Optional[Path | str] = None,
) -> Tuple[str, str]:
    """Locate confirmed `(drive_file_id, drive_url)` from drive_meta, published_registry, or lifecycle."""
    drive_file_id = ""
    drive_url = ""

    if candidate_dir is not None and candidate_dir.is_dir():
        dm_p = candidate_dir / "drive_meta.json"
        if dm_p.is_file():
            try:
                dm = json.loads(dm_p.read_text(encoding="utf-8"))
                drive_file_id = str(dm.get("driveFileId") or "").strip()
                drive_url = str(dm.get("driveUrl") or "").strip()
            except Exception:
                pass
    elif clean_rel:
        rel_p = final_resolved / clean_rel
        alt_dm = rel_p.with_name(f"{rel_p.stem}_drive_meta.json")
        if alt_dm.is_file():
            try:
                dm = json.loads(alt_dm.read_text(encoding="utf-8"))
                drive_file_id = str(dm.get("driveFileId") or "").strip()
                drive_url = str(dm.get("driveUrl") or "").strip()
            except Exception:
                pass

    if not drive_file_id:
        pub_reg_path = final_resolved.parent / "published_registry.json"
        if pub_reg_path.is_file():
            try:
                pub_data = json.loads(pub_reg_path.read_text(encoding="utf-8"))
                if isinstance(pub_data, dict):
                    for reg_key, reg_val in pub_data.items():
                        if not isinstance(reg_val, dict):
                            continue
                        rk_norm = str(reg_key).replace("\\", "/").lstrip("/")
                        if (clean_rel and (rk_norm == clean_rel or rk_norm == Path(clean_rel).name)) or (
                            clean_folder and (rk_norm == clean_folder or rk_norm.startswith(clean_folder + "/"))
                        ):
                            fid = str(reg_val.get("gdriveFileId") or "").strip()
                            if fid:
                                drive_file_id = fid
                                drive_url = drive_url or str(reg_val.get("gdriveUrl") or "").strip()
                                break
            except Exception:
                pass

    if not drive_file_id:
        try:
            import video_lifecycle_store

            reg = video_lifecycle_store.load_lifecycle_registry(registry_path=registry_path)
            for rec in (reg.get("items") or {}).values():
                if not isinstance(rec, dict):
                    continue
                fn = str(rec.get("file_name") or "").replace("\\", "/").lstrip("/")
                if (clean_rel and (fn == clean_rel or fn == Path(clean_rel).name)) or (
                    clean_folder and fn.startswith(clean_folder + "/")
                ):
                    fid = str(rec.get("drive_file_id") or "").strip()
                    durl = str(rec.get("drive_url") or "").strip()
                    if fid or durl:
                        drive_file_id = fid
                        drive_url = drive_url or durl
                        break
        except Exception:
            pass

    if drive_file_id and not drive_url:
        drive_url = f"https://drive.google.com/file/d/{drive_file_id}/view"
    return drive_file_id, drive_url


def _find_drive_video_folder_id(
    final_resolved: Path,
    candidate_dir: Optional[Path],
    clean_rel: str,
    clean_folder: str,
) -> str:
    """Return dedicated per-video Drive folder ID if uploaded as a bundle, else ''."""
    if candidate_dir is not None and candidate_dir.is_dir():
        dm_p = candidate_dir / "drive_meta.json"
        if dm_p.is_file():
            try:
                dm = json.loads(dm_p.read_text(encoding="utf-8"))
                vfid = str(dm.get("driveVideoFolderId") or "").strip()
                if vfid:
                    return vfid
            except Exception:
                pass
    pub_reg_path = final_resolved.parent / "published_registry.json"
    if pub_reg_path.is_file():
        try:
            pub_data = json.loads(pub_reg_path.read_text(encoding="utf-8"))
            if isinstance(pub_data, dict):
                for reg_key, reg_val in pub_data.items():
                    if not isinstance(reg_val, dict):
                        continue
                    rk_norm = str(reg_key).replace("\\", "/").lstrip("/")
                    if (clean_rel and (rk_norm == clean_rel or rk_norm == Path(clean_rel).name)) or (
                        clean_folder and (rk_norm == clean_folder or rk_norm.startswith(clean_folder + "/"))
                    ):
                        vfid = str(reg_val.get("gdriveVideoFolderId") or "").strip()
                        if vfid:
                            return vfid
        except Exception:
            pass
    return ""


def clean_local_video_keep_drive(
    final_dir: Path | str,
    *,
    rel_video: str = "",
    folder: str = "",
    registry_path: Optional[Path | str] = None,
    sync_db: bool = True,
) -> Dict[str, Any]:
    """Delete ONLY the heavy local .mp4 for Drive-backed videos while keeping Drive + published/dedup locks."""
    final_resolved = Path(final_dir).resolve()
    clean_rel = str(rel_video or "").strip().replace("\\", "/").lstrip("/")
    clean_folder = str(folder or "").strip().replace("\\", "/").strip("/")
    if ".." in clean_rel.split("/") or ".." in clean_folder.split("/"):
        raise ValueError("Đường dẫn dọn video không hợp lệ.")

    candidate_dir, clean_folder = _resolve_vault_entry(final_resolved, clean_rel, clean_folder)
    drive_file_id, drive_url = _find_confirmed_drive_info(
        final_resolved,
        candidate_dir,
        clean_rel,
        clean_folder,
        registry_path=registry_path,
    )
    if not drive_file_id and not drive_url:
        return {
            "cleaned": False,
            "skipped": True,
            "reason": "not_on_drive",
            "error": "Video này chưa lên Google Drive nên không dọn bản PC để tránh mất file.",
            "rel_video": clean_rel,
            "folder": clean_folder,
        }

    mp4_targets: List[Path] = []
    if candidate_dir is not None and candidate_dir.is_dir():
        mp4_targets.extend(p for p in candidate_dir.glob("*.mp4") if p.is_file())
    elif clean_rel:
        cand_file = final_resolved / clean_rel
        try:
            rp = cand_file.resolve()
            if final_resolved in rp.parents and cand_file.is_file() and cand_file.suffix.lower() == ".mp4":
                mp4_targets.append(cand_file)
        except Exception:
            pass

    freed_bytes = 0
    deleted_any = False
    for mp4_p in mp4_targets:
        try:
            sz = mp4_p.stat().st_size
            mp4_p.unlink()
            freed_bytes += sz
            deleted_any = True
        except OSError:
            pass

    pub_reg_path = final_resolved.parent / "published_registry.json"
    if pub_reg_path.is_file():
        try:
            pub_data = json.loads(pub_reg_path.read_text(encoding="utf-8"))
            if isinstance(pub_data, dict):
                pub_changed = False
                for reg_key, reg_val in pub_data.items():
                    if not isinstance(reg_val, dict):
                        continue
                    rk_norm = str(reg_key).replace("\\", "/").lstrip("/")
                    if (clean_rel and (rk_norm == clean_rel or rk_norm == Path(clean_rel).name)) or (
                        clean_folder and (rk_norm == clean_folder or rk_norm.startswith(clean_folder + "/"))
                    ):
                        reg_val["localDeleted"] = True
                        pub_changed = True
                if pub_changed:
                    pub_reg_path.write_text(json.dumps(pub_data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    # Update local_deleted=True in lifecycle WITHOUT touching published status or unlocking dedup!
    try:
        import video_lifecycle_store

        eff_rel = clean_rel
        if not eff_rel and candidate_dir is not None:
            dm_p = candidate_dir / "drive_meta.json"
            if dm_p.is_file():
                eff_rel = str((json.loads(dm_p.read_text(encoding="utf-8")) or {}).get("fileName") or "").strip()
        if eff_rel:
            reg = video_lifecycle_store.load_lifecycle_registry(registry_path=registry_path)
            existing_rec = None
            for rec in (reg.get("items") or {}).values():
                if isinstance(rec, dict) and str(rec.get("file_name") or "").replace("\\", "/").lstrip("/") == eff_rel:
                    existing_rec = rec
                    break
            payload: Dict[str, Any] = {
                "file_name": eff_rel,
                "drive_file_id": drive_file_id,
                "drive_url": drive_url,
                "local_deleted": True,
            }
            if existing_rec:
                payload["status"] = existing_rec.get("status") or "ready_on_drive"
            else:
                payload["status"] = "ready_on_drive"
            video_lifecycle_store.upsert_lifecycle_record(
                payload,
                registry_path=registry_path,
                sync_db=sync_db,
            )
    except Exception:
        pass

    return {
        "cleaned": True,
        "deleted_mp4": deleted_any,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
        "drive_file_id": drive_file_id,
        "drive_url": drive_url,
        "rel_video": clean_rel,
        "folder": clean_folder,
    }


def delete_vault_video(
    final_dir: Path | str,
    *,
    rel_video: str = "",
    folder: str = "",
    unlock_dedup: bool = True,
    delete_drive: bool = False,
    api_base: Optional[str] = None,
    auth_token: str = "",
    sync_db: bool = True,
    registry_path: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Delete a vault video (local folder/files + optional Drive Trash + registry/lifecycle + optional dedup unlock)."""
    final_resolved = Path(final_dir).resolve()
    clean_rel = str(rel_video or "").strip().replace("\\", "/").lstrip("/")
    clean_folder = str(folder or "").strip().replace("\\", "/").strip("/")

    if ".." in clean_rel.split("/") or ".." in clean_folder.split("/"):
        raise ValueError("Đường dẫn xóa video không hợp lệ.")

    source_post_ids: List[str] = []
    post_urls: List[str] = []
    deleted_local = False

    candidate_dir, clean_folder = _resolve_vault_entry(final_resolved, clean_rel, clean_folder)
    drive_file_id, _ = _find_confirmed_drive_info(
        final_resolved,
        candidate_dir,
        clean_rel,
        clean_folder,
        registry_path=registry_path,
    )
    drive_video_folder_id = _find_drive_video_folder_id(
        final_resolved, candidate_dir, clean_rel, clean_folder
    )
    trash_target_id = drive_video_folder_id or drive_file_id

    drive_trashed = False
    drive_error = ""
    if delete_drive and trash_target_id:
        try:
            import gdrive_uploader

            eff_api_base = str(
                api_base or os.environ.get("AUTOPUB_API_URL", "https://appvideo-production-6d1ac14a.up.railway.app/api")
            ).strip()
            headers = gdrive_uploader.build_drive_auth_headers(final_resolved, auth_token=auth_token)
            tres = gdrive_uploader.trash_drive_file(
                file_id=trash_target_id,
                api_base=eff_api_base,
                auth_headers=headers,
            )
            drive_trashed = bool(tres.get("trashed"))
        except Exception as exc:
            drive_error = str(exc)

    def _is_safe_child(p: Path) -> bool:
        try:
            rp = p.resolve()
            return rp != final_resolved and os.path.commonpath([str(final_resolved), str(rp)]) == str(final_resolved)
        except Exception:
            return False

    if candidate_dir is not None and candidate_dir.is_dir():
        meta_p = candidate_dir / "meta.json"
        if meta_p.is_file():
            try:
                m = json.loads(meta_p.read_text(encoding="utf-8"))
                for key in ("creator_video_key", "source_post_id"):
                    v = str(m.get(key) or "").strip()
                    if v:
                        source_post_ids.append(v)
                pu = str(m.get("post_url") or m.get("source_url") or "").strip()
                if pu:
                    post_urls.append(pu)
            except Exception:
                pass
        shutil.rmtree(candidate_dir)
        deleted_local = True
    elif clean_rel:
        vid_file = final_resolved / clean_rel
        if _is_safe_child(vid_file) and vid_file.is_file():
            vid_file.unlink()
            deleted_local = True
            for sib_name in (f"{vid_file.stem}_caption.txt", f"{vid_file.stem}_thumbnail.jpg", f"{vid_file.stem}_drive_meta.json"):
                sib = vid_file.with_name(sib_name)
                if _is_safe_child(sib) and sib.is_file():
                    try:
                        sib.unlink()
                    except OSError:
                        pass

    # Purge matching entries from published_registry.json so no stale Drive sync target remains
    pub_reg_path = final_resolved.parent / "published_registry.json"
    if pub_reg_path.is_file():
        try:
            pub_data = json.loads(pub_reg_path.read_text(encoding="utf-8"))
            if isinstance(pub_data, dict):
                pub_changed = False
                for reg_key in list(pub_data.keys()):
                    rk_norm = str(reg_key).replace("\\", "/").lstrip("/")
                    if (clean_rel and (rk_norm == clean_rel or rk_norm == Path(clean_rel).name)) or (
                        clean_folder and (rk_norm == clean_folder or rk_norm.startswith(clean_folder + "/"))
                    ):
                        pub_data.pop(reg_key, None)
                        pub_changed = True
                if pub_changed:
                    pub_reg_path.write_text(json.dumps(pub_data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    removed_lc = 0
    try:
        import video_lifecycle_store

        lc_res = video_lifecycle_store.delete_lifecycle_records(
            [clean_rel] if clean_rel else [],
            folders=[clean_folder] if clean_folder else [],
            registry_path=registry_path,
            sync_db=sync_db,
        )
        removed_lc = int(lc_res.get("removed_count") or 0)
        source_post_ids.extend(lc_res.get("removed_source_ids") or [])
        post_urls.extend(lc_res.get("removed_post_urls") or [])
    except Exception:
        pass

    return {
        "deleted": bool(deleted_local or removed_lc > 0 or drive_trashed or not clean_rel),
        "deleted_local": deleted_local,
        "drive_file_id": drive_file_id,
        "drive_trashed": drive_trashed,
        "drive_error": drive_error,
        "removed_lifecycle": removed_lc,
        "unlock_dedup": bool(unlock_dedup),
        "rel_video": clean_rel,
        "folder": clean_folder,
        "source_post_ids": list(dict.fromkeys(source_post_ids)),
        "post_urls": list(dict.fromkeys(post_urls)),
    }


def mark_vault_video_published_on_drive(
    final_dir: Path | str,
    *,
    rel_video: str = "",
    folder: str = "",
    api_base: Optional[str] = None,
    auth_token: str = "",
    sync_db: bool = True,
    registry_path: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Move an uploaded Drive bundle folder from `06_Approved` to `07_Published` and update local/lifecycle metadata."""
    import gdrive_uploader

    final_resolved = Path(final_dir).resolve()
    clean_rel = str(rel_video or "").strip().replace("\\", "/").lstrip("/")
    clean_folder = str(folder or "").strip().replace("\\", "/").strip("/")
    candidate_dir, clean_folder = _resolve_vault_entry(final_resolved, clean_rel, clean_folder)
    drive_file_id, drive_url = _find_confirmed_drive_info(
        final_resolved, candidate_dir, clean_rel, clean_folder, registry_path=registry_path
    )
    drive_video_folder_id = _find_drive_video_folder_id(final_resolved, candidate_dir, clean_rel, clean_folder)

    meta: Dict[str, Any] = {}
    if candidate_dir is not None and (candidate_dir / "meta.json").is_file():
        try:
            meta = json.loads((candidate_dir / "meta.json").read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    vault, pslug = infer_vault_and_profile(clean_rel or clean_folder, meta)
    prof_name = str(meta.get("profile_name") or "").strip()
    if not prof_name:
        prof = get_profile(vault, pslug)
        prof_name = str(prof.get("name") or pslug)

    moved_info: Dict[str, Any] = {"moved": False}
    if drive_video_folder_id:
        eff_api_base = str(
            api_base or os.environ.get("AUTOPUB_API_URL", "https://appvideo-production-6d1ac14a.up.railway.app/api")
        ).strip()
        headers = gdrive_uploader.build_drive_auth_headers(final_resolved, auth_token=auth_token)
        moved_info = gdrive_uploader.move_drive_folder_to_stage(
            video_folder_id=drive_video_folder_id,
            target_stage="published",
            vault=vault,
            profile_name=prof_name,
            api_base=eff_api_base,
            auth_headers=headers,
        )

    if candidate_dir is not None and (candidate_dir / "drive_meta.json").is_file():
        try:
            dm_p = candidate_dir / "drive_meta.json"
            dm = json.loads(dm_p.read_text(encoding="utf-8"))
            dm["driveStage"] = "published"
            dm_p.write_text(json.dumps(dm, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    pub_reg_path = final_resolved.parent / "published_registry.json"
    if pub_reg_path.is_file():
        try:
            pub_data = json.loads(pub_reg_path.read_text(encoding="utf-8"))
            if isinstance(pub_data, dict):
                changed = False
                for reg_key, reg_val in pub_data.items():
                    if not isinstance(reg_val, dict):
                        continue
                    rk_norm = str(reg_key).replace("\\", "/").lstrip("/")
                    if (clean_rel and (rk_norm == clean_rel or rk_norm == Path(clean_rel).name)) or (
                        clean_folder and (rk_norm == clean_folder or rk_norm.startswith(clean_folder + "/"))
                    ):
                        reg_val["gdriveStage"] = "published"
                        changed = True
                if changed:
                    pub_reg_path.write_text(json.dumps(pub_data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    if clean_rel:
        try:
            import video_lifecycle_store

            video_lifecycle_store.upsert_lifecycle_record(
                {
                    "file_name": clean_rel,
                    "status": "published",
                    "drive_file_id": drive_file_id,
                    "drive_url": drive_url,
                },
                registry_path=registry_path,
                sync_db=sync_db,
            )
        except Exception:
            pass

    return {
        "ok": True,
        "moved": bool(moved_info.get("moved")),
        "drive_stage": "published",
        "drive_folder_id": drive_video_folder_id,
        "drive_folder_url": moved_info.get("folder_url") or (f"https://drive.google.com/drive/folders/{drive_video_folder_id}" if drive_video_folder_id else ""),
        "rel_video": clean_rel,
        "folder": clean_folder,
    }
