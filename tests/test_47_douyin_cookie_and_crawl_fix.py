"""Tests for Douyin cookie deduplication/override, Playwright native UA, 403 recovery,
and /api/creator_reup/crawl_with_cookie auto-using saved platform cookies.
"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(SRC_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import app_ui
import reup_pipeline
from creator_reup.cookie_parser import parse_cookies_for_playwright
from creator_reup.douyin_collector import PlaywrightDouyinSource
from creator_reup.playwright_session import PlaywrightSessionManager


def test_cookie_parser_deduplicates_and_keeps_www_domain():
    raw = json.dumps([
        {"name": "ttwid", "value": "old_ttwid_value_12345", "domain": ".douyin.com", "path": "/"},
        {"name": "ttwid", "value": "new_ttwid_value_67890", "domain": ".douyin.com", "path": "/"},
        {"name": "sessionid", "value": "sess_abc_1234567", "domain": "douyin.com", "path": "/"},
        {"name": "device_web_cpu_core", "value": "8", "domain": "www.douyin.com", "path": "/"},
        {"name": "device_web_cpu_core", "value": "16", "domain": "www.douyin.com", "path": "/"},
    ])
    parsed = parse_cookies_for_playwright(raw, platform="douyin", require_auth_key=True)
    cookies = parsed["cookies"]
    by_key = {(c["domain"], c["name"]): c["value"] for c in cookies}
    assert by_key[(".douyin.com", "ttwid")] == "new_ttwid_value_67890"
    assert by_key[(".douyin.com", "sessionid")] == "sess_abc_1234567"
    assert ("www.douyin.com", "device_web_cpu_core") in by_key
    assert (".www.douyin.com", "device_web_cpu_core") not in by_key
    assert by_key[("www.douyin.com", "device_web_cpu_core")] == "16"
    assert len(cookies) == 3


def test_save_manual_cookies_deduplicates_and_replaces_platform(tmp_path):
    raw_dup = "\n".join([
        "# Netscape HTTP Cookie File",
        ".douyin.com\tTRUE\t/\tTRUE\t1999999999\tttwid\told_ttwid_00001",
        "www.douyin.com\tFALSE\t/\tTRUE\t1999999999\tdevice_web_cpu_core\t8",
        "www.douyin.com\tFALSE\t/\tTRUE\t1999999999\tdevice_web_cpu_core\t12",
        ".douyin.com\tTRUE\t/\tTRUE\t1999999999\tttwid\tnew_ttwid_99999",
    ])
    ck_file = tmp_path / "reup_cookies.txt"
    st = reup_pipeline.save_manual_cookies(raw_dup, cookies_path=str(ck_file))
    body = ck_file.read_text(encoding="utf-8")
    assert st["cookie_count"] == 2
    assert "old_ttwid_00001" not in body
    assert "new_ttwid_99999" in body
    assert body.count("device_web_cpu_core") == 1


def test_playwright_session_omits_ua_for_native_chrome(monkeypatch):
    captured_ctx = {}

    class _FakePage:
        def set_default_timeout(self, _ms):
            pass

        def close(self):
            pass

    class _FakeContext:
        def add_init_script(self, _s):
            pass

        def add_cookies(self, _c):
            pass

        def new_page(self):
            return _FakePage()

        def clear_cookies(self):
            pass

        def close(self):
            pass

    class _FakeBrowser:
        def new_context(self, **kwargs):
            captured_ctx.update(kwargs)
            return _FakeContext()

        def close(self):
            pass

    class _FakeChromium:
        def launch(self, **kwargs):
            if kwargs.get("channel") == "chrome":
                return _FakeBrowser()
            raise RuntimeError("only chrome")

    class _FakePw:
        chromium = _FakeChromium()

    class _FakePwCm:
        def __enter__(self):
            return _FakePw()

        def __exit__(self, *a):
            pass

    fake_sync_mod = types.SimpleNamespace(sync_playwright=lambda: _FakePwCm())
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_mod)

    with PlaywrightSessionManager(cookies=[], platform="douyin", headless=False):
        pass
    assert "user_agent" not in captured_ctx


def test_douyin_collector_clears_transient_403_after_200_aweme_post():
    handlers = {}

    class _Resp:
        def __init__(self, url, status, payload=None):
            self.url = url
            self.status = status
            self._payload = payload

        def json(self):
            return self._payload

    class _FakePage:
        url = "https://www.douyin.com/user/MS4wTest"

        def on(self, evt, fn):
            handlers[evt] = fn

        def goto(self, _u, wait_until=None):
            # Initial transient 403 followed by valid 200 post payload
            handlers["response"](_Resp("https://www.douyin.com/aweme/v1/web/aweme/post/?sec_user_id=1", 403))
            handlers["response"](_Resp(
                "https://www.douyin.com/aweme/v1/web/aweme/post/?sec_user_id=1",
                200,
                {"status_code": 0, "has_more": False, "aweme_list": [{"aweme_id": "7412345", "desc": "ok", "statistics": {"digg_count": 5000}}]},
            ))

        def inner_text(self, _sel):
            return "videos"

        def evaluate(self, _js):
            pass

        def set_default_timeout(self, _ms):
            pass

        def close(self):
            pass

    class _FakeContext:
        def add_init_script(self, _s):
            pass

        def add_cookies(self, _c):
            pass

        def new_page(self):
            return _FakePage()

        def clear_cookies(self):
            pass

        def close(self):
            pass

    class _FakeBrowser:
        def new_context(self, **_kw):
            return _FakeContext()

        def close(self):
            pass

    class _FakeChromium:
        def launch(self, **_kw):
            return _FakeBrowser()

    class _FakePw:
        chromium = _FakeChromium()

    class _FakePwCm:
        def __enter__(self):
            return _FakePw()

        def __exit__(self, *a):
            pass

    src = PlaywrightDouyinSource(playwright_factory=lambda: _FakePwCm())
    res = src.fetch_profile_and_posts(
        profile_url="https://www.douyin.com/user/MS4wTest",
        creator_id="MS4wTest",
        max_scrolls=1,
        cookies=[],
        headless=True,
        manual_verify_seconds=0,
    )
    assert res["stop_reason"] == "profile_exhausted"
    assert len(res["raw_posts"]) == 1


def test_crawl_with_cookie_auto_uses_saved_platform_cookie(tmp_path, monkeypatch):
    plat_file = tmp_path / "reup_cookies_douyin.txt"
    plat_file.write_text(".douyin.com\tTRUE\t/\tTRUE\t1999999999\tttwid\tsaved_fresh_ttwid_123456\n", encoding="utf-8")
    monkeypatch.setattr(reup_pipeline, "_platform_cookie_path", lambda plat: str(plat_file))
    monkeypatch.setattr(reup_pipeline, "REUP_MANUAL_COOKIES_PATH", str(tmp_path / "reup_cookies.txt"))

    seen = {}

    def _fake_run(store, *, profile_url, cookies_text, **kwargs):
        seen["cookies_text"] = cookies_text
        return {"creator_id": "MS4wTest", "stop_reason": "profile_exhausted", "blocked": False, "stats": {}, "ingest": {}, "summary": {}}

    monkeypatch.setattr(app_ui, "run_douyin_local_crawl", _fake_run)
    monkeypatch.setattr(app_ui, "get_creator_reup_runtime", lambda: {"store": object()})
    client = app_ui.app.test_client()
    resp = client.post(
        "/api/creator_reup/crawl_with_cookie",
        json={"profile_url": "https://www.douyin.com/user/MS4wTest", "cookies_text": ""},
    )
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True
    assert "saved_fresh_ttwid_123456" in seen["cookies_text"]
