"""Lazy Chromium session shared by Google Flights and Booking.com."""

from __future__ import annotations

import atexit
import contextlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Optional, cast
from urllib.parse import unquote, urlsplit

if TYPE_CHECKING:  # the browser extra is optional; nothing here imports it at runtime
    from playwright.sync_api import Browser, BrowserContext, Page, Playwright

BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})
PROFILE_DIR_ENV = "VIAJANTE_BROWSER_PROFILE_DIR"
HEADED_ENV = "VIAJANTE_BROWSER_HEADED"
CHANNEL_ENV = "VIAJANTE_BROWSER_CHANNEL"
EXECUTABLE_ENV = "VIAJANTE_BROWSER_EXECUTABLE"
TIMEZONE_ENV = "VIAJANTE_BROWSER_TIMEZONE"
USER_AGENT_ENV = "VIAJANTE_BROWSER_USER_AGENT"
DEFAULT_TIMEZONE = "Europe/Tallinn"


class BrowserProfileLocked(RuntimeError):
    """The persistent browser profile is already in use by another Chrome."""


def browser_profile_dir(state_dir: Path) -> Path:
    raw = os.environ.get(PROFILE_DIR_ENV, "").strip()
    return Path(raw).expanduser() if raw else state_dir / "browser-profile"


def browser_headed() -> bool:
    return os.environ.get(HEADED_ENV, "").strip().casefold() in {"1", "true", "yes"}


def browser_channel() -> Optional[str]:
    """Playwright channel, e.g. "chrome" for installed Google Chrome.

    Real Chrome carries window.chrome, plugins and a non-headless UA that
    the bundled headless shell lacks; preferred for Google when installed.
    """
    return os.environ.get(CHANNEL_ENV, "").strip() or None


def browser_executable_path() -> Optional[str]:
    return os.environ.get(EXECUTABLE_ENV, "").strip() or None


def browser_timezone() -> str:
    return os.environ.get(TIMEZONE_ENV, "").strip() or DEFAULT_TIMEZONE


def browser_user_agent() -> Optional[str]:
    return os.environ.get(USER_AGENT_ENV, "").strip() or None


def env_config_kwargs() -> dict[str, object]:
    """Channel/executable/timezone from env, for BrowserSessionConfig sites."""
    return {
        "channel": browser_channel(),
        "executable_path": browser_executable_path(),
        "timezone_id": browser_timezone(),
    }


def sanitize_user_agent(ua: str) -> str:
    """Drop the HeadlessChrome token, keeping version/platform consistent."""
    return ua.replace("HeadlessChrome/", "Chrome/")


def launch_args() -> list[str]:
    """Flags that remove automation tells without JS patching.

    AutomationControlled off hides navigator.webdriver at the source;
    ANGLE default prefers a real GPU where one exists (a VPS without GPU
    still falls back to SwiftShader — documented, not disguised).
    """
    return [
        "--disable-blink-features=AutomationControlled",
        "--no-first-run",
        "--no-default-browser-check",
        "--use-gl=angle",
        "--use-angle=default",
    ]


