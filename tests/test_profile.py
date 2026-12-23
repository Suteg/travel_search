"""Offline tests for the saved home-airport profile."""

from __future__ import annotations

import _isolate  # noqa: F401
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from viajante.cli import main
from viajante.profile import PROFILE_FILE, manage_profile_tool, read_profile, update_profile


class ProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / PROFILE_FILE
        env = patch.dict(os.environ, {"VIAJANTE_STATE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def test_named_fields_are_saved_and_the_rest_is_kept(self) -> None:
        self.assertEqual(read_profile(), {})
        update_profile({"home_airports": "jfk, nyc", "currency": "usd"})
        update_profile({"min_distance_km": 3000})
        self.assertEqual(
            read_profile(),
            {"home_airports": ["JFK", "NYC"], "currency": "USD", "min_distance_km": 3000},
        )
        update_profile({}, clear=["min_distance_km"])
        self.assertNotIn("min_distance_km", read_profile())

    def test_a_bad_value_saves_nothing(self) -> None:
        bad = (
            {"home_airports": ["ZZZ"]},
            {"max_stops": 3},
            {"min_below_typical_pct": 101},
            {"max_price_per_km": 0.05},
        )
        for changes in bad:
            with self.subTest(changes), self.assertRaises(ValueError):
                update_profile(changes)
        self.assertFalse(self.path.exists())

    def test_a_price_cap_does_not_move_to_another_currency(self) -> None:
        update_profile({"currency": "USD", "max_price_per_km": 0.05})
        with self.assertRaises(ValueError):
            update_profile({"currency": "JPY"})
        update_profile({"currency": "JPY", "max_price_per_km": 7})
        self.assertEqual(read_profile()["max_price_per_km"], 7)

    def test_a_corrupt_file_is_reported_not_read_as_empty(self) -> None:
        self.path.write_text("{", encoding="utf-8")
        result = manage_profile_tool()
        self.assertIsNone(result["profile"])
        self.assertEqual(result["error_code"], "profile_unreadable")
        self.assertEqual(manage_profile_tool(currency="USD")["status"], "failed")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{")
        self.assertEqual(manage_profile_tool(clear=["all"])["profile"], {})

    def test_cli_saves_and_prints_it(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["profile", "--home", "LHR", "--currency", "GBP", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), {"home_airports": ["LHR"], "currency": "GBP"})


if __name__ == "__main__":
    unittest.main()
