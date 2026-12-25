"""Lazy Chromium session shared by Google Flights and Booking.com."""

from __future__ import annotations

import atexit
import contextlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Mapping, Optional
from urllib.parse import unquote, urlsplit

if TYPE_CHECKING:  # the browser extra is optional; nothing here imports it at runtime
    from playwright.sync_api import Browser, BrowserContext, Page, Playwright

BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})


def _sync_playwright():
    # Detail-only: sweep must import this module without a Playwright install.
    from playwright.sync_api import sync_playwright

    return sync_playwright()


def playwright_available() -> bool:
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    return True


@dataclass(frozen=True)
class BrowserSessionConfig:
    state_filename: str
    locale: str
    html_lang: str
    currency: str = field(kw_only=True)
    country: Optional[str] = None
    viewport: Optional[Mapping[str, int]] = None
    user_agent: Optional[str] = None
    proxy: Optional[str] = None
    blocked_resource_types: Optional[frozenset[str]] = None

    def blocked_types(self) -> frozenset[str]:
        if self.blocked_resource_types is None:
            return BLOCKED_RESOURCE_TYPES
        return frozenset(self.blocked_resource_types)


def _playwright_proxy(proxy: str) -> dict[str, str]:
    """Split a ``scheme://[user:pass@]host:port`` proxy URL for Chromium launch."""
    parts = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
    server = f"{parts.scheme}://{parts.hostname or proxy}"
    if parts.port:
        server = f"{server}:{parts.port}"
    out = {"server": server}
    if parts.username:
        out["username"] = unquote(parts.username)
    if parts.password:
        out["password"] = unquote(parts.password)
    return out


class ChromiumSession:
    def __init__(self, state_dir: Path, config: BrowserSessionConfig) -> None:
        self._state_dir = state_dir
        self._config = config
        self._state_path = state_dir / config.state_filename
        self._pw: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._atexit_registered = False
        # A caller that proves the loaded state is no longer valid (for
        # example an expired seeded Booking session) clears this so the
        # anonymous state does not overwrite the seeded file on close.
        self.persist_state_on_close = True

    def new_page(self) -> Page:
        return self._ensure_context().new_page()

    def persist_state(self) -> None:
        """Write storage state now (warm-up), not only on close/reset."""
        self._persist_state()

    def reset(self) -> None:
        with contextlib.suppress(Exception):
            self._persist_state()
        self._teardown()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._persist_state()
        self._teardown()

    def _ensure_context(self) -> BrowserContext:
        if self._context is None:
            self._state_dir.mkdir(parents=True, exist_ok=True)
            try:
                self._start()
            except BaseException:
                self._teardown()
                raise
            if not self._atexit_registered:
                atexit.register(self.close)
                self._atexit_registered = True
        assert self._context is not None
        return self._context

    def _start(self) -> None:
        playwright = _sync_playwright().start()
        self._pw = playwright
        launch_options: dict[str, object] = {"headless": True}
        if self._config.proxy:
            launch_options["proxy"] = _playwright_proxy(self._config.proxy)
        browser = playwright.chromium.launch(**launch_options)
        self._browser = browser
        options: dict[str, object] = {
            "locale": self._config.locale,
            "storage_state": str(self._state_path) if self._state_path.exists() else None,
        }
        if self._config.viewport is not None:
            options["viewport"] = dict(self._config.viewport)
        if self._config.user_agent is not None:
            options["user_agent"] = self._config.user_agent
        context = browser.new_context(**options)
        context.route("**/*", self._block_heavy_resources)
        self._context = context

    def _block_heavy_resources(self, route) -> None:
        if route.request.resource_type in self._config.blocked_types():
            route.abort()
        else:
            route.continue_()

    def _persist_state(self) -> None:
        if self._context is None or not self.persist_state_on_close:
            return
        self._state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with contextlib.suppress(OSError):
            self._state_dir.chmod(0o700)
        temporary = self._state_path.with_suffix(".json.tmp")
        try:
            self._context.storage_state(path=str(temporary))
            with contextlib.suppress(OSError):
                temporary.chmod(0o600)
            os.replace(temporary, self._state_path)
            with contextlib.suppress(OSError):
                self._state_path.chmod(0o600)
        finally:
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()

    def _teardown(self) -> None:
        for handle in (self._context, self._browser):
            if handle is not None:
                with contextlib.suppress(Exception):
                    handle.close()
        if self._pw is not None:
            with contextlib.suppress(Exception):
                self._pw.stop()
        self._pw = self._browser = self._context = None
