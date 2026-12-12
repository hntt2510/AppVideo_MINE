import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch


def _ensure_paths():
    root = Path(__file__).resolve().parents[1]
    for p in (str(root), str(root / "src")):
        if p not in sys.path:
            sys.path.insert(0, p)
    return root


def _reset_gemini_state(rp):
    with rp._GEMINI_STATE_LOCK:
        rp._GEMINI_COOLDOWN.clear()
        rp._GEMINI_DEAD_KEYS.clear()
        rp._GEMINI_MODEL_FAILS.clear()
        rp._GEMINI_MODEL_COOLDOWN.clear()
        rp._GEMINI_RETIRED_MODELS.clear()
        rp._GEMINI_RR_CURSOR = 0


def test_get_gemini_keys_does_not_prepend_env_ahead_of_db_keys(monkeypatch):
    _ensure_paths()
    import db_store
    import reup_pipeline as rp

    monkeypatch.setenv("GEMINI_API_KEY", "AIza_ENV_EXHAUSTED_KEY")
    with patch.object(db_store, "get_active_gemini_keys", return_value=["AIza_DB_HEALTHY_0", "AIza_DB_HEALTHY_1"]):
        keys = rp._get_gemini_keys()

    assert keys == ["AIza_DB_HEALTHY_0", "AIza_DB_HEALTHY_1", "AIza_ENV_EXHAUSTED_KEY"]


def test_gemini_full_pool_rotation_cools_429_and_retires_404():
    _ensure_paths()
    import db_store
    import reup_pipeline as rp

    _reset_gemini_state(rp)
    all_keys = [f"key_{i}" for i in range(12)]
    calls = []

    class _FakeModels:
        def __init__(self, api_key):
            self.api_key = api_key

        def generate_content(self, *, model, contents, config=None):
            calls.append((self.api_key, model))
            if model == "gemini-2.5-flash":
                raise RuntimeError("404 NOT_FOUND: This model models/gemini-2.5-flash is no longer available")
            idx = int(self.api_key.split("_")[1])
            if idx < 5:
                raise RuntimeError(
                    "429 RESOURCE_EXHAUSTED. Generate content requests per day limit exceeded on Free Tier. retryDelay: '78246s'"
                )
            resp = MagicMock()
            resp.text = json.dumps({"video_title": "TITLE OK", "video_caption": "Cap", "hashtags": "#ok"})
            return resp

    class _FakeClient:
        def __init__(self, api_key):
            self.models = _FakeModels(api_key)

    err_reports = []
    ok_reports = []

    with patch.object(rp, "_get_gemini_keys", return_value=all_keys), \
         patch.object(db_store, "report_key_error", side_effect=lambda k, msg="": err_reports.append(k)), \
         patch.object(db_store, "report_key_success", side_effect=lambda k: ok_reports.append(k)), \
         patch("google.genai.Client", side_effect=lambda api_key: _FakeClient(api_key)):
        # Pass 1: keys 0..4 hit 429 daily limit, key_5 succeeds immediately without stopping at keys[:5]
        res1 = rp.regenerate_reup_metadata(
            segments=[{"vi_text": "Noi dung test"}],
            translation_mode="funny",
            original_title="Clip",
        )
        assert res1["video_title"] == "TITLE OK"
        assert "key_5" in ok_reports
        for i in range(5):
            assert f"key_{i}" in err_reports
            assert rp.is_gemini_pair_cooled(f"key_{i}", "gemini-3.5-flash-lite") is True

        # Test 404 retires model globally
        rp.mark_gemini_pair_error("key_5", "gemini-2.5-flash", RuntimeError("404 NOT_FOUND"))
        assert "gemini-2.5-flash" in rp._GEMINI_RETIRED_MODELS

        # Pass 2: cooled keys 0..4 and retired gemini-2.5-flash are skipped completely
        calls.clear()
        cands = rp.iter_gemini_candidates(all_keys, ["gemini-2.5-flash", "gemini-3.5-flash-lite"])
        assert all(m != "gemini-2.5-flash" for _, m in cands)
        assert all((k, m) not in {("key_0", "gemini-3.5-flash-lite"), ("key_4", "gemini-3.5-flash-lite")} for k, m in cands)

        res2 = rp.regenerate_reup_metadata(
            segments=[{"vi_text": "Noi dung test 2"}],
            translation_mode="funny",
            original_title="Clip 2",
        )
        assert res2["video_title"] == "TITLE OK"
        called_keys_pass2 = {k for k, _ in calls}
        assert not (called_keys_pass2 & {f"key_{i}" for i in range(5)})


