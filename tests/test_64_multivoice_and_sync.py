"""Tests for multi-speaker TTS voice casting and zero-drift audio-visual timing sync."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
for p in (str(ROOT), str(SRC_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)


def test_resolve_segment_voice_and_role_casting():
    import reup_pipeline as rp

    role_map = {
        "narrator": "",
        "male_main": "capcut:BV075_streaming",
        "male_cocky": "capcut:BV560_streaming",
        "cute_child": "capcut:BV421_vivn_streaming",
        "female_main": "capcut:BV074_streaming",
        "female_warm": "capcut:BV562_streaming",
    }

    # Single-voice mode ignores roles unless explicit seg['voice'] is chosen
    assert rp.resolve_segment_voice(
        {"speaker": "Bánh Bao", "voice_role": "male_cocky"},
        default_voice="capcut:BV075_streaming",
        multi_voice_enabled=False,
        voice_role_map=role_map,
    ) == "capcut:BV075_streaming"

    # Explicit per-segment voice always wins
    assert rp.resolve_segment_voice(
        {"speaker": "Bánh Bao", "voice_role": "male_cocky", "voice": "capcut:BV562_streaming"},
        default_voice="capcut:BV075_streaming",
        multi_voice_enabled=False,
        voice_role_map=role_map,
    ) == "capcut:BV562_streaming"

    # Multi-voice maps character speakers & roles cleanly
    assert rp.resolve_segment_voice(
        {"speaker": "Bánh Bao"},
        default_voice="capcut:BV075_streaming",
        multi_voice_enabled=True,
        voice_role_map=role_map,
    ) == "capcut:BV560_streaming"
    assert rp.resolve_segment_voice(
        {"speaker": "Bạo Bạo"},
        default_voice="capcut:BV075_streaming",
        multi_voice_enabled=True,
        voice_role_map=role_map,
    ) == "capcut:BV421_vivn_streaming"
    assert rp.resolve_segment_voice(
        {"speaker": "Mẹ chồng", "voice_role": "female_warm"},
        default_voice="capcut:BV075_streaming",
        multi_voice_enabled=True,
        voice_role_map=role_map,
    ) == "capcut:BV562_streaming"


def test_align_segments_to_speech_onsets_snaps_silence_gap():
    from pydub import AudioSegment
    from pydub.generators import Sine
    import reup_pipeline as rp

    # 500ms silence -> 1000ms speech tone -> 1000ms silence -> 1000ms speech tone
    wav = (
        AudioSegment.silent(duration=500)
        + Sine(440).to_audio_segment(duration=1000).apply_gain(-14)
        + AudioSegment.silent(duration=1000)
        + Sine(520).to_audio_segment(duration=1000).apply_gain(-14)
    )
    segs = [
        {"id": 1, "start_ms": 200, "end_ms": 1400, "vi_text": "Câu một"},
        {"id": 2, "start_ms": 2150, "end_ms": 3400, "vi_text": "Câu hai"},
    ]
    aligned = rp._align_segments_to_speech_onsets(segs, wav, len(wav))
    # Both start_ms values sit in silence (200ms and 2150ms) and should snap forward onto real audio (500ms / 2500ms)
    assert 440 <= aligned[0]["start_ms"] <= 560
    assert 2440 <= aligned[1]["start_ms"] <= 2560


def test_synthesize_reup_tts_multivoice_and_zero_snowball_drift(tmp_path):
    import importlib
    from pydub import AudioSegment
    import reup_pipeline as rp

    tts_mod = importlib.import_module("03_tts")
    seen_calls = []

    def fake_tts(text, output_path, voice="", rate="", **_kw):
        seen_calls.append((text, voice))
        # Produce 2200ms audio per sentence while segments are only 1300ms apart -> tests anti-drift fitting
        AudioSegment.silent(duration=2200).export(output_path, format="mp3")
        return output_path

    segs = [
        {"id": 1, "start_ms": 0, "end_ms": 1100, "vi_text": "Hắc Tử nhìn kìa", "speaker": "Bánh Bao", "voice_role": "male_cocky"},
        {"id": 2, "start_ms": 1300, "end_ms": 2400, "vi_text": "Bình tĩnh nào thiếu gia", "speaker": "Hắc Tử", "voice_role": "male_main"},
        {"id": 3, "start_ms": 2600, "end_ms": 3900, "vi_text": "Tớ thấy cái hộp nè", "speaker": "Bạo Bạo", "voice_role": "cute_child"},
    ]

    with patch.object(tts_mod, "text_to_speech", side_effect=fake_tts), \
         patch.object(rp, "_trim_tts_silence", return_value=False):
        out = rp.synthesize_reup_tts(
            segs,
            str(tmp_path),
            voice="capcut:BV075_streaming",
            auto_fit_speed=True,
            max_fit_speed=1.35,
            translation_mode="pet_drama",
            multi_voice_enabled=True,
            video_duration_ms=4200,
        )

    assert len(out) == 3
    assert [v for _, v in seen_calls] == [
        "capcut:BV560_streaming",
        "capcut:BV075_streaming",
        "capcut:BV421_vivn_streaming",
    ]
    assert out[0]["speaker"] == "Bánh Bao"
    # Anti-drift compression should keep final sentence well below old >6600ms snowball
    assert out[-1]["end_ms"] <= 4600


def test_job_store_preserves_speaker_and_voice_fields(tmp_path):
    from reup_studio import job_store

    job = job_store.create_job(source_url="https://www.douyin.com/video/123456", title="Pet Drama", work_root=tmp_path)
    jid = job["job_id"]
    updated = job_store.update_segments(
        jid,
        segments=[
            {
                "id": 1,
                "start_ms": 0,
                "end_ms": 1500,
                "original_text": "你好",
                "vi_text": "Đại ca tới rồi",
                "speaker": "Bánh Bao",
                "voice_role": "male_cocky",
                "voice": "capcut:BV560_streaming",
            }
        ],
        work_root=tmp_path,
    )
    assert updated["segments"][0]["speaker"] == "Bánh Bao"
    assert updated["segments"][0]["voice_role"] == "male_cocky"
    assert updated["segments"][0]["voice"] == "capcut:BV560_streaming"
