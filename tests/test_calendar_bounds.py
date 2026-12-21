"""Round-trip calendars skip return pages that cannot change a day's row. Offline."""

from __future__ import annotations

import _isolate  # noqa: F401
import random
import unittest
import unittest.mock
from dataclasses import replace
from datetime import date

from test_google_flights_public import _context
from test_public_rt_dates_batch import START, _BatchClient, _echo, _Pages, _search, _SerialClient
from viajante.dates import search_dates, search_flex
from viajante.google_flights import RawFlightCard
from viajante.google_flights_public import PublicGoogleFlightsHttpSource
from viajante.models import RawJourneyLeg, RawSegment


def _stops_text(stops: int) -> str:
    return "Nonstop" if stops == 0 else f"{stops} stop" + "s" * (stops > 1)


def _flight(route: tuple[str, str], day: date, clock: str, price: int, stops: int, hours: int):
    origin, dest = route
    points = [origin, *["KUL", "BKK"][:stops], dest]
    segments = tuple(
        RawSegment(a, b, clock, "20:00", "Test Air", f"TA{clock[:2]}{index + 1}", day, "TA")
        for index, (a, b) in enumerate(zip(points, points[1:], strict=False))
    )
    leg = RawJourneyLeg(clock, "20:00", f"{hours} hr", _stops_text(stops), segments)
    return RawFlightCard(
        "Test Air", clock, "20:00", f"{hours} hr", _stops_text(stops), f"€{price}", legs=(leg,)
    )


class _Board(_Pages):
    """Days whose listed fare is each outbound's cheapest package, as Google lists it."""

    def __init__(self, days, *, lie: int = 0) -> None:
        super().__init__(len(days), 0)
        self.trips = [self._two_stops(trip) for trip in self.trips]
        self.html.clear()
        self.returns: dict[str, tuple[int, int]] = {}
        probe = PublicGoogleFlightsHttpSource(currency="EUR", client=object())
        for index, (trip, outbounds) in enumerate(zip(self.trips, days, strict=True)):
            board = []
            for slot, (stops, hours, packages) in enumerate(outbounds):
                clock = f"{6 + slot:02d}:{index:02d}"
                listed = min(price for price, _stops, _hours in packages) + lie
                card = _flight(("HAN", "SIN"), trip.departure_date, clock, listed, stops, hours)
                board.append(card)
                url = probe._url(trip, card.legs[0])
                page = f"ret-{index}-{slot}"
                self.returns[url] = (index, slot)
                self.html[url] = _context() + _echo(clock) + f'<div data-page="{page}"></div>'
                self.cards[page] = tuple(
                    _flight(("SIN", "HAN"), trip.return_date, "09:00", price, back, length)
                    for price, back, length in packages
                )
            self.html[probe._url(trip)] = _context() + f'<div data-page="out-{index}"></div>'
            self.cards[f"out-{index}"] = tuple(board)

    @staticmethod
    def _two_stops(trip):
        return replace(trip, max_stops=2)


def _rows(report):
    return [row.to_dict("EUR") for row in report.days]


def _compare(case: unittest.TestCase, board: _Board, **extra) -> list[tuple[int, int]]:
    """Rows from the bounded batch against the serial path, which reads every candidate."""
    with unittest.mock.patch("test_public_rt_dates_batch.search_dates", _two_stop_search):
        every, _ = _search(_SerialClient(board), board, **extra)
        client = _BatchClient(board)
        bounded, _ = _search(client, board, **extra)
    case.assertEqual(_rows(every), _rows(bounded))
    return [board.returns[url] for url in client.urls if url in board.returns]


def _two_stop_search(*args, **kwargs):
    return search_dates(*args, **{**kwargs, "max_stops": 2})


class CalendarBoundTests(unittest.TestCase):
    def test_a_connecting_route_reads_the_ties_and_the_nonstop(self) -> None:
        board = _Board(
            [
                [
                    (1, 14, [(500, 1, 14), (640, 0, 9)]),
                    (1, 12, [(500, 1, 14)]),
                    (1, 13, [(610, 1, 14)]),
                    (0, 4, [(700, 0, 4), (720, 1, 9)]),
                    (1, 15, [(710, 1, 14)]),
                    (0, 5, [(900, 0, 4)]),
                ]
            ]
        )
        self.assertEqual(sorted(_compare(self, board)), [(0, 0), (0, 1), (0, 3)])

    def test_a_nonstop_outbound_may_still_hold_the_cheapest_connecting_package(self) -> None:
        # Slot 1 is nonstop out and one stop back: cheaper than any connecting outbound.
        board = _Board(
            [
                [
                    (0, 4, [(400, 0, 4)]),
                    (0, 5, [(450, 1, 9)]),
                    (1, 9, [(600, 1, 9)]),
                    (0, 6, [(650, 0, 4)]),
                ]
            ]
        )
        self.assertEqual(sorted(_compare(self, board)), [(0, 0), (0, 1), (0, 2)])

    def test_random_boards_match_reading_every_return_page(self) -> None:
        rng = random.Random(7)
        read = total = 0
        for _ in range(60):
            days = [
                [
                    (
                        rng.randint(0, 2),
                        rng.randint(4, 15),
                        [
                            (rng.randrange(400, 900, 20), rng.randint(0, 2), rng.randint(4, 15))
                            for _ in range(rng.randint(1, 4))
                        ],
                    )
                    for _ in range(rng.randint(1, 8))
                ]
                for _ in range(rng.randint(1, 10))
            ]
            extra = rng.choice(
                [{}, {"sort": "fare"}, {"max_duration_hours": 22}, {"price_cap": 700}]
            )
            read += len(_compare(self, _Board(days), **extra))
            total += sum(len(day) for day in days)
        self.assertLess(read, total * 0.7)

    def test_a_package_below_its_listed_fare_turns_the_skipping_off(self) -> None:
        days = [[(1, 10, [(500 + 50 * slot, 1, 10)]) for slot in range(6)] for _ in range(2)]
        honest = _compare(self, _Board([[*day, (0, 4, [(480, 0, 4)])] for day in days]))
        self.assertLess(len(honest), 14)
        lying = _compare(self, _Board([[*day, (0, 4, [(480, 0, 4)])] for day in days], lie=5))
        self.assertEqual(len(lying), 14)

    def test_a_flex_search_still_reads_every_candidate(self) -> None:
        board = _Board([[(1, 10, [(500 + 50 * slot, 1, 10)]) for slot in range(4)]] * 3)
        client = _BatchClient(board)
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client)
        with unittest.mock.patch(
            "viajante.google_flights_public.parse_shopping_page", side_effect=board.parse
        ):
            around = board.trips[1].departure_date
            search_flex(
                "HAN",
                "SIN",
                around,
                1,
                adults=2,
                trip="rt",
                nights=7,
                max_stops=2,
                currency="EUR",
                source=source,
            )
        self.assertEqual(around, date(START.year, START.month, START.day + 1))
        self.assertEqual(len({url for url in client.urls if url in board.returns}), 12)


if __name__ == "__main__":
    unittest.main()
