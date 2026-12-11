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
