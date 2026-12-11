"""Tests for Playwright Authenticated Media Downloader (Bilibili & Douyin) and reup_pipeline integration."""

from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(SRC_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from creator_reup import playwright_media_downloader as pmd
import reup_pipeline


def test_pick_bilibili_stream_prefers_avc_under_1080p_and_includes_backups():
    playinfo = {
        "data": {
            "timelength": 42000,
            "dash": {
                "video": [
                    {"id": 120, "height": 2160, "bandwidth": 9000, "codecs": "hev1", "codecid": 12, "baseUrl": "https://cdn/4k.m4s"},
                    {"id": 80, "height": 1080, "bandwidth": 4000, "codecs": "avc1.640028", "codecid": 7, "baseUrl": "https://cdn/1080avc.m4s", "backupUrl": ["https://cdn/1080avc_b.m4s"]},
                    {"id": 80, "height": 1080, "bandwidth": 5000, "codecs": "hev1", "codecid": 12, "baseUrl": "https://cdn/1080hevc.m4s"},
                ],
                "audio": [
                    {"id": 30216, "bandwidth": 64, "baseUrl": "https://cdn/a64.m4s"},
                    {"id": 30280, "bandwidth": 192, "baseUrl": "https://cdn/a192.m4s", "backupUrl": ["https://cdn/a192_b.m4s"]},
                ],
            },
        }
    }
    v_urls, a_urls, meta = pmd._pick_bilibili_stream(playinfo)
    assert v_urls[0] == "https://cdn/1080avc.m4s"
    assert "https://cdn/1080avc_b.m4s" in v_urls
    assert a_urls[0] == "https://cdn/a192.m4s"
    assert "https://cdn/a192_b.m4s" in a_urls
    assert meta["duration"] == 42


def test_pick_bilibili_stream_durl_fallback():
    playinfo = {
        "data": {
            "timelength": 15000,
            "durl": [{"url": "https://cdn/full.mp4", "backup_url": ["https://cdn/full_b.mp4"]}],
        }
    }
    v_urls, a_urls, meta = pmd._pick_bilibili_stream(playinfo)
    assert v_urls == ["https://cdn/full.mp4", "https://cdn/full_b.mp4"]
    assert a_urls == []
    assert meta["duration"] == 15


def test_extract_douyin_cdn_urls_removes_watermark_and_prioritizes_direct_cdn():
    aweme = {
        "video": {
            "play_addr": {
                "url_list": [
                    "https://www.douyin.com/aweme/v1/playwm/?video_id=123",
                    "https://v26-web.douyinvod.com/abc/playwm/video.mp4",
                    "https://v26-web.douyinvod.com/abc/playwm/video.mp4",
                ]
            },
            "bit_rate": [
                {
                    "bit_rate": 2500000,
                    "play_addr": {"url_list": ["https://v3-web.douyinvod.com/hd/play/video.mp4"]},
                }
            ],
        }
    }
    urls = pmd._extract_douyin_cdn_urls(aweme)
    assert all("playwm" not in u for u in urls)
    assert urls[0].startswith("https://v26-web.douyinvod.com")
    assert urls[-1].startswith("https://www.douyin.com/aweme/v1/play/")
    assert len(urls) == 3


class _FakeResponse:
    def __init__(self, payload: bytes, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.headers = {"Content-Length": str(len(payload))}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size: int = 65536):
        for i in range(0, len(self._payload), chunk_size):
            yield self._payload[i : i + chunk_size]


def _make_fake_playwright_factory(evaluate_value=None, title="Mock Video", response_url="", response_json=None):
    class _FakePage:
        def __init__(self):
            self._handlers = {}

        def set_default_timeout(self, ms):
            pass

        def on(self, event, fn):
            self._handlers[event] = fn

        def goto(self, url, **kwargs):
            if response_url and "response" in self._handlers:
                resp = SimpleNamespace(
                    url=response_url,
                    status=200,
                    json=lambda: response_json,
                )
                self._handlers["response"](resp)

        def reload(self, **kwargs):
            pass

        def evaluate(self, script):
            return evaluate_value

        def wait_for_timeout(self, ms):
            pass

        def title(self):
            return title

        def close(self):
            pass

    class _FakeContext:
        def __init__(self):
            self.added_cookies = []
            self.cleared = False

        def add_cookies(self, cookies):
            self.added_cookies.extend(cookies)

        def new_page(self):
            return _FakePage()

        def cookies(self):
            return self.added_cookies

        def clear_cookies(self):
            self.cleared = True

        def close(self):
            pass

    class _FakeBrowser:
        def new_context(self, **kwargs):
            return _FakeContext()

        def close(self):
            pass

    class _FakeCM:
        def __enter__(self):
            return SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kw: _FakeBrowser()))

        def __exit__(self, exc_type, exc_val, exc_tb):
            return False

    return lambda: _FakeCM()


