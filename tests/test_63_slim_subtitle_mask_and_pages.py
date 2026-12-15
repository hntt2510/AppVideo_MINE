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


def test_tight_dynamic_ocr_hugs_glyphs_without_stretching_to_88_percent(tmp_path, monkeypatch):
    """Short centered Chinese line in dynamic_sub_only stays tight (~0.30 wide) instead of expanding to 0.88."""
    fr = tmp_path / "tight_frame.jpg"
    Image.new("RGB", (909, 1024), (25, 25, 30)).save(fr)

    class FakeReader:
        def readtext(self, arr, detail=1, paragraph=False):
            h, w = arr.shape[:2]
            # Centered short CJK phrase spanning 32%..64% X, 66%..70% Y
            box = [
                [int(w * 0.32), int(h * 0.66)],
                [int(w * 0.64), int(h * 0.66)],
                [int(w * 0.64), int(h * 0.70)],
                [int(w * 0.32), int(h * 0.70)],
            ]
            return [(box, "当女生真正开始", 0.96)]

    monkeypatch.setattr(subtitle_detector, "_get_easyocr_reader", lambda: FakeReader())
    monkeypatch.setattr(subtitle_detector, "_extract_sample_frames", lambda *a, **k: [fr])
    monkeypatch.setattr(subtitle_detector, "_track_dynamic_subtitles", lambda *a, **k: [])

    det = subtitle_detector.detect_subtitle_band(
        str(fr),
        str(tmp_path),
        ffmpeg_exe="ffmpeg",
        ocr_engine="easyocr",
        tracking_mode="dynamic_sub_only",
        use_gemini=False,
        use_easyocr=True,
        max_sub_height_percent=0.09,
    )
    assert det["detected"] is True
    b0 = det["mask_boxes"][0]
    assert b0["width_percent"] <= 0.40, f"Expected tight box hugging short phrase, got w={b0['width_percent']}"
    assert b0["height_percent"] <= 0.065, f"Expected tight height, got h={b0['height_percent']}"
    assert b0["x_percent"] >= 0.28


def test_dynamic_probes_split_long_segments_and_preserve_multiline_boxes():
    """Long speech segments (>2.1s) are cut into sub-windows; 2-line and 3-line glyph clusters are NOT clamped to 0.09."""
    probes = subtitle_detector._build_temporal_probes(
        duration_sec=8.0,
        segments=[{"start_ms": 0, "end_ms": 5000}, {"start_ms": 5000, "end_ms": 8000}],
    )
    # 5s segment must subdivide into >= 3 cut windows
    seg0_probes = [p for p in probes if p[1] <= 5.05]
    assert len(seg0_probes) >= 3

    # Cluster 2 stacked CJK lines -> line_count == 2 and height covers both rows (> 0.09)
    two_line_box = subtitle_detector._cluster_and_build_tight_box([
        (0.20, 0.62, 0.80, 0.675, "第一行长字幕内容", 0.94),
        (0.24, 0.695, 0.76, 0.75, "第二行继续补充", 0.92),
    ])
    assert two_line_box is not None
    assert two_line_box["line_count"] == 2
    assert 0.13 <= two_line_box["height_percent"] <= 0.17

    # Cluster 3 stacked CJK lines -> line_count == 3
    three_line_box = subtitle_detector._cluster_and_build_tight_box([
        (0.18, 0.56, 0.82, 0.61, "第一行超级长句子", 0.95),
        (0.20, 0.625, 0.80, 0.675, "第二行继续说明细节", 0.93),
        (0.26, 0.69, 0.74, 0.74, "第三行收尾", 0.91),
    ])
    assert three_line_box is not None
    assert three_line_box["line_count"] == 3
    assert 0.18 <= three_line_box["height_percent"] <= 0.22

    # Ensure adjacent tracks with differing line_count never merge into each other
    merged = subtitle_detector._merge_adjacent_dynamic_tracks([
        {"start_sec": 0.0, "end_sec": 1.2, "x_percent": 0.25, "y_percent": 0.68, "width_percent": 0.50, "height_percent": 0.055, "line_count": 1},
        {"start_sec": 1.22, "end_sec": 2.6, "x_percent": 0.18, "y_percent": 0.58, "width_percent": 0.64, "height_percent": 0.155, "line_count": 2},
        {"start_sec": 2.62, "end_sec": 4.0, "x_percent": 0.28, "y_percent": 0.68, "width_percent": 0.44, "height_percent": 0.055, "line_count": 1},
    ])
    assert [m["line_count"] for m in merged] == [1, 2, 1]


