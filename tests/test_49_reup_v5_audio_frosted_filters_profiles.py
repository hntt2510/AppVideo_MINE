"""Tests for Reup V5 upgrades: frosted_white sub mask, video_title_mode, auto_by_aspect,
BGM preview endpoint, Creator Warehouse JSON target_profile_slug + rich filters, and per-profile isolation.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageStat

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(SRC_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import app_ui
import bgm_drive_sync
import reup_pipeline
import reup_settings
from creator_reup.storage import CreatorReupStore
from creator_reup.sync_service import CreatorDriveSyncService


def test_reup_v5_settings_defaults_and_clamping(tmp_path):
    cfg_path = tmp_path / "reup_settings.json"
    d = reup_settings.load_reup_settings(cfg_path)
    assert d["subtitle_cover_mode"] == "auto_by_aspect"
    assert d["mask_frost_opacity"] == 0.22
    assert d["mask_blur_strength"] == 18
    assert d["video_title_mode"] == "off"
    assert d["subtitle_position_mode"] == "auto_by_aspect"
    assert d["auto_profile_by_creator"] is False

    clamped = reup_settings.save_reup_settings(
        {
            "subtitle_cover_mode": "frosted_white",
            "mask_frost_opacity": 0.99,  # clamped to 0.70
            "video_title_mode": "invalid_mode",
            "subtitle_position_mode": "unknown_pos",
        },
        cfg_path,
    )
    assert clamped["mask_frost_opacity"] == 0.70
    assert clamped["video_title_mode"] == "off"
    assert clamped["subtitle_position_mode"] == "auto_by_aspect"


def test_video_title_mode_and_auto_by_aspect_layout(tmp_path):
    segs = [{"start_ms": 0, "end_ms": 2000, "vi_text": "Câu test siêu ngắn"}]

    ass_off = tmp_path / "off.ass"
    reup_pipeline.write_reup_ass_subtitles(segs, str(ass_off), video_title="TIÊU ĐỀ ĐEN", video_title_mode="off")
    assert "Style: Title" in ass_off.read_text(encoding="utf-8")
    assert ",Title,," not in ass_off.read_text(encoding="utf-8")

    ass_3s = tmp_path / "first3s.ass"
    reup_pipeline.write_reup_ass_subtitles(
        [{"start_ms": 0, "end_ms": 9000, "vi_text": "Câu dài"}],
        str(ass_3s),
        video_title="TIÊU ĐỀ 3S",
        video_title_mode="first_3s",
    )
    txt_3s = ass_3s.read_text(encoding="utf-8")
    assert "Dialogue: 1,0:00:00.00,0:00:03.00,Title,," in txt_3s

    ass_always = tmp_path / "always.ass"
    reup_pipeline.write_reup_ass_subtitles(
        [{"start_ms": 0, "end_ms": 8000, "vi_text": "Câu dài"}],
        str(ass_always),
        video_title="TIÊU ĐỀ FULL",
        video_title_mode="always",
    )
    assert "Dialogue: 1,0:00:00.00,0:00:08.50,Title,," in ass_always.read_text(encoding="utf-8")

    # Vertical 9:16 resolves to at_old_sub
    v_layout = reup_pipeline.compute_effective_subtitle_layout(
        1080, 1920, 1080, 1920,
        frame_mode="blur_bg",
        subtitle_position_mode="auto_by_aspect",
        mask_y_percent=0.78,
        mask_height_percent=0.12,
    )
    assert v_layout["mode"] == "at_old_sub"

    # Landscape 16:9 with blur_bg resolves to below_video cleanly below the foreground bottom
    h_layout = reup_pipeline.compute_effective_subtitle_layout(
        1920, 1080, 1080, 1920,
        frame_mode="blur_bg",
        subtitle_position_mode="auto_by_aspect",
        subtitle_y_percent=0.78,
    )
    assert h_layout["mode"] == "below_video"
    assert h_layout["subtitle_y_percent"] >= 0.68


def test_frosted_white_ffmpeg_render_vertical_and_landscape(tmp_path):
    ffmpeg_exe = reup_pipeline.get_ffmpeg_exe()

    # Create silent WAV
    wav = tmp_path / "audio.wav"
    subprocess.run(
        [ffmpeg_exe, "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "1.5", str(wav)],
        check=True, capture_output=True, timeout=20,
    )

    # 1) Dark-green vertical source video with frosted_white mask (should brighten masked region) & video_title_mode=off
    src_v = tmp_path / "src_v.mp4"
    subprocess.run(
        [ffmpeg_exe, "-y", "-f", "lavfi", "-i", "color=c=#182420:s=720x1280:d=1.5", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src_v)],
        check=True, capture_output=True, timeout=25,
    )
    ass_v = tmp_path / "sub_v.ass"
    reup_pipeline.write_reup_ass_subtitles(
        [{"start_ms": 0, "end_ms": 1400, "vi_text": "Cá, cá, cá!"}],
        str(ass_v),
        video_title="TIÊU ĐỀ CŨ KHÔNG ĐƯỢC HIỆN",
        video_title_mode="off",
        subtitle_y_percent=0.82,
    )
    out_v = tmp_path / "out_v.mp4"
    reup_pipeline.render_reup_video(
        str(src_v), str(wav), str(ass_v), str(out_v),
        frame_mode="fill_crop",
        mask_old_sub=True,
        subtitle_cover_mode="frosted_white",
        mask_blur_strength=18,
        mask_feather_px=28,
        mask_frost_opacity=0.42,
        mask_boxes=[{"x_percent": 0.08, "y_percent": 0.74, "width_percent": 0.84, "height_percent": 0.14}],
        duration_sec=1.5,
    )
    assert out_v.exists() and out_v.stat().st_size > 5000

    frame_v = tmp_path / "frame_v.png"
    subprocess.run([ffmpeg_exe, "-y", "-ss", "0.5", "-i", str(out_v), "-frames:v", "1", str(frame_v)], check=True, capture_output=True, timeout=15)
    im = Image.open(frame_v).convert("RGB")
    w, h = im.size
    unmasked_mean = sum(ImageStat.Stat(im.crop((w // 4, int(h * 0.35), 3 * w // 4, int(h * 0.45)))).mean) / 3.0
    masked_mean = sum(ImageStat.Stat(im.crop((int(w * 0.2), int(h * 0.77), int(w * 0.8), int(h * 0.83)))).mean) / 3.0
    top_mean = sum(ImageStat.Stat(im.crop((w // 4, int(h * 0.06), 3 * w // 4, int(h * 0.12)))).mean) / 3.0
    assert masked_mean > unmasked_mean + 35.0, f"Expected frosted white mask brighter than background: {masked_mean} vs {unmasked_mean}"
    assert abs(top_mean - unmasked_mean) < 12.0, "Top region should be clean (no yellow/black title banner)"

    # 2) Landscape 16:9 source video in blur_bg + auto_by_aspect
    src_h = tmp_path / "src_h.mp4"
    subprocess.run(
        [ffmpeg_exe, "-y", "-f", "lavfi", "-i", "color=c=#203040:s=1280x720:d=1.5", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src_h)],
        check=True, capture_output=True, timeout=25,
    )
    h_layout = reup_pipeline.compute_effective_subtitle_layout(1280, 720, 1080, 1920, frame_mode="blur_bg", subtitle_position_mode="auto_by_aspect")
    assert h_layout["mode"] == "below_video"
    ass_h = tmp_path / "sub_h.ass"
    reup_pipeline.write_reup_ass_subtitles(
        [{"start_ms": 0, "end_ms": 1400, "vi_text": "Sub nằm dưới khung video ngang"}],
        str(ass_h),
        video_title_mode="off",
        subtitle_y_percent=h_layout["subtitle_y_percent"],
    )
    out_h = tmp_path / "out_h.mp4"
    reup_pipeline.render_reup_video(
        str(src_h), str(wav), str(ass_h), str(out_h),
        frame_mode="blur_bg",
        mask_old_sub=True,
        subtitle_cover_mode="frosted_white",
        mask_boxes=[{"x_percent": 0.10, "y_percent": 0.78, "width_percent": 0.80, "height_percent": 0.14}],
        duration_sec=1.5,
    )
    assert out_h.exists() and out_h.stat().st_size > 5000


def test_bgm_preview_endpoint(tmp_path, monkeypatch):
    bgm_dir = tmp_path / "bgm"
    bgm_dir.mkdir(parents=True)
    mp3_a = bgm_dir / "funny_duck_quack.mp3"
    mp3_b = bgm_dir / "lofi_chill_night.mp3"
    mp3_a.write_bytes(b"ID3" + b"\x00" * 3000)
    mp3_b.write_bytes(b"ID3" + b"\x00" * 3000)
    manifest_p = tmp_path / "bgm_manifest.json"
    manifest_p.write_text(json.dumps({
        "items": [
            {"id": "m1", "filename": "funny_duck_quack.mp3", "name": "Vịt Kêu Hài Hước", "category": "funny", "tags": ["funny"]},
            {"id": "m2", "filename": "lofi_chill_night.mp3", "name": "Đêm Lofi Chill", "category": "lofi", "tags": ["lofi"]},
        ]
    }, ensure_ascii=False), encoding="utf-8")

    orig_catalog = bgm_drive_sync.get_bgm_catalog
    orig_resolve = bgm_drive_sync.resolve_bgm_file
    monkeypatch.setattr(bgm_drive_sync, "get_bgm_catalog", lambda **kw: orig_catalog(include_local_only=True, manifest_path=manifest_p, bgm_dir=bgm_dir))
    monkeypatch.setattr(bgm_drive_sync, "resolve_bgm_file", lambda choice="random", **kw: orig_resolve(choice, manifest_path=manifest_p, bgm_dir=bgm_dir))

    client = app_ui.app.test_client()

    # None -> 400
    r_none = client.get("/api/bgm/preview?id=none")
    assert r_none.status_code == 400

    # Meta resolution + exclude
    r_meta = client.get("/api/bgm/preview?id=random&meta=1&exclude=funny_duck_quack.mp3")
    assert r_meta.status_code == 200
    jm = r_meta.get_json()
    assert jm["success"] is True
    assert jm["filename"] == "lofi_chill_night.mp3"
    assert jm["track_name"] == "Đêm Lofi Chill"

    # Direct audio stream with URL-encoded header (no UnicodeEncodeError for Vietnamese name)
    r_stream = client.get("/api/bgm/preview?id=funny_duck_quack.mp3")
    assert r_stream.status_code == 200
    assert len(r_stream.data) > 2500
    assert r_stream.headers.get("X-Bgm-Filename") == "funny_duck_quack.mp3"
    assert "X-Bgm-Track-Name" in r_stream.headers


def test_sync_bgm_manifest_prunes_deleted_drive_files_and_cleans_names(tmp_path, monkeypatch):
    bgm_dir = tmp_path / "bgm"
    bgm_dir.mkdir(parents=True)
    # Stale local file from previously deleted Drive track
    (bgm_dir / "old_deleted_track.mp3").write_bytes(b"ID3" + b"\x00" * 3000)

    manifest_p = tmp_path / "bgm_drive_manifest.json"
    live_files = [
        {"drive_id": "1manifestOldId", "name": "music_manifest.json"},
        {"drive_id": "1abcLiveId001", "name": "YTSave.to_YouTube_Media_QHUvOflpXKM_Vietsub-Nỗi-Nhớ-Tựa-Thiên-Hà_008_128k.m4a"},
        {"drive_id": "1abcLiveId002", "name": "YTSave.to_YouTube_Media_p-ORlc2b4-0_Two-Steps-From-Hell-Star-Sky_005_128k.m4a"},
    ]
    stale_remote_manifest = {
        "items": [
            {"id": "mus-001", "filename": "old_deleted_track.mp3", "name": "Deleted Old Track", "category": "funny"},
        ]
    }

    monkeypatch.setattr(bgm_drive_sync, "list_drive_bgm_files", lambda _fid: live_files)
    monkeypatch.setattr(bgm_drive_sync, "_download_json_from_drive", lambda _fid: stale_remote_manifest)

    synced = bgm_drive_sync.sync_bgm_manifest(manifest_path=manifest_p)
    assert synced["live_synced"] is True
    assert synced["count"] == 2
    fnames = [it["filename"] for it in synced["items"]]
    assert "old_deleted_track.mp3" not in fnames
    assert synced["items"][0]["name"] == "Vietsub Nỗi Nhớ Tựa Thiên Hà"
    assert synced["items"][0]["category"] == "sad"
    assert synced["items"][1]["category"] == "cine_epic"

    cat = bgm_drive_sync.get_bgm_catalog(include_local_only=True, manifest_path=manifest_p, bgm_dir=bgm_dir)
    track_opts = [o for o in cat["options"] if o.get("kind") == "track"]
    assert len(track_opts) == 2
    assert all("old_deleted_track" not in o["id"] for o in track_opts)


def test_creator_json_profile_assignment_filters_and_profile_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_VIDEO_DISABLE_SUPABASE", "1")
    rs_p = tmp_path / "reup_settings.json"
    rp_p = tmp_path / "reup_profile_settings.json"
    vp_p = tmp_path / "vault_profiles.json"
    monkeypatch.setenv("REUP_SETTINGS_PATH", str(rs_p))
    monkeypatch.setenv("REUP_PROFILE_SETTINGS_PATH", str(rp_p))
    monkeypatch.setenv("VAULT_PROFILES_PATH", str(vp_p))
    monkeypatch.setattr(reup_settings, "DEFAULT_REUP_SETTINGS_PATH", rs_p)
    monkeypatch.setattr(reup_settings, "DEFAULT_PROFILE_SETTINGS_PATH", rp_p)

    import vault_manager
    monkeypatch.setattr(vault_manager, "DEFAULT_PROFILES_PATH", vp_p)
    monkeypatch.setattr(vault_manager, "_load_db_profiles", lambda: None)
    monkeypatch.setattr(vault_manager, "_save_db_profiles", lambda *_a, **_kw: None)
    vault_manager.upsert_profile("reup", {"slug": "hay_ho", "name": "Hay Ho Mỗi Ngày", "account_ids": ["acc_1"]})
    vault_manager.upsert_profile("reup", {"slug": "kham_pha", "name": "Khám Phá Hay", "account_ids": ["acc_2"]})

    # Configure distinct settings per profile + different global
    reup_settings.save_reup_settings({"voice": "gtts", "subtitle_cover_mode": "solid_box"})
    reup_settings.save_profile_reup_settings("hay_ho", {"voice": "capcut:BV075_streaming", "subtitle_cover_mode": "frosted_white", "bgm_choice": "tag:funny"})
    reup_settings.save_profile_reup_settings("kham_pha", {"voice": "capcut:BV074_streaming", "subtitle_cover_mode": "feathered_blur", "bgm_choice": "tag:lofi"})

    store = CreatorReupStore(data_dir=str(tmp_path / "creator_db"))
    sync_svc = CreatorDriveSyncService(store=store)
    monkeypatch.setattr(app_ui, "get_creator_reup_runtime", lambda: {"store": store, "sync_service": sync_svc})

    payload = {
        "schema_version": "1.1",
        "platform": "douyin",
        "request_id": "creq_test_v5",
        "crawl_id": "ccr_20261209_test_v5",
        "creator": {"creator_id": "MS4_TEST", "creator_name": "Tester CN", "profile_url": "https://www.douyin.com/user/MS4_TEST"},
        "crawl": {"crawled_at": "2026-12-09T02:00:00Z", "stop_reason": "aged_out_streak", "filters": {"min_likes": 2000, "max_duration_seconds": 300, "published_within_days": 365, "target_count": 20}},
        "stats": {"target_count": 20, "listed_count": 3, "enriched_count": 3, "qualified_count": 3, "notes_excluded": 0, "stop_reason": "aged_out_streak"},
        "items": [
            {"video_id": "9001", "video_url": "https://www.douyin.com/video/9001", "creator_id": "MS4_TEST", "content_type": "video", "title": "Short Low", "duration_seconds": 40, "published_at": "2026-12-05T10:00:00Z", "likes": 3000},
            {"video_id": "9002", "video_url": "https://www.douyin.com/video/9002", "creator_id": "MS4_TEST", "content_type": "video", "title": "Med High", "duration_seconds": 95, "published_at": "2026-12-06T10:00:00Z", "likes": 60000},
            {"video_id": "9003", "video_url": "https://www.douyin.com/video/9003", "creator_id": "MS4_TEST", "content_type": "video", "title": "Long Mid", "duration_seconds": 150, "published_at": "2026-12-07T10:00:00Z", "likes": 15000},
        ],
    }

    client = app_ui.app.test_client()
    r_imp = client.post("/api/creator_reup/import_json", json={"payload": payload, "target_profile_slug": "hay_ho"})
    assert r_imp.status_code == 200 and r_imp.get_json()["ok"] is True

    # Profile filter + min_likes + duration_bucket + sorting
    r_p = client.get("/api/creator_reup/videos?profile_slug=hay_ho&min_likes=10000&sort_by=likes_desc").get_json()
    assert [v["source_video_id"] for v in r_p["videos"]] == ["9002", "9003"]

    r_dur = client.get("/api/creator_reup/videos?profile_slug=hay_ho&duration_bucket=short").get_json()
    assert [v["source_video_id"] for v in r_dur["videos"]] == ["9001"]

    r_asc = client.get("/api/creator_reup/videos?profile_slug=hay_ho&sort_by=duration_asc").get_json()
    assert [v["source_video_id"] for v in r_asc["videos"]] == ["9001", "9002", "9003"]

    # Re-assign crawl to kham_pha
    r_assign = client.post("/api/creator_reup/crawl/assign_profile", json={"crawl_id": "ccr_20261209_test_v5", "profile_slug": "kham_pha"}).get_json()
    assert r_assign["ok"] is True and r_assign["updated"] == 3
    assert client.get("/api/creator_reup/videos?profile_slug=hay_ho").get_json()["pagination"]["total"] == 0
    assert client.get("/api/creator_reup/videos?profile_slug=kham_pha").get_json()["pagination"]["total"] == 3

    # Test strict per-profile isolation on run_selected when use_profile_settings=True
    import reup_studio
    captured_configs = {}
    monkeypatch.setattr(reup_studio, "create_job", lambda url, **kw: captured_configs.update({url: kw}) or {"job_id": f"job_{url[-4:]}"})
    monkeypatch.setattr(reup_studio, "start_job_async", lambda *a, **kw: None)

    class _NoopExecutor:
        def submit(self, fn, *args, **kwargs):
            return None

    monkeypatch.setattr(app_ui, "_get_creator_reup_executor", lambda max_workers=2: _NoopExecutor())

    client.post("/api/creator_reup/videos/rights", json={"video_keys": ["douyin:9001", "douyin:9002"], "rights_status": "approved_for_reup"})

    # Dispatch 9001 for hay_ho even if stale global voice="gtts" was sent (use_profile_settings=True ignores stale global)
    r_run1 = client.post("/api/creator_reup/run_selected", json={
        "video_keys": ["douyin:9001"],
        "profile_slug": "hay_ho",
        "use_profile_settings": True,
        "voice": "gtts",
    })
    assert r_run1.status_code == 200
    cfg1 = captured_configs["https://www.douyin.com/video/9001"]["settings_snapshot"]
    assert cfg1["voice"] == "capcut:BV075_streaming"
    assert cfg1["subtitle_cover_mode"] == "frosted_white"
    assert cfg1["bgm_choice"] == "tag:funny"

    # Dispatch 9002 using video's assigned target_profile_slug (kham_pha) when profile_slug omitted
    r_run2 = client.post("/api/creator_reup/run_selected", json={
        "video_keys": ["douyin:9002"],
        "use_profile_settings": True,
    })
    assert r_run2.status_code == 200
    cfg2 = captured_configs["https://www.douyin.com/video/9002"]["settings_snapshot"]
    assert cfg2["voice"] == "capcut:BV074_streaming"
    assert cfg2["subtitle_cover_mode"] == "feathered_blur"
    assert cfg2["bgm_choice"] == "tag:lofi"

    # Delete crawl run cleans up non-queued video (9003) while keeping in-queue 9001/9002
    r_del = client.delete("/api/creator_reup/crawl/ccr_20261209_test_v5").get_json()
    assert r_del["ok"] is True
    assert r_del["deleted_videos"] == 1
    assert r_del["skipped_in_queue"] == 2


def test_slim_horizontal_ocr_ignores_vertical_text_and_centers_1line_sub(tmp_path, monkeypatch):
    from PIL import Image
    from reup_studio import subtitle_detector

    # Fake extracted sample frames
    frames = []
    for i in range(3):
        fp = tmp_path / f"sub_sample_{i:03d}.jpg"
        Image.new("RGB", (360, 640), (30, 30, 30)).save(fp)
        frames.append(fp)

    monkeypatch.setattr(subtitle_detector, "_extract_sample_frames", lambda *a, **kw: frames)
    monkeypatch.setattr(subtitle_detector, "_detect_with_easyocr", lambda *a, **kw: None)
    monkeypatch.setattr(subtitle_detector, "_detect_with_opencv_heuristic", lambda *a, **kw: None)
    monkeypatch.setattr(subtitle_detector, "_detect_with_pillow_heuristic", lambda *a, **kw: None)

    # Frame 1 returns vertical floating text ("最后一滴", width=0.08, height=0.26)
    # Frame 2 returns oversized lower box (y=0.50, height=0.21) covering upper subject + bottom sub
    calls = {"n": 0}

    def _fake_gem(_sheet):
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "detected": True,
                "source": "gemini_vision_ocr",
                "mask_boxes": [{"x_percent": 0.20, "y_percent": 0.30, "width_percent": 0.08, "height_percent": 0.26, "region": "mid_text", "confidence": 0.9}],
            }
        return {
            "detected": True,
            "source": "gemini_vision_ocr",
            "mask_boxes": [{"x_percent": 0.14, "y_percent": 0.50, "width_percent": 0.72, "height_percent": 0.21, "region": "bottom_sub", "confidence": 0.95}],
        }

    monkeypatch.setattr(subtitle_detector, "_detect_with_gemini_vision", _fake_gem)

    det = subtitle_detector.detect_subtitle_band(
        str(frames[0]),
        str(tmp_path),
        ffmpeg_exe="ffmpeg",
        tracking_mode="static_sub_only",
        use_gemini=True,
        use_easyocr=True,
        max_sub_height_percent=0.115,
    )
    assert det["detected"] is True
    assert det["mask_height_percent"] == 0.115
    # Kept bottom edge (0.50 + 0.21 = 0.71) and trimmed upward -> y = 0.71 - 0.115 = 0.595
    assert det["mask_y_percent"] == 0.595

    # Orphan single-word tail ("nữa,") must rebalance cleanly
    chunks = reup_pipeline._split_single_line_chunks("Đây là mẹo vặt cuộc sống siêu đỉnh mà ai cũng nên biết luôn nhé nữa,", 0, 4000, max_chars=26)
    assert len(chunks) >= 2
    assert all(len(txt.split()) >= 2 for txt, _, _ in chunks), f"Unexpected 1-word orphan chunk in {chunks}"
    # Cumulative progressive events never use \alpha&HFF&
    evs = reup_pipeline._build_progressive_1line_events("mẹo vặt siêu đỉnh", 0, 2000, kinetic_pop=True)
    assert [re.sub(r"\{[^}]*\}", "", txt).strip() for _, _, txt in evs] == [
        "mẹo",
        "mẹo vặt",
        "mẹo vặt siêu",
        "mẹo vặt siêu đỉnh",
    ]

