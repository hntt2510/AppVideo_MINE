"""
TEST MODULE 63: SLIM SUBTITLE BLUR MASK, STACK COLLAPSE & IMAGE-3 DEFAULTS
=========================================================================
Kiểm tra:
  - Mặc định slim (mask_height_percent=0.08, mask_max_height_percent=0.09, feather=16, frost=0.22, font=44)
  - _create_feathered_alpha_mask_png giữ lõi đục >= 245 ở giữa để không lộ mép chữ gốc
  - static_sub_only tự gộp/chọn 1 dải bottom_sub gọn thay vì chồng 2 hộp che dày cộp
  - compute_effective_subtitle_layout căn chữ Việt vào giữa khung che mỏng
"""

import os
import sys
from pathlib import Path
from PIL import Image

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(ROOT_DIR, "src")
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import reup_pipeline
import reup_settings
from reup_studio import subtitle_detector


def test_slim_reup_defaults(tmp_path):
    cfg = reup_settings.load_reup_settings(tmp_path / "missing.json")
    assert cfg["mask_height_percent"] == 0.08
    assert cfg["mask_max_height_percent"] == 0.09
    assert cfg["mask_feather_px"] == 16
    assert cfg["mask_frost_opacity"] == 0.22
    assert cfg["subtitle_font_size"] == 44
    assert cfg["subtitle_max_chars_per_line"] == 28
    assert cfg["ocr_tracking_mode"] == "static_sub_only"