def test_ass_adaptive_multiline_fills_tall_track_and_reverts_to_1line(tmp_path):
    """Vietnamese ASS wraps into 2-3 lines inside tall Chinese tracks, then reverts back to 1-line events afterward."""
    ass_path = str(tmp_path / "adaptive.ass")
    tracks = [
        {"start_sec": 0.0, "end_sec": 2.0, "x_percent": 0.25, "y_percent": 0.70, "width_percent": 0.50, "height_percent": 0.055, "line_count": 1},
        {"start_sec": 2.0, "end_sec": 4.5, "x_percent": 0.14, "y_percent": 0.60, "width_percent": 0.72, "height_percent": 0.165, "line_count": 2},
        {"start_sec": 4.5, "end_sec": 6.5, "x_percent": 0.28, "y_percent": 0.70, "width_percent": 0.44, "height_percent": 0.055, "line_count": 1},
    ]
    segs = [
        {
            "start_ms": 0,
            "end_ms": 4500,
            "vi_text": "Lúc đầu câu thoại ngắn bình thường nhưng ngay sau đó nhân vật nói một tràng siêu dài giải thích đầu đuôi sự việc",
        },
        {
            "start_ms": 4500,
            "end_ms": 6500,
            "vi_text": "Hết đoạn dài lại quay về một dòng gọn nhẹ",
        },
    ]
    reup_pipeline.write_reup_ass_subtitles(
        segs,
        ass_path,
        subtitle_display_mode="progressive_1line",
        subtitle_font_size=44,
        subtitle_max_chars_per_line=28,
        subtitle_position_mode="at_old_sub",
        dynamic_mask_tracks=tracks,
        src_w=1080,
        src_h=1920,
        out_w=1080,
        out_h=1920,
        frame_mode="blur_bg",
    )
    lines = [ln for ln in Path(ass_path).read_text(encoding="utf-8").splitlines() if ln.startswith("Dialogue: 0,")]
    multi_events = [ln for ln in lines if "\\N" in ln]
    after_multi_events = [ln for ln in lines if ln.startswith("Dialogue: 0,0:00:04.5") or ln.startswith("Dialogue: 0,0:00:05.") or ln.startswith("Dialogue: 0,0:00:06.")]
    assert len(multi_events) == 1, f"Expected wrapped multi-line event for line_count=2 window: {lines}"
    assert "\\an5\\pos(" in multi_events[0]
    assert len(after_multi_events) >= 1
    assert all("\\N" not in ln for ln in after_multi_events), "Must revert to normal 1-line mode once tall dialogue ends"


