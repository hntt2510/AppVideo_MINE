"""Tests for anti-cliche hook archetypes, sample rotation, channel memory & opening polish."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def test_built_in_profiles_have_hook_rotation_and_no_cliche_anchors(tmp_path):
    import reup_translation_profiles

    tp_path = tmp_path / "translation_profiles.json"
    # Simulate a legacy on-disk JSON where built-in profiles still had empty hook_list and old hook_templates
    legacy_payload = {
        "cooking_home": {
            "id": "cooking_home",
            "hook_list": [],
            "hook_rotation": False,
        },
        "dung_tin_doi_mat": {
            "id": "dung_tin_doi_mat",
            "label": "🪄 Đừng Tin Đôi Mắt",
            "niche": "Ảo thuật",
            "persona": "Bạn đồng hành tò mò",
            "hook_templates": "1. \"Khoan, nhìn kỹ tay này nè…\" 2. \"Đừng chớp mắt đoạn này nha.\"",
            "hook_list": ["Khoan, nhìn kỹ tay này nè…", "Đừng chớp mắt đoạn này nha."],
            "hook_rotation": True,
            "sparse_visual_mode": True,
        },
    }
    tp_path.write_text(json.dumps(legacy_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    profiles = reup_translation_profiles.load_translation_profiles(tp_path)
    cook = profiles["cooking_home"]
    assert cook["hook_rotation"] is True
    assert len(cook["hook_list"]) == 10
    assert "Sống nửa đời mới biết" not in cook["hook_templates"]
    assert "Sống nửa đời mới biết" not in cook["sample_dialogues"]
    assert "Bước một" in cook["sample_dialogues"]
    assert "cả nhà" in cook["pronoun_policy"]

    lh = profiles["life_hacks"]
    assert lh["hook_rotation"] is True
    assert len(lh["hook_list"]) >= 5
    assert "Sống nửa đời mới biết" not in lh["sample_dialogues"]

    # Every built-in seed profile must have >= 3 hooks & rotation enabled
    for key in reup_translation_profiles._build_seed_profiles():
        assert len(profiles[key]["hook_list"]) >= 3, key
        assert profiles[key]["hook_rotation"] is True, key

    # Custom profile preserved cleanly
    assert profiles["dung_tin_doi_mat"]["sparse_visual_mode"] is True
    assert len(profiles["dung_tin_doi_mat"]["hook_list"]) == 2


def test_cooking_home_rotates_all_10_hook_angles_and_samples(tmp_path, monkeypatch):
    import reup_translation_profiles

    tp_path = tmp_path / "tp.json"
    monkeypatch.setattr(reup_translation_profiles, "_MEMORY_HOOK_ROTATION_STATE", {})

    reup_translation_profiles.load_translation_profiles(tp_path)
    primary_lines = []
    first_samples = []
    for _ in range(10):
        block = reup_translation_profiles.build_prompt_block(
            "cooking_home",
            path=tp_path,
            chunk_position="opening",
            rotate_hook=True,
        )
        assert "🎯 GÓC MỞ BÀI ƯU TIÊN LƯỢT NÀY" in block
        assert "CẤM dùng cụm sáo rỗng 'Sống nửa đời (người) mới biết...'" in block
        for ln in block.splitlines():
            if "🎯 GÓC MỞ BÀI ƯU TIÊN LƯỢT NÀY" in ln:
                primary_lines.append(ln.strip())
            if ln.strip().startswith("[Mẫu "):
                first_samples.append(ln.strip()[:28])
                break

    assert len(set(primary_lines)) == 10
    assert len(set(first_samples)) >= 3


def test_collect_recent_channel_openings_flags_repeated_cliche_stems(tmp_path):
    import reup_pipeline
    from reup_studio import job_store

    for idx in range(5):
        created = job_store.create_job(
            source_url=f"https://www.douyin.com/video/76000000000{idx}",
            profile_slug="ngon_nhu_me_nau",
            title=f"BÍ QUYẾT LÀM MÓN SỐ {idx + 1} NGON CHUẨN VỊ",
            settings_snapshot={"translation_mode": "cooking_home"},
            work_root=tmp_path,
        )
        job_store.update_job(
            created["job_id"],
            {
                "translation_mode": "cooking_home",
                "segments": [
                    {
                        "id": 1,
                        "start_ms": 0,
                        "end_ms": 3000,
                        "vi_text": f"Sống nửa đời mới biết, món số {idx + 1} làm kiểu này mới ngon.",
                    }
                ],
            },
            work_root=tmp_path,
        )

    # Different page must not pollute ngon_nhu_me_nau history
    other_job = job_store.create_job(
        source_url="https://www.douyin.com/video/769999999999",
        profile_slug="game_thu_tau_hai",
        title="PHA QUAY XE ĐI VÀO LÒNG ĐẤT",
        settings_snapshot={"translation_mode": "gaming_comedy"},
        work_root=tmp_path,
    )
    job_store.update_job(
        other_job["job_id"],
        {
            "translation_mode": "gaming_comedy",
            "segments": [{"id": 1, "start_ms": 0, "end_ms": 2000, "vi_text": "Ủa alo mới vô đã toang?"}],
        },
        work_root=tmp_path,
    )

    hist = reup_pipeline.collect_recent_channel_openings(
        profile_slug="ngon_nhu_me_nau",
        translation_mode="cooking_home",
        limit=8,
        work_root=tmp_path,
    )
    assert len(hist["openings"]) == 5
    assert "sống nửa đời mới" in hist["repeated_opening_prefixes"]
    assert "bí quyết" in hist["repeated_title_prefixes"]

    block = reup_pipeline.format_recent_channel_anti_repeat_block(hist)
    assert "🚫 CHỐNG LẶP MỞ BÀI & TIÊU ĐỀ" in block
    assert "sống nửa đời mới" in block
    assert "Ủa alo mới vô đã toang?" not in block


def test_repair_repetitive_opening_rewrites_via_llm_and_has_deterministic_fallback(tmp_path, monkeypatch):
    import reup_pipeline
    import reup_translation_profiles

    monkeypatch.setattr(reup_translation_profiles, "_MEMORY_HOOK_ROTATION_STATE", {})
    prof = reup_translation_profiles.get_profile("cooking_home")
    hist = {
        "openings": [
            "Sống nửa đời mới biết, thịt quay làm kiểu này mới ngon.",
            "Sống nửa đời mới biết, bò xào tỏi tây kiểu này mới ngon.",
        ],
        "titles": [
            "BÍ QUYẾT LÀM THỊT QUAY GIÒN BÌ",
            "BÍ QUYẾT HẤP CÁ VƯỢC NGON CHUẨN VỊ",
        ],
        "repeated_opening_prefixes": ["sống nửa đời mới"],
        "repeated_title_prefixes": ["bí quyết", "ngon chuẩn vị"],
    }
    segs = [
        {
            "id": 1,
            "start_ms": 0,
            "end_ms": 3400,
            "original_text": "今天分享一个家常红烧肉的做法",
            "vi_text": "Sống nửa đời người mới biết, thịt kho làm kiểu này mới ngon.",
        },
        {
            "id": 2,
            "start_ms": 3450,
            "end_ms": 6200,
            "original_text": "先冷水下锅焯水",
            "vi_text": "Bước một, mình cho thịt vào nồi nước lạnh chần sơ cho hết mùi.",
        },
    ]

    logs = []
    called_prompts = []

    def fake_llm_rewrite(parts, ctx, has_audio):
        called_prompts.append(parts[0])
        assert has_audio is False
        assert "Bước một, mình cho thịt" in parts[0]
        return {
            "vi_text": "Thịt kho làm theo cách này lên màu cánh gián đẹp mà thịt mềm tan luôn nha cả nhà.",
            "video_title": "THỊT KHO MỀM TAN LÊN MÀU CÁNH GIÁN",
            "video_caption": "Mâm cơm chiều có đĩa thịt kho mềm thơm thế này là hao cơm lắm cả nhà ơi!",
        }

    fixed_segs, fixed_title, fixed_cap, changed = reup_pipeline._repair_repetitive_opening_if_needed(
        segments=segs,
        video_title="BÍ QUYẾT LÀM THỊT KHO NGON CHUẨN VỊ",
        video_caption="Sống nửa đời mới biết, thịt kho ngon chuẩn vị.",
        history=hist,
        translation_mode="cooking_home",
        prof_obj=prof,
        call_json_fn=fake_llm_rewrite,
        log_cb=logs.append,
    )
    assert changed is True
    assert len(called_prompts) == 1
    assert "Sống nửa đời" not in fixed_segs[0]["vi_text"]
    assert "Thịt kho" in fixed_segs[0]["vi_text"]
    assert fixed_title == "THỊT KHO MỀM TAN LÊN MÀU CÁNH GIÁN"
    assert any("AI Hook Polish" in ln for ln in logs)

    # Verify deterministic fallback when Gemini text rewrite fails
    def failing_llm(_parts, _ctx, _has_audio):
        raise RuntimeError("quota exhausted")

    fb_segs, fb_title, _fb_cap, fb_changed = reup_pipeline._repair_repetitive_opening_if_needed(
        segments=segs,
        video_title="BÍ QUYẾT LÀM THỊT KHO NGON CHUẨN VỊ",
        video_caption="",
        history=hist,
        translation_mode="cooking_home",
        prof_obj=prof,
        call_json_fn=failing_llm,
    )
    assert fb_changed is True
    assert not fb_segs[0]["vi_text"].lower().startswith("sống nửa đời")
    assert "Thịt kho" in fb_segs[0]["vi_text"]
    assert not fb_title.startswith("BÍ QUYẾT ")
