"""Tests for standalone Creator JSON import, aged_out_streak stop_reason, filter hint honoring,
and default/persisted requestedCount UI wiring.
"""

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
from creator_reup.storage import CreatorReupStore
from creator_reup.sync_service import CreatorDriveSyncService


def test_flask_import_standalone_muse_v11_json_aged_out_streak(tmp_path, monkeypatch):
    store = CreatorReupStore(data_dir=str(tmp_path / "creator_db"))

    class _DummyClient:
        pass

    sync_svc = CreatorDriveSyncService(store, _DummyClient())
    monkeypatch.setattr(app_ui, "get_creator_reup_runtime", lambda: {"store": store, "sync_service": sync_svc})
    client = app_ui.app.test_client()

    payload = {
        "schema_version": "1.1",
        "platform": "douyin",
        "request_id": "creq_20261208_manual_01",
        "crawl_id": "ccr_20261209_0024_douyin_fp0cf02a",
        "creator": {
            "creator_id": "MS4wLjABAAAAYuLWaQ20MjZrIhc9ytVEOgfFMTU8DD2Y0E9h96jLq6I",
            "creator_name": "江能能",
            "creator_handle": "Jnn6688",
            "profile_url": "https://www.douyin.com/user/MS4wLjABAAAAYuLWaQ20MjZrIhc9ytVEOgfFMTU8DD2Y0E9h96jLq6I",
        },
        "crawl": {
            "crawled_at": "2026-12-08T17:24:00Z",
            "method": "douyin_web_ui",
            "stop_reason": "aged_out_streak",
            "filters": {
                "min_likes": 2000,
                "min_views": None,
                "max_duration_seconds": 300,
                "published_within_days": 365,
                "target_count": 200,
            },
        },
        "stats": {
            "target_count": 200,
            "listed_count": 216,
            "enriched_count": 158,
            "qualified_count": 2,
            "notes_excluded": 0,
            "filter_excluded": 20,
            "filter_exclusion_reasons": {"low_likes": 10, "too_old": 10},
            "duplicates_in_registry": None,
            "stop_reason": "aged_out_streak",
        },
        "items": [
            {
                "video_id": "7661618866522508594",
                "video_url": "https://www.douyin.com/video/7661618866522508594",
                "creator_id": "MS4wLjABAAAAYuLWaQ20MjZrIhc9ytVEOgfFMTU8DD2Y0E9h96jLq6I",
                "content_type": "video",
                "title": "第24集",
                "thumbnail": None,
                "duration_seconds": 53,
                "published_at": "2026-07-12T11:34:00Z",
                "likes": None,
                "likes_display": "80.3K",
                "likes_approx": 80300,
                "views": None,
                "views_display": None,
                "views_approx": None,
                "comments": 560,
                "shares": None,
                "metrics_precision": "display_rounded",
            },
            {
                "video_id": "7707262644012469504",
                "video_url": "https://www.douyin.com/video/7707262644012469504",
                "creator_id": "MS4wLjABAAAAYuLWaQ20MjZrIhc9ytVEOgfFMTU8DD2Y0E9h96jLq6I",
                "content_type": "video",
                "title": "2002 likes item respects JSON min_likes=2000",
                "thumbnail": None,
                "duration_seconds": 59,
                "published_at": "2026-11-12T11:35:00Z",
                "likes": 2002,
                "likes_display": "2002",
                "likes_approx": 2002,
                "views": None,
                "views_display": None,
                "views_approx": None,
                "comments": 10,
                "shares": 272,
                "metrics_precision": "exact",
            },
        ],
    }

    resp = client.post(
        "/api/creator_reup/import_json",
        json={"json_text": json.dumps(payload, ensure_ascii=False), "file_name": "jnn.json"},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    ir = data["import_result"]
    assert ir["valid_videos_count"] == 2
    assert ir["videos_inserted"] == 2
    assert ir["passed_count"] == 2
    assert ir["stop_reason"] == "aged_out_streak"
    assert len(store.query_videos()) == 2


def test_app_ui_has_file_import_event_and_persistent_requested_count():
    src = (ROOT_DIR / "app_ui.py").read_text(encoding="utf-8")
    assert '@change="importCreatorManualJson($event)"' in src
    assert "async importCreatorManualJson(event)" in src
    assert "app_video_creator_requested_count" in src
    assert "bypass_filter: Boolean(!opts || opts.bypassFilter !== false)" in src


def test_run_selected_bypass_filter_allows_approved_filtered_out_but_blocks_unapproved(tmp_path, monkeypatch):
    from unittest import mock

    store = CreatorReupStore(data_dir=str(tmp_path / "creator_bypass_db"))

    class _DummyClient:
        pass

    sync_svc = CreatorDriveSyncService(store, _DummyClient())
    monkeypatch.setattr(app_ui, "get_creator_reup_runtime", lambda: {"store": store, "sync_service": sync_svc})
    client = app_ui.app.test_client()

    payload = {
        "schema_version": "1.1",
        "platform": "douyin",
        "request_id": "creq_bypass_01",
        "crawl_id": "ccr_20261209_0856_douyin_bypass",
        "creator": {
            "creator_id": "MS4wLjABAAAA_BYPASS",
            "creator_name": "Tester",
            "profile_url": "https://www.douyin.com/user/MS4wLjABAAAA_BYPASS",
        },
        "crawl": {
            "crawled_at": "2026-12-09T01:56:00Z",
            "method": "douyin_web_ui",
            "stop_reason": "profile_exhausted",
            "filters": {"min_likes": 50000, "max_duration_seconds": 300, "published_within_days": 365, "target_count": 2},
        },
        "stats": {"target_count": 2, "stop_reason": "profile_exhausted"},
        "items": [
            {
                "video_id": "7700000000000000001",
                "video_url": "https://www.douyin.com/video/7700000000000000001",
                "creator_id": "MS4wLjABAAAA_BYPASS",
                "content_type": "video",
                "title": "Approved low-like video",
                "duration_seconds": 58,
                "published_at": "2026-12-08T10:00:00Z",
                "likes": 3200,
                "views": None,
            },
            {
                "video_id": "7700000000000000002",
                "video_url": "https://www.douyin.com/video/7700000000000000002",
                "creator_id": "MS4wLjABAAAA_BYPASS",
                "content_type": "video",
                "title": "Unapproved video",
                "duration_seconds": 55,
                "published_at": "2026-12-08T10:00:00Z",
                "likes": 90000,
                "views": None,
            },
        ],
    }
    res_imp = client.post("/api/creator_reup/import_json", json={"payload": payload})
    assert res_imp.status_code == 200

    k_filtered = "douyin:7700000000000000001"
    k_unapproved = "douyin:7700000000000000002"
    store.update_video_rights([k_filtered], rights_status="approved_for_reup")

    # Strict default (bypass_filter=False) rejects filtered_out with Vietnamese explanation
    r_strict = client.post("/api/creator_reup/run_selected", json={"video_keys": [k_filtered]})
    assert r_strict.status_code == 400
    assert "Chưa đạt ngưỡng lọc cũ" in r_strict.get_json()["error"]

    # Unapproved video stays blocked even with bypass_filter=True
    r_unapp = client.post("/api/creator_reup/run_selected", json={"video_keys": [k_unapproved], "bypass_filter": True})
    assert r_unapp.status_code == 400
    assert "Chưa bấm Duyệt" in r_unapp.get_json()["error"]

    # Approved filtered_out video succeeds when bypass_filter=True (like UI click)
    with mock.patch.object(app_ui, "_get_creator_reup_executor", return_value=mock.MagicMock()):
        r_ok = client.post("/api/creator_reup/run_selected", json={"video_keys": [k_filtered], "bypass_filter": True})
    assert r_ok.status_code == 200
    assert r_ok.get_json()["ok"] is True
    assert r_ok.get_json()["queued"] == 1

    # Worker pre-run re-validation must also honor bypass_filter persisted in job config
    job_id = store.list_reup_jobs(limit=1)[0]["job_id"]
    ok_start, started_job, pre_err = store.reverify_and_start_job(job_id)
    assert ok_start is True, f"Expected reverify_and_start_job to pass, got {pre_err}"
    assert started_job is not None
    assert started_job["status"] == "running"
    assert pre_err == ""


def test_schema_v11_missing_or_zero_target_count_fallbacks_and_negative_rejection():
    import pytest
    from creator_reup.parser import CreatorParseError, parse_creator_crawl_payload

    base = {
        "schema_version": "1.1",
        "platform": "douyin",
        "request_id": "creq_20261211_fallback_01",
        "crawl_id": "ccr_20261211_fallback_01",
        "creator": {
            "creator_id": "MS4wLjABAAAA_FALLBACK",
            "creator_name": "Creator Fallback",
            "profile_url": "https://www.douyin.com/user/MS4wLjABAAAA_FALLBACK",
        },
        "crawl": {
            "crawled_at": "2026-12-11T07:00:00Z",
            "method": "douyin_web_ui",
            "stop_reason": "target_reached",
            "filters": {"target_count": 35},
        },
        "stats": {"stop_reason": "target_reached"},
        "items": [
            {
                "video_id": "7700000000000000101",
                "video_url": "https://www.douyin.com/video/7700000000000000101",
                "creator_id": "MS4wLjABAAAA_FALLBACK",
                "content_type": "video",
                "title": "Clip 1",
                "duration_seconds": 45,
                "published_at": "2026-12-10T10:00:00Z",
                "likes": 5000,
                "views": None,
            }
        ],
    }

    # 1. Missing stats.target_count falls back to crawl.filters.target_count
    p1 = parse_creator_crawl_payload(base)
    assert p1["stats"]["target_count"] == 35

    # 2. stats.target_count = 0 / None without filters.target_count falls back to item count
    p2_raw = {
        **base,
        "crawl": {"crawled_at": "2026-12-11T07:00:00Z", "method": "douyin_web_ui", "stop_reason": "target_reached"},
        "stats": {"target_count": 0, "stop_reason": "target_reached"},
    }
    p2 = parse_creator_crawl_payload(p2_raw)
    assert p2["stats"]["target_count"] == 1

    # 3. Empty items + missing target_count falls back cleanly to 1
    p3_raw = {
        **p2_raw,
        "stats": {"target_count": None, "stop_reason": "profile_exhausted"},
        "crawl": {"crawled_at": "2026-12-11T07:00:00Z", "method": "douyin_web_ui", "stop_reason": "profile_exhausted"},
        "items": [],
    }
    p3 = parse_creator_crawl_payload(p3_raw)
    assert p3["stats"]["target_count"] == 1

    # 4. Explicit negative target_count is still rejected
    p4_raw = {**base, "stats": {"target_count": -5, "stop_reason": "target_reached"}}
    with pytest.raises(CreatorParseError):
        parse_creator_crawl_payload(p4_raw)


