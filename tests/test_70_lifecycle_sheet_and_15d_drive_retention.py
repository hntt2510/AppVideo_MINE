"""Tests for Sheet Lịch đăng parsing, Drive 15d pending_only retention, verify_drive_file_alive,
creator_rendered_tombstones pruning/re-import blocking, and status-aware reup_work cleanup."""

from __future__ import annotations

import io
import json
import os
import sys
import time
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import gdrive_uploader
import sheet_lifecycle_sync
import storage_cleaner
import video_lifecycle_store
from creator_reup.storage import CreatorReupStore


def _build_mock_xlsx_bytes() -> bytes:
    """Build a minimal valid .xlsx containing tab `Lịch đăng` (sheet7.xml) with hyperlinks."""
    buf = io.BytesIO()
    workbook_xml = """<?xml version="1.0" encoding="UTF-8"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
          xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="Tổng quan" sheetId="1" r:id="rId1"/>
    <sheet name="Lịch đăng" sheetId="7" r:id="rId7"/>
  </sheets>
</workbook>"""
    wb_rels_xml = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId7" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet7.xml"/>
</Relationships>"""
    shared_strings = [
        "STT", "Page", "Video (Drive)", "Caption", "Giờ hẹn đăng", "Trạng thái", "Link bài đã đăng", "Giờ đã đăng", "Ghi chú",
        "Ngon Như Mẹ Nấu", "vid_pub_1", "Cap 1", "15/12 10:00", "Đã đăng", "https://facebook.com/reel/111", "15/12 10:05", "",
        "Game Thủ", "vid_pend_fresh", "Cap 2", "20/12 09:00", "Chờ đăng", "", "", "",
        "Sao Nó", "vid_del_1", "Cap 3", "10/12 08:00", "Đã xóa", "", "", "",
    ]
    ss_items = "".join(f"<si><t>{s}</t></si>" for s in shared_strings)
    ss_xml = f'<?xml version="1.0" encoding="UTF-8"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">{ss_items}</sst>'

    sheet7_xml = """<?xml version="1.0" encoding="UTF-8"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
           xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheetData>
    <row r="1">
      <c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>2</v></c>
      <c r="D1" t="s"><v>3</v></c><c r="E1" t="s"><v>4</v></c><c r="F1" t="s"><v>5</v></c>
      <c r="G1" t="s"><v>6</v></c><c r="H1" t="s"><v>7</v></c><c r="I1" t="s"><v>8</v></c>
    </row>
    <row r="2">
      <c r="A2"><v>1</v></c><c r="B2" t="s"><v>9</v></c><c r="C2" t="s"><v>10</v></c>
      <c r="D2" t="s"><v>11</v></c><c r="E2" t="s"><v>12</v></c><c r="F2" t="s"><v>13</v></c>
      <c r="G2" t="s"><v>14</v></c><c r="H2" t="s"><v>15</v></c><c r="I2" t="s"><v>16</v></c>
    </row>
    <row r="3">
      <c r="A3"><v>2</v></c><c r="B3" t="s"><v>17</v></c><c r="C3" t="s"><v>18</v></c>
      <c r="D3" t="s"><v>19</v></c><c r="E3" t="s"><v>20</v></c><c r="F3" t="s"><v>21</v></c>
      <c r="G3" t="s"><v>22</v></c><c r="H3" t="s"><v>23</v></c><c r="I3" t="s"><v>24</v></c>
    </row>
    <row r="4">
      <c r="A4"><v>3</v></c><c r="B4" t="s"><v>25</v></c><c r="C4" t="s"><v>26</v></c>
      <c r="D4" t="s"><v>27</v></c><c r="E4" t="s"><v>28</v></c><c r="F4" t="s"><v>29</v></c>
      <c r="G4" t="s"><v>30</v></c><c r="H4" t="s"><v>31</v></c><c r="I4" t="s"><v>32</v></c>
    </row>
  </sheetData>
  <hyperlinks>
    <hyperlink ref="C2" r:id="h1"/>
    <hyperlink ref="C3" r:id="h2"/>
    <hyperlink ref="C4" r:id="h3"/>
  </hyperlinks>
