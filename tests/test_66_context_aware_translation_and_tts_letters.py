import importlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import reup_pipeline  # noqa: E402
import reup_translation_profiles  # noqa: E402
import reup_tts_localizer  # noqa: E402

tts_mod = importlib.import_module("03_tts")


def test_prepare_text_for_tts_engine_converts_letters_only_in_context():
    # Subtitles text must remain clean with real letters A, D, W, E, C, S
    raw_cases = [
        "Chọn A, D, A. Thầy đâu rồi?",
        "Tiếp tục A, W, E. Câu này chắc chắn A.",
        "Mẹ bảo chọn A thì mình tin mẹ thôi.",
        "Thầy không có đây. Chốt D, E.",
        "Vẫn là trăng sáng à? B, D, W, E.",
        "Chốt C nhé!",
        "S, S luôn.",
        "Cúi đầu nhìn điện thoại! W nhé, xem đề tiếp nào.",
        "Bấm phím R để né, nhấn K hoặc T.",
    ]
    for raw in raw_cases:
        sub_txt = reup_tts_localizer.localize_text_for_reup_tts(raw, translation_mode="gaming_comedy")
        assert sub_txt == raw

    spoken_1 = reup_tts_localizer.prepare_text_for_tts_engine(
        "Chọn A, D, A. Thầy đâu rồi?", voice="capcut:BV075_streaming"
    )
    assert spoken_1 == "Chọn ah, dê, ah. Thầy đâu rồi?"

    spoken_2 = reup_tts_localizer.prepare_text_for_tts_engine(
        "Tiếp tục A, W, E. Câu này chắc chắn A.", voice="capcut:BV075_streaming"
    )
    assert spoken_2 == "Tiếp tục ah, vê đúp, ê. Câu này chắc chắn ah."

    spoken_3 = reup_tts_localizer.prepare_text_for_tts_engine(
        "Mẹ bảo chọn A thì mình tin mẹ thôi.", voice="capcut:BV075_streaming"
    )
    assert spoken_3 == "Mẹ bảo chọn ah thì mình tin mẹ thôi."

    spoken_4 = reup_tts_localizer.prepare_text_for_tts_engine(
        "Chốt D, E. Chốt C nhé! S, S luôn.", voice="capcut:BV075_streaming"
    )
    assert spoken_4 == "Chốt dê, ê. Chốt xê nhé! ét, ét luôn."

    spoken_5 = reup_tts_localizer.prepare_text_for_tts_engine(
        "W nhé, B, D, W, E.", voice="capcut:BV075_streaming"
    )
    assert spoken_5 == "vê đúp nhé, bê, dê, vê đúp, ê."

    spoken_6 = reup_tts_localizer.prepare_text_for_tts_engine(
        "Bấm phím R để né, nhấn K hoặc T.", voice="capcut:BV075_streaming"
    )
    assert spoken_6 == "Bấm phím rờ để né, nhấn ca hoặc tê."


def test_prepare_text_for_tts_engine_preserves_normal_vietnamese_sentences():
    normals = [
        "Anh ơi giúp em với!",
        "À không phải thầy đâu, bình tĩnh đi.",
        "Ở nhà ôn bài thôi anh em ơi.",
        "Thua pha này còn đúng cái nịt luôn á.",
    ]
    for txt in normals:
        assert reup_tts_localizer.prepare_text_for_tts_engine(txt, voice="capcut:BV075_streaming") == txt


def test_clean_for_tts_protects_uppercase_letters_and_single_char_teencode_flag():
    assert tts_mod.clean_for_tts("Bấm phím R và K, chọn M hoặc T") == "Bấm phím R và K, chọn M hoặc T"
    assert tts_mod.clean_for_tts("Hạng Z, nhóm K, phím t và r") == "Hạng Z, nhóm K, phím t và r"
    # Lowercase Threads slang still expands when enabled
    assert tts_mod.clean_for_tts("k đc đâu, t biết r") == "không được đâu, tao biết rồi"
    # Reup passes expand_single_char_teencode=False so single lowercase letters aren't twisted
    assert tts_mod.clean_for_tts("Chọn a hoặc k đều sai", expand_single_char_teencode=False) == "Chọn a hoặc k đều sai"