def test_download_bilibili_with_playwright_merges_and_cleans_m4s(tmp_path, monkeypatch):
    work_dir = tmp_path / "bili_job"
    playinfo = {
        "data": {
            "timelength": 2000,
            "dash": {
                "video": [{"id": 80, "height": 720, "bandwidth": 1000, "codecid": 7, "baseUrl": "https://cdn/v.m4s"}],
                "audio": [{"id": 30280, "bandwidth": 128, "baseUrl": "https://cdn/a.m4s"}],
            },
        }
    }
    captured_headers = []

    def fake_http_get(url, headers=None, cookies=None, stream=True, timeout=60):
        captured_headers.append(dict(headers or {}))
        return _FakeResponse(b"0" * 16384)

    def fake_run(cmd, **kwargs):
        if "-show_streams" in cmd:
            return SimpleNamespace(
                returncode=0,
                stdout='{"format": {"duration": "2.0"}, "streams": [{"codec_type": "video", "width": 1280, "height": 720}, {"codec_type": "audio"}]}',
                stderr="",
            )
        # ffmpeg merge call: write output file (last arg)
        Path(cmd[-1]).write_bytes(b"mp4data" * 3000)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(pmd.shutil, "which", lambda name: name)

    res = pmd.download_bilibili_with_playwright(
        "https://www.bilibili.com/video/BV1s6AXz2EWQ",
        str(work_dir),
        custom_cookies="SESSDATA=secret_sess_val; bili_jct=secret_jct",
        playwright_factory=_make_fake_playwright_factory(evaluate_value=playinfo, title="Test Bili"),
        http_get=fake_http_get,
    )
    assert res["downloader"] == "playwright"
    assert res["width"] == 1280
    assert res["has_audio"] is True
    assert Path(res["video_path"]).exists()
    assert not (work_dir / "bilibili_video_part.m4s").exists()
    assert not (work_dir / "bilibili_audio_part.m4s").exists()
    assert captured_headers[0]["Range"] == "bytes=0-"
    assert "BV1s6AXz2EWQ" in captured_headers[0]["Referer"]


def test_reup_pipeline_bilibili_403_falls_back_to_playwright(tmp_path, monkeypatch):
    work_dir = tmp_path / "reup_bili_403"
    work_dir.mkdir(parents=True, exist_ok=True)
    expected_mp4 = work_dir / "source.mp4"

    class _FailProc:
        def __init__(self):
            self.returncode = 1
            self.stdout = io.StringIO("ERROR: [BiliBili] BV1s6AXz2EWQ: Unable to download webpage: HTTP Error 403: Forbidden\n")

        def poll(self):
            return 1

        def kill(self):
            pass

    monkeypatch.setattr(reup_pipeline.subprocess, "Popen", lambda *a, **kw: _FailProc())
    monkeypatch.setattr(reup_pipeline, "_build_ytdlp_auth_and_net_args", lambda *a, **kw: ["--cookies", "dummy.txt"])

    def fake_pw_bili(url, wdir, **kwargs):
        expected_mp4.write_bytes(b"mp4" * 5000)
        return {"video_path": str(expected_mp4), "duration": 10.0, "width": 1280, "height": 720, "has_audio": True, "downloader": "playwright"}

    monkeypatch.setattr(pmd, "download_bilibili_with_playwright", fake_pw_bili)

    out = reup_pipeline.download_video_from_url("https://www.bilibili.com/video/BV1s6AXz2EWQ", str(work_dir))
    assert out == str(expected_mp4)


def test_reup_pipeline_douyin_uses_playwright_primary(tmp_path, monkeypatch):
    work_dir = tmp_path / "reup_dy"
    work_dir.mkdir(parents=True, exist_ok=True)
    expected_mp4 = work_dir / "source.mp4"

    monkeypatch.setattr(reup_pipeline, "_build_ytdlp_auth_and_net_args", lambda *a, **kw: [])
    monkeypatch.setattr(
        pmd,
        "download_douyin_with_playwright",
        lambda url, wdir, **kwargs: (expected_mp4.write_bytes(b"dy" * 30000), {"video_path": str(expected_mp4), "downloader": "playwright"})[1],
    )
    monkeypatch.setattr(reup_pipeline.subprocess, "Popen", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("yt-dlp should not run when Playwright succeeds")))

    out = reup_pipeline.download_video_from_url("https://www.douyin.com/video/7644860524542315776", str(work_dir))
    assert out == str(expected_mp4)


