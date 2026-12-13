import _isolate  # noqa: F401
import random
import unittest
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from itertools import product
from unittest.mock import patch

from test_history import _State
from test_split import DAY, NOW, _offer, _ok, _segment
from viajante import evidence
from viajante import mcp_handlers as h
from viajante.combinations import _paths, _Ticket
from viajante.flight_evidence import _report_with_evidence
from viajante.models import FlightQuery, RoundTrip


def _pool(stage, size, rng):
    pool = []
    for index in range(size):
        start = NOW + timedelta(hours=stage * 6, minutes=rng.randrange(240))
        pool.append(
            _Ticket(
                index,
                str(index),
                Decimal(rng.randrange(1, 5)),
                start,
                start + timedelta(minutes=rng.randrange(60, 180)),
                "stamp",
                False,
            )
        )
    return pool


class ExactPathTests(unittest.TestCase):
    def test_compare_to_exhaustive_enumeration_with_ties(self):
        rng = random.Random(3)
        for size in (2, 3, 4, 5):
            for minimum, maximum in ((0, None), (120, 300), (200, 230), (900, None)):
                pools = [_pool(i, 4, rng) for i in range(size)]
                expected = sorted(
                    (sum(t.price for t in path), tuple(t.index for t in path))
                    for path in product(*pools)
                    if all(
                        b.departure - a.arrival >= timedelta(minutes=minimum)
                        and (
                            maximum is None or b.departure - a.arrival <= timedelta(minutes=maximum)
                        )
                        for a, b in zip(path, path[1:], strict=False)
                    )
                )
                self.assertEqual(_paths(pools, minimum, maximum, 7), (len(expected), expected[:7]))

    def test_trillion_paths_have_exact_count_and_a_bounded_shortlist(self):
        rng = random.Random(1)
        pools = [_pool(i * 2, 100, rng) for i in range(6)]
        count, paths = _paths(pools, 180, None, 5)
        self.assertEqual(count, 10**12)
        self.assertEqual(len(paths), 5)
        self.assertEqual(paths, sorted(paths))
        self.assertEqual(paths[0][0], 6)
        pools[1] = []
        self.assertEqual(_paths(pools, 0, None, 1), (0, []))


