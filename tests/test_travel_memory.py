import _isolate  # noqa: F401
import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from test_history import DEPART, T0, _flight_report, _hotel_report, _State
from viajante import evidence, history, travel_memory, watch

PARAMS = {"routes": [f"JFK-LHR:{DEPART}"], "currency": "USD"}


class MemoryTests(_State):
    def setUp(self):
        super().setUp()
        now = patch.object(travel_memory, "now", return_value=T0)
        self.clock = now.start()
        self.addCleanup(now.stop)
        self.addCleanup(evidence.clear)

    def shop(self, report, **kwargs):
        stub = history.recorded_flights(
            lambda queries, *, top=3, sort="ranked", baggage_buffer=None, **rest: report
        )
        with patch("viajante.mcp_handlers.search_flights", stub):
            return watch.watch_price_tool("holiday", **kwargs)

    def save(self, **kwargs):
        return self.shop(_flight_report(100), kind="flight", params=PARAMS, **kwargs)

    def test_explicit_opt_in_and_expiry_at_exact_boundary(self):
        self.assertNotIn("remembered", self.save())
        self.assertEqual(watch.get_travel_memory_tool()["memories"], [])
        result = self.shop(_flight_report(150), remember_hours=6)
        self.assertTrue(result["remembered"])
        item = watch.get_travel_memory_tool("holiday")["memory"]
        self.assertTrue(item["historical"])
        self.assertEqual(item["currency"], "USD")
        self.assertEqual(item["expires_at"], "2026-10-06T15:00:00Z")
        self.assertEqual(item["queries"][0]["id"], history.read_observations()[-1]["id"])
        self.assertEqual(item["queries"][0]["offers"][0]["price"], 150)
        self.assertNotIn("memory", watch.list_watches()[0])
        self.assertEqual(len(watch.get_travel_memory_tool()["memories"]), 1)
        path = self.state / watch.WATCHES_FILE
        before = path.read_bytes()
        self.clock.return_value = T0 + timedelta(hours=6)
        result = watch.get_travel_memory_tool("holiday")
        self.assertEqual(result["state"], "expired")
        self.assertIsNone(result["memory"])
        self.assertEqual(watch.get_travel_memory_tool()["memories"], [])
        self.assertEqual(path.read_bytes(), before)
        watch.save_watch("other", "flight", PARAMS)
        self.assertNotIn("memory", watch._load()["holiday"])
        self.assertEqual(len(history.read_observations()), 2)

    def test_empty_failure_and_write_race_do_not_replace_memory(self):
        self.save(remember_hours=2)
        original = watch.get_travel_memory_tool("holiday")["memory"]
        self.assertFalse(self.shop(_flight_report(), remember_hours=2)["remembered"])
        self.assertEqual(watch.get_travel_memory_tool("holiday")["memory"], original)
        before = watch._load()["holiday"]
        watch.save_watch("holiday", "flight", dict(PARAMS, adults=2))
        self.assertFalse(watch._remember("holiday", before, original))
        self.assertEqual(watch.get_travel_memory_tool("holiday")["state"], "missing")
        self.save(remember_hours=1)
        self.assertTrue(watch.remove_watch("holiday"))
        self.assertEqual(watch.get_travel_memory_tool("holiday")["state"], "missing")

    def test_hotel_total_and_cancellation_without_links_or_selections(self):
        report = _hotel_report(220)
        row = report.queries[0]
        offer = replace(row.offers[0], link="https://example.test/private")
        report = replace(report, queries=(replace(row, offers=(offer,)),))
        params = {
            "location": "Lisbon",
            "check_in": str(DEPART),
            "check_out": str(DEPART + timedelta(days=3)),
            "currency": "GBP",
        }
        with patch(
            "viajante.mcp_handlers.search_hotels",
            history.recorded_hotels(lambda *args, **kw: report),
        ):
            result = watch.watch_price_tool("stay", kind="hotel", params=params, remember_hours=168)
        self.assertTrue(result["remembered"])
        memory = watch.get_travel_memory_tool("stay")["memory"]
        quote = memory["queries"][0]["offers"][0]
        self.assertEqual(quote["total_price"], 220)
        self.assertEqual(quote["cancellation_evidence"], offer.cancellation_evidence.value)
        for private in ("example.test", "selection_id", "booking_token", "applied_filters"):
            self.assertNotIn(private, json.dumps(memory))

    def test_reject_invalid_hours_and_ephemeral_params_before_saving(self):
        for hours in (0, -1, 169, True, 1.5):
            with self.assertRaises(ValueError):
                self.save(remember_hours=hours)
        for field in ("since_result", "incremental", "proxy"):
            with self.assertRaises(ValueError):
                watch.save_watch("holiday", "flight", dict(PARAMS, **{field: "secret"}))
        self.assertFalse((self.state / watch.WATCHES_FILE).exists())

    def test_corrupt_memory_is_explicit_and_never_renewed(self):
        self.save(remember_hours=1)
        path = self.state / watch.WATCHES_FILE
        data = json.loads(path.read_bytes())
        snapshot = data["watches"]["holiday"]["memory"]
        for invalid in (
            None,
            {},
            dict(snapshot, kind=None),
            dict(snapshot, expires_at="2035-01-01T00:00:00Z"),
            dict(snapshot, queries=[None]),
        ):
            data["watches"]["holiday"]["memory"] = invalid
            path.write_text(json.dumps(data))
            for name in (None, "holiday"):
                result = watch.get_travel_memory_tool(name)
                self.assertEqual(result["error_code"], "watches_unreadable")
                self.assertEqual(result["status"], "failed")

    def test_large_snapshot_is_skipped_without_losing_observation(self):
        with patch.object(travel_memory, "MAX_BYTES", 1):
            result = self.save(remember_hours=1)
        self.assertFalse(result["remembered"])
        self.assertEqual(result["memory_error"], "snapshot_ineligible")
        self.assertEqual(result["completeness"], "partial")
        self.assertEqual(len(history.read_observations()), 1)
        self.assertEqual(watch.get_travel_memory_tool()["memories"], [])


