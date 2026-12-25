"""Offline tests for the opt-in local price history and the on-demand watch."""

from __future__ import annotations

import _isolate  # noqa: F401
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock, patch

from test_recheck import OUTBOUND, _previous
from test_recheck import _offer as _recheck_offer
from test_recheck import _report as _recheck_report
from viajante import history, mcp_handlers, watch
from viajante.cli import main
from viajante.control import SearchCancelled, SearchControl, active
from viajante.envelope import ENVELOPE_KEYS
from viajante.evidence import _Owned
from viajante.flight_routes import as_trips, parse_flight_plan
from viajante.flights import DEFAULT_TOP, search_flights
from viajante.hotels import search_hotels
from viajante.mcp_errors import structured_error
from viajante.mcp_guide import GUIDE, INSTRUCTIONS
from viajante.mcp_handlers import search_flights_tool, search_hotels_tool
from viajante.models import (
    AppliedHotelFilters,
    CancellationEvidence,
    FlightOffer,
    FlightQuery,
    HotelOffer,
    HotelQuery,
    HotelQueryFailure,
    HotelQuerySuccess,
    HotelSearchReport,
    LodgingKind,
    PropertyTypeEvidence,
    QueryFailure,
    QuerySuccess,
    SearchError,
    SearchErrorCode,
    SearchReport,
)
from viajante.storage import UnreadableStateError, exclusive_lock

DEPART = date.today() + timedelta(days=60)
T0 = datetime(2026, 10, 6, 9, 0, 0, tzinfo=timezone.utc)


def _offer(price: float, airline: str = "Acme Air") -> FlightOffer:
    return FlightOffer(
        airline=airline,
        departure="08:00",
        arrival="20:00",
        price_text=f"{price:.0f} US$",
        price=price,
        duration="7 h",
        duration_hours=7.0,
        stops="Nonstop",
        stops_count=0,
        baggage_buffer=0,
        needs_bag_verify=False,
    )


def _flight_report(
    *prices: float,
    currency: str = "USD",
    at: datetime = T0,
    adults: int = 1,
    origin: str = "JFK",
    destination: str = "LHR",
) -> SearchReport:
    query = FlightQuery(origin, destination, DEPART, adults=adults)
    if prices:
        result = QuerySuccess(
            query, len(prices), len(prices), tuple(_offer(price) for price in prices)
        )
    else:
        error = SearchError(SearchErrorCode.NO_RESULTS, "nothing")
        result = QueryFailure(query, error)
    return SearchReport(searched_at=at, queries=(result,), currency=currency)


def _hotel_report(total: float, *, currency: str = "GBP", at: datetime = T0) -> HotelSearchReport:
    query = HotelQuery(
        "Lisbon", date.today() + timedelta(days=60), date.today() + timedelta(60 + 3)
    )
    applied = AppliedHotelFilters(chips=(), url="https://example.test/h")
    offer = HotelOffer(
        title="Casa Azul",
        address=None,
        total_price_text=f"{total:.0f} GBP",
        total_price=total,
        rating=None,
        rating_score=None,
        details="",
        cancellation_evidence=CancellationEvidence.FREE,
        property_type_evidence=PropertyTypeEvidence.UNKNOWN,
        lodging_kind=LodgingKind.UNKNOWN,
        bedrooms=None,
        bathrooms=None,
        beds=None,
        link=None,
    )
    ok = HotelQuerySuccess(query, applied, 3, 2, (offer,))
    miss = HotelQueryFailure(query, applied, SearchError(SearchErrorCode.BLOCKED, "blocked"))
    return HotelSearchReport(
        searched_at=at, queries=(ok, miss), currency=currency, provider="google-hotels"
    )


SECRET_PATH = "/secret/path/price-history.jsonl"


