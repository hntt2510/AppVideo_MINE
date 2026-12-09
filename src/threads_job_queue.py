"""Parallel Multi-Thread Batch Render Queue for Threads Studio.

Runs up to `max_workers` (1-3) Threads video pipelines concurrently, giving each
job an isolated working directory (`output/threads_jobs/<job_id>/`) so card PNGs,
TTS audio files, and temporary backgrounds never collide across threads.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parents[1]
JOBS_STORE_PATH = BASE_DIR / "data" / "threads_jobs.json"
JOBS_WORK_ROOT = BASE_DIR / "output" / "threads_jobs"

_LOCK = threading.Lock()
_EXECUTOR: Optional[concurrent.futures.ThreadPoolExecutor] = None
_MAX_WORKERS = 2


def _ensure_executor(max_workers: Optional[int] = None) -> concurrent.futures.ThreadPoolExecutor:
    global _EXECUTOR, _MAX_WORKERS
    if max_workers is not None:
        n = max(1, min(3, int(max_workers)))
        if n != _MAX_WORKERS and _EXECUTOR is not None:
            _EXECUTOR.shutdown(wait=False)
            _EXECUTOR = None
        _MAX_WORKERS = n
    if _EXECUTOR is None:
        _EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=_MAX_WORKERS, thread_name_prefix="threads-worker")
    return _EXECUTOR


def _load_jobs() -> List[Dict[str, Any]]:
    if not JOBS_STORE_PATH.is_file():
        return []
    try:
        data = json.loads(JOBS_STORE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_jobs(jobs: List[Dict[str, Any]]) -> None:
    JOBS_STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    JOBS_STORE_PATH.write_text(json.dumps(jobs[:80], ensure_ascii=False, indent=2), encoding="utf-8")


def _update_job(job_id: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    with _LOCK:
        jobs = _load_jobs()
        for j in jobs:
            if j.get("job_id") == job_id:
                j.update(patch)
                j["updated_at"] = datetime.now().isoformat()
                _save_jobs(jobs)
                return dict(j)
    return None


def list_jobs() -> List[Dict[str, Any]]:
    with _LOCK:
        return _load_jobs()


def cancel_job(job_id: str) -> bool:
    with _LOCK:
        jobs = _load_jobs()
        for j in jobs:
            if j.get("job_id") == job_id and j.get("status") in ("queued", "running"):
                j["status"] = "cancelled"
                j["message"] = "Đã yêu cầu hủy job."
                j["updated_at"] = datetime.now().isoformat()
                _save_jobs(jobs)
                return True
    return False


def delete_job(job_id: str) -> bool:
    with _LOCK:
        jobs = _load_jobs()
        new_jobs = [j for j in jobs if j.get("job_id") != job_id]
        if len(new_jobs) != len(jobs):
            _save_jobs(new_jobs)
            return True
    return False


def _dict_to_post_ns(item: Dict[str, Any]) -> SimpleNamespace:
    comments_ns: List[SimpleNamespace] = []
    for idx, c in enumerate(item.get("comments") or [], 1):
        if isinstance(c, dict) and c.get("selected", True) is False:
            continue
        if isinstance(c, dict):
            comments_ns.append(SimpleNamespace(
                username=str(c.get("username") or f"user_{idx}"),
                content=str(c.get("content") or ""),
                avatar_color=str(c.get("avatar_color") or "#4f46e5"),
                is_verified=bool(c.get("is_verified", False)),
                likes=int(c.get("likes") or 0),
                emotion=str(c.get("emotion") or "funny"),
                sfx=str(c.get("sfx") or "none"),
                meme_file=str(c.get("meme_file") or ""),
                avatar_url=str(c.get("avatar_url") or c.get("avatar_path") or ""),
                reply_to=str(c.get("reply_to") or ""),
                voice_id=str(c.get("voice_id") or ""),
                rate_offset=str(c.get("rate_offset") or ""),
                pitch_offset=str(c.get("pitch_offset") or ""),
                pause_before_ms=int(c.get("pause_before_ms") or 1000),
                pause_after_ms=int(c.get("pause_after_ms") or 120),
                camera_motion=str(c.get("camera_motion") or "none"),
            ))
    return SimpleNamespace(
        username=str(item.get("username") or item.get("author") or "threads_story"),
        content=str(item.get("content") or item.get("summary_vi") or ""),
        avatar_color=str(item.get("avatar_color") or "#111111"),
        is_verified=bool(item.get("is_verified", False)),
        likes=int(item.get("likes") or 0),
        platform=str(item.get("platform") or "threads"),
        video_title=str(item.get("video_title") or item.get("title") or ""),
        cta_question=str(item.get("cta_question") or "Còn bạn thì sao?"),
        avatar_url=str(item.get("avatar_url") or item.get("avatar_path") or ""),
        meme_file=str(item.get("meme_file") or ""),
        voice_id=str(item.get("voice_id") or ""),
        rate_offset=str(item.get("rate_offset") or ""),
        pitch_offset=str(item.get("pitch_offset") or ""),
        enable_illustration=bool(item.get("enable_illustration", False)),
        illustration_path=str(item.get("illustration_path") or ""),
        visual_proof_placement=str(item.get("visual_proof_placement") or "none"),
        sentence_reveal_mode=str(item.get("sentence_reveal_mode") or "standard_full"),
        comments=comments_ns,
    )


def _run_single_job(job_id: str, payload: Dict[str, Any], settings: Dict[str, Any], runner_fn: Optional[Callable] = None):
    cur = next((j for j in list_jobs() if j.get("job_id") == job_id), None)
    if cur and cur.get("status") == "cancelled":
        return

    work_dir = str(JOBS_WORK_ROOT / job_id)
    os.makedirs(work_dir, exist_ok=True)
    _update_job(job_id, {"status": "running", "progress": 10, "message": "Đang khởi tạo thẻ & giọng đọc..."})

    try:
        if runner_fn is not None:
            out_video = runner_fn(job_id, payload, settings, work_dir)
        else:
            import importlib.util
            p = BASE_DIR / "src" / "05_pipeline.py"
            spec = importlib.util.spec_from_file_location("pipeline_worker", str(p))
            pipeline_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(pipeline_mod)

            post_obj = _dict_to_post_ns(payload)
            raw_bgm_vol = settings.get("bgm_volume")
            bgm_vol = (float(raw_bgm_vol) / 100.0) if raw_bgm_vol is not None else None
            raw_meme_vol = settings.get("meme_volume")
            meme_vol = (float(raw_meme_vol) / 100.0) if raw_meme_vol is not None else 0.30

            def _cb(msg: str, pct: Optional[int] = None):
                patch: Dict[str, Any] = {"message": msg}
                if pct is not None:
                    patch["progress"] = max(10, min(95, int(pct)))
                _update_job(job_id, patch)

            out_video = pipeline_mod.run_pipeline(
                post_obj,
                bg_mode=settings.get("bg_mode", "auto"),
                card_theme=settings.get("card_theme", "light"),
                reset_tracker=False,
                layout_preset=settings.get("layout_preset", "threads_split_meme"),
                bgm_choice=settings.get("bgm_choice", "gentle_piano_satie.mp3"),
                bgm_volume=bgm_vol,
                meme_volume=meme_vol,
                platform=settings.get("platform", "threads"),
                work_dir=work_dir,
                progress_cb=_cb,
                profile_slug=str(settings.get("profile_slug") or payload.get("profile_slug") or "default"),
            )

        rel_video = ""
        if out_video:
            final_root = str((BASE_DIR / "output" / "final").resolve())
            abs_out = os.path.abspath(str(out_video))
            if abs_out.startswith(final_root):
                rel_video = os.path.relpath(abs_out, final_root).replace("\\", "/")
            else:
                rel_video = os.path.basename(abs_out)

        _update_job(job_id, {
            "status": "done",
            "progress": 100,
            "message": "Hoàn thành xuất video!",
            "output_video": rel_video,
        })
    except Exception as exc:
        _update_job(job_id, {
            "status": "error",
            "message": f"Lỗi render: {exc}",
        })


def enqueue_jobs(
    posts: List[Dict[str, Any]],
    settings: Optional[Dict[str, Any]] = None,
    *,
    max_workers: int = 2,
    runner_fn: Optional[Callable] = None,
) -> List[Dict[str, Any]]:
    """Enqueue 1 or more Threads posts into the parallel ThreadPoolExecutor queue."""
    executor = _ensure_executor(max_workers)
    cfg = dict(settings or {})
    created: List[Dict[str, Any]] = []

    with _LOCK:
        jobs = _load_jobs()
        for item in posts:
            job_id = f"th_{int(time.time())}_{uuid.uuid4().hex[:6]}"
            raw_title = str(item.get("video_title") or item.get("title") or item.get("content") or "Threads Story").strip()
            job_rec = {
                "job_id": job_id,
                "title": raw_title[:70],
                "username": str(item.get("username") or item.get("author") or "threads"),
                "status": "queued",
                "progress": 0,
                "message": "Đang chờ trong hàng đợi...",
                "output_video": "",
                "created_at": datetime.now().isoformat(),
                "updated_at": datetime.now().isoformat(),
            }
            jobs.insert(0, job_rec)
            created.append((job_rec, dict(item)))
        _save_jobs(jobs)

    for job_rec, item in created:
        executor.submit(_run_single_job, job_rec["job_id"], item, cfg, runner_fn)

    return [j for j, _ in created]
