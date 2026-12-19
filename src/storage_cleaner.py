"""Safe local storage cleaner & Google Drive retention manager for rendered MP4s."""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

VALID_RETENTION_MODES = ("immediate", "keep_latest_5", "keep_24h", "keep_all")


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def read_drive_meta_for_mp4(mp4_path: Path) -> Optional[Dict[str, Any]]:
    """Read confirmed `drive_meta.json` for a rendered MP4; returns None if not safely uploaded."""
    candidates = [
        mp4_path.parent / "drive_meta.json",
        mp4_path.with_name(f"{mp4_path.stem}_drive_meta.json"),
    ]
    for cand in candidates:
        if not cand.is_file():
            continue
        try:
            data = json.loads(cand.read_text(encoding="utf-8"))
            if isinstance(data, dict) and str(data.get("driveFileId") or "").strip():
                return data
        except Exception:
            pass
    return None


def get_storage_usage_stats(output_dir: Path) -> Dict[str, Any]:
    """Summarize local disk usage and Drive-backed video counts under `output/`."""
    final_dir = output_dir / "final"
    subdirs = ("final", "tmp_bg", "reup_work", "threads_jobs", "audio")
    breakdown_mb: Dict[str, float] = {}
    total_bytes = 0
    for name in subdirs:
        sz = _dir_size_bytes(output_dir / name)
        total_bytes += sz
        breakdown_mb[name] = round(sz / (1024 * 1024), 2)

    local_mp4_count = 0
    uploaded_count = 0
    if final_dir.is_dir():
        for mp4 in final_dir.rglob("*.mp4"):
            if mp4.is_file():
                local_mp4_count += 1
        for meta in final_dir.rglob("drive_meta.json"):
            if meta.is_file():
                try:
                    d = json.loads(meta.read_text(encoding="utf-8"))
                    if isinstance(d, dict) and str(d.get("driveFileId") or "").strip():
                        uploaded_count += 1
                except Exception:
                    pass

    return {
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "breakdown_mb": breakdown_mb,
        "local_mp4_count": local_mp4_count,
        "drive_uploaded_count": uploaded_count,
    }