class _State(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        env = patch.dict(os.environ, {"VIAJANTE_STATE_DIR": tmp.name}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(history.ENV_RECORD, None)
        mcp_handlers._CACHE.clear()
        self.addCleanup(mcp_handlers._CACHE.clear)

    def record_flights(self, report: SearchReport, **kwargs: object) -> SearchReport:
        def fake(queries, *, top=3, sort="ranked", baggage_buffer=None, via=None, **rest):
            return report

        return history.recorded_flights(fake)(report.queries, **kwargs)

    def enable(self) -> None:
        env = patch.dict(os.environ, {history.ENV_RECORD: "1"})
        env.start()
        self.addCleanup(env.stop)


class RecordingGateTests(_State):
    def test_cancelled_final_hotel_fetch_is_not_recorded(self):
        self.enable()
        control = SearchControl()

        @history.recorded_hotels
        def held_search():
            control.cancel.set()
            return _hotel_report(100.0)

        with active(control), self.assertRaises(SearchCancelled):
            held_search()
        self.assertFalse((self.state / history.HISTORY_FILE).exists())

    def test_off_by_default_writes_nothing(self) -> None:
        self.record_flights(_flight_report(500.0))
        self.assertFalse((self.state / history.HISTORY_FILE).exists())

    def test_zero_and_unset_do_not_enable(self) -> None:
        with patch.dict(os.environ, {history.ENV_RECORD: "0"}):
            self.record_flights(_flight_report(500.0))
        self.assertEqual(history.read_observations(), [])

    def test_env_records_only_real_priced_results(self) -> None:
        self.enable()
        report = self.record_flights(_flight_report(540.0, 500.0))
        self.assertIsInstance(report, SearchReport)
        (row,) = history.read_observations()
        self.assertEqual(
            (row["kind"], row["currency"], row["cheapest"], row["offers"], row["provider"]),
            ("flight", "USD", 500.0, 2, "google-flights"),
        )
        self.assertEqual(row["observed_at"], "2026-10-06T09:00:00Z")
        self.assertEqual(row["query"]["origin"], "JFK")
        self.assertEqual(row["query"]["adults"], 1)
        self.assertEqual(row["cheapest_text"], "500 US$")
        self.assertNotIn("proxy", json.dumps(row))

    def test_failures_and_empty_results_are_not_observations(self) -> None:
        self.enable()
        self.record_flights(_flight_report())
        self.assertEqual(history.read_observations(), [])

    def test_hotels_record_only_successful_queries(self) -> None:
        self.enable()

        def fake(queries, *, top=3, source="booking", near=None, max_distance_km=None):
            return _hotel_report(900.0)

        history.recorded_hotels(fake)((), source="google")
        (row,) = history.read_observations()
        self.assertEqual((row["kind"], row["currency"], row["cheapest"]), ("hotel", "GBP", 900.0))
        self.assertEqual(row["cheapest_label"], "Casa Azul")
        self.assertEqual(row["provider"], "google-hotels")
        self.assertEqual(row["filters"]["source"], "google")

    def test_recording_failure_never_loses_the_search(self) -> None:
        self.enable()
        report = _flight_report(500.0)
        err = io.StringIO()
        with (
            patch("viajante.history.append_observations", side_effect=OSError("disk full")),
            contextlib.redirect_stderr(err),
        ):
            self.assertIs(self.record_flights(report), report)
        self.assertIn("not recorded", err.getvalue())

    def test_real_search_flights_records_with_defaults_applied(self) -> None:
        self.enable()
        report = _flight_report(500.0)
        query = FlightQuery("JFK", "LHR", DEPART)
        with (
            patch("viajante.flights._run_search", return_value=report),
            patch("viajante.flights.GoogleFlightsHttpSource", MagicMock()),
        ):
            search_flights([query], fetch="sweep", currency="USD")
            search_flights([query], fetch="sweep", currency="USD", top=DEFAULT_TOP, sort="ranked")
            search_flights([query], fetch="sweep", currency="USD", top=DEFAULT_TOP + 2)
        rows = history.read_observations()
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["query_key"], rows[1]["query_key"])
        self.assertNotEqual(rows[0]["query_key"], rows[2]["query_key"])

    def test_page_and_clock_filters_split_the_query_key(self) -> None:
        report = _flight_report(500.0)
        base = {
            "depart_before": None,
            "arrive_after": None,
            "less_emissions": False,
            "hide_separate_tickets": False,
        }
        (plain,) = history.flight_observations(report, base)
        for name, value in (
            ("depart_before", 12),
            ("arrive_after", 18),
            ("max_layover_hours", 3.0),
            ("min_layover_hours", 1.0),
            ("max_duration_hours", 8.0),
            ("less_emissions", True),
            ("hide_separate_tickets", True),
        ):
            with self.subTest(name):
                (row,) = history.flight_observations(report, {**base, name: value})
                self.assertNotEqual(row["query_key"], plain["query_key"])
                self.assertEqual(row["filters"][name], value)

    def test_unset_switches_keep_the_key_of_older_rows(self) -> None:
        report = _flight_report(500.0)
        (row,) = history.flight_observations(
            report, {"less_emissions": False, "hide_separate_tickets": False}
        )
        (older,) = history.flight_observations(report, {})
        self.assertEqual(row["query_key"], older["query_key"])
        self.assertNotIn("less_emissions", row["filters"])


class ImmutabilityAndBoundsTests(_State):
    def test_malformed_query_rows_are_skipped_and_preserved_on_append(self) -> None:
        self.enable()
        self.record_flights(_flight_report(500.0))
        good = history.read_observations()[0]
        bad_queries = (
            {**good["query"], "legs": [None]},
            {**good["query"], "legs": [{}]},
            {**good["query"], "legs": "invalid"},
            {},
            {**good["query"], "adults": None},
        )
        broken = [json.dumps({**good, "query": query}) for query in bad_queries]
        path = self.state / history.HISTORY_FILE
        path.write_text("\n".join(broken) + "\n" + path.read_text(), encoding="utf-8")
        payload = history.price_history(date=DEPART.isoformat())
        self.assertEqual(payload["stored_entries"], 1)
        self.assertEqual(len(payload["series"]), 1)
        self.record_flights(_flight_report(450.0))
        self.assertEqual(len(history.read_observations()), 2)
        self.assertEqual(path.read_text().splitlines()[: len(broken)], broken)

    def test_entries_are_never_rewritten(self) -> None:
        self.enable()
        self.record_flights(_flight_report(500.0))
        before = (self.state / history.HISTORY_FILE).read_text().splitlines()
        history.read_observations()[0]["cheapest"] = 1.0
        self.record_flights(_flight_report(450.0, at=T0 + timedelta(days=1)))
        after = (self.state / history.HISTORY_FILE).read_text().splitlines()
        self.assertEqual(after[0], before[0])
        self.assertEqual(len(after), 2)
        self.assertEqual(history.read_observations()[0]["cheapest"], 500.0)

    def test_full_log_revalidates_same_size_edits_and_preserves_unknown_rows(self) -> None:
        path = self.state / history.HISTORY_FILE
        first, second, third, fourth = [
            history.flight_observations(_flight_report(amount), {})[0]
            for amount in (100, 200, 300, 400)
        ]
        with patch.object(history, "MAX_ENTRIES", 2):
            history.append_observations([first, second])
            with patch.object(history, "_valid", wraps=history._valid) as validate:
                history.append_observations([third])
            self.assertEqual(validate.call_count, 1)
            before = path.read_bytes()
            damaged = b"!" + before[1:]
            path.write_bytes(damaged)
            history.append_observations([fourth])
            self.assertTrue(path.read_bytes().startswith(damaged))
            self.assertEqual(
                [row["id"] for row in history.read_observations()], [third["id"], fourth["id"]]
            )

    def test_only_fully_validated_bytes_use_the_group_decoder(self) -> None:
        path = self.state / history.HISTORY_FILE
        row = history.flight_observations(_flight_report(430), {})[0]
        history.append_observations([row] * 260)
        original = path.read_bytes()
        expected = history.price_history(limit=1)
        with patch.object(history, "_valid", side_effect=AssertionError("validated twice")):
            self.assertEqual(history.price_history(currency="USD", limit=1), expected)
        # A JSON array would be valid inside an array of rows, but it is not an observation.
        for invalid in (b"[]", b"!", b""):
            path.write_bytes(original + invalid + b"\n")
            self.assertEqual(history.price_history(limit=1), expected)
            self.assertEqual(history.price_history(currency="USD", limit=1), expected)
        path.write_bytes(original.rstrip(b"\n"))
        self.assertEqual(history.price_history(limit=1), expected)
        history.append_observations([row])
        self.assertEqual(history.price_history()["stored_entries"], 261)

    def test_large_series_rechecks_bytes_filters_permissions_and_recording(self) -> None:
        path = self.state / history.HISTORY_FILE
        row = history.flight_observations(_flight_report(430), {})[0]
        history.append_observations([row] * 200)
        result = history.price_history(route="JFK-LHR")
        result["series"][0]["observations"].clear()
        with patch.object(history, "_valid", side_effect=AssertionError("decoded again")):
            hit = history.price_history(route="JFK-LHR")
            self.assertEqual(len(hit["series"][0]["observations"]), 20)
        self.assertEqual(history.price_history(currency="JPY")["series"], [])
        self.enable()
        self.assertTrue(history.price_history(route="JFK-LHR")["recording_enabled"])
        path.write_bytes(path.read_bytes().replace(b'"cheapest":430', b'"cheapest":540'))
        updated = history.price_history(route="JFK-LHR")
        self.assertEqual(updated["series"][0]["trend"]["lowest"]["cheapest"], 540)
        with patch.object(history, "read_optional_bytes", side_effect=PermissionError()):
            self.assertIsNone(history.price_history(route="JFK-LHR")["stored_entries"])
            with self.assertRaises(UnreadableStateError):
                history.append_observations([row])
            with self.assertRaises(UnreadableStateError):
                history.clear_history()
        self.assertEqual(history.clear_history(), (200, 0))
        self.assertEqual(history.price_history(route="JFK-LHR")["series"], [])

    def test_cap_drops_only_the_oldest(self) -> None:
        self.enable()
        with patch.object(history, "MAX_ENTRIES", 3):
            for index in range(5):
                self.record_flights(_flight_report(100.0 + index, at=T0 + timedelta(hours=index)))
        self.assertEqual(
            [r["cheapest"] for r in history.read_observations()], [102.0, 103.0, 104.0]
        )

    def test_unreadable_lines_are_skipped(self) -> None:
        self.enable()
        self.record_flights(_flight_report(500.0))
        path = self.state / history.HISTORY_FILE
        path.write_text("not json\n" + path.read_text(), encoding="utf-8")
        self.assertEqual(len(history.read_observations()), 1)

    def test_one_bad_byte_costs_only_its_own_line(self) -> None:
        self.enable()
        for hours in range(5):
            self.record_flights(_flight_report(500.0 + hours, at=T0 + timedelta(hours=hours)))
        path = self.state / history.HISTORY_FILE
        lines = path.read_bytes().split(b"\n")
        lines[2] = b"\xff" + lines[2]
        path.write_bytes(b"\n".join(lines))
        self.assertEqual(len(history.read_observations()), 4)

    def test_append_never_drops_lines_it_cannot_parse(self) -> None:
        self.enable()
        for hours in range(5):
            self.record_flights(_flight_report(500.0 + hours, at=T0 + timedelta(hours=hours)))
        path = self.state / history.HISTORY_FILE
        lines = path.read_bytes().split(b"\n")
        lines[1] = b"\xff\xfe broken"
        path.write_bytes(b"\n".join(lines))
        broken = lines[1]
        self.record_flights(_flight_report(400.0, at=T0 + timedelta(days=1)))
        after = path.read_bytes().split(b"\n")
        self.assertIn(broken, after)
        self.assertEqual(len(history.read_observations()), 5)
        self.assertEqual(after[:1], lines[:1])

    def test_cap_counts_only_valid_entries_and_keeps_unreadable_lines(self) -> None:
        self.enable()
        path = self.state / history.HISTORY_FILE
        with patch.object(history, "MAX_ENTRIES", 2):
            self.record_flights(_flight_report(100.0, at=T0))
            path.write_bytes(b"\xff garbage\n" + path.read_bytes())
            for hours in (1, 2, 3):
                self.record_flights(_flight_report(100.0 + hours, at=T0 + timedelta(hours=hours)))
        self.assertEqual([r["cheapest"] for r in history.read_observations()], [102.0, 103.0])
        self.assertIn(b"\xff garbage", path.read_bytes())

    def test_undecodable_file_reads_as_empty(self) -> None:
        (self.state / history.HISTORY_FILE).write_bytes(b"\xff\xfe\x00bad")
        self.assertEqual(history.read_observations(), [])

    def test_hand_edited_rows_cannot_crash_readers(self) -> None:
        self.enable()
        self.record_flights(_flight_report(500.0))
        good = history.read_observations()[0]
        bad = [
            {**good, "cheapest": "cheap"},
            {**good, "cheapest": 0},
            {**good, "cheapest": -5},
            {**good, "cheapest": True},
            {**good, "cheapest": float("nan")},
            {**good, "cheapest": 10**400},
            {**good, "query": "JFK-LHR"},
            {**good, "filters": []},
            {**good, "currency": None},
            [1, 2],
        ]
        path = self.state / history.HISTORY_FILE
        lines = [json.dumps(row) for row in bad] + [path.read_text().strip()]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertEqual([row["id"] for row in history.read_observations()], [good["id"]])
        self.assertEqual(len(history.price_history()["series"]), 1)

    def test_clear_removes_the_log_and_reports_the_count(self) -> None:
        self.enable()
        self.record_flights(_flight_report(500.0))
        self.record_flights(_flight_report(510.0, at=T0 + timedelta(days=1)))
        self.assertEqual(history.clear_history(), (2, 0))
        self.assertEqual(history.read_observations(), [])
        self.assertFalse((self.state / history.HISTORY_FILE).exists())
        self.assertEqual(history.clear_history(), (0, 0))


def _is_root() -> bool:
    return getattr(os, "geteuid", lambda: 0)() == 0


@unittest.skipIf(_is_root(), "chmod 000 does not stop root")
class UnreadableFileTests(_State):
    def setUp(self) -> None:
        super().setUp()
        self.enable()
        for hours in range(5):
            self.record_flights(_flight_report(500.0 + hours, at=T0 + timedelta(hours=hours)))
        self.path = self.state / history.HISTORY_FILE
        self.before = self.path.read_bytes()
        self.path.chmod(0)
        self.addCleanup(self.path.chmod, 0o600)

    def test_append_keeps_the_file_and_reports_the_read_error(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.record_flights(_flight_report(400.0, at=T0 + timedelta(days=1)))
        self.assertIn("not recorded", err.getvalue())
        self.path.chmod(0o600)
        self.assertEqual(self.path.read_bytes(), self.before)

    def test_watch_says_accessing_not_writing(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            result = _watch_once(450.0)
        self.assertEqual(result["recorded"], 0)
        self.assertEqual(result["recording_error"], "permission denied accessing price history")
        self.assertEqual(result["read_error"], "permission denied accessing price history")
        (item,) = result["results"]
        self.assertIsNone(item["change"])
        self.assertFalse(item["recorded"])
        self.assertEqual(item["note"], "history could not be read; no comparison")
        self.assertNotIn("First observation", json.dumps(result))
        self.assertIn("recording failed: permission denied accessing price history", result["note"])
        self.assertNotIn(str(self.state), json.dumps(result))
        self.path.chmod(0o600)
        self.assertEqual(self.path.read_bytes(), self.before)

    def test_reader_does_not_present_it_as_empty_history(self) -> None:
        payload = history.price_history()
        self.assertEqual(payload["read_error"], "permission denied accessing price history")
        self.assertIn("not an empty history", payload["note"])
        self.assertIsNone(payload["stored_entries"])
        with self.assertRaises(UnreadableStateError):
            history.read_observations()

    def test_clear_refuses_and_keeps_the_file(self) -> None:
        with self.assertRaises(UnreadableStateError):
            history.clear_history()
        self.path.chmod(0o600)
        self.assertEqual(self.path.read_bytes(), self.before)

    def test_cli_history_and_clear_fail_without_touching_the_file(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["history"]), 1)
            self.assertEqual(main(["history", "--clear"]), 1)
        self.assertIn("could not be read", err.getvalue())
        self.assertIn("could not clear the price history", err.getvalue())
        self.path.chmod(0o600)
        self.assertEqual(self.path.read_bytes(), self.before)


def _watch_once(price: float) -> dict:
    report = _flight_report(price, at=T0 + timedelta(days=2))
    stub = history.recorded_flights(
        lambda queries, *, top=3, sort="ranked", baggage_buffer=None, **rest: report
    )
    params = {"routes": [f"JFK-LHR:{DEPART.isoformat()}"], "currency": "USD"}
    with patch("viajante.mcp_handlers.search_flights", stub):
        return watch.watch_price_tool("nyc-lon", kind="flight", params=params)


class TrendTests(_State):
    def setUp(self) -> None:
        super().setUp()
        self.enable()

    def test_single_observation_says_so_and_has_no_change(self) -> None:
        self.record_flights(_flight_report(500.0))
        (item,) = history.price_history()["series"]
        trend = item["trend"]
        self.assertEqual(trend["observation_count"], 1)
        self.assertIsNone(trend["change_since_previous"])
        self.assertIn("Only one observation", trend["note"])
        self.assertEqual(trend["first_seen"], trend["last_seen"])

    def test_three_decimal_currency_changes_keep_the_owned_minor_unit(self) -> None:
        for currency in ("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"):
            self.record_flights(_flight_report(100.001, currency=currency))
            self.record_flights(
                _flight_report(100.002, currency=currency, at=T0 + timedelta(hours=1))
            )
            (item,) = history.price_history(currency=currency)["series"]
            change = item["trend"]["change_since_previous"]
            self.assertEqual((change["price_change"], change["direction"]), (0.001, "higher"))
            lowered = history.change_between(
                {"cheapest": 100.002, "observed_at": "2099-01-01"}, {"cheapest": 100.001}
            )
            self.assertEqual((lowered["price_change"], lowered["direction"]), (-0.001, "lower"))

    def test_facts_for_one_comparable_series(self) -> None:
        for hours, price in enumerate((500.0, 430.0, 610.0, 580.0)):
            self.record_flights(_flight_report(price, at=T0 + timedelta(hours=hours)))
        (item,) = history.price_history()["series"]
        trend = item["trend"]
        self.assertEqual(trend["first_seen"]["cheapest"], 500.0)
        self.assertEqual(trend["last_seen"]["cheapest"], 580.0)
        self.assertEqual(trend["lowest"]["cheapest"], 430.0)
        self.assertEqual(trend["highest"]["cheapest"], 610.0)
        change = trend["change_since_previous"]
        self.assertEqual((change["price_change"], change["direction"]), (-30.0, "lower"))
        self.assertEqual(change["percent"], -4.9)
        self.assertEqual(change["previous"]["cheapest"], 610.0)
        self.assertNotIn("forecast_price", json.dumps(trend))

    def test_different_query_parameters_are_not_comparable(self) -> None:
        self.record_flights(_flight_report(500.0, adults=1))
        self.record_flights(_flight_report(900.0, adults=2, at=T0 + timedelta(hours=1)))
        self.record_flights(_flight_report(480.0, at=T0 + timedelta(hours=2)), via=("LIS",))
        series = history.price_history()["series"]
        self.assertEqual(len(series), 3)
        self.assertEqual({s["trend"]["observation_count"] for s in series}, {1})

    def test_currencies_never_share_a_series(self) -> None:
        self.record_flights(_flight_report(500.0, currency="USD"))
        self.record_flights(_flight_report(400.0, currency="GBP", at=T0 + timedelta(hours=1)))
        self.record_flights(_flight_report(450.0, currency="USD", at=T0 + timedelta(hours=2)))
        series = {s["currency"]: s for s in history.price_history()["series"]}
        self.assertEqual(set(series), {"USD", "GBP"})
        self.assertEqual(series["USD"]["trend"]["observation_count"], 2)
        self.assertEqual(series["USD"]["trend"]["lowest"]["cheapest"], 450.0)
        self.assertEqual(series["GBP"]["trend"]["observation_count"], 1)
        only = history.price_history(currency="gbp")["series"]
        self.assertEqual([s["currency"] for s in only], ["GBP"])

    def test_filters_select_route_date_location_and_kind(self) -> None:
        self.record_flights(_flight_report(500.0))
        self.record_flights(_flight_report(300.0, origin="NRT", destination="SIN"))
        history.append_observations(history.hotel_observations(_hotel_report(900.0), {}))
        self.assertEqual(len(history.price_history(route="jfk-lhr")["series"]), 1)
        self.assertEqual(len(history.price_history(date=DEPART.isoformat())["series"]), 3)
        self.assertEqual(len(history.price_history(kind="hotel", location="  lisbon")["series"]), 1)
        self.assertEqual(history.price_history(route="JFK-SIN")["series"], [])
        with self.assertRaises(ValueError):
            history.price_history(route="NYC")

    def test_empty_history_says_recording_is_opt_in(self) -> None:
        payload = history.price_history()
        self.assertEqual(payload["series"], [])
        self.assertIn(history.ENV_RECORD, payload["note"])

    def test_observation_limit_keeps_trend_over_all(self) -> None:
        for hours in range(5):
            self.record_flights(_flight_report(500.0 + hours, at=T0 + timedelta(hours=hours)))
        (item,) = history.price_history(limit=2)["series"]
        self.assertEqual(len(item["observations"]), 2)
        self.assertEqual(item["observations_omitted"], 3)
        self.assertEqual(item["trend"]["observation_count"], 5)


class CacheTests(_State):
    def test_cached_replay_is_not_a_new_observation(self) -> None:
        self.enable()
        calls = []

        def fake(queries, **kwargs):
            calls.append(1)
            return _flight_report(500.0)

        recorded = history.recorded_flights(
            lambda queries, *, top=3, sort="ranked", baggage_buffer=None, **kw: fake(queries)
        )
        with patch("viajante.mcp_handlers.search_flights", recorded):
            first = search_flights_tool([f"JFK-LHR:{DEPART.isoformat()}"], currency="USD")
            second = search_flights_tool([f"JFK-LHR:{DEPART.isoformat()}"], currency="USD")
        self.assertNotIn("cached", first)
        self.assertTrue(second["cached"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(history.read_observations()), 1)


class WatchTests(_State):
    def run_watch(self, *prices: float, name: str = "nyc-lon", **kw: object) -> dict:
        report = _flight_report(*prices, at=kw.pop("at", T0))  # type: ignore[arg-type]
        stub = history.recorded_flights(
            lambda queries, *, top=3, sort="ranked", baggage_buffer=None, **rest: report
        )
        with patch("viajante.mcp_handlers.search_flights", stub):
            return watch.watch_price_tool(name, **kw)  # type: ignore[arg-type]

    def params(self) -> dict:
        return {"routes": [f"JFK-LHR:{DEPART.isoformat()}"], "currency": "USD"}

    def test_save_run_records_even_when_global_recording_is_off(self) -> None:
        result = self.run_watch(500.0, kind="flight", params=self.params())
        self.assertFalse(history.recording_enabled())
        self.assertEqual(result["recorded"], 1)
        (item,) = result["results"]
        self.assertIsNone(item["change"])
        self.assertIn("First observation", item["note"])
        self.assertEqual(len(history.read_observations()), 1)

    def test_rerun_reports_change_against_the_last_observation(self) -> None:
        self.run_watch(500.0, kind="flight", params=self.params())
        mcp_handlers._CACHE.clear()
        result = self.run_watch(450.0, at=T0 + timedelta(days=1))
        (item,) = result["results"]
        self.assertEqual(item["change"]["price_change"], -50.0)
        self.assertEqual(item["change"]["previous"]["cheapest"], 500.0)
        self.assertEqual(len(history.read_observations()), 2)

    def test_history_becoming_unreadable_after_a_good_append(self) -> None:
        self.run_watch(500.0, kind="flight", params=self.params())
        mcp_handlers._CACHE.clear()
        denied = UnreadableStateError("permission denied accessing price history")
        with patch("viajante.watch.read_observations", side_effect=denied):
            result = self.run_watch(450.0, at=T0 + timedelta(days=1))
        self.assertEqual(result["recorded"], 1)
        (item,) = result["results"]
        self.assertTrue(item["recorded"])
        self.assertIsNone(item["change"])
        self.assertEqual(item["note"], "history could not be read; no comparison")
        self.assertEqual(result["read_error"], "permission denied accessing price history")
        self.assertNotIn("recording_error", result)
        self.assertNotIn("secret", json.dumps(result))
        self.assertEqual(len(history.read_observations()), 2)

    def test_other_currency_is_never_compared(self) -> None:
        self.run_watch(500.0, kind="flight", params=self.params())
        mcp_handlers._CACHE.clear()
        spec = {**self.params(), "currency": "GBP"}
        report = _flight_report(400.0, currency="GBP", at=T0 + timedelta(days=1))
        stub = history.recorded_flights(
            lambda queries, *, top=3, sort="ranked", baggage_buffer=None, **rest: report
        )
        with patch("viajante.mcp_handlers.search_flights", stub):
            result = watch.watch_price_tool("nyc-lon-gbp", kind="flight", params=spec)
        (item,) = result["results"]
        self.assertIsNone(item["change"])
        self.assertEqual(item["currency"], "GBP")

    def test_repeated_watch_takes_two_fresh_observations(self) -> None:
        with patch("viajante.mcp_handlers.time.monotonic", return_value=100):
            first = self.run_watch(500.0, kind="flight", params=self.params())
        with patch("viajante.mcp_handlers.time.monotonic", return_value=101):
            second = self.run_watch(450.0, at=T0 + timedelta(seconds=1))
        self.assertFalse(first["cached"])
        self.assertFalse(second["cached"])
        self.assertEqual(second["recorded"], 1)
        self.assertEqual(second["results"][0]["change"]["price_change"], -50.0)
        self.assertEqual(len(history.read_observations()), 2)

    def test_watch_bypasses_an_existing_search_cache(self) -> None:
        self.enable()
        stub = history.recorded_flights(lambda *args, **kw: _flight_report(500.0))
        with patch("viajante.mcp_handlers.search_flights", stub):
            search_flights_tool(**self.params())
        result = self.run_watch(450.0, kind="flight", params=self.params())
        self.assertFalse(result["cached"])
        self.assertEqual(result["results"][0]["current"]["cheapest"], 450.0)
        self.assertEqual(len(history.read_observations()), 2)

    def test_repeated_hotel_watch_takes_two_fresh_observations(self) -> None:
        params = {
            "location": "Lisbon",
            "check_in": DEPART.isoformat(),
            "check_out": (DEPART + timedelta(days=3)).isoformat(),
            "currency": "GBP",
        }
        for seconds, price in ((0, 500.0), (1, 450.0)):
            stub = history.recorded_hotels(
                lambda *args, price=price, seconds=seconds, **kw: replace(
                    _hotel_report(price, at=T0 + timedelta(seconds=seconds)),
                    queries=(_hotel_report(price).queries[0],),
                )
            )
            with patch("viajante.mcp_handlers.search_hotels", stub):
                result = watch.watch_price_tool("hotel", kind="hotel", params=params)
            self.assertFalse(result["cached"])
            self.assertEqual(result["recorded"], 1)
        self.assertEqual(result["results"][0]["change"]["price_change"], -50.0)
        self.assertEqual(len(history.read_observations()), 2)

    def test_fresh_watch_respects_search_lock(self) -> None:
        watch.save_watch("nyc-lon", "flight", self.params())
        with mcp_handlers._SEARCH_LOCK:
            with self.assertRaisesRegex(ValueError, "search is already running"):
                self.run_watch(500.0)
        self.assertEqual(history.read_observations(), [])

    def test_cancelled_watch_records_nothing(self) -> None:
        watch.save_watch("nyc-lon", "flight", self.params())
        control = SearchControl()
        control.cancel.set()
        with active(control), self.assertRaises(SearchCancelled):
            self.run_watch(500.0)
        self.assertEqual(history.read_observations(), [])

    def test_failed_search_records_nothing_and_reports_the_error(self) -> None:
        result = self.run_watch(kind="flight", params=self.params())
        self.assertEqual(result["recorded"], 0)
        self.assertEqual(result["errors"][0]["code"], "no_results")
        self.assertEqual(history.read_observations(), [])

    def test_recording_failure_is_reported_not_called_no_offer(self) -> None:
        err = io.StringIO()
        with (
            patch(
                "viajante.history.append_observations",
                side_effect=PermissionError(13, "Permission denied", str(self.state / "x.tmp")),
            ),
            contextlib.redirect_stderr(err),
        ):
            result = self.run_watch(500.0, kind="flight", params=self.params())
        self.assertEqual(result["recorded"], 0)
        (item,) = result["results"]
        self.assertEqual(item["current"]["cheapest"], 500.0)
        self.assertFalse(item["recorded"])
        self.assertIn("recording failed: permission denied writing price history", result["note"])
        self.assertEqual(result["recording_error"], "permission denied writing price history")
        self.assertNotIn("/", result["note"] + result["recording_error"])
        self.assertNotIn(str(self.state), json.dumps(result))
        self.assertNotIn("no priced offer", result["note"])
        self.assertEqual(history.read_observations(), [])

    def test_save_validation(self) -> None:
        with self.assertRaises(ValueError):
            watch.save_watch("x", "flight", {**self.params(), "proxy": "http://u:p@h:1"})
        with self.assertRaises(ValueError):
            watch.save_watch("x", "flight", {"routes": [], "bogus": 1})
        with self.assertRaises(ValueError):
            watch.save_watch("bad name!", "flight", self.params())
        with self.assertRaises(ValueError):
            watch.save_watch("x", "trains", self.params())
        with self.assertRaises(ValueError):
            watch.watch_price_tool("x", kind="flight")
        with self.assertRaises(ValueError):
            watch.watch_price_tool("missing")
        self.assertEqual(watch.list_watches(), [])
        self.assertFalse((self.state / "price-watches.json").exists())

    def test_list_and_remove(self) -> None:
        watch.save_watch("a", "flight", self.params())
        self.assertEqual([w["name"] for w in watch.watch_price_tool()["watches"]], ["a"])
        self.assertTrue(watch.remove_watch("a"))
        self.assertFalse(watch.remove_watch("a"))


class WatchValidationTests(_State):
    def params(self, **extra: object) -> dict:
        return {"routes": [f"JFK-LHR:{DEPART.isoformat()}"], "currency": "USD", **extra}

    def test_params_are_built_into_queries_before_saving(self) -> None:
        for bad in (
            {"routes": ["JFK-LHR:not-a-date"], "currency": "USD"},
            {"routes": ["JFK-LHR:2020-01-01"], "currency": "USD"},
            {"routes": ["XXX-LHR:" + DEPART.isoformat()], "currency": "USD"},
            self.params(via="not an airport list!"),
        ):
            with self.subTest(params=bad), self.assertRaises(ValueError):
                watch.save_watch("bad", "flight", bad)
        with self.assertRaises(ValueError):
            watch.save_watch("hotel", "hotel", {"location": "Lisbon"})
        self.assertFalse((self.state / watch.WATCHES_FILE).exists())

    def test_a_valid_hotel_watch_saves_and_sends_nothing(self) -> None:
        stay = {
            "location": "Lisbon",
            "check_in": (DEPART).isoformat(),
            "check_out": (DEPART + timedelta(days=3)).isoformat(),
            "currency": "GBP",
        }
        with patch("viajante.mcp_handlers.search_hotels", side_effect=AssertionError("searched")):
            watch.save_watch("lis", "hotel", stay)
        self.assertEqual([w["kind"] for w in watch.list_watches()], ["hotel"])

    def test_saving_a_flight_watch_neither_searches_nor_records_evidence(self) -> None:
        with (
            patch("viajante.mcp_handlers.search_flights", side_effect=AssertionError("searched")),
            patch("viajante.mcp_handlers.record", side_effect=AssertionError("recorded")),
            patch("viajante.mcp_handlers._with_search_lock", side_effect=AssertionError("locked")),
        ):
            watch.save_watch("flight", "flight", self.params())
        self.assertEqual([w["name"] for w in watch.list_watches()], ["flight"])

    def test_saving_under_an_existing_name_replaces_that_watch(self) -> None:
        watch.save_watch("w", "flight", self.params())
        watch.save_watch("w", "flight", self.params(adults=2))
        (row,) = watch.list_watches()
        self.assertEqual(row["params"]["adults"], 2)

    def test_both_tools_use_the_same_kind_words(self) -> None:
        with self.assertRaises(ValueError):
            watch.save_watch("w", "flights", self.params())
        with self.assertRaises(ValueError):
            history.price_history(kind="flights")


class ArgumentOnlyChecksTests(_State):
    """Checks that need no provider run before the lock, in the library, the tool and save_watch."""

    ROUTE = f"JFK-LHR:{DEPART.isoformat()}"
    STAY = {
        "location": "Lisbon",
        "check_in": DEPART.isoformat(),
        "check_out": (DEPART + timedelta(days=3)).isoformat(),
        "currency": "GBP",
    }
    FLIGHT_CASES = (
        ({"top": 0}, {"top": 0}, "top must be positive"),
        (
            {"fetch": "bogus"},
            {"fetch": "bogus"},
            "fetch must be 'auto', 'sweep', 'detail', or 'browser'",
        ),
        ({"sort": "bogus"}, {"sort": "bogus"}, None),
        ({"country": "XYZ"}, {"country": "XYZ"}, None),
        (
            {"fetch": "detail", "less_emissions": True},
            {"fetch": "detail", "less_emissions": True},
            None,
        ),
        (
            {"max_duration": -1},
            {"max_duration_hours": -1},
            "max_duration_hours must not be negative",
        ),
        (
            {"min_layover": 5, "max_layover": 1},
            {"min_layover_hours": 5, "max_layover_hours": 1},
            "min layover must be at or below max layover",
        ),
    )
    HOTEL_CASES = (
        ({"top": 0}, "top must be positive"),
        ({"source": "bogus"}, "source must be booking, google, or skiplagged"),
        ({"source": "skiplagged", "adults": 11}, None),
        ({"source": "skiplagged", "rooms": 10}, None),
        (
            {"source": "skiplagged", "entire_home": True},
            "entire_home is not supported with source skiplagged",
        ),
    )

    def tool_error(self, tool, **kwargs: object) -> dict:
        with self.assertRaises(ValueError) as caught:
            tool(**kwargs)
        return json.loads(str(structured_error(caught.exception, kwargs)))["error"]

    def assert_not_saved(self, kind: str, params: dict, before: Optional[bytes]) -> None:
        with self.assertRaises(ValueError):
            watch.watch_price_tool("w", kind=kind, params=params)
        path = self.state / watch.WATCHES_FILE
        self.assertEqual(path.read_bytes() if path.exists() else None, before)

    def test_flights_reject_the_same_input_everywhere_and_save_nothing(self) -> None:
        trips = as_trips(parse_flight_plan([self.ROUTE], max_stops=1))
        for tool_kw, lib_kw, message in self.FLIGHT_CASES:
            with self.subTest(case=tool_kw):
                with self.assertRaises(ValueError) as lib:
                    search_flights(trips, currency="USD", **lib_kw)
                message = message or str(lib.exception)
                call = {"routes": [self.ROUTE], "currency": "USD", **tool_kw}
                with patch("viajante.mcp_handlers._with_search_lock", side_effect=AssertionError):
                    error = self.tool_error(search_flights_tool, **call)
                self.assertEqual((error["code"], error["message"]), ("invalid_parameter", message))
                if "top" in tool_kw or "fetch" in tool_kw or "sort" in tool_kw:
                    self.assertEqual(error["field"], next(iter(tool_kw)))
                self.assert_not_saved("flight", call, None)

    def test_hotels_reject_the_same_input_everywhere_and_save_nothing(self) -> None:
        for extra, message in self.HOTEL_CASES:
            with self.subTest(case=extra):
                kw = {**self.STAY, **extra}
                if extra.get("source") == "skiplagged":
                    kw.pop("currency")
                query = HotelQuery(
                    "Lisbon",
                    DEPART,
                    DEPART + timedelta(days=3),
                    **{k: v for k, v in extra.items() if k in ("adults", "rooms", "entire_home")},
                )
                lib_kw = {k: v for k, v in extra.items() if k in ("top", "source")}
                with self.assertRaises(ValueError) as lib:
                    search_hotels([query], currency="GBP", **lib_kw)
                message = message or str(lib.exception)
                with patch("viajante.mcp_handlers._with_search_lock", side_effect=AssertionError):
                    error = self.tool_error(search_hotels_tool, **kw)
                self.assertEqual((error["code"], error["message"]), ("invalid_parameter", message))
                self.assert_not_saved("hotel", kw, None)

    def test_a_rejected_save_leaves_existing_watches_byte_identical(self) -> None:
        watch.save_watch("keep", "flight", {"routes": [self.ROUTE], "currency": "USD"})
        before = (self.state / watch.WATCHES_FILE).read_bytes()
        self.assert_not_saved("flight", {"routes": [self.ROUTE], "fetch": "bogus"}, before)
        self.assert_not_saved("hotel", {**self.STAY, "top": 0}, before)

    def test_a_params_mismatch_names_the_real_tool(self) -> None:
        for kind, tool in (("flight", "search_flights"), ("hotel", "search_hotels")):
            with self.assertRaisesRegex(ValueError, f"do not match {tool}:"):
                watch.save_watch("w", kind, {"nope": 1})

    def test_lock_files_are_private_like_the_data_files(self) -> None:
        watch.save_watch("w", "flight", {"routes": [self.ROUTE], "currency": "USD"})
        lock = self.state / (watch.WATCHES_FILE + ".lock")
        self.assertEqual(lock.stat().st_mode & 0o777, 0o600)


class _Raw(_State):
    """A watches file the reader cannot trust."""

    def corrupt(self) -> None:
        watch.save_watch("a", "flight", {"routes": [f"JFK-LHR:{DEPART.isoformat()}"]})
        watch.save_watch("b", "flight", {"routes": [f"LHR-JFK:{DEPART.isoformat()}"]})
        self.path = self.state / watch.WATCHES_FILE
        self.path.write_bytes(self.path.read_bytes()[:-9] + b"\x00 broken")
        self.before = self.path.read_bytes()

    def assert_refuses_and_keeps_the_file(self) -> None:
        listing = watch.watch_price_tool()
        self.assertIsNone(listing["watches"])
        self.assertEqual(
            (listing["status"], listing["completeness"], listing["error_code"]),
            ("failed", "blocked", "watches_unreadable"),
        )
        self.assertIn("read_error", listing)
        self.assertNotIn(str(self.state), json.dumps(listing))
        with self.assertRaises(UnreadableStateError):
            watch.save_watch("c", "flight", {"routes": [f"JFK-LHR:{DEPART.isoformat()}"]})
        with self.assertRaises(UnreadableStateError):
            watch.remove_watch("a")
        with self.assertRaises(UnreadableStateError):
            watch.watch_price_tool("a")
        self.assertEqual(self.path.read_bytes(), self.before)


class CorruptWatchesTests(_Raw):
    def test_a_corrupt_file_is_unreadable_not_empty(self) -> None:
        self.corrupt()
        self.assert_refuses_and_keeps_the_file()

    def test_a_valid_json_file_of_the_wrong_shape_is_unreadable_too(self) -> None:
        self.corrupt()
        self.path.write_text('{"watches": ["a"]}', encoding="utf-8")
        self.before = self.path.read_bytes()
        self.assert_refuses_and_keeps_the_file()

    def test_a_missing_file_is_an_empty_list(self) -> None:
        listing = watch.watch_price_tool()
        self.assertEqual((listing["status"], listing["watches"]), ("ok", []))

    def test_cli_lists_and_refuses_with_an_error(self) -> None:
        self.corrupt()
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["watch", "--list"]), 1)
            self.assertEqual(main(["watch", "a", "--remove"]), 1)
        self.assertIn("saved watches", err.getvalue())
        self.assertEqual(self.path.read_bytes(), self.before)


@unittest.skipIf(_is_root(), "chmod 000 does not stop root")
class UnreadableWatchesTests(_Raw):
    def test_chmod_000_is_unreadable_not_empty(self) -> None:
        self.corrupt()
        self.path.write_bytes(self.before)
        self.path.chmod(0)
        self.addCleanup(self.path.chmod, 0o600)
        self.assert_refuses_and_keeps_the_file_mode_000()

    def assert_refuses_and_keeps_the_file_mode_000(self) -> None:
        listing = watch.watch_price_tool()
        self.assertIsNone(listing["watches"])
        self.assertEqual(listing["read_error"], "permission denied accessing saved watches")
        with self.assertRaises(UnreadableStateError):
            watch.save_watch("c", "flight", {"routes": [f"JFK-LHR:{DEPART.isoformat()}"]})
        with self.assertRaises(UnreadableStateError):
            watch.remove_watch("a")
        self.path.chmod(0o600)
        self.assertEqual(self.path.read_bytes(), self.before)


_APPEND = """
import os, sys, time
from pathlib import Path
from viajante import history
start, index = Path(sys.argv[1]), sys.argv[2]
while not start.exists():
    time.sleep(0.001)
row = {"id": "id" + index, "kind": "flight", "query_key": "k", "currency": "USD",
       "observed_at": "2026-10-06T09:00:00Z", "cheapest": 100.0 + int(index),
       "query": {"origin": "JFK", "destination": "LHR", "trip": "one-way",
                 "departure_date": "2026-12-01", "adults": 1}, "filters": {}}
history.append_observations([row])
"""

_SAVE = """
import sys, time
from pathlib import Path
from viajante import watch
start, index, day = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
while not start.exists():
    time.sleep(0.001)
watch.save_watch("w" + index, "flight", {"routes": ["JFK-LHR:" + day], "currency": "USD"})
"""


class ConcurrencyTests(_State):
    PROCESSES = 12

    def run_together(self, script: str, *extra: str) -> None:
        start = self.state / "go"
        env = {**os.environ, "VIAJANTE_STATE_DIR": str(self.state)}
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", script, str(start), str(i), *extra],
                env=env,
                stderr=subprocess.PIPE,
            )
            for i in range(self.PROCESSES)
        ]
        start.touch()
        for proc in procs:
            _, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err.decode())

    def test_simultaneous_appends_all_land(self) -> None:
        self.run_together(_APPEND)
        ids = sorted(row["id"] for row in history.read_observations())
        self.assertEqual(ids, sorted(f"id{i}" for i in range(self.PROCESSES)))

    def test_simultaneous_watch_saves_all_land(self) -> None:
        self.run_together(_SAVE, DEPART.isoformat())
        names = sorted(row["name"] for row in watch.list_watches())
        self.assertEqual(names, sorted(f"w{i}" for i in range(self.PROCESSES)))

    def test_clear_waits_for_the_lock(self) -> None:
        self.enable()
        self.record_flights(_flight_report(500.0))
        with exclusive_lock(self.state / history.HISTORY_FILE):
            done = threading.Event()
            worker = threading.Thread(target=lambda: (history.clear_history(), done.set()))
            worker.start()
            self.assertFalse(done.wait(0.3))
        worker.join(timeout=10)
        self.assertTrue(done.is_set())


