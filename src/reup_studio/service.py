"""Two-stage Reup Studio execution service (Prepare -> Segment Edit -> Render)."""

from __future__ import annotations

import collections
import concurrent.futures
import os
import shutil
import subprocess
import sys
import threading
from typing import Any, Dict, List, Optional, Tuple

from . import job_store

MAX_HARD_WORKERS = 3
_POOL_COND = threading.Condition()
_RAW_EXECUTOR: Optional[concurrent.futures.ThreadPoolExecutor] = None
_REUP_MAX_WORKERS: Optional[int] = None
_ACTIVE_WORKERS: int = 0
_WAIT_DEQUE: "collections.deque[Dict[str, Any]]" = collections.deque()
_POOL_EPOCH: int = 0


def _read_configured_max_workers() -> int:
    try:
        import reup_settings
        return max(1, min(MAX_HARD_WORKERS, int(reup_settings.load_reup_settings().get("max_workers") or 2)))
    except Exception:
        return 2


def get_max_workers() -> int:
    global _REUP_MAX_WORKERS
    with _POOL_COND:
        if _REUP_MAX_WORKERS is None:
            _REUP_MAX_WORKERS = _read_configured_max_workers()
        return _REUP_MAX_WORKERS


def get_active_workers() -> int:
    with _POOL_COND:
        return _ACTIVE_WORKERS


def set_max_workers(count: int) -> int:
    global _REUP_MAX_WORKERS
    n = max(1, min(MAX_HARD_WORKERS, int(count or 2)))
    with _POOL_COND:
        _REUP_MAX_WORKERS = n
        _POOL_COND.notify_all()
    _get_executor()
    return n


class _GlobalReupExecutor:
    """Single global FIFO gated executor shared across all Reup Pages & entry points."""

    def submit(self, fn, /, *args, **kwargs):
        global _RAW_EXECUTOR, _REUP_MAX_WORKERS
        ticket: Dict[str, Any] = {"cancelled": False}
        with _POOL_COND:
            if _REUP_MAX_WORKERS is None:
                _REUP_MAX_WORKERS = _read_configured_max_workers()
            if _RAW_EXECUTOR is None or getattr(_RAW_EXECUTOR, "_shutdown", False):
                _RAW_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                    max_workers=MAX_HARD_WORKERS,
                    thread_name_prefix="ReupWorker",
                )
            raw_ex = _RAW_EXECUTOR
            epoch = _POOL_EPOCH
            _WAIT_DEQUE.append(ticket)

        def _gated_runner():
            global _ACTIVE_WORKERS
            acquired = False
            try:
                with _POOL_COND:
                    while True:
                        if ticket["cancelled"] or _POOL_EPOCH != epoch:
                            try:
                                _WAIT_DEQUE.remove(ticket)
                            except ValueError:
                                pass
                            _POOL_COND.notify_all()
                            return None
                        while _WAIT_DEQUE and _WAIT_DEQUE[0].get("cancelled"):
                            _WAIT_DEQUE.popleft()
                        cur_limit = _REUP_MAX_WORKERS if _REUP_MAX_WORKERS is not None else 2
                        if (
                            _WAIT_DEQUE
                            and _WAIT_DEQUE[0] is ticket
                            and _ACTIVE_WORKERS < cur_limit
                        ):
                            _WAIT_DEQUE.popleft()
                            _ACTIVE_WORKERS += 1
                            acquired = True
                            _POOL_COND.notify_all()
                            break
                        _POOL_COND.wait(timeout=0.5)
                return fn(*args, **kwargs)
            finally:
                if acquired:
                    with _POOL_COND:
                        _ACTIVE_WORKERS = max(0, _ACTIVE_WORKERS - 1)
                        _POOL_COND.notify_all()

        fut = raw_ex.submit(_gated_runner)

        def _on_done(f):
            if f.cancelled():
                with _POOL_COND:
                    ticket["cancelled"] = True
                    try:
                        _WAIT_DEQUE.remove(ticket)
                    except ValueError:
                        pass
                    _POOL_COND.notify_all()

        fut.add_done_callback(_on_done)
        return fut

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        global _RAW_EXECUTOR, _ACTIVE_WORKERS, _POOL_EPOCH
        with _POOL_COND:
            _POOL_EPOCH += 1
            for t in _WAIT_DEQUE:
                t["cancelled"] = True
            _WAIT_DEQUE.clear()
            raw_ex = _RAW_EXECUTOR
            _RAW_EXECUTOR = None
            if not wait:
                _ACTIVE_WORKERS = 0
            _POOL_COND.notify_all()
        if raw_ex is not None:
            try:
                raw_ex.shutdown(wait=wait, cancel_futures=cancel_futures)
            except TypeError:
                raw_ex.shutdown(wait=wait)
        if wait:
            with _POOL_COND:
                _ACTIVE_WORKERS = 0


_REUP_EXECUTOR: _GlobalReupExecutor = _GlobalReupExecutor()


def _get_executor() -> _GlobalReupExecutor:
    global _REUP_EXECUTOR, _RAW_EXECUTOR, _REUP_MAX_WORKERS
    with _POOL_COND:
        if _REUP_MAX_WORKERS is None:
            _REUP_MAX_WORKERS = _read_configured_max_workers()
        if _REUP_EXECUTOR is None:
            _REUP_EXECUTOR = _GlobalReupExecutor()
        if _RAW_EXECUTOR is None or getattr(_RAW_EXECUTOR, "_shutdown", False):
            _RAW_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                max_workers=MAX_HARD_WORKERS,
                thread_name_prefix="ReupWorker",
            )
        return _REUP_EXECUTOR


def _resolve_creator_store(creator_store: Optional[Any] = None) -> Optional[Any]:
    if creator_store is not None:
        return creator_store
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    app_mod = sys.modules.get("app_ui")
    if app_mod is not None and hasattr(app_mod, "get_creator_reup_runtime"):
        try:
            return app_mod.get_creator_reup_runtime().get("store")
        except Exception:
            return None
    return None


def _sync_creator_job_state(
    job: Optional[Dict[str, Any]],
    *,
    status: Optional[str] = None,
    job_stage: Optional[str] = None,
    source_local_path: Optional[str] = None,
    output_filename: Optional[str] = None,
    output_path: Optional[str] = None,
    caption: Optional[str] = None,
    error_message: Optional[str] = None,
    progress_percent: Optional[int] = None,
    progress_message: Optional[str] = None,
    creator_store: Optional[Any] = None,
) -> None:
    """Keep linked `creator_reup_jobs` record in sync across early OCR checkpoint, render, and completion."""
    if not isinstance(job, dict):
        return
    c_jid = str(job.get("creator_job_id") or "").strip()
    if not c_jid:
        return
    store = _resolve_creator_store(creator_store)
    if store is None:
        return
    try:
        st_low = str(status or "").strip().lower()
        if st_low in ("completed", "failed", "cancelled", "interrupted"):
            store.update_reup_job_status(
                c_jid,
                status=st_low,
                job_stage=job_stage,
                work_dir=job.get("work_dir"),
                source_local_path=source_local_path or job.get("source_video"),
                output_filename=output_filename,
                output_path=output_path,
                caption=caption,
                error_message=error_message,
                progress_percent=progress_percent,
                progress_message=progress_message,
            )
        else:
            store.update_reup_job_stage(
                c_jid,
                job_stage=job_stage or "processing",
                work_dir=job.get("work_dir"),
                source_local_path=source_local_path or job.get("source_video"),
                progress_percent=progress_percent,
                progress_message=progress_message,
                studio_job_id=job.get("job_id"),
            )
    except Exception:
        pass


