"""Tests for decoupled Reup Studio backend, Dashboard API, and Datta Able Sidebar UI."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(ROOT_DIR), str(SRC_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ["APP_VIDEO_DISABLE_BG_WORKERS"] = "1"
import app_ui
import reup_studio


def test_reup_studio_job_store_crud_and_segments(tmp_path):
    wroot = tmp_path / "reup_work"
    job = reup_studio.create_job(
        "https://www.bilibili.com/video/BV1p7411Y7BC",
        auto_render=False,
        custom_prompt="Review phim nhanh",
        work_root=wroot,
    )
    assert job["platform"] == "Bilibili"
    assert job["status"] == "queued"

    loaded = reup_studio.get_job(job["job_id"], work_root=wroot)
    assert loaded is not None
    assert loaded["source_url"] == "https://www.bilibili.com/video/BV1p7411Y7BC"

    updated = reup_studio.update_segments(
        job["job_id"],
        segments=[{"id": 1, "start_ms": 0, "end_ms": 2100, "original_text": "你好", "vi_text": "Xin chào mọi người"}],
        meme_inserts=[{"meme_file": "bruh.gif", "time_sec": 1.2, "duration_sec": 2.0, "position": "bottom_center"}],
        settings_override={"bgm_volume": 0.25},
        work_root=wroot,
    )
    assert updated["segments"][0]["vi_text"] == "Xin chào mọi người"
    assert updated["meme_inserts"][0]["meme_file"] == "bruh.gif"
    assert updated["settings_snapshot"]["bgm_volume"] == 0.25

    listed = reup_studio.list_jobs(work_root=wroot)
    assert len(listed) == 1
    assert reup_studio.delete_job(job["job_id"], work_root=wroot) is True
    assert reup_studio.get_job(job["job_id"], work_root=wroot) is None


def test_dashboard_and_reup_jobs_flask_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("REUP_STUDIO_WORK_DIR", str(tmp_path / "reup_work"))
    monkeypatch.setattr(reup_studio, "start_job_async", lambda *a, **kw: None)
    monkeypatch.setattr(reup_studio.service, "start_job_async", lambda *a, **kw: None)

    app_ui.app.config["TESTING"] = True
    client = app_ui.app.test_client()

    r_ov = client.get("/api/dashboard/overview")
    assert r_ov.status_code == 200
    assert r_ov.get_json()["success"] is True

    r_create = client.post(
        "/api/reup/jobs",
        json={"urls": ["https://www.douyin.com/video/7644860524542315776"], "auto_render": False},
    )
    assert r_create.status_code == 200
    job_id = r_create.get_json()["jobs"][0]["job_id"]

    r_seg = client.put(
        f"/api/reup/jobs/{job_id}/segments",
        json={"segments": [{"id": 1, "start_ms": 0, "end_ms": 1800, "original_text": "A", "vi_text": "Câu đã sửa"}]},
    )
    assert r_seg.status_code == 200
    assert r_seg.get_json()["job"]["segments"][0]["vi_text"] == "Câu đã sửa"

    r_list = client.get("/api/reup/jobs")
    assert r_list.status_code == 200
    assert any(j["job_id"] == job_id for j in r_list.get_json()["jobs"])

    r_del = client.delete(f"/api/reup/jobs/{job_id}")
    assert r_del.status_code == 200
    assert r_del.get_json()["success"] is True


def test_datta_able_sidebar_and_stream_separation_in_html():
    app_ui.app.config["TESTING"] = True
    html = app_ui.app.test_client().get("/").get_data(as_text=True)

    assert "/static/css/dashboard_theme.css" in html
    assert "Luồng 1 · Threads Studio" in html
    assert "Luồng 2 · Reup Studio" in html
    assert "reup_editor" in html
    assert "reup_settings" in html
    assert "toggleUiTheme()" in html
    assert "Chờ biên tập" not in html
    assert "createReupEditorJob()" not in html
