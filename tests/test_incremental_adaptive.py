import _isolate  # noqa: F401
import copy
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import patch

from test_flights import card
from test_history import DEPART, T0, _flight_report, _hotel_report, _State
from test_nearby_dates import _PublicSource
from viajante import evidence
from viajante import mcp_handlers as h
from viajante.adaptive import budget_candidates
from viajante.control import SearchDeadline
from viajante.flights import search_flights
from viajante.google_flights import GoogleFlightsBlocked
from viajante.incremental import _changes, incremental_result
from viajante.models import FlightQuery

ROUTES = [f"JFK-LHR:{DEPART}", f"JFK-CDG:{DEPART}"]


def apply_delta(base, result):
    assert base["result_id"] == result["base_result_id"]
    out = copy.deepcopy(base)
    for op in result["patch"]:
        parent = out
        *parts, key = [p.replace("~1", "/").replace("~0", "~") for p in op["path"].split("/")[1:]]
        for part in parts:
            parent = parent[int(part) if isinstance(parent, list) else part]
        if isinstance(parent, list):
            key = int(key)
        if op["op"] == "remove":
            del parent[key]
        else:
            parent[key] = op["value"]
    out.update(result_id=result["result_id"], cached=result["cached"])
    return out


class IncrementalTests(_State):
    def setUp(self):
        super().setUp()
        evidence.clear()
        self.addCleanup(evidence.clear)

    def test_roundtrip_replay_and_new_shop(self):
        reports = [_flight_report(400, 430), _flight_report(380, 430, at=T0 + timedelta(minutes=6))]
        with patch.object(h, "search_flights", side_effect=reports) as shop:
            original = h.search_flights_tool(ROUTES[:1])
            self.assertNotIn("result_id", original)
            first = h.search_flights_tool(ROUTES[:1], incremental=True)
            self.assertTrue(first["cached"])
            with patch.object(evidence.Snapshot, "replay", side_effect=AssertionError):
                same = h.search_flights_tool(ROUTES[:1], since_result=first["result_id"])
            self.assertEqual(same["patch"], [])
            self.assertEqual(apply_delta(first, same), first)
            h._CACHE.clear()
            changed = h.search_flights_tool(ROUTES[:1], since_result=first["result_id"])
            self.assertFalse(changed["cached"])
            self.assertTrue(changed["patch"])
            self.assertNotEqual(first["result_id"], changed["result_id"])
            replay = h.search_flights_tool(ROUTES[:1], incremental=True)
            self.assertEqual(apply_delta(first, changed), dict(replay, cached=False))
            self.assertEqual(shop.call_count, 2)
            changed["patch"].clear()
            first["queries"].clear()
            current = h.search_flights_tool(ROUTES[:1])
            self.assertNotIn("result_id", current)
            self.assertEqual(current["queries"][0]["offers"][0]["price"], 380)

    def test_id_is_bound_to_tool_and_search_and_ledger(self):
        with patch.object(h, "search_flights", return_value=_flight_report(15)) as shop:
            token = h.search_flights_tool(ROUTES[:1], incremental=True)["result_id"]
            for kwargs in ({"top": 2}, {"currency": "EUR"}, {"proxy": "http://example.test"}):
                with self.assertRaisesRegex(ValueError, "result_id"):
                    h.search_flights_tool(ROUTES[:1], since_result=token, **kwargs)
            with self.assertRaisesRegex(ValueError, "result_id"):
                h.search_hotels_tool(since_result=token)
            evidence.clear()
            with self.assertRaisesRegex(ValueError, "result_id"):
                h.search_flights_tool(ROUTES[:1], since_result=token)
            shop.assert_called_once()

    def test_failed_or_empty_refresh_is_a_full_response(self):
        with patch.object(h, "search_flights", side_effect=[_flight_report(10), _flight_report()]):
            token = h.search_flights_tool(ROUTES[:1], incremental=True)["result_id"]
            h._CACHE.clear()
            result = h.search_flights_tool(ROUTES[:1], since_result=token)
            self.assertEqual(result["status"], "no_results")
            self.assertNotIn("patch", result)
            self.assertNotIn("result_id", result)

    def test_hotel_and_json_pointer_behavior(self):
        report = _hotel_report(220)
        with patch.object(
            h, "search_hotels", return_value=replace(report, queries=report.queries[:1])
        ) as shop:
            args = dict(
                location="Lisbon",
                check_in=str(DEPART),
                check_out=str(DEPART + timedelta(days=3)),
                currency="GBP",
            )
            result = h.search_hotels_tool(**args, incremental=True)
            same = h.search_hotels_tool(**args, since_result=result["result_id"])
            self.assertEqual(same["patch"], [])
            shop.assert_called_once()
        old = {"a~/": [False], "gone": 0, "size": []}
        new = {"a~/": [0], "added": None, "size": [1]}
        ops = list(_changes(old, new))
        self.assertIn({"op": "replace", "path": "/a~0~1/0", "value": 0}, ops)
        self.assertEqual(
            apply_delta(
                dict(old, result_id="a"),
                dict(base_result_id="a", result_id="b", cached=False, patch=ops),
            ),
            dict(new, result_id="b", cached=False),
        )

    def test_evicted_id_refused_even_while_replay_exists(self):
        with patch.object(h, "search_flights", return_value=_flight_report(14)) as shop:
            first = h.search_flights_tool(ROUTES[:1], incremental=True)
            for _ in range(evidence.LEDGER_SIZE):
                evidence.record({"queries": []})
            with self.assertRaisesRegex(ValueError, "since_result"):
                h.search_flights_tool(ROUTES[:1], since_result=first["result_id"])
            self.assertTrue(h.search_flights_tool(ROUTES[:1])["cached"])
            shop.assert_called_once()

    def test_expensive_patch_falls_back_to_full(self):
        for size in (1, 513):
            value = evidence.Snapshot({"items": [1] * size, "unchanged": "a" * (size * 100)})
            base = evidence.Snapshot({"items": [0] * size, "unchanged": "a" * (size * 100)})
            result = incremental_result(value, base, cached=True)
            self.assertNotIn("patch", result)
            result["items"].clear()
            self.assertEqual(len(value["items"]), size)