def test_dynamic_ocr_accepts_low_conf_cjk_in_anchor_band_and_rejects_vertical_noise(monkeypatch):
    """Low/zero CRNN conf horizontal CJK boxes in active band stay covered; vertical/object noise is dropped."""
    import numpy as np

    class FakeReader:
        def readtext(self, arr, detail=1, paragraph=False, text_threshold=0.55, low_text=0.30):
            sh, sw = arr.shape[:2]
            return [
                # Vertical edge noise ("|") spanning tall section
                ([[int(sw * 0.09), 0], [int(sw * 0.19), 0], [int(sw * 0.19), int(sh * 0.62)], [int(sw * 0.09), int(sh * 0.62)]], "|", 0.01),
                # Short non-CJK tape label ("C") with high confidence
                ([[int(sw * 0.05), int(sh * 0.72)], [int(sw * 0.11), int(sh * 0.72)], [int(sw * 0.11), int(sh * 0.78)], [int(sw * 0.05), int(sh * 0.78)]], "C", 0.90),
                # Stylized white Chinese subtitle over yellow tape: CRAFT localized box cleanly but CRNN conf=0.05
                ([[int(sw * 0.22), int(sh * 0.45)], [int(sw * 0.78), int(sh * 0.45)], [int(sw * 0.78), int(sh * 0.63)], [int(sw * 0.22), int(sh * 0.63)]], "斜着剪出小尖角", 0.05),
            ]

    monkeypatch.setattr(subtitle_detector, "_get_easyocr_reader", lambda: FakeReader())
    dummy_strip = np.zeros((180, 540, 3), dtype=np.uint8)
    det = subtitle_detector._detect_sub_in_strip_numpy(
        dummy_strip,
        0.57,
        0.90,
        use_easyocr=True,
        anchor_box={"y_percent": 0.71, "height_percent": 0.09},
    )
    assert det is not None
    assert det["sample_text"] == "斜着剪出小尖角"
    assert 0.20 <= det["x_percent"] <= 0.23
    assert 0.55 <= det["width_percent"] <= 0.60
    assert 0.05 <= det["height_percent"] <= 0.08

    # Bridge tiny transition gap <= 0.35s between different-width tracks without merging boxes; preserve >= 1s gap
    merged = subtitle_detector._merge_adjacent_dynamic_tracks([
        {"start_sec": 1.0, "end_sec": 2.0, "x_percent": 0.30, "y_percent": 0.72, "width_percent": 0.40, "height_percent": 0.06, "line_count": 1},
        {"start_sec": 2.25, "end_sec": 3.4, "x_percent": 0.18, "y_percent": 0.72, "width_percent": 0.64, "height_percent": 0.06, "line_count": 1},
        {"start_sec": 4.6, "end_sec": 5.8, "x_percent": 0.28, "y_percent": 0.72, "width_percent": 0.44, "height_percent": 0.06, "line_count": 1},
    ])
    assert len(merged) == 3
    assert merged[0]["end_sec"] == merged[1]["start_sec"] == 2.12
    assert merged[2]["start_sec"] - merged[1]["end_sec"] >= 1.1


def test_hybrid_anchor_lock_bridges_white_on_white_blind_spots_and_bursts_multiline():
    """Hybrid Anchor-Lock holds a slim 1-line cover across <3.5s bright-tape OCR dropouts and bursts to 3 lines."""
    raw = [
        {"start_sec": 0.5, "end_sec": 3.5, "x_percent": 0.28, "y_percent": 0.72, "width_percent": 0.44, "height_percent": 0.064, "line_count": 1, "sample_text": "装入蒜泥"},
        {"start_sec": 3.5, "end_sec": 7.0, "x_percent": 0.24, "y_percent": 0.72, "width_percent": 0.52, "height_percent": 0.066, "line_count": 1, "sample_text": "放冰箱冷冻"},
        {"start_sec": 7.0, "end_sec": 10.0, "x_percent": 0.26, "y_percent": 0.72, "width_percent": 0.48, "height_percent": 0.065, "line_count": 1, "sample_text": "用的时候"},
        # 10.0..12.5s intentionally missing (white Chinese subtitle over bright yellow tape / scissors)
        {"start_sec": 12.5, "end_sec": 16.0, "x_percent": 0.25, "y_percent": 0.72, "width_percent": 0.50, "height_percent": 0.065, "line_count": 1, "sample_text": "贴在扫把上"},
        {"start_sec": 16.0, "end_sec": 19.8, "x_percent": 0.27, "y_percent": 0.72, "width_percent": 0.46, "height_percent": 0.064, "line_count": 1, "sample_text": "头发全粘上"},
        # 20.0..23.0s multi-line stacked subtitle (3 lines)
        {"start_sec": 20.0, "end_sec": 23.0, "x_percent": 0.16, "y_percent": 0.61, "width_percent": 0.68, "height_percent": 0.165, "line_count": 3, "sample_text": "L1 / L2 / L3"},
        # 23.0..26.0s reverts to slim 1-line
        {"start_sec": 23.0, "end_sec": 26.0, "x_percent": 0.28, "y_percent": 0.72, "width_percent": 0.44, "height_percent": 0.064, "line_count": 1, "sample_text": "省事又方便"},
    ]
    out = subtitle_detector._stabilize_hybrid_anchor_tracks(raw, duration_sec=26.5, max_sub_height=0.09)
    # Every timestamp in 0..26.5 (especially blind window t=11.2s) must be covered!
    for ts in [0.2, 2.0, 8.5, 11.2, 12.4, 14.0, 21.5, 24.5, 26.2]:
        hits = [t for t in out if t["start_sec"] <= ts <= t["end_sec"]]
        assert hits, f"Expected Hybrid Anchor-Lock to cover ts={ts}s, tracks={out}"
    # Blind window track must stay slim 1-line (~0.06..0.09 height, not bloated wall)
    blind_hit = [t for t in out if t["start_sec"] <= 11.2 <= t["end_sec"]][0]
    assert blind_hit["line_count"] == 1
    assert 0.056 <= blind_hit["height_percent"] <= 0.09
    assert blind_hit["width_percent"] <= 0.65
    # Multi-line track preserves 3 lines, then reverts back to 1-line
    burst_hit = [t for t in out if t["start_sec"] <= 21.5 <= t["end_sec"]][0]
    after_hit = [t for t in out if t["start_sec"] <= 24.5 <= t["end_sec"]][0]
    assert burst_hit["line_count"] == 3 and burst_hit["height_percent"] >= 0.15
    assert after_hit["line_count"] == 1 and after_hit["height_percent"] <= 0.09


