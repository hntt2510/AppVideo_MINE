"""JSON-backed Job Store for Reup Studio (`output/reup_work/<job_id>/job.json`)."""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parents[2]
DEFAULT_REUP_WORK_DIR = BASE_DIR / "output" / "reup_work"

_store_lock = threading.Lock()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_work_root(work_root: Optional[str | Path] = None) -> Path:
    if work_root:
        return Path(work_root)
    env_p = os.environ.get("REUP_STUDIO_WORK_DIR", "").strip()
    if env_p:
        return Path(env_p)
    return DEFAULT_REUP_WORK_DIR


def _job_json_path(job_id: str, work_root: Optional[str | Path] = None) -> Path:
    safe_id = "".join(c for c in str(job_id) if c.isalnum() or c in ("-", "_"))
    return _resolve_work_root(work_root) / safe_id / "job.json"


def _atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _detect_platform(url: str) -> str:
    low = (url or "").lower()
    if "douyin.com" in low or "iesdouyin.com" in low:
        return "Douyin"
    if "bilibili.com" in low or "b23.tv" in low:
        return "Bilibili"
    if "tiktok.com" in low:
        return "TikTok"
    if "youtube.com" in low or "youtu.be" in low:
        return "YouTube"
    if "facebook.com" in low or "fb.watch" in low:
        return "Facebook"
    return "Web"


def _sb_mirror_job(job: Dict[str, Any], work_root: Optional[str | Path]) -> None:
    if work_root is not None or os.environ.get("REUP_STUDIO_WORK_DIR", "").strip():
        return
    try:
        import supabase_store
        if not supabase_store.is_configured():
            return
        client = supabase_store.get_client()
        if client is None:
            return
        ws = supabase_store.get_workspace()
        client.upsert(
            "studio_reup_jobs",
            [{
                "job_id": str(job.get("job_id") or ""),
                "workspace": ws,
                "source_url": str(job.get("source_url") or ""),
                "platform": str(job.get("platform") or ""),
                "title": str(job.get("title") or ""),
                "status": str(job.get("status") or "queued"),
                "step": str(job.get("step") or "queued"),
                "progress": int(job.get("progress") or 0),
                "message": str(job.get("message") or ""),
                "output_filename": str(job.get("output_filename") or ""),
                "video_path": str(job.get("video_path") or ""),
                "caption": str(job.get("caption") or ""),
                "duration_sec": float(job.get("duration_sec") or 0.0),
                "segments": job.get("segments") or [],
                "settings_snapshot": job.get("settings_snapshot") or {},
                "error": str(job.get("error") or ""),
                "updated_at": str(job.get("updated_at") or _utc_now()),
            }],
            on_conflict="job_id",
            returning="minimal",
        )
    except Exception:
        pass


def _sb_delete_job(job_id: str, work_root: Optional[str | Path]) -> None:
    if work_root is not None or os.environ.get("REUP_STUDIO_WORK_DIR", "").strip():
        return
    try:
        import supabase_store
        if not supabase_store.is_configured():
            return
        client = supabase_store.get_client()
        if client is None:
            return
        ws = supabase_store.get_workspace()
        client.delete("studio_reup_jobs", {"workspace": f"eq.{ws}", "job_id": f"eq.{job_id}"})
    except Exception:
        pass