class CombinationTests(_State):
    def setUp(self):
        super().setUp()
        evidence.clear()
        self.addCleanup(evidence.clear)
        self.a = _segment("MAD", "BCN", "06:00", "07:00")
        self.b = _segment("BCN", "CDG", "10:00", "12:00")
        self.c = _segment("CDG", "FCO", "15:00", "17:00")
        self.q1 = FlightQuery("MAD", "BCN", DAY)
        self.q2 = FlightQuery("BCN", "CDG", DAY)
        self.q3 = FlightQuery("CDG", "FCO", DAY)

    def shop(self, *rows, currency="EUR"):
        report = _report_with_evidence(
            rows, searched_at=NOW, locale="en", currency=currency, fetch_backend="sweep", fetch_ms=1
        )
        h._CACHE.clear()
        with patch.object(h, "search_flights", return_value=report):
            result = h.search_flights_tool(
                [f"{r.query.origin}-{r.query.destination}:{DAY}" for r in rows],
                currency=currency,
                incremental=True,
            )
        return [{"result_id": result["result_id"], "query_index": i} for i in range(len(rows))]

    def test_exact_cents_unprotected_and_gap_boundaries(self):
        legs = self.shop(
            _ok(
                self.q1,
                [
                    _offer(1.1, [self.a]),
                    _offer(1.1, [self.a]),
                    _offer(1, [replace(self.a, arrival="07:01")]),
                ],
            ),
            _ok(self.q2, [_offer(2.2, [self.b])]),
            _ok(self.q3, [_offer(3.3, [self.c])]),
        )
        with patch.object(h, "search_flights", side_effect=AssertionError):
            data = h.combine_flights_tool(legs, max_connection_minutes=180)
        self.assertEqual(data["eligible_combinations"], 2)
        self.assertEqual(data["feasible_combinations"], 1)
        self.assertEqual(data["rejected_offers"], {"duplicate": 1})
        (itinerary,) = data["itineraries"]
        self.assertEqual(itinerary["connection_minutes"], [180, 180])
        self.assertEqual(itinerary["total"], 6.6)
        self.assertTrue(itinerary["split_ticket"])
        self.assertFalse(itinerary["connection_protected"])
        self.assertTrue(
            all(
                t["evidence_id"].startswith("gf_") and t["retrieved_at"] for t in itinerary["parts"]
            )
        )
        self.assertEqual(
            h.combine_flights_tool(legs, min_connection_minutes=181)["itineraries"], []
        )

    def test_bad_segment_never_proves_connection(self):
        for invalid in (
            replace(self.a, arrival_date=None),
            replace(self.a, origin="LHR"),
            replace(self.a, destination="CDG"),
            replace(self.a, arrival="05:59"),
            replace(self.a, departure_date=DAY + timedelta(days=1)),
        ):
            legs = self.shop(
                _ok(self.q1, [_offer(50, [invalid])]), _ok(self.q2, [_offer(25, [self.b])])
            )
            data = h.combine_flights_tool(legs)
            self.assertEqual(data["rejected_offers"], {"evidence_unproven": 1})
            self.assertEqual(data["completeness"], "partial")
            self.assertEqual(data["itineraries"], [])

    def test_utc_gap_and_ambiguous_clock(self):
        q1 = FlightQuery("LHR", "CDG", DAY)
        leg = _segment("LHR", "CDG", "06:00", "08:00")
        legs = self.shop(_ok(q1, [_offer(50, [leg])]), _ok(self.q3, [_offer(25, [self.c])]))
        self.assertEqual(
            h.combine_flights_tool(legs)["itineraries"][0]["connection_minutes"], [420]
        )
        # Sunday when UK clocks roll back.
        day = DAY.replace(year=DAY.year + 1, month=10, day=31)
        day -= timedelta(days=(day.weekday() + 1) % 7)
        ambiguous = _segment("LHR", "CDG", "01:30", "05:00", on=day)
        legs = self.shop(
            _ok(replace(q1, departure_date=day), [_offer(50, [ambiguous])]),
            _ok(
                replace(self.q3, departure_date=day),
                [_offer(25, [_segment("CDG", "FCO", "12:00", "14:00", on=day)])],
            ),
        )
        self.assertEqual(h.combine_flights_tool(legs)["itineraries"], [])

    def test_only_exact_one_way_references(self):
        legs = self.shop(_ok(self.q1, [_offer(30, [self.a])]), _ok(self.q2, [_offer(20, [self.b])]))
        for invalid in (
            {"result_id": "unknown"},
            {"result_id": legs[0]["result_id"]},
            dict(legs[0], query_index=True),
            dict(legs[0], price=1),
            dict(legs[0], query_index=-1),
        ):
            with self.assertRaises(ValueError):
                h.combine_flights_tool([invalid, legs[1]])
        for options in (
            dict(top=51),
            dict(min_connection_minutes=-1),
            dict(max_connection_minutes=170),
        ):
            with self.assertRaises(ValueError):
                h.combine_flights_tool(legs, **options)
        with self.assertRaisesRegex(ValueError, "same airport"):
            h.combine_flights_tool(legs[::-1])
        for q, code, reason in (
            (self.q2, "USD", "currency"),
            (replace(self.q2, adults=2), "EUR", "passenger"),
        ):
            other = self.shop(_ok(q, [_offer(25, [self.b])]), currency=code)
            with self.assertRaisesRegex(ValueError, reason):
                h.combine_flights_tool([legs[0], other[0]])
        rt = RoundTrip("MAD", "BCN", DAY, DAY + timedelta(days=2))
        ref = self.shop(_ok(rt, [_offer(150, [self.a])]))
        with self.assertRaisesRegex(ValueError, "one-way"):
            h.combine_flights_tool(ref + [legs[1]])
