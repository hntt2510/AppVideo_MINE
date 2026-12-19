"""Tests for standalone Creator JSON import, aged_out_streak stop_reason, filter hint honoring,
and default/persisted requestedCount UI wiring.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(SRC_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import app_ui
from creator_reup.parser import parse_creator_crawl_payload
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
    import reup_pipeline
    import reup_studio

    work_root = tmp_path / "reup_work"
    monkeypatch.setenv("REUP_STUDIO_WORK_DIR", str(work_root))
    monkeypatch.setattr(reup_studio.job_store, "DEFAULT_REUP_WORK_DIR", work_root)
    monkeypatch.setattr(reup_pipeline, "REUP_WORK_DIR", str(work_root))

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


def test_douyin_web_ui_render_order_series_floor_and_null_grid_fields(tmp_path):
    """Verify Muse v1.1 douyin_web_ui grid exports:
    1) Default ordering uses render_order ascending rather than likes descending.
    2) Standalone items keep episode_number/episode_label/pair_id/series_id as None.
    3) below_floor_kept_for_series=True is kept as passed even below min_likes.
    4) likes/views/duration_seconds/published_at=None on douyin_web_ui grid crawls pass cleanly using likes_approx/likes_display.
    """
    creator_id = "MS4wLjABAAAAlXlp3bP-fLCp93JT_Hji8Rq7JYZnJnhkN1j2gDNdhYZRYQOxBCSfdfdoyj2ElX9U"
    payload = {
        "schema_version": "1.1",
        "platform": "douyin",
        "request_id": "creq_20261213_manual_gamethu",
        "crawl_id": "ccr_20261213_0647_douyin_yln8yvzp",
        "creator": {
            "creator_id": creator_id,
            "creator_handle": "Zxianzhe",
            "creator_name": "Z贤者",
            "profile_url": f"https://www.douyin.com/user/{creator_id}",
            "followers_display": "2871.5K",
        },
        "crawl": {
            "crawled_at": "2026-12-13T06:47:00Z",
            "method": "douyin_web_ui",
            "stop_reason": "profile_exhausted",
            "filters": {
                "min_likes": 10000,
                "min_views": None,
                "max_duration_seconds": None,
                "published_within_days": None,
                "target_count": None,
            },
        },
        "render_policy": {
            "order": "render_order ascending",
            "basis": "standalone: likes desc | series: episode ascending",
        },
        "stats": {
            "listed_count": 4,
            "enriched_count": 4,
            "qualified_count": 4,
            "stop_reason": "profile_exhausted",
            "target_count": None,
        },
        "items": [
            # Intentionally place render_order=11 before 10 and 2 before 1 to test sorting
            {
                "video_id": "7700000000000000011",
                "video_url": "https://www.douyin.com/video/7700000000000000011",
                "creator_id": creator_id,
                "content_type": "video",
                "title": "第2集 | dưới sàn 10K nhưng giữ mạch series",
                "grid_index": 52,
                "render_order": 11,
                "series_id": "fen_shou_bie_tou_mao",
                "pair_id": None,
                "episode_number": 2,
                "episode_label": None,
                "below_floor_kept_for_series": True,
                "likes": None,
                "likes_approx": 6500,
                "likes_display": "6.5K",
                "metrics_precision": "display_rounded",
                "views": None,
                "views_approx": None,
                "views_display": None,
                "duration_seconds": None,
                "published_at": None,
            },
            {
                "video_id": "7700000000000000010",
                "video_url": "https://www.douyin.com/video/7700000000000000010",
                "creator_id": creator_id,
                "content_type": "video",
                "title": "分手可以，别偷我猫（上）",
                "grid_index": 6,
                "render_order": 10,
                "series_id": "fen_shou_bie_tou_mao",
                "pair_id": "fen_shou_bie_tou_mao",
                "episode_number": None,
                "episode_label": "上",
                "below_floor_kept_for_series": False,
                "likes": None,
                "likes_approx": 116200,
                "likes_display": "116.2K",
                "metrics_precision": "display_rounded",
                "views": None,
                "views_approx": None,
                "views_display": None,
                "duration_seconds": None,
                "published_at": None,
            },
            {
                "video_id": "7700000000000000002",
                "video_url": "https://www.douyin.com/video/7700000000000000002",
                "creator_id": creator_id,
                "content_type": "video",
                "title": "Video độc lập gần ngưỡng 10.5K",
                "grid_index": 3,
                "render_order": 2,
                "series_id": None,
                "pair_id": None,
                "episode_number": None,
                "episode_label": None,
                "below_floor_kept_for_series": False,
                "likes": None,
                "likes_approx": 10500,
                "likes_display": "10.5K",
                "metrics_precision": "display_rounded",
                "views": None,
                "views_approx": None,
                "views_display": None,
                "duration_seconds": None,
                "published_at": None,
            },
            {
                "video_id": "7574702223058583540",
                "video_url": "https://www.douyin.com/video/7574702223058583540",
                "creator_id": creator_id,
                "content_type": "video",
                "title": "男生女生向前冲我又来了",
                "grid_index": 1,
                "render_order": 1,
                "series_id": None,
                "pair_id": None,
                "episode_number": None,
                "episode_label": None,
                "below_floor_kept_for_series": False,
                "likes": None,
                "likes_approx": 3329700,
                "likes_display": "3329.7K",
                "metrics_precision": "display_rounded",
                "views": None,
                "views_approx": None,
                "views_display": None,
                "duration_seconds": None,
                "published_at": None,
            },
        ],
    }

    parsed = parse_creator_crawl_payload(payload)
    assert [it["render_order"] for it in parsed["items"]] == [1, 2, 10, 11]
    assert parsed["render_policy"]["order"] == "render_order ascending"

    # Standalone keeps null episode/pair/series fields
    item1 = parsed["items"][0]
    assert item1["episode_number"] is None
    assert item1["episode_label"] is None
    assert item1["pair_id"] is None
    assert item1["series_id"] is None
    assert item1["likes"] is None
    assert item1["effective_likes"] == 3329700

    # Store ingest, filtering, default query sorting, and job ordering
    store = CreatorReupStore(data_dir=str(tmp_path / "grid_db"))
    res = store.ingest_creator_json(
        raw_payload=payload,
        file_name="grid.json",
        allow_standalone_manual=True,
        target_profile_slug="game_thu",
    )
    assert res["videos_inserted"] == 4
    assert res["passed_count"] == 4

    videos = store.query_videos(crawl_id="ccr_20261213_0647_douyin_yln8yvzp")
    # Order MUST follow render_order [1, 2, 10, 11], NOT likes descending [1, 10, 2, 11]!
    assert [v["render_order"] for v in videos] == [1, 2, 10, 11]
    assert [v["filter_status"] for v in videos] == ["passed", "passed", "passed", "passed"]

    # Check nullable vs populated fields on DB-hydrated rows
    v1, v2, v10, v11 = videos
    assert v1["series_id"] is None and v1["pair_id"] is None and v1["episode_number"] is None and v1["episode_label"] is None
    assert v10["episode_label"] == "上" and v10["episode_number"] is None and v10["pair_id"] == "fen_shou_bie_tou_mao"
    assert v11["below_floor_kept_for_series"] is True and v11["episode_number"] == 2 and v11["effective_likes"] == 6500

    # Filtering by min_likes=10000 retains below_floor_kept_for_series item
    filtered_10k = store.query_videos(crawl_id="ccr_20261213_0647_douyin_yln8yvzp", min_likes=10000)
    assert [v["render_order"] for v in filtered_10k] == [1, 2, 10, 11]

    # Reapply filters preserves passed status on grid items + series floor exception
    re_res = store.reapply_filters(filter_overrides={"min_likes": 10000})
    assert re_res["passed"] == 4

    # Job creation preserves render_order ascending even if selected out of order
    keys_rev = [v11["video_key"], v10["video_key"], v2["video_key"], v1["video_key"]]
    store.update_video_rights(keys_rev, rights_status="approved_for_reup")
    jobs, blocked = store.claim_and_create_reup_jobs(keys_rev, config={"target_profile_slug": "game_thu"})
    assert blocked == []
    assert [j["source_video_id"] for j in jobs] == [
        "7574702223058583540",
        "7700000000000000002",
        "7700000000000000010",
        "7700000000000000011",
    ]

    # Flask GET /api/creator_reup/videos defaults to render_order ascending & HTML defaults to render_order_asc
    sync_svc = CreatorDriveSyncService(store, object())
    old_rt = app_ui.get_creator_reup_runtime
    try:
        app_ui.get_creator_reup_runtime = lambda: {"store": store, "sync_service": sync_svc}
        client = app_ui.app.test_client()
        resp = client.get("/api/creator_reup/videos?crawl_id=ccr_20261213_0647_douyin_yln8yvzp&dedup_status=all")
        data = resp.get_json()
        assert data["ok"] is True
        assert [v["render_order"] for v in data["videos"]] == [1, 2, 10, 11]
        html = client.get("/").get_data(as_text=True)
        assert "sortBy: 'render_order_asc'" in html
        assert '<option value="render_order_asc">' in html
    finally:
        app_ui.get_creator_reup_runtime = old_rt



def test_schema_v11_without_root_ids_and_replace_existing_import(tmp_path):
    from creator_reup.storage import CreatorReupStore
    from creator_reup.sync_service import CreatorDriveSyncService

    app_ui.reset_creator_reup_runtime_for_tests(data_dir=str(tmp_path / "cr"))
    rt = app_ui.get_creator_reup_runtime()
    client = app_ui.app.test_client()

    cid_1 = "MS4wLjABAAAA_OLD_CREATOR_001"
    p_old = {
        "schema_version": "1.1",
        "platform": "douyin",
        "creator": {
            "creator_id": cid_1,
            "creator_name": "Kênh Cũ",
            "profile_url": f"https://www.douyin.com/user/{cid_1}",
        },
        "crawl": {
            "crawled_at": "2026-12-12T10:00:00Z",
            "method": "douyin_web_ui",
            "stop_reason": "target_reached",
        },
        "stats": {"listed_count": 2, "qualified_count": 2, "target_count": 2, "stop_reason": "target_reached"},
        "items": [
            {
                "video_id": "7700000000000000901",
                "video_url": "https://www.douyin.com/video/7700000000000000901",
                "creator_id": cid_1,
                "content_type": "video",
                "title": "Clip cũ 1 (đã reup)",
                "likes": 20000,
                "duration_seconds": 35,
                "published_at": "2026-12-10T10:00:00Z",
                "views": None,
            },
            {
                "video_id": "7700000000000000902",
                "video_url": "https://www.douyin.com/video/7700000000000000902",
                "creator_id": cid_1,
                "content_type": "video",
                "title": "Clip cũ 2",
                "likes": 22000,
                "duration_seconds": 40,
                "published_at": "2026-12-10T11:00:00Z",
                "views": None,
            },
        ],
    }

    # 1. Schema 1.1 WITHOUT request_id/crawl_id at root imports cleanly
    r1 = client.post(
        "/api/creator_reup/import_json",
        json={"payload": p_old, "target_profile_slug": "sao_no", "replace_existing": True},
    )
    assert r1.status_code == 200, r1.get_json()
    d1 = r1.get_json()
    assert d1["ok"] is True
    assert d1["import_result"]["crawl_id"].startswith("manual_")
    assert d1["summary"]["total_videos"] == 2

    # Mark clip 901 as completed job with valid MP4 so anti-duplicate protection stays active across replace_existing
    import subprocess
    import reup_pipeline
    dummy_mp4 = tmp_path / "done_901.mp4"
    subprocess.run(
        [
            reup_pipeline.get_ffmpeg_exe(), "-y", "-nostdin",
            "-f", "lavfi", "-i", "color=c=black:s=360x640:d=1.0",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=1.0",
            "-c:v", "libx264", "-t", "1.0", "-c:a", "aac", "-shortest",
            str(dummy_mp4),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    rt["store"].update_video_rights(["douyin:7700000000000000901"], rights_status="approved_for_reup")
    jobs, _ = rt["store"].claim_and_create_reup_jobs(["douyin:7700000000000000901"])
    done_job = rt["store"].update_reup_job_status(jobs[0]["job_id"], status="completed", output_path=str(dummy_mp4))
    assert done_job and done_job["status"] == "completed"

    # 2. Invalid JSON with replace_existing=True MUST NOT clear existing warehouse
    r_bad = client.post(
        "/api/creator_reup/import_json",
        json={"json_text": "{not valid json", "replace_existing": True},
    )
    assert r_bad.status_code == 400
    assert rt["store"].get_summary()["total_videos"] == 1
    assert any(t["video_key"] == "douyin:7700000000000000901" for t in rt["store"].list_tombstones())

    # 3. Importing new JSON with nested crawl.crawl_id + replace_existing=True clears old 902 and keeps only new items
    cid_2 = "MS4wLjABAAAA_NEW_CREATOR_002"
    p_new = {
        "schema_version": "1.1",
        "platform": "douyin",
        "creator": {
            "creator_id": cid_2,
            "creator_name": "Kênh Mới",
            "profile_url": f"https://www.douyin.com/user/{cid_2}",
        },
        "crawl": {
            "crawl_id": "ccr_nested_20261214_01",
            "crawled_at": "2026-12-13T12:00:00Z",
            "method": "douyin_web_ui",
            "stop_reason": "profile_exhausted",
        },
        "stats": {"listed_count": 2, "qualified_count": 2, "target_count": 2, "stop_reason": "profile_exhausted"},
        "items": [
            {
                "video_id": "7700000000000000901",  # already rendered earlier -> still flagged duplicate_processed!
                "video_url": "https://www.douyin.com/video/7700000000000000901",
                "creator_id": cid_2,
                "content_type": "video",
                "title": "Clip cũ 1 (đã reup)",
                "likes": 20000,
                "duration_seconds": 35,
                "published_at": "2026-12-10T10:00:00Z",
                "views": None,
            },
            {
                "video_id": "7700000000000000999",
                "video_url": "https://www.douyin.com/video/7700000000000000999",
                "creator_id": cid_2,
                "content_type": "video",
                "title": "Clip mới 999",
                "likes": 35000,
                "duration_seconds": 28,
                "published_at": "2026-12-13T10:00:00Z",
                "views": None,
            },
        ],
    }
    r2 = client.post(
        "/api/creator_reup/import_json",
        json={"payload": p_new, "target_profile_slug": "sao_no", "replace_existing": True},
    )
    assert r2.status_code == 200, r2.get_json()
    d2 = r2.get_json()
    assert d2["import_result"]["replaced_existing"] is True
    assert d2["import_result"]["cleared_previous_videos"] == 1
    assert d2["import_result"]["skipped_tombstones"] == 1
    assert d2["import_result"]["crawl_id"] == "ccr_nested_20261214_01"
    all_vids = {v["video_key"]: v for v in rt["store"].query_videos(dedup_status="all")}
    assert set(all_vids.keys()) == {"douyin:7700000000000000999"}
    assert "douyin:7700000000000000902" not in all_vids
    assert "douyin:7700000000000000901" not in all_vids
    assert all_vids["douyin:7700000000000000999"]["dedup_status"] == "new"
    assert any(t["video_key"] == "douyin:7700000000000000901" for t in rt["store"].list_tombstones())
    html = client.get("/").get_data(as_text=True)
    assert "replaceOnImport: true" in html
    assert "Thay thế kho video cũ" in html


def test_merged_multi_creator_v11_without_crawled_at_or_request_id(tmp_path):
    app_ui.reset_creator_reup_runtime_for_tests(data_dir=str(tmp_path / "cr"))
    client = app_ui.app.test_client()

    c1 = "MS4wLjABAAAAMOduzmRFigYyw-pVdSd5xIAST6kp1tGx6_ETrdeGMMA"
    c2 = "MS4wLjABAAAAEpivpwQJvZga5DJGpuDKdHM1rdtD-plxp8CtEbiZ_7IFOd0kS7s0s8906SwVjA0D"
    merged_payload = {
        "schema_version": "1.1",
        "platform": "douyin",
        "crawl_id": "ccr_20261214_0048_douyin_beach_merged",
        "crawl": {
            "method": "merged_two_creators",
            "stop_reason": "profile_exhausted",
        },
        "creators": [
            {
                "creator_id": c1,
                "profile_url": f"https://www.douyin.com/user/{c1}",
                "display_name": "大奔小唐（摄影师）",
                "douyin_id": "DABENXIAOTANG",
                "followers": 499400,
            },
            {
                "creator_id": c2,
                "profile_url": f"https://www.douyin.com/user/{c2}",
                "display_name": "弥川📸（抓人版）",
                "douyin_id": "yyaddict",
                "followers": 1240700,
            },
        ],
        "creator": {
            "creator_id": c1,
            "profile_url": f"https://www.douyin.com/user/{c1}",
            "display_name": "大奔小唐（摄影师）",
        },
        "stats": {"qualified_count": 2, "enriched_count": 2},
        "items": [
            {
                "video_id": "7600487366117193841",
                "video_url": "https://www.douyin.com/video/7600487366117193841",
                "creator_id": c1,
                "content_type": "video",
                "title": "Clip creator 1",
                "duration_seconds": 176,
                "published_at": "2026-01-29T02:00:00Z",
                "likes": None,
                "likes_display": "200.2K",
                "likes_approx": 200200,
                "views": None,
                "render_order": 1,
            },
            {
                "video_id": "7695068370659481521",
                "video_url": "https://www.douyin.com/video/7695068370659481521",
                "creator_id": c2,
                "content_type": "video",
                "title": "Clip creator 2",
                "duration_seconds": 193,
                "published_at": "2026-10-11T02:00:00Z",
                "likes": None,
                "likes_display": "95.7K",
                "likes_approx": 95700,
                "views": None,
                "render_order": 2,
            },
        ],
    }

    resp = client.post(
        "/api/creator_reup/import_json",
        json={"payload": merged_payload, "target_profile_slug": "sao_no", "replace_existing": True},
    )
    assert resp.status_code == 200, resp.get_json()
    ir = resp.get_json()["import_result"]
    assert ir["valid_videos_count"] == 2
    assert ir["passed_count"] == 2

    vids = app_ui.get_creator_reup_runtime()["store"].query_videos(dedup_status="all")
    assert len(vids) == 2
    by_id = {v["source_video_id"]: v for v in vids}
    assert by_id["7600487366117193841"]["creator_name"] == "大奔小唐（摄影师）"
    assert by_id["7695068370659481521"]["creator_name"] == "弥川📸（抓人版）"


def test_replace_existing_only_clears_target_profile_and_summary_respects_profile_slug(tmp_path):
    app_ui.reset_creator_reup_runtime_for_tests(data_dir=str(tmp_path / "cr"))
    client = app_ui.app.test_client()

    def _make_payload(crawl_id: str, cid: str, vid: str, title: str):
        return {
            "schema_version": "1.1",
            "platform": "douyin",
            "crawl_id": crawl_id,
            "creator": {"creator_id": cid, "profile_url": f"https://www.douyin.com/user/{cid}", "display_name": cid},
            "crawl": {"crawled_at": "2026-12-13T12:00:00Z", "method": "douyin_web_ui", "stop_reason": "profile_exhausted"},
            "stats": {"listed_count": 1, "qualified_count": 1, "target_count": 1, "stop_reason": "profile_exhausted"},
            "items": [{
                "video_id": vid,
                "video_url": f"https://www.douyin.com/video/{vid}",
                "creator_id": cid,
                "content_type": "video",
                "title": title,
                "likes": 25000,
                "duration_seconds": 30,
                "published_at": "2026-12-12T10:00:00Z",
                "views": None,
            }],
        }

    # Import hay_ho_moi_ngay first
    r1 = client.post(
        "/api/creator_reup/import_json",
        json={"payload": _make_payload("ccr_hh_1", "C_HH_1", "7700000000000001001", "Mẹo 1"), "target_profile_slug": "hay_ho_moi_ngay", "replace_existing": True},
    )
    assert r1.status_code == 200

    # Now import san_anh_bo_bien with replace_existing=True: MUST NOT wipe hay_ho_moi_ngay!
    r2 = client.post(
        "/api/creator_reup/import_json",
        json={"payload": _make_payload("ccr_sa_1", "C_SA_1", "7700000000000002001", "Biển 1"), "target_profile_slug": "san_anh_bo_bien", "replace_existing": True},
    )
    assert r2.status_code == 200
    assert r2.get_json()["import_result"]["cleared_previous_videos"] == 0

    # Replace san_anh_bo_bien with a new batch: clears only Biển 1 (1 item), keeps Mẹo 1!
    r3 = client.post(
        "/api/creator_reup/import_json",
        json={"payload": _make_payload("ccr_sa_2", "C_SA_2", "7700000000000002002", "Biển 2"), "target_profile_slug": "san_anh_bo_bien", "replace_existing": True},
    )
    assert r3.status_code == 200
    assert r3.get_json()["import_result"]["cleared_previous_videos"] == 1

    q_hh = client.get("/api/creator_reup/videos?profile_slug=hay_ho_moi_ngay&dedup_status=all").get_json()
    assert len(q_hh["videos"]) == 1
    assert q_hh["videos"][0]["source_video_id"] == "7700000000000001001"
    assert q_hh["summary"]["total_videos"] == 1
    assert q_hh["summary"]["new_count"] == 1

    q_sa = client.get("/api/creator_reup/videos?profile_slug=san_anh_bo_bien&dedup_status=all").get_json()
    assert len(q_sa["videos"]) == 1
    assert q_sa["videos"][0]["source_video_id"] == "7700000000000002002"
    assert q_sa["summary"]["total_videos"] == 1

    # Filtering empty profile must show 0 in summary tabs too, not leak another page's counts
    q_empty = client.get("/api/creator_reup/videos?profile_slug=other_page&dedup_status=all").get_json()
    assert q_empty["videos"] == []
    assert q_empty["summary"]["total_videos"] == 0
    assert q_empty["summary"]["new_count"] == 0


def test_muse_v11_null_or_complete_stop_reason_and_browser_grid_filtered_10k_import(tmp_path):
    from creator_reup.parser import parse_creator_crawl_payload

    app_ui.reset_creator_reup_runtime_for_tests(data_dir=str(tmp_path / "cr"))
    client = app_ui.app.test_client()

    cid = "MS4wLjABAAAA6X729yxHQpMi3P-HUVEhZkl8PbcXUcJ5TJsXJo2JExI"
    base_payload = {
        "schema_version": "1.1",
        "platform": "douyin",
        "crawl_id": "ccr_20261215_1458_douyin_tanzhen_pingce",
        "crawl": {
            "crawl_status": "complete",
            "method": "browser_grid_filtered_10k",
            "stop_reason": None,
        },
        "creator": {
            "creator_id": cid,
            "display_name": "探针评测",
            "profile_url": f"https://www.douyin.com/user/{cid}",
        },
        "stats": {
            "grid_total": 77,
            "qualified_total_in_grid": 77,
            "qualified_in_file": 2,
            "below_floor": 0,
            "enriched_count": 0,
        },
        "items": [
            {
                "video_id": "7539029126650121482",
                "video_url": "https://www.douyin.com/video/7539029126650121482",
                "creator_id": cid,
                "creator_name": "探针评测",
                "content_type": "video",
                "title": "Grid item with duration & date",
                "likes": None,
                "likes_approx": 137800,
                "likes_display": "137.8K",
                "metrics_precision": "display_rounded",
                "metrics_source": "grid",
                "duration_seconds": 55,
                "published_at": "2026-08-16",
                "render_order": 1,
            },
            {
                "video_id": "7713875844414807657",
                "video_url": "https://www.douyin.com/video/7713875844414807657",
                "creator_id": cid,
                "creator_name": "探针评测",
                "content_type": "video",
                "title": "Grid item without duration & date",
                "likes": None,
                "likes_approx": 47900,
                "likes_display": "47.9K",
                "metrics_precision": "display_rounded",
                "metrics_source": "grid",
                "duration_seconds": None,
                "published_at": None,
                "render_order": 2,
            },
        ],
    }

    res = client.post(
        "/api/creator_reup/import_json",
        json={"payload": base_payload, "target_profile_slug": "tam_chuyen", "replace_existing": True},
    )
    assert res.status_code == 200, res.get_json()
    ir = res.get_json()["import_result"]
    assert ir["stop_reason"] == "profile_exhausted"
    assert ir["stats"]["listed_count"] == 77
    assert ir["stats"]["qualified_count"] == 2
    assert ir["passed_count"] == 2
    assert ir["needs_verification_count"] == 0

    # Variant stop_reason + omitted schema_version + crawl_status="partial"
    partial_parsed = parse_creator_crawl_payload({
        "platform": "douyin",
        "crawl_id": "ccr_20261215_1600_partial",
        "crawl": {"crawl_status": "partial", "method": "browser_grid_filtered_10k", "stop_reason": None},
        "creator": {"creator_id": cid},
        "items": [{"video_url": "https://www.douyin.com/video/7713875844414807657", "likes_approx": 25000}],
    })
    assert partial_parsed["stop_reason"] == "partial"
    assert len(partial_parsed["items"]) == 1

    future_reason = parse_creator_crawl_payload({
        **base_payload,
        "crawl": {"method": "browser_grid_filtered_10k", "stop_reason": "custom_muse_reason"},
    })
    assert future_reason["stop_reason"] == "custom_muse_reason"


def test_creator_reup_reconciles_durable_rendered_history_and_respects_unlock(tmp_path):
    output_dir = tmp_path / "output"
    rel_vid = "reup/ngon_nhu_me_nau/2026-12-15_clip/2026-12-15_clip.mp4"
    vid_dir = output_dir / "final" / "reup" / "ngon_nhu_me_nau" / "2026-12-15_clip"
    vid_dir.mkdir(parents=True, exist_ok=True)
    # Local MP4 already deleted via keep_24h, only drive_meta.json + meta.json remain
    (vid_dir / "drive_meta.json").write_text(json.dumps({"driveFileId": "drv_999", "fileName": rel_vid}), encoding="utf-8")
    (vid_dir / "meta.json").write_text(
        json.dumps({"profile_slug": "ngon_nhu_me_nau", "source_url": "https://www.douyin.com/video/7634467601880715462"}),
        encoding="utf-8",
    )
    job_dir = output_dir / "reup_work" / "reup_1797349105_032ad2"
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "job.json").write_text(
        json.dumps({
            "job_id": "reup_1797349105_032ad2",
            "status": "done",
            "output_filename": rel_vid,
            "creator_video_key": "douyin:7634467601880715462",
            "source_url": "https://www.douyin.com/video/7634467601880715462",
            "drive_status": "uploaded",
        }),
        encoding="utf-8",
    )

    store = CreatorReupStore(data_dir=str(tmp_path / "creator_db"), output_dir=str(output_dir))
    sync_svc = CreatorDriveSyncService(store, object())

    payload = {
        "schema_version": "1.1",
        "platform": "douyin",
        "request_id": "creq_reconcile_test",
        "crawl_id": "ccr_reconcile_test",
        "creator": {"creator_id": "cid_food", "creator_name": "Chef", "profile_url": "https://www.douyin.com/user/cid_food"},
        "crawl": {"crawled_at": "2026-12-19T05:00:00Z", "stop_reason": "profile_exhausted"},
        "items": [
            {
                "video_id": "7634467601880715462",
                "video_url": "https://www.douyin.com/video/7634467601880715462",
                "creator_id": "cid_food",
                "title": "Cá vược hấp đã render từ 15/12",
                "likes_approx": 50000,
                "duration_seconds": 60,
                "published_at": "2026-12-10T00:00:00Z",
                "render_order": 1,
            },
            {
                "video_id": "7699999999999999999",
                "video_url": "https://www.douyin.com/video/7699999999999999999",
                "creator_id": "cid_food",
                "title": "Món mới chưa từng render",
                "likes_approx": 60000,
                "duration_seconds": 60,
                "published_at": "2026-12-11T00:00:00Z",
                "render_order": 2,
            },
        ],
    }

    sync_svc.import_json_text(
        json.dumps(payload),
        file_name="food.json",
        allow_standalone_manual=True,
        target_profile_slug="ngon_nhu_me_nau",
        replace_existing=True,
    )

    new_vids = store.query_videos(profile_slug="ngon_nhu_me_nau", dedup_status="new")
    assert [v["source_video_id"] for v in new_vids] == ["7699999999999999999"]

    all_vids = store.query_videos(profile_slug="ngon_nhu_me_nau", dedup_status="all")
    assert [v["source_video_id"] for v in all_vids] == ["7699999999999999999"]
    assert any(t["video_key"] == "douyin:7634467601880715462" for t in store.list_tombstones())

    # Unlocking dedup after deleting vault folder + job flag removes tombstone so re-import brings it back as `new`
    import shutil
    shutil.rmtree(vid_dir)
    job_data = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    job_data["dedup_unlocked"] = True
    (job_dir / "job.json").write_text(json.dumps(job_data), encoding="utf-8")
    store.reset_video_dedup_status(["douyin:7634467601880715462"])
    store.reconcile_external_rendered_videos(force=True)
    sync_svc.import_json_text(
        json.dumps(payload),
        file_name="food_reimport.json",
        allow_standalone_manual=True,
        target_profile_slug="ngon_nhu_me_nau",
        replace_existing=True,
    )
    reopened = store.query_videos(profile_slug="ngon_nhu_me_nau", dedup_status="new")
    assert {v["source_video_id"] for v in reopened} == {"7634467601880715462", "7699999999999999999"}
