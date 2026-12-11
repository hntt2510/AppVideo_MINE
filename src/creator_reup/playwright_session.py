"""Shared Playwright BrowserContext session manager for isolated per-crawl cookie injection."""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional


class PlaywrightSessionManager:
    """Manage an isolated Playwright Chromium BrowserContext with injected cookies for a single crawl.

    - Each crawl receives its own BrowserContext (never shared across creators or platforms).
    - Cookies are injected before navigating and cleared when the context closes.
    - Supports manual user verification pause if CAPTCHA / login challenge appears (never auto-solves WAF).
    """

    DEFAULT_USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    def __init__(
        self,
        *,
        cookies: List[Dict[str, Any]],
        platform: str,
        headless: bool = True,
        user_agent: Optional[str] = None,
        playwright_factory: Optional[Callable[[], Any]] = None,
        timeout_ms: int = 30000,
        storage_state: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.cookies = list(cookies or [])
        self.platform = str(platform or "").strip().lower()
        self.headless = bool(headless)
        self._explicit_user_agent = user_agent
        self.user_agent = user_agent or self.DEFAULT_USER_AGENT
        self._playwright_factory = playwright_factory
        self.timeout_ms = int(timeout_ms or 30000)
        self.storage_state = storage_state
        self._pw_cm: Any = None
        self._pw: Any = None
        self._browser: Any = None
        self.context: Any = None
        self.page: Any = None

    def __enter__(self) -> "PlaywrightSessionManager":
        if self._playwright_factory is not None:
            self._pw_cm = self._playwright_factory()
        else:
            from playwright.sync_api import sync_playwright
            self._pw_cm = sync_playwright()
        self._pw = self._pw_cm.__enter__()
        launch_args = ["--disable-blink-features=AutomationControlled", "--no-sandbox"]
        launched_channel: Optional[str] = None
        if self._playwright_factory is not None:
            self._browser = self._pw.chromium.launch(headless=self.headless)
        else:
            self._browser = None
            for channel in ("chrome", "msedge", None):
                try:
                    kwargs: Dict[str, Any] = {"headless": self.headless, "args": launch_args}
                    if channel:
                        kwargs["channel"] = channel
                    self._browser = self._pw.chromium.launch(**kwargs)
                    launched_channel = channel
                    break
                except Exception:
                    continue
            if self._browser is None:
                self._browser = self._pw.chromium.launch(headless=self.headless)

        ctx_kwargs: Dict[str, Any] = {
            "viewport": {"width": 1280, "height": 900},
            "locale": "zh-CN",
        }
        # Native Chrome/Edge sends its authentic User-Agent matching Sec-CH-UA & TLS fingerprint (avoids Douyin 403 WAF).
        if self._explicit_user_agent is not None or self._playwright_factory is not None or launched_channel not in ("chrome", "msedge"):
            ctx_kwargs["user_agent"] = self.user_agent
        if self._playwright_factory is None:
            ctx_kwargs["timezone_id"] = "Asia/Shanghai"
            if self.storage_state:
                ctx_kwargs["storage_state"] = self.storage_state
        self.context = self._browser.new_context(**ctx_kwargs)
        if hasattr(self.context, "add_init_script"):
            try:
                self.context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
                )
            except Exception:
                pass
        if self.cookies:
            self.context.add_cookies(self.cookies)
        self.page = self.context.new_page()
        if hasattr(self.page, "set_default_timeout"):
            self.page.set_default_timeout(self.timeout_ms)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        for obj, method in (
            (self.page, "close"),
            (self.context, "clear_cookies"),
            (self.context, "close"),
            (self._browser, "close"),
        ):
            if obj is not None and hasattr(obj, method):
                try:
                    getattr(obj, method)()
                except Exception:
                    pass
        if self._pw_cm is not None:
            try:
                self._pw_cm.__exit__(exc_type, exc_val, exc_tb)
            except Exception:
                pass
        self.page = None
        self.context = None
        self._browser = None
        self._pw = None
        self._pw_cm = None

    def wait_for_manual_verification(
        self,
        check_fn: Callable[[Any], bool],
        *,
        timeout_seconds: float = 120.0,
        poll_interval: float = 1.5,
    ) -> bool:
        """Pause crawl and allow user to complete CAPTCHA/verification manually in visible browser."""
        if self.page is None:
            return False
        deadline = time.monotonic() + max(1.0, float(timeout_seconds))
        while time.monotonic() < deadline:
            try:
                if check_fn(self.page):
                    return True
            except Exception:
                pass
            time.sleep(poll_interval)
        return False
