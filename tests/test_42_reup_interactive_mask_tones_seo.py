"""Tests for:
1. Data-driven 6 multi-tone translation profiles (JSON, non-hardcoded; non-GenZ tones never polluted)
2. Interactive manual mask_config persistence + sync_to_settings + font auto-resize
3. Unified canvas layout + subtitle_position_mode (`at_old_sub` vs `below_video`) ASS placement + render
4. Tone-matched Title, Caption & Hashtag regeneration API + Creator original `video_url` links in UI
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
for p in (str(ROOT), str(SRC_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)


def test_translation_profiles_are_json_driven_and_isolated_by_tone(tmp_path, monkeypatch):
    import app_ui
    import reup_translation_profiles
    import reup_tts_localizer

    prof_file = tmp_path / "translation_profiles.json"
    monkeypatch.setenv("REUP_TRANSLATION_PROFILES_PATH", str(prof_file))

    profs = reup_translation_profiles.load_translation_profiles()
    assert prof_file.is_file()
    assert set(profs.keys()) >= {"genz_viet", "review_phim", "viral", "funny", "dramatic", "natural"}

    # Gen Z keeps Gen Z playful euphemisms; review_phim/dramatic/natural MUST NOT inject Gen Z slang
    raw = "Thằng này nó chửi địt con mẹ và 操你妈 luôn 卧槽 [SFX] 10w"
    genz_out = reup_tts_localizer.localize_text_for_reup_tts(raw, translation_mode="genz_viet")
    review_out = reup_tts_localizer.localize_text_for_reup_tts(raw, translation_mode="review_phim")
    drama_out = reup_tts_localizer.localize_text_for_reup_tts(raw, translation_mode="dramatic")

    assert "đinh công mệnh nó" in genz_out.lower()
    assert "ối giồi ôi" in genz_out.lower()
    assert "đinh công mệnh" not in review_out.lower()
    assert "ối giồi ôi" not in review_out.lower()
    assert "chết tiệt" in review_out.lower()
    assert "đinh công mệnh" not in drama_out.lower()
    assert "ối giồi ôi" not in drama_out.lower()
    assert "[SFX]" not in review_out and "100 nghìn" in review_out

    # Custom JSON edit via Flask API takes effect immediately without changing code
    client = app_ui.app.test_client()
    r_get = client.get("/api/reup/translation_profiles")
    assert r_get.status_code == 200
    assert "review_phim" in r_get.get_json()["profiles"]

    custom_profiles = json.loads(prof_file.read_text(encoding="utf-8"))
    custom_profiles["natural"]["safety_replacements"] = [{"pattern": r"xyz_custom", "replacement": "tùy chỉnh riêng"}]
    r_post = client.post("/api/reup/translation_profiles", json={"profiles": custom_profiles})
    assert r_post.status_code == 200
    assert reup_tts_localizer.localize_text_for_reup_tts("Thử xyz_custom xem sao", translation_mode="natural") == "Thử tùy chỉnh riêng xem sao"


def test_mask_config_persistence_canvas_math_and_subtitle_position_modes(tmp_path, monkeypatch):
    import app_ui
    import reup_pipeline
    import reup_settings
    from reup_studio import job_store

    bg_audio = __import__("04_bg_audio")
    exe = bg_audio.get_ffmpeg_exe()

    rs_file = tmp_path / "reup_settings.json"
    work_root = tmp_path / "reup_work"
    monkeypatch.setattr(reup_settings, "DEFAULT_REUP_SETTINGS_PATH", rs_file)
    monkeypatch.setenv("REUP_SETTINGS_PATH", str(rs_file))
    monkeypatch.setattr(job_store, "DEFAULT_REUP_WORK_DIR", work_root)
    monkeypatch.setenv("REUP_STUDIO_WORK_DIR", str(work_root))

    # Build a 16:9 landscape video (640x360) for testing blur_bg canvas mapping
    src_mp4 = tmp_path / "landscape_src.mp4"
    subprocess.run(
        [
            exe, "-y", "-f", "lavfi", "-i", "color=c=0x223328:s=640x360:r=15",
            "-t", "1.5", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(src_mp4),
        ],
        check=True,
        capture_output=True,
    )

    job = job_store.create_job(source_url="https://www.bilibili.com/video/BV1test123", title="Test Landscape")
    jid = job["job_id"]
    job_store.update_job(jid, {"source_video": str(src_mp4), "source_width": 640, "source_height": 360, "duration_sec": 1.5})

    client = app_ui.app.test_client()
    custom_boxes = [
        {"x_percent": 0.12, "y_percent": 0.70, "width_percent": 0.76, "height_percent": 0.16, "region": "manual_1"},
    ]
    r_mc = client.put(
        f"/api/reup/jobs/{jid}/mask_config",
        json={
            "mask_mode": "manual",
            "manual_mask_boxes": custom_boxes,
            "subtitle_position_mode": "below_video",
            "subtitle_y_percent": 0.80,
            "subtitle_font_size": 46,
            "sync_to_settings": True,
        },
    )
    assert r_mc.status_code == 200
    j_upd = r_mc.get_json()["job"]
    assert j_upd["mask_mode"] == "manual"
    assert j_upd["subtitle_position_mode"] == "below_video"
    assert len(j_upd["manual_mask_boxes"]) == 1
    assert j_upd["manual_mask_boxes"][0]["x_percent"] == 0.12

    saved_cfg = reup_settings.load_reup_settings()
    assert saved_cfg["mask_mode"] == "manual"
    assert saved_cfg["subtitle_position_mode"] == "below_video"
    assert saved_cfg["subtitle_font_size"] == 46
    assert abs(saved_cfg["mask_x_percent"] - 0.12) < 1e-3

    # Verify canvas math & ASS position separation for 16:9 inside 9:16 blur_bg
    _, fg_y0, _, fg_h = reup_pipeline.compute_canvas_layout(1280, 720, 1080, 1920, "blur_bg")
    assert abs(fg_y0 - 656.25) < 2.0
    assert abs(fg_h - 607.5) < 2.0

    # 1) at_old_sub places ASS subtitle inside the foreground video band (around y=62% on canvas)
    lay_old = reup_pipeline.compute_effective_subtitle_layout(
        1280, 720, 1080, 1920, "blur_bg", 1.0,
        subtitle_position_mode="at_old_sub",
        mask_boxes=[{"x_percent": 0.15, "y_percent": 0.72, "width_percent": 0.70, "height_percent": 0.18}],
    )
    assert 0.50 <= lay_old["subtitle_y_percent"] <= 0.67
    assert lay_old["margin_l"] > 100 and lay_old["margin_r"] > 100

    # 2) below_video places ASS subtitle cleanly below fg_bottom (y >= 0.70)
    lay_below = reup_pipeline.compute_effective_subtitle_layout(
        1280, 720, 1080, 1920, "blur_bg", 1.0,
        subtitle_position_mode="below_video",
        subtitle_y_percent=0.78,
        mask_boxes=[{"x_percent": 0.15, "y_percent": 0.72, "width_percent": 0.70, "height_percent": 0.18}],
    )
    assert lay_below["subtitle_y_percent"] >= 0.70

    ass_out = tmp_path / "sub_test.ass"
    reup_pipeline.write_reup_ass_subtitles(
        [{"start_ms": 0, "end_ms": 1400, "vi_text": "Pha xử lý khét lẹt dưới khung hình"}],
        str(ass_out),
        subtitle_y_percent=lay_below["subtitle_y_percent"],
        margin_l=lay_below["margin_l"],
        margin_r=lay_below["margin_r"],
    )
    ass_txt = ass_out.read_text(encoding="utf-8")
    assert "Style: Sub,Arial" in ass_txt


def test_regenerate_meta_and_ui_links_and_controls(tmp_path, monkeypatch):
    import app_ui
    import reup_translation_profiles
    from reup_studio import job_store

    work_root = tmp_path / "reup_work"
    prof_file = tmp_path / "translation_profiles.json"
    monkeypatch.setattr(job_store, "DEFAULT_REUP_WORK_DIR", work_root)
    monkeypatch.setenv("REUP_STUDIO_WORK_DIR", str(work_root))
    monkeypatch.setenv("REUP_TRANSLATION_PROFILES_PATH", str(prof_file))
    reup_translation_profiles.load_translation_profiles()

    job = job_store.create_job(source_url="https://www.douyin.com/video/7697816094049171185", title="Old Chinese Title")
    jid = job["job_id"]
    job_store.update_segments(jid, [{"id": 1, "start_ms": 0, "end_ms": 2000, "vi_text": "Thanh niên quay xe cực gắt khiến cả xóm ngỡ ngàng"}])

    client = app_ui.app.test_client()
    with monkeypatch.context() as m:
        import reup_pipeline
        m.setattr(reup_pipeline, "_get_gemini_keys", lambda: [])
        r_meta = client.post(f"/api/reup/jobs/{jid}/regenerate_meta", json={"translation_mode": "genz_viet"})
    assert r_meta.status_code == 200
    m_data = r_meta.get_json()
    assert m_data["success"] is True
    assert m_data["job"]["title"]
    assert "#genz" in m_data["job"]["hashtags"].lower()

    html = client.get("/").get_data(as_text=True)
    for expected in (
        "Link gốc ↗",
        "reupPreviewStage",
        "startMaskBoxDrag",
        "📍 Tại vị trí sub cũ",
        "⬇️ Ở dưới video",
        "✨ AI Tạo Title & Hashtag",
        "📦 Gom video Reup cũ",
        "Tùy chỉnh Hồ sơ & Từ điển Dịch Đa Tone",
    ):
        assert expected in html, f"Missing UI element: {expected}"


def test_readable_vietnamese_naming_and_legacy_migration(tmp_path, monkeypatch):
    from datetime import datetime
    import vault_manager
    import video_lifecycle_store

    monkeypatch.setattr(video_lifecycle_store, "DEFAULT_REGISTRY_PATH", tmp_path / "lifecycle.json")
    monkeypatch.setattr(video_lifecycle_store, "_load_db_registry_payload", lambda: None)
    monkeypatch.setattr(video_lifecycle_store, "_save_db_registry_payload", lambda *_a, **_kw: None)

    assert vault_manager.slugify_vietnamese("Topic: Đừng để mất tiền 2026!") == "dung-de-mat-tien-2026"
    assert vault_manager.slugify_profile("Đời Sống Gen Z") == "doi_song_gen_z"

    dt = datetime(2026, 12, 7, 9, 30)
    base_parent = tmp_path / "collision"
    base_parent.mkdir(parents=True)
    first_name = vault_manager.build_readable_video_folder_name("Đừng bỏ lỡ clip này", dt=dt, existing_parent=base_parent)
    assert first_name == "2026-12-07_09h30_dung-bo-lo-clip-nay"
    (base_parent / first_name).mkdir()
    second_name = vault_manager.build_readable_video_folder_name("Đừng bỏ lỡ clip này", dt=dt, existing_parent=base_parent)
    assert second_name == "2026-12-07_09h30_dung-bo-lo-clip-nay_2"

    # Backward-compatible reader supports both <folder>.mp4 and legacy video.mp4
    final_dir = tmp_path / "final"
    work_dir = tmp_path / "reup_work"

    new_style_dir = final_dir / "threads" / "default" / "2026-12-07_10h00_test-ten-moi"
    new_style_dir.mkdir(parents=True)
    (new_style_dir / "2026-12-07_10h00_test-ten-moi.mp4").write_bytes(b"mp4-new")
    (new_style_dir / "meta.json").write_text(json.dumps({"title": "Test Tên Mới", "vault": "threads"}), encoding="utf-8")
    rec_new = vault_manager._read_video_dir_record(new_style_dir, final_dir.resolve(), vault_hint="threads", profile_slug_hint="default")
    assert rec_new is not None
    assert rec_new["rel_video"] == "threads/default/2026-12-07_10h00_test-ten-moi/2026-12-07_10h00_test-ten-moi.mp4"

    legacy_dir = final_dir / "threads" / "default" / "2026-12-07_10h01_legacy-video"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "video.mp4").write_bytes(b"mp4-old")
    (legacy_dir / "meta.json").write_text(json.dumps({"title": "Legacy Video", "vault": "threads"}), encoding="utf-8")
    rec_old = vault_manager._read_video_dir_record(legacy_dir, final_dir.resolve(), vault_hint="threads", profile_slug_hint="default")
    assert rec_old is not None
    assert rec_old["rel_video"] == "threads/default/2026-12-07_10h01_legacy-video/video.mp4"

    # Prepare 3 unreadable legacy items to migrate:
    # 1) Flat timestamp folder under output/final
    flat_dir = final_dir / "20261205_144417_abc"
    flat_dir.mkdir(parents=True)
    (flat_dir / "video.mp4").write_bytes(b"flat-mp4")
    (flat_dir / "meta.json").write_text(
        json.dumps({"title": "Topic: Đến độ tuổi này đừng nghe ai", "vault": "threads", "profile_slug": "default"}),
        encoding="utf-8",
    )

    # 2) Loose reup_*.mp4 paired with an ASS title in reup_work_dir
    (final_dir / "reup_12345.mp4").write_bytes(b"loose-reup")
    job_ass_dir = work_dir / "job_12345"
    job_ass_dir.mkdir(parents=True)
    (job_ass_dir / "reup_subs.ass").write_text(
        "[Events]\nDialogue: 0,0:00:00.00,0:00:03.00,Title,,0,0,0,,THẢM HỌA ĐẶC BIỆT P1\n",
        encoding="utf-8",
    )
    (job_ass_dir / "job.json").write_text(
        json.dumps({"job_id": "job_12345", "output_filename": "reup_12345.mp4", "video_path": str(final_dir / "reup_12345.mp4")}),
        encoding="utf-8",
    )

    # 3) Ugly reup/<profile>/<job_id>/video.mp4 folder
    ugly_reup_dir = final_dir / "reup" / "default" / "reup_job_99"
    ugly_reup_dir.mkdir(parents=True)
    (ugly_reup_dir / "video.mp4").write_bytes(b"ugly-reup")
    (ugly_reup_dir / "caption.txt").write_text("Cú lừa ngoạn mục đêm khuya\n\n#drama #xuhuong", encoding="utf-8")
    (work_dir / "reup_job_99").mkdir(parents=True)
    (work_dir / "reup_job_99" / "job.json").write_text(
        json.dumps({"job_id": "reup_job_99", "output_filename": "reup/default/reup_job_99/video.mp4"}),
        encoding="utf-8",
    )

    video_lifecycle_store.upsert_lifecycle_record(
        {"id": "rec_ugly", "file_name": "reup/default/reup_job_99/video.mp4", "title": "Cú lừa ngoạn mục đêm khuya", "status": "rendered"},
        registry_path=tmp_path / "lifecycle.json",
        sync_db=False,
    )

    res = vault_manager.migrate_legacy_videos_to_vaults(final_dir, reup_work_dir=work_dir)
    assert res["errors"] == []
    assert res["moved"] >= 4  # 3 legacy items + new_style already clean or legacy_dir renamed if needed

    assert not flat_dir.exists()
    assert not (final_dir / "reup_12345.mp4").exists()
    assert not ugly_reup_dir.exists()

    threads_folders = [p.name for p in (final_dir / "threads" / "default").iterdir() if p.is_dir()]
    assert any("den-do-tuoi-nay-dung-nghe-ai" in name for name in threads_folders)

    reup_folders = [p.name for p in (final_dir / "reup" / "default").iterdir() if p.is_dir()]
    assert any("tham-hoa-dac-biet-p1" in name for name in reup_folders)
    assert any("cu-lua-ngoan-muc-dem-khuya" in name for name in reup_folders)

    for folder_path in (final_dir / "reup" / "default").iterdir():
        assert (folder_path / f"{folder_path.name}.mp4").is_file()

    updated_job99 = json.loads((work_dir / "reup_job_99" / "job.json").read_text(encoding="utf-8"))
    assert updated_job99["output_filename"].endswith(".mp4")
    assert not updated_job99["output_filename"].endswith("/video.mp4")
    assert "cu-lua-ngoan-muc-dem-khuya" in updated_job99["output_filename"]

    reg = video_lifecycle_store.load_lifecycle_registry(tmp_path / "lifecycle.json", sync_db=False)
    assert reg["items"]["rec_ugly"]["file_name"] == updated_job99["output_filename"]


def test_niche_voice_profiles_few_shot_and_cloning(tmp_path, monkeypatch):
    import app_ui
    import reup_translation_profiles
    import reup_tts_localizer

    prof_file = tmp_path / "translation_profiles.json"
    monkeypatch.setenv("REUP_TRANSLATION_PROFILES_PATH", str(prof_file))

    profs = reup_translation_profiles.load_translation_profiles()
    expected_niches = {
        "cooking_home",
        "cleaning_makeover",
        "science_explainer",
        "pet_drama",
        "life_hacks",
        "gaming_comedy",
    }
    assert expected_niches <= set(profs.keys())

    # Prompt blocks include Hook 3s, Fixed Pronouns, Forbidden Rules, and Few-Shot Sample Dialogues
    for nk in expected_niches:
        prompt_blk = reup_translation_profiles.build_prompt_block(nk)
        assert "MẪU HOOK 3 GIÂY ĐẦU:" in prompt_blk
        assert "XƯNG HÔ CỐ ĐỊNH" in prompt_blk
        assert "ĐIỀU CẤM TUYỆT ĐỐI:" in prompt_blk
        assert "BỘ VĂN MẪU THAM KHẢO" in prompt_blk

    # Pet drama uses the approved luyến-từ replacements while clean niches forbid them
    sample = "Ối giồi đm cái gì vậy vl vcl clgt"
    pet_clean = reup_tts_localizer.localize_text_for_reup_tts(sample, translation_mode="pet_drama")
    cook_clean = reup_tts_localizer.localize_text_for_reup_tts(sample, translation_mode="cooking_home")
    sci_clean = reup_tts_localizer.localize_text_for_reup_tts(sample, translation_mode="science_explainer")

    assert "đinh công mệnh" in pet_clean.lower()
    assert "vãi lúa" in pet_clean.lower()
    assert "vui cười lên" in pet_clean.lower()
    assert "cái lông gì thế" in pet_clean.lower()

    for clean_txt in (cook_clean, sci_clean):
        assert "đinh công mệnh" not in clean_txt.lower()
        assert "vãi lúa" not in clean_txt.lower()
        assert "cái lông" not in clean_txt.lower()

    # Cloning a custom niche voice profile via API persists cleanly for future pages
    client = app_ui.app.test_client()
    all_profs = client.get("/api/reup/translation_profiles").get_json()["profiles"]
    all_profs["beauty_review"] = {
        "id": "beauty_review",
        "label": "💄 Beauty & Skincare (Chị đẹp tư vấn)",
        "niche": "Mỹ phẩm / Chăm sóc da",
        "persona": "Chị gái hiểu thành phần mỹ phẩm, nói thẳng ưu nhược điểm.",
        "hook_templates": "1. 'Bôi sai bước này là mất tác dụng cả lọ serum!'",
        "rhythm_rules": "- Ngắn gọn 8-14 từ/câu, nêu rõ chất da phù hợp.",
        "pronoun_policy": "Xưng 'mình' - gọi 'mấy bà' nhất quán.",
        "profanity_policy": "Không chửi thề, không luyến từ.",
        "forbidden_rules": "- Không hứa trị dứt điểm bệnh da liễu.",
        "title_hashtag_guide": "Tiêu đề ngắn nêu loại da + công dụng thật #skincare #review.",
        "sample_dialogues": "[Mẫu]: 'Da dầu mụn đừng ham chồng nhiều lớp quá, tối giản ba bước thôi.'",
    }
    r_save = client.post("/api/reup/translation_profiles", json={"profiles": all_profs})
    assert r_save.status_code == 200
    assert "beauty_review" in r_save.get_json()["profiles"]
    beauty_block = reup_translation_profiles.build_prompt_block("beauty_review")
    assert "Chị gái hiểu thành phần mỹ phẩm" in beauty_block
    assert "Da dầu mụn đừng ham chồng nhiều lớp quá" in beauty_block


