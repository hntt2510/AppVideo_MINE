"""Tests for Early OCR Preview right after download and per-video `🔍 Check OCR` checkpoint."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(SRC_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import app_ui
import reup_pipeline
import reup_studio
import reup_studio.subtitle_detector as sub_det
from creator_reup.storage import CreatorReupStore


def _make_fake_mp4(path: Path) -> Path:
    import subprocess
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        res = subprocess.run(
            [
                reup_pipeline.get_ffmpeg_exe(),
                "-y",
                "-nostdin",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=160x284:d=0.4",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(path),
            ],
            capture_output=True,
            timeout=15,
        )
        if res.returncode == 0 and path.is_file() and path.stat().st_size > 200:
            return path
    except Exception:
        pass
    header = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
    path.write_bytes(header + (b"\x00" * 70000))
    return path


def _make_fake_jpg(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xd8\xff\xe0" + (b"\x11" * 1200) + b"\xff\xd9")
    return path


def _install_stage1_mocks(monkeypatch, tmp_path: Path, calls: dict):
    fake_src = _make_fake_mp4(tmp_path / "seed_source.mp4")

    def fake_download(url, work_dir, **kwargs):
        calls["download"] = calls.get("download", 0) + 1
        dst = Path(work_dir) / "source.mp4"
        dst.write_bytes(fake_src.read_bytes())
        return str(dst)

    def fake_probe(vpath):
        return {"width": 1080, "height": 1920, "duration": 20.0, "has_audio": True}

    def fake_extract_preview(ffmpeg_exe, source_video, out_jpg, duration_sec):
        calls["preview"] = calls.get("preview", 0) + 1
        _make_fake_jpg(Path(out_jpg))
        return str(out_jpg)

    def fake_detect_band(video_path, work_dir, **kwargs):
        calls["ocr"] = calls.get("ocr", 0) + 1
        s0 = _make_fake_jpg(Path(work_dir) / "ocr_samples" / "sample_0.jpg")
        s1 = _make_fake_jpg(Path(work_dir) / "ocr_samples" / "sample_1.jpg")
        box1 = {
            "x_percent": 0.16,
            "y_percent": 0.76,
            "width_percent": 0.68,
            "height_percent": 0.062,
            "region": "bottom_sub",
            "line_count": 1,
            "sample_text": "当女生真正开始",
            "confidence": 0.94,
        }
        box2 = {
            "x_percent": 0.10,
            "y_percent": 0.71,
            "width_percent": 0.80,
            "height_percent": 0.118,
            "region": "bottom_sub",
            "line_count": 2,
            "sample_text": "第一行字幕\n第二行字幕",
            "confidence": 0.91,
        }
        return {
            "detected": True,
            "source": "easyocr",
            "mask_y_percent": 0.76,
            "mask_height_percent": 0.062,
            "mask_boxes": [box1],
            "dynamic_mask_tracks": [
                {"start_sec": 1.0, "end_sec": 4.0, **box1},
                {"start_sec": 6.0, "end_sec": 9.5, **box2},
            ],
            "ocr_sample_frames": [
                {
                    "idx": 0,
                    "time_sec": 2.5,
                    "file_path": str(s0),
                    "file_name": "sample_0.jpg",
                    "line_count": 1,
                    "sample_text": "当女生真正开始",
                    "mask_boxes": [box1],
                },
                {
                    "idx": 1,
                    "time_sec": 7.75,
                    "file_path": str(s1),
                    "file_name": "sample_1.jpg",
                    "line_count": 2,
                    "sample_text": "第一行字幕",
                    "mask_boxes": [box2],
                },
            ],
            "ignored_watermarks_count": 1,
        }

    def fake_extract_script(source_video, work_dir, **kwargs):
        calls["script"] = calls.get("script", 0) + 1
        return {
            "video_title": "Khi con gái bắt đầu nghiêm túc",
            "video_caption": "Caption test cực cuốn",
            "hashtags": "#reup #shorts",
            "story_context": "lifestyle",
            "bgm_mood": ["chill"],
            "bgm_reason": "test",
            "original_audio_wav": "",
            "segments": [
                {"start_ms": 1000, "end_ms": 3800, "original_text": "当女生真正开始", "vi_text": "Khi con gái thực sự bắt đầu"},
            ],
        }

    monkeypatch.setattr(reup_pipeline, "download_video_from_url", fake_download)
    monkeypatch.setattr(reup_pipeline, "_find_cached_source_for_url", lambda _u: None)
    monkeypatch.setattr(reup_pipeline, "_save_cached_source_for_url", lambda *a, **k: None)
    monkeypatch.setattr(reup_pipeline, "probe_video_info", fake_probe)
    monkeypatch.setattr(reup_studio.service, "_extract_preview_frame", fake_extract_preview)
    monkeypatch.setattr(sub_det, "detect_subtitle_band", fake_detect_band)
    monkeypatch.setattr(reup_pipeline, "extract_and_translate_segments", fake_extract_script)


def test_untagged_job_scans_early_ocr_once_and_runs_without_pausing(tmp_path, monkeypatch):
    work_root = tmp_path / "jobs"
    calls: dict = {}
    _install_stage1_mocks(monkeypatch, tmp_path, calls)

    job = reup_studio.create_job(
        "https://www.douyin.com/video/7700000000000000001",
        require_ocr_check=False,
        settings_snapshot={"mask_old_sub": True, "mask_mode": "auto_ocr", "subtitle_cover_mode": "frosted_white"},
        work_root=work_root,
    )
    res = reup_studio.run_prepare_stage(job["job_id"], work_root=work_root)

    assert res["status"] == "ready_for_edit"
    assert calls.get("download") == 1
    assert calls.get("ocr") == 1  # Scanned once right after download, NOT rescanned after script!
    assert calls.get("script") == 1
    assert os.path.isfile(res["preview_frame"])
    assert len(res["ocr_sample_frames"]) == 2
    assert len(res["dynamic_mask_tracks"]) == 2


def test_disabled_mask_or_manual_mode_skips_ocr_completely_when_untagged(tmp_path, monkeypatch):
    work_root = tmp_path / "jobs_no_ocr"
    calls: dict = {}
    _install_stage1_mocks(monkeypatch, tmp_path, calls)

    j_none = reup_studio.create_job(
        "https://www.douyin.com/video/7700000000000000002",
        require_ocr_check=False,
        settings_snapshot={"mask_old_sub": True, "mask_mode": "auto_ocr", "subtitle_cover_mode": "none"},
        work_root=work_root,
    )
    res_none = reup_studio.run_prepare_stage(j_none["job_id"], work_root=work_root)
    assert res_none["status"] == "ready_for_edit"
    assert calls.get("ocr", 0) == 0

    j_manual = reup_studio.create_job(
        "https://www.douyin.com/video/7700000000000000003",
        require_ocr_check=False,
        mask_mode="manual",
        settings_snapshot={"mask_old_sub": True, "mask_mode": "manual", "subtitle_cover_mode": "frosted_white"},
        work_root=work_root,
    )
    res_manual = reup_studio.run_prepare_stage(j_manual["job_id"], work_root=work_root)
    assert res_manual["status"] == "ready_for_edit"
    assert calls.get("ocr", 0) == 0


def test_tagged_check_ocr_job_pauses_before_script_and_resumes_on_approve(tmp_path, monkeypatch):
    work_root = tmp_path / "jobs_checkpoint"
    monkeypatch.setattr(reup_studio.job_store, "DEFAULT_REUP_WORK_DIR", work_root)
    calls: dict = {}
    _install_stage1_mocks(monkeypatch, tmp_path, calls)

    store = CreatorReupStore(data_dir=str(tmp_path / "cr_store"))
    vk = "douyin:7700000000000000004"
    url = "https://www.douyin.com/video/7700000000000000004"
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO creator_videos (
                video_key, source_platform, source_video_id, creator_key, creator_id,
                video_url, canonical_url, target_profile_slug, filter_status, passed_filter,
                rights_status, dedup_status, first_seen_at, last_seen_at, raw_json
            ) VALUES (?, 'douyin', '7700000000000000004', 'douyin:c1', 'c1',
                      ?, ?, 'san_anh_bo_bien', 'passed', 1,
                      'approved_for_reup', 'new', '2026-12-14T00:00:00Z', '2026-12-14T00:00:00Z', '{}')
            """,
            (vk, url, url),
        )
        conn.commit()

    tag_res = store.set_videos_ocr_check([vk], required=True)
    assert tag_res["updated"] == 1
    assert store.query_videos()[0]["ocr_check_required"] is True

    claimed, blocked = store.claim_and_create_reup_jobs([vk], config={"voice": "capcut:BV075_streaming"})
    assert not blocked and len(claimed) == 1
    c_job_id = claimed[0]["job_id"]
    ok_start, _, _ = store.reverify_and_start_job(c_job_id)
    assert ok_start

    job = reup_studio.create_job(
        url,
        creator_video_key=vk,
        creator_job_id=c_job_id,
        require_ocr_check=True,
        settings_snapshot={"mask_old_sub": True, "mask_mode": "auto_ocr", "subtitle_cover_mode": "frosted_white"},
        work_root=work_root,
    )

    paused = reup_studio.run_prepare_stage(job["job_id"], work_root=work_root, creator_store=store)
    assert paused["status"] == "waiting_ocr_review"
    assert paused["step"] == "waiting_ocr_review"
    assert calls.get("download") == 1
    assert calls.get("ocr") == 1
    assert calls.get("script", 0) == 0  # Must NOT transcribe/translate before user approves OCR!
    assert len(paused["ocr_sample_frames"]) == 2

    # Flask preview_frame endpoint serves both default preview and ?sample=1
    client = app_ui.app.test_client()
    r0 = client.get(f"/api/reup/jobs/{job['job_id']}/preview_frame")
    r1 = client.get(f"/api/reup/jobs/{job['job_id']}/preview_frame?sample=1")
    assert r0.status_code == 200 and r0.mimetype == "image/jpeg"
    assert r1.status_code == 200 and r1.mimetype == "image/jpeg"

    # Restart recovery must NOT mark waiting_ocr_review jobs as failed or interrupted!
    rec_studio = reup_studio.recover_orphaned_jobs(work_root=work_root)
    assert job["job_id"] not in rec_studio["recovered_ids"]
    assert store.recover_interrupted_jobs() == 0
    assert reup_studio.get_job(job["job_id"], work_root=work_root)["status"] == "waiting_ocr_review"

    # Mock Stage 2 render so approve_ocr_and_continue(async_exec=False) completes end-to-end
    final_dir = tmp_path / "final_out"
    monkeypatch.setattr(reup_pipeline, "FINAL_DIR", str(final_dir))
    monkeypatch.setattr(
        reup_pipeline,
        "scale_timeline_for_video_speed",
        lambda segs, boxes, duration_sec=0.0, original_audio_wav="", **kw: (segs, boxes, duration_sec or 20.0, original_audio_wav),
    )
    monkeypatch.setattr(
        reup_pipeline,
        "synthesize_reup_tts",
        lambda segs, work_dir, **kw: [{**s, "audio_path": "", "tts_duration_ms": 1500} for s in segs],
    )
    monkeypatch.setattr(reup_pipeline, "resolve_reup_memes", lambda *a, **k: [])
    monkeypatch.setattr(reup_pipeline, "mix_reup_audio", lambda *a, **k: None)
    monkeypatch.setattr(reup_pipeline, "write_reup_ass_subtitles", lambda *a, **k: None)
    monkeypatch.setattr(
        reup_pipeline,
        "render_reup_video",
        lambda **kw: str(_make_fake_mp4(Path(kw["output_mp4"]))),
    )

    approved = reup_studio.approve_ocr_and_continue(
        job["job_id"],
        disable_mask=True,
        auto_render=True,
        async_exec=False,
        work_root=work_root,
        creator_store=store,
    )
    assert approved["ok"] is True
    done_job = reup_studio.get_job(job["job_id"], work_root=work_root)
    assert done_job["status"] == "done"
    assert done_job["ocr_reviewed"] is True
    assert done_job["settings_snapshot"]["mask_old_sub"] is False
    assert done_job["settings_snapshot"]["subtitle_cover_mode"] == "none"
    assert calls.get("ocr") == 1  # Still 1: never rescanned after user approval
    assert calls.get("script") == 1

    # Creator store job must automatically transition to completed -> duplicate_processed
    c_jobs = store.list_reup_jobs()
    assert c_jobs[0]["status"] == "completed"
    assert store.query_videos(dedup_status="duplicate_processed")[0]["video_key"] == vk


