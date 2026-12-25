from __future__ import annotations

import _isolate  # noqa: F401
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from viajante import browser
from viajante.browser import (
    BrowserProfileLocked,
    BrowserSessionConfig,
    ChromiumSession,
    browser_headed,
    browser_profile_dir,
)


class FakeContext:
    def __init__(self):
        self.cookies_added = None

    def route(self, pattern, handler):
        pass

    def add_cookies(self, cookies):
        self.cookies_added = cookies

    def new_page(self):
        return object()

    def storage_state(self, path=None):
        Path(path).write_text('{"cookies": []}')

    def close(self):
        pass


class FakeChromium:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    def launch_persistent_context(self, profile, **options):
        self.calls.append((profile, options))
        if self.fail:
            raise RuntimeError(self.fail)
        return FakeContext()


class FakePlaywright:
    def __init__(self, chromium):
        self.chromium = chromium

    def start(self):
        return self

    def stop(self):
        pass


class BrowserProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _config(self, **kw):
        return BrowserSessionConfig(
            state_filename="pw_state_google.json",
            locale="en-US",
            html_lang="en",
            currency="EUR",
            profile_dir=self.dir / "profile",
            **kw,
        )

    def _session(self, fake, **kw):
        patcher = patch.object(browser, "_sync_playwright", lambda: FakePlaywright(fake))
        patcher.start()
        self.addCleanup(patcher.stop)
        return ChromiumSession(self.dir, self._config(**kw))

    def test_persistent_context_options_and_perms(self):
        fake = FakeChromium()
        session = self._session(fake)
        session.new_page()
        profile, options = fake.calls[0]
        self.assertEqual(profile, str(self.dir / "profile"))
        self.assertIs(options["headless"], True)
        self.assertEqual(stat.S_IMODE((self.dir / "profile").stat().st_mode), 0o700)
        session.close()

    def test_headed_flag(self):
        fake = FakeChromium()
        session = self._session(fake, headed=True)
        session.new_page()
        self.assertIs(fake.calls[0][1]["headless"], False)
        session.close()

    def test_profile_lock_loud_error(self):
        fake = FakeChromium(fail="Failed to create a ProcessSingleton for your profile")
        session = self._session(fake)
        with self.assertRaisesRegex(BrowserProfileLocked, "close the Chrome"):
            session.new_page()

    def test_fresh_profile_seeded_from_legacy_state(self):
        (self.dir / "pw_state_google.json").write_text(
            '{"cookies": [{"name": "SOCS", "value": "x",'
            ' "domain": ".google.com", "path": "/"}]}'
        )
        session = self._session(FakeChromium())
        session.new_page()
        self.assertEqual(session._context.cookies_added[0]["name"], "SOCS")
        session.close()

    def test_env_resolution(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VIAJANTE_BROWSER_PROFILE_DIR", None)
            self.assertEqual(browser_profile_dir(self.dir), self.dir / "browser-profile")
            os.environ["VIAJANTE_BROWSER_PROFILE_DIR"] = "/tmp/chrome-viajante"
            self.assertEqual(browser_profile_dir(self.dir), Path("/tmp/chrome-viajante"))
            os.environ["VIAJANTE_BROWSER_HEADED"] = "1"
            self.assertTrue(browser_headed())
            os.environ["VIAJANTE_BROWSER_HEADED"] = "0"
            self.assertFalse(browser_headed())


if __name__ == "__main__":
    unittest.main()
