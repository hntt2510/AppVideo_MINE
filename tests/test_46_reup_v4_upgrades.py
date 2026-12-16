"""Tests for Reup V4 upgrades: trash delete + dedup unlock, 1-line progressive subtitles,
feathered_blur mask FFmpeg smoke render, OCR union widening, and yellow-pill video cover.
"""

from __future__ import annotations

import json
import re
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
import gdrive_uploader
import reup_cover
import reup_pipeline
import reup_settings
import vault_manager
import video_lifecycle_store
from reup_studio import subtitle_detector


def test_reup_v4_settings_defaults_and_clamping(tmp_path):
    cfg_path = tmp_path / "reup_settings.json"
    d = reup_settings.load_reup_settings(cfg_path)
    assert d["subtitle_cover_mode"] == "auto_by_aspect"
    assert d["ocr_tracking_mode"] == "static_sub_only"
    assert d["subtitle_display_mode"] == "progressive_1line"
    assert d["cover_style"] == "yellow_pill"
    assert d["cover_label_position"] == "upper"

    saved = reup_settings.save_reup_settings(
        {
            "subtitle_cover_mode": "feathered_blur",
            "mask_blur_strength": 99,  # clamped to 35
            "mask_feather_px": 2,      # clamped to 6
            "subtitle_max_chars_per_line": 99,  # clamped to 44
            "manual_mask_boxes": [{"x_percent": 0.05, "y_percent": 0.75, "width_percent": 0.90, "height_percent": 0.14}],
        },
        cfg_path,
    )
    assert saved["mask_blur_strength"] == 35
    assert saved["mask_feather_px"] == 6
    assert saved["subtitle_max_chars_per_line"] == 44
    assert len(saved["manual_mask_boxes"]) == 1


def test_delete_vault_video_unlocks_dedup_and_blocks_drive(tmp_path, monkeypatch):
    final_dir = tmp_path / "output" / "final"
    vid_dir = final_dir / "reup" / "creator_a" / "2026-12-08_trash_vid"
    vid_dir.mkdir(parents=True)
    mp4 = vid_dir / "2026-12-08_trash_vid.mp4"
    mp4.write_bytes(b"fake-mp4-data")
    (vid_dir / "meta.json").write_text(
        json.dumps({"creator_video_key": "douyin:123456", "source_url": "https://www.douyin.com/video/123456"}),
        encoding="utf-8",
    )

    rel_v = "reup/creator_a/2026-12-08_trash_vid/2026-12-08_trash_vid.mp4"
    reg_path = tmp_path / "output" / "video_lifecycle_registry.json"
    video_lifecycle_store.upsert_lifecycle_record(
        {
            "file_name": rel_v,
            "status": "rendered",
            "video_type": "reup_douyin",
            "source_post_id": "douyin:123456",
            "post_url": "https://www.douyin.com/video/123456",
            "title": "Video rác",
            "profile_slug": "creator_a",
        },
        registry_path=reg_path,
        sync_db=False,
    )
    pub_reg = tmp_path / "output" / "published_registry.json"
    pub_reg.write_text(json.dumps({rel_v: {"driveFileId": "drv_1"}}), encoding="utf-8")

    # Safety: never allow deleting profile root directory
    res_safe = vault_manager.delete_vault_video(
        final_dir, folder="reup/creator_a", registry_path=reg_path, sync_db=False
    )
    assert res_safe["deleted_local"] is False
    assert (final_dir / "reup" / "creator_a").is_dir()

    # Delete actual trash video folder
    res = vault_manager.delete_vault_video(
        final_dir,
        rel_video=rel_v,
        folder="reup/creator_a/2026-12-08_trash_vid",
        unlock_dedup=True,
        registry_path=reg_path,
        sync_db=False,
    )
    assert res["deleted"] is True
    assert res["deleted_local"] is True
    assert not vid_dir.exists()
    assert "douyin:123456" in res["source_post_ids"]
    assert video_lifecycle_store.find_duplicate_match(source_post_id="douyin:123456", registry_path=reg_path, sync_db=False) is None
    assert rel_v not in json.loads(pub_reg.read_text(encoding="utf-8"))

    # Drive upload must refuse deleted/non-existent video (and never call remote API)
    try:
        gdrive_uploader.upload_studio_video_to_drive(
            file_name=rel_v,
            final_dir=final_dir,
            registry_path=pub_reg,
            api_base="https://example.invalid/api",
            auth_headers={},
        )
        assert False, "Expected deleted video upload to fail"
    except FileNotFoundError:
        pass
    assert gdrive_uploader.maybe_auto_upload_rendered_video(
        final_dir=final_dir, file_name=rel_v, api_base="https://example.invalid/api"
    ) is None


