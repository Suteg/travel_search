import _isolate  # noqa: F401
import os
import unittest
from unittest import mock

from viajante.browser import (
    BrowserSessionConfig,
    browser_channel,
    browser_timezone,
    env_config_kwargs,
    format_fingerprint_report,
    launch_args,
    launch_options,
    sanitize_user_agent,
)


def _config(**kw):
    return BrowserSessionConfig(
        state_filename="s.json", locale="en-GB", html_lang="en",
        currency="EUR", **kw,
    )


class FingerprintTests(unittest.TestCase):
    def test_sanitize_ua(self):
        self.assertEqual(
            sanitize_user_agent("Mozilla HeadlessChrome/159.0 Safari"),
            "Mozilla Chrome/159.0 Safari",
        )

    def test_launch_args_hide_automation(self):
        args = launch_args()
        self.assertIn("--disable-blink-features=AutomationControlled", args)

    def test_launch_options_channel_and_no_automation_flag(self):
        opts = launch_options(_config(channel="chrome"))
        self.assertEqual(opts["channel"], "chrome")
        self.assertEqual(opts["ignore_default_args"], ["--enable-automation"])
        self.assertTrue(opts["headless"])

    def test_chrome_object_shim_is_guarded_and_shaped(self):
        from viajante.browser import CHROME_OBJECT_SHIM_JS

        self.assertIn("typeof window.chrome !== 'undefined'", CHROME_OBJECT_SHIM_JS)
        self.assertIn("loadTimes", CHROME_OBJECT_SHIM_JS)
        self.assertIn("csi", CHROME_OBJECT_SHIM_JS)

    def test_plugins_shim_is_guarded_and_has_chrome_pdf_entries(self):
        from viajante.browser import PLUGINS_SHIM_JS

        self.assertIn("navigator.plugins.length > 0", PLUGINS_SHIM_JS)
        self.assertIn("application/pdf", PLUGINS_SHIM_JS)
        self.assertIn("Chrome PDF Viewer", PLUGINS_SHIM_JS)

    def test_launch_options_channel_comes_only_from_config(self):
        self.assertNotIn("channel", launch_options(_config()))
        self.assertEqual(
            launch_options(_config(channel="chrome"))["channel"], "chrome"
        )

    def test_env_resolution(self):
        env = {
            "VIAJANTE_BROWSER_CHANNEL": "chrome",
            "VIAJANTE_BROWSER_TIMEZONE": "Europe/Tallinn",
        }
        with mock.patch.dict(os.environ, env):
            self.assertEqual(browser_channel(), "chrome")
            self.assertEqual(browser_timezone(), "Europe/Tallinn")
            self.assertEqual(env_config_kwargs()["channel"], "chrome")

    def test_format_report_tells(self):
        text = format_fingerprint_report({
            "user_agent": "HeadlessChrome/159", "webdriver": True,
            "window_chrome": False, "webgl_renderer": "SwiftShader",
        })
        self.assertIn("HeadlessChrome UA", text)
        self.assertIn("navigator.webdriver", text)
        clean = format_fingerprint_report({
            "user_agent": "Chrome/159", "webdriver": False,
            "window_chrome": True, "webgl_renderer": "Apple M1",
        })
        self.assertIn("none of the checked ones", clean)


if __name__ == "__main__":
    unittest.main()