def test_translation_prompt_block_separates_opening_middle_closing():
    opening_p = reup_translation_profiles.build_prompt_block("gaming_comedy", chunk_position="opening")
    middle_p = reup_translation_profiles.build_prompt_block("gaming_comedy", chunk_position="middle")
    closing_p = reup_translation_profiles.build_prompt_block("gaming_comedy", chunk_position="closing")

    assert "MẪU HOOK 3 GIÂY ĐẦU" in opening_p
    assert "MẪU HOOK 3 GIÂY ĐẦU" not in middle_p
    assert "MẪU HOOK 3 GIÂY ĐẦU" not in closing_p
    assert "TUYỆT ĐỐI CẤM tạo hook mở đầu" in middle_p
    assert "QUY TẮC DỊCH THEO NGỮ CẢNH & CHỐNG BỊA" in middle_p
    assert "suy diễn A thành 'anh'" in middle_p


def test_strip_mid_video_hallucinations_keeps_genuine_and_drops_boilerplate():
    segs = [
        {
            "id": 18,
            "start_ms": 43269,
            "end_ms": 45352,
            "original_text": "等一下，老师呢",
            "vi_text": "Mới vào game đã bị đồng đội bán đứng rồi!",
        },
        {
            "id": 28,
            "start_ms": 83655,
            "end_ms": 86446,
            "original_text": "快按快按",
            "vi_text": "Bấm lẹ không thầy tóm! Nhớ follow để xem tập sau nha anh em.",
        },
        {
            "id": 29,
            "start_ms": 86546,
            "end_ms": 90379,
            "original_text": "作者应该就是杜甫吧",
            "vi_text": "Đoạn cuối mới là đỉnh của chóp! Tác giả là Đỗ Phủ đúng không ta?",
        },
    ]

    mid_clean = reup_pipeline._strip_mid_video_hallucinations(segs, is_opening=False, is_closing=False)
    assert len(mid_clean) == 2
    assert mid_clean[0]["id"] == 28
    assert mid_clean[0]["vi_text"] == "Bấm lẹ không thầy tóm!"
    assert mid_clean[1]["id"] == 29
    assert mid_clean[1]["vi_text"] == "Tác giả là Đỗ Phủ đúng không ta?"

    # Genuine mention in original_text (e.g. "关注" + "下集") must NOT be stripped
    genuine = [
        {
            "id": 50,
            "start_ms": 170000,
            "end_ms": 173000,
            "original_text": "记得关注看下集哦",
            "vi_text": "Nhớ follow để xem tập sau nha anh em.",
        }
    ]
    kept = reup_pipeline._strip_mid_video_hallucinations(genuine, is_opening=False, is_closing=True)
    assert len(kept) == 1
    assert "follow" in kept[0]["vi_text"].lower()


def test_reup_queue_filters_synced_in_app_ui_and_web_index():
    required_tokens = [
        "reupJobProfileFilter",
        "reupJobDateFilter",
        "reupJobCustomDate",
        "reupJobDriveFilter",
        "reupJobSearch",
        "reupJobAvailableProfiles",
        "hasActiveReupJobFilters",
        "resetReupJobFilters",
        "formatReupJobDate",
    ]
    app_txt = (ROOT / "app_ui.py").read_text(encoding="utf-8")
    web_txt = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    for tok in required_tokens:
        assert tok in app_txt, f"Missing {tok} in app_ui.py"
        assert tok in web_txt, f"Missing {tok} in web/index.html"


def test_autopub_proxy_and_insights_normalize_relative_reel_urls():
    import json
    import autopub_proxy

    payload = json.dumps({
        "topPosts": [
            {"platform": "FACEBOOK", "externalPostId": "1625912439576963", "externalPostUrl": "/reel/1625912439576963/"},
            {"platform": "THREADS", "externalPostId": "123", "externalPostUrl": "https://www.threads.com/@u/post/abc"},
        ]
    }).encode("utf-8")
    out = autopub_proxy._normalize_autopub_response_urls(payload)
    assert out is not None
    parsed = json.loads(out.decode("utf-8"))
    assert parsed["topPosts"][0]["externalPostUrl"] == "https://www.facebook.com/reel/1625912439576963/"
    assert parsed["topPosts"][1]["externalPostUrl"] == "https://www.threads.com/@u/post/abc"

    mixin_txt = (ROOT / "web" / "insights_mixin.js").read_text(encoding="utf-8")
    assert "normalizeInsightPostUrl" in mixin_txt
    assert "https://www.facebook.com" in mixin_txt