class EnvelopeTests(_State):
    DENIED = UnreadableStateError("permission denied accessing price history")

    def params(self) -> dict:
        return {"routes": [f"JFK-LHR:{DEPART.isoformat()}"], "currency": "USD"}

    def run_watch(self, *prices: float, **kw: object) -> dict:
        report = _flight_report(*prices, at=T0)
        stub = history.recorded_flights(
            lambda queries, *, top=3, sort="ranked", baggage_buffer=None, **rest: report
        )
        with patch("viajante.mcp_handlers.search_flights", stub):
            return watch.watch_price_tool("nyc-lon", **kw)  # type: ignore[arg-type]

    def test_price_history_is_a_local_complete_result(self) -> None:
        self.enable()
        self.record_flights(_flight_report(500.0))
        payload = watch.price_history_tool(route="JFK-LHR")
        self.assertTrue(set(ENVELOPE_KEYS) <= set(payload))
        self.assertEqual((payload["status"], payload["completeness"]), ("ok", "complete"))
        self.assertIsNone(payload["error_code"])
        self.assertEqual(len(payload["series"]), 1)

    def test_unreadable_history_is_failed_blocked_and_series_is_null(self) -> None:
        with patch("viajante.history._log_bytes", side_effect=self.DENIED):
            payload = watch.price_history_tool(route="JFK-LHR")
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["completeness"], "blocked")
        self.assertEqual(payload["error_code"], "history_unreadable")
        self.assertIsNone(payload["series"])
        self.assertIsNone(payload["stored_entries"])
        self.assertNotIn("secret", json.dumps(payload))

    def test_empty_history_is_an_empty_list_not_null(self) -> None:
        payload = watch.price_history_tool()
        self.assertEqual((payload["status"], payload["series"]), ("ok", []))

    def test_watch_list_mode_is_local(self) -> None:
        payload = watch.watch_price_tool()
        self.assertEqual(payload["watches"], [])
        self.assertEqual((payload["status"], payload["completeness"]), ("ok", "complete"))
        self.assertTrue(set(ENVELOPE_KEYS) <= set(payload))

    def test_watch_run_carries_the_inner_searchs_envelope(self) -> None:
        result = self.run_watch(500.0, kind="flight", params=self.params())
        self.assertTrue(set(ENVELOPE_KEYS) <= set(result))
        self.assertEqual((result["status"], result["completeness"]), ("ok", "complete"))
        self.assertEqual(result["observed_at"], "2026-10-06T09:00:00Z")
        self.assertEqual(result["observed_at_basis"], "fetch")

    def test_watch_run_is_partial_when_history_cannot_be_read(self) -> None:
        self.run_watch(500.0, kind="flight", params=self.params())
        mcp_handlers._CACHE.clear()
        with patch("viajante.watch.read_observations", side_effect=self.DENIED):
            result = self.run_watch(450.0)
        self.assertEqual((result["status"], result["completeness"]), ("ok", "partial"))
        self.assertEqual(result["read_error"], "permission denied accessing price history")

    def test_failed_inner_search_keeps_its_own_status(self) -> None:
        result = self.run_watch(kind="flight", params=self.params())
        self.assertEqual(result["status"], "no_results")
        self.assertEqual(result["empty_reason"], "provider_empty")

    def test_a_proxy_in_a_watch_names_params_as_the_field(self) -> None:
        with self.assertRaises(ValueError) as caught:
            watch.watch_price_tool("w", kind="flight", params={**self.params(), "proxy": "x"})
        body = json.loads(str(structured_error(caught.exception, {"name": "w", "params": {}})))
        self.assertEqual(body["error"]["field"], "params")
        self.assertEqual(body["error"]["code"], "invalid_parameter")