class PriceDropTests(_State):
    def setUp(self):
        super().setUp()
        self.enable()
        self.addCleanup(evidence.clear)

    def append(self, price, hour, **kwargs):
        self.record_flights(_flight_report(price, at=T0 + timedelta(hours=hour), **kwargs))

    def test_drop_uses_full_chronological_series_before_limit(self):
        for price, hour in ((90, 2), (80, 0), (100, 1)):
            self.append(price, hour)
        result = watch.price_history_tool(min_drop_percent=10, limit=1)
        (series,) = result["series"]
        self.assertEqual(len(series["observations"]), 1)
        drop = series["drop"]
        self.assertEqual(drop["drop_percent"], 10)
        self.assertEqual(drop["price_change"], -10)
        self.assertEqual(drop["reference"]["cheapest"], 100)
        self.assertEqual(drop["current"]["cheapest"], 90)
        self.assertNotEqual(drop["reference"]["id"], drop["current"]["id"])
        self.assertFalse(history.price_history(min_drop_percent=10.001)["series"])
        self.assertFalse(
            history.price_history(min_drop_percent=0, drop_basis="prior_low")["series"]
        )
        self.append(72, 3)
        low = history.price_history(min_drop_percent=10, drop_basis="prior_low")["series"][0][
            "drop"
        ]
        self.assertEqual(low["reference"]["cheapest"], 80)
        self.assertEqual(low["drop_percent"], 10)
        self.assertNotIn("drop", history.price_history()["series"][0])

    def test_strict_decrease_in_same_currency_and_party_only(self):
        self.append(100, 0)
        self.append(80, 1, currency="EUR")
        self.append(50, 2, adults=2)
        self.append(100, 3)
        self.assertEqual(history.price_history(min_drop_percent=0)["series"], [])
        self.append(99.99, 4)
        (match,) = history.price_history(min_drop_percent=0.01)["series"]
        self.assertEqual(match["currency"], "USD")
        self.assertEqual(match["drop"]["price_change"], -0.01)
        self.assertEqual(len(history.price_history()["series"]), 3)

    def test_cached_reads_preserve_basis_and_threshold(self):
        observations = [
            history.flight_observations(_flight_report(price, at=T0 + timedelta(minutes=i)), {})[0]
            for i, price in enumerate([80] * 150 + [100, 90])
        ]
        history.append_observations(observations)
        self.assertGreater(history._path().stat().st_size, history._SERIES_CACHE_BYTES)
        first = history.price_history(min_drop_percent=5)
        first["series"].clear()
        self.assertEqual(len(history.price_history(min_drop_percent=5)["series"]), 1)
        self.assertFalse(history.price_history(min_drop_percent=15)["series"])
        self.assertFalse(
            history.price_history(min_drop_percent=5, drop_basis="prior_low")["series"]
        )

    def test_invalid_thresholds_and_unreadable_log(self):
        for value in (True, -0.01, 101, float("nan"), float("inf"), "1"):
            with self.assertRaises(ValueError):
                history.price_history(min_drop_percent=value)
        with self.assertRaises(ValueError):
            history.price_history(drop_basis="prior_low")
        with self.assertRaises(ValueError):
            history.price_history(min_drop_percent=1, drop_basis="forecast")
        with patch.object(history, "read_optional_bytes", side_effect=PermissionError()):
            data = watch.price_history_tool(min_drop_percent=1)
        self.assertIsNone(data["series"])
        self.assertEqual(data["error_code"], "history_unreadable")