def cancel_job(
    job_id: str,
    *,
    work_root: Optional[str] = None,
    creator_store: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    job = job_store.get_job(job_id, work_root=work_root)
    if not job:
        return None
    if str(job.get("status") or "").strip().lower() in ("queued", "preparing", "waiting_ocr_review", "rendering"):
        upd = job_store.update_job(
            job_id,
            {"status": "cancelled", "step": "cancelled", "message": "Đã hủy chờ trong hàng đợi."},
            work_root=work_root,
        )
        _sync_creator_job_state(
            upd or job,
            status="cancelled",
            error_message="Đã hủy từ Hàng đợi Reup.",
            creator_store=creator_store,
        )
        return upd
    return job


def _on_reup_render_complete(
    job: Dict[str, Any],
    out_name: str,
    out_mp4: str,
    work_root: Optional[str],
    *,
    creator_store: Optional[Any] = None,
) -> None:
    """Sync finished Reup Studio MP4 with Creator store, lifecycle registry & optional auto Drive push."""
    _sync_creator_job_state(
        job,
        status="completed",
        job_stage="completed",
        output_filename=out_name,
        output_path=out_mp4,
        caption=str(job.get("caption") or ""),
        progress_percent=100,
        progress_message="Hoàn thành xuất video Reup!",
        creator_store=creator_store,
    )
    try:
        store = _resolve_creator_store(creator_store)
        if store is not None and hasattr(store, "mark_video_processed_by_source"):
            store.mark_video_processed_by_source(
                video_key=str(job.get("creator_video_key") or ""),
                source_url=str(job.get("source_url") or ""),
            )
    except Exception:
        pass
    job_id = str(job.get("job_id") or "")
    plat = str(job.get("platform") or "douyin").lower()
    vtype = f"reup_{plat}" if plat not in ("web", "") else "reup_douyin"
    pslug = str(job.get("profile_slug") or "default")
    pname = str(job.get("profile_name") or "")
    try:
        import video_lifecycle_store

        sync_db = work_root is None and not os.environ.get("PYTEST_CURRENT_TEST")
        video_lifecycle_store.upsert_lifecycle_record(
            {
                "file_name": out_name,
                "status": "rendered",
                "video_type": vtype,
                "vault": "reup",
                "creator_name": str(job.get("creator_name") or ""),
                "source_post_id": str(job.get("creator_video_key") or ""),
                "post_url": str(job.get("source_url") or ""),
                "title": str(job.get("title") or job_id),
                "profile_slug": pslug,
                "profile_name": pname,
            },
            sync_db=sync_db,
        )
    except Exception:
        pass

    if work_root is None and not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            import reup_pipeline
            import gdrive_uploader
            from gdrive_uploader import load_drive_prefs, maybe_auto_upload_rendered_video

            final_dir = reup_pipeline.Path(reup_pipeline.FINAL_DIR).resolve()
            prefs = load_drive_prefs(final_dir)
            if prefs.get("auto_upload"):
                job_store.update_job(
                    job_id,
                    {"drive_status": "uploading", "drive_error": ""},
                    work_root=work_root,
                )

            drive_warnings = []

            def _drive_log(msg: str, level: str = "INFO") -> None:
                job_store.append_log(job_id, msg, work_root=work_root)
                if str(level).upper() in ("WARN", "WARNING", "ERROR") or "⚠️" in str(msg):
                    drive_warnings.append(str(msg))

            api_base = gdrive_uploader.resolve_autopub_api_base()
            res = maybe_auto_upload_rendered_video(
                final_dir=final_dir,
                file_name=out_name,
                api_base=api_base,
                log_fn=_drive_log,
            )
            if isinstance(res, dict) and res.get("driveFileId"):
                job_store.update_job(
                    job_id,
                    {
                        "drive_status": "uploaded",
                        "drive_file_id": res.get("driveFileId"),
                        "drive_url": res.get("driveUrl", ""),
                        "drive_folder_id": res.get("driveVideoFolderId", ""),
                        "drive_folder_url": res.get("driveFolderUrl", ""),
                        "drive_bundle_files": res.get("bundleFiles") or [],
                        "drive_error": "",
                    },
                    work_root=work_root,
                )
            elif prefs.get("auto_upload") and drive_warnings:
                job_store.update_job(
                    job_id,
                    {
                        "drive_status": "failed",
                        "drive_error": drive_warnings[-1],
                    },
                    work_root=work_root,
                )
        except Exception as exc:
            job_store.update_job(
                job_id,
                {"drive_status": "failed", "drive_error": str(exc)},
                work_root=work_root,
            )


def _extract_preview_frame(ffmpeg_exe: str, source_video: str, out_jpg: str, duration_sec: float) -> str:
    """Extract a representative preview frame (~25% mark) for visual mask/subtitle placement."""
    ts = max(0.5, min(float(duration_sec or 4.0) * 0.25, max(0.5, float(duration_sec or 4.0) - 0.5)))
    cmd = [
        ffmpeg_exe, "-y", "-nostdin",
        "-ss", f"{ts:.2f}",
        "-i", source_video,
        "-frames:v", "1",
        "-q:v", "3",
        out_jpg,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    if res.returncode == 0 and os.path.exists(out_jpg) and os.path.getsize(out_jpg) > 500:
        return out_jpg
    return ""


def extract_preview_frame_if_missing(job_id: str, *, work_root: Optional[str] = None) -> str:
    """Ensure preview_frame.jpg exists for any Reup job that has a source or rendered MP4."""
    import reup_pipeline

    job = job_store.get_job(job_id, work_root=work_root)
    if not job:
        return ""
    pf = str(job.get("preview_frame") or "").strip()
    work_dir = str(job.get("work_dir") or "").strip()
    if not work_dir:
        return pf if (pf and os.path.exists(pf)) else ""
    os.makedirs(work_dir, exist_ok=True)
    src_w = int(job.get("source_width") or 0)
    src_h = int(job.get("source_height") or 0)
    is_rendered_preview = bool(job.get("preview_is_rendered"))
    cand_mp4 = ""
    cand_is_rendered = False
    for p, is_ren in (
        (job.get("source_video"), False),
        (reup_pipeline._find_valid_cached_source(work_dir), False),
        (job.get("video_path"), True),
        (os.path.join(reup_pipeline.FINAL_DIR, str(job.get("output_filename") or "")) if job.get("output_filename") else "", True),
    ):
        if p and os.path.exists(p):
            cand_mp4 = str(p)
            cand_is_rendered = is_ren
            break

    if pf and os.path.exists(pf) and os.path.getsize(pf) > 500:
        if (src_w <= 0 or src_h <= 0) and cand_mp4:
            try:
                vi = reup_pipeline.probe_video_info(cand_mp4) or {}
                if vi.get("width") and vi.get("height"):
                    job_store.update_job(
                        job_id,
                        {
                            "source_width": int(vi["width"]),
                            "source_height": int(vi["height"]),
                            "preview_is_rendered": cand_is_rendered,
                        },
                        work_root=work_root,
                    )
            except Exception:
                pass
        return pf

    if not cand_mp4:
        return ""

    dur_sec = float(job.get("duration_sec") or 0.0)
    try:
        vi = reup_pipeline.probe_video_info(cand_mp4) or {}
        if dur_sec <= 0.0:
            dur_sec = float(vi.get("duration") or 0.0)
        if src_w <= 0 or src_h <= 0:
            src_w = int(vi.get("width") or 0)
            src_h = int(vi.get("height") or 0)
            is_rendered_preview = cand_is_rendered
    except Exception:
        pass
    out_jpg = os.path.join(work_dir, "preview_frame.jpg")
    extracted = _extract_preview_frame(reup_pipeline.get_ffmpeg_exe(), cand_mp4, out_jpg, dur_sec)
    if extracted:
        upd = {"preview_frame": extracted, "preview_is_rendered": is_rendered_preview}
        if src_w > 0 and src_h > 0:
            upd["source_width"] = src_w
            upd["source_height"] = src_h
        job_store.update_job(job_id, upd, work_root=work_root)
    return extracted


def _normalize_mask_boxes_payload(raw_boxes: Any) -> list[Dict[str, Any]]:
    clean: list[Dict[str, Any]] = []
    for idx, b in enumerate(raw_boxes or [], 1):
        if not isinstance(b, dict):
            continue
        try:
            x = max(0.0, min(0.92, float(b.get("x_percent") if b.get("x_percent") is not None else 0.04)))
            y = max(0.0, min(0.94, float(b.get("y_percent") if b.get("y_percent") is not None else 0.72)))
            w = max(0.06, min(1.0 - x, float(b.get("width_percent") if b.get("width_percent") is not None else 0.92)))
            h = max(0.04, min(1.0 - y, float(b.get("height_percent") if b.get("height_percent") is not None else 0.14)))
            item_clean = {
                "x_percent": round(x, 4),
                "y_percent": round(y, 4),
                "width_percent": round(w, 4),
                "height_percent": round(h, 4),
                "region": str(b.get("region") or f"manual_{idx}"),
                "sample_text": str(b.get("sample_text") or ""),
            }
            for pk, lim in (("patch_src_x_percent", 1.0 - w), ("patch_src_y_percent", 1.0 - h)):
                if b.get(pk) is not None:
                    try:
                        pv = float(b.get(pk))
                        if pv >= 0.0:
                            item_clean[pk] = round(max(0.0, min(pv, max(0.0, lim))), 4)
                    except (TypeError, ValueError):
                        pass
            for tk in ("start_sec", "end_sec", "line_count", "confidence"):
                if b.get(tk) is not None:
                    item_clean[tk] = b.get(tk)
            clean.append(item_clean)
        except (TypeError, ValueError):
            continue
    return clean


def update_mask_config(
    job_id: str,
    *,
    mask_mode: Optional[str] = None,
    manual_mask_boxes: Optional[list[Dict[str, Any]]] = None,
    mask_boxes: Optional[list[Dict[str, Any]]] = None,
    subtitle_cover_mode: Optional[str] = None,
    patch_src_mode: Optional[str] = None,
    patch_src_x_percent: Optional[float] = None,
    patch_src_y_percent: Optional[float] = None,
    subtitle_position_mode: Optional[str] = None,
    subtitle_y_percent: Optional[float] = None,
    subtitle_font_size: Optional[int] = None,
    sync_to_settings: bool = False,
    work_root: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Persist interactive mask mode/boxes and subtitle layout on a Reup job (and optionally Reup settings)."""
    import reup_settings

    job = job_store.get_job(job_id, work_root=work_root)
    if not job:
        return None

    updates: Dict[str, Any] = {}
    snap = dict(job.get("settings_snapshot") or reup_settings.load_reup_settings())
    settings_patch: Dict[str, Any] = {}

    if mask_mode is not None:
        m = "manual" if str(mask_mode).strip().lower() == "manual" else "auto_ocr"
        updates["mask_mode"] = m
        snap["mask_mode"] = m
        settings_patch["mask_mode"] = m

    if manual_mask_boxes is not None:
        clean_manual = _normalize_mask_boxes_payload(manual_mask_boxes)
        updates["manual_mask_boxes"] = clean_manual
        snap["manual_mask_boxes"] = clean_manual
        settings_patch["manual_mask_boxes"] = clean_manual
        if clean_manual:
            primary = clean_manual[-1]
            for k in ("x_percent", "y_percent", "width_percent", "height_percent"):
                sk = f"mask_{k}"
                snap[sk] = primary[k]
                settings_patch[sk] = primary[k]
            if primary.get("patch_src_x_percent") is not None and primary.get("patch_src_y_percent") is not None:
                snap["patch_src_x_percent"] = primary["patch_src_x_percent"]
                snap["patch_src_y_percent"] = primary["patch_src_y_percent"]
                settings_patch["patch_src_x_percent"] = primary["patch_src_x_percent"]
                settings_patch["patch_src_y_percent"] = primary["patch_src_y_percent"]

    if mask_boxes is not None:
        clean_mb = _normalize_mask_boxes_payload(mask_boxes)
        updates["mask_boxes"] = clean_mb
        # Mirror manual Khung Trắng coordinate onto matching dynamic_mask_tracks if active
        if clean_mb and job.get("dynamic_mask_tracks"):
            px0 = clean_mb[0].get("patch_src_x_percent")
            py0 = clean_mb[0].get("patch_src_y_percent")
            if px0 is not None and py0 is not None and float(px0) >= 0.0 and float(py0) >= 0.0:
                updates["dynamic_mask_tracks"] = [
                    {**t, "patch_src_x_percent": float(px0), "patch_src_y_percent": float(py0)}
                    if isinstance(t, dict) and str(t.get("region") or "") != "split_outro" else t
                    for t in (job.get("dynamic_mask_tracks") or [])
                ]

    if subtitle_cover_mode is not None:
        cm = str(subtitle_cover_mode).strip().lower()
        if cm in ("auto_by_aspect", "patch_clone", "frosted_white", "feathered_blur", "blur_band", "solid_box", "none"):
            updates["subtitle_cover_mode"] = cm
            snap["subtitle_cover_mode"] = cm
            settings_patch["subtitle_cover_mode"] = cm

    if patch_src_mode is not None:
        psm = "manual" if str(patch_src_mode).strip().lower() == "manual" else "auto"
        snap["patch_src_mode"] = psm
        settings_patch["patch_src_mode"] = psm

    for pk in ("patch_src_x_percent", "patch_src_y_percent"):
        pval = patch_src_x_percent if pk == "patch_src_x_percent" else patch_src_y_percent
        if pval is not None:
            try:
                pf = float(pval)
                norm_pv = round(max(0.0, min(pf, 0.96)), 4) if pf >= 0.0 else -1.0
                snap[pk] = norm_pv
                settings_patch[pk] = norm_pv
                updates[pk] = norm_pv
            except (TypeError, ValueError):
                pass

    if subtitle_position_mode is not None:
        raw_spm = str(subtitle_position_mode).strip().lower()
        spm = raw_spm if raw_spm in ("auto_by_aspect", "below_video", "at_old_sub") else "at_old_sub"
        updates["subtitle_position_mode"] = spm
        snap["subtitle_position_mode"] = spm
        settings_patch["subtitle_position_mode"] = spm

    if subtitle_y_percent is not None:
        try:
            sy = round(max(0.05, min(0.95, float(subtitle_y_percent))), 4)
            updates["subtitle_y_percent"] = sy
            snap["subtitle_y_percent"] = sy
            settings_patch["subtitle_y_percent"] = sy
        except (TypeError, ValueError):
            pass

    if subtitle_font_size is not None:
        try:
            sfs = max(24, min(120, int(subtitle_font_size)))
            updates["subtitle_font_size"] = sfs
            snap["subtitle_font_size"] = sfs
            settings_patch["subtitle_font_size"] = sfs
        except (TypeError, ValueError):
            pass

    updates["settings_snapshot"] = snap
    updated = job_store.update_job(job_id, updates, work_root=work_root)
    if sync_to_settings and settings_patch:
        try:
            reup_settings.save_reup_settings(settings_patch)
        except Exception:
            pass
    return updated


def detect_job_ocr(
    job_id: str,
    *,
    ocr_engine: Optional[str] = None,
    work_root: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Run AI OCR multi-region text/subtitle detection on a Reup job's video."""
    import reup_pipeline
    import reup_settings
    from .subtitle_detector import detect_subtitle_band

    job = job_store.get_job(job_id, work_root=work_root)
    if not job:
        return None
    work_dir = str(job.get("work_dir") or "").strip()
    extract_preview_frame_if_missing(job_id, work_root=work_root)

    cand_mp4 = ""
    for p in (
        job.get("source_video"),
        reup_pipeline._find_valid_cached_source(work_dir) if work_dir else "",
        job.get("video_path"),
        os.path.join(reup_pipeline.FINAL_DIR, str(job.get("output_filename") or "")) if job.get("output_filename") else "",
    ):
        if p and os.path.exists(p):
            cand_mp4 = str(p)
            break
    if not cand_mp4:
        return job

    cfg = reup_settings.load_profile_reup_settings(str(job.get("profile_slug") or "default"))
    if isinstance(job.get("settings_snapshot"), dict) and job.get("settings_snapshot"):
        cfg = reup_settings.merge_with_defaults({**cfg, **job["settings_snapshot"]})
    dur_sec = float(job.get("duration_sec") or 0.0)
    det = detect_subtitle_band(
        cand_mp4,
        work_dir,
        duration_sec=dur_sec,
        ocr_engine=str(ocr_engine or cfg.get("ocr_engine") or "auto"),
        ffmpeg_exe=reup_pipeline.get_ffmpeg_exe(),
        segments=job.get("segments") or None,
        tracking_mode=str(cfg.get("ocr_tracking_mode") or "static_sub_only"),
        ignore_watermarks=bool(cfg.get("mask_ignore_watermarks", True)),
        max_sub_height_percent=float(cfg.get("mask_max_height_percent", 0.09)),
    )
    snap = dict(job.get("settings_snapshot") or cfg)
    snap["mask_mode"] = "auto_ocr"
    snap["auto_detect_sub_box"] = True
    dyn_tracks = list(det.get("dynamic_mask_tracks") or [])
    ocr_samples = list(det.get("ocr_sample_frames") or [])
    if det.get("detected") and det.get("mask_y_percent") is not None:
        snap["mask_y_percent"] = float(det["mask_y_percent"])
        snap["mask_height_percent"] = float(det["mask_height_percent"])
    upd_payload: Dict[str, Any] = {
        "mask_mode": "auto_ocr",
        "detected_subtitle_band": det,
        "mask_boxes": list(det.get("mask_boxes") or []),
        "dynamic_mask_tracks": dyn_tracks,
        "ocr_sample_frames": ocr_samples,
        "settings_snapshot": snap,
    }
    if ocr_samples and os.path.isfile(str(ocr_samples[0].get("file_path") or "")) and not job.get("preview_is_rendered"):
        preview_jpg = os.path.join(work_dir, "preview_frame.jpg")
        try:
            shutil.copyfile(str(ocr_samples[0]["file_path"]), preview_jpg)
            upd_payload["preview_frame"] = preview_jpg
        except OSError:
            pass
    job_store.append_log(
        job_id,
        f"🎯 [OCR Tracking] source={det.get('source')} | {len(dyn_tracks)} đoạn động | {len(ocr_samples)} ảnh mẫu | bỏ qua {det.get('ignored_watermarks_count', 0)} logo góc",
        work_root=work_root,
    )
    return job_store.update_job(
        job_id,
        upd_payload,
        work_root=work_root,
    )


def _maybe_attach_patch_sources(
    source_video: str,
    cfg: Dict[str, Any],
    src_w: int,
    src_h: int,
    dur_sec: float,
    boxes: List[Dict[str, Any]],
    *,
    avoid_boxes: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Populate clean same-frame patch coordinates when effective cover mode resolves to `patch_clone`."""
    if not boxes:
        return boxes
    try:
        import reup_pipeline
        eff_cover = reup_pipeline._resolve_subtitle_cover_mode(
            str(cfg.get("subtitle_cover_mode") or "auto_by_aspect"),
            src_w=int(src_w or 0),
            src_h=int(src_h or 0),
        )
        if eff_cover != "patch_clone":
            return boxes
        if str(cfg.get("patch_src_mode") or "auto").strip().lower() == "manual":
            px = cfg.get("patch_src_x_percent")
            py = cfg.get("patch_src_y_percent")
            if px is not None and py is not None and float(px) >= 0.0 and float(py) >= 0.0:
                return [
                    {**b, "patch_src_x_percent": float(px), "patch_src_y_percent": float(py)}
                    if isinstance(b, dict) and str(b.get("region") or "") != "split_outro" else b
                    for b in boxes
                ]
        from .subtitle_detector import attach_clean_patch_sources
        return attach_clean_patch_sources(
            source_video,
            boxes,
            duration_sec=float(dur_sec or 0.0),
            avoid_boxes=avoid_boxes or boxes,
        )
    except Exception:
        return boxes


def _sync_preview_with_ocr_sample(work_dir: str, ocr_samples: List[Dict[str, Any]], fallback_preview: str = "") -> str:
    """Copy first representative OCR sample frame (containing subtitle) over preview_frame.jpg."""
    if not ocr_samples or not work_dir:
        return fallback_preview
    first_fp = str((ocr_samples[0] or {}).get("file_path") or "").strip()
    if not first_fp or not os.path.isfile(first_fp):
        return fallback_preview
    preview_jpg = os.path.join(work_dir, "preview_frame.jpg")
    try:
        if os.path.abspath(first_fp) != os.path.abspath(preview_jpg):
            shutil.copyfile(first_fp, preview_jpg)
        return preview_jpg
    except OSError:
        return fallback_preview


def run_prepare_stage(
    job_id: str,
    *,
    custom_cookies: str = "",
    resume_after_ocr: bool = False,
    work_root: Optional[str] = None,
    creator_store: Optional[Any] = None,
) -> Dict[str, Any]:
    """Stage 1: Download + Early Preview + Early AI OCR (with optional check-OCR pause) -> Gemini Script."""
    import reup_pipeline
    import reup_settings

    job = job_store.get_job(job_id, work_root=work_root)
    if not job:
        raise RuntimeError(f"Reup job not found: {job_id}")

    work_dir = job["work_dir"]
    os.makedirs(work_dir, exist_ok=True)
    prof_cfg = reup_settings.load_profile_reup_settings(str(job.get("profile_slug") or "default"))
    cfg = reup_settings.merge_with_defaults({**prof_cfg, **(job.get("settings_snapshot") or {})})

    try:
        cur_job = job
        source_video = ""
        dur_sec = float(cur_job.get("duration_sec") or 0.0)
        eff_mask_mode = str(
            cur_job.get("mask_mode")
            or cfg.get("mask_mode")
            or ("auto_ocr" if cfg.get("auto_detect_sub_box", True) else "manual")
        ).lower()

        can_skip_phase1a = False
        if resume_after_ocr:
            cand_src = str(cur_job.get("source_video") or "").strip() or (reup_pipeline._find_valid_cached_source(work_dir) or "")
            if cand_src and os.path.isfile(cand_src):
                source_video = cand_src
                can_skip_phase1a = True

        if not can_skip_phase1a:
            job_store.append_log(
                job_id,
                f"⚙️ [Prepare] Profile={cur_job.get('profile_slug') or 'default'} | Tone={cfg.get('translation_mode')} | OCR={cfg.get('ocr_tracking_mode')}",
                message="Đang tải video nguồn...",
                progress=10,
                work_root=work_root,
            )
            job_store.update_job(
                job_id,
                {"status": "preparing", "step": "downloading", "progress": 10, "message": "Đang tải video nguồn..."},
                work_root=work_root,
            )
            _sync_creator_job_state(
                cur_job,
                job_stage="downloading",
                progress_percent=10,
                progress_message="Đang tải video nguồn...",
                creator_store=creator_store,
            )

            source_video = reup_pipeline._find_valid_cached_source(work_dir)
            if not source_video:
                cached_by_url = None
                try:
                    cached_by_url = reup_pipeline._find_cached_source_for_url(cur_job["source_url"])
                except Exception:
                    cached_by_url = None
                if cached_by_url and os.path.isfile(cached_by_url):
                    ext = os.path.splitext(cached_by_url)[1] or ".mp4"
                    local_target = os.path.join(work_dir, f"source{ext}")
                    if os.path.abspath(cached_by_url) != os.path.abspath(local_target):
                        try:
                            shutil.copyfile(cached_by_url, local_target)
                            source_video = local_target
                        except OSError:
                            source_video = cached_by_url
                    else:
                        source_video = cached_by_url
                    job_store.append_log(job_id, f"📦 [Cache] Tái sử dụng video nguồn đã tải sẵn ({os.path.basename(source_video)}).", work_root=work_root)
                else:
                    source_video = reup_pipeline.download_video_from_url(
                        cur_job["source_url"],
                        work_dir,
                        browser_cookies=cur_job.get("browser_cookies", ""),
                        custom_cookies=custom_cookies,
                        log_cb=lambda m: job_store.append_log(job_id, m, work_root=work_root),
                        progress_cb=lambda pct, smsg: job_store.update_job(job_id, {"progress": pct, "message": smsg}, work_root=work_root),
                    )
                    try:
                        reup_pipeline._save_cached_source_for_url(
                            cur_job["source_url"],
                            source_video,
                            verified_video_id=reup_pipeline._extract_platform_video_id(cur_job["source_url"]),
                        )
                    except Exception:
                        pass

            vinfo = reup_pipeline.probe_video_info(source_video)
            dur_sec = float(vinfo.get("duration") or 0.0)
            job_store.append_log(
                job_id,
                f"🎬 [Nguồn OK] {vinfo.get('width', 0)}x{vinfo.get('height', 0)} | {dur_sec:.1f}s | audio={vinfo.get('has_audio')}",
                work_root=work_root,
            )

            preview_jpg = os.path.join(work_dir, "preview_frame.jpg")
            preview_path = _extract_preview_frame(reup_pipeline.get_ffmpeg_exe(), source_video, preview_jpg, dur_sec)

            # Publish source video + initial preview immediately after download finishes
            cur_job = job_store.update_job(
                job_id,
                {
                    "step": "downloaded",
                    "progress": 20,
                    "message": "Đã tải video xong — đang kiểm tra khung chữ...",
                    "source_video": source_video,
                    "source_width": int(vinfo.get("width") or 0),
                    "source_height": int(vinfo.get("height") or 0),
                    "preview_frame": preview_path,
                    "preview_is_rendered": False,
                    "duration_sec": dur_sec,
                    "settings_snapshot": cfg,
                },
                work_root=work_root,
            ) or cur_job
            _sync_creator_job_state(
                cur_job,
                job_stage="downloaded",
                source_local_path=source_video,
                progress_percent=20,
                progress_message="Đã tải video xong",
                creator_store=creator_store,
            )
            if str(cur_job.get("status") or "").lower() == "cancelled":
                return cur_job

            # Early AI OCR right after download (skip completely when user disables mask or uses manual without check tag)
            require_check = bool(cur_job.get("require_ocr_check", False))
            eff_mask_mode = str(
                cur_job.get("mask_mode")
                or cfg.get("mask_mode")
                or ("auto_ocr" if cfg.get("auto_detect_sub_box", True) else "manual")
            ).lower()
            skip_all_mask = (not bool(cfg.get("mask_old_sub", True))) or (str(cfg.get("subtitle_cover_mode", "blur_band")) == "none")
            should_scan_ocr = (not skip_all_mask) and ((eff_mask_mode != "manual" and bool(cfg.get("auto_detect_sub_box", True))) or require_check)

            if should_scan_ocr:
                job_store.update_job(
                    job_id,
                    {"step": "ocr_scanning", "progress": 24, "message": "Đang quét AI OCR sớm để hiện khung che..."},
                    work_root=work_root,
                )
                detected_band: Dict[str, Any] = {}
                try:
                    from .subtitle_detector import detect_subtitle_band
                    detected_band = detect_subtitle_band(
                        source_video,
                        work_dir,
                        duration_sec=dur_sec,
                        ocr_engine=str(cfg.get("ocr_engine") or "auto"),
                        ffmpeg_exe=reup_pipeline.get_ffmpeg_exe(),
                        segments=None,
                        tracking_mode=str(cfg.get("ocr_tracking_mode") or "static_sub_only"),
                        ignore_watermarks=bool(cfg.get("mask_ignore_watermarks", True)),
                        max_sub_height_percent=float(cfg.get("mask_max_height_percent", 0.09)),
                        src_w=int(cur_job.get("source_width") or 0),
                        src_h=int(cur_job.get("source_height") or 0),
                    )
                except Exception as det_exc:
                    job_store.append_log(job_id, f"⚠️ AI OCR lỗi nhẹ ({det_exc})", work_root=work_root)
                    detected_band = {}

                ocr_samples = list(detected_band.get("ocr_sample_frames") or [])
                best_preview = _sync_preview_with_ocr_sample(work_dir, ocr_samples, preview_path)
                ocr_updates: Dict[str, Any] = {
                    "progress": 28,
                    "detected_subtitle_band": detected_band,
                    "ocr_sample_frames": ocr_samples,
                    "preview_frame": best_preview,
                    "preview_is_rendered": False,
                    "settings_snapshot": cfg,
                }
                if eff_mask_mode != "manual":
                    if detected_band.get("detected") and detected_band.get("mask_y_percent") is not None:
                        cfg["mask_y_percent"] = float(detected_band["mask_y_percent"])
                        cfg["mask_height_percent"] = float(detected_band["mask_height_percent"])
                        tracks_cnt = len(detected_band.get("dynamic_mask_tracks") or [])
                        boxes_cnt = max(1, len(detected_band.get("mask_boxes") or []))
                        job_store.append_log(
                            job_id,
                            f"🎯 [OCR Sớm] {detected_band.get('source')}: {tracks_cnt} đoạn sub động ({boxes_cnt} vùng tổng) • Y={int(cfg['mask_y_percent']*100)}% • {len(ocr_samples)} ảnh mẫu • bỏ qua {detected_band.get('ignored_watermarks_count', 0)} logo góc",
                            work_root=work_root,
                        )
                        ocr_updates["mask_boxes"] = _maybe_attach_patch_sources(
                            source_video, cfg,
                            int(cur_job.get("source_width") or 0), int(cur_job.get("source_height") or 0),
                            dur_sec, list(detected_band.get("mask_boxes") or []),
                        )
                        ocr_updates["dynamic_mask_tracks"] = _maybe_attach_patch_sources(
                            source_video, cfg,
                            int(cur_job.get("source_width") or 0), int(cur_job.get("source_height") or 0),
                            dur_sec, list(detected_band.get("dynamic_mask_tracks") or []),
                            avoid_boxes=ocr_updates["mask_boxes"],
                        )
                        ocr_updates["settings_snapshot"] = cfg
                    else:
                        job_store.append_log(
                            job_id,
                            f"ℹ️ [OCR Sớm] Không thấy sub Trung cố định ({detected_band.get('source', 'none')}) — giữ khung sạch.",
                            work_root=work_root,
                        )
                        ocr_updates["mask_boxes"] = list(detected_band.get("mask_boxes") or [])
                        ocr_updates["dynamic_mask_tracks"] = list(detected_band.get("dynamic_mask_tracks") or [])
                        ocr_updates["settings_snapshot"] = cfg
                cur_job = job_store.update_job(job_id, ocr_updates, work_root=work_root) or cur_job

            # Re-read live job state so tagging `Check OCR` while downloading still pauses cleanly!
            cur_job = job_store.get_job(job_id, work_root=work_root) or cur_job
            if str(cur_job.get("status") or "").lower() == "cancelled":
                return cur_job

            if bool(cur_job.get("require_ocr_check", False)) and not bool(cur_job.get("ocr_reviewed", False)):
                pause_msg = "⏸️ Chờ duyệt khung che OCR trước khi Dịch thoại & Render."
                job_store.append_log(
                    job_id,
                    "⏸️ [Điểm dừng Check OCR] Đã tải & quét khung OCR sớm. Hãy kiểm tra khung che trên Preview (hoặc chuyển Thủ công / Không che) rồi bấm ✅ Duyệt khung & Chạy tiếp.",
                    message=pause_msg,
                    progress=28,
                    work_root=work_root,
                )
                paused_job = job_store.update_job(
                    job_id,
                    {
                        "status": "waiting_ocr_review",
                        "step": "waiting_ocr_review",
                        "progress": 28,
                        "message": pause_msg,
                    },
                    work_root=work_root,
                )
                _sync_creator_job_state(
                    paused_job or cur_job,
                    job_stage="waiting_ocr_review",
                    source_local_path=source_video,
                    progress_percent=28,
                    progress_message=pause_msg,
                    creator_store=creator_store,
                )
                return paused_job or cur_job

        # Phase 1B: Reload fresh job/settings & extract/translate script via Gemini
        cur_job = job_store.get_job(job_id, work_root=work_root) or cur_job
        if str(cur_job.get("status") or "").lower() == "cancelled":
            return cur_job
        cfg = reup_settings.merge_with_defaults({**prof_cfg, **(cur_job.get("settings_snapshot") or {})})
        if dur_sec <= 0.0 and source_video:
            try:
                vinfo2 = reup_pipeline.probe_video_info(source_video)
                dur_sec = float(vinfo2.get("duration") or 0.0)
            except Exception:
                dur_sec = 0.0

        job_store.update_job(
            job_id,
            {
                "status": "preparing",
                "step": "transcribing",
                "progress": 32,
                "message": "Gemini AI đang bóc thoại & dịch theo Tone đã chọn...",
            },
            work_root=work_root,
        )
        _sync_creator_job_state(
            cur_job,
            job_stage="processing",
            source_local_path=source_video,
            progress_percent=32,
            progress_message="Gemini AI đang bóc thoại & dịch...",
            creator_store=creator_store,
        )

        script_data = reup_pipeline.extract_and_translate_segments(
            source_video,
            work_dir,
            translation_mode=str(cfg.get("translation_mode") or "review_phim"),
            custom_prompt=str(cur_job.get("custom_prompt") or cfg.get("custom_prompt_default") or ""),
            duration_sec=dur_sec,
            progress_cb=lambda pct, smsg: job_store.append_log(job_id, smsg, message=smsg, progress=pct, work_root=work_root),
            log_cb=lambda m: job_store.append_log(job_id, m, work_root=work_root),
            multi_voice_enabled=bool(cfg.get("multi_voice_enabled", False)),
            align_to_audio_onsets=bool(cfg.get("align_to_audio_onsets", True)),
            profile_slug=str(cur_job.get("profile_slug") or ""),
            exclude_job_id=str(job_id or ""),
        )

        segs = []
        for idx, s in enumerate(script_data.get("segments") or [], 1):
            seg_entry = {
                "id": idx,
                "start_ms": int(s.get("start_ms") or 0),
                "end_ms": int(s.get("end_ms") or 0),
                "original_text": str(s.get("original_text") or ""),
                "vi_text": str(s.get("vi_text") or "").strip(),
            }
            if str(s.get("speaker") or "").strip():
                seg_entry["speaker"] = str(s["speaker"]).strip()
            if str(s.get("voice_role") or "").strip():
                seg_entry["voice_role"] = str(s["voice_role"]).strip()
            if str(s.get("voice") or "").strip():
                seg_entry["voice"] = str(s["voice"]).strip()
            segs.append(seg_entry)
        job_store.append_log(job_id, f"✍️ [AI Script OK] Bóc được {len(segs)} câu thoại.", work_root=work_root)

        cur_job = job_store.get_job(job_id, work_root=work_root) or cur_job
        eff_mask_mode = str(
            cur_job.get("mask_mode")
            or cfg.get("mask_mode")
            or ("auto_ocr" if cfg.get("auto_detect_sub_box", True) else "manual")
        ).lower()
        pre_det = cur_job.get("detected_subtitle_band")
        ocr_already_ran = isinstance(pre_det, dict) and ("detected" in pre_det)
        ocr_samples_existing = list(cur_job.get("ocr_sample_frames") or [])
        mask_boxes_out = list(cur_job.get("mask_boxes") or [])
        dyn_tracks_out = list(cur_job.get("dynamic_mask_tracks") or [])
        detected_band_out: Dict[str, Any] = dict(pre_det) if isinstance(pre_det, dict) else {}

        if (
            not ocr_already_ran
            and not bool(cur_job.get("ocr_reviewed", False))
            and cfg.get("mask_old_sub", True)
            and eff_mask_mode != "manual"
            and cfg.get("auto_detect_sub_box", True)
            and str(cfg.get("subtitle_cover_mode", "blur_band")) != "none"
        ):
            try:
                from .subtitle_detector import detect_subtitle_band
                detected_band_out = detect_subtitle_band(
                    source_video,
                    work_dir,
                    duration_sec=dur_sec,
                    ocr_engine=str(cfg.get("ocr_engine") or "auto"),
                    ffmpeg_exe=reup_pipeline.get_ffmpeg_exe(),
                    segments=segs,
                    tracking_mode=str(cfg.get("ocr_tracking_mode") or "static_sub_only"),
                    ignore_watermarks=bool(cfg.get("mask_ignore_watermarks", True)),
                    max_sub_height_percent=float(cfg.get("mask_max_height_percent", 0.09)),
                    src_w=int(cur_job.get("source_width") or 0),
                    src_h=int(cur_job.get("source_height") or 0),
                )
                ocr_samples_existing = list(detected_band_out.get("ocr_sample_frames") or ocr_samples_existing)
                mask_boxes_out = list(detected_band_out.get("mask_boxes") or [])
                dyn_tracks_out = list(detected_band_out.get("dynamic_mask_tracks") or [])
                if detected_band_out.get("detected") and detected_band_out.get("mask_y_percent") is not None:
                    cfg["mask_y_percent"] = float(detected_band_out["mask_y_percent"])
                    cfg["mask_height_percent"] = float(detected_band_out["mask_height_percent"])
                    job_store.append_log(
                        job_id,
                        f"🎯 AI OCR ({detected_band_out.get('source')}): {len(dyn_tracks_out)} đoạn sub động ({max(1, len(mask_boxes_out))} vùng tổng) • Y={int(cfg['mask_y_percent']*100)}% • bỏ qua {detected_band_out.get('ignored_watermarks_count', 0)} logo góc",
                        work_root=work_root,
                    )
            except Exception as det_exc:
                job_store.append_log(job_id, f"⚠️ AI OCR lỗi nhẹ ({det_exc})", work_root=work_root)
        elif (
            ocr_already_ran
            and not bool(cur_job.get("ocr_reviewed", False))
            and bool(detected_band_out.get("detected"))
            and not bool(detected_band_out.get("tracked_with_segments"))
            and len(segs) >= 2
            and cfg.get("mask_old_sub", True)
            and eff_mask_mode != "manual"
            and cfg.get("auto_detect_sub_box", True)
            and str(cfg.get("ocr_tracking_mode") or "static_sub_only").lower() == "dynamic_sub_only"
            and str(cfg.get("subtitle_cover_mode", "blur_band")) != "none"
        ):
            try:
                from .subtitle_detector import retrack_dynamic_subtitles_with_segments
                refined_band = retrack_dynamic_subtitles_with_segments(
                    source_video,
                    work_dir,
                    detected_band_out,
                    duration_sec=dur_sec,
                    segments=segs,
                    ffmpeg_exe=reup_pipeline.get_ffmpeg_exe(),
                    max_sub_height_percent=float(cfg.get("mask_max_height_percent", 0.09)),
                    src_w=int(cur_job.get("source_width") or 0),
                    src_h=int(cur_job.get("source_height") or 0),
                )
                if refined_band and refined_band.get("dynamic_mask_tracks"):
                    detected_band_out = refined_band
                    mask_boxes_out = _maybe_attach_patch_sources(
                        source_video, cfg,
                        int(cur_job.get("source_width") or 0), int(cur_job.get("source_height") or 0),
                        dur_sec, list(refined_band.get("mask_boxes") or mask_boxes_out),
                    )
                    dyn_tracks_out = _maybe_attach_patch_sources(
                        source_video, cfg,
                        int(cur_job.get("source_width") or 0), int(cur_job.get("source_height") or 0),
                        dur_sec, list(refined_band.get("dynamic_mask_tracks") or []),
                        avoid_boxes=mask_boxes_out,
                    )
                    if refined_band.get("ocr_sample_frames"):
                        ocr_samples_existing = list(refined_band["ocr_sample_frames"])
                    if refined_band.get("mask_y_percent") is not None:
                        cfg["mask_y_percent"] = float(refined_band["mask_y_percent"])
                        cfg["mask_height_percent"] = float(refined_band["mask_height_percent"])
                    job_store.append_log(
                        job_id,
                        f"🎯 [OCR Pha 2] Đã căn khớp {len(dyn_tracks_out)} khung che 1:1 theo {len(segs)} câu thoại (bám sát chữ & bỏ khoảng lặng).",
                        work_root=work_root,
                    )
                elif refined_band and refined_band.get("detected") is False and refined_band.get("source") == "note_only_skipped":
                    detected_band_out = refined_band
                    mask_boxes_out = []
                    dyn_tracks_out = []
                    if refined_band.get("ocr_sample_frames"):
                        ocr_samples_existing = list(refined_band["ocr_sample_frames"])
                    job_store.append_log(
                        job_id,
                        "ℹ️ [OCR Pha 2] Chỉ phát hiện note/chữ rời rạc -> tự bỏ khung che để giữ khung hình sạch (sub đặt giữa-dưới).",
                        work_root=work_root,
                    )
            except Exception as ret_exc:
                job_store.append_log(job_id, f"⚠️ [OCR Pha 2] Giữ khung OCR sớm ({ret_exc})", work_root=work_root)

        caption_txt = str(script_data.get("video_caption") or "").strip()
        hashtags_txt = str(script_data.get("hashtags") or "").strip()
        updated = job_store.update_job(
            job_id,
            {
                "status": "ready_for_edit",
                "step": "ready_for_edit",
                "progress": 50,
                "message": f"Đã bóc thoại {len(segs)} câu. Sẵn sàng biên tập hoặc render.",
                "title": str(script_data.get("video_title") or cur_job.get("title") or job_id),
                "original_audio_wav": str(script_data.get("original_audio_wav") or ""),
                "segments": segs,
                "caption": caption_txt,
                "hashtags": hashtags_txt,
                "story_context": str(script_data.get("story_context") or "").strip(),
                "bgm_mood": script_data.get("bgm_mood") or [],
                "bgm_reason": str(script_data.get("bgm_reason") or "").strip(),
                "mask_mode": eff_mask_mode,
                "detected_subtitle_band": detected_band_out,
                "mask_boxes": mask_boxes_out,
                "dynamic_mask_tracks": dyn_tracks_out,
                "ocr_sample_frames": ocr_samples_existing,
                "settings_snapshot": cfg,
                "error": "",
            },
            work_root=work_root,
        )
        return updated or {}
    except Exception as exc:
        job_store.append_log(job_id, f"❌ [Prepare Lỗi] {exc}", message=f"Lỗi chuẩn bị: {exc}", work_root=work_root)
        failed_job = job_store.update_job(
            job_id,
            {"status": "failed", "step": "prepare_failed", "error": str(exc), "message": f"Lỗi chuẩn bị: {exc}"},
            work_root=work_root,
        )
        _sync_creator_job_state(
            failed_job or job,
            status="failed",
            error_message=str(exc),
            creator_store=creator_store,
        )
        raise


def _seed_legacy_tts_manifest_if_needed(job: Optional[Dict[str, Any]]) -> None:
    """Seed `tts_cache_manifest.json` for completed legacy jobs rendered before per-segment TTS caching existed."""
    if not isinstance(job, dict):
        return
    work_dir = str(job.get("work_dir") or "").strip()
    if not work_dir:
        return
    tts_dir = os.path.join(work_dir, "tts_segments")
    manifest_path = os.path.join(tts_dir, "tts_cache_manifest.json")
    if not os.path.isdir(tts_dir) or os.path.exists(manifest_path):
        return
    mixed_wav = os.path.join(work_dir, "mixed_reup.wav")
    if not (job.get("output_filename") or os.path.isfile(mixed_wav)):
        return
    snap = job.get("settings_snapshot")
    if not isinstance(snap, dict) or not str(snap.get("voice") or "").strip():
        return

    try:
        import reup_pipeline
        import reup_tts_localizer
    except Exception:
        return

    old_voice = str(snap.get("voice") or "").strip()
    old_rate = str(snap.get("rate") or "+15%")
    old_mode = str(snap.get("translation_mode") or "genz_viet")
    old_mv = bool(snap.get("multi_voice_enabled", False))
    old_vrm = snap.get("voice_role_map") if isinstance(snap.get("voice_role_map"), dict) else None

    segs = list(job.get("segments") or [])
    if snap.get("enable_voice_cta") and snap.get("voice_cta_text"):
        last_end = max((int(s.get("end_ms") or 0) for s in segs), default=0)
        segs.append({
            "start_ms": last_end + 300,
            "end_ms": last_end + 4000,
            "vi_text": str(snap["voice_cta_text"]).strip(),
            "original_text": "[CTA]",
        })

    seeded: Dict[str, Dict[str, Any]] = {}
    for idx, seg in enumerate(segs, 1):
        mp3_out = os.path.join(tts_dir, f"seg_{idx:03d}.mp3")
        if not (os.path.isfile(mp3_out) and os.path.getsize(mp3_out) >= 200):
            continue
        raw_text = (seg.get("vi_text") or "").strip()
        text = reup_tts_localizer.localize_text_for_reup_tts(raw_text, translation_mode=old_mode)
        if not text:
            continue
        seg_voice = reup_pipeline.resolve_segment_voice(
            seg,
            default_voice=old_voice,
            multi_voice_enabled=old_mv,
            voice_role_map=old_vrm,
        )
        spoken_text = reup_tts_localizer.prepare_text_for_tts_engine(
            text,
            voice=seg_voice,
            translation_mode=old_mode,
        )
        seeded[f"seg_{idx:03d}"] = {
            "hash": reup_pipeline.compute_tts_segment_cache_key(spoken_text, seg_voice, old_rate),
            "voice": seg_voice,
            "rate": old_rate,
        }
    if seeded:
        reup_pipeline._save_tts_cache_manifest(manifest_path, seeded)


def run_render_stage(
    job_id: str,
    *,
    override_settings: Optional[Dict[str, Any]] = None,
    work_root: Optional[str] = None,
    creator_store: Optional[Any] = None,
) -> Dict[str, Any]:
    """Stage 2: Synthesize TTS from edited segments, mix 3-channel audio + BGM + memes, and render MP4."""
    import reup_pipeline
    import reup_settings

    job = job_store.get_job(job_id, work_root=work_root)
    if not job:
        raise RuntimeError(f"Reup job not found: {job_id}")

    _seed_legacy_tts_manifest_if_needed(job)

    source_video = job.get("source_video") or reup_pipeline._find_valid_cached_source(job["work_dir"])
    if not source_video or not os.path.exists(source_video):
        raise RuntimeError("Không tìm thấy video nguồn để render.")

    prof_cfg = reup_settings.load_profile_reup_settings(str(job.get("profile_slug") or "default"))
    cfg = reup_settings.merge_with_defaults({
        **prof_cfg,
        **(job.get("settings_snapshot") or {}),
        **(override_settings or {}),
    })
    if job.get("meme_inserts"):
        cfg["enable_meme_inserts"] = True
        cfg["meme_mode"] = "manual"
        cfg["manual_memes"] = list(job["meme_inserts"])

    work_dir = job["work_dir"]
    orig_dur_sec = float(job.get("duration_sec") or 0.0)
    raw_segments_in = list(job.get("segments") or [])
    if cfg.get("enable_voice_cta") and cfg.get("voice_cta_text"):
        last_end = max((int(s.get("end_ms") or 0) for s in raw_segments_in), default=0)
        raw_segments_in.append({
            "start_ms": last_end + 300,
            "end_ms": last_end + 4000,
            "vi_text": str(cfg["voice_cta_text"]).strip(),
            "original_text": "[CTA]",
        })

    eff_anti_reup = bool(cfg.get("anti_reup", True))
    eff_speed = max(0.85, min(float(cfg.get("video_speed", 1.04) if eff_anti_reup else (cfg.get("video_speed") or 1.0)), 1.25))
    segments_in, _, dur_sec, eff_orig_audio = reup_pipeline.scale_timeline_for_video_speed(
        raw_segments_in,
        [],
        duration_sec=orig_dur_sec,
        original_audio_wav=str(job.get("original_audio_wav") or ""),
        work_dir=work_dir,
        video_speed=eff_speed,
        original_volume=float(cfg["original_volume"]),
    )

    try:
        job_store.update_job(
            job_id,
            {
                "status": "rendering",
                "step": "tts",
                "progress": 60,
                "message": f"Đang lồng tiếng ({cfg['voice']}) cho {len(segments_in)} câu...",
                "settings_snapshot": cfg,
            },
            work_root=work_root,
        )
        def _on_tts_sentence(done_cnt: int, total: int, seg_idx: int, text: str, elapsed: float) -> None:
            preview = (text[:48] + "…") if len(text) > 48 else text
            pct = 60 + int((done_cnt / max(1, total)) * 13)
            msg = f'🎙️ [TTS {done_cnt}/{total}] Xong câu #{seg_idx} ({elapsed:.1f}s): "{preview}"'
            job_store.append_log(job_id, msg, message=msg, progress=pct, work_root=work_root)

        enriched_segs = reup_pipeline.synthesize_reup_tts(
            segments_in,
            work_dir,
            voice=str(cfg["voice"]),
            rate=str(cfg["rate"]),
            auto_fit_speed=bool(cfg.get("auto_fit_speed", True)),
            max_fit_speed=float(cfg.get("max_fit_speed", 1.6)),
            on_segment_done=_on_tts_sentence,
            on_log=lambda m: job_store.append_log(job_id, m, work_root=work_root),
            translation_mode=str(cfg.get("translation_mode") or "genz_viet"),
            multi_voice_enabled=bool(cfg.get("multi_voice_enabled", False)),
            voice_role_map=cfg.get("voice_role_map") if isinstance(cfg.get("voice_role_map"), dict) else None,
            video_duration_ms=int(float(dur_sec or 0.0) * 1000),
        )
        if not enriched_segs:
            raise RuntimeError("Không có câu thoại hợp lệ để tạo TTS.")

        meme_inserts = reup_pipeline.resolve_reup_memes(cfg, enriched_segs, dur_sec)

        bgm_sel: Optional[Dict[str, Any]] = None
        bgm_file_override: Optional[str] = None
        bgm_choice_val = str(cfg.get("bgm_choice") or "auto_ai")
        if bgm_choice_val.strip().lower() != "none" and float(cfg.get("bgm_volume") or 0.0) > 0:
            excl_bgms = [str(x).strip() for x in (job.get("exclude_bgm_filenames") or []) if str(x).strip()]
            excl_low = {x.lower() for x in excl_bgms}
            prev_bgm = job.get("selected_bgm") if isinstance(job.get("selected_bgm"), dict) else None
            prev_bgm_path = str(prev_bgm.get("path") or "").strip() if prev_bgm else ""
            prev_bgm_fn = str((prev_bgm or {}).get("filename") or os.path.basename(prev_bgm_path)).strip()
            if (
                bgm_choice_val.strip().lower() == "auto_ai"
                and prev_bgm_path
                and os.path.isfile(prev_bgm_path)
                and prev_bgm_fn.lower() not in excl_low
            ):
                bgm_sel = dict(prev_bgm)
                bgm_file_override = prev_bgm_path
                job_store.append_log(
                    job_id,
                    f"🎵 [AI BGM] Dùng lại nhạc nền đã chọn: {bgm_sel.get('display_name') or bgm_sel.get('filename') or os.path.basename(prev_bgm_path)}",
                    work_root=work_root,
                )
            else:
                try:
                    import bgm_drive_sync
                    recent_bgm_files: List[str] = list(excl_bgms)
                    cur_prof = str(job.get("profile_slug") or "default").strip()
                    try:
                        for oj in job_store.list_jobs(work_root=work_root):
                            if oj.get("job_id") == job_id or str(oj.get("profile_slug") or "") != cur_prof:
                                continue
                            sb = oj.get("selected_bgm")
                            if isinstance(sb, dict) and sb.get("filename"):
                                fn_s = str(sb["filename"]).strip()
                                if fn_s and fn_s not in recent_bgm_files:
                                    recent_bgm_files.append(fn_s)
                    except Exception:
                        recent_bgm_files = list(excl_bgms)
                    bgm_sel = bgm_drive_sync.select_bgm_for_script(
                        bgm_choice=bgm_choice_val,
                        title=str(job.get("title") or ""),
                        caption=str(job.get("caption") or ""),
                        story_context=str(job.get("story_context") or ""),
                        segments=enriched_segs,
                        translation_mode=str(cfg.get("translation_mode") or "genz_viet"),
                        profile_slug=cur_prof,
                        script_bgm_mood=job.get("bgm_mood"),
                        script_bgm_reason=str(job.get("bgm_reason") or ""),
                        recent_filenames=recent_bgm_files[:8],
                    )
                    if bgm_sel and bgm_sel.get("path"):
                        bgm_file_override = bgm_sel["path"]
                        cat_lbl = bgm_drive_sync.BGM_CATEGORY_LABELS.get(bgm_sel.get("category") or "", bgm_sel.get("category") or "bgm")
                        job_store.append_log(
                            job_id,
                            f"🎵 [AI BGM] Mood={bgm_sel.get('mood_tags')} ({bgm_sel.get('reason')}) → Chọn: [{cat_lbl}] {bgm_sel.get('display_name')}",
                            work_root=work_root,
                        )
                except Exception as bgm_exc:
                    job_store.append_log(job_id, f"⚠️ [AI BGM] Lỗi chọn nhạc ({bgm_exc}), dùng fallback.", work_root=work_root)

        job_store.update_job(
            job_id,
            {
                "step": "audio_mix",
                "progress": 75,
                "message": "Đang trộn âm thanh 3 kênh + BGM + Meme...",
                "selected_bgm": bgm_sel,
            },
            work_root=work_root,
        )
        mixed_wav = os.path.join(work_dir, "mixed_reup.wav")
        reup_pipeline.mix_reup_audio(
            enriched_segs,
            eff_orig_audio,
            mixed_wav,
            video_duration_ms=int(dur_sec * 1000),
            original_volume=float(cfg["original_volume"]),
            tts_volume=float(cfg["tts_volume"]),
            bgm_volume=float(cfg["bgm_volume"]),
            ducking_db=float(cfg["ducking_db"]),
            bgm_choice=bgm_choice_val,
            meme_inserts=meme_inserts,
            meme_volume=float(cfg["meme_volume"]),
            bgm_file_override=bgm_file_override,
        )

        frame_mode = str(cfg["frame_mode"])
        job = job_store.get_job(job_id, work_root=work_root)
        if not job or job.get("status") == "cancelled":
            return job or {}

        job_store.update_job(
            job_id,
            {"step": "render", "progress": 88, "message": "FFmpeg đang che sub cũ, ghép meme & render MP4..."},
            work_root=work_root,
        )

        eff_mask_mode = str(job.get("mask_mode") or cfg.get("mask_mode") or ("auto_ocr" if cfg.get("auto_detect_sub_box", True) else "manual")).lower()
        render_boxes: list[Dict[str, Any]] = []
        layout_boxes: list[Dict[str, Any]] = []
        if eff_mask_mode == "manual":
            manual_boxes = [b for b in (job.get("manual_mask_boxes") or []) if isinstance(b, dict)]
            prof_boxes = [b for b in (cfg.get("manual_mask_boxes") or []) if isinstance(b, dict)]
            if manual_boxes:
                render_boxes = manual_boxes
            elif prof_boxes:
                render_boxes = prof_boxes
            else:
                render_boxes = [{
                    "x_percent": float(cfg.get("mask_x_percent", 0.04)),
                    "y_percent": float(cfg.get("mask_y_percent", 0.72)),
                    "width_percent": float(cfg.get("mask_width_percent", 0.92)),
                    "height_percent": float(cfg.get("mask_height_percent", 0.14)),
                    "region": "manual",
                }]
            layout_boxes = render_boxes
        else:
            dyn_tracks = [b for b in (job.get("dynamic_mask_tracks") or []) if isinstance(b, dict)]
            summary_boxes = [b for b in (job.get("mask_boxes") or []) if isinstance(b, dict)]
            render_boxes = dyn_tracks or summary_boxes
            layout_boxes = summary_boxes or dyn_tracks
            already_checked_clean = (
                isinstance(job.get("detected_subtitle_band"), dict)
                and job["detected_subtitle_band"].get("detected") is False
                and str(job["detected_subtitle_band"].get("source") or "") in ("no_chinese_sub_detected", "gemini_vision_ocr", "easyocr_none_found", "note_only_skipped", "mid_note_only_skipped")
            )
            if not render_boxes and not already_checked_clean and cfg.get("mask_old_sub", True) and cfg.get("auto_detect_sub_box", True) and str(cfg.get("subtitle_cover_mode", "blur_band")) != "none":
                try:
                    from .subtitle_detector import detect_subtitle_band
                    det_r = detect_subtitle_band(
                        source_video,
                        work_dir,
                        duration_sec=orig_dur_sec,
                        ocr_engine=str(cfg.get("ocr_engine") or "auto"),
                        ffmpeg_exe=reup_pipeline.get_ffmpeg_exe(),
                        segments=enriched_segs,
                        tracking_mode=str(cfg.get("ocr_tracking_mode") or "static_sub_only"),
                        ignore_watermarks=bool(cfg.get("mask_ignore_watermarks", True)),
                        max_sub_height_percent=float(cfg.get("mask_max_height_percent", 0.09)),
                        src_w=int(job.get("source_width") or 0),
                        src_h=int(job.get("source_height") or 0),
                    )
                    if det_r.get("detected"):
                        dyn_tracks = list(det_r.get("dynamic_mask_tracks") or [])
                        summary_boxes = list(det_r.get("mask_boxes") or [])
                        render_boxes = dyn_tracks or summary_boxes
                        layout_boxes = summary_boxes or dyn_tracks
                        if det_r.get("mask_y_percent") is not None:
                            cfg["mask_y_percent"] = float(det_r["mask_y_percent"])
                            cfg["mask_height_percent"] = float(det_r["mask_height_percent"])
                        job_store.update_job(
                            job_id,
                            {
                                "detected_subtitle_band": det_r,
                                "mask_boxes": summary_boxes,
                                "dynamic_mask_tracks": dyn_tracks,
                            },
                            work_root=work_root,
                        )
                        job_store.append_log(
                            job_id,
                            f"🎯 [AI OCR Re-scan] Nguồn={det_r.get('source')} | {len(dyn_tracks)} đoạn che ổn định (bỏ qua {det_r.get('ignored_watermarks_count', 0)} logo góc)",
                            work_root=work_root,
                        )
                    else:
                        job_store.update_job(
                            job_id,
                            {
                                "detected_subtitle_band": det_r,
                                "mask_boxes": [],
                                "dynamic_mask_tracks": [],
                            },
                            work_root=work_root,
                        )
                except Exception:
                    pass

        src_w = int(job.get("source_width") or 0)
        src_h = int(job.get("source_height") or 0)
        if src_w <= 0 or src_h <= 0:
            try:
                vi = reup_pipeline.probe_video_info(source_video) or {}
                src_w = int(vi.get("width") or 1080)
                src_h = int(vi.get("height") or 1920)
            except Exception:
                src_w, src_h = 1080, 1920
        out_w = 1080
        out_h = 1350 if frame_mode == "ratio_4x5" else 1920
        anti_reup_flag = bool(cfg.get("anti_reup", True))
        zoom_val = max(100, min(int(cfg.get("zoom_percent") or (104 if anti_reup_flag else 100)), 125))
        crop_ratio = 1.0 / (zoom_val / 100.0) if (anti_reup_flag or zoom_val > 100) else 1.0
        eff_sub_pos_mode = str(job.get("subtitle_position_mode") or cfg.get("subtitle_position_mode") or "auto_by_aspect")
        eff_sub_y = float(job.get("subtitle_y_percent") if job.get("subtitle_y_percent") is not None else cfg.get("subtitle_y_percent", 0.76))
        eff_sub_fs = int(job.get("subtitle_font_size") if job.get("subtitle_font_size") is not None else cfg.get("subtitle_font_size", 44))
        sub_layout = reup_pipeline.compute_effective_subtitle_layout(
            src_w,
            src_h,
            out_w,
            out_h,
            frame_mode=frame_mode,
            crop_ratio=crop_ratio,
            subtitle_position_mode=eff_sub_pos_mode,
            subtitle_y_percent=eff_sub_y,
            mask_boxes=layout_boxes,
            mask_y_percent=float(cfg.get("mask_y_percent", 0.76)),
            mask_height_percent=float(cfg.get("mask_height_percent", 0.08)),
            mask_x_percent=float(cfg.get("mask_x_percent", 0.04)),
            mask_width_percent=float(cfg.get("mask_width_percent", 0.92)),
            mirror_video=bool(cfg.get("mirror_video", False)),
            subtitle_font_size=eff_sub_fs,
        )
        if (
            bool(cfg.get("mask_old_sub", True))
            and eff_mask_mode != "manual"
            and str(cfg.get("subtitle_cover_mode", "blur_band")) != "none"
            and bool(cfg.get("qa_verify_ocr_before_render", True))
        ):
            try:
                from .subtitle_detector import qa_verify_and_refine_subtitle_mask
                job_store.append_log(job_id, "🔍 [AI QA] Tự kiểm tra lại khung che & sub Việt trước khi render...", work_root=work_root)
                qa_res = qa_verify_and_refine_subtitle_mask(
                    source_video,
                    work_dir,
                    duration_sec=dur_sec,
                    src_w=src_w,
                    src_h=src_h,
                    out_w=out_w,
                    out_h=out_h,
                    frame_mode=frame_mode,
                    crop_ratio=crop_ratio,
                    mirror_video=bool(cfg.get("mirror_video", False)),
                    subtitle_position_mode=eff_sub_pos_mode,
                    subtitle_y_percent=eff_sub_y,
                    subtitle_font_size=eff_sub_fs,
                    mask_boxes=layout_boxes,
                    dynamic_tracks=[b for b in render_boxes if "start_sec" in b] if render_boxes else None,
                    mask_frost_opacity=float(cfg.get("mask_frost_opacity", 0.22)),
                    max_sub_height_percent=float(cfg.get("mask_max_height_percent", 0.09)),
                    ignore_watermarks=bool(cfg.get("mask_ignore_watermarks", True)),
                    segments=enriched_segs,
                    use_gemini=(str(cfg.get("ocr_engine") or "auto").lower() != "easyocr"),
                    use_easyocr=True,
                    log_cb=lambda m: job_store.append_log(job_id, m, work_root=work_root),
                )
                if qa_res.get("healed") and qa_res.get("clear_all_masks"):
                    render_boxes = []
                    layout_boxes = []
                elif qa_res.get("healed") and (qa_res.get("mask_boxes") or qa_res.get("dynamic_mask_tracks")):
                    healed_boxes = list(qa_res.get("mask_boxes") or layout_boxes or [])
                    if qa_res.get("clear_dynamic_tracks"):
                        healed_tracks = []
                    elif qa_res.get("dynamic_mask_tracks"):
                        healed_tracks = list(qa_res["dynamic_mask_tracks"])
                    else:
                        healed_tracks = [b for b in render_boxes if "start_sec" in b]
                    render_boxes = healed_tracks or healed_boxes
                    layout_boxes = healed_boxes or healed_tracks
                    if qa_res.get("mask_y_percent") is not None:
                        cfg["mask_y_percent"] = float(qa_res["mask_y_percent"])
                        cfg["mask_height_percent"] = float(qa_res["mask_height_percent"])
                        cfg["mask_x_percent"] = float(qa_res["mask_x_percent"] or cfg.get("mask_x_percent", 0.04))
                        cfg["mask_width_percent"] = float(qa_res["mask_width_percent"] or cfg.get("mask_width_percent", 0.92))
                    sub_layout = reup_pipeline.compute_effective_subtitle_layout(
                        src_w,
                        src_h,
                        out_w,
                        out_h,
                        frame_mode=frame_mode,
                        crop_ratio=crop_ratio,
                        subtitle_position_mode=eff_sub_pos_mode,
                        subtitle_y_percent=eff_sub_y,
                        mask_boxes=layout_boxes,
                        mask_y_percent=float(cfg.get("mask_y_percent", 0.76)),
                        mask_height_percent=float(cfg.get("mask_height_percent", 0.08)),
                        mask_x_percent=float(cfg.get("mask_x_percent", 0.04)),
                        mask_width_percent=float(cfg.get("mask_width_percent", 0.92)),
                        mirror_video=bool(cfg.get("mirror_video", False)),
                        subtitle_font_size=eff_sub_fs,
                    )
                else:
                    job_store.append_log(job_id, f"✅ [AI QA] Đạt chuẩn ({qa_res.get('qa_reason', 'ok')})", work_root=work_root)
            except Exception as qa_exc:
                job_store.append_log(job_id, f"⚠️ [AI QA] Bỏ qua bước kiểm tra phụ ({qa_exc})", work_root=work_root)

        render_boxes = _maybe_attach_patch_sources(
            source_video, cfg, src_w, src_h, dur_sec, render_boxes, avoid_boxes=layout_boxes or render_boxes
        )
        _, scaled_render_boxes, _, _ = reup_pipeline.scale_timeline_for_video_speed([], render_boxes, video_speed=eff_speed)
        scaled_dyn_tracks = [b for b in scaled_render_boxes if "start_sec" in b and "end_sec" in b]
        ass_path = os.path.join(work_dir, "reup_subs.ass")
        reup_pipeline.write_reup_ass_subtitles(
            enriched_segs,
            ass_path,
            video_title=str(job.get("title") or ""),
            subtitles_enabled=bool(cfg.get("subtitles_enabled", True)),
            subtitle_y_percent=float(sub_layout["subtitle_y_percent"]),
            subtitle_font_size=eff_sub_fs,
            subtitle_color=str(cfg.get("subtitle_color", "#FFFFFF")),
            subtitle_outline_color=str(cfg.get("subtitle_outline_color", "#000000")),
            play_res_y=out_h,
            margin_l=int(sub_layout["margin_l"]),
            margin_r=int(sub_layout["margin_r"]),
            subtitle_display_mode=str(cfg.get("subtitle_display_mode") or "progressive_1line"),
            subtitle_max_chars_per_line=int(cfg.get("subtitle_max_chars_per_line") or 30),
            video_title_mode=str(cfg.get("video_title_mode") or "off"),
            dynamic_mask_tracks=scaled_dyn_tracks,
            src_w=src_w,
            src_h=src_h,
            out_w=out_w,
            out_h=out_h,
            frame_mode=frame_mode,
            crop_ratio=crop_ratio,
            mirror_video=bool(cfg.get("mirror_video", False)),
            subtitle_position_mode=eff_sub_pos_mode,
        )

        profile_slug = str(job.get("profile_slug") or "default").strip() or "default"
        profile_name = str(job.get("profile_name") or "").strip()
        try:
            import vault_manager
            pslug_clean = vault_manager.slugify_profile(profile_slug, fallback="default")
            folder_name = vault_manager.build_readable_video_folder_name(
                str(job.get("title") or job_id),
                fallback="reup",
                existing_parent=os.path.join(reup_pipeline.FINAL_DIR, "reup", pslug_clean),
            )
            rel_folder, vf_path = vault_manager.resolve_vault_output_dir(
                reup_pipeline.FINAL_DIR, "reup", profile_slug, folder_name
            )
            video_folder = str(vf_path)
            mp4_filename = f"{os.path.basename(rel_folder)}.mp4"
            out_name = f"{rel_folder}/{mp4_filename}"
        except Exception:
            mp4_filename = f"{job_id}.mp4"
            video_folder = os.path.join(reup_pipeline.FINAL_DIR, "reup", profile_slug, job_id)
            os.makedirs(video_folder, exist_ok=True)
            out_name = f"reup/{profile_slug}/{job_id}/{mp4_filename}"
        out_mp4 = os.path.join(video_folder, mp4_filename)
        import watermark_helper
        _eff_logo, _eff_wm_text = watermark_helper.resolve_effective_watermark(
            vault="reup",
            profile_slug=str(job.get("profile_slug") or cfg.get("default_profile_slug") or "default"),
            account_ids=list(job.get("target_account_ids") or []),
            use_db=bool(cfg.get("use_db_channel_watermark", True)),
            manual_logo_path=str(cfg.get("logo_path") or ""),
            manual_text=str(cfg.get("watermark_text") or ""),
        )
        eff_mask_old_sub = bool(cfg.get("mask_old_sub", True) and (eff_mask_mode == "manual" or bool(scaled_render_boxes)))
        reup_pipeline.render_reup_video(
            source_video=source_video,
            mixed_audio_wav=mixed_wav,
            ass_path=ass_path,
            output_mp4=out_mp4,
            frame_mode=frame_mode,
            mask_old_sub=eff_mask_old_sub,
            anti_reup=eff_anti_reup,
            mirror_video=bool(cfg.get("mirror_video", False)),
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

        # Save caption.txt, clean cover thumbnail.jpg (yellow_pill by default), meta.json inside the job folder
        try:
            cap_main = str(job.get("caption") or "").strip()
            tags_txt = str(job.get("hashtags") or "").strip()
            cap_txt = f"{cap_main}\n\n{tags_txt}".strip() if (cap_main and tags_txt and tags_txt not in cap_main) else (cap_main or tags_txt)
            with open(os.path.join(video_folder, "caption.txt"), "w", encoding="utf-8") as cf:
                cf.write(cap_txt)
            thumb_jpg = os.path.join(video_folder, "thumbnail.jpg")
            thumb_meta = {}
            cover_style = str(cfg.get("cover_style") or "yellow_pill").lower()
            try:
                if cover_style == "gemini_ai":
                    import thumbnail_ai
                    seg_texts = [str(s.get("vi") or s.get("text") or "").strip() for s in (enriched_segs or []) if str(s.get("vi") or s.get("text") or "").strip()]
                    story_summary = str(job.get("title") or "").strip() or cap_txt or " ".join(seg_texts[:4])
                    thumb_meta = thumbnail_ai.generate_gemini_thumbnail(
                        story_summary,
                        thumb_jpg,
                        comments=seg_texts[:4],
                        video_path=out_mp4,
                    )
                else:
                    import reup_cover
                    thumb_meta = reup_cover.generate_reup_cover(
                        out_mp4,
                        str(job.get("title") or "").strip() or cap_txt,
                        thumb_jpg,
                        cover_style=cover_style,
                        label_position=str(cfg.get("cover_label_position") or "upper"),
                        label_bg_color=str(cfg.get("cover_label_bg_color") or "#FFE135"),
                        ffmpeg_exe=reup_pipeline.get_ffmpeg_exe(),
                        duration_sec=float(dur_sec or 0.0),
                        sanitize_cjk=bool(cfg.get("thumbnail_sanitize_cjk", True)),
                        fallback_to_gemini_on_cjk=bool(cfg.get("thumbnail_fallback_gemini_on_cjk", True)),
                    )
                    if thumb_meta.get("ok"):
                        if thumb_meta.get("thumbnail_cjk_clean") is False:
                            job_store.append_log(job_id, f"⚠️ [Ảnh bìa] Còn sót chữ Trung sau 2 lượt dọn ({thumb_meta.get('thumbnail_qa_reason')}).", work_root=work_root)
                        elif int(thumb_meta.get("thumbnail_cjk_healed_count") or 0) > 0:
                            job_store.append_log(job_id, f"🧹 [Ảnh bìa] Đã xóa sạch {thumb_meta['thumbnail_cjk_healed_count']} vùng chữ Trung trên thumbnail ({thumb_meta.get('thumbnail_qa_reason')}).", work_root=work_root)
            except Exception:
                subprocess.run([
                    reup_pipeline.get_ffmpeg_exe(), "-y", "-ss", "1.0", "-i", out_mp4,
                    "-vframes", "1", "-q:v", "2", thumb_jpg
                ], capture_output=True, timeout=15)
            with open(os.path.join(video_folder, "meta.json"), "w", encoding="utf-8") as mf:
                import json as _json
                _json.dump({
                    "folder": out_name.rsplit("/", 1)[0],
                    "source": "reup",
                    "vault": "reup",
                    "profile_slug": profile_slug,
                    "profile_name": profile_name or ("Reup Chung" if profile_slug == "default" else profile_slug),
                    "creator_name": str(job.get("creator_name") or ""),
                    "creator_video_key": str(job.get("creator_video_key") or ""),
                    "source_url": str(job.get("source_url") or ""),
                    "title": str(job.get("title") or job_id),
                    "duration_sec": round(float(dur_sec or 0.0), 2),
                    "video_file": mp4_filename,
                    "thumbnail_file": "thumbnail.jpg" if os.path.exists(thumb_jpg) else "",
                    "thumbnail_source": thumb_meta.get("source", ""),
                    "cover_style": thumb_meta.get("cover_style", cover_style),
                    "thumbnail_cjk_clean": thumb_meta.get("thumbnail_cjk_clean", True),
                    "thumbnail_cjk_healed_count": int(thumb_meta.get("thumbnail_cjk_healed_count") or 0),
                    "thumbnail_qa_reason": str(thumb_meta.get("thumbnail_qa_reason") or ""),
                    "subtitle_color": str(cfg.get("subtitle_color") or "#FFE135"),
                    "thumbnail_variables": thumb_meta.get("variables", {}),
                    "thumbnail_prompt": thumb_meta.get("prompt", ""),
                    "caption_file": "caption.txt",
                    "bgm_mood": job.get("bgm_mood") or [],
                    "bgm_reason": str(job.get("bgm_reason") or ""),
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
                    "created_at": str(job.get("created_at") or ""),
                }, mf, ensure_ascii=False, indent=2)
        except Exception:
            pass

        updated = job_store.update_job(
            job_id,
            {
                "status": "done",
                "step": "done",
                "progress": 100,
                "message": "Hoàn thành xuất video Reup!",
                "output_filename": out_name,
                "video_path": out_mp4,
                "error": "",
            },
            work_root=work_root,
        )
        _on_reup_render_complete(updated or job, out_name, out_mp4, work_root, creator_store=creator_store)
        return updated or {}
    except Exception as exc:
        failed_job = job_store.update_job(
            job_id,
            {"status": "failed", "step": "render_failed", "error": str(exc), "message": f"Lỗi render: {exc}"},
            work_root=work_root,
        )
        _sync_creator_job_state(
            failed_job or job,
            status="failed",
            error_message=str(exc),
            creator_store=creator_store,
        )
        raise


def start_job_async(
    job_id: str,
    *,
    custom_cookies: str = "",
    auto_render: bool = True,
    resume_after_ocr: bool = False,
    work_root: Optional[str] = None,
    creator_store: Optional[Any] = None,
) -> None:
    """Enqueue Stage 1 (and Stage 2 if auto_render=True and not paused at OCR review)."""
    def _worker():
        cur = job_store.get_job(job_id, work_root=work_root)
        if not cur or cur.get("status") == "cancelled":
            return
        try:
            prep = run_prepare_stage(
                job_id,
                custom_cookies=custom_cookies,
                resume_after_ocr=resume_after_ocr,
                work_root=work_root,
                creator_store=creator_store,
            )
            if prep and str(prep.get("status") or "").lower() in ("waiting_ocr_review", "cancelled"):
                return
            if auto_render:
                run_render_stage(job_id, work_root=work_root, creator_store=creator_store)
        except Exception:
            pass

    _get_executor().submit(_worker)


def set_job_ocr_check(
    job_id: str,
    required: bool,
    *,
    work_root: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Enable or disable the pre-render OCR review checkpoint tag on an active/queued job."""
    job = job_store.get_job(job_id, work_root=work_root)
    if not job:
        return None
    upd: Dict[str, Any] = {"require_ocr_check": bool(required)}
    if required:
        upd["ocr_reviewed"] = False
    return job_store.update_job(job_id, upd, work_root=work_root)


def approve_ocr_and_continue(
    job_id: str,
    *,
    disable_mask: bool = False,
    mask_mode: Optional[str] = None,
    mask_boxes: Optional[List[Dict[str, Any]]] = None,
    manual_mask_boxes: Optional[List[Dict[str, Any]]] = None,
    subtitle_position_mode: Optional[str] = None,
    subtitle_y_percent: Optional[float] = None,
    subtitle_font_size: Optional[int] = None,
    sync_to_settings: bool = False,
    override_settings: Optional[Dict[str, Any]] = None,
    custom_cookies: str = "",
    auto_render: bool = True,
    async_exec: bool = True,
    work_root: Optional[str] = None,
    creator_store: Optional[Any] = None,
) -> Dict[str, Any]:
    """Approve inspected OCR frame/mask (or disable masking) and continue to Script -> TTS -> Render."""
    import reup_settings

    job = job_store.get_job(job_id, work_root=work_root)
    if not job:
        return {"ok": False, "job_id": job_id, "error": "not_found"}

    cur_status = str(job.get("status") or "").strip().lower()
    if cur_status in ("queued", "preparing", "rendering"):
        return {
            "ok": False,
            "skipped": True,
            "reason": "already_active",
            "job_id": job_id,
            "job": job,
        }

    if any(
        x is not None
        for x in (mask_mode, mask_boxes, manual_mask_boxes, subtitle_position_mode, subtitle_y_percent, subtitle_font_size)
    ):
        updated_mask = update_mask_config(
            job_id,
            mask_mode=mask_mode,
            manual_mask_boxes=manual_mask_boxes,
            mask_boxes=mask_boxes,
            subtitle_position_mode=subtitle_position_mode,
            subtitle_y_percent=subtitle_y_percent,
            subtitle_font_size=subtitle_font_size,
            sync_to_settings=sync_to_settings,
            work_root=work_root,
        )
        if updated_mask:
            job = updated_mask

    pslug = str(job.get("profile_slug") or "default").strip() or "default"
    snap = dict(job.get("settings_snapshot") or reup_settings.load_profile_reup_settings(pslug))
    if isinstance(override_settings, dict) and override_settings:
        snap = reup_settings.merge_with_defaults({**snap, **override_settings})

    updates: Dict[str, Any] = {
        "ocr_reviewed": True,
        "auto_render": bool(auto_render),
        "error": "",
    }
    if disable_mask:
        snap["mask_old_sub"] = False
        snap["subtitle_cover_mode"] = "none"
        updates["mask_mode"] = "auto_ocr"
        updates["mask_boxes"] = []
        updates["dynamic_mask_tracks"] = []
        updates["manual_mask_boxes"] = []
        updates["detected_subtitle_band"] = {
            "detected": False,
            "source": "user_disabled_mask",
            "mask_boxes": [],
            "dynamic_mask_tracks": [],
        }
        log_line = "🚫 [Duyệt OCR] Đã tắt che sub cho video này — tiếp tục Dịch thoại → TTS → Render..."
    else:
        log_line = "✅ [Duyệt OCR] Khung che đạt chuẩn — tiếp tục Dịch thoại → TTS → Render..."

    updates["settings_snapshot"] = snap
    has_segs = has_ready_source_for_render(job)
    if has_segs:
        updates.update({
            "status": "queued",
            "step": "queued",
            "progress": 55,
            "message": "Đã duyệt khung che — xếp hàng render từ TTS...",
        })
    else:
        updates.update({
            "status": "queued",
            "step": "queued_after_ocr",
            "progress": 30,
            "message": "Đã duyệt khung che OCR — xếp hàng Dịch thoại & Render...",
        })

    job_store.append_log(job_id, log_line, work_root=work_root)
    updated_job = job_store.update_job(job_id, updates, work_root=work_root) or job
    _sync_creator_job_state(
        updated_job,
        job_stage="processing",
        progress_percent=int(updated_job.get("progress") or 30),
        progress_message=str(updated_job.get("message") or ""),
        creator_store=creator_store,
    )

    if async_exec:
        if has_segs:
            start_render_async(
                job_id,
                override_settings=override_settings,
                work_root=work_root,
                creator_store=creator_store,
            )
            mode = "render"
        else:
            start_job_async(
                job_id,
                custom_cookies=custom_cookies,
                auto_render=bool(auto_render),
                resume_after_ocr=True,
                work_root=work_root,
                creator_store=creator_store,
            )
            mode = "resume_prepare_and_render" if auto_render else "resume_prepare"
    else:
        if has_segs:
            updated_job = run_render_stage(
                job_id,
                override_settings=override_settings,
                work_root=work_root,
                creator_store=creator_store,
            )
            mode = "render"
        else:
            updated_job = run_prepare_stage(
                job_id,
                custom_cookies=custom_cookies,
                resume_after_ocr=True,
                work_root=work_root,
                creator_store=creator_store,
            )
            if auto_render and str((updated_job or {}).get("status") or "").lower() not in ("waiting_ocr_review", "cancelled"):
                updated_job = run_render_stage(job_id, work_root=work_root, creator_store=creator_store)
            mode = "resume_prepare_and_render" if auto_render else "resume_prepare"

    return {
        "ok": True,
        "job_id": job_id,
        "mode": mode,
        "job": updated_job,
    }


def bulk_approve_ocr(
    job_ids: List[str],
    *,
    disable_mask: bool = False,
    custom_cookies: str = "",
    auto_render: bool = True,
    work_root: Optional[str] = None,
    creator_store: Optional[Any] = None,
) -> Dict[str, Any]:
    """Approve multiple jobs paused at OCR review and continue processing them in-place."""
    approved_ids: List[str] = []
    skipped_ids: List[str] = []
    failed_ids: List[str] = []
    results: List[Dict[str, Any]] = []

    for jid in _dedupe_ids(job_ids):
        res = approve_ocr_and_continue(
            jid,
            disable_mask=disable_mask,
            custom_cookies=custom_cookies,
            auto_render=auto_render,
            async_exec=True,
            work_root=work_root,
            creator_store=creator_store,
        )
        results.append(res)
        if res.get("ok"):
            approved_ids.append(jid)
        elif res.get("skipped"):
            skipped_ids.append(jid)
        else:
            failed_ids.append(jid)

    return {
        "ok": True,
        "approved_ids": approved_ids,
        "approved_count": len(approved_ids),
        "skipped_ids": skipped_ids,
        "skipped_count": len(skipped_ids),
        "failed_ids": failed_ids,
        "results": results,
    }


def has_ready_source_for_render(job: Optional[Dict[str, Any]]) -> bool:
    """Return True if an existing job already has a valid downloaded video and segments."""
    if not isinstance(job, dict):
        return False
    segs = job.get("segments") or []
    if not isinstance(segs, list) or len(segs) == 0:
        return False
    src_vid = str(job.get("source_video") or "").strip()
    if src_vid and os.path.isfile(src_vid):
        return True
    work_dir = str(job.get("work_dir") or "").strip()
    if work_dir:
        try:
            import reup_pipeline

            cached = reup_pipeline._find_valid_cached_source(work_dir)
            if cached and os.path.isfile(cached):
                return True
        except Exception:
            pass
    return False


def retry_job(
    job_id: str,
    *,
    custom_cookies: str = "",
    force_prepare: bool = False,
    override_settings: Optional[Dict[str, Any]] = None,
    auto_render: Optional[bool] = None,
    work_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Retry or re-render an existing Reup job strictly in-place (reusing exact job_id)."""
    import reup_settings

    job = job_store.get_job(job_id, work_root=work_root)
    if not job:
        return {"ok": False, "job_id": job_id, "error": "not_found"}

    cur_status = str(job.get("status") or "").strip().lower()
    if cur_status in ("queued", "preparing", "rendering"):
        return {
            "ok": False,
            "skipped": True,
            "reason": "already_active",
            "job_id": job_id,
            "job": job,
        }

    pslug = str(job.get("profile_slug") or "default").strip() or "default"
    fresh_snap = reup_settings.load_profile_reup_settings(pslug)
    merged_snap = dict(fresh_snap)
    if isinstance(override_settings, dict) and override_settings:
        merged_snap = reup_settings.merge_with_defaults({**fresh_snap, **override_settings})

    can_render_directly = (not force_prepare) and has_ready_source_for_render(job)
    if can_render_directly:
        _seed_legacy_tts_manifest_if_needed(job)
    eff_auto_render = bool(job.get("auto_render", True)) if auto_render is None else bool(auto_render)

    updates: Dict[str, Any] = {
        "status": "queued",
        "step": "queued",
        "progress": 2,
        "error": "",
        "drive_status": "",
        "drive_error": "",
        "drive_url": "",
        "drive_file_id": "",
        "drive_folder_id": "",
        "drive_folder_url": "",
        "drive_bundle_files": [],
        "auto_render": eff_auto_render,
        "settings_snapshot": merged_snap,
        "message": (
            "Đang xếp hàng render lại từ TTS..."
            if can_render_directly
            else "Đang xếp hàng tải & xử lý lại từ đầu..."
        ),
    }
    is_rerender = bool(job.get("output_filename") or cur_status != "ready_for_edit")
    eff_mask_mode = str(job.get("mask_mode") or merged_snap.get("mask_mode") or ("auto_ocr" if merged_snap.get("auto_detect_sub_box", True) else "manual")).lower()
    if eff_mask_mode != "manual" and is_rerender:
        updates["detected_subtitle_band"] = {}
        updates["mask_boxes"] = []
        updates["dynamic_mask_tracks"] = []
        if force_prepare:
            updates["ocr_sample_frames"] = []
            updates["ocr_reviewed"] = False
    if cur_status == "waiting_ocr_review" and not force_prepare:
        updates["ocr_reviewed"] = True

    bgm_low = str(merged_snap.get("bgm_choice") or "auto_ai").strip().lower()
    if is_rerender and (bgm_low in ("", "auto", "auto_ai", "random") or bgm_low.startswith("tag:")):
        prev_bgm_d = job.get("selected_bgm") if isinstance(job.get("selected_bgm"), dict) else {}
        prev_fn = str(prev_bgm_d.get("filename") or os.path.basename(str(prev_bgm_d.get("path") or ""))).strip()
        old_excl = [str(x).strip() for x in (job.get("exclude_bgm_filenames") or []) if str(x).strip()]
        new_excl = ([prev_fn] if prev_fn else []) + [x for x in old_excl if x != prev_fn]
        updates["selected_bgm"] = None
        updates["exclude_bgm_filenames"] = new_excl[:6]

    if custom_cookies and custom_cookies.strip():
        updates["has_custom_cookies"] = True

    job_store.append_log(
        job_id,
        (
            "🎬 Render lại tại chỗ: giữ cache TTS câu không đổi, quét lại OCR, đổi BGM mới & dựng MP4 từ đầu..."
            if can_render_directly
            else "🔁 Tạo lại từ đầu tại chỗ (tái sử dụng đúng job_id, không tạo bản trùng): bóc dịch thoại mới, quét OCR, đổi BGM & dựng MP4..."
        ),
        work_root=work_root,
    )
    updated_job = job_store.update_job(job_id, updates, work_root=work_root) or job

    if can_render_directly:
        start_render_async(job_id, override_settings=override_settings, work_root=work_root)
        mode = "render"
    else:
        start_job_async(
            job_id,
            custom_cookies=custom_cookies,
            auto_render=eff_auto_render,
            work_root=work_root,
        )
        mode = "prepare_and_render" if eff_auto_render else "prepare"

    return {
        "ok": True,
        "job_id": job_id,
        "mode": mode,
        "job": updated_job,
    }


def recover_orphaned_jobs(*, work_root: Optional[str] = None) -> Dict[str, Any]:
    """Mark any queued/preparing/rendering jobs left over from a previous server process as failed."""
    recovered_ids: List[str] = []
    unlock_vks: List[str] = []
    cr_job_ids: List[str] = []
    for job in job_store.list_jobs(limit=500, work_root=work_root):
        st = str(job.get("status") or "").strip().lower()
        jid = str(job.get("job_id") or "").strip()
        if not jid:
            continue
        if st == "done" and str(job.get("drive_status") or "").strip().lower() == "uploading":
            job_store.update_job(
                jid,
                {
                    "drive_status": "failed",
                    "drive_error": "Upload Google Drive bị ngắt do khởi động lại server (bấm ☁️ Drive để đẩy lại).",
                },
                work_root=work_root,
            )
            job_store.append_log(
                jid,
                "⚠️ [Startup Recovery] Tiến trình tự đẩy Drive bị ngắt khi khởi động lại server — bấm ☁️ Drive hoặc Đẩy hàng loạt để đẩy lại.",
                work_root=work_root,
            )
            continue
        if st not in ("queued", "preparing", "rendering"):
            continue
        job_store.update_job(
            jid,
            {
                "status": "failed",
                "step": "interrupted_restart",
                "error": "Tiến trình bị ngắt do khởi động lại server (bấm 🔄 để chạy lại).",
                "message": "⚠️ Bị ngắt khi khởi động lại app — bấm 🔄 để chạy lại.",
            },
            work_root=work_root,
        )
        job_store.append_log(
            jid,
            "⚠️ [Startup Recovery] Job bị ngắt ngang khi server khởi động lại — bấm 🔄 (hoặc Chọn tất cả → Chạy lại) để tiếp tục.",
            work_root=work_root,
        )
        recovered_ids.append(jid)
        cvk = str(job.get("creator_video_key") or "").strip()
        if cvk:
            unlock_vks.append(cvk)
        cjid = str(job.get("creator_job_id") or "").strip()
        if cjid:
            cr_job_ids.append(cjid)
        if jid.startswith("reup_crjob_"):
            cr_job_ids.append(jid[len("reup_"):])
    return {
        "recovered_count": len(recovered_ids),
        "recovered_ids": recovered_ids,
        "unlock_video_keys": list(dict.fromkeys(unlock_vks)),
        "cr_job_ids": list(dict.fromkeys(cr_job_ids)),
    }


def change_job_profile(
    job_id: str,
    profile_slug: str,
    *,
    refresh_settings: bool = True,
    work_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Re-assign a Reup job to a different Vault Profile / Channel and reload its profile settings snapshot."""
    import reup_settings
    import vault_manager

    job = job_store.get_job(job_id, work_root=work_root)
    if not job:
        return {"ok": False, "job_id": job_id, "error": "not_found"}

    cur_status = str(job.get("status") or "").strip().lower()
    if cur_status in ("queued", "preparing", "rendering"):
        return {
            "ok": False,
            "skipped": True,
            "reason": "already_active",
            "job_id": job_id,
            "job": job,
        }

    clean_slug = vault_manager.slugify_profile(str(profile_slug or "").strip() or "default", fallback="default")
    prof_obj = vault_manager.get_profile("reup", clean_slug) or {"slug": clean_slug, "name": clean_slug, "account_ids": []}
    pname = str(prof_obj.get("name") or clean_slug).strip() or clean_slug
    acc_ids = list(prof_obj.get("account_ids") or [])

    updates: Dict[str, Any] = {
        "profile_slug": clean_slug,
        "profile_name": pname,
        "target_account_ids": acc_ids,
    }
    if refresh_settings:
        updates["settings_snapshot"] = reup_settings.load_profile_reup_settings(clean_slug)

    old_slug = str(job.get("profile_slug") or "default").strip()
    job_store.append_log(
        job_id,
        f"👤 [Đổi Kênh] Chuyển từ `{old_slug}` → `{pname}` ({clean_slug}) & đồng bộ cài đặt Profile mới.",
        work_root=work_root,
    )
    updated_job = job_store.update_job(job_id, updates, work_root=work_root) or job
    return {"ok": True, "job_id": job_id, "profile_slug": clean_slug, "profile_name": pname, "job": updated_job}


def _dedupe_ids(job_ids: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for raw in job_ids or []:
        jid = str(raw or "").strip()
        if jid and jid not in seen:
            seen.add(jid)
            out.append(jid)
    return out


def bulk_retry_jobs(
    job_ids: List[str],
    *,
    custom_cookies: str = "",
    force_prepare: bool = False,
    override_settings: Optional[Dict[str, Any]] = None,
    auto_render: Optional[bool] = None,
    work_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Retry multiple Reup jobs in-place without spawning duplicate jobs."""
    retried_ids: List[str] = []
    skipped_ids: List[str] = []
    failed_ids: List[str] = []
    results: List[Dict[str, Any]] = []

    for jid in _dedupe_ids(job_ids):
        res = retry_job(
            jid,
            custom_cookies=custom_cookies,
            force_prepare=force_prepare,
            override_settings=override_settings,
            auto_render=auto_render,
            work_root=work_root,
        )
        results.append(res)
        if res.get("ok"):
            retried_ids.append(jid)
        elif res.get("skipped"):
            skipped_ids.append(jid)
        else:
            failed_ids.append(jid)

    return {
        "ok": True,
        "retried_ids": retried_ids,
        "retried_count": len(retried_ids),
        "skipped_ids": skipped_ids,
        "skipped_count": len(skipped_ids),
        "failed_ids": failed_ids,
        "results": results,
    }


def bulk_delete_jobs(
    job_ids: List[str],
    *,
    work_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Cancel queued/running jobs if needed, delete selected Reup jobs, and report unlockable creator keys."""
    deleted_ids: List[str] = []
    not_found_ids: List[str] = []
    unlock_video_keys: List[str] = []
    creator_job_ids: List[str] = []

    for jid in _dedupe_ids(job_ids):
        job = job_store.get_job(jid, work_root=work_root)
        if not job:
            not_found_ids.append(jid)
            continue
        st = str(job.get("status") or "").strip().lower()
        cvk = str(job.get("creator_video_key") or "").strip()
        cjid = str(job.get("creator_job_id") or "").strip()
        if st in ("queued", "preparing", "waiting_ocr_review", "rendering"):
            cancel_job(jid, work_root=work_root)
        if job_store.delete_job(jid, work_root=work_root):
            deleted_ids.append(jid)
            if cvk and st != "done" and cvk not in unlock_video_keys:
                unlock_video_keys.append(cvk)
            if cjid and st != "done" and cjid not in creator_job_ids:
                creator_job_ids.append(cjid)
        else:
            not_found_ids.append(jid)

    return {
        "ok": True,
        "deleted_ids": deleted_ids,
        "deleted_count": len(deleted_ids),
        "not_found_ids": not_found_ids,
        "unlock_video_keys": unlock_video_keys,
        "creator_job_ids": creator_job_ids,
    }


def upload_job_to_drive(
    job_id: str,
    *,
    auth_token: str = "",
    api_base: Optional[str] = None,
    final_dir: Optional[str] = None,
    work_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Manually upload/retry uploading a finished Reup job's MP4 to Google Drive."""
    from pathlib import Path
    import gdrive_uploader
    import reup_pipeline

    job = job_store.get_job(job_id, work_root=work_root)
    if not job:
        return {"ok": False, "job_id": job_id, "error": "Không tìm thấy Job Reup.", "status_code": 404}

    out_name = str(job.get("output_filename") or "").strip().replace("\\", "/")
    if not out_name:
        return {"ok": False, "job_id": job_id, "error": "Job này chưa có file MP4 hoàn chỉnh để đẩy lên Drive.", "status_code": 400}

    resolved_final = Path(final_dir or reup_pipeline.FINAL_DIR).resolve()
    eff_api_base = gdrive_uploader.resolve_autopub_api_base(api_base or "")

    job_store.update_job(job_id, {"drive_status": "uploading", "drive_error": ""}, work_root=work_root)
    job_store.append_log(job_id, f"☁️ Đang đẩy thủ công {out_name} lên Google Drive...", work_root=work_root)

    try:
        auth_headers = gdrive_uploader.build_drive_auth_headers(resolved_final, auth_token=auth_token)
        res = gdrive_uploader.upload_studio_video_to_drive(
            file_name=out_name,
            final_dir=resolved_final,
            registry_path=resolved_final.parent / "published_registry.json",
            api_base=eff_api_base,
            auth_headers=auth_headers,
            delete_local=False,
        )
        fid = str(res.get("driveFileId") or "").strip()
        durl = str(res.get("driveUrl") or "").strip()
        dfid = str(res.get("driveVideoFolderId") or "").strip()
        dfurl = str(res.get("driveFolderUrl") or "").strip()
        bfiles = list(res.get("bundleFiles") or [])
        updated = job_store.update_job(
            job_id,
            {
                "drive_status": "uploaded",
                "drive_file_id": fid,
                "drive_url": durl,
                "drive_folder_id": dfid,
                "drive_folder_url": dfurl,
                "drive_bundle_files": bfiles,
                "drive_error": "",
            },
            work_root=work_root,
        )
        job_store.append_log(job_id, f"☁️ Đẩy lên Google Drive thành công ({len(bfiles) or 1} file): {fid}", work_root=work_root)
        return {
            "ok": True,
            "job_id": job_id,
            "drive_file_id": fid,
            "drive_url": durl,
            "drive_folder_id": dfid,
            "drive_folder_url": dfurl,
            "bundle_files": bfiles,
            "job": updated,
        }
    except Exception as exc:
        err_msg = str(exc)
        updated = job_store.update_job(
            job_id,
            {"drive_status": "failed", "drive_error": err_msg},
            work_root=work_root,
        )
        job_store.append_log(job_id, f"⚠️ Lỗi đẩy Google Drive: {err_msg}", work_root=work_root)
        return {"ok": False, "job_id": job_id, "error": err_msg, "job": updated, "status_code": 502}


def start_render_async(
    job_id: str,
    *,
    override_settings: Optional[Dict[str, Any]] = None,
    work_root: Optional[str] = None,
    creator_store: Optional[Any] = None,
) -> None:
    """Enqueue Stage 2 (TTS -> Mix -> Render) on the configurable Reup Worker Pool."""
    def _worker():
        cur = job_store.get_job(job_id, work_root=work_root)
        if not cur or cur.get("status") == "cancelled":
            return
        try:
            run_render_stage(
                job_id,
                override_settings=override_settings,
                work_root=work_root,
                creator_store=creator_store,
            )
        except Exception:
            pass

    _get_executor().submit(_worker)


def _resolve_wysiwyg_ass_font(size_px: int):
    """Load Arial Bold matching libass ASS styling, with safe fallbacks."""
    from PIL import ImageFont

    candidates = [
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    try:
        import watermark_helper
        wh_font = watermark_helper.resolve_font_path(bold=True)
        if wh_font:
            candidates.insert(1, wh_font)
    except Exception:
        pass
    sz = max(14, int(size_px or 44))
    for p in candidates:
        if p and os.path.exists(p):
            try:
                return ImageFont.truetype(p, sz)
            except Exception:
                continue
    return ImageFont.load_default()


def _resolve_wysiwyg_sample_vi_text(job: Dict[str, Any], sample_time: float, max_chars: int, dmode: str) -> List[str]:
    """Pick rendered Vietnamese subtitle line(s) matching sample_time, or a realistic placeholder."""
    import reup_pipeline

    segs = [s for s in (job.get("segments") or []) if isinstance(s, dict) and str(s.get("vi_text") or "").strip()]
    picked_text = ""
    if segs:
        best_dist = 1e9
        for seg in segs:
            s_sec = float(seg.get("start_ms") or 0) / 1000.0
            e_sec = max(s_sec + 0.1, float(seg.get("end_ms") or 0) / 1000.0)
            if s_sec - 0.1 <= sample_time <= e_sec + 0.1:
                picked_text = str(seg.get("vi_text") or "").strip()
                break
            dist = min(abs(sample_time - s_sec), abs(sample_time - e_sec))
            if dist < best_dist:
                best_dist = dist
                picked_text = str(seg.get("vi_text") or "").strip()
    if not picked_text:
        picked_text = "Phụ đề Việt hóa sắc nét đúng chuẩn render"

    limit = max(16, min(46, int(max_chars or 30)))
    mode = str(dmode or "progressive_1line").strip().lower()
    if mode in ("progressive_1line", "karaoke_1line", "static_1line"):
        chunks = reup_pipeline._split_single_line_chunks(picked_text, 0, 3000, max_chars=limit)
        if chunks:
            line = chunks[min(len(chunks) // 2, len(chunks) - 1)][0]
            return [line] if line else [picked_text[:limit]]
    wrapped = reup_pipeline._wrap_2_lines(picked_text, max_chars=limit)
    lines = [ln.strip() for ln in str(wrapped or picked_text).split("\\N") if ln.strip()]
    return lines[:2] if lines else [picked_text[:limit]]


def _draw_wysiwyg_watermark(canvas, job: Dict[str, Any], cfg: Dict[str, Any]) -> None:
    """Composite channel circular avatar + channel label + optional center watermark on Pillow canvas."""
    from PIL import Image, ImageDraw

    if not cfg.get("use_db_channel_watermark", True) and not str(cfg.get("watermark_text") or "").strip() and not str(cfg.get("logo_path") or "").strip():
        return
    try:
        import watermark_helper
        eff_logo, eff_text = watermark_helper.resolve_effective_watermark(
            vault="reup",
            profile_slug=str(job.get("profile_slug") or cfg.get("default_profile_slug") or "default"),
            account_ids=job.get("target_account_ids") or [],
            use_db=bool(cfg.get("use_db_channel_watermark", True)),
            manual_logo_path=str(cfg.get("logo_path") or ""),
            manual_text=str(cfg.get("watermark_text") or ""),
        )
    except Exception:
        eff_logo, eff_text = "", str(cfg.get("watermark_text") or "").strip()

    if not eff_logo and not eff_text:
        return

    out_w, out_h = canvas.size
    overlay = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    pos = str(cfg.get("watermark_position") or "top_right").strip().lower()
    opacity = max(0.15, min(1.0, float(cfg.get("logo_opacity") if cfg.get("logo_opacity") is not None else 0.90)))
    l_size = max(40, min(260, int(cfg.get("watermark_logo_size") or 120)))
    t_size = max(20, min(96, int(cfg.get("watermark_text_size") or 56)))
    margin_x, top_y, gap = 42, 120, 18

    logo_img = None
    if eff_logo and os.path.isfile(eff_logo):
        src_logo = eff_logo
        if bool(cfg.get("watermark_circle_logo", True)):
            try:
                import watermark_helper
                circ = watermark_helper._make_circular_logo(eff_logo, l_size)
                if circ and os.path.isfile(circ):
                    src_logo = circ
            except Exception:
                pass
        try:
            with Image.open(src_logo) as lim:
                logo_img = lim.convert("RGBA").resize((l_size, l_size), Image.Resampling.LANCZOS)
        except Exception:
            logo_img = None

    font = _resolve_wysiwyg_ass_font(t_size)
    center_font = _resolve_wysiwyg_ass_font(max(44, min(92, int(round(out_w * 0.068)))))
    alpha_255 = int(round(opacity * 255))

    if logo_img is not None:
        if opacity < 0.99:
            r, g, b, a = logo_img.split()
            a = a.point(lambda v: int(v * opacity))
            logo_img = Image.merge("RGBA", (r, g, b, a))
        if "left" in pos:
            lx = margin_x
        elif "center" in pos:
            lx = (out_w - l_size) // 2
        else:
            lx = out_w - margin_x - l_size
        ly = (out_h - margin_x - l_size) if "bottom" in pos else top_y
        overlay.alpha_composite(logo_img, (lx, ly))
    else:
        lx = margin_x if "left" in pos else (out_w - margin_x)
        ly = (out_h - margin_x - l_size) if "bottom" in pos else top_y

    if eff_text:
        bbox = draw.textbbox((0, 0), eff_text, font=font)
        tw = max(1, bbox[2] - bbox[0])
        th = max(1, bbox[3] - bbox[1])
        if logo_img is not None:
            if "left" in pos:
                tx = lx + l_size + gap
            elif "right" in pos:
                tx = lx - gap - tw
            else:
                tx = (out_w - tw) // 2
            ty = ly + max(0, (l_size - th) // 2) - 4
        else:
            tx = margin_x if "left" in pos else (out_w - margin_x - tw)
            ty = ly
        draw.text((tx + 2, ty + 2), eff_text, font=font, fill=(0, 0, 0, int(alpha_255 * 0.55)))
        draw.text((tx, ty), eff_text, font=font, fill=(255, 255, 255, alpha_255), stroke_width=2, stroke_fill=(0, 0, 0, int(alpha_255 * 0.72)))

    if bool(cfg.get("watermark_center_enabled", True)) and eff_text:
        c_op = max(0.05, min(0.65, float(cfg.get("watermark_center_opacity") or 0.22)))
        c_alpha = int(round(c_op * 255))
        draw.text(
            (out_w // 2, out_h // 2),
            eff_text,
            font=center_font,
            anchor="mm",
            fill=(255, 255, 255, c_alpha),
            stroke_width=2,
            stroke_fill=(0, 0, 0, int(c_alpha * 0.55)),
        )

    composited = Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB")
    canvas.paste(composited)


def render_job_wysiwyg_preview(
    job_id: str,
    *,
    sample_idx: int = -1,
    preview_mode: str = "full",
    show_ocr_boxes: bool = False,
    override_cfg: Optional[Dict[str, Any]] = None,
    work_root: Optional[str] = None,
) -> Optional[bytes]:
    """Render 1:1 WYSIWYG JPEG preview matching FFmpeg canvas, feathered mask, watermark, and ASS subtitle."""
    import io
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps
    import reup_pipeline
    import reup_settings

    job = job_store.get_job(job_id, work_root=work_root)
    if not job:
        return None

    mode = str(preview_mode or "full").strip().lower()
    if mode not in ("full", "mask_only", "raw"):
        mode = "full"

    prof_slug = str(job.get("profile_slug") or "").strip()
    cfg = reup_settings.load_profile_reup_settings(prof_slug)
    snap_j = job.get("settings_snapshot")
    if isinstance(snap_j, dict):
        for k, v in snap_j.items():
            if v is not None:
                cfg[k] = v
    for k in (
        "frame_mode", "mask_mode", "mask_old_sub", "subtitle_cover_mode",
        "patch_src_mode", "patch_src_x_percent", "patch_src_y_percent", "manual_mask_boxes",
        "mask_blur_strength", "mask_feather_px", "mask_frost_opacity", "mask_bg_opacity",
        "mask_x_percent", "mask_y_percent", "mask_width_percent", "mask_height_percent",
        "subtitles_enabled", "subtitle_position_mode", "subtitle_y_percent",
        "subtitle_font_size", "subtitle_max_chars_per_line", "subtitle_display_mode",
        "subtitle_color", "subtitle_outline_color", "anti_reup", "zoom_percent", "mirror_video",
        "use_db_channel_watermark", "watermark_text", "logo_path",
    ):
        if k in job and job[k] is not None:
            cfg[k] = job[k]
    if isinstance(override_cfg, dict):
        for k, v in override_cfg.items():
            if v is not None:
                cfg[k] = v

    samples = [s for s in (job.get("ocr_sample_frames") or []) if isinstance(s, dict)]
    sample_obj = samples[sample_idx] if 0 <= sample_idx < len(samples) else None
    img_path = ""
    sample_time = max(0.5, float(job.get("duration_sec") or 4.0) * 0.25)
    if sample_obj:
        sfp = str(sample_obj.get("file_path") or "").strip()
        if sfp and os.path.exists(sfp):
            img_path = sfp
            try:
                sample_time = max(0.0, float(sample_obj.get("time_sec") or sample_time))
            except (TypeError, ValueError):
                pass
    if not img_path:
        pf = str(job.get("preview_frame") or "").strip()
        if not pf or not os.path.exists(pf):
            pf = extract_preview_frame_if_missing(job_id, work_root=work_root)
        img_path = pf
    if not img_path or not os.path.exists(img_path):
        return None

    with Image.open(img_path) as im:
        src_img = im.convert("RGB")
    src_w, src_h = src_img.size

    frame_mode = str(cfg.get("frame_mode") or "blur_bg").strip().lower()
    if frame_mode == "ratio_4x5":
        out_w, out_h = 1080, 1350
    elif frame_mode == "original":
        out_w = 1080
        out_h = max(480, int(round(1080.0 * src_h / max(1, src_w))) & ~1)
    else:
        out_w, out_h = 1080, 1920

    anti_reup = bool(cfg.get("anti_reup", True))
    zoom_pct = int(cfg.get("zoom_percent") or (102 if anti_reup else 100))
    crop_ratio = max(0.85, min(1.0, 100.0 / float(zoom_pct))) if (anti_reup and zoom_pct > 100) else 1.0
    mirror_video = bool(cfg.get("mirror_video", False))

    fg_img = src_img
    if mode != "raw":
        if crop_ratio < 0.999:
            cw = max(16, int(round(src_w * crop_ratio)))
            ch = max(16, int(round(src_h * crop_ratio)))
            cx0 = max(0, (src_w - cw) // 2)
            cy0 = max(0, (src_h - ch) // 2)
            fg_img = fg_img.crop((cx0, cy0, cx0 + cw, cy0 + ch))
        if mirror_video:
            fg_img = ImageOps.mirror(fg_img)

    fg_x0, fg_y0, fg_w, fg_h = reup_pipeline.compute_canvas_layout(
        fg_img.width, fg_img.height, out_w, out_h, frame_mode
    )

    if mode == "raw":
        canvas = Image.new("RGB", (out_w, out_h), (8, 12, 16))
        rw = max(2, int(round(fg_w)))
        rh = max(2, int(round(fg_h)))
        resized_fg = fg_img.resize((rw, rh), Image.Resampling.LANCZOS)
        canvas.paste(resized_fg, (int(round(fg_x0)), int(round(fg_y0))))
    elif frame_mode == "white_bg":
        canvas = Image.new("RGB", (out_w, out_h), (255, 255, 255))
        rw = max(2, int(round(fg_w)))
        rh = max(2, int(round(fg_h)))
        canvas.paste(fg_img.resize((rw, rh), Image.Resampling.LANCZOS), (int(round(fg_x0)), int(round(fg_y0))))
    elif frame_mode in ("fill_crop", "crop_fill", "ratio_4x5"):
        canvas = Image.new("RGB", (out_w, out_h), (0, 0, 0))
        rw = max(out_w, int(round(fg_w)))
        rh = max(out_h, int(round(fg_h)))
        resized_fg = fg_img.resize((rw, rh), Image.Resampling.LANCZOS)
        ox = max(0, (rw - out_w) // 2)
        oy = max(0, (rh - out_h) // 2)
        canvas.paste(resized_fg.crop((ox, oy, ox + out_w, oy + out_h)), (0, 0))
    else:
        bg_scale = max(out_w / float(max(1, fg_img.width)), out_h / float(max(1, fg_img.height)))
        bg_w = max(out_w, int(round(fg_img.width * bg_scale)))
        bg_h = max(out_h, int(round(fg_img.height * bg_scale)))
        bg_full = fg_img.resize((bg_w, bg_h), Image.Resampling.BILINEAR)
        bx0 = max(0, (bg_w - out_w) // 2)
        by0 = max(0, (bg_h - out_h) // 2)
        bg_crop = bg_full.crop((bx0, by0, bx0 + out_w, by0 + out_h))
        # Fast Gaussian blur via 1/4 scale round-trip mirrors FFmpeg boxblur=26:4 visually in ~6ms
        bg_small = bg_crop.resize((max(64, out_w // 4), max(64, out_h // 4)), Image.Resampling.BILINEAR)
        bg_small = bg_small.filter(ImageFilter.GaussianBlur(radius=11))
        canvas = ImageEnhance.Brightness(bg_small.resize((out_w, out_h), Image.Resampling.BILINEAR)).enhance(0.92)
        rw = max(2, int(round(fg_w)))
        rh = max(2, int(round(fg_h)))
        canvas.paste(fg_img.resize((rw, rh), Image.Resampling.LANCZOS), (int(round(fg_x0)), int(round(fg_y0))))

    active_boxes: List[Dict[str, Any]] = []
    mask_mode = str(cfg.get("mask_mode") or "auto_ocr").strip().lower()
    raw_cover_mode = str(cfg.get("subtitle_cover_mode") or "auto_by_aspect").strip().lower()
    cover_mode = reup_pipeline._resolve_subtitle_cover_mode(raw_cover_mode, src_w=fg_img.width, src_h=fg_img.height)
    if bool(cfg.get("mask_old_sub", True)) and mask_mode != "none" and cover_mode != "none":
        if mask_mode == "manual":
            mboxes = [b for b in (job.get("mask_boxes") or cfg.get("manual_mask_boxes") or []) if isinstance(b, dict)]
            if mboxes:
                active_boxes = mboxes
            else:
                active_boxes = [{
                    "x_percent": float(cfg.get("mask_x_percent") if cfg.get("mask_x_percent") is not None else 0.04),
                    "y_percent": float(cfg.get("mask_y_percent") if cfg.get("mask_y_percent") is not None else 0.76),
                    "width_percent": float(cfg.get("mask_width_percent") if cfg.get("mask_width_percent") is not None else 0.92),
                    "height_percent": float(cfg.get("mask_height_percent") if cfg.get("mask_height_percent") is not None else 0.08),
                }]
        else:
            dyn_tracks = [t for t in (job.get("dynamic_mask_tracks") or []) if isinstance(t, dict)]
            if dyn_tracks:
                for tr in dyn_tracks:
                    st = tr.get("start_sec")
                    en = tr.get("end_sec")
                    if st is not None and en is not None:
                        if float(st) - 0.08 <= sample_time <= float(en) + 0.08:
                            active_boxes.append(tr)
            elif sample_obj and isinstance(sample_obj.get("boxes"), list) and sample_obj.get("boxes"):
                active_boxes = [b for b in sample_obj["boxes"] if isinstance(b, dict)]
            elif isinstance(job.get("mask_boxes"), list) and job.get("mask_boxes"):
                active_boxes = [b for b in job["mask_boxes"] if isinstance(b, dict)]
            elif isinstance(job.get("detected_subtitle_band"), dict) and job["detected_subtitle_band"].get("has_subtitle", True):
                band = job["detected_subtitle_band"]
                active_boxes = [{
                    "x_percent": float(band.get("x_percent") if band.get("x_percent") is not None else cfg.get("mask_x_percent") or 0.04),
                    "y_percent": float(band.get("y_percent") if band.get("y_percent") is not None else cfg.get("mask_y_percent") or 0.76),
                    "width_percent": float(band.get("width_percent") if band.get("width_percent") is not None else cfg.get("mask_width_percent") or 0.92),
                    "height_percent": float(band.get("height_percent") if band.get("height_percent") is not None else cfg.get("mask_height_percent") or 0.08),
                }]

    blur_str = max(4, min(35, int(cfg.get("mask_blur_strength") or 18)))
    feather_px = max(0, min(64, int(cfg.get("mask_feather_px") if cfg.get("mask_feather_px") is not None else 16)))
    frost_op = max(0.05, min(0.75, float(cfg.get("mask_frost_opacity") if cfg.get("mask_frost_opacity") is not None else 0.22)))
    solid_op = max(0.25, min(1.0, float(cfg.get("mask_bg_opacity") if cfg.get("mask_bg_opacity") is not None else 0.85)))

    computed_rects: List[Tuple[int, int, int, int, Dict[str, Any]]] = []
    patch_rects: List[Tuple[int, int, int, int, int, int, Dict[str, Any]]] = []
    canvas_clean = canvas.copy() if (cover_mode == "patch_clone" and mode != "raw") else canvas
    fg_arr_rgb = None
    if cover_mode == "patch_clone" and active_boxes:
        try:
            import numpy as _np
            fg_arr_rgb = _np.asarray(fg_img)
        except Exception:
            fg_arr_rgb = None

    manual_px = cfg.get("patch_src_x_percent")
    manual_py = cfg.get("patch_src_y_percent")
    has_manual_patch = (
        manual_px is not None
        and manual_py is not None
        and float(manual_px) >= 0.0
        and float(manual_py) >= 0.0
        and (
            str(cfg.get("patch_src_mode") or "auto").strip().lower() == "manual"
            or (isinstance(override_cfg, dict) and "patch_src_x_percent" in override_cfg)
        )
    )

    for bx_item in active_boxes:
        bx_pct = float(bx_item.get("x_percent") if bx_item.get("x_percent") is not None else cfg.get("mask_x_percent") or 0.04)
        by_pct = float(bx_item.get("y_percent") if bx_item.get("y_percent") is not None else cfg.get("mask_y_percent") or 0.76)
        bw_pct = float(bx_item.get("width_percent") if bx_item.get("width_percent") is not None else cfg.get("mask_width_percent") or 0.92)
        bh_pct = float(bx_item.get("height_percent") if bx_item.get("height_percent") is not None else cfg.get("mask_height_percent") or 0.08)

        px_item = bx_item.get("patch_src_x_percent")
        py_item = bx_item.get("patch_src_y_percent")
        if has_manual_patch:
            eff_px, eff_py = float(manual_px), float(manual_py)
        elif px_item is not None and py_item is not None and float(px_item) >= 0.0 and float(py_item) >= 0.0:
            eff_px, eff_py = float(px_item), float(py_item)
        elif cover_mode == "patch_clone" and str(bx_item.get("region") or "") != "split_outro":
            from .subtitle_detector import pick_clean_patch_source_for_box
            eff_px, eff_py = pick_clean_patch_source_for_box(fg_arr_rgb, bx_item, avoid_boxes=active_boxes)
        else:
            eff_px, eff_py = None, None

        if mode == "raw":
            rx1 = max(0, int(round(fg_x0 + fg_w * bx_pct)))
            ry1 = max(0, int(round(fg_y0 + fg_h * by_pct)))
            rw_b = max(16, min(out_w - rx1, int(round(fg_w * bw_pct))))
            rh_b = max(12, min(out_h - ry1, int(round(fg_h * bh_pct))))
            computed_rects.append((rx1, ry1, rw_b, rh_b, bx_item))
            if cover_mode == "patch_clone" and str(bx_item.get("region") or "") != "split_outro":
                sx1, sy1 = reup_pipeline._compute_patch_source_rect(
                    fg_img.width, fg_img.height, out_w, out_h, frame_mode, 1.0,
                    rx1, ry1, rw_b, rh_b,
                    patch_src_x_percent=eff_px, patch_src_y_percent=eff_py, mirror_video=False,
                )
                patch_rects.append((rx1, ry1, rw_b, rh_b, sx1, sy1, bx_item))
        else:
            rx1, ry1, rw_b, rh_b = reup_pipeline._compute_subtitle_mask_rect(
                fg_img.width, fg_img.height, out_w, out_h, frame_mode,
                crop_ratio, by_pct, bh_pct,
                mask_x_percent=bx_pct, mask_width_percent=bw_pct,
                mirror_video=mirror_video,
            )
            rx1 = max(0, min(out_w - 4, rx1 & ~1))
            ry1 = max(0, min(out_h - 4, ry1 & ~1))
            rw_b = max(4, min(out_w - rx1, rw_b & ~1))
            rh_b = max(4, min(out_h - ry1, rh_b & ~1))
            computed_rects.append((rx1, ry1, rw_b, rh_b, bx_item))

            if cover_mode == "patch_clone" and str(bx_item.get("region") or "") != "split_outro":
                sx1, sy1 = reup_pipeline._compute_patch_source_rect(
                    fg_img.width, fg_img.height, out_w, out_h, frame_mode, crop_ratio,
                    rx1, ry1, rw_b, rh_b,
                    patch_src_x_percent=eff_px, patch_src_y_percent=eff_py, mirror_video=mirror_video,
                )
                covered = canvas_clean.crop((sx1, sy1, sx1 + rw_b, sy1 + rh_b))
                eff_feather = max(6, min(feather_px, 16))
                alpha = reup_pipeline._build_feathered_alpha_mask_image(rw_b, rh_b, eff_feather)
                canvas.paste(covered, (rx1, ry1), alpha)
                patch_rects.append((rx1, ry1, rw_b, rh_b, sx1, sy1, bx_item))
            else:
                patch = canvas.crop((rx1, ry1, rx1 + rw_b, ry1 + rh_b))
                if cover_mode == "solid_box":
                    solid = Image.new("RGB", (rw_b, rh_b), (242, 245, 248))
                    covered = Image.blend(patch, solid, solid_op)
                else:
                    rad = max(4.0, min(26.0, float(blur_str) * 0.72))
                    covered = patch.filter(ImageFilter.GaussianBlur(radius=rad))
                    if cover_mode == "frosted_white":
                        white_tint = Image.new("RGB", (rw_b, rh_b), (255, 255, 255))
                        covered = Image.blend(covered, white_tint, frost_op)
                alpha = reup_pipeline._build_feathered_alpha_mask_image(rw_b, rh_b, feather_px)
                canvas.paste(covered, (rx1, ry1), alpha)

    if mode == "full":
        _draw_wysiwyg_watermark(canvas, job, cfg)

        if bool(cfg.get("subtitles_enabled", True)):
            font_sz = max(24, min(96, int(cfg.get("subtitle_font_size") or 44)))
            max_chars = max(14, min(46, int(cfg.get("subtitle_max_chars_per_line") or 28)))
            sub_pos_mode = str(cfg.get("subtitle_position_mode") or "auto_by_aspect")
            sub_y_pct = float(cfg.get("subtitle_y_percent") if cfg.get("subtitle_y_percent") is not None else 0.76)
            sub_color = str(cfg.get("subtitle_color") or "#FFFFFF").strip()
            eff_layout = reup_pipeline.compute_effective_subtitle_layout(
                fg_img.width, fg_img.height, out_w, out_h,
                frame_mode=frame_mode,
                crop_ratio=crop_ratio,
                subtitle_position_mode=sub_pos_mode,
                subtitle_y_percent=sub_y_pct,
                mask_boxes=active_boxes or job.get("mask_boxes") or [],
                mirror_video=mirror_video,
                subtitle_font_size=font_sz,
            )
            eff_y_pct = float(eff_layout.get("subtitle_y_percent") or sub_y_pct)
            lines = _resolve_wysiwyg_sample_vi_text(
                job, sample_time, max_chars, str(cfg.get("subtitle_display_mode") or "progressive_1line")
            )
            ass_font = _resolve_wysiwyg_ass_font(font_sz)
            rgb_hex = sub_color.lstrip("#")
            try:
                fill_rgb = tuple(int(rgb_hex[i:i + 2], 16) for i in (0, 2, 4)) if len(rgb_hex) == 6 else (255, 255, 255)
            except ValueError:
                fill_rgb = (255, 255, 255)

            sub_overlay = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
            sdraw = ImageDraw.Draw(sub_overlay)
            text_block = "\n".join(lines)
            y_center = max(font_sz + 16, min(out_h - font_sz - 16, int(round(eff_y_pct * out_h))))
            sdraw.multiline_text(
                (out_w // 2 + 2, y_center + 2),
                text_block,
                font=ass_font,
                anchor="mm",
                align="center",
                spacing=8,
                fill=(0, 0, 0, 175),
                stroke_width=4,
                stroke_fill=(0, 0, 0, 175),
            )
            sdraw.multiline_text(
                (out_w // 2, y_center),
                text_block,
                font=ass_font,
                anchor="mm",
                align="center",
                spacing=8,
                fill=(fill_rgb[0], fill_rgb[1], fill_rgb[2], 255),
                stroke_width=4,
                stroke_fill=(0, 0, 0, 255),
            )
            canvas = Image.alpha_composite(canvas.convert("RGBA"), sub_overlay).convert("RGB")

    if show_ocr_boxes and (computed_rects or (sample_obj and sample_obj.get("boxes"))):
        bdraw = ImageDraw.Draw(canvas)
        badge_font = _resolve_wysiwyg_ass_font(22)
        if patch_rects:
            for rx1, ry1, rw_b, rh_b, sx1, sy1, meta in patch_rects:
                # Khung Trắng (source clean patch) + Khung Đỏ (target subtitle area) + connector
                bdraw.rectangle([sx1, sy1, sx1 + rw_b, sy1 + rh_b], outline=(20, 20, 20), width=6)
                bdraw.rectangle([sx1, sy1, sx1 + rw_b, sy1 + rh_b], outline=(255, 255, 255), width=3)
                w_lbl = "Khung trang • Nen cat"
                w_bb = bdraw.textbbox((0, 0), w_lbl, font=badge_font)
                w_bw = max(180, (w_bb[2] - w_bb[0]) + 16)
                bdraw.rectangle([sx1, max(0, sy1 - 30), min(out_w, sx1 + w_bw), sy1], fill=(245, 245, 245))
                bdraw.text((sx1 + 6, max(2, sy1 - 27)), w_lbl, font=badge_font, fill=(15, 23, 42))
                bdraw.rectangle([rx1, ry1, rx1 + rw_b, ry1 + rh_b], outline=(239, 68, 68), width=4)
                r_lbl = "Khung do • De sub"
                r_bb = bdraw.textbbox((0, 0), r_lbl, font=badge_font)
                r_bw = max(170, (r_bb[2] - r_bb[0]) + 16)
                bdraw.rectangle([rx1, max(0, ry1 - 30), min(out_w, rx1 + r_bw), ry1], fill=(127, 29, 29))
                bdraw.text((rx1 + 6, max(2, ry1 - 27)), r_lbl, font=badge_font, fill=(255, 230, 230))
                bdraw.line([(sx1 + rw_b // 2, sy1 + rh_b // 2), (rx1 + rw_b // 2, ry1 + rh_b // 2)], fill=(255, 255, 255), width=2)
        else:
            for rx1, ry1, rw_b, rh_b, meta in computed_rects:
                bdraw.rectangle([rx1, ry1, rx1 + rw_b, ry1 + rh_b], outline=(16, 235, 145), width=4)
                lbl = f"OCR y={float(meta.get('y_percent') or 0):.2f} h={float(meta.get('height_percent') or 0):.2f}"
                bdraw.rectangle([rx1, max(0, ry1 - 28), min(out_w, rx1 + 235), ry1], fill=(10, 25, 20))
                bdraw.text((rx1 + 6, max(2, ry1 - 25)), lbl, font=badge_font, fill=(52, 255, 170))
        if mode != "raw" and sample_obj and isinstance(sample_obj.get("boxes"), list):
            for sbox in sample_obj["boxes"]:
                if not isinstance(sbox, dict):
                    continue
                sx, sy, sw_b, sh_b = reup_pipeline._compute_subtitle_mask_rect(
                    fg_img.width, fg_img.height, out_w, out_h, frame_mode,
                    crop_ratio,
                    float(sbox.get("y_percent") or 0.76),
                    float(sbox.get("height_percent") or 0.08),
                    mask_x_percent=float(sbox.get("x_percent") or 0.04),
                    mask_width_percent=float(sbox.get("width_percent") or 0.92),
                    mirror_video=mirror_video,
                )
                bdraw.rectangle([sx, sy, sx + sw_b, sy + sh_b], outline=(251, 191, 36), width=2)

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=91, subsampling=0)
    return buf.getvalue()
