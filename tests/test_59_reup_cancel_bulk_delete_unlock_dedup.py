"""Regression tests ensuring cancelling or deleting unfinished Reup jobs
always unlocks Creator Reup dedup_status back to 'new'.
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
import reup_studio
from creator_reup.storage import CreatorReupStore


def _seed_creator_video(
    store: CreatorReupStore,
    *,
    video_key: str,
    dedup_status: str = "duplicate_in_queue",
    matched_job_id: str | None = None,
    job_id: str | None = None,
    job_status: str | None = None,
    target_profile_slug: str = "nghien_sach",
):
    sid = video_key.split(":", 1)[-1]
    url = f"https://www.douyin.com/video/{sid}"
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO creator_videos (
                video_key, source_platform, source_video_id, creator_key, creator_id,
                video_url, canonical_url, target_profile_slug,
                dedup_status, matched_job_id, first_seen_at, last_seen_at, raw_json
            ) VALUES (?, 'douyin', ?, 'douyin:creator_1', 'creator_1',
                      ?, ?, ?, ?, ?, '2026-12-11T00:00:00Z', '2026-12-11T00:00:00Z', '{}')
            """,
            (video_key, sid, url, url, target_profile_slug, dedup_status, matched_job_id),
        )
        if job_id and job_status:
            conn.execute(
                """
                INSERT INTO creator_reup_jobs (
                    job_id, video_key, source_platform, source_video_id,
                    source_url, canonical_url, status, created_at, updated_at
                ) VALUES (?, ?, 'douyin', ?, ?, ?, ?, '2026-12-11T00:00:00Z', '2026-12-11T00:00:00Z')
                """,
                (job_id, video_key, sid, url, url, job_status),
            )
        conn.commit()


def test_store_cancel_and_unlock_handles_null_matched_job_id_and_preserves_completed(tmp_path):
    store = CreatorReupStore(data_dir=str(tmp_path / "cr"))
    vk_null_match = "douyin:7600000000000000001"
    vk_running = "douyin:7600000000000000002"
    vk_done = "douyin:7600000000000000003"

    # Case 1: matched_job_id IS NULL while queued job exists -> cancel_unfinished_jobs must still unlock
    _seed_creator_video(
        store,
        video_key=vk_null_match,
        dedup_status="duplicate_in_queue",
        matched_job_id=None,
        job_id="crjob_null_match",
        job_status="queued",
    )
    cancelled_count = store.cancel_unfinished_jobs(["crjob_null_match"], reason="Hủy tất cả")
    assert cancelled_count == 1

    # Case 2: queued/running gets unlocked, whereas completed remains protected
    _seed_creator_video(
        store,
        video_key=vk_running,
        dedup_status="duplicate_in_queue",
        matched_job_id="crjob_running_1",
        job_id="crjob_running_1",
        job_status="running",
    )
    _seed_creator_video(
        store,
        video_key=vk_done,
        dedup_status="duplicate_processed",
        matched_job_id="crjob_done_1",
        job_id="crjob_done_1",
        job_status="completed",
    )

    res = store.unlock_and_cancel_jobs_by_video_keys(
        [vk_running, vk_done],
        reason="Xóa hàng đợi",
    )
    assert res["cancelled_jobs"] == 1
    assert res["unlocked_keys"] == [vk_running]

    with store._connect() as conn:
        statuses = {
            r["video_key"]: (r["dedup_status"], r["matched_job_id"])
            for r in conn.execute("SELECT video_key, dedup_status, matched_job_id FROM creator_videos").fetchall()
        }
        job_statuses = {
            r["job_id"]: r["status"]
            for r in conn.execute("SELECT job_id, status FROM creator_reup_jobs").fetchall()
        }

    assert statuses[vk_null_match] == ("new", None)
    assert statuses[vk_running] == ("new", None)
    assert statuses[vk_done] == ("duplicate_processed", "crjob_done_1")
    assert job_statuses["crjob_running_1"] == "cancelled"
    assert job_statuses["crjob_done_1"] == "completed"


def test_reup_studio_cancel_preparing_rendering_and_bulk_delete_unlock_keys(tmp_path, monkeypatch):
    work_root = tmp_path / "reup_jobs"
    work_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(reup_studio.job_store, "DEFAULT_REUP_WORK_DIR", work_root)

    j_prep = reup_studio.create_job(
        "https://www.douyin.com/video/7610000000000000001",
        creator_video_key="douyin:7610000000000000001",
    )
    reup_studio.update_job(j_prep["job_id"], {"status": "preparing", "progress": 35})

    j_rend = reup_studio.create_job(
        "https://www.douyin.com/video/7610000000000000002",
        creator_video_key="douyin:7610000000000000002",
    )
    reup_studio.update_job(j_rend["job_id"], {"status": "rendering", "progress": 70})

    j_done = reup_studio.create_job(
        "https://www.douyin.com/video/7610000000000000003",
        creator_video_key="douyin:7610000000000000003",
    )
    reup_studio.update_job(j_done["job_id"], {"status": "done", "progress": 100})

    cancelled_prep = reup_studio.cancel_job(j_prep["job_id"])
    assert cancelled_prep is not None and cancelled_prep["status"] == "cancelled"

    cancelled_rend = reup_studio.cancel_job(j_rend["job_id"])
    assert cancelled_rend is not None and cancelled_rend["status"] == "cancelled"

    del_res = reup_studio.bulk_delete_jobs([j_prep["job_id"], j_rend["job_id"], j_done["job_id"]])
    assert del_res["deleted_count"] == 3
    assert set(del_res["unlock_video_keys"]) == {
        "douyin:7610000000000000001",
        "douyin:7610000000000000002",
    }
    assert "douyin:7610000000000000003" not in del_res["unlock_video_keys"]


