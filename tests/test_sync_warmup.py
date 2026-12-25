from __future__ import annotations

import _isolate  # noqa: F401
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from viajante.browser import BrowserSessionConfig, ChromiumSession
from viajante.google_flights import (
    GoogleFlightsBlocked,
    GoogleFlightsMarkupError,
    SweepHttpResponse,
)
from viajante.google_flights_detail import (
    BrowserWarmupUnavailable,
    _evaluate,
    _goto_settled,
    _is_sync_url,
    warm_google_search,
)
from viajante.google_flights_public import PublicGoogleFlightsHttpSource
from viajante.models import FlightQuery

FUTURE = date.today() + timedelta(days=60)
QUERY = FlightQuery("TLL", "HEL", FUTURE)


class _SyncPage:
    """Fake page that starts on /sgsync and navigates away when waited on."""

    def __init__(self, *, completes: bool = True, destroy_first: int = 0) -> None:
        self.url = "https://www.google.com/sgsync?continue=x"
        self.completes = completes
        self.destroy_first = destroy_first
        self.evaluates = 0
        self.waits = 0
        self.closed = False

    def goto(self, url, **_kwargs) -> None:
        self.url = "https://www.google.com/sgsync?continue=x"

    def wait_for_url(self, predicate, *, timeout: int) -> None:
        self.waits += 1
        if self.completes:
            self.url = "https://www.google.com/travel/flights/search?tfs=x"
            assert predicate(self.url)
        else:
            raise TimeoutError("wait_for_url timed out")

    def wait_for_load_state(self, _state, *, timeout: int) -> None:
        return None

    def evaluate(self, script, arg=None):
        self.evaluates += 1
        if self.evaluates <= self.destroy_first:
            # Navigation destroys the context mid-evaluate, then settles.
            self.url = "https://www.google.com/travel/flights/search?tfs=x"
            raise Exception(
                "Page.evaluate: Execution context was destroyed, "
                "most likely because of a navigation"
            )
        return "<main>fixture</main>"

    def on(self, _event, _handler) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class SyncNavigation(unittest.TestCase):
    def test_sync_url_detection(self) -> None:
        self.assertTrue(_is_sync_url("https://www.google.com/sgsync"))
        self.assertFalse(_is_sync_url("https://www.google.com/travel/flights"))
        self.assertFalse(_is_sync_url("https://example.com/sgsync"))

    def test_goto_waits_for_sync_to_complete(self) -> None:
        page = _SyncPage()
        _goto_settled(page, "https://www.google.com/travel/flights/search?tfs=x")
        self.assertIn("/travel/flights", page.url)
        self.assertEqual(page.waits, 1)

    def test_sync_that_never_completes_is_blocked_not_markup(self) -> None:
        page = _SyncPage(completes=False)
        with self.assertRaisesRegex(GoogleFlightsBlocked, "sync verification did not complete"):
            _goto_settled(page, "https://www.google.com/travel/flights/search?tfs=x")

    def test_evaluate_retries_after_context_destroyed(self) -> None:
        page = _SyncPage(destroy_first=1)
        page.url = "https://www.google.com/travel/flights/search?tfs=x"
        self.assertEqual(_evaluate(page, "() => 1"), "<main>fixture</main>")
        self.assertEqual(page.evaluates, 2)

    def test_evaluate_gives_up_bounded(self) -> None:
        page = _SyncPage(destroy_first=99)
        page.url = "https://www.google.com/travel/flights/search?tfs=x"
        with self.assertRaisesRegex(GoogleFlightsMarkupError, "kept navigating"):
            _evaluate(page, "() => 1")
        self.assertEqual(page.evaluates, 3)


class Warmup(unittest.TestCase):
    def test_warmup_persists_state_and_closes_page(self) -> None:
        page = _SyncPage()
        session = MagicMock()
        session.new_page.return_value = page
        self.assertTrue(
            warm_google_search(
                "https://www.google.com/travel/flights/search?tfs=x",
                currency="EUR",
                session=session,
            )
        )
        session.persist_state.assert_called_once()
        self.assertTrue(page.closed)

    def test_warmup_unavailable_without_browser_extra(self) -> None:
        with patch("viajante.google_flights_detail.playwright_available", return_value=False):
            with self.assertRaisesRegex(BrowserWarmupUnavailable, "viajante\\[browser\\]"):
                warm_google_search("https://www.google.com/travel/flights", currency="EUR")

    def test_state_file_is_0600_in_0700_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            session = ChromiumSession(
                state_dir,
                BrowserSessionConfig(
                    state_filename="pw_state_google.json",
                    locale="en-US",
                    html_lang="en",
                    currency="EUR",
                ),
            )
            context = MagicMock()
            context.storage_state.side_effect = lambda path: Path(path).write_text(
                '{"cookies": []}', encoding="utf-8"
            )
            session._context = context
            session.persist_state()
            self.assertEqual(state_dir.stat().st_mode & 0o777, 0o700)
            self.assertEqual((state_dir / "pw_state_google.json").stat().st_mode & 0o777, 0o600)


class _Pages:
    def __init__(self, page) -> None:
        self.page = page
        self.gets = 0

    def get(self, url, *, timeout):
        self.gets += 1
        return self.page(url)


class SweepFallback(unittest.TestCase):
    def _source(self, client) -> PublicGoogleFlightsHttpSource:
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client, sleep=lambda _: None)
        # Real transport would warm; injected-client tests opt in explicitly.
        source._warmup_enabled = True
        return source

    def test_sync_triggers_warmup_once_then_retry(self) -> None:
        sync = SweepHttpResponse(200, "<html></html>", "https://www.google.com/sgsync")
        client = _Pages(lambda _: sync)
        source = self._source(client)
        with patch("viajante.google_flights_detail.warm_google_search", return_value=True) as warm:
            with self.assertRaisesRegex(GoogleFlightsMarkupError, "sync page"):
                source.fetch(QUERY)
        warm.assert_called_once()
        self.assertEqual(client.gets, 2)

    def test_429_never_warms(self) -> None:
        limited = SweepHttpResponse(
            429,
            "<html></html>",
            "https://www.google.com/travel/flights/search",
            rate_limited=True,
        )
        client = _Pages(lambda _: limited)
        source = self._source(client)
        with patch("viajante.google_flights_detail.warm_google_search") as warm:
            with self.assertRaises(GoogleFlightsBlocked):
                source.fetch(QUERY)
        warm.assert_not_called()
        self.assertEqual(client.gets, 1)

    def test_unavailable_warmup_is_named_in_final_error(self) -> None:
        sync = SweepHttpResponse(200, "<html></html>", "https://www.google.com/sgsync")
        client = _Pages(lambda _: sync)
        source = self._source(client)
        with patch(
            "viajante.google_flights_detail.warm_google_search",
            side_effect=BrowserWarmupUnavailable("browser warm-up unavailable: no Chromium"),
        ):
            with self.assertRaisesRegex(
                GoogleFlightsMarkupError, "Browser warm-up did not complete.*no Chromium"
            ):
                source.fetch(QUERY)
        self.assertEqual(client.gets, 2)


if __name__ == "__main__":
    unittest.main()