</worksheet>"""
    s7_rels = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="h1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="https://drive.google.com/drive/folders/FOLDER_PUB_00000001"/>
  <Relationship Id="h2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="https://drive.google.com/drive/folders/FOLDER_PEND_0000002"/>
  <Relationship Id="h3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="https://drive.google.com/drive/folders/FOLDER_DEL_00000003"/>
</Relationships>"""

    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml)
        zf.writestr("xl/sharedStrings.xml", ss_xml)
        zf.writestr("xl/worksheets/sheet1.xml", "<worksheet xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'><sheetData/></worksheet>")
        zf.writestr("xl/worksheets/sheet7.xml", sheet7_xml)
        zf.writestr("xl/worksheets/_rels/sheet7.xml.rels", s7_rels)
    return buf.getvalue()


def test_parse_lich_dang_xlsx_bytes():
    rows = sheet_lifecycle_sync.parse_lich_dang_xlsx_bytes(_build_mock_xlsx_bytes())
    assert len(rows) == 3
    assert rows[0]["sheet_status"] == "Đã đăng"
    assert rows[0]["drive_folder_id"] == "FOLDER_PUB_00000001"
    assert rows[0]["reel_url"] == "https://facebook.com/reel/111"
    assert rows[1]["sheet_status"] == "Chờ đăng"
    assert rows[1]["drive_folder_id"] == "FOLDER_PEND_0000002"
    assert rows[2]["sheet_status"] == "Đã xóa"
    assert rows[2]["drive_folder_id"] == "FOLDER_DEL_00000003"


def test_verify_drive_file_alive_gates_24h_deletion(tmp_path):
    final_dir = tmp_path / "final"
    vid_dir = final_dir / "reup" / "page_a" / "vid_old"
    vid_dir.mkdir(parents=True)
    mp4 = vid_dir / "vid_old.mp4"
    mp4.write_bytes(b"mp4data" * 100)
    (vid_dir / "drive_meta.json").write_text(json.dumps({"driveFileId": "df_123"}), encoding="utf-8")
    old_ts = time.time() - 30 * 3600
    os.utime(mp4, (old_ts, old_ts))

    # Case 1: Drive says trashed/dead -> MUST KEEP local MP4
    r1 = storage_cleaner.cleanup_uploaded_local_mp4s(
        final_dir,
        retention_mode="keep_24h",
        verify_drive_fn=lambda fid: {"alive": False, "trashed": True},
    )
    assert r1["deleted_files"] == []
    assert r1["skipped_unverified"] == ["vid_old.mp4"]
    assert mp4.is_file()

    # Case 2: Drive check raises network error -> MUST KEEP local MP4
    def _boom(fid):
        raise RuntimeError("network down")

    r2 = storage_cleaner.cleanup_uploaded_local_mp4s(
        final_dir,
        retention_mode="keep_24h",
        verify_drive_fn=_boom,
    )
    assert r2["deleted_files"] == []
    assert mp4.is_file()

    # Case 3: Drive confirms alive -> deletes local MP4 safely
    r3 = storage_cleaner.cleanup_uploaded_local_mp4s(
        final_dir,
        retention_mode="keep_24h",
        verify_drive_fn=lambda fid: {"alive": True, "trashed": False},
    )
    assert r3["deleted_files"] == ["vid_old.mp4"]
    assert not mp4.exists()


