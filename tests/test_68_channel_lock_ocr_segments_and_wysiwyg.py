"""Tests for Channel Lock routing, Segment-Locked OCR, Single-Pass Timeline Alpha Matte, and 1:1 WYSIWYG Zoom Preview."""

from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path
from PIL import Image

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


def _make_sample_video_with_subs(path: Path) -> Path:
    """Create a 4.0s landscape test video with bright text-like bar during [0.4..1.5] and [2.4..3.5]."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = reup_pipeline.get_ffmpeg_exe()
    cmd = [
        ffmpeg, "-y", "-nostdin",
        "-f", "lavfi", "-i", "color=c=#1b2838:s=640x360:r=25:d=4.0",
        "-vf", (
            "drawbox=x=120:y=295:w=400:h=32:color=white@0.95:t=fill:enable='between(t,0.4,1.5)',"
            "drawbox=x=120:y=295:w=400:h=32:color=white@0.95:t=fill:enable='between(t,2.4,3.5)'"
        ),
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert res.returncode == 0 and path.is_file(), f"ffmpeg seed failed: {res.stderr[-300:]}"
    return path


def _make_silent_wav(path: Path, dur_sec: float = 4.0) -> Path:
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


def test_channel_lock_dispatch_and_job_profile_switch(tmp_path, monkeypatch):
    work_root = tmp_path / "jobs_lock"
    monkeypatch.setattr(reup_studio.job_store, "DEFAULT_REUP_WORK_DIR", work_root)
    monkeypatch.setattr(reup_studio, "start_job_async", lambda *a, **kw: None)
    monkeypatch.setattr(reup_studio.service, "start_job_async", lambda *a, **kw: None)
    monkeypatch.setattr(reup_studio, "start_render_async", lambda *a, **kw: None)
    monkeypatch.setattr(reup_studio, "run_prepare_stage", lambda jid, **kw: reup_studio.get_job(jid, work_root=work_root))
    monkeypatch.setattr(
        reup_studio,
        "run_render_stage",
        lambda jid, **kw: reup_studio.job_store.update_job(jid, {"status": "done"}, work_root=work_root),
    )

    store = CreatorReupStore(data_dir=str(tmp_path / "cr_lock"))
    vk = "douyin:7645198168321248562"
    url = "https://www.douyin.com/video/7645198168321248562"
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO creator_videos (
                video_key, source_platform, source_video_id, creator_key, creator_id,
                video_url, canonical_url, target_profile_slug, filter_status, passed_filter,
                rights_status, dedup_status, first_seen_at, last_seen_at, raw_json
            ) VALUES (?, 'douyin', '7645198168321248562', 'douyin:bidao', 'bidao',
                      ?, ?, 'sao_no_chay_duoc', 'passed', 1,
                      'approved_for_reup', 'new', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z', '{}')
            """,
            (vk, url, url),
        )
        conn.commit()

    monkeypatch.setattr(app_ui, "get_creator_reup_runtime", lambda: {"store": store})
    client = app_ui.app.test_client()

    try:
        # Frontend passes profile_slug='auto' AND a stale fallback_profile_slug='game_thu_tau_hai'
        resp = client.post(
            "/api/creator_reup/run_selected",
            json={
                "video_keys": [vk],
                "profile_slug": "auto",
                "fallback_profile_slug": "game_thu_tau_hai",
                "override_profile": False,
                "auto_render": True,
            },
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        data = resp.get_json()
        assert data.get("ok") is True or data.get("success") is True
        assert data["reup_studio_job_ids"]
        jid = data["reup_studio_job_ids"][0]
    finally:
        if getattr(app_ui, "_creator_reup_executor", None) is not None:
            app_ui._creator_reup_executor.shutdown(wait=True)
            app_ui._creator_reup_executor = None

    created_job = reup_studio.get_job(jid, work_root=work_root)
    assert created_job is not None
    assert created_job["profile_slug"] == "sao_no_chay_duoc"

    # Now switch profile via PUT /api/reup/jobs/<job_id>/profile
    sw_resp = client.put(f"/api/reup/jobs/{jid}/profile", json={"profile_slug": "ngon_nhu_me_nau"})
    assert sw_resp.status_code == 200, sw_resp.get_data(as_text=True)
    sw_data = sw_resp.get_json()
    assert sw_data["success"] is True
    assert sw_data["job"]["profile_slug"] == "ngon_nhu_me_nau"
    assert reup_studio.get_job(jid, work_root=work_root)["profile_slug"] == "ngon_nhu_me_nau"


def test_segment_locked_dynamic_ocr_and_long_line_expansion():
    segs = [
        {"start_ms": 1000, "end_ms": 3800, "original_text": "我们今天来做一个非常有趣的实验看看效果如何"},
        {"start_ms": 4050, "end_ms": 6200, "original_text": "短句子测试补漏"},
        # Large silent gap from 6.2s to 12.0s (5.8s gap!)
        {"start_ms": 12000, "end_ms": 15000, "original_text": "长段落连续讲解第一段"},
        {"start_ms": 15300, "end_ms": 18200, "original_text": "长段落连续讲解第二段"},
        {"start_ms": 18500, "end_ms": 24500, "original_text": "长段落连续讲解第三段需要多点探针"},
    ]
    probes = sub_det._build_temporal_probes(26.0, segments=segs, max_probes=360)
    assert len(probes) >= 5
    # Segment 5 is 6.0s (>=6s), so it should receive multiple probes along its speech window
    seg5_probes = [p for p in probes if 18.5 <= p[0] <= 24.5]
    assert len(seg5_probes) >= 2

    # Simulated raw tracks (>=4 hits to engage continuous-subtitle Hybrid Anchor):
    # - Seg 1 had narrow detection (w=0.22) despite 20 CJK chars -> must expand via char_width_pct * 20
    # - Seg 2 had NO detection -> bridged from Seg 1 (gap 0.25s <= 0.65s speech threshold) OR Step 4B fallback
    # - Silent gap [6.2..12.0] -> must NEVER be bridged into silent gap!
    raw_tracks = [
        {
            "start_sec": 1.0,
            "end_sec": 3.8,
            "x_percent": 0.39,
            "width_percent": 0.22,
            "y_percent": 0.87,
            "height_percent": 0.065,
            "confidence": 0.85,
            "sample_text": "我们今天来做一个非常",
        },
        {
            "start_sec": 12.0,
            "end_sec": 15.0,
            "x_percent": 0.35,
            "width_percent": 0.30,
            "y_percent": 0.87,
            "height_percent": 0.065,
            "confidence": 0.85,
            "sample_text": "长段落连续讲解第一段",
        },
        {
            "start_sec": 15.3,
            "end_sec": 18.2,
            "x_percent": 0.35,
            "width_percent": 0.30,
            "y_percent": 0.87,
            "height_percent": 0.065,
            "confidence": 0.85,
            "sample_text": "长段落连续讲解第二段",
        },
        {
            "start_sec": 18.5,
            "end_sec": 24.5,
            "x_percent": 0.32,
            "width_percent": 0.36,
            "y_percent": 0.87,
            "height_percent": 0.065,
            "confidence": 0.85,
            "sample_text": "长段落连续讲解第三段",
        },
    ]
    stabilized = sub_det._stabilize_hybrid_anchor_tracks(
        raw_tracks,
        duration_sec=26.0,
        max_sub_height=0.09,
        segments=segs,
        char_width_pct=0.025,
    )
    # Must expand seg 1 horizontally to cover 20 chars (~0.50+ width) instead of leaking at 0.22!
    t_seg1 = [t for t in stabilized if t["start_sec"] <= 2.4 <= t["end_sec"]]
    assert t_seg1 and t_seg1[0]["width_percent"] >= 0.45

    # Must NEVER bridge across silent pause [6.2s..12.0s] (check midpoint 9.0s has NO active mask)
    t_silence = [t for t in stabilized if t["start_sec"] < 9.0 < t["end_sec"]]
    assert not t_silence, f"Ghost mask leaked into silent gap: {t_silence}"

    # Must cover Seg 2 (speech midpoint 5.1s) via speech-gated bridging or Step 4B continuous fallback!
    t_seg2 = [t for t in stabilized if t["start_sec"] <= 5.1 <= t["end_sec"]]
    assert t_seg2, f"Missing mask during Seg 2 speech at 5.1s! tracks={stabilized}"


def test_ffmpeg_single_pass_timeline_alpha_matte_render(tmp_path):
    src_mp4 = _make_sample_video_with_subs(tmp_path / "src.mp4")
    wav_path = _make_silent_wav(tmp_path / "mix.wav", dur_sec=4.0)
    ass_path = tmp_path / "sub.ass"
    ass_path.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding\n"
        "Style: Sub,Arial,44,&H00FFFFFF,&H0000FFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,4,2,2,50,50,150,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:00.40,0:00:01.50,Sub,,0,0,0,,Khung che 1\n",
        encoding="utf-8",
    )

    # Create 25 rapid intervals to prove Single-Pass Timeline Alpha Matte handles >=20 windows cleanly
    many_boxes = []
    for i in range(12):
        st = round(0.4 + i * 0.08, 3)
        en = round(st + 0.07, 3)
        many_boxes.append({"start_sec": st, "end_sec": en, "x_percent": 0.16, "width_percent": 0.68, "y_percent": 0.80, "height_percent": 0.10})
    for i in range(13):
        st = round(2.4 + i * 0.08, 3)
        en = round(st + 0.07, 3)
        many_boxes.append({"start_sec": st, "end_sec": en, "x_percent": 0.16, "width_percent": 0.68, "y_percent": 0.80, "height_percent": 0.10})

    matte_dir = tmp_path / "matte_check"
    band_rects = []
    for bx_item in many_boxes:
        rx, ry, rw_b, rh_b = reup_pipeline._compute_subtitle_mask_rect(
            640, 360, 1080, 1920, "blur_bg", 1.0,
            bx_item["y_percent"], bx_item["height_percent"],
            mask_x_percent=bx_item["x_percent"], mask_width_percent=bx_item["width_percent"],
            mirror_video=False,
        )
        band_rects.append((rx & ~1, ry & ~1, rw_b & ~1, rh_b & ~1, bx_item["start_sec"], bx_item["end_sec"]))

    ux1, uy1, uw, uh, ffconcat_path = reup_pipeline._build_timeline_alpha_matte_band(
        band_rects,
        out_w=1080, out_h=1920,
        feather_px=16, target_dur=4.0, mask_dir=str(matte_dir), band_id=0,
    )
    assert os.path.isfile(ffconcat_path)
    assert uw % 2 == 0 and uh % 2 == 0
    assert ux1 % 2 == 0 and uy1 % 2 == 0

    out_mp4 = tmp_path / "out_render.mp4"
    res_mp4 = reup_pipeline.render_reup_video(
        str(src_mp4),
        str(wav_path),
        str(ass_path),
        str(out_mp4),
        frame_mode="blur_bg",
        mask_old_sub=True,
        anti_reup=False,
        duration_sec=4.0,
        subtitle_cover_mode="frosted_white",
        mask_blur_strength=18,
        mask_feather_px=16,
        mask_frost_opacity=0.35,
        mask_boxes=many_boxes,
        watermark_text="",
        watermark_center_enabled=False,
    )
    assert os.path.isfile(res_mp4) and os.path.getsize(res_mp4) > 5000

    # Check luminance in the white text bar region: dimmed/frosted during [0.9s] vs unmasked silent gap [1.9s]
    ffmpeg = reup_pipeline.get_ffmpeg_exe()
    masked_jpg = tmp_path / "f_masked.jpg"
    silent_jpg = tmp_path / "f_silent.jpg"
    subprocess.run([ffmpeg, "-y", "-nostdin", "-ss", "0.9", "-i", res_mp4, "-frames:v", "1", str(masked_jpg)], check=True, capture_output=True)
    subprocess.run([ffmpeg, "-y", "-nostdin", "-ss", "1.9", "-i", res_mp4, "-frames:v", "1", str(silent_jpg)], check=True, capture_output=True)
    from PIL import ImageStat
    with Image.open(masked_jpg) as m_im, Image.open(silent_jpg) as s_im:
        assert m_im.size == (1080, 1920)
        m_mean = ImageStat.Stat(m_im.crop((ux1 + 10, uy1 + 10, ux1 + uw - 10, uy1 + uh - 10)).convert("L")).mean[0]
        s_mean = ImageStat.Stat(s_im.crop((ux1 + 10, uy1 + 10, ux1 + uw - 10, uy1 + uh - 10)).convert("L")).mean[0]
        # During [0.9s] frosted mask covers white bar + white tint, clearly brighter than empty dark #1b2838 at [1.9s]
        assert m_mean > s_mean + 20.0, f"Expected frosted brightness during active interval ({m_mean:.1f} vs {s_mean:.1f})"


