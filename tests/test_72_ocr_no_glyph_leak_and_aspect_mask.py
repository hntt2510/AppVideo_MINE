"""Regression tests preventing cropped/leaked Chinese subtitle bottoms on landscape & portrait videos."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageStat

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def test_strip_ocr_rejects_english_brand_logos_ui_buttons_and_corner_disclaimers(monkeypatch):
    from reup_studio import subtitle_detector

    class FakeReader:
        def readtext(self, arr, detail=1, paragraph=False, **kwargs):
            sh, sw = arr.shape[:2]
            # Strip spans y_full = 0.50 .. 0.99 (height = 0.49)
            def _to_box(x1, y1_full, x2, y2_full):
                yl1 = (y1_full - 0.50) / 0.49
                yl2 = (y2_full - 0.50) / 0.49
                return [
                    [int(sw * x1), int(sh * yl1)],
                    [int(sw * x2), int(sh * yl1)],
                    [int(sw * x2), int(sh * yl2)],
                    [int(sw * x1), int(sh * yl2)],
                ]

            return [
                (_to_box(0.75, 0.56, 0.85, 0.61), "OPPO", 0.99),
                (_to_box(0.41, 0.60, 0.49, 0.62), "公交", 0.55),
                (_to_box(0.81, 0.95, 0.99, 0.99), "*部分素材来源于网络", 0.88),
                (_to_box(0.245, 0.806, 0.755, 0.898), "我想从咱爸妈的实际需求出发", 0.45),
            ]

    monkeypatch.setattr(subtitle_detector, "_get_easyocr_reader", lambda: FakeReader())
    strip = np.zeros((260, 960, 3), dtype=np.uint8)
    det = subtitle_detector._detect_sub_in_strip_numpy(
        strip,
        0.50,
        0.99,
        use_easyocr=True,
        anchor_box={"x_percent": 0.24, "y_percent": 0.80, "width_percent": 0.52, "height_percent": 0.095, "sample_text": "也能顺利接电话"},
    )
    assert det is not None
    assert det["sample_text"] == "我想从咱爸妈的实际需求出发"
    assert det["y_percent"] <= 0.806
    assert (det["y_percent"] + det["height_percent"]) >= 0.898


def test_landscape_hybrid_stabilizer_covers_tall_1line_bottoms_even_when_setting_is_007():
    from reup_studio import subtitle_detector

    # 1920x1080 landscape clip with setting max_sub_height=0.07, where real CJK 1-line glyphs span 0.790..0.901 (h=0.095..0.111)
    assert subtitle_detector._effective_single_line_max_height(0.07, src_w=1920, src_h=1080) >= 0.105
    assert subtitle_detector._effective_single_line_max_height(0.07, src_w=1080, src_h=1920) == 0.07

    raw = [
        {"start_sec": 0.0, "end_sec": 3.0, "x_percent": 0.35, "y_percent": 0.805, "width_percent": 0.30, "height_percent": 0.096, "line_count": 1, "confidence": 0.45, "sample_text": "大概看过"},
        {"start_sec": 3.0, "end_sec": 6.0, "x_percent": 0.27, "y_percent": 0.789, "width_percent": 0.46, "height_percent": 0.112, "line_count": 1, "confidence": 0.40, "sample_text": "摔不烂的荣耀"},
        {"start_sec": 13.0, "end_sec": 18.0, "x_percent": 0.245, "y_percent": 0.806, "width_percent": 0.51, "height_percent": 0.093, "line_count": 1, "confidence": 0.45, "sample_text": "我想从咱爸妈的实际需求出发"},
        {"start_sec": 18.0, "end_sec": 22.0, "x_percent": 0.30, "y_percent": 0.807, "width_percent": 0.40, "height_percent": 0.092, "line_count": 1, "confidence": 0.55, "sample_text": "用很久的手机"},
        # Outlier non-CJK phone box at y=0.56 must snap back to subtitle row rather than staying mid-screen
        {"start_sec": 22.0, "end_sec": 25.0, "x_percent": 0.75, "y_percent": 0.56, "width_percent": 0.10, "height_percent": 0.04, "line_count": 1, "confidence": 0.48, "sample_text": "OPPo"},
    ]
    stabilized = subtitle_detector._stabilize_hybrid_anchor_tracks(
        raw,
        duration_sec=25.0,
        max_sub_height=0.07,
        src_w=1920,
        src_h=1080,
    )
    assert stabilized
    for tr in stabilized:
        assert tr["y_percent"] <= 0.805, f"Top shifted below glyph top: {tr}"
        assert (tr["y_percent"] + tr["height_percent"]) >= 0.896, f"Bottom glyph cropped/leaked: {tr}"


def test_qa_unmasked_ground_truth_audit_catches_and_heals_cropped_bottom_mask(tmp_path, monkeypatch):
    from reup_studio import subtitle_detector

    # Unmasked 960x540 landscape frame; fake EasyOCR reports real CJK subtitle at y=0.806..0.898
    rgb = np.zeros((540, 960, 3), dtype=np.uint8)
    monkeypatch.setattr(
        subtitle_detector,
        "_read_qa_sample_frames",
        lambda *a, **k: [(14.5, rgb)],
    )
    monkeypatch.setattr(subtitle_detector, "_scan_masked_preview_for_leaked_subtitles", lambda *a, **k: [])

    class FakeReader:
        def readtext(self, strip_arr, detail=1, paragraph=False, **kwargs):
            sh, sw = strip_arr.shape[:2]
            # Strip covers [0.55 .. 0.96] (span = 0.41)
            y1_loc = (0.806 - 0.55) / 0.41
            y2_loc = (0.898 - 0.55) / 0.41
            box = [
                [int(sw * 0.245), int(sh * y1_loc)],
                [int(sw * 0.755), int(sh * y1_loc)],
                [int(sw * 0.755), int(sh * y2_loc)],
                [int(sw * 0.245), int(sh * y2_loc)],
            ]
            return [(box, "我想从咱爸妈的实际需求出发", 0.45)]

    monkeypatch.setattr(subtitle_detector, "_get_easyocr_reader", lambda: FakeReader())

    # Broken slim track: ends at 0.787 + 0.070 = 0.857 (leaves 0.857..0.898 exposed!)
    broken_tracks = [
        {
            "start_sec": 13.0,
            "end_sec": 20.8,
            "x_percent": 0.05,
            "y_percent": 0.787,
            "width_percent": 0.90,
            "height_percent": 0.070,
            "region": "bottom_sub",
            "line_count": 1,
            "sample_text": "我想从咱眷妈的实际需求出发",
            "confidence": 0.07,
        }
    ]
    qa_res = subtitle_detector.qa_verify_and_refine_subtitle_mask(
        "dummy.mp4",
        str(tmp_path),
        duration_sec=25.0,
        src_w=1920,
        src_h=1080,
        frame_mode="blur_bg",
        mask_boxes=[dict(broken_tracks[0])],
        dynamic_tracks=broken_tracks,
        max_sub_height_percent=0.07,
        use_gemini=False,
        use_easyocr=True,
    )
    assert qa_res["healed"] is True
    healed_tr = qa_res["dynamic_mask_tracks"][0]
    assert healed_tr["y_percent"] <= 0.787
    assert (healed_tr["y_percent"] + healed_tr["height_percent"]) >= 0.900


def test_outward_feather_padding_covers_100pct_of_landscape_glyph_band(tmp_path):
    import reup_pipeline

    ff = reup_pipeline.get_ffmpeg_exe()
    src_mp4 = tmp_path / "white_sub_src.mp4"
    wav = tmp_path / "silence.wav"
    ass_p = tmp_path / "subs.ass"
    out_mp4 = tmp_path / "masked_out.mp4"

    # Dark 1920x1080 landscape clip with a pure-white rectangle simulating Chinese strokes at y=0.806..0.898
    y_px = int(round(1080 * 0.806))
    h_px = int(round(1080 * 0.092))
    subprocess.run(
        [
            ff, "-y", "-f", "lavfi",
            "-i", "color=c=#181818:s=1280x720:d=1.5,format=rgb24",
            "-vf", f"drawbox=x=320:y={int(round(720*0.806))}:w=640:h={int(round(720*0.092))}:color=white@1.0:t=fill",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src_mp4),
        ],
        check=True, capture_output=True,
    )
    subprocess.run([ff, "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=1.5", str(wav)], check=True, capture_output=True)
    reup_pipeline.write_reup_ass_subtitles([{"start_ms": 0, "end_ms": 1400, "vi_text": "Test"}], str(ass_p), subtitle_y_percent=0.88)

    box = {
        "start_sec": 0.0,
        "end_sec": 1.5,
        "x_percent": 0.24,
        "y_percent": 0.804,
        "width_percent": 0.52,
        "height_percent": 0.096,
        "region": "bottom_sub",
        "line_count": 1,
    }
    reup_pipeline.render_reup_video(
        str(src_mp4), str(wav), str(ass_p), str(out_mp4),
        frame_mode="blur_bg",
        mask_old_sub=True,
        subtitle_cover_mode="frosted_white",
        mask_feather_px=16,
        mask_frost_opacity=0.25,
        mask_boxes=[box],
        duration_sec=1.5,
    )
    chk_png = tmp_path / "chk.png"
    subprocess.run([ff, "-y", "-ss", "0.5", "-i", str(out_mp4), "-frames:v", "1", str(chk_png)], check=True, capture_output=True)
    im = Image.open(chk_png).convert("RGB")
    # Compute canvas y of the very bottom edge (0.896..0.900) of the simulated glyph band
    _bx, by, _bw, bh = reup_pipeline._compute_subtitle_mask_rect(1280, 720, 1080, 1920, "blur_bg", 1.0, 0.804, 0.096, 0.24, 0.52)
    bot_strip = im.crop((320, max(0, by + bh - 6), 760, by + bh))
    # If outward feather works, bottom edge is blurred frosted gray (~80-190 luma), NOT exposed raw pure-white 245+
    mean_luma = sum(ImageStat.Stat(bot_strip).mean) / 3.0
    assert mean_luma < 215.0, f"Bottom edge of masked box still exposed sharp white glyph pixels: luma={mean_luma:.1f}"