class RecheckRecordingTests(_State):
    def recheck(self) -> dict:
        fresh = _recheck_report(_recheck_offer(450.0, (OUTBOUND,)))
        with patch("viajante.flights._run_search", return_value=fresh):
            return mcp_handlers.recheck_offer_tool(_previous(OUTBOUND), fetch="sweep")  # type: ignore[return-value]

    def test_recheck_with_history_on_records_exactly_one_observation(self) -> None:
        self.enable()
        result = self.recheck()
        self.assertEqual(result["outcome"], "price_changed")
        (entry,) = history.read_observations()
        self.assertEqual((entry["cheapest"], entry["currency"]), (450.0, "USD"))

    def test_guide_documents_history_watch_and_recheck_recording(self) -> None:
        self.assertIn("## Price history and watches", GUIDE)
        section = GUIDE.split("## Price history and watches")[1].split("\n## ")[0]
        for phrase in ("recheck_offer", "series null", "history_unreadable", "not read-only"):
            self.assertIn(phrase, " ".join(section.split()))
        self.assertLessEqual(len(INSTRUCTIONS.encode()), 2200)
        self.assertNotIn("price_history", INSTRUCTIONS)

    def test_recheck_with_history_off_records_nothing(self) -> None:
        self.recheck()
        self.assertEqual(history.read_observations(), [])