def test_flask_cancel_bulk_delete_and_single_delete_unlock_creator_dedup(tmp_path, monkeypatch):
    work_root = tmp_path / "reup_jobs"
    work_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(reup_studio.job_store, "DEFAULT_REUP_WORK_DIR", work_root)

    store = CreatorReupStore(data_dir=str(tmp_path / "cr"))
    monkeypatch.setattr(app_ui, "get_creator_reup_runtime", lambda: {"store": store})
    app_ui._creator_reup_cancelled_jobs.clear()

    vk1 = "douyin:7620000000000000001"
    vk2 = "douyin:7620000000000000002"
    vk3 = "douyin:7620000000000000003"

    _seed_creator_video(store, video_key=vk1, job_id="crjob_1", job_status="queued", matched_job_id="crjob_1")
    _seed_creator_video(store, video_key=vk2, job_id="crjob_2", job_status="running", matched_job_id=None)
    _seed_creator_video(store, video_key=vk3, job_id="crjob_3", job_status="queued", matched_job_id="crjob_3")

    s1 = reup_studio.create_job(
        "https://www.douyin.com/video/7620000000000000001",
        creator_video_key=vk1,
    )
    reup_studio.update_job(s1["job_id"], {"status": "preparing"})

    s2 = reup_studio.create_job(
        "https://www.douyin.com/video/7620000000000000002",
        creator_video_key=vk2,
    )
    reup_studio.update_job(s2["job_id"], {"status": "queued"})

    s3 = reup_studio.create_job(
        "https://www.douyin.com/video/7620000000000000003",
        creator_video_key=vk3,
    )
    reup_studio.update_job(s3["job_id"], {"status": "rendering"})

    client = app_ui.app.test_client()

    # 1. Cancel endpoint
    r_cancel = client.post(f"/api/reup/jobs/{s1['job_id']}/cancel")
    assert r_cancel.status_code == 200 and r_cancel.get_json()["success"] is True

    # 2. Bulk delete endpoint
    r_bulk = client.post("/api/reup/jobs/bulk_delete", json={"job_ids": [s2["job_id"]]})
    assert r_bulk.status_code == 200 and r_bulk.get_json()["deleted_count"] == 1

    # 3. Single DELETE endpoint
    r_del = client.delete(f"/api/reup/jobs/{s3['job_id']}")
    assert r_del.status_code == 200 and r_del.get_json()["success"] is True

    with store._connect() as conn:
        dedup_map = {
            r["video_key"]: r["dedup_status"]
            for r in conn.execute("SELECT video_key, dedup_status FROM creator_videos").fetchall()
        }
        job_map = {
            r["job_id"]: r["status"]
            for r in conn.execute("SELECT job_id, status FROM creator_reup_jobs").fetchall()
        }

    assert dedup_map == {vk1: "new", vk2: "new", vk3: "new"}
    assert job_map == {
        "crjob_1": "cancelled",
        "crjob_2": "cancelled",
        "crjob_3": "cancelled",
    }

    # Verify UI triggers loadCreatorCrawlerAll() after bulk delete & single delete
    app_ui_text = (ROOT_DIR / "app_ui.py").read_text(encoding="utf-8")
    bulk_start = app_ui_text.index("async bulkDeleteReupJobs()")
    del_start = app_ui_text.index("async deleteReupJob(jobId)")
    bulk_block = app_ui_text[bulk_start:del_start]
    del_block = app_ui_text[del_start:del_start + 1500]
    assert "this.loadCreatorCrawlerAll()" in bulk_block
    assert "this.loadCreatorCrawlerAll()" in del_block

    # Verify "Chọn trang này" selects all 'new' items visible on page regardless of passed_filter
    sel_start = app_ui_text.index("toggleSelectAllPassedCreatorVideos() {")
    sel_block = app_ui_text[sel_start:sel_start + 500]
    assert "v.passed_filter" not in sel_block
    assert "!v.dedup_status || v.dedup_status === 'new'" in sel_block
    assert "v-model.number=\"creatorCrawler.query.pageSize\"" in app_ui_text