def test_progressive_1line_subtitles_split_and_reveal(tmp_path):
    ass_path = tmp_path / "prog_1line.ass"
    segs = [
        {
            "start_ms": 0,
            "end_ms": 4200,
            "vi_text": "Một con rắn hổ mang cực độc mò tới tợp cho chú ngựa vằn đang ngủ một phát chí mạng luôn.",
        }
    ]
    reup_pipeline.write_reup_ass_subtitles(
        segs,
        str(ass_path),
        subtitles_enabled=True,
        subtitle_display_mode="progressive_1line",
        subtitle_max_chars_per_line=28,
    )
    txt = ass_path.read_text(encoding="utf-8")
    assert "WrapStyle: 2" in txt
    sub_lines = [ln for ln in txt.splitlines() if ln.startswith("Dialogue: 0,")]
    assert len(sub_lines) >= 6, f"Expected cumulative centered 1-line dialogue events, got {len(sub_lines)}"
    # No multi-line break \N and NO off-center hidden alpha&HFF& placeholders
    assert all("\\N" not in ln for ln in sub_lines)
    assert all("\\alpha&HFF&" not in ln for ln in sub_lines)
    # Plain stripped chunk length stays close to 1-line limit, and final chunk has >=2 words (no 1-word orphan)
    for ln in sub_lines:
        payload = ln.split(",", 9)[-1]
        plain = re.sub(r"\{[^}]*\}", "", payload).strip()
        assert len(plain) <= 34
    chunks = reup_pipeline._split_single_line_chunks(segs[0]["vi_text"], 0, 4200, max_chars=28)
    assert all(len(c[0].split()) >= 2 for c in chunks)