def test_drive_15d_pending_only_policy_and_tombstone_first(tmp_path):
    final_dir = tmp_path / "final"
    reup_work = tmp_path / "reup_work"
    pub_local = final_dir / "reup" / "ngon" / "vid_pub_1"
    pub_local.mkdir(parents=True)
    (pub_local / "vid_pub_1.mp4").write_bytes(b"pub")
    (pub_local / "meta.json").write_text(json.dumps({"creator_video_key": "douyin:111111111111", "title": "Pub 1"}), encoding="utf-8")
    (pub_local / "drive_meta.json").write_text(json.dumps({"driveFileId": "f1", "driveVideoFolderId": "FOLDER_PUB_00000001"}), encoding="utf-8")

    # Local pending bundle (missing key -> unrecoverable)
    nokey_local = final_dir / "reup" / "san" / "vid_nokey"
    nokey_local.mkdir(parents=True)
    (nokey_local / "vid_nokey.mp4").write_bytes(b"nokey")

    # Local reup_work dirs (incl. one expired >7d done job)
    for name, st in (("j_done", "done"), ("j_done_old", "done"), ("j_cancel", "cancelled"), ("j_fail", "failed"), ("j_active", "rendering")):
        d = reup_work / name
        d.mkdir(parents=True)
        (d / "job.json").write_text(json.dumps({"status": st}), encoding="utf-8")
        (d / "temp.bin").write_bytes(b"x" * 1024)
    old_done_ts = time.time() - 10 * 86400
    os.utime(reup_work / "j_done_old" / "job.json", (old_done_ts, old_done_ts))
    orphan = reup_work / "j_orphan"
    orphan.mkdir(parents=True)
    old_ts = time.time() - 3600
    os.utime(orphan, (old_ts, old_ts))

    now_ts = time.time()
    # Build Drive bundles: 1 published, 1 pending fresh (2d), 1 pending expired (20d), 1 sheet-deleted, 1 missing key (3d)
    sheet_rows = sheet_lifecycle_sync.parse_lich_dang_xlsx_bytes(_build_mock_xlsx_bytes())
    iso_2d = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts - 2 * 86400))
    iso_20d = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts - 20 * 86400))
    iso_3d = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts - 3 * 86400))
    drive_bundles = [
        {"stage": "approved", "folder_id": "FOLDER_PUB_00000001", "folder_name": "vid_pub_1", "created_time": iso_2d, "has_mp4": True, "has_meta": True, "has_caption": True, "has_thumbnail": True, "mp4_file_id": "m1", "meta_file_id": "mt1", "files": []},
        {"stage": "approved", "folder_id": "FOLDER_PEND_0000002", "folder_name": "vid_pend_fresh", "created_time": iso_2d, "has_mp4": True, "has_meta": True, "has_caption": True, "has_thumbnail": True, "mp4_file_id": "m2", "meta_file_id": "mt2", "files": []},
        {"stage": "approved", "folder_id": "FOLDER_EXP_00000004", "folder_name": "vid_pend_20d", "created_time": iso_20d, "has_mp4": True, "has_meta": True, "has_caption": True, "has_thumbnail": True, "mp4_file_id": "m4", "meta_file_id": "mt4", "files": []},
        {"stage": "approved", "folder_id": "FOLDER_DEL_00000003", "folder_name": "vid_del_1", "created_time": iso_2d, "has_mp4": True, "has_meta": True, "has_caption": True, "has_thumbnail": True, "mp4_file_id": "m3", "meta_file_id": "mt3", "files": []},
        {"stage": "approved", "folder_id": "FOLDER_NOKEY_000005", "folder_name": "1612202601", "created_time": iso_3d, "has_mp4": True, "has_meta": True, "has_caption": True, "has_thumbnail": True, "mp4_file_id": "m5", "meta_file_id": "mt5", "files": []},
    ]
    meta_map = {
        "mt2": {"creator_video_key": "douyin:222222222222", "title": "Fresh"},
        "mt4": {"creator_video_key": "douyin:444444444444", "title": "Expired 20d"},
        "mt5": {"title": "Threads legacy without key", "source": "threads"},
    }
    plan = sheet_lifecycle_sync.build_lifecycle_cleanup_plan(
        final_dir=final_dir,
        reup_work_dir=reup_work,
        sheet_rows=sheet_rows,
        drive_bundles=drive_bundles,
        drive_retention_days=15,
        drive_retention_scope="pending_only",
        now_ts=now_ts,
        drive_meta_fetcher=lambda mid: meta_map.get(mid),
    )

    assert [x["folder_id"] for x in plan["trash_published"]] == ["FOLDER_PUB_00000001"]
    assert [x["folder_id"] for x in plan["trash_sheet_deleted"]] == ["FOLDER_DEL_00000003"]
    assert [x["folder_id"] for x in plan["trash_expired_pending_15d"]] == ["FOLDER_EXP_00000004"]
    assert [x["folder_id"] for x in plan["trash_unrecoverable_missing_key"]] == ["FOLDER_NOKEY_000005"]
    assert [x["folder_id"] for x in plan["keep_pending"]] == ["FOLDER_PEND_0000002"]

    events = []
    store = CreatorReupStore(data_dir=str(tmp_path / "cr"), output_dir=str(tmp_path))

    def _trash_spy(fid):
        # Tombstone MUST already be written to video_lifecycle_registry.json BEFORE trash runs!
        vlc = video_lifecycle_store.get_all_dedup_tombstones(tmp_path / "video_lifecycle_registry.json", sync_db=False)
        assert "douyin:111111111111" in vlc["video_keys"]
        assert "douyin:444444444444" in vlc["video_keys"]
        events.append(fid)
        return {"trashed": True, "file_id": fid}

    exec_res = sheet_lifecycle_sync.execute_lifecycle_cleanup_plan(
        plan,
        final_dir=final_dir,
        reup_work_dir=reup_work,
        dry_run=False,
        creator_store=store,
        backup_dir=tmp_path / "backup",
        sync_db=False,
        trash_fn=_trash_spy,
    )
    assert exec_res["drive_trashed"] == 4
    assert set(events) == {"FOLDER_PUB_00000001", "FOLDER_DEL_00000003", "FOLDER_EXP_00000004", "FOLDER_NOKEY_000005"}
    assert not pub_local.exists()
    assert not nokey_local.exists()
    assert (reup_work / "j_done" / "job.json").is_file()
    assert not (reup_work / "j_done" / "temp.bin").exists()
    assert not (reup_work / "j_done_old").exists()
    assert not (reup_work / "j_cancel").exists()
    assert not (reup_work / "j_orphan").exists()
    assert (reup_work / "j_fail").is_dir()
    assert (reup_work / "j_active").is_dir()