def launch_options(config: "BrowserSessionConfig") -> dict[str, object]:
    options: dict[str, object] = {
        "headless": not config.headed,
        "args": launch_args(),
        "ignore_default_args": ["--enable-automation"],
    }
    if config.channel:
        options["channel"] = config.channel
    if config.executable_path:
        options["executable_path"] = config.executable_path
    if config.proxy:
        options["proxy"] = _playwright_proxy(config.proxy)
    return options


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
    profile_dir: Optional[Path] = None
    headed: bool = False
    channel: Optional[str] = None
    executable_path: Optional[str] = None
    timezone_id: Optional[str] = None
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

    def _context_options(self, user_agent: Optional[str]) -> dict[str, object]:
        options: dict[str, object] = {
            "locale": self._config.locale,
            "timezone_id": self._config.timezone_id or browser_timezone(),
            # No granted permissions: notifications/geolocation stay at the
            # profile default instead of contradicting page-visible state.
            "permissions": [],
        }
        if self._config.viewport is not None:
            options["viewport"] = dict(self._config.viewport)
        if user_agent is not None:
            options["user_agent"] = user_agent
        return options

    def _probe_user_agent(self, context: BrowserContext) -> str:
        page = context.new_page()
        try:
            return str(page.evaluate("() => navigator.userAgent"))
        except Exception:
            return ""
        finally:
            with contextlib.suppress(Exception):
                page.close()

    def _start(self) -> None:
        playwright = _sync_playwright().start()
        self._pw = playwright
        if self._config.profile_dir is not None:
            self._start_persistent(playwright)
            return
        browser = playwright.chromium.launch(**cast(Any, launch_options(self._config)))
        self._browser = browser
        user_agent = self._config.user_agent or browser_user_agent()
        context = browser.new_context(
            storage_state=str(self._state_path) if self._state_path.exists() else None,
            **self._context_options(user_agent),
        )
        if user_agent is None:
            ua = self._probe_user_agent(context)
            if "HeadlessChrome/" in ua:
                context.close()
                context = browser.new_context(
                    storage_state=str(self._state_path) if self._state_path.exists() else None,
                    **self._context_options(sanitize_user_agent(ua)),
                )
        context.route("**/*", self._block_heavy_resources)
        self._context = context

    def _launch_persistent(
        self, playwright: Playwright, user_agent: Optional[str]
    ) -> BrowserContext:
        profile = self._config.profile_dir
        assert profile is not None
        try:
            merged = {**launch_options(self._config), **self._context_options(user_agent)}
            return playwright.chromium.launch_persistent_context(
                str(profile), **cast(Any, merged)
            )
        except Exception as exc:
            text = str(exc).casefold()
            markers = (
                "singletonlock",
                "processsingleton",
                "user data directory",
                "profile is in use",
                "already in use",
            )
            if any(m in text for m in markers):
                raise BrowserProfileLocked(
                    f"browser profile is in use: {profile} — close the Chrome "
                    "using this profile first, then retry"
                ) from exc
            raise

    def _start_persistent(self, playwright: Playwright) -> None:
        profile = self._config.profile_dir
        assert profile is not None
        fresh = not (profile / "Default").exists()
        profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        with contextlib.suppress(OSError):
            profile.chmod(0o700)
        user_agent = self._config.user_agent or browser_user_agent()
        context = self._launch_persistent(playwright, user_agent)
        if user_agent is None:
            ua = self._probe_user_agent(context)
            if "HeadlessChrome/" in ua:
                context.close()
                context = self._launch_persistent(playwright, sanitize_user_agent(ua))
        if fresh and self._state_path.exists():
            # One-time migration: seed a fresh profile from the legacy
            # storage_state file; afterwards the profile owns the cookies.
            with contextlib.suppress(Exception):
                state = json.loads(self._state_path.read_text(encoding="utf-8"))
                cookies = state.get("cookies") if isinstance(state, dict) else None
                if cookies:
                    context.add_cookies(cookies)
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


FINGERPRINT_JS = """async () => {
  const gl = document.createElement('canvas').getContext('webgl');
  const ext = gl && gl.getExtension('WEBGL_debug_renderer_info');
  const perm = async (name) => {
    try { return (await navigator.permissions.query({name})).state; }
    catch (e) { return 'error'; }
  };
  return {
    user_agent: navigator.userAgent,
    webdriver: navigator.webdriver,
    window_chrome: typeof window.chrome !== 'undefined',
    plugins: navigator.plugins.length,
    languages: navigator.languages,
    brands: (navigator.userAgentData && navigator.userAgentData.brands) || null,
    platform: navigator.userAgentData ? navigator.userAgentData.platform : navigator.platform,
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    webgl_renderer: ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : null,
    notification_permission: (typeof Notification !== 'undefined') ? Notification.permission : null,
    permissions: {
      notifications: await perm('notifications'),
      geolocation: await perm('geolocation'),
    },
  };
}"""


def fingerprint_report(page: "Page") -> dict[str, object]:
    """Evaluate automation tells on the current page (no network needed)."""
    return dict(page.evaluate(FINGERPRINT_JS))


def format_fingerprint_report(report: Mapping[str, object]) -> str:
    lines = ["browser fingerprint:"]
    for key in (
        "user_agent", "webdriver", "window_chrome", "plugins", "languages",
        "brands", "platform", "timezone", "webgl_renderer",
        "notification_permission", "permissions",
    ):
        lines.append(f"  {key}: {report.get(key)}")
    ua = str(report.get("user_agent") or "")
    tells = []
    if "HeadlessChrome" in ua:
        tells.append("HeadlessChrome UA")
    if report.get("webdriver"):
        tells.append("navigator.webdriver")
    if not report.get("window_chrome"):
        tells.append("window.chrome missing")
    renderer = str(report.get("webgl_renderer") or "")
    if "SwiftShader" in renderer or "Software" in renderer:
        tells.append("software WebGL renderer")
    lines.append("  tells: " + (", ".join(tells) if tells else "none of the checked ones"))
    return "\n".join(lines)