def test_feathered_mask_png_keeps_solid_core_over_text_band(tmp_path):
    # Simulating a slim text box bh=100px with feather_px=16 -> exp_y_pad=11 -> eh=122px
    exp_y = max(7, min(int(round(16 * 0.68)), 14))
    ew, eh = 920, 100 + 2 * exp_y
    out_png = str(tmp_path / "mask.png")
    reup_pipeline._create_feathered_alpha_mask_png(ew, eh, 16, out_png)
    im = Image.open(out_png).convert("L")
    px = im.load()
    # Full text band [exp_y .. eh - exp_y] must remain opaque (>= 235) so Chinese glyphs never peek out
    assert px[ew // 2, eh // 2] >= 250
    assert px[ew // 2, exp_y] >= 225
    assert px[ew // 2, exp_y + 3] >= 245
    assert px[ew // 2, eh - exp_y - 1] >= 225


def test_static_sub_only_collapses_stacked_bottom_boxes(tmp_path, monkeypatch):
    fr = tmp_path / "frame_0.jpg"
    Image.new("RGB", (540, 960), (20, 20, 20)).save(fr)
    monkeypatch.setattr(subtitle_detector, "_extract_sample_frames", lambda *a, **k: [fr])
    monkeypatch.setattr(subtitle_detector, "_annotate_single_frame", lambda src, dst: fr)
    monkeypatch.setattr(
        subtitle_detector,
        "_detect_with_gemini_vision",
        lambda *a, **k: {
            "detected": True,
            "source": "gemini_vision_ocr",
            "mask_boxes": [
                {"x_percent": 0.08, "y_percent": 0.69, "width_percent": 0.84, "height_percent": 0.09, "region": "bottom_sub", "confidence": 0.90},
                {"x_percent": 0.08, "y_percent": 0.77, "width_percent": 0.84, "height_percent": 0.09, "region": "bottom_sub", "confidence": 0.96},
            ],
        },
    )

    det = subtitle_detector.detect_subtitle_band(
        str(fr),
        str(tmp_path),
        ffmpeg_exe="ffmpeg",
        tracking_mode="static_sub_only",
        use_gemini=True,
        use_easyocr=False,
        max_sub_height_percent=0.09,
    )
    assert det["detected"] is True
    assert len(det["mask_boxes"]) == 1
    assert det["mask_boxes"][0]["height_percent"] <= 0.09


def test_subtitle_layout_centers_text_inside_slim_mask():
    lay = reup_pipeline.compute_effective_subtitle_layout(
        1080,
        1920,
        1080,
        1920,
        frame_mode="blur_bg",
        subtitle_position_mode="at_old_sub",
        mask_y_percent=0.76,
        mask_height_percent=0.08,
        subtitle_font_size=44,
    )
    assert lay["mode"] == "at_old_sub"
    # Vertical center of box [0.76 .. 0.84] is 0.80 -> baseline sits tightly around ~0.81
    assert 0.78 <= lay["subtitle_y_percent"] <= 0.835


def test_static_sub_only_never_hijacks_mid_screen_text(tmp_path, monkeypatch):
    fr = tmp_path / "frame_0.jpg"
    Image.new("RGB", (540, 960), (20, 20, 20)).save(fr)
    monkeypatch.setattr(subtitle_detector, "_extract_sample_frames", lambda *a, **k: [fr])
    monkeypatch.setattr(subtitle_detector, "_annotate_single_frame", lambda src, dst: fr)
    monkeypatch.setattr(
        subtitle_detector,
        "_detect_with_gemini_vision",
        lambda *a, **k: {
            "detected": True,
            "source": "gemini_vision_ocr",
            "mask_boxes": [
                {"x_percent": 0.25, "y_percent": 0.35, "width_percent": 0.50, "height_percent": 0.06, "region": "mid_text", "confidence": 0.92},
            ],
        },
    )

    det = subtitle_detector.detect_subtitle_band(
        str(fr),
        str(tmp_path),
        ffmpeg_exe="ffmpeg",
        tracking_mode="static_sub_only",
        use_gemini=True,
        use_easyocr=False,
    )
    assert det["detected"] is False
    assert det["mask_boxes"] == []


def test_qa_verify_heals_missing_mask_and_snapped_mid_box(tmp_path, monkeypatch):
    fr = tmp_path / "sample.jpg"
    Image.new("RGB", (540, 960), (20, 20, 20)).save(fr)

    call_idx = {"n": 0}

    def fake_scan(previews, **kwargs):
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            return [{
                "x_percent": 0.22,
                "y_percent": 0.70,
                "width_percent": 0.56,
                "height_percent": 0.05,
                "region": "bottom_sub",
                "sample_text": "就抓住中心部分",
                "confidence": 0.92,
                "has_cjk": True,
            }]
        return []

    monkeypatch.setattr(subtitle_detector, "_scan_masked_preview_for_leaked_subtitles", fake_scan)
    monkeypatch.setattr(subtitle_detector, "_run_gemini_vision_qa", lambda *a, **k: None)

    qa_res = subtitle_detector.qa_verify_and_refine_subtitle_mask(
        str(fr),
        str(tmp_path),
        duration_sec=10.0,
        src_w=540,
        src_h=960,
        frame_mode="blur_bg",
        mask_boxes=[{"x_percent": 0.2, "y_percent": 0.35, "width_percent": 0.6, "height_percent": 0.06, "region": "mid_text"}],
        dynamic_tracks=[{"start_sec": 0.0, "end_sec": 2.0, "x_percent": 0.2, "y_percent": 0.35, "width_percent": 0.6, "height_percent": 0.06, "region": "bottom_sub"}],
        use_gemini=False,
        use_easyocr=True,
    )
    assert qa_res["passed"] is True
    assert qa_res["healed"] is True
    assert qa_res["clear_dynamic_tracks"] is True
    assert len(qa_res["mask_boxes"]) == 1
    hb = qa_res["mask_boxes"][0]
    assert 0.66 <= hb["y_percent"] <= 0.72
    assert hb["height_percent"] >= 0.08


def test_qa_verify_accepts_gemini_vision_qa_exposed_box(tmp_path, monkeypatch):
    fr = tmp_path / "sample2.jpg"
    Image.new("RGB", (540, 960), (20, 20, 20)).save(fr)

    monkeypatch.setattr(subtitle_detector, "_scan_masked_preview_for_leaked_subtitles", lambda *a, **k: [])
    monkeypatch.setattr(
        subtitle_detector,
        "_run_gemini_vision_qa",
        lambda *a, **k: {
            "passed": False,
            "chinese_sub_visible": True,
            "exposed_src_boxes": [
                {"x_percent": 0.12, "y_percent": 0.78, "width_percent": 0.76, "height_percent": 0.05, "region": "bottom_sub"}
            ],
            "mask_wrong_position": True,
            "vn_sub_aligned": False,
            "reason": "Lộ dòng sub Trung dưới khung che",
        },
    )

    qa_res = subtitle_detector.qa_verify_and_refine_subtitle_mask(
        str(fr),
        str(tmp_path),
        duration_sec=10.0,
        src_w=540,
        src_h=960,
        mask_boxes=[],
        use_gemini=True,
        use_easyocr=False,
    )
    assert qa_res["healed"] is True
    assert qa_res["mask_y_percent"] is not None
    assert 0.74 <= qa_res["mask_y_percent"] <= 0.80


def test_clean_video_without_chinese_sub_skips_heuristic_and_mask(tmp_path, monkeypatch):
    import reup_translation_profiles
    import subprocess
    from PIL import ImageStat

    fr = tmp_path / "clean_game.jpg"
    Image.new("RGB", (640, 360), (20, 40, 80)).save(fr)
    monkeypatch.setattr(subtitle_detector, "_extract_sample_frames", lambda *a, **k: [fr])
    monkeypatch.setattr(subtitle_detector, "_annotate_single_frame", lambda src, dst: fr)
    monkeypatch.setattr(
        subtitle_detector,
        "_detect_with_gemini_vision",
        lambda *a, **k: {"detected": False, "source": "gemini_vision_ocr", "mask_boxes": [], "confidence": 0.92},
    )
    monkeypatch.setattr(
        subtitle_detector,
        "_detect_with_easyocr",
        lambda *a, **k: {"detected": False, "source": "easyocr_none_found", "mask_boxes": []},
    )
    monkeypatch.setattr(
        subtitle_detector,
        "_detect_with_opencv_heuristic",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("OpenCV heuristic must not run when Gemini+EasyOCR confirm no Chinese sub")),
    )

    det = subtitle_detector.detect_subtitle_band(
        str(fr),
        str(tmp_path / "det"),
        ffmpeg_exe="ffmpeg",
        tracking_mode="static_sub_only",
        use_gemini=True,
        use_easyocr=True,
    )
    assert det["detected"] is False
    assert det["mask_boxes"] == []

    # QA also clears accidental mask when source frame has no Chinese subtitle
    monkeypatch.setattr(subtitle_detector, "_scan_masked_preview_for_leaked_subtitles", lambda *a, **k: [])
    monkeypatch.setattr(
        subtitle_detector,
        "_run_gemini_vision_qa",
        lambda *a, **k: {
            "passed": False,
            "chinese_sub_visible": False,
            "exposed_src_boxes": [],
            "mask_wrong_position": True,
            "vn_sub_aligned": True,
            "reason": "Clean gameplay has no Chinese subtitle; remove mask",
        },
    )
    qa_res = subtitle_detector.qa_verify_and_refine_subtitle_mask(
        str(fr),
        str(tmp_path / "qa"),
        duration_sec=5.0,
        src_w=640,
        src_h=360,
        mask_boxes=[{"x_percent": 0.04, "y_percent": 0.60, "width_percent": 0.92, "height_percent": 0.16, "region": "bottom_sub"}],
        use_gemini=True,
        use_easyocr=False,
    )
    assert qa_res["clear_all_masks"] is True
    assert qa_res["mask_boxes"] == []

    # render_reup_video with explicit mask_boxes=[] must leave pixels unmasked
    ff = reup_pipeline.get_ffmpeg_exe()
    src_mp4 = tmp_path / "clean_src.mp4"
    wav = tmp_path / "clean.wav"
    ass_p = tmp_path / "clean.ass"
    out_mp4 = tmp_path / "clean_out.mp4"
    subprocess.run([ff, "-y", "-f", "lavfi", "-i", "color=c=#102840:s=640x360:d=1.2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src_mp4)], check=True, capture_output=True)
    subprocess.run([ff, "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=1.2", str(wav)], check=True, capture_output=True)
    reup_pipeline.write_reup_ass_subtitles([{"start_ms": 0, "end_ms": 1100, "vi_text": "Pha này ảo thật sự"}], str(ass_p), subtitle_y_percent=0.80)
    reup_pipeline.render_reup_video(
        str(src_mp4), str(wav), str(ass_p), str(out_mp4),
        frame_mode="blur_bg", mask_old_sub=True, subtitle_cover_mode="frosted_white", mask_boxes=[], duration_sec=1.2,
    )
    chk_png = tmp_path / "clean_frame.png"
    subprocess.run([ff, "-y", "-ss", "0.4", "-i", str(out_mp4), "-frames:v", "1", str(chk_png)], check=True, capture_output=True)
    im = Image.open(chk_png).convert("RGB")
    w, h = im.size
    fg_mid = sum(ImageStat.Stat(im.crop((w // 4, int(h * 0.44), 3 * w // 4, int(h * 0.48)))).mean) / 3.0
    fg_low = sum(ImageStat.Stat(im.crop((w // 4, int(h * 0.56), 3 * w // 4, int(h * 0.62)))).mean) / 3.0
    assert abs(fg_low - fg_mid) < 12.0, f"Clean landscape game frame should not have frosted blur bar: {fg_low} vs {fg_mid}"

    # Verify gaming_comedy prompt profile has punchy humor / anti-cliche guidance
    g_prof = reup_translation_profiles.get_profile("gaming_comedy")
    assert "tui" in g_prof["pronoun_policy"]
    assert "CẤM dịch word-by-word" in g_prof["forbidden_rules"]

    # Verify pet_drama forbids inventing "Tập 1:" / "Phần 1:" on standalone clips
    p_prof = reup_translation_profiles.get_profile("pet_drama")
    assert "KHÔNG tự bịa 'Tập 1:'" in p_prof["title_hashtag_guide"]


def test_detect_split_black_outro_handles_split_and_normal_videos(tmp_path):
    import subprocess
    ff = reup_pipeline.get_ffmpeg_exe()
    split_src = tmp_path / "split_outro.mp4"
    normal_src = tmp_path / "normal.mp4"

    # 12s landscape video: first 6s bright everywhere, last 6s bright left + black right (Douyin outro style)
    subprocess.run(
        [
            ff, "-y", "-f", "lavfi",
            "-i", "color=c=#909090:s=640x360:d=12,format=rgb24",
            "-vf", "drawbox=x=320:y=0:w=320:h=360:color=black@1.0:t=fill:enable='gte(t,6)'",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(split_src),
        ],
        check=True, capture_output=True,
    )
    box = subtitle_detector.detect_split_black_outro(str(split_src), duration_sec=12.0, ffmpeg_exe=ff)
    assert box is not None
    assert box["region"] == "split_outro"
    assert box["x_percent"] >= 0.45
    assert 5.0 <= box["start_sec"] <= 7.0

    # Normal bright landscape video must return None
    subprocess.run(
        [ff, "-y", "-f", "lavfi", "-i", "color=c=#708090:s=640x360:d=11", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(normal_src)],
        check=True, capture_output=True,
    )
    assert subtitle_detector.detect_split_black_outro(str(normal_src), duration_sec=11.0, ffmpeg_exe=ff) is None


