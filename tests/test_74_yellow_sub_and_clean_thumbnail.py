"""Tests for Option A1 + B3 + C1: Yellow-Outline Subtitles/Covers & 3-Layer CJK-Clean Thumbnail Engine."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(SRC_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import app_ui
import reup_cover
import reup_pipeline
import reup_settings
import reup_studio


def _find_cjk_font(size: int = 44):
    for fp in (
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
    ):
        if os.path.isfile(fp):
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _render_video_from_imgs(img_durations: list[tuple[Path, float]], out_mp4: Path) -> Path:
    ffmpeg = reup_pipeline.get_ffmpeg_exe()
    ffconcat = out_mp4.parent / "thumbs_vid.ffconcat"
    lines = ["ffconcat version 1.0"]
    for p, dur in img_durations:
        lines.append(f"file '{str(p).replace(chr(92), '/')}'")
        lines.append(f"duration {dur:.2f}")
    lines.append(f"file '{str(img_durations[-1][0]).replace(chr(92), '/')}'")
    ffconcat.write_text("\n".join(lines) + "\n", encoding="utf-8")
    res = subprocess.run(
        [
            ffmpeg, "-y", "-nostdin",
            "-f", "concat", "-safe", "0", "-i", str(ffconcat),
            "-vf", "fps=15,format=yuv420p",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(out_mp4),
        ],
        capture_output=True, text=True, timeout=30,
    )
    assert res.returncode == 0 and out_mp4.is_file(), res.stderr[-300:]
    return out_mp4


def test_yellow_subtitle_defaults_and_ui_parity(tmp_path):
    cfg = reup_settings.load_reup_settings(tmp_path / "missing.json")
    assert cfg["subtitle_color"] == "#FFE135"
    assert cfg["subtitle_outline_color"] == "#000000"
    assert cfg["thumbnail_sanitize_cjk"] is True
    assert cfg["thumbnail_fallback_gemini_on_cjk"] is True

    saved = reup_settings.save_reup_settings({"cover_style": "yellow_outline"}, tmp_path / "cfg.json")
    assert saved["cover_style"] == "yellow_outline"

    app_txt = (ROOT_DIR / "app_ui.py").read_text(encoding="utf-8")
    web_txt = (ROOT_DIR / "web" / "index.html").read_text(encoding="utf-8")
    for marker in ("yellow_outline", "thumbnail_sanitize_cjk", "#FFE135", "Bìa sót chữ Trung"):
        assert marker in app_txt, f"Missing {marker} in app_ui.py"
        assert marker in web_txt, f"Missing {marker} in web/index.html"


def test_cover_layer1_prefers_zero_cjk_frame_over_sharp_chinese_text_frame(tmp_path):
    # Frame 1 (first half): bright landscape WITH bold Chinese text (high sharp edges!)
    f_dirty = tmp_path / "dirty.jpg"
    im1 = Image.new("RGB", (540, 960), (24, 58, 92))
    d1 = ImageDraw.Draw(im1)
    d1.rectangle([40, 200, 500, 320], fill=(20, 20, 20))
    d1.text((55, 225), "测试中文字幕不要选这帧", font=_find_cjk_font(42), fill=(255, 255, 255))
    im1.save(f_dirty)

    # Frame 2 (second half): warm gradient scene + white border with ZERO Chinese characters
    f_clean = tmp_path / "clean.jpg"
    im2 = Image.new("RGB", (540, 960), (35, 110, 82))
    d2 = ImageDraw.Draw(im2)
    d2.rectangle([80, 300, 460, 620], fill=(210, 140, 60))
    im2.save(f_clean)

    vid = _render_video_from_imgs([(f_dirty, 2.0), (f_clean, 3.0)], tmp_path / "mixed.mp4")
    out_jpg = tmp_path / "cover.jpg"
    res = reup_cover.generate_reup_cover(
        str(vid), "Mẹo hay cực đỉnh nè!", str(out_jpg),
        cover_style="yellow_outline", sanitize_cjk=True, fallback_to_gemini_on_cjk=False,
    )
    assert res["ok"] is True
    assert res["thumbnail_cjk_clean"] is True
    assert res["thumbnail_cjk_source_count"] == 0, f"Should have picked 0-CJK frame directly, got: {res}"
    # Verify chosen base color comes from the clean green frame (G > R, B), not dark blue dirty frame
    arr = np.asarray(Image.open(out_jpg).convert("RGB"), dtype=np.float32)
    sample_bg = arr[10:90, 10:120]
    assert float(sample_bg[:, :, 1].mean()) > float(sample_bg[:, :, 2].mean()) + 10.0


def test_cover_layers2_3_sanitize_persistent_cjk_and_render_yellow_outline(tmp_path):
    # Every single frame has big Chinese intro/sticker text across center + bottom CJK note
    f_all = tmp_path / "always_cjk.jpg"
    im = Image.new("RGB", (540, 960), (36, 48, 72))
    d = ImageDraw.Draw(im)
    # Uniform calm bands behind both Chinese text spots so clean-patch/inpaint wipes 100% cleanly
    font = _find_cjk_font(44)
    d.text((65, 220), "全部都是中文", font=font, fill=(255, 255, 255))
    d.text((70, 740), "千万不要错过", font=font, fill=(255, 230, 80))
    im.save(f_all)

    vid = _render_video_from_imgs([(f_all, 2.5)], tmp_path / "all_cjk.mp4")
    out_jpg = tmp_path / "sanitized_outline.jpg"
    res = reup_cover.generate_reup_cover(
        str(vid), "Bí kíp hay quá trời luôn", str(out_jpg),
        cover_style="yellow_outline",
        label_position="upper",
        label_bg_color="#FFE135",
        sanitize_cjk=True,
        fallback_to_gemini_on_cjk=False,
    )
    assert res["ok"] is True
    assert res["cover_style"] == "yellow_outline"
    assert res["thumbnail_cjk_source_count"] >= 1
    assert res["thumbnail_cjk_healed_count"] >= 1
    assert res["thumbnail_cjk_clean"] is True, f"Lingering CJK reported: {res}"

    # Verify bright yellow outline title text rendered in upper 1/3 (#FFE135: high R, high G, low B)
    out_im = Image.open(out_jpg).convert("RGB")
    out_arr = np.asarray(out_im, dtype=np.uint8)
    upper_strip = out_arr[60:320, 40:500]
    yellow_px = np.sum((upper_strip[:, :, 0] > 210) & (upper_strip[:, :, 1] > 180) & (upper_strip[:, :, 2] < 100))
    assert int(yellow_px) >= 250, f"Expected vivid yellow outline text pixels in upper strip, found {yellow_px}"
    # Verify bottom strip where CJK sat no longer detects any CJK box
    bot_crop = out_im.crop((0, 680, 540, 860))
    rem_bot = reup_cover._scan_cjk_boxes_rgb(bot_crop)
    assert not rem_bot, f"Residual CJK remained in bottom strip: {rem_bot}"


def test_api_regenerate_thumbnail_persists_cjk_qa_meta(tmp_path, monkeypatch):
    final_dir = tmp_path / "final"
    vdir = final_dir / "reup" / "hay_ho" / "2026-12-17_test-cover"
    vdir.mkdir(parents=True)
    f_clean = tmp_path / "clean_api.jpg"
    Image.new("RGB", (360, 640), (30, 80, 50)).save(f_clean)
    mp4 = _render_video_from_imgs([(f_clean, 1.8)], vdir / "2026-12-17_test-cover.mp4")
    (vdir / "meta.json").write_text(json.dumps({
        "vault": "reup",
        "profile_slug": "hay_ho",
        "title": "Video hay xuất sắc",
        "video_file": mp4.name,
        "duration_sec": 1.8,
    }), encoding="utf-8")

    monkeypatch.setattr(app_ui, "FINAL_DIR", str(final_dir))
    monkeypatch.setattr(reup_settings, "DEFAULT_PROFILE_SETTINGS_PATH", tmp_path / "prof.json")
    client = app_ui.app.test_client()
    r = client.post("/api/video/regenerate_thumbnail", json={
        "folder": "reup/hay_ho/2026-12-17_test-cover",
        "cover_style": "yellow_outline",
    })
    assert r.status_code == 200, r.get_data(as_text=True)
    d = r.get_json()
    assert d["success"] is True
    assert d["source"] == "reup_yellow_outline"
    assert d["thumbnail_cjk_clean"] is True
    saved_meta = json.loads((vdir / "meta.json").read_text(encoding="utf-8"))
    assert saved_meta["thumbnail_cjk_clean"] is True
    assert saved_meta["cover_style"] == "yellow_outline"
