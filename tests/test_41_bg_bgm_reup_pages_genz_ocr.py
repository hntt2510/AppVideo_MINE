"""Regression & integration tests for:
1. Procedural background deletion & real Drive BG catalog (13 categories / tag randomization / short-clip looping)
2. Drive BGM manifest sync & tag:* random resolution + /api/bgm_list
3. Vietnamese Gen Z Reup TTS localization & profanity euphemisms + settings defaults
4. Multi-region AI OCR detection (Gemini Vision / EasyOCR / OpenCV-Pillow fallback) & FFmpeg multi-box filter + mirror mapping
5. Reup Editor Target Pages selection, lazy preview_frame extraction, Kho Reup Page bar, & HTML/JS contract
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
for p in (str(ROOT), str(SRC_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)


def test_procedural_background_files_deleted_and_bg_catalog_uses_real_drive_tags():
    import app_ui

    deleted_paths = [
        ROOT / "assets" / "backgrounds" / "infinity_base.mp4",
        ROOT / "assets" / "backgrounds" / "infinity_base_neon.mp4",
        ROOT / "assets" / "backgrounds" / "wireframe_grid_base.mp4",
        ROOT / "assets" / "satisfying" / "hypnotic" / "sacred_spiral.mp4",
        ROOT / "assets" / "satisfying" / "kinetic_sand" / "kinetic_sand_satisfying_loop.mp4",
        ROOT / "assets" / "satisfying" / "puzzle" / "hypnotic_kaleidoscope.mp4",
        ROOT / "assets" / "satisfying" / "puzzle" / "pendulum_wave.mp4",
        ROOT / "assets" / "satisfying" / "puzzle" / "sample_puzzle.mp4",
        ROOT / "assets" / "satisfying" / "food" / "sample_food.mp4",
    ]
    for p in deleted_paths:
        assert not p.exists(), f"Procedural video still exists: {p}"

    client = app_ui.app.test_client()
    r = client.get("/api/bg_catalog")
    assert r.status_code == 200
    data = r.get_json()
    assert data["success"] is True
    option_ids = {o["id"] for o in (data.get("options") or [])}

    for required_cat in (
        "auto",
        "random_gameplay",
        "random_all",
        "gameplay_minecraft",
        "gameplay_gta5",
        "gameplay_subway",
        "split_gameplay",
        "satisfying",
        "forest",
        "city",
        "cooking",
        "coffee",
        "ocean",
        "aerial",
        "abstract",
        "clouds",
    ):
        assert required_cat in option_ids, f"Missing Drive category {required_cat}"

    for banned_id in (
        "wireframe_grid",
        "kinetic_sand",
        "infinity_neon",
        "infinity_dark",
        "infinity_gold",
        "sacred_spiral",
        "kaleidoscope",
    ):
        assert banned_id not in option_ids, f"Banned procedural BG option present: {banned_id}"


def test_short_background_clip_loops_smoothly_to_target_duration(tmp_path):
    bg_audio = __import__("04_bg_audio")
    exe = bg_audio.get_ffmpeg_exe()

    short_src = tmp_path / "short_2s.mp4"
    out_mp4 = tmp_path / "looped_9s.mp4"
    subprocess.run(
        [
            exe, "-y", "-f", "lavfi", "-i", "color=c=0x224433:s=640x1136:r=25",
            "-t", "2.0", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(short_src),
        ],
        check=True,
        capture_output=True,
    )

    result_path = bg_audio.cut_background_video(9.0, str(out_mp4), bg_video_path=str(short_src))
    assert result_path == str(out_mp4)
    assert out_mp4.is_file() and out_mp4.stat().st_size > 10000
    dur = bg_audio.get_media_duration(str(out_mp4))
    assert dur >= 8.5, f"Expected looped clip >= 8.5s, got {dur:.2f}s"


def test_bgm_drive_sync_catalog_and_tag_random_resolution(tmp_path):
    import app_ui
    import bgm_drive_sync

    fake_manifest = {
        "updated_at": "2026-12-07T00:00:00Z",
        "items": [
            {"id": "f1", "filename": "bgm_funny_01.mp3", "name": "Clown Walk", "category": "funny", "duration_sec": 30, "drive_file_id": "id_f1", "tags": ["funny"]},
            {"id": "f2", "filename": "bgm_funny_02.mp3", "name": "Quack Jazz", "category": "funny", "duration_sec": 25, "drive_file_id": "id_f2", "tags": ["funny"]},
            {"id": "l1", "filename": "bgm_lofi_01.mp3", "name": "Rainy Desk", "category": "lofi", "duration_sec": 60, "drive_file_id": "id_l1", "tags": ["lofi"]},
        ],
    }

    def fake_dl(fid, dest, oauth_token=""):
        dest.write_bytes(b"ID3" + b"\x00" * 4096)
        return True

    bgm_dir = tmp_path / "bgm"
    bgm_dir.mkdir()
    with patch.object(bgm_drive_sync, "load_bgm_manifest", return_value=fake_manifest), \
         patch.object(bgm_drive_sync, "_download_bgm_file", side_effect=fake_dl), \
         patch.object(bgm_drive_sync.random, "choice", side_effect=lambda seq: seq[-1]):
        resolved = bgm_drive_sync.resolve_bgm_file("tag:funny", bgm_dir=bgm_dir)

    assert resolved is not None
    assert Path(resolved).name == "bgm_funny_02.mp3"
    assert Path(resolved).is_file()

    client = app_ui.app.test_client()
    r = client.get("/api/bgm_list")
    assert r.status_code == 200
    body = r.get_json()
    bgm_items = body.get("bgm_list") or []
    ids = {o["id"] for o in bgm_items}
    assert "random" in ids and "none" in ids
    assert any(i.startswith("tag:") for i in ids)


def test_genz_viet_reup_tts_localizer_and_settings_defaults(tmp_path):
    import reup_settings
    import reup_tts_localizer

    out1 = reup_tts_localizer.localize_text_for_reup_tts("Thằng này nó chửi địt con mẹ luôn [SFX] 10w 卧槽")
    assert "đinh công mệnh nó" in out1.lower()
    assert "ối giồi ôi" in out1.lower()
    assert "100 nghìn" in out1.lower()
    assert "[SFX]" not in out1
    assert "卧槽" not in out1

    out2 = reup_tts_localizer.localize_text_for_reup_tts("Đm cay thật sự luôn ấy")
    assert "giao phối với mẹ bạn" in out2.lower()

    out3 = reup_tts_localizer.localize_text_for_reup_tts("操你妈 thật sự luôn")
    assert "đinh công mệnh nó" in out3.lower()

    guide = reup_tts_localizer.build_genz_reup_prompt_guidelines("genz_viet")
    assert "TƯ DUY TRANSCREATION" in guide
    assert "đinh công mệnh nó" in guide
    assert "giao phối với mẹ bạn" in guide

    with patch.object(reup_settings, "DEFAULT_REUP_SETTINGS_PATH", tmp_path / "missing_settings.json"):
        defaults = reup_settings.load_reup_settings()
    assert defaults["mask_mode"] == "auto_ocr"
    assert defaults["translation_mode"] == "genz_viet"
    assert float(defaults["max_fit_speed"]) <= 1.4


def test_ai_ocr_multiregion_detection_and_ffmpeg_mask_mapping(tmp_path):
    import reup_pipeline
    from reup_studio import subtitle_detector

    bg_audio = __import__("04_bg_audio")
    exe = bg_audio.get_ffmpeg_exe()

    # Build a synthetic 2s video with bright text-like bars near top (10%) and bottom (80%)
    src_vid = tmp_path / "ocr_sample.mp4"
    subprocess.run(
        [
            exe, "-y", "-f", "lavfi", "-i", "color=c=0x111111:s=540x960:r=15",
            "-vf", "drawbox=x=50:y=90:w=440:h=70:color=white@0.95:t=fill,drawbox=x=50:y=760:w=440:h=80:color=white@0.95:t=fill",
            "-t", "2.0", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(src_vid),
        ],
        check=True,
        capture_output=True,
    )

    # 1. Mocked Gemini Vision multi-region response (top title + bottom sub)
    mock_gem = {
        "detected": True,
        "source": "gemini_vision",
        "mask_y_percent": 0.77,
        "mask_height_percent": 0.14,
        "mask_boxes": [
            {"x_percent": 0.08, "y_percent": 0.08, "width_percent": 0.84, "height_percent": 0.12, "region": "top_title", "sample_text": "TIÊU ĐỀ TOP", "confidence": 0.94},
            {"x_percent": 0.06, "y_percent": 0.77, "width_percent": 0.88, "height_percent": 0.14, "region": "bottom_sub", "sample_text": "Phụ đề dưới", "confidence": 0.97},
        ],
        "confidence": 0.97,
    }
    with patch.object(subtitle_detector, "_detect_with_gemini_vision", return_value=mock_gem):
        res_gem = subtitle_detector.detect_subtitle_band(str(src_vid), str(tmp_path / "w1"), duration_sec=2.0, ffmpeg_exe=exe)
    assert res_gem["detected"] is True
    assert res_gem["source"] == "gemini_vision"
    assert len(res_gem["mask_boxes"]) == 2

    # 2. Mocked EasyOCR reader when Gemini unavailable
    fake_reader = MagicMock()
    fake_reader.readtext.return_value = [
        ([[40, 750], [500, 750], [500, 820], [40, 820]], "你好世界", 0.92),
        ([[60, 80], [480, 80], [480, 140], [60, 140]], "TOP CAPTION", 0.89),
    ]
    with patch.object(subtitle_detector, "_detect_with_gemini_vision", return_value=None), \
         patch.object(subtitle_detector, "_get_easyocr_reader", return_value=fake_reader):
        res_ez = subtitle_detector.detect_subtitle_band(str(src_vid), str(tmp_path / "w2"), duration_sec=2.0, ffmpeg_exe=exe)
    assert res_ez["detected"] is True
    assert res_ez["source"] == "easyocr"
    assert len(res_ez["mask_boxes"]) == 2

    # 3. Offline OpenCV/Pillow fallback on real synthetic frame (no Gemini, no EasyOCR)
    with patch.object(subtitle_detector, "_detect_with_gemini_vision", return_value=None):
        res_heur = subtitle_detector.detect_subtitle_band(str(src_vid), str(tmp_path / "w3"), duration_sec=2.0, use_easyocr=False, ffmpeg_exe=exe)
    assert res_heur["detected"] is True
    assert res_heur["source"] in ("opencv_heuristic", "pillow_heuristic")
    assert len(res_heur["mask_boxes"]) >= 1

    # 4. Mask coordinate mapping + mirror_video horizontal flip
    bx_normal, by_n, bw_n, bh_n = reup_pipeline._compute_subtitle_mask_rect(
        1080, 1920, 1080, 1920, "blur_bg", 1.0,
        mask_y_percent=0.10, mask_height_percent=0.12,
        mask_x_percent=0.10, mask_width_percent=0.50, mirror_video=False,
    )
    bx_mirror, by_m, bw_m, bh_m = reup_pipeline._compute_subtitle_mask_rect(
        1080, 1920, 1080, 1920, "blur_bg", 1.0,
        mask_y_percent=0.10, mask_height_percent=0.12,
        mask_x_percent=0.10, mask_width_percent=0.50, mirror_video=True,
    )
    assert bx_normal == 108
    assert bx_mirror == 432  # (1.0 - 0.10 - 0.50) * 1080 = 0.40 * 1080 = 432
    assert by_n == by_m and bw_n == bw_m and bh_n == bh_m


def test_reup_editor_target_pages_lazy_preview_ocr_and_html_contract(tmp_path, monkeypatch):
    import app_ui
    import reup_pipeline
    from reup_studio import job_store

    bg_audio = __import__("04_bg_audio")
    exe = bg_audio.get_ffmpeg_exe()

    monkeypatch.setattr(job_store, "DEFAULT_REUP_WORK_DIR", tmp_path / "reup_work")
    monkeypatch.setenv("REUP_STUDIO_WORK_DIR", str(tmp_path / "reup_work"))
    out_dir = tmp_path / "final_output" / "reup" / "default"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(reup_pipeline, "FINAL_DIR", str(tmp_path / "final_output"))

    sample_mp4 = out_dir / "reup_demo_test.mp4"
    subprocess.run(
        [
            exe, "-y", "-f", "lavfi", "-i", "color=c=0x2a3b2c:s=360x640:r=10",
            "-t", "1.5", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(sample_mp4),
        ],
        check=True,
        capture_output=True,
    )

    job = job_store.create_job(
        source_url="https://www.douyin.com/video/1234567890",
        title="Demo Reup Job",
    )
    jid = job["job_id"]
    job_store.update_job(
        jid,
        {
            "output_filename": "reup/default/reup_demo_test.mp4",
            "preview_frame": "",
            "source_video": str(sample_mp4),
            "duration_sec": 1.5,
        },
    )

    client = app_ui.app.test_client()

    # 1. PUT target_pages persists profile_slug + target_account_ids
    r_tp = client.put(
        f"/api/reup/jobs/{jid}/target_pages",
        json={"profile_slug": "default", "target_account_ids": ["page_yt_1", "page_fb_2"]},
    )
    assert r_tp.status_code == 200
    assert r_tp.get_json()["job"]["target_account_ids"] == ["page_yt_1", "page_fb_2"]

    # 2. Lazy GET preview_frame extracts JPG automatically from MP4
    r_pf = client.get(f"/api/reup/jobs/{jid}/preview_frame")
    assert r_pf.status_code == 200
    assert r_pf.content_type.startswith("image/jpeg")
    assert len(r_pf.data) > 500
    refreshed = job_store.get_job(jid)
    assert refreshed["preview_frame"] and os.path.exists(refreshed["preview_frame"])

    # 3. POST detect_ocr updates mask_boxes
    mock_ocr = {
        "detected": True,
        "source": "gemini_vision",
        "mask_y_percent": 0.78,
        "mask_height_percent": 0.14,
        "mask_boxes": [{"x_percent": 0.05, "y_percent": 0.78, "width_percent": 0.90, "height_percent": 0.14, "region": "bottom_sub"}],
    }
    with patch("reup_studio.subtitle_detector.detect_subtitle_band", return_value=mock_ocr):
        r_ocr = client.post(f"/api/reup/jobs/{jid}/detect_ocr", json={"ocr_engine": "auto"})
    assert r_ocr.status_code == 200
    j_ocr = r_ocr.get_json()["job"]
    assert j_ocr["mask_mode"] == "auto_ocr"
    assert len(j_ocr["mask_boxes"]) == 1

    # 4. HTML contract check: AI OCR present, redundant meme bar & page picker removed from Reup Editor
    r_html = client.get("/")
    assert r_html.status_code == 200
    html = r_html.data.decode("utf-8", errors="ignore")
    assert "-- Chọn Meme gắn vào Job --" not in html
    assert "Chọn Page cần đăng" not in html
    assert "🎬 Render lại" in html
    assert "AI OCR" in html
    assert "+ Thêm / Sửa Page" in html