def test_retry_job_clears_stale_auto_ocr_tracks_while_preserving_manual_boxes(tmp_path, monkeypatch):
    from reup_studio import job_store, service

    work_root = tmp_path / "reup_work"
    monkeypatch.setattr(service, "start_render_async", lambda *a, **k: None)

    src_auto = tmp_path / "src_auto.mp4"
    src_auto.write_bytes(b"\x00\x00\x00\x18ftypmp42")

    job_auto = job_store.create_job(
        "https://www.douyin.com/video/7700000000000000881",
        profile_slug="hay_ho_moi_ngay",
        mask_mode="auto_ocr",
        work_root=work_root,
    )
    job_store.update_job(
        job_auto["job_id"],
        {
            "status": "done",
            "source_video": str(src_auto),
            "segments": [{"id": 1, "start_ms": 0, "end_ms": 2000, "vi_text": "Test"}],
            "detected_subtitle_band": {"detected": True, "source": "old_stale"},
            "mask_boxes": [{"x_percent": 0.1, "y_percent": 0.7, "width_percent": 0.5, "height_percent": 0.08}],
            "dynamic_mask_tracks": [{"start_sec": 0.0, "end_sec": 1.0, "x_percent": 0.1, "y_percent": 0.7, "width_percent": 0.5, "height_percent": 0.08}],
        },
        work_root=work_root,
    )
    res_auto = service.retry_job(job_auto["job_id"], work_root=str(work_root))
    assert res_auto["ok"] is True
    assert res_auto["job"]["dynamic_mask_tracks"] == []
    assert res_auto["job"]["mask_boxes"] == []
    assert res_auto["job"]["detected_subtitle_band"] == {}

    # Manual mask_mode keeps manual_mask_boxes intact across retry_job
    job_man = job_store.create_job(
        "https://www.douyin.com/video/7700000000000000882",
        profile_slug="hay_ho_moi_ngay",
        mask_mode="manual",
        work_root=work_root,
    )
    manual_box = [{"x_percent": 0.12, "y_percent": 0.74, "width_percent": 0.76, "height_percent": 0.08, "region": "manual"}]
    job_store.update_job(
        job_man["job_id"],
        {
            "status": "done",
            "source_video": str(src_auto),
            "segments": [{"id": 1, "start_ms": 0, "end_ms": 2000, "vi_text": "Test"}],
            "manual_mask_boxes": manual_box,
        },
        work_root=work_root,
    )
    res_man = service.retry_job(job_man["job_id"], work_root=str(work_root))
    assert res_man["ok"] is True
    assert res_man["job"]["manual_mask_boxes"] == manual_box