def test_no_hard_key_slice_caps_in_pipeline_or_subtitle_detector():
    root = _ensure_paths()
    rp_text = (root / "src" / "reup_pipeline.py").read_text(encoding="utf-8")
    sd_text = (root / "src" / "reup_studio" / "subtitle_detector.py").read_text(encoding="utf-8")

    assert "keys[:5]" not in rp_text
    assert "keys[:3]" not in rp_text
    assert "keys[:2]" not in rp_text
    assert "keys[:2]" not in sd_text
    assert "iter_gemini_candidates" in rp_text
    assert "iter_gemini_candidates" in sd_text


def test_gemini_403_blacklists_key_globally_and_504_demotes_congested_model():
    _ensure_paths()
    import db_store
    import reup_pipeline as rp

    _reset_gemini_state(rp)
    keys = ["key_dead_403", "key_good_1", "key_good_2"]
    models = ["gemini-3.5-flash", "gemini-3.5-flash-lite"]

    with patch.object(db_store, "report_key_error"):
        # 403 invalid / unpaid key should blacklist key_dead_403 across ALL models
        rp.mark_gemini_pair_error("key_dead_403", "gemini-3.5-flash", RuntimeError("403 PERMISSION_DENIED: free tier not available"))
        assert rp.is_gemini_pair_cooled("key_dead_403", "gemini-3.5-flash-lite") is True

        # 2 consecutive 504 DEADLINE_EXCEEDED errors on gemini-3.5-flash should demote entire model
        rp.mark_gemini_pair_error("key_good_1", "gemini-3.5-flash", RuntimeError("504 DEADLINE_EXCEEDED"))
        rp.mark_gemini_pair_error("key_good_2", "gemini-3.5-flash", RuntimeError("504 DEADLINE_EXCEEDED"))
        assert rp.is_gemini_pair_cooled("key_good_1", "gemini-3.5-flash") is True

    cands = rp.iter_gemini_candidates(keys, models)
    assert all(k != "key_dead_403" for k, _ in cands)
    assert all(m == "gemini-3.5-flash-lite" for _, m in cands)

    # _make_gemini_client forwards http_options timeout cleanly
    seen_opts = {}
    class _TimeoutClient:
        def __init__(self, *, api_key=None, http_options=None):
            seen_opts["api_key"] = api_key
            seen_opts["http_options"] = http_options
    with patch("google.genai.Client", _TimeoutClient):
        rp._make_gemini_client("k_test", timeout_ms=45000)
    assert seen_opts == {"api_key": "k_test", "http_options": {"timeout": 45000}}