def test_feathered_blur_ffmpeg_render_and_yellow_pill_cover(tmp_path):
    exe = reup_pipeline.get_ffmpeg_exe()
    src_mp4 = tmp_path / "src_16_9.mp4"
    aud_wav = tmp_path / "aud.wav"
    # Build crisp 2-second 640x360 source video with simulated bright Chinese sub bar at bottom
    subprocess.run(
        [
            exe, "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=30",
            "-vf", "drawbox=x=120:y=285:w=400:h=44:color=white@0.98:t=fill",
            "-t", "2.0", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(src_mp4),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [exe, "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", "2.0", str(aud_wav)],
        check=True,
        capture_output=True,
    )

    ass_p = tmp_path / "sub.ass"
    reup_pipeline.write_reup_ass_subtitles(
        [{"start_ms": 0, "end_ms": 1900, "vi_text": "Chắc là cá trắm đen khổng lồ"}],
        str(ass_p),
        subtitle_display_mode="progressive_1line",
    )

    out_mp4 = tmp_path / "feathered_out.mp4"
    reup_pipeline.render_reup_video(
        source_video=str(src_mp4),
        mixed_audio_wav=str(aud_wav),
        ass_path=str(ass_p),
        output_mp4=str(out_mp4),
        frame_mode="blur_bg",
        mask_old_sub=True,
        subtitle_cover_mode="feathered_blur",
        mask_blur_strength=16,
        mask_feather_px=28,
        mask_boxes=[
            {"x_percent": 0.14, "y_percent": 0.77, "width_percent": 0.72, "height_percent": 0.14},
        ],
        duration_sec=2.0,
    )
    assert out_mp4.is_file() and out_mp4.stat().st_size > 20000

    # Cover generator: yellow_pill at upper 1/3 and raw_frame
    cov_pill = tmp_path / "thumb_pill.jpg"
    res_pill = reup_cover.generate_reup_cover(
        str(out_mp4),
        "Cú tợp chí mạng và cái kết đắng cho ngựa vằn",
        str(cov_pill),
        cover_style="yellow_pill",
        label_position="upper",
        label_bg_color="#FFE135",
        ffmpeg_exe=exe,
        duration_sec=2.0,
    )
    assert res_pill["ok"] is True and res_pill["source"] == "reup_yellow_pill"
    assert cov_pill.is_file() and cov_pill.stat().st_size > 5000
    with Image.open(cov_pill) as im:
        assert im.size == (1080, 1920)
        # Check that yellow pill pixels exist in upper 1/3 strip (y around 24% -> ~460px)
        px = im.getpixel((540, int(1920 * 0.24)))
        assert px[0] > 180 and px[1] > 170 and px[2] < 120 or any(
            im.getpixel((540, y))[0] > 210 and im.getpixel((540, y))[1] > 190 and im.getpixel((540, y))[2] < 100
            for y in range(int(1920 * 0.14), int(1920 * 0.34), 6)
        )

    cov_raw = tmp_path / "thumb_raw.jpg"
    res_raw = reup_cover.generate_reup_cover(
        str(out_mp4), "Test", str(cov_raw), cover_style="raw_frame", ffmpeg_exe=exe, duration_sec=2.0
    )
    assert res_raw["ok"] is True and res_raw["source"] == "raw_frame" and cov_raw.is_file()


def test_flask_vault_delete_and_reup_regenerate_thumbnail(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "1")
    fake_final = tmp_path / "final"
    vid_dir = fake_final / "reup" / "ban_ca" / "2026-12-08_ca-tram-den"
    vid_dir.mkdir(parents=True)
    mp4 = vid_dir / "2026-12-08_ca-tram-den.mp4"

    exe = reup_pipeline.get_ffmpeg_exe()
    subprocess.run(
        [
            exe, "-y", "-f", "lavfi", "-i", "color=c=0x264653:s=540x960:r=15",
            "-t", "1.5", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(mp4),
        ],
        check=True,
        capture_output=True,
    )
    (vid_dir / "meta.json").write_text(
        json.dumps({
            "folder": "reup/ban_ca/2026-12-08_ca-tram-den",
            "vault": "reup",
            "source": "reup",
            "profile_slug": "ban_ca",
            "title": "Cá trắm đen nặng 15kg quá khủng!",
            "video_file": "2026-12-08_ca-tram-den.mp4",
            "duration_sec": 1.5,
        }),
        encoding="utf-8",
    )

    monkeypatch.setattr(app_ui, "FINAL_DIR", str(fake_final))
    client = app_ui.app.test_client()

    # 1) Regenerate Reup thumbnail -> yellow_pill without Gemini API
    r_th = client.post(
        "/api/video/regenerate_thumbnail",
        json={"folder": "reup/ban_ca/2026-12-08_ca-tram-den", "cover_style": "yellow_pill"},
    )
    assert r_th.status_code == 200
    d_th = r_th.get_json()
    assert d_th["success"] is True and d_th["source"] == "reup_yellow_pill"
    assert (vid_dir / "thumbnail.jpg").is_file()

    # 2) Delete vault video endpoint cleans local folder
    r_del = client.post(
        "/api/vault/videos/delete",
        json={
            "items": [{
                "rel_video": "reup/ban_ca/2026-12-08_ca-tram-den/2026-12-08_ca-tram-den.mp4",
                "folder": "reup/ban_ca/2026-12-08_ca-tram-den",
            }],
            "unlock_dedup": True,
        },
    )
    assert r_del.status_code == 200
    assert r_del.get_json()["deleted_count"] == 1
    assert not vid_dir.exists()


def test_subtitle_detector_static_union_widens_and_merges_gaps():
    merged = subtitle_detector._merge_adjacent_dynamic_tracks([
        {"start_sec": 0.5, "end_sec": 1.4, "x_percent": 0.15, "y_percent": 0.78, "width_percent": 0.70, "height_percent": 0.12},
        {"start_sec": 2.0, "end_sec": 3.1, "x_percent": 0.16, "y_percent": 0.78, "width_percent": 0.68, "height_percent": 0.12},
    ])
    assert len(merged) == 1
    assert merged[0]["start_sec"] == 0.5 and merged[0]["end_sec"] == 3.1