def test_qa_verify_never_deletes_confirmed_cjk_tracks_when_masked_preview_hides_text(tmp_path, monkeypatch):
    """When frosted preview cleanly hides CJK text, Gemini QA seeing chinese_sub_visible=False must NOT wipe confirmed CJK tracks."""
    fr = tmp_path / "cjk_frame.jpg"
    Image.new("RGB", (540, 960), (20, 20, 20)).save(fr)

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
            "reason": "No Chinese visible on already-masked preview",
        },
    )
    cand_boxes = [{"x_percent": 0.10, "y_percent": 0.71, "width_percent": 0.80, "height_percent": 0.09, "region": "bottom_sub", "sample_text": "放冰箱冷冻"}]
    cand_tracks = [
        {"start_sec": 0.0, "end_sec": 12.0, "x_percent": 0.15, "y_percent": 0.71, "width_percent": 0.70, "height_percent": 0.09, "region": "bottom_sub", "sample_text": "放冰箱冷冻"},
        {"start_sec": 12.0, "end_sec": 30.0, "x_percent": 0.12, "y_percent": 0.71, "width_percent": 0.76, "height_percent": 0.09, "region": "bottom_sub", "sample_text": "大小网格各来一片"},
    ]
    qa_res = subtitle_detector.qa_verify_and_refine_subtitle_mask(
        str(fr),
        str(tmp_path / "qa_cjk"),
        duration_sec=30.0,
        src_w=1080,
        src_h=1920,
        mask_boxes=cand_boxes,
        dynamic_tracks=cand_tracks,
        use_gemini=True,
        use_easyocr=False,
    )
    assert qa_res["clear_all_masks"] is False
    assert len(qa_res["mask_boxes"]) == 1
    assert len(qa_res["dynamic_mask_tracks"]) == 2


def test_render_endpoint_resets_stale_ocr_and_rotates_bgm(tmp_path, monkeypatch):
    """POST /api/reup/jobs/<id>/render clears stale auto_ocr tracks and moves previous BGM into exclude_bgm_filenames."""
    import app_ui
    import bgm_drive_sync
    from reup_studio import job_store, service

    work_root = tmp_path / "reup_jobs_isolated"
    work_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(job_store, "DEFAULT_REUP_WORK_DIR", work_root)
    monkeypatch.setattr(reup_settings, "DEFAULT_REUP_SETTINGS_PATH", tmp_path / "reup_settings.json")
    monkeypatch.setattr(reup_settings, "DEFAULT_PROFILE_SETTINGS_PATH", tmp_path / "reup_profile_settings.json")

    render_calls = []
    monkeypatch.setattr(service, "start_render_async", lambda jid, **kw: render_calls.append((jid, kw)))

    src_mp4 = tmp_path / "ready_src.mp4"
    src_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")

    job = job_store.create_job(
        "https://www.douyin.com/video/7700000000000000991",
        profile_slug="hay_ho_moi_ngay",
        mask_mode="auto_ocr",
        work_root=work_root,
    )
    jid = job["job_id"]
    job_store.update_job(
        jid,
        {
            "status": "done",
            "output_filename": "reup/hay_ho_moi_ngay/old_clip/old_clip.mp4",
            "source_video": str(src_mp4),
            "segments": [{"id": 1, "start_ms": 0, "end_ms": 2500, "vi_text": "Câu thử nghiệm"}],
            "selected_bgm": {"filename": "My_Sunset_Feint.mp3", "display_name": "My Sunset — Feint", "path": str(src_mp4)},
            "detected_subtitle_band": {"detected": True, "source": "old"},
            "mask_boxes": [{"x_percent": 0.1, "y_percent": 0.7, "width_percent": 0.8, "height_percent": 0.09}],
            "dynamic_mask_tracks": [{"start_sec": 0.0, "end_sec": 5.0, "x_percent": 0.1, "y_percent": 0.7, "width_percent": 0.8, "height_percent": 0.09}],
        },
        work_root=work_root,
    )

    client = app_ui.app.test_client()
    resp = client.post(f"/api/reup/jobs/{jid}/render", json={"override_settings": {"bgm_choice": "auto_ai"}})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert body["mode"] == "render"
    assert len(render_calls) == 1

    updated = job_store.get_job(jid, work_root=work_root)
    assert updated["dynamic_mask_tracks"] == []
    assert updated["mask_boxes"] == []
    assert updated["selected_bgm"] is None
    assert "My_Sunset_Feint.mp3" in updated["exclude_bgm_filenames"]

    # Also verify select_bgm_for_script skips single-track primary mood in recent_filenames to pick a fresh track
    bgm_dir = tmp_path / "bgm_files"
    bgm_dir.mkdir(parents=True, exist_ok=True)
    t1 = bgm_dir / "My_Sunset_Feint.mp3"
    t2 = bgm_dir / "Fresh_Lofi_Beat.mp3"
    t1.write_bytes(b"ID3" + b"\x00" * 8192)
    t2.write_bytes(b"ID3" + b"\x00" * 8192)
    fake_manifest = {
        "items": [
            {"id": "1", "filename": "My_Sunset_Feint.mp3", "name": "My Sunset", "category": "upbeat", "has_vocal": False},
            {"id": "2", "filename": "Fresh_Lofi_Beat.mp3", "name": "Fresh Lofi", "category": "lofi", "has_vocal": False},
        ]
    }
    monkeypatch.setattr(bgm_drive_sync, "load_bgm_manifest", lambda *a, **kw: fake_manifest)
    picked = bgm_drive_sync.select_bgm_for_script(
        "auto_ai",
        script_bgm_mood=["upbeat", "lofi"],
        recent_filenames=["My_Sunset_Feint.mp3"],
        bgm_dir=bgm_dir,
    )
    assert picked is not None
    assert picked["filename"] == "Fresh_Lofi_Beat.mp3"


