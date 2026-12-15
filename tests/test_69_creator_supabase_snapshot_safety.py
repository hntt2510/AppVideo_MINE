"""Tests protecting Supabase creator_reup snapshots from stale legacy disk fallback & cross-workspace timer leaks."""

from __future__ import annotations

import gzip
import os
import sqlite3
import sys
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(SRC_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import supabase_store
from creator_reup.storage import CreatorReupStore


def _make_seed_db_bytes(path: Path, video_key: str) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_store = CreatorReupStore(data_dir=str(path.parent))
    with tmp_store._connect() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO creator_videos (
                video_key, source_platform, source_video_id, creator_key, creator_id,
                video_url, canonical_url, target_profile_slug, filter_status, passed_filter,
                rights_status, dedup_status, first_seen_at, last_seen_at, raw_json
            ) VALUES (?, 'douyin', ?, 'douyin:c', 'c',
                      'https://www.douyin.com/video/1', 'https://www.douyin.com/video/1',
                      'legacy_slug', 'passed', 1, 'approved_for_reup', 'new',
                      '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '{}')
            """,
            (video_key, video_key.split(":")[-1]),
        )
        conn.commit()
    raw = (path.parent / "creator_reup.db").read_bytes()
    return raw


def test_transient_download_error_never_loads_legacy_disk_or_overwrites_supabase(tmp_path, monkeypatch):
    # Prepare an abandoned legacy disk DB at data/creator_reup/creator_reup.db inside fake repo root
    fake_base = tmp_path / "repo"
    legacy_dir = fake_base / "data" / "creator_reup"
    _make_seed_db_bytes(legacy_dir / "creator_reup.db", "douyin:9990001")

    uploads = []

    class _FakeClient:
        url = "https://example.supabase.co"

        def select(self, *a, **kw):
            return []

        def download_object(self, bucket, path):
            raise RuntimeError("transient 502 timeout")

        def upload_object(self, bucket, path, data, content_type=""):
            uploads.append((bucket, path, len(data)))

    monkeypatch.setattr(supabase_store, "get_client", lambda: _FakeClient())
    monkeypatch.setattr(supabase_store, "is_configured", lambda: True)
    monkeypatch.setattr(supabase_store, "get_workspace", lambda: "user_real_123")
    monkeypatch.setattr(supabase_store, "download_sqlite_bytes", lambda name: (_ for _ in ()).throw(RuntimeError("502")))
    monkeypatch.setattr("creator_reup.storage._should_use_supabase_memory", lambda d: d is None)

    store = CreatorReupStore.__new__(CreatorReupStore)
    store.data_dir = str(legacy_dir)
    store._lock = __import__("threading").RLock()
    store._in_memory = True
    store._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
    store._mem_conn.row_factory = sqlite3.Row
    store._hydrated_workspace = None
    store._cloud_hydrated_cleanly = False
    store.db_path = ":memory:"
    store._init_schema()
    store._hydrate_memory_from_supabase()

    # Must NOT have fallen back to the stale legacy disk DB
    assert store._cloud_hydrated_cleanly is False
    assert store.query_videos(dedup_status="all") == []

    # Writing sync_state MUST NOT schedule an upload overwriting Supabase
    called_sched = []
    monkeypatch.setattr(supabase_store, "schedule_snapshot_upload", lambda *a, **kw: called_sched.append(a))
    with store._connect() as conn:
        conn.execute("INSERT OR REPLACE INTO creator_sync_state (key, value, updated_at) VALUES ('k', 'v', '2026-12-15T00:00:00Z')")
    assert called_sched == []
    assert uploads == []


def test_workspace_switch_cancels_pending_snapshot_timers(monkeypatch):
    uploaded = []
    monkeypatch.setattr(supabase_store, "_RUNTIME_CONFIG", None)
    monkeypatch.setattr(supabase_store, "upload_sqlite_bytes", lambda name, raw, **kw: uploaded.append((name, supabase_store.get_workspace(), kw.get("expected_workspace"))) or True)

    supabase_store.set_runtime_supabase_config("https://x.supabase.co", "sb_key", "default")
    supabase_store.schedule_snapshot_upload("creator_reup", lambda: b"default-db-bytes", delay_sec=0.15)

    # Switch immediately to user_abc before 0.15s timer fires
    supabase_store.set_runtime_supabase_config("https://x.supabase.co", "sb_key", "user_abc")
    time.sleep(0.25)

    # Any upload must ONLY have targeted "default" before switch, NEVER leaked into "user_abc"
    assert all(ws != "user_abc" for (_n, ws, _exp) in uploaded)
    supabase_store.clear_runtime_supabase_config()


def test_creator_parser_accepts_href_extraction_batch_limit():
    import json
    from creator_reup.parser import parse_creator_crawl_payload

    payload = {
        "schema_version": "1.1",
        "platform": "douyin",
        "crawl_id": "ccr_20261215_1240_douyin_magic_ase_partial",
        "creator": {
            "creator_id": "MS4wLjABAAAA_D8tjQSCHJMYAFYBz1TAzLT_QymRwpeGw9jRddoZ4t4",
            "display_name": "魔术师阿瑟",
            "profile_url": "https://www.douyin.com/user/MS4wLjABAAAA_D8tjQSCHJMYAFYBz1TAzLT_QymRwpeGw9jRddoZ4t4",
        },
        "crawl": {"method": "browser_grid_filtered_10k", "stop_reason": "href_extraction_batch_limit"},
        "stats": {"grid_total": 10, "qualified_in_file": 1},
        "items": [{
            "video_id": "7570662966863315427",
            "video_url": "https://www.douyin.com/video/7570662966863315427",
            "creator_id": "MS4wLjABAAAA_D8tjQSCHJMYAFYBz1TAzLT_QymRwpeGw9jRddoZ4t4",
            "content_type": "video",
            "title": "Test magic",
            "likes_approx": 50200,
            "likes_display": "50.2K",
            "render_order": 1,
        }],
    }
    res = parse_creator_crawl_payload(json.dumps(payload).encode("utf-8"))
    assert res["stop_reason"] == "href_extraction_batch_limit"
    assert res["creators"][0]["creator_name"] == "魔术师阿瑟"
    assert len(res["items"]) == 1
