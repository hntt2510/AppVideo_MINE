"""Tests for Same-Frame Patch Clone (`patch_clone`) and Portrait/Landscape Auto Cover Mode (`auto_by_aspect`)."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
import numpy as np
from PIL import Image

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(SRC_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import app_ui
import reup_pipeline
import reup_settings
import reup_studio
from reup_studio import subtitle_detector as sub_det


def _make_silent_wav(path: Path, dur_sec: float = 2.5) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = reup_pipeline.get_ffmpeg_exe()
    res = subprocess.run(
        [
            ffmpeg, "-y", "-nostdin",
            "-f", "lavfi", "-i", f"anullsrc=r=44100:cl=stereo:d={dur_sec:.2f}",
            "-acodec", "pcm_s16le", str(path),
        ],
        capture_output=True, text=True, timeout=20,
    )
    assert res.returncode == 0 and path.is_file()
    return path


def _write_ass(path: Path, text: str = "Sub Việt mới gọn gàng", y_pct: float = 0.80, play_res_y: int = 1920) -> Path:
    margin_v = max(40, min(play_res_y - 40, int(round((1.0 - y_pct) * play_res_y))))
    path.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: "
        + str(play_res_y)
        + "\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,Arial,40,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,1,0,0,0,100,100,0,0,1,3,0,2,60,60,{margin_v},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        f"Dialogue: 0,0:00:00.20,0:00:02.20,Default,,0,0,0,,{text}\n",
        encoding="utf-8",
    )
    return path


def test_auto_by_aspect_cover_and_subtitle_rules(tmp_path):
    # Default config in reup_settings must resolve Portrait -> patch_clone & Landscape -> frosted_white
    cfg = reup_settings.load_reup_settings(tmp_path / "missing.json")
    assert cfg["subtitle_cover_mode"] == "auto_by_aspect"
    assert cfg["subtitle_position_mode"] == "auto_by_aspect"

    assert reup_pipeline._resolve_subtitle_cover_mode("auto_by_aspect", 1080, 1920) == "patch_clone"
    assert reup_pipeline._resolve_subtitle_cover_mode("auto_by_aspect", 720, 1280) == "patch_clone"
    assert reup_pipeline._resolve_subtitle_cover_mode("auto_by_aspect", 1920, 1080) == "frosted_white"
    assert reup_pipeline._resolve_subtitle_cover_mode("auto_by_aspect", 1080, 1080) == "frosted_white"
    assert reup_pipeline._resolve_subtitle_cover_mode("patch_clone", 1920, 1080) == "patch_clone"

    # Portrait keeps Vietnamese subtitles right on Red Box (`at_old_sub`), Landscape places below foreground (`below_video`)
    p_layout = reup_pipeline.compute_effective_subtitle_layout(
        1080, 1920, 1080, 1920, frame_mode="blur_bg", subtitle_position_mode="auto_by_aspect",
        mask_boxes=[{"x_percent": 0.15, "y_percent": 0.78, "width_percent": 0.70, "height_percent": 0.08, "region": "bottom_sub"}],
    )
    assert p_layout["mode"] == "at_old_sub"

    l_layout = reup_pipeline.compute_effective_subtitle_layout(
        1920, 1080, 1080, 1920, frame_mode="blur_bg", subtitle_position_mode="auto_by_aspect",
        mask_boxes=[{"x_percent": 0.15, "y_percent": 0.80, "width_percent": 0.70, "height_percent": 0.10, "region": "bottom_sub"}],
    )
    assert l_layout["mode"] == "below_video"
    assert l_layout["subtitle_y_percent"] >= 0.70


def test_pick_clean_patch_source_avoids_busy_edges_and_matches_color():
    # Deep teal/navy frame: busy checkered subject directly left/above sub [x=0.10..0.55], clean smooth right-upper area [x=0.55..0.95]
    h, w = 640, 360
    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[:, :] = (40, 30, 22)  # calm dark teal/navy background
    # Add noisy high-contrast grid on the left side directly above subtitle
    for yy in range(int(h * 0.25), int(h * 0.72), 12):
        for xx in range(int(w * 0.05), int(w * 0.56), 12):
            if ((yy // 12) + (xx // 12)) % 2 == 0:
                img[yy:yy + 8, xx:xx + 8] = (230, 225, 210)
    # Target box (Red Box) at bottom center-right with fake red stripe inside it
    tbox = {"x_percent": 0.22, "y_percent": 0.78, "width_percent": 0.42, "height_percent": 0.08}
    ty0, ty1 = int(h * 0.78), int(h * 0.86)
    tx0, tx1 = int(w * 0.22), int(w * 0.64)
    img[ty0:ty1, tx0:tx1] = (20, 30, 220)

    px, py = sub_det.pick_clean_patch_source_for_box(img, tbox)
    # Verify chosen White Box does NOT overlap target box and avoids noisy left area
    assert px >= 0.0 and py >= 0.0
    assert (py + 0.08 <= 0.78) or (py >= 0.86) or (px + 0.42 <= 0.22) or (px >= 0.64)
    px_i0, px_i1 = int(w * px), int(w * (px + 0.42))
    py_i0, py_i1 = int(h * py), int(h * (py + 0.08))
    chosen_std = float(img[py_i0:py_i1, px_i0:px_i1].std())
    assert chosen_std < 8.0, f"Expected calm clean background patch, got noisy std={chosen_std} at ({px}, {py})"


def test_ffmpeg_render_patch_clone_erases_red_box_cleanly_portrait_and_mirror(tmp_path):
    # Create portrait 540x960 source with rich blue/slate background (#1a2c3e), white subject hand near center-left,
    # bright red/orange fake Chinese sub bar inside Red Box [x=0.20..0.80, y=0.78..0.86], clean upper-right sky
    src_mp4 = tmp_path / "portrait_src.mp4"
    wav_path = _make_silent_wav(tmp_path / "aud.wav", dur_sec=2.0)
    ass_path = _write_ass(tmp_path / "sub.ass", text="", y_pct=0.82)
    ffmpeg = reup_pipeline.get_ffmpeg_exe()
    res = subprocess.run(
        [
            ffmpeg, "-y", "-nostdin",
            "-f", "lavfi", "-i", "color=c=#1a2c3e:s=540x960:r=25:d=2.0",
            "-vf", (
                "drawbox=x=108:y=749:w=324:h=77:color=red@1.0:t=fill,"
                "drawbox=x=40:y=420:w=220:h=160:color=yellow@1.0:t=fill"
            ),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src_mp4),
        ],
        capture_output=True, text=True, timeout=25,
    )
    assert res.returncode == 0 and src_mp4.is_file()

    # Dynamic timed tracks using auto_by_aspect (resolves -> patch_clone on 540x960 portrait!)
    out_mp4 = tmp_path / "out_patch.mp4"
    tracks = [
        {"start_sec": 0.1, "end_sec": 0.9, "x_percent": 0.20, "y_percent": 0.78, "width_percent": 0.60, "height_percent": 0.08, "region": "bottom_sub", "patch_src_x_percent": 0.30, "patch_src_y_percent": 0.14},
        {"start_sec": 0.95, "end_sec": 1.9, "x_percent": 0.20, "y_percent": 0.78, "width_percent": 0.60, "height_percent": 0.08, "region": "bottom_sub", "patch_src_x_percent": 0.30, "patch_src_y_percent": 0.14},
    ]
    reup_pipeline.render_reup_video(
        str(src_mp4), str(wav_path), str(ass_path), str(out_mp4),
        frame_mode="fill_crop",
        mask_old_sub=True,
        anti_reup=False,
        mirror_video=True,
        subtitle_cover_mode="auto_by_aspect",
        mask_feather_px=10,
        mask_boxes=tracks,
        watermark_center_enabled=False,
    )
    assert out_mp4.is_file()

    # Probe rendered frame at t=0.5s (in 1080x1920): center of Red Box must match #1a2c3e dark blue background, NOT red and NOT frosted white!
    chk_jpg = tmp_path / "chk.jpg"
    subprocess.run(
        [ffmpeg, "-y", "-nostdin", "-ss", "0.5", "-i", str(out_mp4), "-vframes", "1", "-q:v", "2", str(chk_jpg)],
        capture_output=True, check=True,
    )
    arr = np.asarray(Image.open(chk_jpg).convert("RGB"), dtype=np.float32)
    red_box_patch = arr[int(1920 * 0.80):int(1920 * 0.84), int(1080 * 0.35):int(1080 * 0.65)]
    mean_r, mean_g, mean_b = float(red_box_patch[:, :, 0].mean()), float(red_box_patch[:, :, 1].mean()), float(red_box_patch[:, :, 2].mean())
    # Original red bar had R~255, G~0, B~0; frosted_white pushes gray>75; patch_clone preserves #1a2c3e (B > G > R, R < 45)
    assert mean_r < 45.0 and mean_b > mean_r + 18.0, f"Expected dark-blue same-frame patch over Red Box, got RGB=({mean_r:.1f}, {mean_g:.1f}, {mean_b:.1f})"


def test_wysiwyg_preview_and_ui_sync_for_patch_clone(tmp_path, monkeypatch):
    work_root = tmp_path / "jobs_patch"
    monkeypatch.setattr(reup_studio.job_store, "DEFAULT_REUP_WORK_DIR", work_root)
    monkeypatch.setattr(reup_settings, "DEFAULT_PROFILE_SETTINGS_PATH", tmp_path / "prof.json")
    monkeypatch.setattr(reup_settings, "DEFAULT_REUP_SETTINGS_PATH", tmp_path / "global.json")

    frame_p = tmp_path / "src_frame.jpg"
    img = np.zeros((960, 540, 3), dtype=np.uint8)
    img[:, :] = (32, 68, 42)  # clean green background
    img[740:830, 100:440] = (230, 40, 40)  # bright red sub band at bottom
    Image.fromarray(img, mode="RGB").save(frame_p)

    job = reup_studio.job_store.create_job(
        source_url="https://www.douyin.com/video/777",
        work_root=work_root,
        profile_slug="dung_tin_doi_mat",
    )
    jid = job["job_id"]
    reup_studio.job_store.update_job(
        jid,
        {
            "preview_frame": str(frame_p),
            "source_width": 540,
            "source_height": 960,
            "mask_mode": "manual",
            "manual_mask_boxes": [{
                "x_percent": 0.18,
                "y_percent": 0.77,
                "width_percent": 0.64,
                "height_percent": 0.09,
                "patch_src_x_percent": 0.18,
                "patch_src_y_percent": 0.15,
                "region": "manual_1",
            }],
        },
        work_root=work_root,
    )
    updated = reup_studio.update_mask_config(
        jid,
        subtitle_cover_mode="auto_by_aspect",
        patch_src_mode="manual",
        patch_src_x_percent=0.20,
        patch_src_y_percent=0.18,
        sync_to_settings=False,
        work_root=work_root,
    )
    assert updated["settings_snapshot"]["subtitle_cover_mode"] == "auto_by_aspect"
    assert updated["settings_snapshot"]["patch_src_x_percent"] == 0.2

    jpg_bytes = reup_studio.render_job_wysiwyg_preview(
        jid,
        preview_mode="full",
        show_ocr_boxes=False,
        override_cfg={"frame_mode": "fill_crop", "anti_reup": False, "subtitles_enabled": False},
        work_root=work_root,
    )
    assert jpg_bytes
    out_arr = np.asarray(Image.open(io.BytesIO(jpg_bytes)).convert("RGB"), dtype=np.float32)
    patched = out_arr[int(1920 * 0.79):int(1920 * 0.84), int(1080 * 0.30):int(1080 * 0.70)]
    assert float(patched[:, :, 1].mean()) > float(patched[:, :, 0].mean()) + 20.0

    # UI parity check between app_ui.py and web/index.html
    app_txt = (ROOT_DIR / "app_ui.py").read_text(encoding="utf-8")
    web_txt = (ROOT_DIR / "web" / "index.html").read_text(encoding="utf-8")
    for marker in ("auto_by_aspect", "patch_clone", "reup-patch-source-box", "startPatchSrcDrag", "resetPatchSrcToAuto"):
        assert marker in app_txt, f"Missing {marker} in app_ui.py"
        assert marker in web_txt, f"Missing {marker} in web/index.html"
