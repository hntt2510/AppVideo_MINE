"""Tests for Reup Studio in-place retry (zero duplicate jobs), smart /render fallback,
and bulk retry / bulk delete queue operations (backend + API + Vue UI contract).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(SRC_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import app_ui
import reup_settings
import reup_studio


def _isolate_reup_env(monkeypatch, tmp_path: Path):
    work_root = tmp_path / "reup_jobs"
    work_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(reup_studio.job_store, "DEFAULT_REUP_WORK_DIR", work_root)
    monkeypatch.setattr(reup_settings, "DEFAULT_REUP_SETTINGS_PATH", tmp_path / "reup_settings.json")
    monkeypatch.setattr(reup_settings, "DEFAULT_PROFILE_SETTINGS_PATH", tmp_path / "reup_profile_settings.json")
    return work_root


def test_inplace_retry_prepare_failed_reuses_exact_job_id(tmp_path, monkeypatch):
    _isolate_reup_env(monkeypatch, tmp_path)
    calls = {"prepare": [], "render": []}
    monkeypatch.setattr(
        reup_studio,
        "start_job_async",
        lambda jid, **kw: calls["prepare"].append((jid, kw)),
    )
    monkeypatch.setattr(
        reup_studio.service,
        "start_job_async",
        lambda jid, **kw: calls["prepare"].append((jid, kw)),
    )
    monkeypatch.setattr(
        reup_studio.service,
        "start_render_async",
        lambda jid, **kw: calls["render"].append((jid, kw)),
    )

    job = reup_studio.create_job(
        "https://www.douyin.com/video/7400000000000000001",
        auto_render=True,
        profile_slug="hay_ho_moi_ngay",
        profile_name="Hay Ho Mỗi Ngày",
        title="Mẹo giặt đồ",
    )
    jid = job["job_id"]
    reup_studio.update_job(
        jid,
        {
            "status": "failed",
            "step": "prepare_failed",
            "progress": 20,
            "error": "blocked_authorized_source: yt-dlp bị chặn",
            "message": "Lỗi chuẩn bị: blocked_authorized_source",
        },
    )

    reup_settings.save_profile_reup_settings("hay_ho_moi_ngay", {"rate": "+25%"})

    client = app_ui.app.test_client()
    resp = client.post(f"/api/reup/jobs/{jid}/retry", json={"custom_cookies": "sessionid=abc"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert data["job_id"] == jid
    assert data["mode"] == "prepare_and_render"

    all_jobs = reup_studio.list_jobs(limit=50)
    assert len(all_jobs) == 1, f"Expected 1 job (no duplicate), got {len(all_jobs)}"
    updated = reup_studio.get_job(jid)
    assert updated["status"] == "queued"
    assert updated["error"] == ""
    assert updated["has_custom_cookies"] is True
    assert updated["settings_snapshot"]["rate"] == "+25%"
    assert any(c[0] == jid for c in calls["prepare"])
    assert not calls["render"]


def test_inplace_retry_with_ready_source_rerenders_from_tts(tmp_path, monkeypatch):
    _isolate_reup_env(monkeypatch, tmp_path)
    calls = {"prepare": [], "render": []}
    monkeypatch.setattr(
        reup_studio.service,
        "start_job_async",
        lambda jid, **kw: calls["prepare"].append((jid, kw)),
    )
    monkeypatch.setattr(
        reup_studio.service,
        "start_render_async",
        lambda jid, **kw: calls["render"].append((jid, kw)),
    )

    job = reup_studio.create_job("https://www.douyin.com/video/7400000000000000002", auto_render=True)
    jid = job["job_id"]
    src_mp4 = Path(job["work_dir"]) / "source.mp4"
    src_mp4.write_bytes(b"fake-mp4-data")
    reup_studio.update_job(
        jid,
        {
            "status": "failed",
            "step": "render_failed",
            "error": "ffmpeg crash",
            "source_video": str(src_mp4),
            "segments": [{"start_ms": 0, "end_ms": 1500, "vi": "Xin chào mọi người"}],
        },
    )

    client = app_ui.app.test_client()
    resp = client.post(f"/api/reup/jobs/{jid}/retry", json={})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert data["job_id"] == jid
    assert data["mode"] == "render"
    assert len(reup_studio.list_jobs(limit=50)) == 1
    assert len(calls["render"]) == 1
    assert calls["render"][0][0] == jid
    assert not calls["prepare"]


def test_retry_rejects_active_job_without_clobbering(tmp_path, monkeypatch):
    _isolate_reup_env(monkeypatch, tmp_path)
    job = reup_studio.create_job("https://www.douyin.com/video/7400000000000000003")
    jid = job["job_id"]
    reup_studio.update_job(jid, {"status": "rendering", "progress": 70})

    client = app_ui.app.test_client()
    resp = client.post(f"/api/reup/jobs/{jid}/retry", json={})
    assert resp.status_code == 409
    data = resp.get_json()
    assert data["success"] is False
    assert data["skipped"] is True
    assert len(reup_studio.list_jobs(limit=50)) == 1


def test_render_route_falls_back_to_inplace_retry_when_source_missing(tmp_path, monkeypatch):
    _isolate_reup_env(monkeypatch, tmp_path)
    calls = {"prepare": [], "render": []}
    monkeypatch.setattr(
        reup_studio.service,
        "start_job_async",
        lambda jid, **kw: calls["prepare"].append((jid, kw)),
    )
    monkeypatch.setattr(
        reup_studio.service,
        "start_render_async",
        lambda jid, **kw: calls["render"].append((jid, kw)),
    )

    job = reup_studio.create_job("https://www.douyin.com/video/7400000000000000004")
    jid = job["job_id"]
    reup_studio.update_job(jid, {"status": "failed", "step": "prepare_failed", "error": "blocked"})

    client = app_ui.app.test_client()
    resp = client.post(f"/api/reup/jobs/{jid}/render", json={"custom_cookies": "cookie=1"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert data["job_id"] == jid
    assert data["mode"] == "prepare_and_render"
    assert len(reup_studio.list_jobs(limit=50)) == 1
    assert len(calls["prepare"]) == 1 and calls["prepare"][0][0] == jid
    assert not calls["render"]


def test_bulk_retry_and_bulk_delete_api(tmp_path, monkeypatch):
    _isolate_reup_env(monkeypatch, tmp_path)
    calls = {"prepare": [], "render": []}
    monkeypatch.setattr(
        reup_studio.service,
        "start_job_async",
        lambda jid, **kw: calls["prepare"].append((jid, kw)),
    )
    monkeypatch.setattr(
        reup_studio.service,
        "start_render_async",
        lambda jid, **kw: calls["render"].append((jid, kw)),
    )

    j1 = reup_studio.create_job("https://www.douyin.com/video/7400000000000000011")
    j2 = reup_studio.create_job("https://www.douyin.com/video/7400000000000000012")
    j3 = reup_studio.create_job("https://www.douyin.com/video/7400000000000000013")
    j4 = reup_studio.create_job("https://www.douyin.com/video/7400000000000000014")
    for jid in (j1["job_id"], j2["job_id"], j3["job_id"]):
        reup_studio.update_job(jid, {"status": "failed", "error": "blocked"})
    reup_studio.update_job(j4["job_id"], {"status": "preparing"})

    client = app_ui.app.test_client()
    r_retry = client.post(
        "/api/reup/jobs/bulk_retry",
        json={"job_ids": [j1["job_id"], j2["job_id"], j3["job_id"], j4["job_id"]]},
    )
    assert r_retry.status_code == 200
    d_retry = r_retry.get_json()
    assert d_retry["success"] is True
    assert d_retry["retried_count"] == 3
    assert d_retry["skipped_count"] == 1
    assert d_retry["skipped_ids"] == [j4["job_id"]]
    # Total count must still be 4 — ZERO duplicate jobs created!
    assert len(reup_studio.list_jobs(limit=50)) == 4

    r_del = client.post(
        "/api/reup/jobs/bulk_delete",
        json={"job_ids": [j1["job_id"], j2["job_id"], j3["job_id"]]},
    )
    assert r_del.status_code == 200
    d_del = r_del.get_json()
    assert d_del["success"] is True
    assert d_del["deleted_count"] == 3
    remaining = reup_studio.list_jobs(limit=50)
    assert [j["job_id"] for j in remaining] == [j4["job_id"]]


def test_app_ui_contains_inplace_retry_and_bulk_queue_controls():
    src = Path(app_ui.__file__).read_text(encoding="utf-8")
    for token in (
        "selectedReupJobIds",
        "toggleSelectAllFilteredReupJobs",
        "bulkRetryReupJobs",
        "bulkDeleteReupJobs",
        "/api/reup/jobs/bulk_retry",
        "/api/reup/jobs/bulk_delete",
        "/retry'",
    ):
        assert token in src, f"Missing UI token: {token}"

    retry_fn_start = src.index("async retryReupJob(job)")
    retry_fn_end = src.index("async bulkRetryReupJobs()")
    retry_block = src[retry_fn_start:retry_fn_end]
    assert "_submitReupJobs" not in retry_block, "retryReupJob must retry in-place instead of spawning new jobs"
