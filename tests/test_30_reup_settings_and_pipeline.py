"""Tests for independent Reup Settings, auto-fit TTS, subtitle cover modes, meme inserts, and Flask endpoints."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(SRC_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import app_ui
import reup_pipeline
import reup_settings


def test_reup_settings_isolated_persistence_and_bounds(tmp_path):
    cfg_path = tmp_path / "reup_settings.json"
    defaults = reup_settings.load_reup_settings(cfg_path)
    assert defaults["voice"] == "capcut:BV075_streaming"
    assert defaults["subtitle_cover_mode"] == "feathered_blur"

    saved = reup_settings.save_reup_settings(
        {
            "voice": "vieneu:hoat_ngon",
            "bgm_volume": 0.45,
            "zoom_percent": 150,  # clamped to 125
            "enable_meme_inserts": True,
            "meme_mode": "manual",
            "manual_memes": [{"time_sec": 2.5, "meme_file": "bruh.gif", "duration_sec": 2.0}],
        },
        cfg_path,
    )
    assert saved["voice"] == "vieneu:hoat_ngon"
    assert saved["bgm_volume"] == 0.45
    assert saved["zoom_percent"] == 125
    assert saved["enable_meme_inserts"] is True
    assert len(saved["manual_memes"]) == 1

    reloaded = reup_settings.load_reup_settings(cfg_path)
    assert reloaded == saved


def test_resolve_reup_memes_auto_and_manual():
    segs = [{"start_ms": 0, "end_ms": 22000}]
    auto_memes = reup_pipeline.resolve_reup_memes(
        {"enable_meme_inserts": True, "meme_mode": "auto", "meme_position": "bottom_center"},
        segs,
        22.0,
    )
    assert len(auto_memes) == 3
    assert all(m["has_audio"] and m["audio_path"] for m in auto_memes)

    manual_memes = reup_pipeline.resolve_reup_memes(
        {
            "enable_meme_inserts": True,
            "meme_mode": "manual",
            "meme_position": "top_right",
            "manual_memes": [{"time_sec": 4.0, "meme_file": "bruh.gif", "duration_sec": 2.0}],
        },
        segs,
        22.0,
    )
    assert len(manual_memes) == 1
    assert "bruh" in manual_memes[0]["id"]
    assert manual_memes[0]["position"] == "top_right"


def test_write_reup_ass_subtitles_custom_style_and_toggle(tmp_path):
    ass_path = tmp_path / "custom.ass"
    segs = [{"start_ms": 0, "end_ms": 2000, "vi_text": "Xin chao cac ban"}]
    reup_pipeline.write_reup_ass_subtitles(
        segs,
        str(ass_path),
        subtitles_enabled=True,
        subtitle_y_percent=0.80,
        subtitle_font_size=64,
        subtitle_color="#FFCC00",
        play_res_y=1350,
    )
    body = ass_path.read_text(encoding="utf-8")
    assert "PlayResY: 1350" in body
    assert "Style: Sub,Arial,64,&H0000CCFF" in body
    assert "Dialogue: 0," in body

    ass_disabled = tmp_path / "disabled.ass"
    reup_pipeline.write_reup_ass_subtitles(segs, str(ass_disabled), subtitles_enabled=False)
    assert "Dialogue: 0," not in ass_disabled.read_text(encoding="utf-8")


def test_flask_reup_settings_and_memes_endpoints(tmp_path, monkeypatch):
    cfg_path = tmp_path / "flask_reup_settings.json"
    monkeypatch.setenv("REUP_SETTINGS_PATH", str(cfg_path))

    client = app_ui.app.test_client()
    r_get = client.get("/api/reup/settings")
    assert r_get.status_code == 200
    assert r_get.get_json()["settings"]["voice"] == "capcut:BV075_streaming"

    r_post = client.post("/api/reup/settings", json={"bgm_volume": 0.25, "subtitle_cover_mode": "solid_box"})
    assert r_post.status_code == 200
    assert r_post.get_json()["settings"]["subtitle_cover_mode"] == "solid_box"
    assert json.loads(cfg_path.read_text(encoding="utf-8"))["bgm_volume"] == 0.25

    r_memes = client.get("/api/reup/memes")
    assert r_memes.status_code == 200
    memes = r_memes.get_json()["memes"]
    assert len(memes) >= 10
    assert any(m["has_audio"] for m in memes)
