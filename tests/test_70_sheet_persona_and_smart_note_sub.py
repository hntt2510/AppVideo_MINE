"""Tests for Google Sheet Persona Parser, Hook Rotation, Visual-Only Mode & Note-vs-Sub Smart Layout."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

SAMPLE_SHEET_PASTED_BLOCKS = '''"TÊN HIỂN THỊ: Đừng Tin Đôi Mắt
NHÓM NGÁCH: Ảo thuật / thị giác đánh lừa (visual trick), nguồn 魔术师阿瑟; video visual-only, rất ít thoại — hình ảnh là nhân vật chính, giọng Việt chỉ làm người dẫn chuyện tò mò.
PERSONA / VĂN PHONG AI: Người bạn thách đố thân thiện, hơi láu, nói như đang ngồi cạnh xem cùng: ngạc nhiên thật, không giảng giải, không tỏ ra biết hết. Câu ngắn, nhịp nhanh, để khoảng lặng cho khán giả tự nhìn. Tuyệt đối không giải thích bí mật/mẹo của màn ảo thuật, không khẳng định siêu nhiên là thật — giữ cảm giác ""không hiểu sao làm được"".
MẪU HOOK 3 GIÂY ĐẦU (chọn 1, xoay vòng, không lặp 2 video liên tiếp): 1) ""Khoan, nhìn kỹ tay này nè…"" 2) ""Đừng chớp mắt đoạn này nha."" 3) ""Bạn thấy nó biến mất chưa?"" 4) ""Tua lại cũng chưa chắc thấy đâu."" 5) ""Cái này không cắt ghép đâu, nhìn nè."" 6) ""Đoán thử nó đang ở tay nào?"" 7) ""Mắt bạn sắp bị lừa rồi đó."" 8) ""Xem hết mới biết mình vừa bỏ lỡ cái gì."" 9) ""Một giây thôi, đừng rời mắt."" 10) ""Ai thấy được chỗ giấu, comment liền nha.""
NHỊP THOẠI / CẤU TRÚC: 0–3 giây: 1 câu hook thách đố. Giữa video: im lặng là chính, tối đa 1–2 câu đệm rất ngắn (""rồi nè…"", ""thấy chưa?"") đúng nhịp tay, không nói đè lên khoảnh khắc reveal. Giây reveal: để hình tự nói, chỉ thêm 1 tiếng cảm thán ngắn nếu cần (""Ủa?"", ""Trời ơi…""). Cuối video: 1 câu CTA đoán/comment hoặc thách xem lại, không xin like/share dài dòng. Tổng thoại mỗi video: 2–4 câu ngắn; video càng ít thoại gốc càng ít câu Việt, không bịa thoại cho nhân vật không nói.
XƯNG HÔ: gọi khán giả ""bạn / mọi người"", tự xưng ""mình"" khi cần; không dùng ""cả nhà/em/chị"" (giọng gia đình của Page nấu ăn), không ""tao–mày"", không slang nặng. Giọng trẻ, ngang hàng, thách đố vui.
TỪ NÊN DÙNG: nhìn kỹ, khoan, đừng chớp mắt, tua lại, đoán thử, thấy chưa, biến mất, xuất hiện, giấu ở đâu, comment đoán, xem lại lần hai.
TỪ / CÁCH NÓI CẤM: giải thích bí mật hay cách làm ảo thuật; khẳng định ""phép thuật thật/siêu nhiên có thật""; clickbait lừa (""xem là giàu"", ""bí mật động trời""); thuật ngữ kỹ thuật ảo thuật khó hiểu; CTA xin like/share/follow lặp lại; nói dài che mất hình; dịch máy móc từng chữ khi gốc gần như không thoại.
CAPTION MẪU (chọn 1 + 1 CTA): 1) ""Đừng chớp mắt… bạn thấy nó biến mất lúc nào? 👀"" 2) ""Tua lại 3 lần vẫn không thấy chỗ giấu 😳 Ai thấy comment nha!"" 3) ""Mắt mình bị lừa hay tay này quá nhanh?"" 4) ""Đoán đúng tay nào trước khi xem hết không?"" 5) ""Xem lần hai mới thấy mình bỏ lỡ cái gì…"" Hashtag gọn 3–5: #aothuat #dungtindoimat #visualtrick #xuhuong #reels.
LƯU Ý RENDER: phụ đề chữ to, ít chữ, đặt không che tay/vật thể chính; giữ âm thanh gốc (tiếng khán giả, hiệu ứng) làm nền; voice Việt nhẹ, trẻ, tốc độ vừa, nhấn ở hook và câu chốt; không chèn nhạc át khoảnh khắc reveal."
"TÊN HIỂN THỊ: Sắm Đồ Mới
NHÓM NGÁCH: Review/test đồ gia dụng mới, tránh bẫy mua sắm; nguồn 奥奥冲鸭（测评版） đã được Muse 3 QA duyệt OK 2026-12-15.
PERSONA / VĂN PHONG AI: Người bạn từng mua hớ nên test giùm trước: thẳng, thực tế, hơi hài khi đồ dở, khen chê có căn cứ test chứ không quảng cáo.
MẪU HOOK 3 GIÂY ĐẦU (chọn 1, xoay vòng): 1) ""Đừng mua cái này trước khi xem đoạn test này."" 2) ""Quảng cáo nói một đằng, test thật ra một nẻo."" 3) ""Món này nhìn xịn mà dùng thử mới biết…"" 4) ""Tiền này bỏ ra có đáng không, xem hết là rõ."" 5) ""Ai định sắm món này, khoan 30 giây đã."" 6) ""Test thật, không tua, kết quả ở cuối.""
NHỊP THOẠI / CẤU TRÚC: 0–3 giây hook cảnh báo/tò mò. Giữa: dịch sát thoại test gốc, giữ nguyên số liệu/điều kiện test. Cuối: 1 câu kết luận đáng mua / cân nhắc / né + 1 CTA hỏi trải nghiệm.
XƯNG HÔ: ""bạn / mọi người"", tự xưng ""mình""; slang nhẹ đời thường (mua hớ, xịn xò, dở ẹc, đáng tiền, né gấp) vừa phải.
TỪ NÊN DÙNG: test thật, đáng tiền, mua hớ, né gấp, kết quả rõ, dùng thử mới biết, ai nên mua, ai nên tránh.
TỪ / CÁCH NÓI CẤM: khẳng định quảng cáo thay nhà bán (""tốt nhất thị trường"", ""mua ngay kẻo hết""); bịa giá/link/mã giảm giá Việt Nam khi gốc không có.
CAPTION MẪU: 1) ""Quảng cáo một đằng, test thật một nẻo 😳 Nhà bạn có món này chưa?"" 2) ""Định sắm món này thì xem đoạn cuối trước đã."" 3) ""Đáng tiền hay mua hớ? Kết quả ở cuối video."" Hashtag 3–5: #samdomoi #reviewgiadung #testthat #muasamthongminh #reels.
GEMINI DỊCH THOẠI RIÊNG: giữ số liệu + điều kiện test nguyên văn, câu ngắn nhịp nhanh, thuật ngữ gia dụng dịch đời thường, không thêm lời khen thương mại.
LƯU Ý: nguồn sát thương mại — khi render tránh giữ nguyên lời kêu gọi mua của gốc."
"TÊN HIỂN THỊ: Tám Chuyện
NHÓM NGÁCH: Người thật thoại/kể chuyện + test cực hạn.
PERSONA / VĂN PHONG AI: Người bạn tám chuyện mê thử cái khó: tò mò, lì, kể như đang hóng cùng khán giả.
MẪU HOOK 3 GIÂY ĐẦU (chọn 1, xoay vòng): 1) ""Thử thách này nghe vô lý mà làm thật nè."" 2) ""Đoán xem nó chịu được bao lâu?"" 3) ""Người ta bảo bền lắm, đem ra test cực hạn luôn."" 4) ""Đoạn cuối mới là đoạn không ngờ tới."" 5) ""Cái này mà qua được bài test này thì nể thật."" 6) ""Xem tới cuối rồi hẵng kết luận nha.""
NHỊP THOẠI / CẤU TRÚC: 0–3 giây hook cực hạn/đố kết quả. Giữa: giữ nhịp hồi hộp theo từng nấc test, để tiếng thật/phản ứng thật gánh đoạn cao trào.
XƯNG HÔ: ""bạn / mọi người"", tự xưng ""mình""; slang tám chuyện nhẹ vừa phải, không tao–mày.
TỪ NÊN DÙNG: test cực hạn, chịu được bao lâu, đoán xem, kết quả cuối, không ngờ tới, nể thật.
TỪ / CÁCH NÓI CẤM: khẳng định an toàn/khuyến khích khán giả tự làm thử nguy hiểm ở nhà; bịa số liệu test.
CAPTION MẪU: 1) ""Đoán xem nó chịu được bao lâu? Đoạn cuối bất ngờ lắm 😳"" 2) ""Test cực hạn kiểu này ai dám thử ở nhà không?"" 3) ""Nghe vô lý mà kết quả nể thật."" Hashtag 3–5: #tamchuyen #testcuchan #kechuyen #xuhuong #reels.
GEMINI DỊCH THOẠI RIÊNG: giữ nguyên thứ tự nấc test + số liệu, dịch lời kể thành giọng tám tự nhiên câu ngắn.
LƯU Ý RENDER (theo QA Muse 3): xác minh quyền 3 video đồng sáng tạo trong kho."'''


def test_parse_sheet_persona_specs_unescapes_and_maps_all_fields():
    import reup_translation_profiles

    items = reup_translation_profiles.parse_sheet_persona_specs(SAMPLE_SHEET_PASTED_BLOCKS)
    assert len(items) == 3
    by_id = {it["id"]: it for it in items}
    assert set(by_id.keys()) == {"dung_tin_doi_mat", "sam_do_moi", "tam_chuyen"}

    magic = by_id["dung_tin_doi_mat"]
    assert magic["importable"] is True
    assert magic["hook_count"] == 10
    assert magic["hook_rotation"] is True
    assert magic["sparse_visual_mode"] is True
    assert magic["default_hashtags"] == "#aothuat #dungtindoimat #visualtrick #xuhuong #reels"
    assert magic["suggested_render_overrides"]["original_volume"] == pytest.approx(0.45)
    assert magic["suggested_render_overrides"]["bgm_volume"] == pytest.approx(0.06)
    assert magic["suggested_render_overrides"]["align_to_audio_onsets"] is False
    # Inner doubled quotes unescaped cleanly
    assert '"không hiểu sao làm được"' in magic["profile"]["persona"]
    assert "nhìn kỹ, khoan, đừng chớp mắt" in magic["profile"]["preferred_words"]

    shop = by_id["sam_do_moi"]
    assert shop["hook_count"] == 6
    assert shop["sparse_visual_mode"] is False
    assert "giữ số liệu + điều kiện test nguyên văn" in shop["profile"]["gemini_translation_rules"]

    chat = by_id["tam_chuyen"]
    assert chat["hook_count"] == 6
    assert "xác minh quyền 3 video đồng sáng tạo" in chat["profile"]["render_notes"]
    assert chat["suggested_render_overrides"]["original_volume"] == pytest.approx(0.35)


def test_parse_research_note_row_is_skipped_and_never_overwrites():
    import reup_translation_profiles

    tsv = "Ngon Như Mẹ Nấu\tXưng hô gia đình HOẶC slang ngang hàng. Hook 1 dòng tiện ích.\tVD\t2026-12-14\tĐã chưng v2"
    items = reup_translation_profiles.parse_sheet_persona_specs(tsv)
    assert len(items) == 1
    assert items[0]["parse_status"] == "research_note"
    assert items[0]["importable"] is False


def test_hook_rotation_and_prompt_injection(tmp_path):
    import reup_translation_profiles

    prof_path = tmp_path / "tp.json"
    state_path = tmp_path / "rot.json"
    items = reup_translation_profiles.parse_sheet_persona_specs(SAMPLE_SHEET_PASTED_BLOCKS)
    reup_translation_profiles.save_translation_profiles(
        {it["id"]: it["profile"] for it in items},
        path=prof_path,
    )

    hooks_seen = []
    for _ in range(10):
        rotated = reup_translation_profiles.next_rotated_hooks(
            "dung_tin_doi_mat",
            items[0]["profile"]["hook_list"],
            advance=True,
            state_path=state_path,
        )
        hooks_seen.append(rotated[0])
    # All 10 hooks visited sequentially without back-to-back repetition
    assert len(set(hooks_seen)) == 10
    for i in range(1, len(hooks_seen)):
        assert hooks_seen[i] != hooks_seen[i - 1]

    prompt_txt = reup_translation_profiles.build_prompt_block("sam_do_moi", path=prof_path, rotate_hook=True)
    assert "TỪ / CỤM TỪ NÊN DÙNG" in prompt_txt
    assert "QUY TẮC GEMINI DỊCH THOẠI RIÊNG" in prompt_txt
    assert "XOAY VÒNG" in prompt_txt


def test_api_parse_sheet_and_apply_imported_preserves_font_40(tmp_path, monkeypatch):
    import app_ui
    import reup_settings
    import reup_translation_profiles

    tp_path = tmp_path / "translation_profiles.json"
    rs_path = tmp_path / "reup_settings.json"
    rps_path = tmp_path / "reup_profile_settings.json"
    monkeypatch.setenv("REUP_TRANSLATION_PROFILES_PATH", str(tp_path))
    monkeypatch.setenv("REUP_SETTINGS_PATH", str(rs_path))
    monkeypatch.setenv("REUP_PROFILE_SETTINGS_PATH", str(rps_path))

    # User already customized dung_tin_doi_mat font_size=40
    reup_settings.save_profile_reup_settings("dung_tin_doi_mat", {"subtitle_font_size": 40, "translation_mode": "genz_viet"})
    reup_settings.save_profile_reup_settings("default", {"subtitle_font_size": 40, "frame_mode": "blur_bg"})

    client = app_ui.app.test_client()
    r1 = client.post("/api/reup/translation_profiles/parse_sheet", json={"raw_text": SAMPLE_SHEET_PASTED_BLOCKS})
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1["success"] is True
    assert len(d1["items"]) == 3

    r2 = client.post(
        "/api/reup/translation_profiles/apply_imported",
        json={"items": d1["items"], "auto_bind_pages": True, "apply_render_hints": True},
    )
    assert r2.status_code == 200
    d2 = r2.get_json()
    assert set(d2["saved_ids"]) == {"dung_tin_doi_mat", "sam_do_moi", "tam_chuyen"}

    reloaded = reup_translation_profiles.load_translation_profiles(tp_path)
    assert reloaded["dung_tin_doi_mat"]["sparse_visual_mode"] is True

    magic_cfg = reup_settings.load_profile_reup_settings("dung_tin_doi_mat")
    assert magic_cfg["translation_mode"] == "dung_tin_doi_mat"
    assert magic_cfg["subtitle_font_size"] == 40
    assert magic_cfg["original_volume"] == pytest.approx(0.45)

    sam_cfg = reup_settings.load_profile_reup_settings("sam_do_moi")
    assert sam_cfg["translation_mode"] == "sam_do_moi"
    assert sam_cfg["subtitle_font_size"] == 40


def test_subtitle_detector_rejects_mid_screen_editor_notes_and_sparse_qa(tmp_path):
    from reup_studio import subtitle_detector

    assert subtitle_detector.is_editor_note_text("观众视角") is True
    assert subtitle_detector.is_editor_note_text("魔术师视角") is True
    assert subtitle_detector.is_editor_note_text("慢动作") is True
    assert subtitle_detector.is_editor_note_text("第一步") is True
    # Spoken sentences must NOT be treated as notes
    assert subtitle_detector.is_editor_note_text("把两个小框框交叉翻过来就穿过去了") is False
    assert subtitle_detector.is_editor_note_text("今天我们来看看怎么用这个工具") is False

    # Mid-screen notes at y=0.472 -> sparse/note gate returns True (skip masking!)
    mid_boxes = [{"x_percent": 0.225, "y_percent": 0.472, "width_percent": 0.72, "height_percent": 0.06, "sample_text": "观众视角", "confidence": 0.99}]
    assert subtitle_detector._is_sparse_or_note_only_detections([], mid_boxes, 15.0) is True

    # Single isolated popup even at y=0.72 on a 25s video -> skip masking!
    sparse_tracks = [{"start_sec": 4.0, "end_sec": 5.2, "x_percent": 0.2, "y_percent": 0.72, "width_percent": 0.5, "height_percent": 0.06, "sample_text": "看看这里", "confidence": 0.9}]
    low_summary = [{"x_percent": 0.2, "y_percent": 0.72, "width_percent": 0.5, "height_percent": 0.06, "sample_text": "看看这里", "confidence": 0.9}]
    assert subtitle_detector._is_sparse_or_note_only_detections(sparse_tracks, low_summary, 25.0) is True

    # Continuous spoken dialogue in lower zone (>= 0.60) -> MUST keep masking!
    dialogue_tracks = [
        {"start_sec": 0.5, "end_sec": 3.5, "x_percent": 0.15, "y_percent": 0.76, "width_percent": 0.70, "height_percent": 0.06, "sample_text": "今天我们做个小实验", "confidence": 0.92},
        {"start_sec": 3.6, "end_sec": 7.0, "x_percent": 0.15, "y_percent": 0.76, "width_percent": 0.70, "height_percent": 0.06, "sample_text": "首先把这两张卡片叠起来", "confidence": 0.95},
        {"start_sec": 7.1, "end_sec": 11.5, "x_percent": 0.15, "y_percent": 0.76, "width_percent": 0.70, "height_percent": 0.06, "sample_text": "你看它居然直接穿过去了", "confidence": 0.91},
    ]
    assert subtitle_detector._is_sparse_or_note_only_detections(dialogue_tracks, [dialogue_tracks[0]], 14.0) is False

    # QA unmasked guard: if Phase 1+2 confirmed clean, 1 isolated frame hit never creates a blur bar
    import numpy as np
    fake_samples = [(3.0, np.zeros((320, 180, 3), dtype=np.uint8)), (10.0, np.zeros((320, 180, 3), dtype=np.uint8))]
    with mock.patch.object(subtitle_detector, "_read_qa_sample_frames", return_value=fake_samples), \
         mock.patch.object(subtitle_detector, "_scan_masked_preview_for_leaked_subtitles", return_value=[{"x_percent": 0.2, "y_percent": 0.66, "width_percent": 0.5, "height_percent": 0.06, "sample_text": "厉害", "ts": 3.0}]), \
         mock.patch.object(subtitle_detector, "_run_gemini_vision_qa", return_value=None):
        qa_res = subtitle_detector.qa_verify_and_refine_subtitle_mask(
            "dummy.mp4", str(tmp_path), duration_sec=15.0,
            mask_boxes=[], dynamic_tracks=[], use_gemini=False, use_easyocr=True,
        )
    assert qa_res["healed"] is False
    assert qa_res["mask_boxes"] == []


def test_clean_unmasked_subtitle_layout_uses_lower_center_and_ui_parity():
    import reup_pipeline

    lay = reup_pipeline.compute_effective_subtitle_layout(
        1080, 1920, 1080, 1920,
        frame_mode="blur_bg",
        subtitle_position_mode="auto_by_aspect",
        mask_boxes=[],
        mask_y_percent=0.472,
        subtitle_font_size=40,
    )
    assert lay["mode"] == "clean_lower_center"
    assert lay["subtitle_y_percent"] == pytest.approx(0.875)
    assert lay["margin_l"] == 60
    assert lay["margin_r"] == 60

    app_txt = (ROOT_DIR / "app_ui.py").read_text(encoding="utf-8")
    web_txt = (ROOT_DIR / "web" / "index.html").read_text(encoding="utf-8")
    for fname, content in (("app_ui.py", app_txt), ("web/index.html", web_txt)):
        for needle in (
            "parseSheetPersonas",
            "applyImportedSheetPersonas",
            "showSheetPersonaImportPanel",
            "Tự động thông minh (Có sub đè khung mờ / Không sub hoặc chỉ Note để sạch giữa-dưới)",
        ):
            assert needle in content, f"{needle} missing from {fname}"
        # Guard against single-statement `@event="if (...)"` Vue syntax crashes
        unsafe = re.findall(r'@(?:click|change|input|pointer\w+)="if\s*\([^"]+"', content)
        bad = [u for u in unsafe if ";" not in u]
        assert not bad, f"Unsafe Vue inline if expression in {fname}: {bad}"


def test_sparse_visual_mode_minimum_two_lines_guard(tmp_path, monkeypatch):
    import reup_pipeline
    import reup_translation_profiles

    tp_path = tmp_path / "tp.json"
    items = reup_translation_profiles.parse_sheet_persona_specs(SAMPLE_SHEET_PASTED_BLOCKS)
    reup_translation_profiles.save_translation_profiles(
        {it["id"]: it["profile"] for it in items},
        path=tp_path,
    )
    monkeypatch.setenv("REUP_TRANSLATION_PROFILES_PATH", str(tp_path))

    fake_video = tmp_path / "magic.mp4"
    fake_video.write_bytes(b"0")
    frames_dir = tmp_path / "work" / "vision_frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    (frames_dir / "f_01.jpg").write_bytes(b"\xff\xd8\xff")

    monkeypatch.setattr(reup_pipeline, "_get_gemini_keys", lambda: ["fake-test-key"])
    monkeypatch.setattr(reup_pipeline, "get_ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(reup_pipeline.subprocess, "run", lambda *a, **kw: mock.Mock(returncode=0))
    fake_client = mock.Mock()
    fake_client.models.generate_content.return_value = mock.Mock(
        text=json.dumps({
            "video_title": "Test Magic",
            "video_caption": "Test",
            "hashtags": "#aothuat",
            "bgm_mood": ["curious"],
            "bgm_reason": "test",
            "segments": [{"id": 1, "start_ms": 0, "end_ms": 1400, "original_text": "", "vi_text": "Khoan, nhìn kỹ tay này nè…"}],
        })
    )
    monkeypatch.setattr(reup_pipeline, "_make_gemini_client", lambda *_a, **_kw: fake_client)

    res = reup_pipeline.extract_and_translate_segments(
        str(fake_video),
        str(tmp_path / "work"),
        translation_mode="dung_tin_doi_mat",
        duration_sec=24.0,
    )
    assert len(res["segments"]) == 2
    assert res["segments"][0]["id"] == 1
    assert res["segments"][1]["id"] == 2
    assert res["segments"][1]["start_ms"] >= 20000
    assert "Tua lại" in res["segments"][1]["vi_text"]


def test_run_reup_pipeline_accepts_profile_name_and_real_module_routes_to_reup_studio(tmp_path, monkeypatch):
    import inspect
    import threading
    import app_ui
    import reup_pipeline
    import reup_studio
    import vault_manager
    import video_lifecycle_store as vls
    from test_18_creator_reup_phase1 import _build_douyin_v1_payload

    sig = inspect.signature(reup_pipeline.run_reup_pipeline)
    assert "profile_name" in sig.parameters
    assert sig.parameters["profile_name"].default == ""

    app_ui.reset_creator_reup_runtime_for_tests(data_dir=str(tmp_path / "cr"))
    work_root = tmp_path / "reup_work"
    final_dir = tmp_path / "final"
    prof_path = tmp_path / "vault_profiles.json"
    rs_path = tmp_path / "reup_settings.json"
    rps_path = tmp_path / "reup_profile_settings.json"
    final_dir.mkdir(parents=True, exist_ok=True)
    work_root.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("REUP_STUDIO_WORK_DIR", str(work_root))
    monkeypatch.setenv("REUP_SETTINGS_PATH", str(rs_path))
    monkeypatch.setenv("REUP_PROFILE_SETTINGS_PATH", str(rps_path))
    monkeypatch.setattr(app_ui, "FINAL_DIR", str(final_dir))
    monkeypatch.setattr(app_ui, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(reup_pipeline, "REUP_WORK_DIR", str(work_root))
    monkeypatch.setattr(reup_pipeline, "FINAL_DIR", str(final_dir))
    monkeypatch.setattr(vault_manager, "DEFAULT_PROFILES_PATH", prof_path)
    monkeypatch.setattr(vls, "DEFAULT_REGISTRY_PATH", tmp_path / "lifecycle.json")
    monkeypatch.setattr(vls, "_load_db_registry_payload", lambda: None)
    monkeypatch.setattr(vls, "_save_db_registry_payload", lambda *_a, **_kw: None)

    stage_calls = []
    done_ev = threading.Event()

    def _mock_prepare(job_id, custom_cookies="", creator_store=None):
        stage_calls.append(("prepare", job_id))
        return {"job_id": job_id, "status": "prepared"}

    def _mock_render(job_id, creator_store=None):
        stage_calls.append(("render", job_id))
        done_ev.set()
        return {"job_id": job_id, "status": "done"}

    monkeypatch.setattr(reup_studio, "run_prepare_stage", _mock_prepare)
    monkeypatch.setattr(reup_studio, "run_render_stage", _mock_render)
    # Fail loudly if real module falls into legacy stub branch calling run_reup_pipeline directly
    monkeypatch.setattr(
        reup_pipeline,
        "run_reup_pipeline",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Should route to reup_studio 2-stage flow")),
    )

    client = app_ui.app.test_client()
    payload = _build_douyin_v1_payload(
        creator_id="c_ngon",
        items=[{
            "video_id": "7621486640108701163",
            "creator_id": "c_ngon",
            "creator_name": "Ngon Như Mẹ Nấu",
            "video_url": "https://www.douyin.com/video/7621486640108701163",
            "content_type": "video",
            "title": "Test Ngon Nhu Me Nau",
            "likes": 25000,
            "duration_seconds": 30,
            "published_at": "2026-12-15 22:00",
        }],
    )
    payload["creator"]["creator_name"] = "Ngon Như Mẹ Nấu"
    imp_resp = client.post(
        "/api/creator_reup/import_json",
        json={"json_text": json.dumps(payload), "file_name": "ngon.json", "reference_time": "2026-12-15T22:30:00+07:00"},
    )
    assert imp_resp.status_code == 200, imp_resp.get_json()
    vkey = "douyin:7621486640108701163"
    assert client.post("/api/creator_reup/videos/rights", json={"video_keys": [vkey], "rights_status": "approved_for_reup"}).status_code == 200

    try:
        resp = client.post("/api/creator_reup/run_selected", json={"video_keys": [vkey]})
        assert resp.status_code == 200, resp.get_json()
        jids = resp.get_json()["reup_studio_job_ids"]
        assert len(jids) == 1
        assert done_ev.wait(timeout=10), f"Timed out waiting for 2-stage routing: {stage_calls}"
        assert stage_calls == [("prepare", jids[0]), ("render", jids[0])]
    finally:
        if getattr(app_ui, "_creator_reup_executor", None) is not None:
            app_ui._creator_reup_executor.shutdown(wait=True)
            app_ui._creator_reup_executor = None


def test_profile_reup_settings_never_overrides_global_max_workers(tmp_path, monkeypatch):
    import reup_settings

    rs_path = tmp_path / "reup_settings.json"
    rps_path = tmp_path / "reup_profile_settings.json"
    monkeypatch.setenv("REUP_SETTINGS_PATH", str(rs_path))
    monkeypatch.setenv("REUP_PROFILE_SETTINGS_PATH", str(rps_path))

    reup_settings.save_reup_settings({"max_workers": 2})
    rps_path.write_text(
        json.dumps({"san_anh_bo_bien": {"max_workers": 3, "subtitle_font_size": 42}}),
        encoding="utf-8",
    )

    loaded = reup_settings.load_profile_reup_settings("san_anh_bo_bien")
    assert loaded["max_workers"] == 2
    assert loaded["subtitle_font_size"] == 42

    saved = reup_settings.save_profile_reup_settings(
        "san_anh_bo_bien",
        {"max_workers": 3, "subtitle_font_size": 44},
    )
    assert saved["max_workers"] == 2
    assert saved["subtitle_font_size"] == 44
    raw_stored = json.loads(rps_path.read_text(encoding="utf-8"))
    assert "max_workers" not in raw_stored["san_anh_bo_bien"]


def test_global_reup_executor_caps_concurrency_across_pages_and_entry_points(tmp_path, monkeypatch):
    import threading
    import time
    import app_ui
    import reup_pipeline
    import reup_studio
    import vault_manager
    import video_lifecycle_store as vls
    from test_18_creator_reup_phase1 import _build_douyin_v1_payload

    app_ui.reset_creator_reup_runtime_for_tests(data_dir=str(tmp_path / "cr"))
    work_root = tmp_path / "reup_work"
    final_dir = tmp_path / "final"
    prof_path = tmp_path / "vault_profiles.json"
    rs_path = tmp_path / "reup_settings.json"
    rps_path = tmp_path / "reup_profile_settings.json"
    final_dir.mkdir(parents=True, exist_ok=True)
    work_root.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("REUP_STUDIO_WORK_DIR", str(work_root))
    monkeypatch.setenv("REUP_SETTINGS_PATH", str(rs_path))
    monkeypatch.setenv("REUP_PROFILE_SETTINGS_PATH", str(rps_path))
    monkeypatch.setattr(app_ui, "FINAL_DIR", str(final_dir))
    monkeypatch.setattr(app_ui, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(reup_pipeline, "REUP_WORK_DIR", str(work_root))
    monkeypatch.setattr(reup_pipeline, "FINAL_DIR", str(final_dir))
    monkeypatch.setattr(vault_manager, "DEFAULT_PROFILES_PATH", prof_path)
    monkeypatch.setattr(vls, "DEFAULT_REGISTRY_PATH", tmp_path / "lifecycle.json")
    monkeypatch.setattr(vls, "_load_db_registry_payload", lambda: None)
    monkeypatch.setattr(vls, "_save_db_registry_payload", lambda *_a, **_kw: None)

    # Simulate divergent per-profile max_workers=3 while global is strictly 2
    rps_path.write_text(
        json.dumps({
            "ngon_nhu_me_nau": {"max_workers": 3},
            "san_anh_bo_bien": {"max_workers": 3},
        }),
        encoding="utf-8",
    )

    state_lock = threading.Lock()
    stats = {"active": 0, "peak": 0, "done": 0, "started_order": []}
    first_two_active = threading.Event()
    release_first_batch = threading.Event()
    all_seven_done = threading.Event()

    def _mock_prepare(job_id, custom_cookies="", creator_store=None, **_kw):
        with state_lock:
            stats["active"] += 1
            stats["peak"] = max(stats["peak"], stats["active"])
            job_obj = reup_studio.get_job(job_id, work_root=work_root) or {}
            stats["started_order"].append((job_id, job_obj.get("profile_slug") or "direct"))
            if len(stats["started_order"]) >= 2:
                first_two_active.set()
        release_first_batch.wait(timeout=8)
        time.sleep(0.05)
        return {"job_id": job_id, "status": "prepared"}

    def _mock_render(job_id, creator_store=None, **_kw):
        try:
            time.sleep(0.03)
            return {"job_id": job_id, "status": "done"}
        finally:
            with state_lock:
                stats["active"] -= 1
                stats["done"] += 1
                if stats["done"] >= 7:
                    all_seven_done.set()

    monkeypatch.setattr(reup_studio, "run_prepare_stage", _mock_prepare)
    monkeypatch.setattr(reup_studio, "run_render_stage", _mock_render)
    monkeypatch.setattr(reup_studio.service, "run_prepare_stage", _mock_prepare)
    monkeypatch.setattr(reup_studio.service, "run_render_stage", _mock_render)

    client = app_ui.app.test_client()
    assert client.post("/api/reup/queue/config", json={"max_workers": 2}).status_code == 200

    keys_a = []
    items_a = []
    for i in range(1, 4):
        vid = f"762148664010870100{i}"
        keys_a.append(f"douyin:{vid}")
        items_a.append({
            "video_id": vid, "creator_id": "c_a", "creator_name": "Ngon Như Mẹ Nấu",
            "video_url": f"https://www.douyin.com/video/{vid}", "content_type": "video",
            "title": f"Mon {i}", "likes": 25000, "duration_seconds": 30, "published_at": "2026-12-15 22:00",
        })
    p_a = _build_douyin_v1_payload(creator_id="c_a", items=items_a)
    p_a["creator"]["creator_name"] = "Ngon Như Mẹ Nấu"
    assert client.post("/api/creator_reup/import_json", json={"json_text": json.dumps(p_a), "file_name": "a.json", "reference_time": "2026-12-15T22:30:00+07:00"}).status_code == 200
    assert client.post("/api/creator_reup/videos/rights", json={"video_keys": keys_a, "rights_status": "approved_for_reup"}).status_code == 200

    keys_b = []
    items_b = []
    for i in range(1, 4):
        vid = f"769151735664514900{i}"
        keys_b.append(f"douyin:{vid}")
        items_b.append({
            "video_id": vid, "creator_id": "c_b", "creator_name": "Săn Ảnh Bờ Biển",
            "video_url": f"https://www.douyin.com/video/{vid}", "content_type": "video",
            "title": f"Bien {i}", "likes": 25000, "duration_seconds": 30, "published_at": "2026-12-15 22:00",
        })
    p_b = _build_douyin_v1_payload(creator_id="c_b", items=items_b)
    p_b["creator"]["creator_name"] = "Săn Ảnh Bờ Biển"
    assert client.post("/api/creator_reup/import_json", json={"json_text": json.dumps(p_b), "file_name": "b.json", "reference_time": "2026-12-15T22:30:00+07:00"}).status_code == 200
    assert client.post("/api/creator_reup/videos/rights", json={"video_keys": keys_b, "rights_status": "approved_for_reup"}).status_code == 200

    direct_job = reup_studio.create_job(
        "https://www.douyin.com/video/7699999999999999999",
        profile_slug="hay_ho_moi_ngay",
        profile_name="Hay Ho Mỗi Ngày",
        work_root=work_root,
    )

    try:
        # Enqueue Page A (3 jobs), immediately enqueue Page B (3 jobs) AND 1 direct Studio job
        ra = client.post("/api/creator_reup/run_selected", json={"video_keys": keys_a, "profile_slug": "ngon_nhu_me_nau"})
        assert ra.status_code == 200, ra.get_json()
        assert first_two_active.wait(timeout=5)
        time.sleep(0.15)  # Give pool ample time if it were broken and starting extra slots

        rb = client.post("/api/creator_reup/run_selected", json={"video_keys": keys_b, "profile_slug": "san_anh_bo_bien"})
        assert rb.status_code == 200, rb.get_json()
        reup_studio.start_job_async(direct_job["job_id"], work_root=work_root)

        time.sleep(0.25)  # Page B & direct job MUST still be waiting while Page A occupies 2/2 slots!
        with state_lock:
            assert stats["active"] == 2, f"Expected strictly 2 active slots, got {stats}"
            assert stats["peak"] == 2, f"Exceeded global max_workers=2: {stats}"
            assert all(slug == "ngon_nhu_me_nau" for _, slug in stats["started_order"][:2])
            assert len(stats["started_order"]) == 2

        release_first_batch.set()
        assert all_seven_done.wait(timeout=15), f"Timed out waiting for all 7 jobs: {stats}"
        assert stats["peak"] == 2, f"Peak exceeded global cap 2: {stats}"
        assert len(stats["started_order"]) == 7

        # Verify dynamic resize 1 -> 3 via single global gate without leaking executors
        reup_studio.set_max_workers(1)
        dyn_lock = threading.Lock()
        dyn = {"active": 0, "peak_1": 0, "done": 0}
        hold_1 = threading.Event()
        one_running = threading.Event()
        all_dyn_done = threading.Event()

        def _dyn_task(idx):
            with dyn_lock:
                dyn["active"] += 1
                if idx == 0:
                    dyn["peak_1"] = max(dyn["peak_1"], dyn["active"])
                one_running.set()
            if idx == 0:
                hold_1.wait(timeout=5)
            time.sleep(0.05)
            with dyn_lock:
                dyn["active"] -= 1
                dyn["done"] += 1
                if dyn["done"] >= 3:
                    all_dyn_done.set()

        ex = reup_studio.service._get_executor()
        for idx in range(3):
            ex.submit(_dyn_task, idx)
        assert one_running.wait(timeout=5)
        time.sleep(0.15)
        with dyn_lock:
            assert dyn["active"] == 1
        hold_1.set()
        reup_studio.set_max_workers(3)
        assert all_dyn_done.wait(timeout=10)
        assert dyn["peak_1"] == 1
    finally:
        release_first_batch.set()
        reup_studio.set_max_workers(2)
        if getattr(app_ui, "_creator_reup_executor", None) is not None:
            app_ui._creator_reup_executor.shutdown(wait=True)
            app_ui._creator_reup_executor = None