def test_cookie_secret_not_leaked_in_playwright_error(tmp_path):
    secret = "SUPER_SECRET_COOKIE_VALUE_999"
    with pytest.raises(RuntimeError) as exc_info:
        pmd.download_bilibili_with_playwright(
            "https://www.bilibili.com/video/BV1s6AXz2EWQ",
            str(tmp_path / "leak_test"),
            custom_cookies=f"SESSDATA={secret}",
            timeout_sec=0.1,
            playwright_factory=_make_fake_playwright_factory(evaluate_value=None),
        )
    assert secret not in str(exc_info.value)


def test_douyin_dom_stream_filters_probe_and_downloads_ssr_video(tmp_path, monkeypatch):
    assert pmd._is_real_douyin_stream_url("https://lf-douyin-pc-web.douyinstatic.com/obj/douyin-pc-web/uuu_265.mp4") is False
    assert pmd._is_real_douyin_stream_url("https://v5-dy-ov-experiment.zjcdn.com/abc/video/tos/cn/tos-cn-ve-15/xyz/?__vid=7713045223508610338") is True

    fake_factory = _make_fake_playwright_factory(
        evaluate_value=[
            "https://lf-douyin-pc-web.douyinstatic.com/obj/douyin-pc-web/uuu_265.mp4",
            "https://www.douyin.com/aweme/v1/play/?video_id=123&__vid=7713045223508610338",
            "https://v5-dy-ov-experiment.zjcdn.com/abc/video/tos/cn/tos-cn-ve-15/xyz/?__vid=7713045223508610338",
        ],
        title="Test Douyin Video - 抖音",
    )

    seen_urls = []

    def fake_http_get(url, headers=None, cookies=None, stream=True, timeout=60):
        seen_urls.append(url)
        return _FakeResponse(b"mp4data" * 10000)

    monkeypatch.setattr(pmd.shutil, "which", lambda name: None)
    monkeypatch.setattr(pmd, "_resolve_ffprobe_exe", lambda ff=None: "nonexistent_ffprobe")

    res = pmd.download_douyin_with_playwright(
        "https://www.douyin.com/video/7713045223508610338",
        str(tmp_path / "dy_dom"),
        playwright_factory=fake_factory,
        http_get=fake_http_get,
    )
    assert seen_urls[0].startswith("https://v5-dy-ov-experiment.zjcdn.com/")
    assert res["title"] == "Test Douyin Video"
    assert Path(res["video_path"]).exists()


def test_douyin_goto_timeout_still_extracts_loaded_dom_streams(tmp_path, monkeypatch):
    cookie_file = tmp_path / "douyin_cookies.txt"
    cookie_file.write_text(".douyin.com\tTRUE\t/\tFALSE\t0\tsessionid\tvalid_long_session_token_9876543210\n", encoding="utf-8")
    monkeypatch.setattr(pmd, "load_platform_cookies_for_playwright", lambda *a, **kw: [{"name": "sessionid", "value": "valid_long_session_token_9876543210", "domain": ".douyin.com", "path": "/"}])
    monkeypatch.setattr(pmd, "load_platform_storage_state", lambda *a, **kw: None)
    monkeypatch.setattr(pmd, "resolve_short_url", lambda u: u)

    class _TimeoutPage:
        def set_default_timeout(self, ms):
            pass

        def on(self, event, fn):
            pass

        def goto(self, url, **kwargs):
            raise TimeoutError("Page.goto: Timeout 75000ms exceeded.")

        def reload(self, **kwargs):
            pass

        def evaluate(self, script):
            return ["https://v5-dy-ov-experiment.zjcdn.com/abc/video/tos/cn/tos-cn-ve-15/xyz/?__vid=7668610942380363042"]

        def wait_for_timeout(self, ms):
            pass

        def title(self):
            return "Recovered After Goto Timeout - 抖音"

        def close(self):
            pass

    class _FakeCtx:
        def add_cookies(self, cookies): pass
        def new_page(self): return _TimeoutPage()
        def cookies(self): return []
        def close(self): pass

    class _FakeBrowser:
        def new_context(self, **kwargs): return _FakeCtx()
        def close(self): pass

    class _FakePw:
        chromium = SimpleNamespace(launch=lambda **kw: _FakeBrowser())
        def __enter__(self): return self
        def __exit__(self, *a): pass

    monkeypatch.setattr(pmd.shutil, "which", lambda name: None)
    monkeypatch.setattr(pmd, "_resolve_ffprobe_exe", lambda ff=None: "nonexistent_ffprobe")

    logs = []
    res = pmd.download_douyin_with_playwright(
        "https://www.douyin.com/video/7668610942380363042",
        str(tmp_path / "dy_timeout"),
        playwright_factory=lambda: _FakePw(),
        http_get=lambda *a, **kw: _FakeResponse(b"mp4data" * 10000),
        log_cb=logs.append,
    )
    assert res["title"] == "Recovered After Goto Timeout"
    assert Path(res["video_path"]).exists()
    assert any("Page.goto quá thời gian" in m for m in logs)
