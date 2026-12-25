from __future__ import annotations

import _isolate  # noqa: F401
import asyncio
import html
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from viajante.consent import (
    CONSENT_FILE,
    CONSENT_MAX_AGE_SECONDS,
    GOOGLE_COOKIES_FILE_ENV,
    clear_session_cookies_keep_consent,
    is_reject_form,
    load_google_cookie_seed,
    persist_google_cookie_seed,
    restore_consent_cookies,
    save_browser_rejection,
    save_consent_cookies,
    seed_socs_cookie,
)
from viajante.google_flights import ChromeSweepClient, SweepHttpResponse, _consent_form_url
from viajante.google_hotels import GoogleHotelsSource, HotelsBlocked
from viajante.page_filter import filter_page

NOW = 1_800_000_000.0
SCRIPT_ONLY = "https://consent.google.com/c/o?continue=https://www.google.com/travel/flights"
FORMS = "https://consent.google.com/ml?continue=https://www.google.com/travel/flights&gl=ES"
INTERSTITIAL = "https://consent.google.com/m?continue=https://www.google.com/travel/flights"
RESULTS = "https://www.google.com/travel/flights?tfs=x"


class FakeCookies:
    """Stands in for the curl_cffi cookie jar: set() and a .jar of cookie records."""

    def __init__(self) -> None:
        self.jar: list[SimpleNamespace] = []

    def set(self, name: str, value: str, domain: str = "", path: str = "/") -> None:
        self.jar.append(
            SimpleNamespace(name=name, value=value, domain=domain, path=path, expires=None)
        )


def _form(set_eom: str, set_sc: str) -> str:
    return (
        '<form action="https://consent.google.com/save">'
        f'<input name="set_eom" value="{set_eom}"><input name="set_sc" value="{set_sc}">'
        f'<input name="continue" value="{RESULTS}"></form>'
    )


class _Response(SimpleNamespace):
    pass


class _ConsentSession:
    """Serves the consent interstitial until a form is posted, then the results page."""

    def __init__(self, server_cookies: list[tuple[str, str, str]]) -> None:
        self.cookies = FakeCookies()
        self._server_cookies = server_cookies
        self.posts: list[str] = []

    async def post(self, url: str, **_: object) -> _Response:
        self.posts.append(url)
        for name, value, domain in self._server_cookies:
            self.cookies.set(name, value, domain=domain)
        return _Response(url=RESULTS, text="")


def _script_only_page(target: str) -> str:
    """The page Google serves first since 2026-12: buttons, no form, a no-script way out."""
    return (
        '<html><head><noscript><meta http-equiv="refresh" '
        f"content=\"0;URL='{html.escape(target)}'\"></noscript></head>"
        '<body><button aria-label="Reject all">Reject all</button></body></html>'
    )


class _ScriptOnlySession(_ConsentSession):
    """Every page is the interstitial until the reject form behind ``FORMS`` is posted."""

    def __init__(self, target: str = FORMS) -> None:
        super().__init__([("SOCS", "reject-value", ".google.com")])
        self.target = target
        self.gets: list[str] = []

    async def get(self, url: str, **_: object) -> _Response:
        self.gets.append(url)
        # Let the whole batch send before the first one is answered.
        for _turn in range(20):
            await asyncio.sleep(0)
        if url.startswith("https://consent.google.com/ml"):
            return _Response(url=url, text=_form("true", "false"), status_code=200)
        if self.posts:
            return _Response(url=url, text="results", status_code=200, headers={})
        return _Response(url=SCRIPT_ONLY, text=_script_only_page(self.target), status_code=200)


class ConsentStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self._env = patch.dict(os.environ, {"VIAJANTE_STATE_DIR": self._dir.name})
        self._env.start()
        self.path = Path(self._dir.name) / CONSENT_FILE

    def tearDown(self) -> None:
        self._env.stop()
        self._dir.cleanup()

    def _write(self, payload: object) -> None:
        self.path.write_text(json.dumps(payload), encoding="utf-8")

    def _cookie(self, name: str = "SOCS", **overrides: object) -> dict[str, object]:
        record: dict[str, object] = {
            "name": name,
            "value": "reject-value",
            "domain": ".google.com",
            "path": "/",
            "expires": None,
        }
        record.update(overrides)
        return record

    def test_reject_form_is_recognised_and_accept_form_is_not(self) -> None:
        self.assertTrue(is_reject_form({"set_eom": "true", "set_sc": "false"}))
        self.assertFalse(is_reject_form({"set_eom": "true", "set_sc": "true"}))
        self.assertFalse(is_reject_form({"set_sc": "true"}))

    def test_browser_rejection_requires_google_return_and_only_keeps_socs(self) -> None:
        jar = [self._cookie(expires=NOW + 90), self._cookie(name="SID", expires=NOW + 90)]
        page = SimpleNamespace(url=INTERSTITIAL, context=SimpleNamespace(cookies=lambda: jar))
        with patch("viajante.consent.time.time", return_value=NOW):
            self.assertEqual(save_browser_rejection(page), 0)
            page.url = RESULTS
            self.assertEqual(save_browser_rejection(page), 1)
        self.assertEqual(json.loads(self.path.read_text())["cookies"], [jar[0]])

    def test_save_keeps_only_the_consent_cookie(self) -> None:
        session = SimpleNamespace(cookies=FakeCookies())
        session.cookies.set("SOCS", "v1", domain=".google.com")
        session.cookies.set("__Secure-ENID", "v2", domain=".google.com")
        session.cookies.set("CONSENT", "v3", domain="consent.google.com")
        session.cookies.set("tracker", "v4", domain="ads.example.net")
        session.cookies.set("SOCS", "v5", domain="evil-google.com")

        self.assertEqual(save_consent_cookies(session, now=NOW), 1)

        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["stored_at"], NOW)
        self.assertEqual([(c["name"], c["value"]) for c in saved["cookies"]], [("SOCS", "v1")])

    def test_restore_sets_saved_cookies_on_a_fresh_session(self) -> None:
        self._write({"stored_at": NOW, "cookies": [self._cookie()]})
        session = SimpleNamespace(cookies=FakeCookies())

        self.assertEqual(restore_consent_cookies(session, now=NOW + 60), 1)
        self.assertEqual(session.cookies.jar[0].name, "SOCS")
        self.assertEqual(session.cookies.jar[0].domain, ".google.com")

    def test_restore_ignores_missing_corrupt_stale_expired_and_foreign_entries(self) -> None:
        session = SimpleNamespace(cookies=FakeCookies())
        self.assertEqual(restore_consent_cookies(session, now=NOW), 0)

        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(restore_consent_cookies(session, now=NOW), 0)

        self._write({"stored_at": NOW, "cookies": [self._cookie()]})
        too_old = NOW + CONSENT_MAX_AGE_SECONDS + 1
        self.assertEqual(restore_consent_cookies(session, now=too_old), 0)

        self._write(
            {
                "stored_at": NOW,
                "cookies": [
                    self._cookie(expires=NOW - 10),
                    self._cookie(domain="ads.example.net"),
                    self._cookie(domain="evil-google.com"),
                    self._cookie(value=None),
                    self._cookie("__Secure-ENID"),
                    self._cookie(),
                ],
            }
        )
        self.assertEqual(restore_consent_cookies(session, now=NOW), 1)
        self.assertEqual(
            [(c.name, c.domain) for c in session.cookies.jar], [("SOCS", ".google.com")]
        )

    def test_a_corrupt_stored_at_is_unreadable(self) -> None:
        # Past float range, NaN and inf (json accepts all three), and a stamp in the future.
        cases = {
            "past float range": 10**400,
            "nan": float("nan"),
            "inf": float("inf"),
            "future": NOW + 2 * CONSENT_MAX_AGE_SECONDS,
        }
        for label, stored_at in cases.items():
            with self.subTest(label):
                self._write({"stored_at": stored_at, "cookies": [self._cookie()]})
                session = SimpleNamespace(cookies=FakeCookies())
                self.assertEqual(restore_consent_cookies(session, now=NOW), 0)
                self.assertEqual(session.cookies.jar, [])

    def test_save_failure_is_not_fatal(self) -> None:
        session = SimpleNamespace(cookies=FakeCookies())
        session.cookies.set("SOCS", "v1", domain=".google.com")
        with patch("viajante.consent.write_json_atomic", side_effect=OSError("disk full")):
            self.assertEqual(save_consent_cookies(session, now=NOW), 0)

    def test_a_later_interstitial_is_dismissed_again(self) -> None:
        reject_page = _Response(url=INTERSTITIAL, text=_form(set_eom="true", set_sc="false"))
        client = ChromeSweepClient.__new__(ChromeSweepClient)
        client._consent_lock = asyncio.Lock()
        client._session = _ConsentSession([("SOCS", "reject-value", ".google.com")])
        with patch("viajante.consent.time") as clock:
            clock.time.return_value = NOW
            self.assertTrue(asyncio.run(client._dismiss_consent(reject_page, timeout=5)))
            self.assertTrue(asyncio.run(client._dismiss_consent(reject_page, timeout=5)))
        # The first dismissal does not cover a second interstitial later in the process.
        self.assertEqual(len(client._session.posts), 2)

    def test_declined_consent_is_persisted_and_reused_by_a_new_client(self) -> None:
        reject_page = _Response(url=INTERSTITIAL, text=_form(set_eom="true", set_sc="false"))
        client = ChromeSweepClient.__new__(ChromeSweepClient)
        client._consent_lock = asyncio.Lock()
        client._session = _ConsentSession([("SOCS", "reject-value", ".google.com")])

        with patch("viajante.consent.time") as clock:
            clock.time.return_value = NOW
            self.assertTrue(asyncio.run(client._dismiss_consent(reject_page, timeout=5)))
        self.assertEqual(client._session.posts, ["https://consent.google.com/save"])
        self.assertTrue(self.path.exists())

        # A new process restores the cookie and never sees the interstitial.
        fresh = SimpleNamespace(cookies=FakeCookies())
        self.assertEqual(restore_consent_cookies(fresh, now=NOW), 1)
        self.assertEqual(fresh.cookies.jar[0].value, "reject-value")

    def test_accepted_consent_is_never_persisted(self) -> None:
        accept_page = _Response(url=INTERSTITIAL, text=_form(set_eom="true", set_sc="true"))
        client = ChromeSweepClient.__new__(ChromeSweepClient)
        client._consent_lock = asyncio.Lock()
        client._session = _ConsentSession([("SOCS", "accept-value", ".google.com")])

        self.assertTrue(asyncio.run(client._dismiss_consent(accept_page, timeout=5)))
        self.assertFalse(self.path.exists())

    def _client(self, session: _ConsentSession) -> ChromeSweepClient:
        client = ChromeSweepClient.__new__(ChromeSweepClient)
        client._consent_lock = asyncio.Lock()
        client._session = session
        client._proxied = False
        return client

    def test_script_only_page_is_declined_through_its_no_script_link(self) -> None:
        session = _ScriptOnlySession()
        client = self._client(session)
        with patch("viajante.consent.time") as clock:
            clock.time.return_value = NOW
            out = asyncio.run(client._exchange(lambda: session.get(RESULTS), 5))
        self.assertEqual(out.text, "results")
        self.assertEqual(session.gets, [RESULTS, FORMS, RESULTS])
        self.assertEqual(session.posts, ["https://consent.google.com/save"])
        self.assertTrue(self.path.exists())

    def test_a_batch_declines_the_script_only_page_once(self) -> None:
        session = _ScriptOnlySession()
        client = self._client(session)

        async def batch() -> list:
            return await asyncio.gather(
                *(client._exchange(lambda: session.get(RESULTS), 5) for _ in range(8))
            )

        with patch("viajante.consent.time") as clock:
            clock.time.return_value = NOW
            answers = asyncio.run(batch())
        self.assertEqual([answer.text for answer in answers], ["results"] * 8)
        self.assertEqual(session.gets.count(FORMS), 1)
        self.assertEqual(len(session.posts), 1)

    def test_no_script_link_to_another_host_is_not_followed(self) -> None:
        for target in ("https://example.net/ml", "http://consent.google.com/ml", "/ml:x@evil.net"):
            session = _ScriptOnlySession(target)
            client = self._client(session)
            page = asyncio.run(session.get(RESULTS))
            session.gets.clear()
            if target.startswith("/"):
                # A relative link stays on the consent host.
                self.assertEqual(
                    _consent_form_url(page.text, SCRIPT_ONLY), "https://consent.google.com" + target
                )
                continue
            self.assertFalse(asyncio.run(client._dismiss_consent(page, timeout=5)))
            self.assertEqual((session.gets, session.posts), ([], []))

    def test_hotels_report_a_stuck_cookie_page_as_blocked(self) -> None:
        page = SweepHttpResponse(200, _script_only_page(FORMS), SCRIPT_ONLY)
        with self.assertRaisesRegex(HotelsBlocked, "cookies"):
            GoogleHotelsSource._page(page, "https://www.google.com/travel/search")

    def test_no_script_link_survives_the_page_filter(self) -> None:
        page = filter_page(_script_only_page(FORMS).encode()).decode()
        self.assertEqual(_consent_form_url(page, SCRIPT_ONLY), FORMS)
        self.assertIsNone(_consent_form_url(page, RESULTS))


class SocsSeedAndClearTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self._env = patch.dict(os.environ, {"VIAJANTE_STATE_DIR": self._dir.name})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._dir.cleanup()

    def test_seed_is_sent_only_when_supplied_and_never_persisted(self) -> None:
        session = SimpleNamespace(cookies=FakeCookies())
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VIAJANTE_SOCS_COOKIE", None)
            self.assertFalse(seed_socs_cookie(session))
        with patch.dict(os.environ, {"VIAJANTE_SOCS_COOKIE": "seed-value"}):
            self.assertTrue(seed_socs_cookie(session))
        self.assertEqual(
            [(c.name, c.value, c.domain) for c in session.cookies.jar],
            [("SOCS", "seed-value", ".google.com")],
        )
        self.assertFalse((Path(self._dir.name) / CONSENT_FILE).exists())

    def test_malformed_seed_fails_loudly(self) -> None:
        session = SimpleNamespace(cookies=FakeCookies())
        with patch.dict(os.environ, {"VIAJANTE_SOCS_COOKIE": "a; b"}):
            with self.assertRaisesRegex(ValueError, "VIAJANTE_SOCS_COOKIE"):
                seed_socs_cookie(session)

    def test_clear_keeps_only_google_socs_and_reapplies_seed(self) -> None:
        session = SimpleNamespace(cookies=FakeCookies())
        session.cookies.set("SOCS", "reject-value", domain=".google.com")
        session.cookies.set("NID", "identifier", domain=".google.com")
        session.cookies.set("SOCS", "foreign", domain="evil-google.com")
        with patch.dict(os.environ, {"VIAJANTE_SOCS_COOKIE": "seed-value"}):
            self.assertEqual(clear_session_cookies_keep_consent(session), 2)
        self.assertEqual(
            [(c.name, c.value) for c in session.cookies.jar],
            [("SOCS", "reject-value"), ("SOCS", "seed-value")],
        )


class GoogleCookieSeedTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "google-cookies.json"

    def tearDown(self) -> None:
        self._dir.cleanup()

    def _write(self, payload: object) -> None:
        self.path.write_text(json.dumps(payload), encoding="utf-8")

    def test_unset_env_is_noop_default_unchanged(self) -> None:
        session = SimpleNamespace(cookies=FakeCookies())
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(GOOGLE_COOKIES_FILE_ENV, None)
            self.assertEqual(load_google_cookie_seed(session), 0)
            self.assertEqual(persist_google_cookie_seed(session), 0)
        self.assertEqual(session.cookies.jar, [])

    def test_load_storage_state_filters_domains_and_expired(self) -> None:
        self._write(
            {
                "cookies": [
                    {"name": "SOCS", "value": "s", "domain": ".google.com", "path": "/"},
                    {
                        "name": "__Secure-ENID",
                        "value": "e",
                        "domain": ".google.com",
                        "path": "/",
                        "expires": NOW + 1000,
                    },
                    {"name": "OTZ", "value": "o", "domain": "www.google.com", "path": "/"},
                    {"name": "X", "value": "x", "domain": "evil-google.com", "path": "/"},
                    {
                        "name": "OLD",
                        "value": "old",
                        "domain": ".google.com",
                        "path": "/",
                        "expires": NOW - 1,
                    },
                ],
                "origins": [],
            }
        )
        session = SimpleNamespace(cookies=FakeCookies())
        with patch.dict(os.environ, {GOOGLE_COOKIES_FILE_ENV: str(self.path)}):
            self.assertEqual(load_google_cookie_seed(session, now=NOW), 3)
        self.assertEqual(
            [c.name for c in session.cookies.jar], ["SOCS", "__Secure-ENID", "OTZ"]
        )

    def test_load_bare_list(self) -> None:
        self._write([{"name": "SOCS", "value": "s", "domain": ".google.com"}])
        session = SimpleNamespace(cookies=FakeCookies())
        with patch.dict(os.environ, {GOOGLE_COOKIES_FILE_ENV: str(self.path)}):
            self.assertEqual(load_google_cookie_seed(session), 1)

    def test_bad_file_fails_loudly_without_values(self) -> None:
        session = SimpleNamespace(cookies=FakeCookies())
        with patch.dict(os.environ, {GOOGLE_COOKIES_FILE_ENV: str(self.path)}):
            with self.assertRaisesRegex(ValueError, GOOGLE_COOKIES_FILE_ENV):
                load_google_cookie_seed(session)  # missing file
            self.path.write_text("{not json", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "not valid JSON"):
                load_google_cookie_seed(session)
            self._write({"cookies": [{"name": "SOCS", "domain": ".google.com"}]})
            with self.assertRaisesRegex(ValueError, "without a value") as caught:
                load_google_cookie_seed(session)
            self.assertNotIn("secret", str(caught.exception))
            self._write({"cookies": [{"name": "X", "value": "v", "domain": "example.com"}]})
            with self.assertRaisesRegex(ValueError, "no usable Google cookies"):
                load_google_cookie_seed(session)

    def test_persist_roundtrip_0600(self) -> None:
        self._write([{"name": "SOCS", "value": "s", "domain": ".google.com"}])
        session = SimpleNamespace(cookies=FakeCookies())
        with patch.dict(os.environ, {GOOGLE_COOKIES_FILE_ENV: str(self.path)}):
            load_google_cookie_seed(session)
            session.cookies.set("__Secure-ENID", "rotated", domain=".google.com")
            session.cookies.set("X", "x", domain="example.com")
            self.assertEqual(persist_google_cookie_seed(session), 2)
        self.assertEqual(oct(self.path.stat().st_mode & 0o777), "0o600")
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(
            [(c["name"], c["value"]) for c in payload["cookies"]],
            [("SOCS", "s"), ("__Secure-ENID", "rotated")],
        )
        fresh = SimpleNamespace(cookies=FakeCookies())
        with patch.dict(os.environ, {GOOGLE_COOKIES_FILE_ENV: str(self.path)}):
            self.assertEqual(load_google_cookie_seed(fresh), 2)


if __name__ == "__main__":
    unittest.main()