def test_untimestamped_gemini_qa_leak_never_inflates_all_dynamic_tracks(tmp_path, monkeypatch):
    """Regression for san_anh_bo_bien: an untimestamped Gemini QA box at t=2s must relocate ONLY the misaligned intro track and never bloat all 1-line tracks to 0.166."""
    import numpy as np

    dummy_rgb = np.zeros((576, 1024, 3), dtype=np.uint8)
    monkeypatch.setattr(
        subtitle_detector,
        "_read_qa_sample_frames",
        lambda *a, **k: [(2.0, dummy_rgb), (12.0, dummy_rgb), (22.0, dummy_rgb)],
    )
    monkeypatch.setattr(subtitle_detector, "_scan_masked_preview_for_leaked_subtitles", lambda *a, **k: [])
    calls = {"n": 0}

    def fake_gemini_qa(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "passed": False,
                "chinese_sub_visible": True,
                # Untimestamped exposed box at real subtitle row y=0.821 (only uncovered at t=2.0s where track 0 sat at y=0.738)
                "exposed_src_boxes": [
                    {"x_percent": 0.28, "y_percent": 0.821, "width_percent": 0.44, "height_percent": 0.066, "region": "bottom_sub"}
                ],
                "mask_wrong_position": True,
                "vn_sub_aligned": True,
                "reason": "Intro frame sub uncovered below misaligned shirt box",
            }
        return {
            "passed": True,
            "chinese_sub_visible": False,
            "exposed_src_boxes": [],
            "mask_wrong_position": False,
            "vn_sub_aligned": True,
            "reason": "clean",
        }

    monkeypatch.setattr(subtitle_detector, "_run_gemini_vision_qa", fake_gemini_qa)

    tracks = [
        {"start_sec": 0.0, "end_sec": 4.5, "x_percent": 0.25, "y_percent": 0.738, "width_percent": 0.50, "height_percent": 0.070, "line_count": 1, "confidence": 0.0, "sample_text": "醮o ?蕙W7[园"},
        {"start_sec": 4.5, "end_sec": 10.0, "x_percent": 0.26, "y_percent": 0.821, "width_percent": 0.48, "height_percent": 0.070, "line_count": 1, "confidence": 0.91, "sample_text": "你好漂亮可以拍张照吗"},
        {"start_sec": 10.0, "end_sec": 18.0, "x_percent": 0.28, "y_percent": 0.821, "width_percent": 0.44, "height_percent": 0.070, "line_count": 1, "confidence": 0.89, "sample_text": "我正在找人拍照"},
        {"start_sec": 18.0, "end_sec": 30.0, "x_percent": 0.27, "y_percent": 0.821, "width_percent": 0.46, "height_percent": 0.070, "line_count": 1, "confidence": 0.93, "sample_text": "谢谢你的配合"},
    ]
    qa_res = subtitle_detector.qa_verify_and_refine_subtitle_mask(
        "dummy.mp4",
        str(tmp_path),
        duration_sec=30.0,
        src_w=1024,
        src_h=576,
        frame_mode="blur_bg",
        mask_boxes=[{"x_percent": 0.26, "y_percent": 0.821, "width_percent": 0.48, "height_percent": 0.070, "region": "bottom_sub"}],
        dynamic_tracks=tracks,
        max_sub_height_percent=0.09,
        use_gemini=True,
        use_easyocr=False,
    )
    out_tracks = qa_res["dynamic_mask_tracks"]
    assert len(out_tracks) == 4
    # Later slim tracks MUST stay untouched at 0.070 (never inflated to 0.166!)
    for tr in out_tracks[1:]:
        assert tr["height_percent"] == 0.070
        assert tr["y_percent"] == 0.821
    # Intro misaligned track is relocated onto ~0.816..0.825 with slim height (<= 0.082), not stretched 0.738..0.891
    assert 0.810 <= out_tracks[0]["y_percent"] <= 0.830
    assert out_tracks[0]["height_percent"] <= 0.082
    assert qa_res["mask_height_percent"] <= 0.082