def test_stream_download_file_aborts_slow_cdn_when_next_candidate_exists(tmp_path, monkeypatch):
    _ensure_paths()
    from creator_reup import playwright_media_downloader as pmd
    import requests

    tick = {"t": 0.0}

    def fake_monotonic():
        tick["t"] += 15.0
        return tick["t"]

    monkeypatch.setattr(pmd.time, "monotonic", fake_monotonic)

    class _FakeResp:
        def __init__(self, body: bytes):
            self._body = body
            self.headers = {"Content-Length": "10000000"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size=65536):
            for _ in range(3):
                yield self._body

    progress_events = []
    dest = tmp_path / "source.mp4"
    import pytest

    with pytest.raises(RuntimeError, match="CDN stream quá chậm"):
        pmd._stream_download_file(
            ["https://slow-cdn.example/video.mp4"],
            dest,
            headers={},
            jar=requests.cookies.RequestsCookieJar(),
            http_get=lambda *a, **kw: _FakeResp(b"x" * 10000),
            progress_cb=lambda d, tot, spd: progress_events.append((d, tot, spd)),
            allow_slow_abort=True,
            min_speed_bps=50 * 1024,
        )
    assert progress_events  # ensured live progress callback fired before abort


def test_detect_best_encoder_probes_256x256_and_nvenc_uses_cuda_decode(monkeypatch):
    _ensure_paths()
    import subprocess
    import reup_pipeline as rp

    seen_cmds = []

    def fake_run(cmd, *a, **kw):
        seen_cmds.append(list(cmd))
        if "-encoders" in cmd:
            return MagicMock(stdout=" V..... h264_nvenc\n V..... libx264\n", returncode=0)
        return MagicMock(stdout="", returncode=0)

    monkeypatch.setattr(rp, "_CACHED_ENCODER", None)
    monkeypatch.setattr(subprocess, "run", fake_run)
    enc = rp.detect_best_encoder("ffmpeg")
    assert enc == "h264_nvenc"
    probe_cmds = [c for c in seen_cmds if "lavfi" in c]
    assert probe_cmds and any("s=256x256" in tok for tok in probe_cmds[0])
    assert not any("s=16x16" in tok for tok in probe_cmds[0])

    rp_text = (Path(__file__).resolve().parents[1] / "src" / "reup_pipeline.py").read_text(encoding="utf-8")
    assert '"-hwaccel", "cuda"' in rp_text
    assert '_run_ffmpeg_encode("libx264", False)' in rp_text


def test_audio_rotation_skips_quarantined_model_mid_loop_and_sticks_to_healthy_model(tmp_path):
    _ensure_paths()
    import subprocess
    from pydub import AudioSegment
    from pydub.generators import Sine
    import reup_pipeline as rp

    _reset_gemini_state(rp)
    src_mp4 = tmp_path / "source.mp4"
    src_mp4.write_bytes(b"fake")
    wav_95s = Sine(440).to_audio_segment(duration=95000).apply_gain(-18)

    def fake_subproc_run(cmd, *a, **kw):
        out_p = Path(cmd[-1])
        out_p.parent.mkdir(parents=True, exist_ok=True)
        if out_p.suffix == ".wav":
            wav_95s.export(str(out_p), format="wav")
        elif out_p.suffix == ".mp3":
            AudioSegment.silent(duration=1000).export(str(out_p), format="mp3")
        return MagicMock(returncode=0, stdout="", stderr="")

    calls = []
    timeouts = []

    class _FakeModels:
        def __init__(self, api_key):
            self.api_key = api_key

        def generate_content(self, *, model, contents, config=None):
            calls.append((self.api_key, model, config))
            # Simulate primary fast model stalling across first 2 keys (504 + timeout)
            if model == "gemini-3-flash-preview":
                raise RuntimeError("504 DEADLINE_EXCEEDED: Deadline expired")
            # Next fallback succeeds cleanly
            return MagicMock(text=json.dumps({
                "video_title": "TITLE",
                "video_caption": "CAP",
                "hashtags": "#reup",
                "segments": [{"id": 1, "start_ms": 0, "end_ms": 2000, "original_text": "orig", "vi_text": "Xin chao"}],
            }))

    class _FakeClient:
        def __init__(self, *, api_key=None, http_options=None):
            timeouts.append((http_options or {}).get("timeout"))
            self.models = _FakeModels(api_key)

    keys = ["k_0", "k_1", "k_2", "k_3", "k_4"]
    with patch.object(rp, "_get_gemini_keys", return_value=keys), \
         patch.object(subprocess, "run", side_effect=fake_subproc_run), \
         patch("google.genai.Client", _FakeClient):
        res = rp.extract_and_translate_segments(str(src_mp4), str(tmp_path), duration_sec=95.0)

    assert len(res["segments"]) == 3
    # gemini-3-flash-preview should be quarantined after 2 failures (NEVER tried on all 5 keys!)
    primary_calls = [(k, m) for k, m, _ in calls if m == "gemini-3-flash-preview"]
    assert len(primary_calls) == 2
    # Chunk 1 sent thinking_level='MINIMAL' to gemini-3-flash-preview, and fallback audio got 90000ms timeout
    assert any((cfg or {}).get("thinking_config") == {"thinking_level": "MINIMAL"} for _, m, cfg in calls if m == "gemini-3-flash-preview")
    assert 35000 in timeouts
    assert 90000 in timeouts
    # Chunk 2 and Chunk 3 stuck to the healthy fallback model directly (total fallback calls == 3 for 3 chunks)
    fallback_calls = [(k, m) for k, m, _ in calls if m == "gemini-3.5-flash-lite"]
    assert len(fallback_calls) == 3