class _Fares(_PublicSource):
    def fetch(self, trip):
        self.sent.append(trip)
        if trip in self.failures:
            failure = self.failures[trip]
            if isinstance(failure, BaseException):
                raise failure
            return failure
        return [card(price="$80" if trip.destination == "CDG" else "$140")]

    def fetch_many(self, trips):
        rows = []
        for trip in trips:
            try:
                rows.append(self.fetch(trip))
            except Exception as exc:
                rows.append(exc)
        return rows


class AdaptiveTests(_State):
    def setUp(self):
        super().setUp()
        self.src = _Fares(DEPART)
        source = patch("viajante.flights.GoogleFlightsHttpSource", return_value=self.src)
        self.ctor = source.start()
        self.addCleanup(source.stop)
        self.addCleanup(evidence.clear)
        self.trips = [FlightQuery("JFK", dest, DEPART) for dest in ("LHR", "CDG")]

    def test_two_waves_use_one_client_and_owned_price(self):
        result = h.search_flights_tool(ROUTES + ROUTES, query_budget=3, adaptive_days=1)
        self.ctor.assert_called_once()
        self.assertEqual(
            self.src.sent,
            self.trips + [replace(self.trips[1], departure_date=DEPART - timedelta(days=1))],
        )
        scope = result["coverage"]["scope"]
        self.assertEqual((scope["size"], scope["used"], scope["initial_queries"]), (6, 3, 2))
        self.assertEqual(result["completeness"], "partial")
        self.assertEqual(result["coverage"]["stopping_reason"], "query_budget")
        self.assertEqual(len(scope["unsearched_queries"]), 3)
        self.assertTrue(all(q["empty_reason"] == "not_loaded" for q in scope["unsearched_queries"]))

    def test_progress_spans_both_waves_and_partial_price_is_not_a_signal(self):
        self.src.partial.add(self.trips[1])
        lines = []
        report = search_flights(self.trips, query_budget=3, adaptive_days=1, progress=lines.append)
        self.assertEqual(
            [x.split()[0] for x in lines if x.startswith("[")], ["[1/3]", "[2/3]", "[3/3]"]
        )
        self.assertEqual(self.src.sent[-1].destination, "LHR")
        self.assertTrue(report.queries[1].page_errors)

    def test_destination_diversity_and_complete_scope(self):
        routes = [ROUTES[0], f"EWR-LHR:{DEPART}", ROUTES[1]]
        h.search_flights_tool(routes, query_budget=2)
        self.assertEqual(self.src.sent, self.trips)
        self.src.sent.clear()
        all_rows = h.search_flights_tool(routes, query_budget=4)
        self.assertEqual(all_rows["completeness"], "complete")
        self.assertEqual(len(self.src.sent), 3)

    def test_empty_seed_does_not_disprove_unsearched_dates(self):
        self.src.failures[self.trips[0]] = []
        result = h.search_flights_tool(ROUTES, query_budget=1, adaptive_days=1)
        self.assertEqual(result["empty_reason"], "not_loaded")
        self.assertEqual(result["completeness"], "partial")
        self.assertEqual(set(self.src.sent), {self.trips[0]})

    def test_block_and_deadline_suppress_followup(self):
        for error, reason in (
            (GoogleFlightsBlocked("paused", status=429), "blocked"),
            (SearchDeadline(), "deadline"),
        ):
            self.src.sent.clear()
            self.src.failures[self.trips[1]] = error
            result = h.search_flights_tool(ROUTES, query_budget=4, adaptive_days=2)
            self.assertEqual(self.src.sent, self.trips)
            self.assertEqual(result["coverage"]["stopping_reason"], reason)
            self.assertEqual(result["completeness"], "partial")
            self.assertFalse(h._CACHE)

    def test_exclusions_precede_allocation_and_unsearched_candidates_are_bounded(self):
        routes = [ROUTES[0], f"EWR-LHR:{DEPART}", ROUTES[1]]
        h.search_flights_tool(routes, query_budget=2, exclude_airports="JFK")
        self.assertEqual(self.src.sent, [FlightQuery("EWR", "LHR", DEPART)])
        candidates = [
            replace(self.trips[0], departure_date=DEPART + timedelta(days=i * 31))
            for i in range(34)
        ]
        with self.assertRaisesRegex(ValueError, "1024"):
            budget_candidates(candidates, 1, 15, "sweep", 0)

    def test_clips_past_days_and_refuses_unbounded_or_unsupported_plans(self):
        today = replace(self.trips[0], departure_date=date.today())
        self.assertEqual(len(budget_candidates([today], 1, 2, "auto", 0)), 3)
        for kwargs in (
            dict(query_budget=True),
            dict(query_budget=0),
            dict(query_budget=32),
            dict(adaptive_days=1),
            dict(query_budget=1, adaptive_days=16),
            dict(query_budget=1, fetch="detail"),
            dict(query_budget=1, nearby_days=1),
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                h.search_flights_tool(ROUTES, **kwargs)
        with self.assertRaisesRegex(ValueError, "one-way"):
            h.search_flights_tool(
                [f"{ROUTES[0]}:{DEPART + timedelta(days=4)}"], trip="rt", query_budget=1
            )
        self.ctor.assert_not_called()