def create_job(
    source_url: str,
    *,
    auto_render: bool = True,
    custom_prompt: str = "",
    browser_cookies: str = "",
    custom_cookies: str = "",
    settings_snapshot: Optional[Dict[str, Any]] = None,
    title: str = "",
    creator_video_key: str = "",
    creator_job_id: str = "",
    require_ocr_check: bool = False,
    profile_slug: str = "default",
    profile_name: str = "",
    creator_name: str = "",
    target_account_ids: Optional[List[str]] = None,
    mask_mode: str = "",
    work_root: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Create and persist a new Reup Studio job."""
    job_id = f"reup_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    root = _resolve_work_root(work_root)
    job_dir = root / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    now = _utc_now()
    snap = dict(settings_snapshot or {})
    eff_mask_mode = str(mask_mode or snap.get("mask_mode") or ("auto_ocr" if snap.get("auto_detect_sub_box", True) else "manual"))

    job: Dict[str, Any] = {
        "job_id": job_id,
        "source_url": str(source_url or "").strip(),
        "platform": _detect_platform(source_url),
        "title": str(title or "").strip(),
        "creator_video_key": str(creator_video_key or "").strip(),
        "creator_job_id": str(creator_job_id or "").strip(),
        "require_ocr_check": bool(require_ocr_check),
        "ocr_reviewed": False,
        "ocr_sample_frames": [],
        "profile_slug": str(profile_slug or "default").strip() or "default",
        "profile_name": str(profile_name or "").strip(),
        "creator_name": str(creator_name or "").strip(),
        "target_account_ids": [str(a).strip() for a in (target_account_ids or []) if str(a).strip()],
        "mask_mode": eff_mask_mode,
        "mask_boxes": [],
        "dynamic_mask_tracks": [],
        "manual_mask_boxes": [],
        "source_width": 0,
        "source_height": 0,
        "preview_is_rendered": False,
        "subtitle_position_mode": str(snap.get("subtitle_position_mode") or "at_old_sub"),
        "subtitle_y_percent": float(snap.get("subtitle_y_percent") or 0.76),
        "subtitle_font_size": int(snap.get("subtitle_font_size") or 58),
        "hashtags": "",
        "status": "queued",  # queued | preparing | waiting_ocr_review | ready_for_edit | rendering | done | failed | cancelled
        "step": "queued",
        "progress": 0,
        "message": "Đang chờ xử lý...",
        "auto_render": bool(auto_render),
        "custom_prompt": str(custom_prompt or ""),
        "browser_cookies": str(browser_cookies or ""),
        "has_custom_cookies": bool(custom_cookies and custom_cookies.strip()),
        "work_dir": str(job_dir),
        "source_video": "",
        "original_audio_wav": "",
        "preview_frame": "",
        "duration_sec": 0.0,
        "segments": [],
        "meme_inserts": [],
        "logs": [],
        "settings_snapshot": dict(settings_snapshot or {}),
        "output_filename": "",
        "video_path": "",
        "caption": "",
        "error": "",
        "created_at": now,
        "updated_at": now,
    }
    with _store_lock:
        _atomic_write_json(job_dir / "job.json", job)
    _sb_mirror_job(job, work_root)
    return job


def _hydrate_drive_metadata(job: Dict[str, Any], *, work_root: Optional[str | Path] = None) -> Dict[str, Any]:
    """Backfill Drive fields from sibling `drive_meta.json` when missing on `job.json`."""
    if not isinstance(job, dict):
        return job
    if str(job.get("drive_url") or "").strip() and str(job.get("drive_status") or "").strip() == "uploaded":
        return job

    candidates: List[Path] = []
    vpath_raw = str(job.get("video_path") or "").strip()
    if vpath_raw:
        vp = Path(vpath_raw)
        candidates.extend([vp.parent / "drive_meta.json", vp.with_name(f"{vp.stem}_drive_meta.json")])

    out_rel = str(job.get("output_filename") or "").strip().replace("\\", "/").lstrip("/")
    if out_rel:
        reup_mod = sys.modules.get("reup_pipeline")
        final_base: Optional[Path] = None
        if reup_mod is not None and getattr(reup_mod, "FINAL_DIR", None):
            final_base = Path(str(getattr(reup_mod, "FINAL_DIR")))
        elif work_root is None and not os.environ.get("REUP_STUDIO_WORK_DIR", "").strip():
            final_base = BASE_DIR / "output" / "final"
        if final_base is not None:
            out_p = final_base / out_rel
            candidates.extend([out_p.parent / "drive_meta.json", out_p.with_name(f"{out_p.stem}_drive_meta.json")])

    seen: set[Path] = set()
    for meta_path in candidates:
        if meta_path in seen or not meta_path.is_file():
            continue
        seen.add(meta_path)
        try:
            dm = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(dm, dict):
            continue
        fid = str(dm.get("driveFileId") or "").strip()
        durl = str(dm.get("driveUrl") or "").strip() or (
            f"https://drive.google.com/file/d/{fid}/view" if fid else ""
        )
        if not fid and not durl:
            continue
        job["drive_status"] = "uploaded"
        job["drive_file_id"] = str(job.get("drive_file_id") or fid)
        job["drive_url"] = str(job.get("drive_url") or durl)
        job["drive_folder_id"] = str(
            job.get("drive_folder_id") or dm.get("driveVideoFolderId") or dm.get("driveFolderId") or ""
        )
        job["drive_folder_url"] = str(job.get("drive_folder_url") or dm.get("driveFolderUrl") or "")
        if dm.get("bundleFiles") and not job.get("drive_bundle_files"):
            job["drive_bundle_files"] = list(dm.get("bundleFiles") or [])
        job["drive_error"] = ""
        break
    return job


def get_job(job_id: str, *, work_root: Optional[str | Path] = None) -> Optional[Dict[str, Any]]:
    """Read a single Reup Studio job by ID."""
    path = _job_json_path(job_id, work_root)
    with _store_lock:
        if not path.exists():
            return None
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
    return _hydrate_drive_metadata(job, work_root=work_root) if isinstance(job, dict) else None


def update_job(
    job_id: str,
    updates: Dict[str, Any],
    *,
    work_root: Optional[str | Path] = None,
) -> Optional[Dict[str, Any]]:
    """Atomically update fields on an existing Reup Studio job."""
    path = _job_json_path(job_id, work_root)
    with _store_lock:
        if not path.exists():
            return None
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        job.update(updates or {})
        job["updated_at"] = _utc_now()
        _atomic_write_json(path, job)
    _sb_mirror_job(job, work_root)
    return job


_LAST_SB_LOG_MIRROR: Dict[str, Tuple[float, int]] = {}


def append_log(
    job_id: str,
    line: str,
    *,
    message: Optional[str] = None,
    progress: Optional[int] = None,
    work_root: Optional[str | Path] = None,
) -> Optional[Dict[str, Any]]:
    """Append a timestamped log line to a Reup Studio job (keeps latest 300 lines)."""
    path = _job_json_path(job_id, work_root)
    txt = str(line or "").strip()
    if txt and not txt.startswith("["):
        txt = f"[{datetime.now().strftime('%H:%M:%S')}] {txt}"
    should_sb_mirror = False
    with _store_lock:
        if not path.exists():
            return None
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        logs = list(job.get("logs") or [])
        if txt:
            logs.append(txt)
        job["logs"] = logs[-300:]
        if message is not None:
            job["message"] = str(message)
        if progress is not None:
            job["progress"] = int(progress)
        job["updated_at"] = _utc_now()
        _atomic_write_json(path, job)
        now_m = time.monotonic()
        cur_pct = int(job.get("progress") or 0)
        last_ts, last_pct = _LAST_SB_LOG_MIRROR.get(job_id, (0.0, -99))
        if (now_m - last_ts) >= 8.0 or abs(cur_pct - last_pct) >= 5:
            _LAST_SB_LOG_MIRROR[job_id] = (now_m, cur_pct)
            should_sb_mirror = True
    if should_sb_mirror:
        _sb_mirror_job(job, work_root)
    return job


def update_segments(
    job_id: str,
    segments: List[Dict[str, Any]],
    meme_inserts: Optional[List[Dict[str, Any]]] = None,
    settings_override: Optional[Dict[str, Any]] = None,
    *,
    mask_mode: Optional[str] = None,
    mask_boxes: Optional[List[Dict[str, Any]]] = None,
    manual_mask_boxes: Optional[List[Dict[str, Any]]] = None,
    subtitle_position_mode: Optional[str] = None,
    subtitle_y_percent: Optional[float] = None,
    subtitle_font_size: Optional[int] = None,
    title: Optional[str] = None,
    caption: Optional[str] = None,
    hashtags: Optional[str] = None,
    target_account_ids: Optional[List[str]] = None,
    work_root: Optional[str | Path] = None,
) -> Optional[Dict[str, Any]]:
    """Persist user-edited script segments, meme inserts, and optional settings overrides."""
    job = get_job(job_id, work_root=work_root)
    if not job:
        return None
    clean_segs: List[Dict[str, Any]] = []
    for idx, s in enumerate(segments or [], 1):
        if not isinstance(s, dict):
            continue
        seg_out = {
            "id": int(s.get("id") or idx),
            "start_ms": max(0, int(s.get("start_ms") or 0)),
            "end_ms": max(0, int(s.get("end_ms") or 0)),
            "original_text": str(s.get("original_text") or ""),
            "vi_text": str(s.get("vi_text") or "").strip(),
        }
        if str(s.get("speaker") or "").strip():
            seg_out["speaker"] = str(s["speaker"]).strip()
        if str(s.get("voice_role") or "").strip():
            seg_out["voice_role"] = str(s["voice_role"]).strip()
        if str(s.get("voice") or "").strip():
            seg_out["voice"] = str(s["voice"]).strip()
        clean_segs.append(seg_out)

    updates: Dict[str, Any] = {"segments": clean_segs}
    if meme_inserts is not None:
        clean_memes: List[Dict[str, Any]] = []
        for m in meme_inserts:
            if not isinstance(m, dict):
                continue
            mf = str(m.get("meme_file") or "").strip()
            if not mf:
                continue
            clean_memes.append({
                "meme_file": mf,
                "time_sec": max(0.0, float(m.get("time_sec") or 0.0)),
                "duration_sec": max(0.8, min(float(m.get("duration_sec") or 2.2), 6.0)),
                "position": str(m.get("position") or "bottom_center"),
            })
        updates["meme_inserts"] = clean_memes

    if isinstance(settings_override, dict) and settings_override:
        snap = dict(job.get("settings_snapshot") or {})
        snap.update(settings_override)
        updates["settings_snapshot"] = snap
    if mask_mode is not None:
        updates["mask_mode"] = str(mask_mode)
    if mask_boxes is not None:
        updates["mask_boxes"] = list(mask_boxes)
    if manual_mask_boxes is not None:
        updates["manual_mask_boxes"] = list(manual_mask_boxes)
    if subtitle_position_mode is not None and str(subtitle_position_mode).strip() in ("at_old_sub", "below_video"):
        updates["subtitle_position_mode"] = str(subtitle_position_mode).strip()
    if subtitle_y_percent is not None:
        try:
            updates["subtitle_y_percent"] = max(0.05, min(0.95, float(subtitle_y_percent)))
        except (TypeError, ValueError):
            pass
    if subtitle_font_size is not None:
        try:
            updates["subtitle_font_size"] = max(24, min(120, int(subtitle_font_size)))
        except (TypeError, ValueError):
            pass
    if title is not None:
        updates["title"] = str(title).strip()
    if caption is not None:
        updates["caption"] = str(caption).strip()
    if hashtags is not None:
        updates["hashtags"] = str(hashtags).strip()
    if target_account_ids is not None:
        updates["target_account_ids"] = [str(a).strip() for a in target_account_ids if str(a).strip()]

    old_segs = list(job.get("segments") or [])
    work_dir = Path(str(job.get("work_dir") or _job_json_path(job_id, work_root).parent))
    tts_dir = work_dir / "tts_segments"
    if tts_dir.is_dir():
        dirty_indices: List[int] = []
        for idx, seg_out in enumerate(clean_segs, 1):
            if idx > len(old_segs):
                dirty_indices.append(idx)
                continue
            prev = old_segs[idx - 1] if isinstance(old_segs[idx - 1], dict) else {}
            if (
                str(prev.get("vi_text") or "").strip() != seg_out["vi_text"]
                or str(prev.get("voice") or "").strip() != str(seg_out.get("voice") or "").strip()
                or str(prev.get("voice_role") or "").strip() != str(seg_out.get("voice_role") or "").strip()
            ):
                dirty_indices.append(idx)
        for idx in range(len(clean_segs) + 1, len(old_segs) + 1):
            dirty_indices.append(idx)
        if dirty_indices:
            manifest_p = tts_dir / "tts_cache_manifest.json"
            manifest_data: Optional[Dict[str, Any]] = None
            if manifest_p.is_file():
                try:
                    loaded_m = json.loads(manifest_p.read_text(encoding="utf-8"))
                    if isinstance(loaded_m, dict):
                        manifest_data = loaded_m
                except Exception:
                    manifest_data = None
            manifest_changed = False
            for idx in dirty_indices:
                for ext in (".mp3", ".wav"):
                    f_p = tts_dir / f"seg_{idx:03d}{ext}"
                    if f_p.exists():
                        try:
                            f_p.unlink()
                        except OSError:
                            pass
                if manifest_data is not None and f"seg_{idx:03d}" in manifest_data:
                    manifest_data.pop(f"seg_{idx:03d}", None)
                    manifest_changed = True
            if manifest_changed and manifest_data is not None:
                _atomic_write_json(manifest_p, manifest_data)

    return update_job(job_id, updates, work_root=work_root)


def list_jobs(limit: int = 50, *, work_root: Optional[str | Path] = None) -> List[Dict[str, Any]]:
    """List Reup Studio jobs sorted newest-first."""
    root = _resolve_work_root(work_root)
    if not root.is_dir():
        return []
    jobs: List[Dict[str, Any]] = []
    with _store_lock:
        for child in root.iterdir():
            if not child.is_dir():
                continue
            jp = child / "job.json"
            if not jp.exists():
                continue
            try:
                data = json.loads(jp.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("job_id"):
                    jobs.append(data)
            except Exception:
                continue
    for item in jobs:
        _hydrate_drive_metadata(item, work_root=work_root)
    jobs.sort(key=lambda j: str(j.get("created_at") or ""), reverse=True)
    return jobs[:max(1, int(limit))]


def delete_job(job_id: str, *, work_root: Optional[str | Path] = None) -> bool:
    """Delete a Reup Studio job and its work directory."""
    path = _job_json_path(job_id, work_root)
    job_dir = path.parent
    with _store_lock:
        if not job_dir.exists():
            return False
        shutil.rmtree(job_dir, ignore_errors=True)
    _sb_delete_job(job_id, work_root)
    return True