class EvidenceTests(_State):
    def test_price_change_is_owned_money(self) -> None:
        self.enable()
        self.record_flights(_flight_report(500.0))
        self.record_flights(_flight_report(450.0, at=T0 + timedelta(hours=1)))
        owned = _Owned([watch.price_history_tool()])
        self.assertTrue(owned.owns_amount(50.0, "USD"))
        self.assertEqual(
            watch.price_history_tool()["series"][0]["trend"]["change_since_previous"][
                "price_change"
            ],
            -50.0,
        )
        self.assertTrue(owned.owns_amount(500.0, "USD"))
        self.assertFalse(owned.owns_amount(500.0, "GBP"))


class CliTests(_State):
    def run_cli(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(list(argv))
        return code, out.getvalue()

    def test_history_prints_facts_and_clear(self) -> None:
        self.enable()
        self.record_flights(_flight_report(500.0))
        self.record_flights(_flight_report(450.0, at=T0 + timedelta(hours=1)))
        code, text = self.run_cli("history", "--route", "JFK-LHR")
        self.assertEqual(code, 0)
        self.assertIn("lowest 450.00 USD", text)
        self.assertIn("-50.00 USD (-10.0%, lower)", text)
        self.assertIn("not a forecast", text)
        code, text = self.run_cli("history", "--clear")
        self.assertIn("Cleared 2", text)
        code, text = self.run_cli("history")
        self.assertIn("No recorded observation", text)

    def test_history_prints_three_decimal_prices_and_changes(self) -> None:
        self.enable()
        self.record_flights(_flight_report(100.001, currency="BHD"))
        self.record_flights(_flight_report(100.002, currency="BHD", at=T0 + timedelta(hours=1)))
        code, text = self.run_cli("history", "--currency", "BHD")
        self.assertEqual(code, 0)
        self.assertIn("lowest 100.001 BHD", text)
        self.assertIn("+0.001 BHD (", text)
        self.assertIn("higher)", text)

    def test_history_single_observation_wording(self) -> None:
        self.enable()
        self.record_flights(_flight_report(500.0))
        _, text = self.run_cli("history")
        self.assertIn("Only one observation recorded", text)

    def test_clear_reports_unreadable_lines_it_removes(self) -> None:
        self.enable()
        self.record_flights(_flight_report(500.0))
        path = self.state / history.HISTORY_FILE
        path.write_bytes(path.read_bytes() + b"\xff broken\n")
        _, text = self.run_cli("history", "--clear")
        self.assertIn("Cleared 1 observation and 1 unreadable line.", text)

    def test_clear_failure_is_a_clean_error(self) -> None:
        err = io.StringIO()
        with (
            patch(
                "viajante.history_cli.clear_history",
                side_effect=PermissionError(13, "denied", SECRET_PATH),
            ),
            contextlib.redirect_stderr(err),
        ):
            code, _ = self.run_cli("history", "--clear")
        self.assertEqual(code, 1)
        self.assertIn("error: could not clear the price history:", err.getvalue())
        self.assertNotIn(SECRET_PATH, err.getvalue())

    def test_history_rejects_bad_route(self) -> None:
        code, _ = self.run_cli("history", "--route", "NYC")
        self.assertEqual(code, 1)

    def test_watch_list_and_remove(self) -> None:
        _, text = self.run_cli("watch", "--list")
        self.assertIn("No saved watches", text)
        watch.save_watch("a", "flight", {"routes": [f"JFK-LHR:{DEPART.isoformat()}"]})
        _, text = self.run_cli("watch", "--list")
        self.assertIn("a  flight", text)
        _, text = self.run_cli("watch", "a", "--remove")
        self.assertIn("Removed a", text)


if __name__ == "__main__":
    unittest.main()
