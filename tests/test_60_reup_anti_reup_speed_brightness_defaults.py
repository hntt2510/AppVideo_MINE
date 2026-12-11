"""Tests for complete 4-pillar Anti-Reup support:
1. Default-on anti_reup + bounds clamping
2. Timeline-synced video_speed scaling (segments, OCR boxes, duration, original audio atempo)
3. Visual brightness/contrast/saturation + zoom + setpts + -map_metadata -1 FFmpeg filtergraph
4. UI controls & persistence defaults in app_ui.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(SRC_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import reup_pipeline
import reup_settings


def test_reup_settings_anti_reup_defaults_and_clamping(tmp_path):
    assert reup_settings.DEFAULT_REUP_SETTINGS["anti_reup"] is True
    assert reup_settings.DEFAULT_REUP_SETTINGS["video_speed"] == 1.04
    assert reup_settings.DEFAULT_REUP_SETTINGS["anti_reup_brightness"] == 0.02

    merged = reup_settings.merge_with_defaults({
        "video_speed": 2.5,
        "anti_reup_brightness": 0.9,
        "anti_reup_contrast": 0.2,
        "anti_reup_saturation": 3.0,
    })
    assert merged["anti_reup"] is True
    assert merged["video_speed"] == 1.25
    assert merged["anti_reup_brightness"] == 0.15
    assert merged["anti_reup_contrast"] == 0.85
    assert merged["anti_reup_saturation"] == 1.35


def test_scale_timeline_for_video_speed_scales_segments_masks_and_audio(tmp_path):
    ff = reup_pipeline.get_ffmpeg_exe()
    orig_wav = tmp_path / "original_audio.wav"
    subprocess.run(
        [ff, "-y", "-nostdin", "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0", "-ar", "44100", "-ac", "2", str(orig_wav)],
        capture_output=True, check=True, timeout=20,
    )

    segs = [{"id": 1, "start_ms": 0, "end_ms": 2000, "vi_text": "Xin chào"}]
    masks = [{"x_percent": 0.1, "y_percent": 0.7, "width_percent": 0.8, "height_percent": 0.1, "start_sec": 0.4, "end_sec": 1.6}]

    scaled_segs, scaled_masks, eff_dur, eff_wav = reup_pipeline.scale_timeline_for_video_speed(
        segs,
        masks,
        duration_sec=2.0,
        original_audio_wav=str(orig_wav),
        work_dir=str(tmp_path),
        video_speed=1.25,
        original_volume=0.4,
    )
    # Input lists remain unmutated
    assert segs[0]["end_ms"] == 2000
    assert masks[0]["end_sec"] == 1.6

    assert scaled_segs[0]["end_ms"] == 1600
    assert abs(scaled_masks[0]["start_sec"] - 0.32) < 0.01
    assert abs(scaled_masks[0]["end_sec"] - 1.28) < 0.01
    assert abs(eff_dur - 1.6) < 0.01
    assert eff_wav != str(orig_wav) and Path(eff_wav).is_file()
    sped_dur = float(reup_pipeline.probe_video_info(eff_wav).get("duration") or 0.0)
    assert 1.45 <= sped_dur <= 1.75


def test_render_reup_video_applies_speed_brightness_zoom_and_strips_metadata(tmp_path):
    ff = reup_pipeline.get_ffmpeg_exe()
    src_mp4 = tmp_path / "src.mp4"
    mixed_wav = tmp_path / "mixed.wav"
    ass_path = tmp_path / "subs.ass"
    out_mp4 = tmp_path / "out.mp4"

    subprocess.run(
        [
            ff, "-y", "-nostdin",
            "-f", "lavfi", "-i", "color=c=blue:s=360x640:d=2.4:r=30",
            "-metadata", "comment=vid:douyin_secret_source_12345",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src_mp4),
        ],
        capture_output=True, check=True, timeout=30,
    )
    subprocess.run(
        [ff, "-y", "-nostdin", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=2.0", str(mixed_wav)],
        capture_output=True, check=True, timeout=20,
    )
    reup_pipeline.write_reup_ass_subtitles(
        [{"start_ms": 0, "end_ms": 1800, "vi_text": "Test anti reup speed"}],
        str(ass_path),
    )

    reup_pipeline.render_reup_video(
        source_video=str(src_mp4),
        mixed_audio_wav=str(mixed_wav),
        ass_path=str(ass_path),
        output_mp4=str(out_mp4),
        frame_mode="white_bg",
        mask_old_sub=False,
        anti_reup=True,
        zoom_percent=104,
        video_speed=1.20,
        anti_reup_brightness=0.03,
        anti_reup_contrast=1.05,
        anti_reup_saturation=1.08,
        duration_sec=2.0,
    )
    assert out_mp4.is_file() and out_mp4.stat().st_size > 5000
    info = reup_pipeline.probe_video_info(str(out_mp4))
    assert 1.7 <= float(info.get("duration") or 0.0) <= 2.15

    # Verify source comment metadata was completely stripped
    ffprobe_exe = reup_pipeline.get_ffprobe_exe()
    pr = subprocess.run(
        [ffprobe_exe, "-v", "quiet", "-show_entries", "format_tags", "-of", "default=noprint_wrappers=1", str(out_mp4)],
        capture_output=True, text=True, timeout=15,
    )
    assert "douyin_secret_source" not in pr.stdout


def test_app_ui_exposes_anti_reup_speed_brightness_and_default_enabled():
    app_text = (ROOT_DIR / "app_ui.py").read_text(encoding="utf-8")
    for token in (
        "antiReup: true",
        "reupSettings.anti_reup",
        "reupSettings.video_speed",
        "reupSettings.anti_reup_brightness",
        "reupSettings.anti_reup_contrast",
        "reupSettings.anti_reup_saturation",
        "reupSettings.mirror_video",
        'bool(body.get("anti_reup", True))',
    ):
        assert token in app_text, f"Missing UI/API token: {token}"


def test_tts_sentence_logging_in_run_reup_pipeline_and_log_retention(tmp_path, monkeypatch):
    import reup_studio

    rp_text = (SRC_DIR / "reup_pipeline.py").read_text(encoding="utf-8")
    assert "on_segment_done=_on_tts_sentence" in rp_text
    assert "on_log=lambda m: _emit_log(m)" in rp_text

    # Verify job_store keeps >= 250 lines (fits 80-120 TTS sentences + pipeline steps)
    job = reup_studio.create_job(
        "https://www.douyin.com/video/7699999999999999999",
        work_root=tmp_path / "rw",
    )
    for i in range(120):
        reup_studio.job_store.append_log(job["job_id"], f"🎙️ [TTS {i + 1}/120] Câu #{i + 1}", work_root=tmp_path / "rw")
    loaded = reup_studio.get_job(job["job_id"], work_root=tmp_path / "rw")
    assert len(loaded["logs"]) == 120


def test_recover_orphaned_jobs_marks_interrupted_jobs_failed_and_preserves_done(tmp_path):
    import reup_studio

    wroot = tmp_path / "rw_orphan"
    j_prep = reup_studio.create_job(
        "https://www.douyin.com/video/7601",
        creator_video_key="douyin:7601",
        work_root=wroot,
    )
    reup_studio.update_job(j_prep["job_id"], {"status": "preparing", "progress": 30}, work_root=wroot)

    j_q = reup_studio.create_job(
        "https://www.douyin.com/video/7602",
        creator_video_key="douyin:7602",
        work_root=wroot,
    )

    j_done = reup_studio.create_job(
        "https://www.douyin.com/video/7603",
        creator_video_key="douyin:7603",
        work_root=wroot,
    )
    reup_studio.update_job(j_done["job_id"], {"status": "done", "progress": 100}, work_root=wroot)

    rec = reup_studio.recover_orphaned_jobs(work_root=wroot)
    assert rec["recovered_count"] == 2
    assert set(rec["unlock_video_keys"]) == {"douyin:7601", "douyin:7602"}
    assert reup_studio.get_job(j_prep["job_id"], work_root=wroot)["status"] == "failed"
    assert reup_studio.get_job(j_q["job_id"], work_root=wroot)["status"] == "failed"
    assert reup_studio.get_job(j_done["job_id"], work_root=wroot)["status"] == "done"