def test_strip_ocr_and_hybrid_stabilizer_reject_tshirt_mixed_ascii_hallucinations(monkeypatch):
    """Ensure zero/low-conf mixed-ASCII T-shirt OCR hits ('BALENCIAGA' -> '醮o ?蕙W7[园') are rejected and snapped to slim 1-line anchor."""
    import numpy as np

    class FakeReader:
        def readtext(self, img, **kwargs):
            sh, sw = img.shape[:2]
            # Strip covers [0.55 .. 0.95] (height = 0.40 of frame)
            # Hit 1: T-shirt hallucination at full-frame y=0.738..0.798 -> strip y_loc = (0.738-0.55)/0.40 = 0.47 .. 0.62
            b_shirt = [[sw * 0.30, sh * 0.47], [sw * 0.68, sh * 0.47], [sw * 0.68, sh * 0.62], [sw * 0.30, sh * 0.62]]
            # Hit 2: Real Chinese 1-line subtitle at full-frame y=0.825..0.885 -> strip y_loc = 0.6875 .. 0.8375
            b_sub = [[sw * 0.25, sh * 0.688], [sw * 0.75, sh * 0.688], [sw * 0.75, sh * 0.838], [sw * 0.25, sh * 0.838]]
            return [
                (b_shirt, "醮o ?蕙W7[园", 0.02),
                (b_sub, "你好漂亮可以拍张照吗", 0.92),
            ]

    monkeypatch.setattr(subtitle_detector, "_get_easyocr_reader", lambda: FakeReader())
    strip = np.zeros((160, 540, 3), dtype=np.uint8)
    anchor = {"x_percent": 0.25, "y_percent": 0.821, "width_percent": 0.50, "height_percent": 0.070}
    box = subtitle_detector._detect_sub_in_strip_numpy(strip, 0.55, 0.95, use_easyocr=True, anchor_box=anchor)
    assert box is not None
    assert box["y_percent"] >= 0.810
    assert box["height_percent"] <= 0.076

    # Also verify _stabilize_hybrid_anchor_tracks snaps any remaining low-conf off-anchor 1-line outlier in (0.030..0.10) gap
    raw_tracks = [
        {"start_sec": 0.0, "end_sec": 3.0, "x_percent": 0.30, "y_percent": 0.738, "width_percent": 0.40, "height_percent": 0.070, "line_count": 1, "confidence": 0.05},
        {"start_sec": 3.0, "end_sec": 6.0, "x_percent": 0.25, "y_percent": 0.821, "width_percent": 0.50, "height_percent": 0.068, "line_count": 1, "confidence": 0.90},
        {"start_sec": 6.0, "end_sec": 9.0, "x_percent": 0.26, "y_percent": 0.822, "width_percent": 0.48, "height_percent": 0.068, "line_count": 1, "confidence": 0.92},
        {"start_sec": 9.0, "end_sec": 12.0, "x_percent": 0.24, "y_percent": 0.820, "width_percent": 0.52, "height_percent": 0.069, "line_count": 1, "confidence": 0.91},
        {"start_sec": 12.0, "end_sec": 15.0, "x_percent": 0.27, "y_percent": 0.821, "width_percent": 0.46, "height_percent": 0.068, "line_count": 1, "confidence": 0.94},
    ]
    stabilized = subtitle_detector._stabilize_hybrid_anchor_tracks(raw_tracks, duration_sec=15.0, max_sub_height=0.09, anchor_box=anchor)
    for st in stabilized:
        assert 0.815 <= st["y_percent"] <= 0.828
        assert st["height_percent"] <= 0.072