def test_whisper_plus_gemini_text_fallback_when_all_gemini_audio_times_out(tmp_path):
    _ensure_paths()
    import subprocess
    from pydub import AudioSegment
    import reup_pipeline as rp

    _reset_gemini_state(rp)
    src_mp4 = tmp_path / "source.mp4"
    src_mp4.write_bytes(b"fake")

    def fake_subproc_run(cmd, *a, **kw):
        out_p = Path(cmd[-1])
        out_p.parent.mkdir(parents=True, exist_ok=True)
        if out_p.suffix == ".wav":
            AudioSegment.silent(duration=8000).export(str(out_p), format="wav")
        elif out_p.suffix == ".mp3":
            AudioSegment.silent(duration=8000).export(str(out_p), format="mp3")
        return MagicMock(returncode=0, stdout="", stderr="")

    class _FakeSeg:
        def __init__(self, start, end, text):
            self.start = start
            self.end = end
            self.text = text

    class _FakeWhisperModel:
        def __init__(self, *a, **kw):
            pass

        def transcribe(self, path, **kw):
            return [_FakeSeg(0.2, 2.4, "你好世界")], None

    class _FakeModels:
        def generate_content(self, *, model, contents, config=None):
            # Reject audio multimodal payloads with 504, allow text-only Whisper translation
            has_audio = any(not isinstance(p, str) for p in (contents or []))
            if has_audio:
                raise RuntimeError("504 DEADLINE_EXCEEDED: audio stalled")
            return MagicMock(text=json.dumps({
                "video_title": "WHISPER RECOVERED",
                "video_caption": "Cap",
                "hashtags": "#ok",
                "segments": [{"id": 1, "start_ms": 200, "end_ms": 2400, "original_text": "你好世界", "vi_text": "Xin chào thế giới"}],
            }))

    class _FakeClient:
        def __init__(self, *, api_key=None, http_options=None):
            self.models = _FakeModels()

    fake_fw = MagicMock()
    fake_fw.WhisperModel = _FakeWhisperModel

    with patch.object(rp, "_get_gemini_keys", return_value=["k_0", "k_1"]), \
         patch.object(subprocess, "run", side_effect=fake_subproc_run), \
         patch("time.sleep"), \
         patch.dict(sys.modules, {"faster_whisper": fake_fw}), \
         patch("google.genai.Client", _FakeClient):
        res = rp.extract_and_translate_segments(str(src_mp4), str(tmp_path), duration_sec=8.0)

    assert res["video_title"] == "WHISPER RECOVERED"
    assert len(res["segments"]) == 1
    assert res["segments"][0]["vi_text"] == "Xin chào thế giới"