def test_api_endpoints_toggle_ocr_check_and_delete_waiting_unlocks_dedup(tmp_path, monkeypatch):
    work_root = tmp_path / "jobs_api"
    monkeypatch.setattr(reup_studio.job_store, "DEFAULT_REUP_WORK_DIR", work_root)

    store = CreatorReupStore(data_dir=str(tmp_path / "cr_api"))
    monkeypatch.setattr(app_ui, "get_creator_reup_runtime", lambda: {"store": store})
    vk = "douyin:7700000000000000099"
    url = "https://www.douyin.com/video/7700000000000000099"
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO creator_videos (
                video_key, source_platform, source_video_id, creator_key, creator_id,
                video_url, canonical_url, target_profile_slug, dedup_status, matched_job_id,
                first_seen_at, last_seen_at, raw_json
            ) VALUES (?, 'douyin', '7700000000000000099', 'douyin:c2', 'c2',
                      ?, ?, 'nghien_sach', 'duplicate_in_queue', 'crjob_wait_99',
                      '2026-12-14T00:00:00Z', '2026-12-14T00:00:00Z', '{}')
            """,
            (vk, url, url),
        )
        conn.execute(
            """
            INSERT INTO creator_reup_jobs (
                job_id, video_key, source_platform, source_video_id,
                source_url, canonical_url, status, job_stage, created_at, updated_at
            ) VALUES ('crjob_wait_99', ?, 'douyin', '7700000000000000099',
                      ?, ?, 'running', 'waiting_ocr_review', '2026-12-14T00:00:00Z', '2026-12-14T00:00:00Z')
            """,
            (vk, url, url),
        )
        conn.commit()

    client = app_ui.app.test_client()
    r_tag = client.post("/api/creator_reup/videos/ocr_check", json={"video_keys": [vk], "ocr_check_required": True})
    assert r_tag.status_code == 200 and r_tag.get_json()["ocr_check_required"] is True

    j = reup_studio.create_job(
        url,
        creator_video_key=vk,
        creator_job_id="crjob_wait_99",
        require_ocr_check=False,
        work_root=work_root,
    )
    r_qtag = client.put(f"/api/reup/jobs/{j['job_id']}/ocr_check", json={"require_ocr_check": True})
    assert r_qtag.status_code == 200 and r_qtag.get_json()["job"]["require_ocr_check"] is True

    # Pause job at waiting_ocr_review, then delete it -> must cancel crjob_wait_99 and unlock dedup back to 'new'
    reup_studio.update_job(j["job_id"], {"status": "waiting_ocr_review", "step": "waiting_ocr_review"}, work_root=work_root)
    r_del = client.delete(f"/api/reup/jobs/{j['job_id']}")
    assert r_del.status_code == 200 and r_del.get_json()["success"] is True

    vids = store.query_videos(dedup_status="new")
    assert len(vids) == 1 and vids[0]["video_key"] == vk
    assert store.list_reup_jobs()[0]["status"] == "cancelled"