def _sync_deleted_local_flags(final_dir: Path, deleted_paths: List[Path]) -> None:
    """Keep `published_registry.json` & `video_lifecycle_registry.json` in sync when retention unlinks local MP4s."""
    if not deleted_paths:
        return
    final_resolved = final_dir.resolve()
    rel_set = set()
    for p in deleted_paths:
        try:
            rel_set.add(p.resolve().relative_to(final_resolved).as_posix())
        except Exception:
            pass
    if not rel_set:
        return

    pub_path = final_dir.parent / "published_registry.json"
    if pub_path.is_file():
        try:
            pub_data = json.loads(pub_path.read_text(encoding="utf-8"))
            if isinstance(pub_data, dict):
                changed = False
                for rel in rel_set:
                    if isinstance(pub_data.get(rel), dict) and not pub_data[rel].get("localDeleted"):
                        pub_data[rel]["localDeleted"] = True
                        changed = True
                if changed:
                    pub_path.write_text(json.dumps(pub_data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    vlc_path = final_dir.parent / "video_lifecycle_registry.json"
    if vlc_path.is_file():
        try:
            vlc_data = json.loads(vlc_path.read_text(encoding="utf-8"))
            items = vlc_data.get("items") if isinstance(vlc_data, dict) else None
            if isinstance(items, dict):
                changed = False
                for rec in items.values():
                    if not isinstance(rec, dict):
                        continue
                    fn = str(rec.get("file_name") or "").strip().replace("\\", "/").lstrip("/")
                    if fn in rel_set and not rec.get("local_deleted"):
                        rec["local_deleted"] = True
                        if str(rec.get("status") or "").strip().lower() == "rendered" and rec.get("drive_file_id"):
                            rec["status"] = "ready_on_drive"
                        changed = True
                if changed:
                    vlc_path.write_text(json.dumps(vlc_data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass


def cleanup_uploaded_local_mp4s(
    final_dir: Path,
    retention_mode: str = "keep_latest_5",
    *,
    verify_drive_fn: Optional[Callable[[str], Any]] = None,
) -> Dict[str, Any]:
    """Delete local `.mp4` files ONLY when confirmed in `drive_meta.json` (and alive on Drive when `verify_drive_fn` given)."""
    mode = (retention_mode or "keep_latest_5").strip().lower()
    if mode not in VALID_RETENTION_MODES:
        mode = "keep_latest_5"

    if mode == "keep_all" or not final_dir.is_dir():
        return {"retention_mode": mode, "deleted_files": [], "skipped_unverified": [], "freed_mb": 0.0}

    eligible: List[Dict[str, Any]] = []
    for mp4 in final_dir.rglob("*.mp4"):
        if not mp4.is_file():
            continue
        meta = read_drive_meta_for_mp4(mp4)
        if not meta:
            continue
        try:
            st = mp4.stat()
            eligible.append({
                "path": mp4,
                "mtime": st.st_mtime,
                "size": st.st_size,
                "drive_file_id": str(meta.get("driveFileId") or "").strip(),
            })
        except OSError:
            pass

    eligible.sort(key=lambda x: x["mtime"], reverse=True)
    now_ts = time.time()
    to_delete: List[Dict[str, Any]] = []

    if mode == "immediate":
        to_delete = eligible
    elif mode == "keep_latest_5":
        to_delete = eligible[5:]
    elif mode == "keep_24h":
        cutoff = now_ts - 24 * 3600
        to_delete = [it for it in eligible if it["mtime"] < cutoff]

    deleted_names: List[str] = []
    deleted_paths: List[Path] = []
    skipped_unverified: List[str] = []
    freed_bytes = 0
    for item in to_delete:
        p: Path = item["path"]
        fid = str(item.get("drive_file_id") or "").strip()
        if verify_drive_fn is not None:
            try:
                chk = verify_drive_fn(fid)
                is_alive = bool(chk.get("alive")) if isinstance(chk, dict) else bool(chk)
            except Exception:
                is_alive = False
            if not is_alive:
                skipped_unverified.append(p.name)
                continue
        try:
            p.unlink()
            deleted_names.append(p.name)
            deleted_paths.append(p)
            freed_bytes += int(item["size"])
        except OSError:
            pass

    _sync_deleted_local_flags(final_dir, deleted_paths)

    return {
        "retention_mode": mode,
        "deleted_files": deleted_names,
        "skipped_unverified": skipped_unverified,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
    }


def cleanup_reup_work_dirs(
    reup_work_dir: Path,
    *,
    orphan_grace_sec: float = 60.0,
    done_meta_max_age_hours: float = 168.0,
) -> Dict[str, Any]:
    """Prune `output/reup_work/`:
    - `cancelled` & orphan dirs (`> orphan_grace_sec` without `job.json`): delete entire folder.
    - `done` / `completed`: immediately delete all heavy temp files & subdirs, keeping only `job.json`
      for `done_meta_max_age_hours` (default 7 days) so the UI `Hoàn thành` tab stays populated.
    - `failed` & active jobs: keep untouched.
    """
    if not reup_work_dir.is_dir():
        return {
            "deleted_count": 0,
            "trimmed_done_count": 0,
            "kept_count": 0,
            "kept_done_meta": 0,
            "freed_mb": 0.0,
            "kept_failed": 0,
            "kept_active": 0,
        }

    now_ts = time.time()
    meta_cutoff = now_ts - max(0.0, float(done_meta_max_age_hours)) * 3600.0
    deleted_count = 0
    trimmed_done_count = 0
    kept_done_meta = 0
    kept_failed = 0
    kept_active = 0
    freed_bytes = 0
    done_statuses = {"done", "completed"}

    for child in list(reup_work_dir.iterdir()):
        if not child.is_dir():
            continue
        jp = child / "job.json"
        if not jp.is_file():
            try:
                age = now_ts - child.stat().st_mtime
            except OSError:
                age = 0.0
            if age >= orphan_grace_sec:
                sz = _dir_size_bytes(child)
                try:
                    shutil.rmtree(child)
                    deleted_count += 1
                    freed_bytes += sz
                except OSError:
                    pass
            else:
                kept_active += 1
            continue

        try:
            jd = json.loads(jp.read_text(encoding="utf-8"))
            st = str((jd or {}).get("status") or "").strip().lower()
        except Exception:
            st = "orphan"

        if st in done_statuses:
            try:
                jp_mtime = jp.stat().st_mtime
            except OSError:
                jp_mtime = now_ts
            if jp_mtime < meta_cutoff:
                sz = _dir_size_bytes(child)
                try:
                    shutil.rmtree(child)
                    deleted_count += 1
                    freed_bytes += sz
                except OSError:
                    pass
            else:
                trimmed_any = False
                for entry in list(child.iterdir()):
                    if entry.name == "job.json":
                        continue
                    try:
                        if entry.is_dir():
                            sz = _dir_size_bytes(entry)
                            shutil.rmtree(entry)
                        else:
                            sz = entry.stat().st_size
                            entry.unlink()
                        freed_bytes += sz
                        trimmed_any = True
                    except OSError:
                        pass
                if trimmed_any:
                    trimmed_done_count += 1
                kept_done_meta += 1
        elif st in ("cancelled", "orphan"):
            sz = _dir_size_bytes(child)
            try:
                shutil.rmtree(child)
                deleted_count += 1
                freed_bytes += sz
            except OSError:
                pass
        elif st == "failed":
            kept_failed += 1
        else:
            kept_active += 1

    return {
        "deleted_count": deleted_count,
        "trimmed_done_count": trimmed_done_count,
        "kept_count": kept_failed + kept_active + kept_done_meta,
        "kept_done_meta": kept_done_meta,
        "kept_failed": kept_failed,
        "kept_active": kept_active,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
    }


def cleanup_published_local_artifacts(
    final_dir: Path,
    tombstones: Iterable[Dict[str, Any]],
    *,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """Remove local folders under `final_dir/reup/` whose Drive folder ID or video_key matches published/deleted tombstones."""
    if not final_dir.is_dir():
        return {"matched": [], "deleted_count": 0, "freed_mb": 0.0, "dry_run": dry_run}

    pub_vfids = set()
    pub_vkeys = set()
    for t in tombstones or []:
        if not isinstance(t, dict):
            continue
        st = str(t.get("status") or "").strip().lower()
        sh_st = str(t.get("sheet_status") or "").strip()
        if st not in ("published", "archived") and sh_st not in ("Đã đăng", "Đã xóa"):
            continue
        vfid = str(t.get("drive_video_folder_id") or "").strip()
        if vfid:
            pub_vfids.add(vfid)
        for fk in ("video_key", "source_post_id"):
            vk = str(t.get(fk) or "").strip()
            if vk and ":" in vk and not vk.startswith("http"):
                pub_vkeys.add(vk)

    reup_root = final_dir / "reup"
    matched: List[str] = []
    deleted_count = 0
    freed_bytes = 0
    if reup_root.is_dir() and (pub_vfids or pub_vkeys):
        for prof_dir in [p for p in reup_root.iterdir() if p.is_dir()]:
            for item_dir in [p for p in prof_dir.iterdir() if p.is_dir()]:
                hit = False
                dmeta_p = item_dir / "drive_meta.json"
                if dmeta_p.is_file() and pub_vfids:
                    try:
                        dm = json.loads(dmeta_p.read_text(encoding="utf-8"))
                        if str((dm or {}).get("driveVideoFolderId") or "").strip() in pub_vfids:
                            hit = True
                    except Exception:
                        pass
                meta_p = item_dir / "meta.json"
                if not hit and meta_p.is_file() and pub_vkeys:
                    try:
                        m = json.loads(meta_p.read_text(encoding="utf-8"))
                        ck = str((m or {}).get("creator_video_key") or "").strip()
                        if ck and ck in pub_vkeys:
                            hit = True
                    except Exception:
                        pass
                if not hit:
                    continue
                sz = _dir_size_bytes(item_dir)
                matched.append(item_dir.relative_to(final_dir).as_posix())
                if not dry_run:
                    try:
                        shutil.rmtree(item_dir)
                        deleted_count += 1
                        freed_bytes += sz
                    except OSError:
                        pass
                else:
                    freed_bytes += sz

    return {
        "matched": matched,
        "deleted_count": deleted_count,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
        "dry_run": dry_run,
    }


def cleanup_temp_render_files(
    output_dir: Path,
    max_age_hours: float = 24.0,
) -> Dict[str, Any]:
    """Remove stale intermediate render files (`tmp_bg`, `threads_jobs`, `audio/_*`); `reup_work` uses status-aware cleanup."""
    cutoff = time.time() - max(0.0, float(max_age_hours)) * 3600.0
    deleted_count = 0
    freed_bytes = 0

    for sub in ("tmp_bg", "threads_jobs"):
        d = output_dir / sub
        if not d.is_dir():
            continue
        for f in list(d.rglob("*")):
            if not f.is_file():
                continue
            try:
                st = f.stat()
                if st.st_mtime <= cutoff:
                    sz = st.st_size
                    f.unlink()
                    deleted_count += 1
                    freed_bytes += sz
            except OSError:
                pass

    audio_dir = output_dir / "audio"
    if audio_dir.is_dir():
        for f in list(audio_dir.glob("_*")):
            if not f.is_file():
                continue
            try:
                st = f.stat()
                if st.st_mtime <= cutoff:
                    sz = st.st_size
                    f.unlink()
                    deleted_count += 1
                    freed_bytes += sz
            except OSError:
                pass

    return {
        "deleted_count": deleted_count,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
    }
