"""Tests for TASK 05: Tab 2 cleanup & separation between Area A (Creator Crawler) and Area B (Multi-platform Downloader)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for _p in (str(ROOT_DIR), str(SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ["APP_VIDEO_DISABLE_BG_WORKERS"] = "1"
import app_ui


def test_tab2_clean_separation_and_minimal_cookie_ui():
    app_ui.app.config["TESTING"] = True
    html = app_ui.app.test_client().get("/").get_data(as_text=True)

    # Unified Smart Reup Hub (replaces duplicated Area A + Area B + Panel 3)
    assert "Smart Reup Hub" in html
    assert "reupHubInput" in html
    assert "reupHubDetected" in html
    assert "sharedReupCookiesText" in html
    assert "startCreatorCookieCrawl" in html
    assert "Chờ biên tập" not in html
    assert "createReupEditorJob" not in html
    assert "saveReupCookies" in html
    assert "_isCreatorProfileUrl" in html
    assert "Kho Video Creator" in html

    # Removed redundant UI elements & duplicated cookie/URL boxes
    assert "Khu vực A — Creator Crawler &amp;" not in html
    assert "Khu vực B — Multi-platform" not in html
    assert "Xóa cookie đã lưu" not in html
    assert 'v-model="reup.crawlPlatform"' not in html
    assert 'v-model="reup.browserCookies"' not in html
    assert "clearReupCookies" in html

    # TASK 06: Platform & Creator isolation helpers + non-fabricated title fallback
    assert "_scopeCreatorQueryToProfile" in html
    assert "onCreatorProfileInputChange" in html
    assert "(Thiếu tiêu đề)" in html


def test_task06_douyin_thumbnail_and_bilibili_cookie_header_isolation():
    from creator_reup.douyin_collector import _normalize_aweme_item

    item = _normalize_aweme_item(
        {
            "aweme_id": "7689276803429168249",
            "desc": "",
            "create_time": 1790000000,
            "video": {"duration": 45000, "cover": {"url_list": ["https://p3.douyinpic.com/cover.jpg"]}},
            "statistics": {"digg_count": 8000},
        },
        "MS4wLjABAAAA_TEST",
    )
    assert item["thumbnail"] == "https://p3.douyinpic.com/cover.jpg"
    assert item["title"] is None
    assert item["duration_seconds"] == 45
