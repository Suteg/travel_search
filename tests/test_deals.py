"""Offline tests for the home-airport deal search, its filters and its seen state."""

from __future__ import annotations

import _isolate  # noqa: F401
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from test_recommend import make
from viajante import mcp_handlers
from viajante.airports import route_distance_km
from viajante.cli import main
from viajante.control import SearchControl, active
from viajante.deals import SEEN_FILE, default_start, search_deals
from viajante.evidence import find_offer, verify_answer
from viajante.feeds import FeedError
from viajante.flights import search_flights
from viajante.history import ENV_RECORD
from viajante.models import (
    ExploreDestination,
    ExploreReport,
    PriceInsight,
    QueryFailure,
    QuerySuccess,
    SearchError,
    SearchErrorCode,
    SearchReport,
)
from viajante.profile import update_profile

START = default_start(date.today())
NOW = datetime(2026, 11, 1, 9, tzinfo=timezone.utc)
FEED = "https://example.com/deals.xml?token=secret"
BLOCKED = SearchError(SearchErrorCode.BLOCKED, "paused", rate_limited=True)


class DealTests(unittest.TestCase):
    """Explore lists ``explored``; a live check answers from ``live`` (a price or an error)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.seen = Path(tmp.name) / SEEN_FILE
        self.explored: dict[str, float | None] = {"LHR": 200.0, "NRT": 400.0, "BOS": 40.0}
        self.live: dict[str, float | SearchError] = {"LHR": 210.0, "NRT": 390.0, "BOS": 40.0}
        self.explore_error: SearchError | None = None
        self.typical: tuple[float, float] | None = None
        self.checked: list[tuple[str, str, date]] = []
        self.explores: list[dict] = []
        for item in (
            patch.dict(os.environ, {"VIAJANTE_STATE_DIR": tmp.name}),
            patch("viajante.deals.search_explore", self._explore),
            patch("viajante.deals.search_flights", self._flights),
        ):
            item.start()
            self.addCleanup(item.stop)
        os.environ.pop(ENV_RECORD, None)

    def _explore(self, origin, start, **kwargs) -> ExploreReport:
        self.explores.append({"origin": origin, **kwargs})
        rows = tuple(
            ExploreDestination(iata=code, city=code, country="", price=price)
            for code, price in self.explored.items()
            if (route_distance_km((origin, code)) or 0) >= (kwargs["min_distance_km"] or 0)
        )
        return ExploreReport(
            searched_at=NOW,
            currency="USD",
            origin=origin,
            start_date=start,
            days=1,
            destinations=() if self.explore_error else rows[: kwargs["top"]],
            fetch_backend="explore",
            error=self.explore_error,
        )

    def _flights(self, trips, *, currency, **_options) -> SearchReport:
        rows = []
        for trip in trips:
            query = getattr(trip, "outbound", trip)
            self.checked.append((query.origin, query.destination, query.departure_date))
            answer = self.live[query.destination]
            if isinstance(answer, SearchError):
                rows.append(QueryFailure(query, answer))
                continue
            insight = None
            if self.typical:
                insight = PriceInsight("low", None, self.typical, "USD", "Prices are low")
            rows.append(
                QuerySuccess(
                    query, 1, 1, (make(price=answer, currency=currency),), price_insight=insight
                )
            )
        return SearchReport(searched_at=NOW, queries=tuple(rows), currency=currency)

    def run_deals(self, *args, **kwargs) -> dict:
        kwargs.setdefault("origins", ["JFK"])
        return search_deals(*args, **kwargs)

    def routes(self, rows) -> list[str]:
        return [row["destination"] for row in rows]

    def test_a_deal_carries_the_live_price_and_every_filter_is_proven(self) -> None:
        result = self.run_deals(min_distance_km=3000, max_price=300)
        self.assertEqual(self.routes(result["new_deals"]), ["LHR"])
        deal = result["new_deals"][0]
        self.assertEqual((deal["price"], deal["verified"]), (210.0, True))
        self.assertEqual(deal["price_per_km"], round(210 / deal["distance_km"], 4))
        self.assertIsNone(deal["below_typical_low_pct"])
        self.assertEqual(self.explores[0]["min_distance_km"], 3000)
        self.assertNotIn("NRT", {row[1] for row in self.checked})
        self.assertEqual((result["status"], result["completeness"]), ("ok", "complete"))
        self.assertIsNotNone(find_offer(deal["evidence_id"], 210.0, "USD"))
        self.assertTrue(verify_answer("JFK to LHR for 210 USD")["ok"])

    def test_origins_and_filters_fall_back_to_the_profile(self) -> None:
        with self.assertRaisesRegex(ValueError, "no home airport saved"):
            search_deals()
        update_profile({"home_airports": ["JFK"], "currency": "USD", "max_price_per_km": 0.037})
        self.assertEqual(self.routes(search_deals()["new_deals"]), ["NRT"])
        with self.assertRaisesRegex(ValueError, "saved max_price_per_km is in USD"):
            search_deals(currency="JPY")

    def test_below_typical_needs_the_page_range(self) -> None:
        self.assertEqual(self.run_deals(min_below_typical_pct=10)["empty_reason"], "filtered_out")
        self.typical = (300.0, 500.0)
        result = self.run_deals(min_below_typical_pct=10)
        self.assertEqual(sorted(self.routes(result["new_deals"])), ["BOS", "LHR"])
        self.assertEqual(result["new_deals"][0]["below_typical_low_pct"], 30.0)

    def test_a_drop_is_read_from_the_log_the_live_check_writes(self) -> None:
        self.explored = {"LHR": 200.0}

        def recorded(trips, **options):
            report = self._flights(trips, currency="USD")
            with (
                patch("viajante.flights._run_search", return_value=report),
                patch("viajante.flights.GoogleFlightsHttpSource"),
            ):
                return search_flights(trips, **options)

        with (
            patch.dict(os.environ, {ENV_RECORD: "1"}),
            patch("viajante.deals.search_flights", recorded),
        ):
            self.live["LHR"] = 300.0
            self.assertEqual(self.run_deals(min_drop_pct=20)["new_deals"], [])
            self.live["LHR"] = 210.0
            deal = self.run_deals(min_drop_pct=20)["new_deals"][0]
        self.assertEqual((deal["prior_low"], deal["drop_from_prior_low_pct"]), (300.0, 30.0))

    def test_a_feed_only_suggests_the_route(self) -> None:
        self.live["SIN"] = 700.0
        body = b"<rss><channel><item><title>JFK-SIN $1</title></item></channel></rss>"
        with patch("viajante.deals.fetch_feed", return_value=body):
            result = self.run_deals(explore=False, rss=[FEED])
        self.assertEqual(self.checked, [("JFK", "SIN", START)])
        self.assertEqual(result["new_deals"][0]["price"], 700.0)
        self.assertNotIn("secret", json.dumps(result))

    def test_a_failed_feed_does_not_stop_explore(self) -> None:
        with patch("viajante.deals.fetch_feed", side_effect=FeedError("HTTP 500")):
            result = self.run_deals(rss=[FEED])
        self.assertEqual(len(result["new_deals"]), 3)
        self.assertEqual(result["coverage"]["sources"][0]["status"], "error")
        self.assertEqual((result["status"], result["completeness"]), ("ok", "partial"))

    def test_a_block_sends_no_check(self) -> None:
        self.explore_error = BLOCKED
        result = self.run_deals(origins=["JFK", "BOS"], currency="USD")
        self.assertEqual((len(self.explores), self.checked), (1, []))
        self.assertEqual((result["status"], result["empty_reason"]), ("rate_limited", "not_loaded"))

    def test_the_budget_covers_pricing_and_checks(self) -> None:
        self.run_deals(query_budget=5)
        self.assertEqual(self.explores[0]["top"], 2)
        self.assertEqual(len(self.checked), 2)
        with self.assertRaisesRegex(ValueError, "use at least 4"):
            self.run_deals(query_budget=2, days=3)

    def test_the_cheapest_departure_day_wins(self) -> None:
        self.explored = {"LHR": 200.0}
        result = self.run_deals(days=3)
        self.assertEqual([row[2] for row in self.checked], [START + timedelta(n) for n in range(3)])
        self.assertEqual(len(result["new_deals"]), 1)

    def test_since_last_reports_once_until_a_real_drop_or_expiry(self) -> None:
        self.explored = {"LHR": 200.0}
        self.assertEqual(len(self.run_deals(since_last=True, dry_run=True)["new_deals"]), 1)
        self.assertFalse(self.seen.exists())
        self.assertEqual(len(self.run_deals(since_last=True)["new_deals"]), 1)
        self.live["LHR"] = 200.0
        again = self.run_deals(since_last=True)
        self.assertEqual((again["new_deals"], again["status"]), ([], "ok"))
        self.assertEqual(again["skipped_seen"][0]["alerted_price"], 210.0)
        self.live["LHR"] = 189.0
        self.assertEqual(len(self.run_deals(since_last=True)["new_deals"]), 1)
        data = json.loads(self.seen.read_text(encoding="utf-8"))
        for row in data["deals"].values():
            row["expires_at"] = "2020-01-01T00:00:00Z"
        self.seen.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(len(self.run_deals(since_last=True)["new_deals"]), 1)

    def test_failed_and_unverified_checks_leave_the_seen_state_alone(self) -> None:
        self.live = dict.fromkeys(self.live, BLOCKED)
        result = self.run_deals(since_last=True)
        self.assertEqual(len(result["verification_errors"]), 3)
        self.assertEqual(result["status"], "rate_limited")
        result = self.run_deals(since_last=True, verify=False)
        self.assertEqual({deal["verified"] for deal in result["new_deals"]}, {False})
        self.assertFalse(self.seen.exists())

    def test_unreadable_seen_state_fails_before_any_search(self) -> None:
        self.seen.write_text("{", encoding="utf-8")
        result = mcp_handlers.search_deals_tool(["JFK"], since_last=True)
        self.assertEqual((result["status"], result["error_code"]), ("failed", "state_unreadable"))
        self.assertEqual(self.explores, [])

    def test_an_expired_deadline_reports_the_feed_as_unfinished(self) -> None:
        with active(SearchControl(deadline_seconds=0.000001)):
            result = self.run_deals(explore=False, rss=[FEED])
        self.assertEqual((result["status"], result["error_code"]), ("timeout", "deadline"))

    def test_cli_is_silent_only_when_it_looked_and_found_nothing_new(self) -> None:
        def cli(*extra: str) -> tuple[int, str, str]:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(["deals", "--origin", "JFK", "--json", "--since-last", *extra])
            return code, out.getvalue(), err.getvalue()

        code, out, _err = cli("--quiet-when-empty")
        self.assertEqual((code, len(json.loads(out)["new_deals"])), (0, 3))
        self.assertEqual(cli("--quiet-when-empty"), (0, "", ""))
        self.explore_error = BLOCKED
        code, out, err = cli("--quiet-when-empty")
        self.assertEqual((code, out), (0, ""))
        self.assertIn("rate_limited", err)
        # One live check is blocked while the others answer with fares already reported.
        self.explore_error = None
        self.live["NRT"] = BLOCKED
        code, out, err = cli("--quiet-when-empty")
        self.assertEqual((code, out), (0, ""))
        self.assertTrue(err.startswith("ok: "))


if __name__ == "__main__":
    unittest.main()