def test_wysiwyg_preview_modes_and_zoom_lightbox_ui(tmp_path, monkeypatch):
    work_root = tmp_path / "jobs_wysiwyg"
    monkeypatch.setattr(reup_studio.job_store, "DEFAULT_REUP_WORK_DIR", work_root)

    job = reup_studio.create_job(
        "https://www.douyin.com/video/7645198168321248999",
        profile_slug="sao_no_chay_duoc",
        title="Test WYSIWYG 1080x1920",
        work_root=work_root,
    )
    jid = job["job_id"]
    jdir = work_root / jid
    sample_jpg = jdir / "ocr_sample_0.jpg"
    im = Image.new("RGB", (1280, 720), (30, 60, 95))
    im.save(sample_jpg, format="JPEG", quality=90)
    pf_jpg = jdir / "preview_frame.jpg"
    im.save(pf_jpg, format="JPEG", quality=90)

    reup_studio.job_store.update_job(
        jid,
        {
            "duration_sec": 12.0,
            "preview_frame": str(pf_jpg),
            "ocr_sample_frames": [{
                "index": 0,
                "time_sec": 3.0,
                "file_path": str(sample_jpg),
                "boxes": [{"x_percent": 0.15, "width_percent": 0.70, "y_percent": 0.80, "height_percent": 0.10}],
            }],
            "dynamic_mask_tracks": [{
                "start_sec": 2.0, "end_sec": 4.5,
                "x_percent": 0.15, "width_percent": 0.70, "y_percent": 0.80, "height_percent": 0.10,
            }],
            "segments": [{
                "start_ms": 2000, "end_ms": 4500,
                "vi_text": "Thí nghiệm siêu cuốn cho anh em xem",
            }],
        },
        work_root=work_root,
    )

    client = app_ui.app.test_client()
    r_full = client.get(f"/api/reup/jobs/{jid}/preview_frame?wysiwyg=1&mode=full&boxes=1&sample=0")
    r_mask = client.get(f"/api/reup/jobs/{jid}/preview_frame?wysiwyg=1&mode=mask_only&boxes=0&sample=0")
    r_raw = client.get(f"/api/reup/jobs/{jid}/preview_frame?wysiwyg=1&mode=raw&boxes=1&sample=0")

    for r in (r_full, r_mask, r_raw):
        assert r.status_code == 200
        assert r.mimetype == "image/jpeg"
        with Image.open(io.BytesIO(r.data)) as out_im:
            assert out_im.size == (1080, 1920)

    assert r_full.data != r_mask.data
    assert r_mask.data != r_raw.data

    # Ensure UI templates (both web/index.html and app_ui.py) are synced for WYSIWYG + Zoom Lightbox
    app_txt = (ROOT_DIR / "app_ui.py").read_text(encoding="utf-8")
    web_txt = (ROOT_DIR / "web" / "index.html").read_text(encoding="utf-8")
    for marker in (
        "🎬 Như thật",
        "🌫️ Chỉ khung che",
        "🖼️ Ảnh gốc",
        "📐 Viền OCR",
        "🔍 Phóng to",
        "reupZoomModalOpen",
        "focusSubInReupZoom",
        "reupPreviewZoomImgUrl",
    ):
        assert marker in app_txt, f"Missing {marker} in app_ui.py"
        assert marker in web_txt, f"Missing {marker} in web/index.html"

    # Guard against Vue 3 single-expression compiler SyntaxError: @event="if (...)" without statement block/semicolon
    import re
    bad_ev = re.compile(r'@[a-zA-Z0-9_.-]+\s*=\s*"\s*if\s*\([^";]+\)[^";]*"')
    assert not bad_ev.search(app_txt), f"Invalid single-statement Vue if handler in app_ui.py: {bad_ev.search(app_txt).group(0)}"
    assert not bad_ev.search(web_txt), f"Invalid single-statement Vue if handler in web/index.html: {bad_ev.search(web_txt).group(0)}"