def test_creator_tombstones_prune_and_block_reimport(tmp_path):
    store = CreatorReupStore(data_dir=str(tmp_path / "cr"), output_dir=str(tmp_path))
    payload = {
        "schema_version": "1.1",
        "platform": "douyin",
        "creator": {"creator_id": "cid_t1", "creator_name": "Test", "profile_url": "https://www.douyin.com/user/cid_t1"},
        "crawl": {"crawl_id": "ccr_t1", "crawled_at": "2026-12-19T00:00:00Z", "stop_reason": "profile_exhausted"},
        "stats": {"listed_count": 2, "qualified_count": 2, "target_count": 2, "stop_reason": "profile_exhausted"},
        "items": [
            {"video_id": "7800000000000000001", "video_url": "https://www.douyin.com/video/7800000000000000001", "creator_id": "cid_t1", "title": "V1", "likes_approx": 50000, "duration_seconds": 30},
            {"video_id": "7800000000000000002", "video_url": "https://www.douyin.com/video/7800000000000000002", "creator_id": "cid_t1", "title": "V2", "likes_approx": 50000, "duration_seconds": 30},
        ],
    }
    res1 = store.ingest_creator_json(raw_payload=payload, allow_standalone_manual=True, target_profile_slug="page_x")
    assert res1["videos_inserted"] == 2

    # Marking V1 as rendered prunes it from creator_videos completely while keeping tombstone
    pruned = store.mark_video_processed_by_source(video_key="douyin:7800000000000000001")
    assert pruned == 1
    assert [v["video_key"] for v in store.query_videos(dedup_status="all")] == ["douyin:7800000000000000002"]
    assert any(t["video_key"] == "douyin:7800000000000000001" for t in store.list_tombstones())

    # Re-importing the same JSON MUST skip V1 via tombstone (not re-insert!)
    res2 = store.ingest_creator_json(
        raw_payload=payload,
        allow_standalone_manual=True,
        target_profile_slug="page_x",
        replace_existing=True,
    )
    assert res2["skipped_tombstones"] == 1
    assert [v["video_key"] for v in store.query_videos(dedup_status="all")] == ["douyin:7800000000000000002"]

    # Explicit unlock removes tombstone so re-import inserts V1 again
    store.reset_video_dedup_status(["douyin:7800000000000000001"])
    res3 = store.ingest_creator_json(
        raw_payload=payload,
        allow_standalone_manual=True,
        target_profile_slug="page_x",
        replace_existing=True,
    )
    assert res3["skipped_tombstones"] == 0
    assert {v["video_key"] for v in store.query_videos(dedup_status="all")} == {
        "douyin:7800000000000000001",
        "douyin:7800000000000000002",
    }


def test_drive_prefs_persist_15d_retention(tmp_path):
    final_dir = tmp_path / "final"
    saved = gdrive_uploader.save_drive_prefs(
        final_dir,
        {"auto_upload": True, "retention_mode": "keep_24h", "drive_retention_days": 15, "drive_retention_scope": "pending_only"},
    )
    assert saved["drive_retention_days"] == 15
    assert saved["drive_retention_scope"] == "pending_only"
    loaded = gdrive_uploader.load_drive_prefs(final_dir)
    assert loaded["drive_retention_days"] == 15
    assert loaded["drive_retention_scope"] == "pending_only"
    assert loaded["lifecycle_sheet_id"] == gdrive_uploader.DEFAULT_LIFECYCLE_SHEET_ID
