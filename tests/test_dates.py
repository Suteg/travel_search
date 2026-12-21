from __future__ import annotations

import _isolate  # noqa: F401
import io
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from viajante.cli import main
from viajante.control import SearchCancelled, SearchDeadline, current_control
from viajante.dates import (
    EMPTY_DAY_MARK,
    MAX_DATE_WINDOW_DAYS,
    MAX_FLEX_DAYS,
    _rank_date_rows,
    _row_from_day_error,
    calendar_trip,
    cheapest_priced_day,
    flex_window,
    format_sparkline,
    format_summary_line,
    format_week_calendar,
    parse_route_pair,
    resolve_date_trip,
    search_dates,
    search_flex,
    validate_date_window,
)
from viajante.flight_filters import parse_depart_window, parse_named_clock
from viajante.flight_offers import _normalize_offer
from viajante.google_flights import GoogleFlightsRejected, RawFlightCard, google_flights_url
from viajante.models import (
    MIN_PRICED_DAYS_FOR_SUMMARY,
    DateCalendarReport,
    DatePriceRow,
    FlexSearchReport,
    RawJourneyLeg,
    RawLayover,
    RawSegment,
    RoundTrip,
    SearchErrorCode,
    owned_calendar_summary,
)
from viajante.typical import MIN_DAILY_PRICES


class _FrozenDate(date):
    @classmethod
    def today(cls) -> date:
        return date(2026, 8, 20)


_patchers: list[object] = []


def setUpModule() -> None:
    p1 = patch("viajante.dates.date", _FrozenDate)
    p2 = patch("viajante.cli.date", _FrozenDate)
    p1.start()
    p2.start()
    _patchers.extend([p1, p2])


def tearDownModule() -> None:
    while _patchers:
        _patchers.pop().stop()  # type: ignore[attr-defined]


class FakeDaySource:
    """Per-day shopping source: each day answers the cards the test gives it, or raises."""

    def __init__(
        self,
        cards: dict[date, tuple[RawFlightCard, ...]] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.cards = cards or {}
        self.error = error
        self.closed = False
        self.fetch_calls = 0
        self.fetched_queries: list[object] = []
        self.config = SimpleNamespace(html_lang="en", currency="EUR")

    def fetch(self, query):
        self.fetch_calls += 1
        self.fetched_queries.append(query)
        if self.error is not None:
            raise self.error
        return self.cards.get(query.departure_date, ())

    def close(self) -> None:
        self.closed = True


def _shopped(*days: tuple[date, float | None]) -> dict[date, tuple[RawFlightCard, ...]]:
    """Per-day answers: a priced day gets one card at its price, an unpriced day gets none."""
    return {day: (_card(price=f"€{price:g}"),) if price is not None else () for day, price in days}


def _card(**kwargs: object) -> RawFlightCard:
    fields: dict[str, object] = {
        "airline": "Iberia",
        "departure": "08:00",
        "arrival": "09:20",
        "duration": "1 hr 20 min",
        "stops": "Nonstop",
        "price": "€90",
    }
    fields.update(kwargs)
    return RawFlightCard(**fields)  # type: ignore[arg-type]


def _overnight_card(
    *,
    city: str = "IST",
    inbound_arr: str | None = "22:00",
    outbound_dep: str | None = "08:00",
    hours: float | None = 10.0,
    price: str = "€30",
    origin: str = "JFK",
    dest: str = "LHR",
) -> RawFlightCard:
    return _card(
        stops="1 stop",
        layover_city=city,
        layover_hours=hours,
        duration="20 hr",
        price=price,
        legs=(
            RawJourneyLeg(
                departure="10:00",
                arrival="20:00",
                duration="20 hr",
                stops="1 stop",
                segments=(
                    RawSegment(
                        origin=origin, destination=city, departure="10:00", arrival=inbound_arr
                    ),
                    RawSegment(
                        origin=city, destination=dest, departure=outbound_dep, arrival="20:00"
                    ),
                ),
                layovers=(RawLayover(city=city, hours=hours),),
            ),
        ),
    )


def _flex_shop_source(*cards: RawFlightCard) -> FakeDaySource:
    chosen = date(2026, 9, 12)
    return FakeDaySource(
        cards={
            **_shopped((date(2026, 9, 11), 180.0), (chosen, 90.0), (date(2026, 9, 13), 140.0)),
            chosen: cards,
        },
    )


class DateWindowTests(unittest.TestCase):
    def test_route_pair(self) -> None:
        self.assertEqual(parse_route_pair("mad-lhr"), ("mad", "lhr"))
        with self.assertRaises(ValueError):
            parse_route_pair("MAD")

    def test_window_cap(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            validate_date_window(date(2026, 9, 1), date(2026, 10, 3), today=date(2026, 8, 14))
        self.assertIn(str(MAX_DATE_WINDOW_DAYS), str(ctx.exception))

    def test_past_start_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            validate_date_window(date(2026, 8, 1), date(2026, 8, 7), today=date(2026, 8, 14))

    def test_nights_implies_round_trip(self) -> None:
        kind, nights = resolve_date_trip("one-way", 5)
        self.assertEqual(kind, "rt")
        self.assertEqual(nights, 5)
        trip = calendar_trip("BOS", "LHR", date(2026, 11, 1), nights=5)
        self.assertIsInstance(trip, RoundTrip)
        self.assertEqual(trip.return_date, date(2026, 11, 6))
        self.assertEqual(trip.children, 0)
        self.assertEqual(trip.infants_in_seat, 0)
        self.assertEqual(trip.infants_on_lap, 0)

    def test_round_trip_without_nights_is_invalid(self) -> None:
        with self.assertRaises(ValueError):
            resolve_date_trip("rt", None)
        with self.assertRaises(ValueError):
            resolve_date_trip("multi", 5)


class DateSearchTests(unittest.TestCase):
    def test_fake_source_fills_a_window(self) -> None:
        source = FakeDaySource(
            _shopped((date(2026, 9, 1), 45.0), (date(2026, 9, 2), None), (date(2026, 9, 3), 52.0))
        )
        report = search_dates("JFK", "LHR", date(2026, 9, 1), date(2026, 9, 3), source=source)
        self.assertEqual(len(report.days), 3)
        self.assertEqual(report.trip, "one-way")
        self.assertIsNone(report.nights)
        self.assertEqual(report.days[0].price, 45.0)
        self.assertEqual(report.days[0].status, "ok")
        self.assertEqual(report.days[1].status, "empty")
        self.assertEqual(report.days[2].price, 52.0)
        self.assertTrue(source.closed)

    def test_a_later_round_trip_batch_failure_keeps_days_already_priced(self) -> None:
        card = _card(price="€410")

        class Transport:
            def fetch_round_trip_window(self, trips, on_day, can_change=None):
                on_day(0, (card,))
                raise RuntimeError("batch broke")

            def fetch(self, trip):
                raise AssertionError("a round-trip window is one bounded batch")

            def fetch_many(self, trips):
                raise AssertionError("a round-trip window does not use one-way fetch_many")

            def close(self) -> None:
                return None

        report = search_dates(
            "BOS",
            "LHR",
            date(2026, 11, 1),
            date(2026, 11, 2),
            nights=5,
            source=Transport(),
            currency="USD",
        )
        self.assertEqual(report.days[0].price, 410.0)
        self.assertEqual(report.days[0].status, "ok")
        self.assertEqual(report.days[1].status, "error")
        self.assertEqual(report.days[1].error.code, SearchErrorCode.FETCH_FAILED)

    def test_a_cancelled_round_trip_window_is_not_stored_as_day_errors(self) -> None:
        class Transport:
            def fetch_round_trip_window(self, trips, on_day, can_change=None):
                on_day(0, (_card(price="€410"),))
                raise SearchCancelled()

            def fetch(self, trip):
                raise AssertionError("a round-trip window is one bounded batch")

            def close(self) -> None:
                return None

        with self.assertRaises(SearchCancelled):
            search_dates(
                "BOS",
                "LHR",
                date(2026, 11, 1),
                date(2026, 11, 2),
                nights=5,
                source=Transport(),
                currency="USD",
            )

    def test_rejected_calendar_marks_every_day(self) -> None:
        source = FakeDaySource(error=GoogleFlightsRejected("nope"))
        report = search_dates("JFK", "LHR", date(2026, 9, 1), date(2026, 9, 2), source=source)
        self.assertEqual(report.days[0].status, "error")
        self.assertEqual(report.days[0].error.code, SearchErrorCode.REJECTED)
        self.assertEqual(report.days[1].error.code, SearchErrorCode.REJECTED)
        self.assertIsNone(report.days[0].typical)
        self.assertIsNone(report.days[0].vs_typical)
        self.assertNotIn("typical", report.days[0].to_dict(currency="EUR"))

    def test_rejected_day_is_an_error_not_empty_inventory(self) -> None:
        row = _row_from_day_error(
            date(2026, 9, 1),
            GoogleFlightsRejected("provider rejection"),
            None,
        )
        self.assertEqual(row.status, "error")
        self.assertEqual(row.error.code, SearchErrorCode.REJECTED)

    def test_progress_follows_each_completed_day(self) -> None:
        events: list[tuple[str, object]] = []
        card = _card(price="€410")

        class Transport:
            def fetch_round_trip_window(self, trips, on_day, can_change=None):
                events.append(("batch", len(trips)))
                for index, trip in enumerate(trips):
                    events.append(("complete", trip.departure_date))
                    on_day(index, (card,))

            def fetch(self, trip):
                raise AssertionError("a round-trip window is one bounded batch")

            def fetch_many(self, trips):
                raise AssertionError("a round-trip window does not use one-way fetch_many")

            def close(self) -> None:
                return None

        def progress(line: str) -> None:
            if line.startswith("["):
                events.append(("progress", line))

        report = search_dates(
            "BOS",
            "LHR",
            date(2026, 11, 1),
            date(2026, 11, 3),
            nights=5,
            source=Transport(),
            progress=progress,
            currency="USD",
        )
        self.assertEqual([row.return_date for row in report.days][0], date(2026, 11, 6))
        self.assertEqual(
            [kind for kind, _value in events],
            [
                "batch",
                "complete",
                "progress",
                "complete",
                "progress",
                "complete",
                "progress",
            ],
        )
        self.assertEqual(
            [value for kind, value in events if kind == "progress"],
            [
                "[1/3] BOS -> LHR 2026-11-01",
                "[2/3] BOS -> LHR 2026-11-02",
                "[3/3] BOS -> LHR 2026-11-03",
            ],
        )

    def test_one_way_batch_reports_progress_after_the_provider_call(self) -> None:
        events: list[tuple[str, object]] = []
        card = _card()

        class Transport:
            def fetch_many(self, trips):
                events.append(("fetch_many", len(trips)))
                return [(card,)] * len(trips)

            def fetch(self, trip):
                raise AssertionError("one-way batch does not fetch a day at a time")

            def close(self) -> None:
                return None

        def progress(line: str) -> None:
            if line.startswith("["):
                events.append(("progress", line))

        search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 3),
            source=Transport(),
            progress=progress,
            currency="USD",
        )
        self.assertEqual(
            events,
            [
                ("fetch_many", 3),
                ("progress", "[1/3] JFK -> LHR 2026-09-01"),
                ("progress", "[2/3] JFK -> LHR 2026-09-02"),
                ("progress", "[3/3] JFK -> LHR 2026-09-03"),
            ],
        )

    def test_one_way_deadline_days_do_not_emit_progress(self) -> None:
        events: list[str] = []
        card = _card()

        class Transport:
            def fetch_many(self, trips):
                return [(card,), SearchDeadline(), SearchDeadline()]

            def fetch(self, trip):
                raise AssertionError("one-way batch does not fetch a day at a time")

            def close(self) -> None:
                return None

        def progress(line: str) -> None:
            if line.startswith("["):
                events.append(line)

        report = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 3),
            source=Transport(),
            progress=progress,
            currency="USD",
        )
        self.assertEqual([row.status for row in report.days], ["ok", "error", "error"])
        self.assertEqual(report.days[0].price, 90.0)
        self.assertEqual(report.days[1].error.code, SearchErrorCode.DEADLINE)
        self.assertEqual(report.days[2].error.code, SearchErrorCode.DEADLINE)
        self.assertEqual(events, ["[1/3] JFK -> LHR 2026-09-01"])

    def test_serial_round_trip_deadline_before_a_day_fills_the_rest(self) -> None:
        events: list[str] = []
        fetched: list[date] = []
        card = _card()

        class Transport:
            def fetch(self, trip):
                fetched.append(trip.departure_date)
                control = current_control()
                if control is None:
                    raise RuntimeError("deadline_seconds did not install a control")
                control.deadline_at = control.clock()
                control.mark_cut()
                return (card,)

            def close(self) -> None:
                return None

        def progress(line: str) -> None:
            if line.startswith("["):
                events.append(line)

        report = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 3),
            nights=5,
            source=Transport(),
            progress=progress,
            currency="USD",
            deadline_seconds=30,
        )
        self.assertEqual(fetched, [date(2026, 9, 1)])
        self.assertEqual([row.status for row in report.days], ["ok", "error", "error"])
        self.assertEqual(report.days[1].error.code, SearchErrorCode.DEADLINE)
        self.assertEqual(report.days[2].error.code, SearchErrorCode.DEADLINE)
        self.assertEqual(events, ["[1/3] JFK -> LHR 2026-09-01"])

    def test_serial_round_trip_deadline_result_skips_the_rest(self) -> None:
        events: list[str] = []
        fetched: list[date] = []
        card = _card()

        class Transport:
            def fetch(self, trip):
                fetched.append(trip.departure_date)
                if len(fetched) > 1:
                    raise SearchDeadline()
                return (card,)

            def close(self) -> None:
                return None

        def progress(line: str) -> None:
            if line.startswith("["):
                events.append(line)

        report = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 3),
            nights=5,
            source=Transport(),
            progress=progress,
            currency="USD",
        )
        self.assertEqual(fetched, [date(2026, 9, 1), date(2026, 9, 2)])
        self.assertEqual([row.status for row in report.days], ["ok", "error", "error"])
        self.assertEqual(report.days[1].error.code, SearchErrorCode.DEADLINE)
        self.assertEqual(report.days[2].error.code, SearchErrorCode.DEADLINE)
        self.assertEqual(events, ["[1/3] JFK -> LHR 2026-09-01"])

    def test_unnamed_sort_stays_date_order(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 90.0), (date(2026, 9, 2), 40.0)))
        report = search_dates("JFK", "LHR", date(2026, 9, 1), date(2026, 9, 2), source=source)
        self.assertEqual(
            [row.departure_date for row in report.days],
            [date(2026, 9, 1), date(2026, 9, 2)],
        )
        self.assertEqual([row.price for row in report.days], [90.0, 40.0])

    def test_duration_sort_keeps_compact_cells_after_shopped_hours(self) -> None:
        rows = (
            DatePriceRow(departure_date=date(2026, 9, 1), price=40.0),
            DatePriceRow(
                departure_date=date(2026, 9, 2),
                price=90.0,
                duration_hours=8.0,
            ),
            DatePriceRow(
                departure_date=date(2026, 9, 3),
                price=50.0,
                duration_hours=2.0,
            ),
        )
        ranked = _rank_date_rows(rows, "duration")
        self.assertEqual(
            [row.departure_date for row in ranked],
            [date(2026, 9, 3), date(2026, 9, 2), date(2026, 9, 1)],
        )
        self.assertIsNone(ranked[2].duration_hours)
        self.assertNotIn("duration_hours", ranked[2].to_dict(currency="EUR"))

    def test_named_duration_sort_reorders_two_shopped_days(self) -> None:
        source = FakeDaySource(
            cards={
                date(2026, 9, 1): (_card(price="€40", duration="8 hr"),),
                date(2026, 9, 2): (_card(price="€120", duration="2 hr"),),
            },
        )
        unnamed = search_dates("JFK", "LHR", date(2026, 9, 1), date(2026, 9, 2), source=source)
        self.assertEqual(
            [row.departure_date for row in unnamed.days],
            [date(2026, 9, 1), date(2026, 9, 2)],
        )
        self.assertEqual(unnamed.days[0].price, 40.0)
        self.assertEqual(unnamed.days[0].duration_hours, 8.0)
        self.assertEqual(unnamed.days[1].duration_hours, 2.0)
        ranked = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 2),
            sort="duration",
            source=source,
        )
        self.assertEqual(
            [row.departure_date for row in ranked.days],
            [date(2026, 9, 2), date(2026, 9, 1)],
        )
        self.assertEqual([row.duration_hours for row in ranked.days], [2.0, 8.0])
        self.assertEqual(ranked.days[0].price, 120.0)

    def test_fare_sort_uses_owned_price(self) -> None:
        source = FakeDaySource(
            _shopped((date(2026, 9, 1), 90.0), (date(2026, 9, 2), None), (date(2026, 9, 3), 40.0))
        )
        unnamed = search_dates("JFK", "LHR", date(2026, 9, 1), date(2026, 9, 3), source=source)
        self.assertEqual(
            [row.departure_date for row in unnamed.days],
            [date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3)],
        )
        ranked = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 3),
            sort="fare",
            source=source,
        )
        self.assertEqual(
            [row.departure_date for row in ranked.days],
            [date(2026, 9, 3), date(2026, 9, 1), date(2026, 9, 2)],
        )
        self.assertEqual(ranked.days[0].price, 40.0)
        self.assertEqual(ranked.days[1].price, 90.0)
        self.assertIsNone(ranked.days[2].price)
        priced = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 3),
            sort="price",
            source=source,
        )
        self.assertEqual(
            [row.departure_date for row in priced.days],
            [date(2026, 9, 3), date(2026, 9, 1), date(2026, 9, 2)],
        )

    def test_price_sort_shows_each_day_cheapest_fare_not_its_ranked_winner(self) -> None:
        # Day 1's cheapest fare is a 100 LCC that costs 160 with the bag buffer, so its ranked
        # winner is the 120 legacy fare. Sorting by price must show and place it at 100.
        source = FakeDaySource(
            cards={
                **_shopped((date(2026, 9, 1), 100.0), (date(2026, 9, 2), 110.0)),
                date(2026, 9, 1): (
                    _card(airline="Ryanair", price="€100"),
                    _card(airline="Iberia", price="€120"),
                ),
                date(2026, 9, 2): (_card(airline="Iberia", price="€110"),),
            },
        )
        priced = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 2),
            sort="price",
            baggage_buffer=60,
            source=source,
        )
        self.assertEqual(
            [row.departure_date for row in priced.days],
            [date(2026, 9, 1), date(2026, 9, 2)],
        )
        self.assertEqual(priced.days[0].price, 100.0)
        self.assertEqual(priced.days[0].airline, "Ryanair")
        self.assertEqual(priced.days[0].baggage_buffer, 60)
        ranked = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 2),
            sort="ranked",
            baggage_buffer=60,
            source=source,
        )
        self.assertEqual(
            [row.departure_date for row in ranked.days],
            [date(2026, 9, 2), date(2026, 9, 1)],
        )
        self.assertEqual(ranked.days[1].price, 120.0)
        self.assertEqual(ranked.days[1].airline, "Iberia")
        self.assertEqual(ranked.days[1].baggage_buffer, 0)

    def test_unknown_sort_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            search_dates(
                "JFK",
                "LHR",
                date(2026, 9, 1),
                date(2026, 9, 2),
                sort="fastest",  # type: ignore[arg-type]
            )

    def test_summary_and_typical_use_each_days_cheapest_fare_under_the_default_sort(self) -> None:
        # Day 1's cheapest fare is a 100 LCC (160 with the buffer), so its ranked winner is the
        # 120 legacy fare. The summary and typical are fare statistics on the same base as flex
        # (each day's cheapest fare), whatever the row sort. The row still shows its winner.
        source = FakeDaySource(
            cards={
                **_shopped(
                    (date(2026, 9, 1), 120.0), (date(2026, 9, 2), 110.0), (date(2026, 9, 3), 130.0)
                ),
                date(2026, 9, 1): (
                    _card(airline="Ryanair", price="€100"),
                    _card(airline="Iberia", price="€120"),
                ),
                date(2026, 9, 2): (_card(airline="Iberia", price="€110"),),
                date(2026, 9, 3): (_card(airline="Iberia", price="€130"),),
            },
        )
        report = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 3),
            baggage_buffer=60,
            source=source,
        )
        assert report.summary is not None
        self.assertEqual(report.summary.min_price, 100.0)
        self.assertEqual(report.summary.cheapest_date, date(2026, 9, 1))
        self.assertEqual(report.summary.median_price, 110.0)
        self.assertEqual(report.days[0].price, 120.0)
        self.assertEqual(report.days[0].typical, 110.0)

    def test_round_trip_calendar_fills_return_dates_and_does_not_invent_fares(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 11, 1), 410.0), (date(2026, 11, 2), None)))
        report = search_dates(
            "BOS",
            "LHR",
            date(2026, 11, 1),
            date(2026, 11, 2),
            trip="rt",
            nights=5,
            source=source,
        )
        self.assertEqual(report.trip, "rt")
        self.assertEqual(report.nights, 5)
        self.assertEqual(report.fetch_backend, "calendar")
        self.assertEqual(report.days[0].price, 410.0)
        self.assertEqual(report.days[0].return_date, date(2026, 11, 6))
        self.assertEqual(report.days[1].status, "empty")
        self.assertIsNone(report.days[1].price)
        self.assertEqual(report.days[1].return_date, date(2026, 11, 7))
        self.assertTrue(source.closed)

    def test_round_trip_calendar_miss_sweeps_packaged_stays(self) -> None:
        source = FakeDaySource(
            cards={
                date(2026, 11, 1): (
                    RawFlightCard(
                        airline="British Airways",
                        departure="18:00",
                        arrival="06:00",
                        duration="7 hr",
                        stops="Nonstop",
                        price="€410",
                    ),
                ),
            },
        )
        report = search_dates(
            "BOS",
            "LHR",
            date(2026, 11, 1),
            date(2026, 11, 2),
            nights=5,
            source=source,
        )
        self.assertEqual(report.fetch_backend, "calendar")
        self.assertEqual(report.trip, "rt")
        self.assertEqual(source.fetch_calls, 2)
        self.assertEqual(report.days[0].price, 410.0)
        self.assertEqual(report.days[0].return_date, date(2026, 11, 6))
        self.assertEqual(report.days[1].status, "empty")
        self.assertIsNone(report.days[1].price)


class CalendarPresentationTests(unittest.TestCase):
    def test_summary_floor_matches_typical(self) -> None:
        self.assertEqual(MIN_PRICED_DAYS_FOR_SUMMARY, MIN_DAILY_PRICES)
        self.assertEqual(MIN_PRICED_DAYS_FOR_SUMMARY, 3)

    def test_summary_uses_only_priced_days_and_skips_empty(self) -> None:
        summary = owned_calendar_summary(
            (
                (date(2026, 9, 1), 81.0),
                (date(2026, 9, 2), None),
                (date(2026, 9, 3), 67.0),
                (date(2026, 9, 4), 120.0),
                (date(2026, 9, 5), 0.0),
            )
        )
        assert summary is not None
        self.assertEqual(summary.min_price, 67.0)
        self.assertEqual(summary.median_price, 81.0)
        self.assertEqual(summary.max_price, 120.0)
        self.assertEqual(summary.cheapest_date, date(2026, 9, 3))
        self.assertEqual(summary.n_priced, 3)

    def test_summary_omitted_when_fewer_than_three_priced_days(self) -> None:
        self.assertIsNone(
            owned_calendar_summary(
                (
                    (date(2026, 9, 1), 40.0),
                    (date(2026, 9, 2), None),
                    (date(2026, 9, 3), 55.0),
                )
            )
        )

    def test_tied_min_picks_the_earliest_owned_day(self) -> None:
        summary = owned_calendar_summary(
            (
                (date(2026, 9, 2), 50.0),
                (date(2026, 9, 1), 50.0),
                (date(2026, 9, 3), 80.0),
            )
        )
        assert summary is not None
        self.assertEqual(summary.cheapest_date, date(2026, 9, 1))
        self.assertEqual(summary.min_price, 50.0)

    def test_search_dates_attaches_summary_from_owned_rows(self) -> None:
        source = FakeDaySource(
            _shopped(
                (date(2026, 9, 1), 81.0),
                (date(2026, 9, 2), None),
                (date(2026, 9, 3), 67.0),
                (date(2026, 9, 4), 90.0),
            )
        )
        report = search_dates("JFK", "LHR", date(2026, 9, 1), date(2026, 9, 4), source=source)
        assert report.summary is not None
        self.assertEqual(report.summary.min_price, 67.0)
        self.assertEqual(report.summary.median_price, 81.0)
        self.assertEqual(report.summary.max_price, 90.0)
        self.assertEqual(report.summary.cheapest_date, date(2026, 9, 3))
        self.assertEqual(report.summary.n_priced, 3)
        self.assertEqual(report.to_dict()["summary"]["cheapest_date"], "2026-09-03")
        self.assertEqual(report.days[0].typical, 81.0)
        self.assertEqual(report.days[0].vs_typical, "near")
        self.assertEqual(report.days[0].vs_typical_pct, 0)
        self.assertEqual(report.days[1].typical, None)
        self.assertEqual(report.days[2].vs_typical, "below")
        self.assertEqual(report.days[2].vs_typical_pct, -17)
        self.assertEqual(report.days[2].typical, 81.0)
        self.assertEqual(report.days[3].vs_typical, "above")
        self.assertEqual(report.days[0].typical_deal(currency="EUR"), "near typical 81 € (0%)")
        payload = report.days[2].to_dict(currency="EUR")
        self.assertEqual(payload["typical"], 81.0)
        self.assertEqual(payload["vs_typical"], "below")
        self.assertNotIn("typical", report.days[1].to_dict(currency="EUR"))

    def test_search_dates_omits_summary_when_the_grid_is_thin(self) -> None:
        source = FakeDaySource(
            _shopped((date(2026, 9, 1), 45.0), (date(2026, 9, 2), None), (date(2026, 9, 3), 52.0))
        )
        report = search_dates("JFK", "LHR", date(2026, 9, 1), date(2026, 9, 3), source=source)
        self.assertIsNone(report.summary)
        self.assertNotIn("summary", report.to_dict())
        for row in report.days:
            self.assertIsNone(row.typical)
            self.assertIsNone(row.vs_typical)
            self.assertIsNone(row.vs_typical_pct)
            self.assertIsNone(row.typical_deal(currency="EUR"))
            self.assertNotIn("typical", row.to_dict(currency="EUR"))
            self.assertNotIn("vs_typical", row.to_dict(currency="EUR"))
            self.assertNotIn("vs_typical_pct", row.to_dict(currency="EUR"))
            self.assertNotIn("typical_deal", row.to_dict(currency="EUR"))

    def test_empty_calendar_omits_the_typical_triple(self) -> None:
        source = FakeDaySource(_shopped())
        report = search_dates("JFK", "LHR", date(2026, 9, 1), date(2026, 9, 2), source=source)
        self.assertIsNone(report.summary)
        self.assertTrue(report.days)
        for row in report.days:
            self.assertEqual(row.status, "empty")
            self.assertIsNone(row.typical)
            self.assertIsNone(row.vs_typical)
            self.assertNotIn("typical", row.to_dict(currency="EUR"))

    def test_thin_report_does_not_keep_an_invented_typical(self) -> None:
        report = DateCalendarReport(
            searched_at=datetime(2026, 8, 11, 10, 32, 0),
            origin="JFK",
            destination="LHR",
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 1),
            days=(
                DatePriceRow(
                    departure_date=date(2026, 9, 1),
                    price=40.0,
                    typical=999.0,
                    vs_typical="below",
                    vs_typical_pct=-96,
                ),
            ),
            currency="EUR",
        )
        self.assertIsNone(report.summary)
        self.assertEqual(report.days[0].price, 40.0)
        self.assertIsNone(report.days[0].typical)
        self.assertIsNone(report.days[0].vs_typical)
        self.assertIsNone(report.days[0].vs_typical_pct)
        self.assertNotIn("typical", report.days[0].to_dict(currency="EUR"))

    def test_empty_row_rejects_typical(self) -> None:
        with self.assertRaises(ValueError):
            DatePriceRow(
                departure_date=date(2026, 9, 1),
                status="empty",
                typical=81.0,
                vs_typical="near",
                vs_typical_pct=0,
            )

    def test_week_calendar_marks_empty_days_and_does_not_invent(self) -> None:
        lines = format_week_calendar(
            (
                DatePriceRow(departure_date=date(2026, 9, 1), price=40.0),
                DatePriceRow(departure_date=date(2026, 9, 2), status="empty"),
                DatePriceRow(departure_date=date(2026, 9, 3), price=55.0),
            )
        )
        self.assertGreaterEqual(len(lines), 2)
        self.assertIn("Mon", lines[0])
        body = "\n".join(lines[1:])
        self.assertIn("40", body)
        self.assertIn("55", body)
        self.assertIn(EMPTY_DAY_MARK, body)
        self.assertNotIn("47", body)
        self.assertIn("1-3 Sep", body)

    def test_week_calendar_keeps_cents_and_wide_fares(self) -> None:
        lines = format_week_calendar(
            (
                DatePriceRow(departure_date=date(2026, 9, 1), price=40.5),
                DatePriceRow(departure_date=date(2026, 9, 2), price=123456),
            )
        )
        body = "\n".join(lines)
        self.assertIn("40.5", body)
        self.assertIn("123456", body)
        self.assertNotIn("41", body)

    def test_sparkline_marks_empty_and_skips_when_nothing_is_priced(self) -> None:
        spark = format_sparkline(
            (
                DatePriceRow(departure_date=date(2026, 9, 1), price=40.0),
                DatePriceRow(departure_date=date(2026, 9, 2), status="empty"),
                DatePriceRow(departure_date=date(2026, 9, 3), price=80.0),
            )
        )
        self.assertEqual(len(spark), 3)
        self.assertEqual(spark[1], EMPTY_DAY_MARK)
        self.assertEqual(spark[0], "▁")
        self.assertEqual(spark[2], "█")
        self.assertEqual(
            format_sparkline((DatePriceRow(departure_date=date(2026, 9, 1), status="empty"),)),
            "",
        )

    def test_sparkline_stays_date_order_when_rows_are_fare_sorted(self) -> None:
        chronological = (
            DatePriceRow(departure_date=date(2026, 9, 1), price=90.0),
            DatePriceRow(departure_date=date(2026, 9, 2), status="empty"),
            DatePriceRow(departure_date=date(2026, 9, 3), price=40.0),
        )
        ranked = _rank_date_rows(chronological, "fare")
        self.assertEqual(
            [row.departure_date for row in ranked],
            [date(2026, 9, 3), date(2026, 9, 1), date(2026, 9, 2)],
        )
        self.assertEqual(format_sparkline(ranked), format_sparkline(chronological))
        weeks = format_week_calendar(ranked)
        self.assertEqual(weeks, format_week_calendar(chronological))

    def test_summary_line_is_english(self) -> None:
        summary = owned_calendar_summary(
            (
                (date(2026, 9, 1), 40.0),
                (date(2026, 9, 2), 55.0),
                (date(2026, 9, 3), 90.0),
            )
        )
        assert summary is not None
        line = format_summary_line(summary, "EUR")
        self.assertIn("min 40 €", line)
        self.assertIn("median 55 €", line)
        self.assertIn("max 90 €", line)
        self.assertIn("cheapest 2026-09-01", line)
        self.assertIn("3 priced", line)


class DateCliTests(unittest.TestCase):
    def test_window_cap_is_rejected_before_search(self) -> None:
        with patch("viajante.cli.search_dates") as search:
            code = main(
                [
                    "dates",
                    "JFK-LHR",
                    "--from",
                    "2026-09-01",
                    "--to",
                    "2026-10-15",
                ]
            )
        self.assertEqual(code, 1)
        search.assert_not_called()

    def test_prints_compact_table(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 40.0), (date(2026, 9, 2), 55.0)))
        with patch("viajante.dates.GoogleFlightsHttpSource", return_value=source):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(
                    [
                        "dates",
                        "JFK-LHR",
                        "--from",
                        "2026-09-01",
                        "--to",
                        "2026-09-02",
                        "--fetch",
                        "sweep",
                    ]
                )
        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("JFK -> LHR", output)
        self.assertIn("2026-09-01", output)
        self.assertIn("40 USD", output)
        self.assertIn("55 USD", output)
        self.assertIn("Mon", output)
        self.assertNotIn("  min ", output)
        self.assertNotIn("median ", output)
        self.assertNotIn("typical", output)

    def test_prints_week_calendar_summary_and_marks_empty(self) -> None:
        source = FakeDaySource(
            _shopped(
                (date(2026, 9, 1), 40.0),
                (date(2026, 9, 2), None),
                (date(2026, 9, 3), 90.0),
                (date(2026, 9, 4), 55.0),
            )
        )
        with patch("viajante.dates.GoogleFlightsHttpSource", return_value=source):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(
                    [
                        "dates",
                        "JFK-LHR",
                        "--from",
                        "2026-09-01",
                        "--to",
                        "2026-09-04",
                    ]
                )
        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("Mon", output)
        self.assertIn(EMPTY_DAY_MARK, output)
        self.assertIn("min 40 USD", output)
        self.assertIn("median 55 USD", output)
        self.assertIn("max 90 USD", output)
        self.assertIn("cheapest 2026-09-01", output)
        self.assertIn("3 priced", output)
        self.assertNotIn("65 USD", output)
        self.assertIn("below typical 55 USD (−27%)", output)
        self.assertIn("above typical 55 USD (+64%)", output)
        self.assertIn("near typical 55 USD (0%)", output)

    def test_dates_help_mentions_the_cap(self) -> None:
        buffer = io.StringIO()
        with patch("sys.stdout", buffer):
            code = main(["dates", "--help"])
        self.assertEqual(code, 0)
        help_text = buffer.getvalue()
        self.assertIn(str(MAX_DATE_WINDOW_DAYS), help_text)
        self.assertIn("viajante dates LAX-NRT", help_text)
        self.assertIn("--nights", help_text)
        self.assertIn("--bags", help_text)
        self.assertIn("--carry-on", help_text)
        self.assertIn("--via", help_text)
        self.assertIn("--exclude-via", help_text)
        self.assertIn("--no-overnight", help_text)
        self.assertIn("--require-overnight", help_text)
        self.assertIn("--exclude-airports", help_text)
        self.assertIn("--include-airports", help_text)
        self.assertIn("--airlines", help_text)
        self.assertIn("--alliance", help_text)
        self.assertIn("--exclude-alliance", help_text)
        self.assertIn("--children", help_text)
        self.assertIn("--infants-in-seat", help_text)
        self.assertIn("--infants-on-lap", help_text)
        self.assertIn("--currency", help_text)
        self.assertIn("--country", help_text)
        self.assertIn("--price-cap", help_text)
        self.assertIn("--nearby", help_text)
        self.assertIn("--depart-window", help_text)
        self.assertIn("--arrive-before", help_text)
        self.assertIn("--depart-after", help_text)
        self.assertIn("--max-layover", help_text)
        self.assertIn("--min-layover", help_text)
        self.assertIn("--max-duration", help_text)
        self.assertIn("--baggage-buffer", help_text)
        self.assertIn("--sort", help_text)
        self.assertIn("--sort duration", help_text)

    def test_dates_forwards_owned_shop_filters(self) -> None:
        with (
            patch("viajante.cli.search_dates") as search,
            patch("viajante.cli._print_dates_report"),
            patch("viajante.cli._dates_exit_code", return_value=0),
        ):
            code = main(
                [
                    "dates",
                    "JFK-LHR",
                    "--from",
                    "2026-09-01",
                    "--to",
                    "2026-09-02",
                    "--bags",
                    "1",
                    "--carry-on",
                    "--via",
                    "LIS",
                    "--exclude-via",
                    "DXB",
                    "--no-overnight",
                    "IST",
                    "--require-overnight",
                    "IST",
                    "--exclude-airports",
                    "HND",
                    "--include-airports",
                    "NRT,HND",
                    "--airlines",
                    "IB",
                    "--exclude-airlines",
                    "FR",
                    "--alliance",
                    "star",
                    "--exclude-alliance",
                    "oneworld",
                    "--price-cap",
                    "200",
                    "--depart-window",
                    "7-12",
                    "--arrive-before",
                    "10:00",
                    "--depart-after",
                    "18:00",
                    "--max-layover",
                    "3",
                    "--min-layover",
                    "1",
                    "--max-duration",
                    "8",
                ]
            )
        self.assertEqual(code, 0)
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["bags"], 1)
        self.assertEqual(kwargs["carry_on"], 1)
        self.assertEqual(kwargs["via"], ("LIS",))
        self.assertEqual(kwargs["exclude_via"], ("DXB",))
        self.assertEqual(kwargs["no_overnight"], ("IST",))
        self.assertEqual(kwargs["require_overnight"], ("IST",))
        self.assertEqual(kwargs["exclude_airports"], ("HND",))
        self.assertEqual(kwargs["include_airports"], ("NRT", "HND"))
        self.assertEqual(kwargs["airlines"], ("IB",))
        self.assertEqual(kwargs["exclude_airlines"], ("FR",))
        self.assertEqual(kwargs["alliances"], ("star",))
        self.assertEqual(kwargs["exclude_alliances"], ("oneworld",))
        self.assertEqual(kwargs["price_cap"], 200)
        self.assertEqual(kwargs["depart_window"], (7 * 60, 12 * 60 + 59))
        self.assertEqual(kwargs["arrive_before"], 10 * 60)
        self.assertEqual(kwargs["depart_after"], 18 * 60)
        self.assertEqual(kwargs["max_layover_hours"], 3)
        self.assertEqual(kwargs["min_layover_hours"], 1)
        self.assertEqual(kwargs["max_duration_hours"], 8)

    def test_dates_unnamed_shop_filters_stay_unset(self) -> None:
        with (
            patch("viajante.cli.search_dates") as search,
            patch("viajante.cli._print_dates_report"),
            patch("viajante.cli._dates_exit_code", return_value=0),
        ):
            code = main(
                [
                    "dates",
                    "JFK-LHR",
                    "--from",
                    "2026-09-01",
                    "--to",
                    "2026-09-02",
                ]
            )
        self.assertEqual(code, 0)
        kwargs = search.call_args.kwargs
        self.assertIsNone(kwargs["bags"])
        self.assertIsNone(kwargs["carry_on"])
        self.assertIsNone(kwargs["via"])
        self.assertIsNone(kwargs["exclude_via"])
        self.assertIsNone(kwargs["no_overnight"])
        self.assertIsNone(kwargs["require_overnight"])
        self.assertIsNone(kwargs["exclude_airports"])
        self.assertIsNone(kwargs["include_airports"])
        self.assertIsNone(kwargs["airlines"])
        self.assertIsNone(kwargs["exclude_airlines"])
        self.assertIsNone(kwargs["alliances"])
        self.assertIsNone(kwargs["exclude_alliances"])
        self.assertIsNone(kwargs["price_cap"])
        self.assertIsNone(kwargs["depart_window"])
        self.assertIsNone(kwargs["arrive_before"])
        self.assertIsNone(kwargs["depart_after"])
        self.assertIsNone(kwargs["max_layover_hours"])
        self.assertIsNone(kwargs["min_layover_hours"])
        self.assertIsNone(kwargs["max_duration_hours"])
        self.assertFalse(kwargs["nearby"])
        self.assertEqual(kwargs["children"], 0)
        self.assertEqual(kwargs["infants_in_seat"], 0)
        self.assertEqual(kwargs["infants_on_lap"], 0)
        self.assertEqual(kwargs["currency"], "USD")
        self.assertIsNone(kwargs["country"])
        self.assertEqual(kwargs["baggage_buffer"], 0)
        self.assertIsNone(kwargs.get("sort"))

    def test_dates_forwards_named_sort(self) -> None:
        with (
            patch("viajante.cli.search_dates") as search,
            patch("viajante.cli._print_dates_report"),
            patch("viajante.cli._dates_exit_code", return_value=0),
        ):
            code = main(
                [
                    "dates",
                    "JFK-LHR",
                    "--from",
                    "2026-09-01",
                    "--to",
                    "2026-09-02",
                    "--sort",
                    "duration",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(search.call_args.kwargs["sort"], "duration")

    def test_dates_forwards_named_occupancy(self) -> None:
        with (
            patch("viajante.cli.search_dates") as search,
            patch("viajante.cli._print_dates_report"),
            patch("viajante.cli._dates_exit_code", return_value=0),
        ):
            code = main(
                [
                    "dates",
                    "JFK-LHR",
                    "--from",
                    "2026-09-01",
                    "--to",
                    "2026-09-02",
                    "--adults",
                    "2",
                    "--children",
                    "1",
                    "--infants-in-seat",
                    "1",
                    "--infants-on-lap",
                    "1",
                ]
            )
        self.assertEqual(code, 0)
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["adults"], 2)
        self.assertEqual(kwargs["children"], 1)
        self.assertEqual(kwargs["infants_in_seat"], 1)
        self.assertEqual(kwargs["infants_on_lap"], 1)

    def test_dates_forwards_named_currency_country(self) -> None:
        with (
            patch("viajante.cli.search_dates") as search,
            patch("viajante.cli._print_dates_report"),
            patch("viajante.cli._dates_exit_code", return_value=0),
        ):
            code = main(
                [
                    "dates",
                    "JFK-LHR",
                    "--from",
                    "2026-09-01",
                    "--to",
                    "2026-09-02",
                    "--currency",
                    "usd",
                    "--country",
                    "us",
                ]
            )
        self.assertEqual(code, 0)
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["currency"], "USD")
        self.assertEqual(kwargs["country"], "US")

    def test_dates_invalid_currency_is_rejected_before_search(self) -> None:
        with patch("viajante.cli.search_dates") as search:
            code = main(
                [
                    "dates",
                    "JFK-LHR",
                    "--from",
                    "2026-09-01",
                    "--to",
                    "2026-09-02",
                    "--currency",
                    "euro",
                ]
            )
        self.assertEqual(code, 1)
        search.assert_not_called()

    def test_dates_lap_infants_over_adults_is_rejected_before_search(self) -> None:
        with patch("viajante.cli.search_dates") as search:
            code = main(
                [
                    "dates",
                    "JFK-LHR",
                    "--from",
                    "2026-09-01",
                    "--to",
                    "2026-09-02",
                    "--adults",
                    "1",
                    "--infants-on-lap",
                    "2",
                ]
            )
        self.assertEqual(code, 1)
        search.assert_not_called()

    def test_dates_negative_max_layover_is_rejected_before_search(self) -> None:
        with patch("viajante.cli.search_dates") as search:
            code = main(
                [
                    "dates",
                    "JFK-LHR",
                    "--from",
                    "2026-09-01",
                    "--to",
                    "2026-09-02",
                    "--max-layover",
                    "-1",
                ]
            )
        self.assertEqual(code, 1)
        search.assert_not_called()

    def test_dates_nearby_flag_forwards(self) -> None:
        with (
            patch("viajante.cli.search_dates") as search,
            patch("viajante.cli._print_dates_report"),
            patch("viajante.cli._dates_exit_code", return_value=0),
        ):
            err = io.StringIO()
            with patch("sys.stderr", err):
                code = main(
                    [
                        "dates",
                        "BOS-LHR",
                        "--from",
                        "2026-09-01",
                        "--to",
                        "2026-09-02",
                        "--nearby",
                    ]
                )
        self.assertEqual(code, 0)
        self.assertTrue(search.call_args.kwargs["nearby"])
        self.assertIn("nearby London", err.getvalue())

    def test_trip_rt_without_nights_is_rejected_before_search(self) -> None:
        with patch("viajante.cli.search_dates") as search:
            code = main(
                [
                    "dates",
                    "BOS-LHR",
                    "--from",
                    "2026-11-01",
                    "--to",
                    "2026-11-07",
                    "--trip",
                    "rt",
                ]
            )
        self.assertEqual(code, 1)
        search.assert_not_called()

    def test_prints_round_trip_stay_in_the_header(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 11, 1), 410.0)))
        with patch("viajante.dates.GoogleFlightsHttpSource", return_value=source):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(
                    [
                        "dates",
                        "BOS-LHR",
                        "--from",
                        "2026-11-01",
                        "--to",
                        "2026-11-01",
                        "--nights",
                        "5",
                    ]
                )
        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("BOS -> LHR", output)
        self.assertIn("rt, 5 nights", output)
        self.assertIn("410 USD", output)
        self.assertNotIn("€", output)


class FlexWindowTests(unittest.TestCase):
    def test_around_plus_minus_three(self) -> None:
        start, end = flex_window(date(2026, 9, 12), 3, today=date(2026, 8, 20))
        self.assertEqual(start, date(2026, 9, 9))
        self.assertEqual(end, date(2026, 9, 15))
        self.assertEqual((end - start).days + 1, 7)
        self.assertLessEqual((end - start).days + 1, MAX_DATE_WINDOW_DAYS)

    def test_past_around_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            flex_window(date(2026, 8, 1), 3, today=date(2026, 8, 20))

    def test_flex_zero_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            flex_window(date(2026, 9, 12), 0, today=date(2026, 8, 20))

    def test_flex_over_cap_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            flex_window(date(2026, 9, 12), MAX_FLEX_DAYS + 1, today=date(2026, 8, 20))

    def test_start_clamps_to_today(self) -> None:
        start, end = flex_window(date(2026, 8, 21), 3, today=date(2026, 8, 20))
        self.assertEqual(start, date(2026, 8, 20))
        self.assertEqual(end, date(2026, 8, 24))

    def test_flex_day_uses_the_same_fare_plus_buffer_as_its_winner(self) -> None:
        # Day A's winner is a 150 fare with no buffer (its 100 LCC costs 160 with the bag
        # buffer). Day B's only fare is 120 + 60 = 180. The bare fare would pick B.
        rows = (
            DatePriceRow(departure_date=date(2026, 9, 11), price=150.0, status="ok"),
            DatePriceRow(
                departure_date=date(2026, 9, 12), price=120.0, status="ok", baggage_buffer=60
            ),
        )
        winner = cheapest_priced_day(rows, date(2026, 9, 12))
        assert winner is not None
        self.assertEqual(winner.departure_date, date(2026, 9, 11))

    def test_cheapest_day_breaks_ties_toward_the_anchor(self) -> None:
        rows = (
            DatePriceRow(departure_date=date(2026, 9, 9), price=100.0, status="ok"),
            DatePriceRow(departure_date=date(2026, 9, 13), price=100.0, status="ok"),
            DatePriceRow(departure_date=date(2026, 9, 11), price=120.0, status="ok"),
        )
        winner = cheapest_priced_day(rows, date(2026, 9, 12))
        assert winner is not None
        self.assertEqual(winner.departure_date, date(2026, 9, 13))


class FlexSearchTests(unittest.TestCase):
    def test_calendar_picks_cheapest_and_shops_once(self) -> None:
        source = FakeDaySource(
            cards={
                **_shopped(
                    (date(2026, 9, 9), 520.0),
                    (date(2026, 9, 10), 388.0),
                    (date(2026, 9, 11), 410.0),
                    (date(2026, 9, 12), 450.0),
                    (date(2026, 9, 13), 430.0),
                    (date(2026, 9, 14), None),
                    (date(2026, 9, 15), 500.0),
                ),
                date(2026, 9, 10): (
                    RawFlightCard(
                        airline="British Airways",
                        departure="18:00",
                        arrival="06:00",
                        duration="7 hr",
                        stops="Nonstop",
                        price="€350",
                    ),
                ),
            },
        )
        report = search_flex(
            "BOS",
            "LHR",
            date(2026, 9, 12),
            3,
            nights=7,
            source=source,
            baggage_buffer=0,
        )
        self.assertEqual(report.chosen_date, date(2026, 9, 10))
        self.assertEqual(report.return_date, date(2026, 9, 17))
        self.assertEqual(report.trip, "rt")
        self.assertEqual(report.nights, 7)
        self.assertEqual(report.locale, "en")
        self.assertEqual(
            source.fetch_calls, 7
        )  # seven priced days; the chosen day is not refetched
        self.assertEqual(report.fetch_backend, "calendar_then_sweep")
        self.assertEqual(report.offers[0].price, 350.0)
        self.assertEqual(report.typical, 440.0)
        self.assertEqual(report.vs_typical, "below")
        self.assertEqual(report.offers[0].typical, 440.0)
        self.assertEqual(report.offers[0].vs_typical, "below")
        self.assertTrue(source.closed)

    def test_flex_typical_and_label_share_the_day_minimum_base(self) -> None:
        # Chosen day 12: a 100 LCC (160 with the buffer) and a 120 legacy fare. top=1 shows
        # only the 120. The typical is the median of day minima (100, 122, 125, 130, 140, 150),
        # 127.5. The label must compare the day's 100 minimum, not the shown 120.
        source = FakeDaySource(
            cards={
                **_shopped(
                    (date(2026, 9, 9), 122.0),
                    (date(2026, 9, 10), 150.0),
                    (date(2026, 9, 11), 130.0),
                    (date(2026, 9, 12), 120.0),
                    (date(2026, 9, 13), 125.0),
                    (date(2026, 9, 14), None),
                    (date(2026, 9, 15), 140.0),
                ),
                date(2026, 9, 12): (
                    _card(airline="Ryanair", price="€100"),
                    _card(airline="Iberia", price="€120"),
                ),
            },
        )
        report = search_flex(
            "JFK",
            "LHR",
            date(2026, 9, 12),
            3,
            top=1,
            baggage_buffer=60,
            source=source,
        )
        self.assertEqual(report.chosen_date, date(2026, 9, 12))
        self.assertEqual(report.offers[0].price, 120.0)
        self.assertEqual(report.typical, 127.5)
        self.assertEqual(report.vs_typical, "below")

    def test_empty_window_does_not_invent(self) -> None:
        source = FakeDaySource(
            _shopped((date(2026, 9, 9), None), (date(2026, 9, 12), None), (date(2026, 9, 15), None))
        )
        report = search_flex("JFK", "LHR", date(2026, 9, 12), 3, source=source)
        self.assertIsNone(report.chosen_date)
        self.assertEqual(report.offers, ())
        self.assertIsNone(report.typical)
        self.assertEqual(source.fetch_calls, 7)  # every day priced, none chosen, no shop
        self.assertEqual(len(report.days), 7)
        self.assertTrue(all(row.status == "empty" for row in report.days))
        self.assertIsNone(report.error)

    def test_thin_grid_omits_typical(self) -> None:
        source = FakeDaySource(
            cards={
                **_shopped((date(2026, 9, 12), 410.0), (date(2026, 9, 13), 388.0)),
                date(2026, 9, 13): (
                    RawFlightCard(
                        airline="Norse Atlantic",
                        departure="21:00",
                        arrival="08:00",
                        duration="7 hr",
                        stops="Nonstop",
                        price="€388",
                    ),
                ),
            },
        )
        report = search_flex("JFK", "LHR", date(2026, 9, 12), 3, source=source, baggage_buffer=0)
        self.assertEqual(report.chosen_date, date(2026, 9, 13))
        self.assertEqual(report.offers[0].price, 388.0)
        self.assertIsNone(report.typical)
        self.assertIsNone(report.vs_typical)
        self.assertIsNone(report.offers[0].typical)

    def test_flex_day_rows_carry_the_typical_triple(self) -> None:
        source = FakeDaySource(
            cards={
                **_shopped(
                    (date(2026, 9, 9), 45.0),
                    (date(2026, 9, 10), 410.0),
                    (date(2026, 9, 11), 90.0),
                    (date(2026, 9, 12), 388.0),
                ),
            },
        )
        report = search_flex("JFK", "LHR", date(2026, 9, 12), 3, source=source, baggage_buffer=0)
        self.assertEqual(report.chosen_date, date(2026, 9, 9))
        self.assertEqual(report.typical, 239.0)
        rows = {row.departure_date: row for row in report.days}
        self.assertEqual(rows[date(2026, 9, 9)].typical, 239.0)
        self.assertEqual(rows[date(2026, 9, 9)].vs_typical, "below")
        self.assertEqual(rows[date(2026, 9, 9)].vs_typical_pct, -81)
        self.assertEqual(rows[date(2026, 9, 12)].vs_typical, "above")
        self.assertEqual(rows[date(2026, 9, 12)].vs_typical_pct, 62)
        day = report.to_dict()["days"][0]
        self.assertEqual(day["typical"], 239.0)
        self.assertEqual(day["vs_typical"], "below")
        self.assertEqual(day["vs_typical_pct"], -81)
        self.assertIn("typical_deal", day)
        for row in report.days[4:]:
            self.assertIsNone(row.typical)
            self.assertNotIn("typical", row.to_dict(currency="EUR"))


class ShopFilterTests(unittest.TestCase):
    def test_unnamed_filters_do_not_invent_constraints(self) -> None:
        trip = calendar_trip("JFK", "LHR", date(2026, 9, 12))
        self.assertIsNone(trip.bags)
        self.assertIsNone(trip.carry_on)
        self.assertIsNone(trip.price_cap)
        self.assertIsNone(trip.airlines)
        self.assertIsNone(trip.exclude_airlines)
        self.assertIsNone(trip.alliances)
        self.assertIsNone(trip.exclude_alliances)
        self.assertEqual(trip.children, 0)
        self.assertEqual(trip.infants_in_seat, 0)
        self.assertEqual(trip.infants_on_lap, 0)
        too_few = _card(checked_bags=0, carry_on=0, price="€40")
        over_cap = _card(airline="Ryanair", airline_codes=("FR",), price="€401")
        other_via = _card(stops="1 stop", layover_city="DXB", price="€80")
        source = _flex_shop_source(too_few, over_cap, other_via)
        report = search_flex("JFK", "LHR", date(2026, 9, 12), 1, source=source, baggage_buffer=0)
        prices = [offer.price for offer in report.offers]
        self.assertEqual(prices, [40.0, 80.0, 401.0])

    def test_flex_shop_bags_drop_the_same_contradictions_as_search_flights(self) -> None:
        silent = _card(price="€80")
        too_few = _card(checked_bags=0, carry_on=1, price="€70")
        enough = _card(checked_bags=1, carry_on=1, price="€90")
        self.assertIsNotNone(_normalize_offer(silent, 1, bags=1, carry_on=1))
        self.assertIsNone(_normalize_offer(too_few, 1, bags=1, carry_on=1))
        self.assertIsNotNone(_normalize_offer(enough, 1, bags=1, carry_on=1))
        source = _flex_shop_source(silent, too_few, enough)
        report = search_flex(
            "JFK",
            "LHR",
            date(2026, 9, 12),
            1,
            source=source,
            baggage_buffer=0,
            bags=1,
            carry_on=1,
        )
        self.assertEqual([offer.price for offer in report.offers], [80.0, 90.0])
        self.assertEqual(source.fetch_calls, 3)
        self.assertEqual(source.fetched_queries[-1].bags, 1)
        self.assertEqual(source.fetched_queries[-1].carry_on, 1)

    def test_flex_shop_via_airlines_and_price_cap_filter_offers(self) -> None:
        via_lis = _card(stops="1 stop", layover_city="LIS", airline_codes=("IB",), price="€120")
        via_dxb = _card(stops="1 stop", layover_city="DXB", airline_codes=("IB",), price="€90")
        nonstop = _card(stops="Nonstop", airline_codes=("IB",), price="€110")
        ryanair = _card(
            airline="Ryanair",
            airline_codes=("FR",),
            stops="1 stop",
            layover_city="LIS",
            price="€60",
        )
        over_cap = _card(
            airline="Iberia",
            airline_codes=("IB",),
            stops="1 stop",
            layover_city="LIS",
            price="€250",
        )
        cards = (via_lis, via_dxb, nonstop, ryanair, over_cap)
        filters = dict(via=("LIS",), airlines=("IB",), price_cap=200)
        source = _flex_shop_source(*cards)
        report = search_flex(
            "JFK",
            "LHR",
            date(2026, 9, 12),
            1,
            source=source,
            baggage_buffer=0,
            **filters,
        )
        self.assertEqual([offer.price for offer in report.offers], [120.0])

    def test_flex_shop_exclude_via_and_airlines_filter_offers(self) -> None:
        keep = _card(stops="1 stop", layover_city="OPO", airline_codes=("IB",), price="€100")
        drop_via = _card(stops="1 stop", layover_city="LIS", airline_codes=("IB",), price="€80")
        drop_airline = _card(
            airline="Ryanair",
            airline_codes=("FR",),
            stops="1 stop",
            layover_city="OPO",
            price="€70",
        )
        cards = (keep, drop_via, drop_airline)
        filters = dict(exclude_via=("LIS",), exclude_airlines=("FR",))
        source = _flex_shop_source(*cards)
        report = search_flex(
            "JFK",
            "LHR",
            date(2026, 9, 12),
            1,
            source=source,
            baggage_buffer=0,
            **filters,
        )
        self.assertEqual([offer.price for offer in report.offers], [100.0])

    def test_dates_sweep_applies_the_same_shop_filters(self) -> None:
        too_few = _card(checked_bags=0, price="€38")
        enough = _card(
            checked_bags=1,
            airline_codes=("IB",),
            layover_city="LIS",
            stops="1 stop",
            price="€45",
        )
        over_cap = _card(airline_codes=("IB",), price="€300")
        iberia = _card(airline_codes=("IB",), layover_city="LIS", stops="1 stop", price="€90")
        ryanair = _card(
            airline="Ryanair",
            airline_codes=("FR",),
            layover_city="LIS",
            stops="1 stop",
            price="€70",
        )
        source = FakeDaySource(
            cards={
                date(2026, 9, 1): (too_few, enough),
                date(2026, 9, 2): (over_cap, iberia, ryanair),
            },
        )
        report = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 2),
            source=source,
            bags=1,
            via=("LIS",),
            airlines=("IB",),
            price_cap=200,
        )
        self.assertEqual(report.fetch_backend, "calendar")
        self.assertEqual(report.days[0].status, "ok")
        self.assertEqual(report.days[0].price, 45.0)
        self.assertEqual(report.days[1].status, "ok")
        self.assertEqual(report.days[1].price, 90.0)

    def test_dates_sweep_unnamed_keeps_contradicting_cards(self) -> None:
        cheap_contradiction = _card(checked_bags=0, airline_codes=("FR",), price="€30")
        source = FakeDaySource(
            cards={date(2026, 9, 1): (cheap_contradiction,)},
        )
        report = search_dates("JFK", "LHR", date(2026, 9, 1), date(2026, 9, 1), source=source)
        self.assertEqual(report.days[0].price, 30.0)

    def test_flex_shop_depart_window_drops_off_clock_offers(self) -> None:
        morning = _card(departure="08:00", price="€90")
        evening = _card(departure="21:00", price="€40")
        silent = _card(departure=None, price="€70")
        window = parse_depart_window("7-12")
        self.assertIsNotNone(_normalize_offer(morning, 1, depart_window=window))
        self.assertIsNone(_normalize_offer(evening, 1, depart_window=window))
        self.assertIsNone(_normalize_offer(silent, 1, depart_window=window))
        source = _flex_shop_source(morning, evening, silent)
        report = search_flex(
            "JFK",
            "LHR",
            date(2026, 9, 12),
            1,
            source=source,
            baggage_buffer=0,
            depart_window=window,
        )
        self.assertEqual([offer.price for offer in report.offers], [90.0])
        unnamed = search_flex(
            "JFK", "LHR", date(2026, 9, 12), 1, source=_flex_shop_source(morning, evening, silent)
        )
        self.assertEqual([offer.price for offer in unnamed.offers], [40.0, 70.0, 90.0])

    def test_flex_shop_arrive_before_drops_late_arrivals(self) -> None:
        early = _card(arrival="09:00", price="€90")
        late = _card(arrival="23:00", price="€40")
        silent = _card(arrival=None, price="€70")
        bound = parse_named_clock("10:00", role="arrive-before")
        self.assertIsNotNone(_normalize_offer(early, 1, arrive_before=bound))
        self.assertIsNone(_normalize_offer(late, 1, arrive_before=bound))
        self.assertIsNone(_normalize_offer(silent, 1, arrive_before=bound))
        source = _flex_shop_source(early, late, silent)
        report = search_flex(
            "JFK",
            "LHR",
            date(2026, 9, 12),
            1,
            source=source,
            baggage_buffer=0,
            arrive_before=bound,
        )
        self.assertEqual([offer.price for offer in report.offers], [90.0])
        unnamed = search_flex(
            "JFK", "LHR", date(2026, 9, 12), 1, source=_flex_shop_source(early, late, silent)
        )
        self.assertEqual([offer.price for offer in unnamed.offers], [40.0, 70.0, 90.0])

    def test_flex_shop_depart_after_drops_early_departs(self) -> None:
        late = _card(departure="19:00", price="€90")
        early = _card(departure="08:00", price="€40")
        silent = _card(departure=None, price="€70")
        bound = parse_named_clock("18:00", role="depart-after")
        self.assertIsNotNone(_normalize_offer(late, 1, depart_after=bound))
        self.assertIsNone(_normalize_offer(early, 1, depart_after=bound))
        self.assertIsNone(_normalize_offer(silent, 1, depart_after=bound))
        source = _flex_shop_source(late, early, silent)
        report = search_flex(
            "JFK",
            "LHR",
            date(2026, 9, 12),
            1,
            source=source,
            baggage_buffer=0,
            depart_after=bound,
        )
        self.assertEqual([offer.price for offer in report.offers], [90.0])
        unnamed = search_flex(
            "JFK", "LHR", date(2026, 9, 12), 1, source=_flex_shop_source(late, early, silent)
        )
        self.assertEqual([offer.price for offer in unnamed.offers], [40.0, 70.0, 90.0])

    def test_dates_sweep_depart_window_unprices_off_window_days(self) -> None:
        morning = _card(departure="08:00", price="€45")
        evening = _card(departure="21:00", price="€30")
        silent = _card(departure=None, price="€20")
        source = FakeDaySource(
            cards={
                date(2026, 9, 1): (morning, evening),
                date(2026, 9, 2): (evening, silent),
            },
        )
        report = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 2),
            source=source,
            depart_window=parse_depart_window("7-12"),
        )
        self.assertEqual(report.fetch_backend, "calendar")
        self.assertEqual(report.days[0].status, "ok")
        self.assertEqual(report.days[0].price, 45.0)
        self.assertEqual(report.days[1].status, "empty")
        self.assertIsNone(report.days[1].price)

    def test_dates_sweep_arrive_before_unprices_late_days(self) -> None:
        early = _card(arrival="09:00", price="€45")
        late = _card(arrival="23:00", price="€30")
        silent = _card(arrival=None, price="€20")
        source = FakeDaySource(
            cards={
                date(2026, 9, 1): (early, late),
                date(2026, 9, 2): (late, silent),
            },
        )
        report = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 2),
            source=source,
            arrive_before=parse_named_clock("10:00", role="arrive-before"),
        )
        self.assertEqual(report.fetch_backend, "calendar")
        self.assertEqual(report.days[0].status, "ok")
        self.assertEqual(report.days[0].price, 45.0)
        self.assertEqual(report.days[1].status, "empty")
        self.assertIsNone(report.days[1].price)

    def test_flex_shop_layover_and_duration_drop_contradicting_offers(self) -> None:
        nonstop = _card(stops="Nonstop", duration="1 hr 20 min", price="€90")
        short_hop = _card(
            stops="1 stop",
            layover_city="LIS",
            layover_hours=2.0,
            duration="4 hr",
            price="€70",
        )
        long_hop = _card(
            stops="1 stop",
            layover_city="LIS",
            layover_hours=8.0,
            duration="10 hr",
            price="€40",
        )
        silent = _card(
            stops="1 stop",
            layover_city="LIS",
            layover_hours=None,
            duration="4 hr",
            price="€55",
        )
        long_elapsed = _card(stops="Nonstop", duration="12 hr", price="€35")
        filters = dict(max_layover_hours=3.0, min_layover_hours=1.0, max_duration_hours=5.0)
        self.assertIsNotNone(_normalize_offer(nonstop, 1, **filters))
        self.assertIsNotNone(_normalize_offer(short_hop, 1, **filters))
        self.assertIsNone(_normalize_offer(long_hop, 1, **filters))
        self.assertIsNone(_normalize_offer(silent, 1, **filters))
        self.assertIsNone(_normalize_offer(long_elapsed, 1, **filters))
        source = _flex_shop_source(nonstop, short_hop, long_hop, silent, long_elapsed)
        report = search_flex(
            "JFK",
            "LHR",
            date(2026, 9, 12),
            1,
            source=source,
            baggage_buffer=0,
            sort="fare",
            **filters,
        )
        self.assertEqual([offer.price for offer in report.offers], [70.0, 90.0])
        unnamed = search_flex(
            "JFK",
            "LHR",
            date(2026, 9, 12),
            1,
            source=_flex_shop_source(nonstop, short_hop, long_hop, silent, long_elapsed),
            baggage_buffer=0,
            sort="fare",
        )
        self.assertEqual(
            [offer.price for offer in unnamed.offers],
            [35.0, 40.0, 55.0, 70.0, 90.0],
        )

    def test_dates_sweep_layover_unprices_days_without_an_eligible_shop(self) -> None:
        short = _card(
            stops="1 stop",
            layover_city="LIS",
            layover_hours=2.0,
            duration="4 hr",
            price="€45",
        )
        overnight = _card(
            stops="1 stop",
            layover_city="LIS",
            layover_hours=18.0,
            duration="20 hr",
            price="€30",
        )
        silent = _card(stops="1 stop", layover_hours=None, duration="6 hr", price="€20")
        nonstop = _card(stops="Nonstop", duration="1 hr 20 min", price="€80")
        source = FakeDaySource(
            cards={
                date(2026, 9, 1): (short, overnight),
                date(2026, 9, 2): (overnight,),
                date(2026, 9, 3): (silent,),
            },
        )
        report = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 3),
            source=source,
            max_layover_hours=3.0,
        )
        self.assertEqual(report.fetch_backend, "calendar")
        self.assertEqual(report.days[0].status, "ok")
        self.assertEqual(report.days[0].price, 45.0)
        self.assertEqual(report.days[1].status, "empty")
        self.assertIsNone(report.days[1].price)
        self.assertEqual(report.days[2].status, "empty")
        self.assertEqual(report.days[2].empty_reason, "filtered_out")
        self.assertIsNone(report.days[2].price)
        unnamed_source = FakeDaySource(
            cards={
                date(2026, 9, 1): (short, overnight),
                date(2026, 9, 2): (overnight,),
                date(2026, 9, 3): (silent,),
            },
        )
        unnamed = search_dates(
            "JFK", "LHR", date(2026, 9, 1), date(2026, 9, 3), source=unnamed_source
        )
        self.assertEqual(unnamed.days[0].price, 30.0)
        self.assertEqual(unnamed.days[1].price, 30.0)
        self.assertEqual(unnamed.days[2].price, 20.0)
        keep_nonstop = FakeDaySource(
            cards={date(2026, 9, 1): (overnight, nonstop)},
        )
        kept = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 1),
            source=keep_nonstop,
            max_layover_hours=3.0,
        )
        self.assertEqual(kept.days[0].price, 80.0)

    def test_dates_sweep_no_overnight_unprices_days_without_a_daytime_shop(self) -> None:
        daytime = _overnight_card(
            city="IST", inbound_arr="12:00", outbound_dep="14:00", hours=2.0, price="€45"
        )
        overnight = _overnight_card(
            city="IST", inbound_arr="22:00", outbound_dep="08:00", hours=10.0, price="€30"
        )
        unknown = _card(stops="1 stop", layover_city="IST", layover_hours=18.0, price="€20")
        source = FakeDaySource(
            cards={
                date(2026, 9, 1): (daytime, overnight),
                date(2026, 9, 2): (overnight,),
                date(2026, 9, 3): (unknown,),
            },
        )
        report = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 3),
            source=source,
            no_overnight=("IST",),
        )
        self.assertEqual(report.fetch_backend, "calendar")
        self.assertEqual(report.days[0].status, "ok")
        self.assertEqual(report.days[0].price, 45.0)
        self.assertEqual(report.days[1].status, "empty")
        self.assertIsNone(report.days[1].price)
        self.assertEqual(report.days[2].status, "empty")
        unnamed_source = FakeDaySource(
            cards={
                date(2026, 9, 1): (daytime, overnight),
                date(2026, 9, 2): (overnight,),
                date(2026, 9, 3): (unknown,),
            },
        )
        unnamed = search_dates(
            "JFK", "LHR", date(2026, 9, 1), date(2026, 9, 3), source=unnamed_source
        )
        self.assertEqual(unnamed.days[0].price, 30.0)
        self.assertEqual(unnamed.days[1].price, 30.0)
        self.assertEqual(unnamed.days[2].price, 20.0)

    def test_flex_shop_no_overnight_drops_owned_overnight(self) -> None:
        overnight = _overnight_card(
            city="IST", inbound_arr="22:00", outbound_dep="08:00", hours=10.0, price="€40"
        )
        daytime = _overnight_card(
            city="IST", inbound_arr="12:00", outbound_dep="14:00", hours=2.0, price="€70"
        )
        unknown = _card(stops="1 stop", layover_city="IST", layover_hours=18.0, price="€55")
        nonstop = _card(stops="Nonstop", price="€90")
        source = _flex_shop_source(overnight, daytime, unknown, nonstop)
        report = search_flex(
            "JFK",
            "LHR",
            date(2026, 9, 12),
            1,
            source=source,
            baggage_buffer=0,
            sort="fare",
            no_overnight=("IST",),
        )
        self.assertEqual([offer.price for offer in report.offers], [70.0, 90.0])
        unnamed = search_flex(
            "JFK",
            "LHR",
            date(2026, 9, 12),
            1,
            source=_flex_shop_source(overnight, daytime, unknown, nonstop),
            baggage_buffer=0,
            sort="fare",
        )
        self.assertEqual(
            [offer.price for offer in unnamed.offers],
            [40.0, 55.0, 70.0, 90.0],
        )

    def test_flex_shop_require_overnight_keeps_only_owned_overnight(self) -> None:
        overnight = _overnight_card(
            city="IST", inbound_arr="22:00", outbound_dep="08:00", hours=10.0, price="€80"
        )
        daytime = _overnight_card(
            city="IST", inbound_arr="12:00", outbound_dep="14:00", hours=2.0, price="€40"
        )
        source = _flex_shop_source(overnight, daytime)
        report = search_flex(
            "JFK",
            "LHR",
            date(2026, 9, 12),
            1,
            source=source,
            baggage_buffer=0,
            sort="fare",
            require_overnight=("IST",),
        )
        self.assertEqual([offer.price for offer in report.offers], [80.0])

    def test_flex_shop_overnight_contradiction_does_not_pick_one(self) -> None:
        overnight = _overnight_card(
            city="IST", inbound_arr="22:00", outbound_dep="08:00", hours=10.0, price="€40"
        )
        daytime = _overnight_card(
            city="IST", inbound_arr="12:00", outbound_dep="14:00", hours=2.0, price="€70"
        )
        source = _flex_shop_source(overnight, daytime)
        report = search_flex(
            "JFK",
            "LHR",
            date(2026, 9, 12),
            1,
            source=source,
            baggage_buffer=0,
            no_overnight=("IST",),
            require_overnight=("IST",),
        )
        self.assertEqual(report.offers, ())

    def test_dates_named_currency_country_reach_http_source(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 45.0), (date(2026, 9, 2), 30.0)))
        with patch("viajante.dates.GoogleFlightsHttpSource", return_value=source) as ctor:
            report = search_dates(
                "JFK",
                "LHR",
                date(2026, 9, 1),
                date(2026, 9, 2),
                currency="usd",
                country="us",
            )
        ctor.assert_called_once_with(currency="USD", country="US", proxy=None)
        self.assertEqual(report.currency, "USD")

    def test_dates_unnamed_currency_follows_origin_country_usd(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 45.0), (date(2026, 9, 2), 30.0)))
        with patch("viajante.dates.GoogleFlightsHttpSource", return_value=source) as ctor:
            report = search_dates("JFK", "LHR", date(2026, 9, 1), date(2026, 9, 2))
        ctor.assert_called_once_with(currency="USD", country=None, proxy=None)
        self.assertEqual(report.currency, "USD")

    def test_dates_named_proxy_reaches_http_source(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 45.0), (date(2026, 9, 2), 30.0)))
        with patch("viajante.dates.GoogleFlightsHttpSource", return_value=source) as ctor:
            search_dates(
                "JFK",
                "LHR",
                date(2026, 9, 1),
                date(2026, 9, 2),
                proxy="http://127.0.0.1:8080",
            )
        ctor.assert_called_once_with(currency="USD", country=None, proxy="http://127.0.0.1:8080")
        with patch("viajante.dates.GoogleFlightsHttpSource") as ctor:
            with self.assertRaises(ValueError):
                search_dates(
                    "JFK",
                    "LHR",
                    date(2026, 9, 1),
                    date(2026, 9, 2),
                    currency="euro",
                )
        ctor.assert_not_called()
        with patch("viajante.dates.GoogleFlightsHttpSource") as ctor:
            with self.assertRaises(ValueError):
                search_dates(
                    "JFK",
                    "LHR",
                    date(2026, 9, 1),
                    date(2026, 9, 2),
                    country="USA",
                )
        ctor.assert_not_called()

    def test_dates_sweep_alliance_rides_the_shopping_request(self) -> None:
        iberia = _card(airline="Iberia", airline_codes=("IB",), price="€45")
        ryanair = _card(airline="Ryanair", airline_codes=("FR",), price="€30")
        source = FakeDaySource(
            cards={date(2026, 9, 1): (iberia, ryanair)},
        )
        report = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 1),
            source=source,
            alliances=("star",),
            exclude_alliances=("oneworld",),
            baggage_buffer=0,
        )
        self.assertEqual(report.fetch_backend, "calendar")
        self.assertEqual(source.fetch_calls, 1)
        shop = source.fetched_queries[-1]
        self.assertEqual(shop.alliances, ("star",))
        self.assertEqual(shop.exclude_alliances, ("oneworld",))
        self.assertEqual(report.days[0].price, 30.0)

    def test_dates_sweep_occupancy_rides_the_shopping_request(self) -> None:
        iberia = _card(airline="Iberia", airline_codes=("IB",), price="€45")
        source = FakeDaySource(
            cards={date(2026, 9, 1): (iberia,)},
        )
        report = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 1),
            source=source,
            adults=2,
            children=1,
            infants_in_seat=1,
            infants_on_lap=1,
        )
        self.assertEqual(report.fetch_backend, "calendar")
        self.assertEqual(source.fetch_calls, 1)
        shop = source.fetched_queries[-1]
        self.assertEqual(shop.adults, 2)
        self.assertEqual(shop.children, 1)
        self.assertEqual(shop.infants_in_seat, 1)
        self.assertEqual(shop.infants_on_lap, 1)
        unnamed_source = FakeDaySource(
            cards={date(2026, 9, 1): (iberia,)},
        )
        search_dates("JFK", "LHR", date(2026, 9, 1), date(2026, 9, 1), source=unnamed_source)
        unnamed_shop = unnamed_source.fetched_queries[-1]
        self.assertEqual(unnamed_shop.children, 0)
        self.assertEqual(unnamed_shop.infants_in_seat, 0)
        self.assertEqual(unnamed_shop.infants_on_lap, 0)

    def test_flex_shop_occupancy_rides_the_shopping_request(self) -> None:
        iberia = _card(airline="Iberia", airline_codes=("IB",), price="€90")
        source = _flex_shop_source(iberia)
        report = search_flex(
            "JFK",
            "LHR",
            date(2026, 9, 12),
            1,
            source=source,
            baggage_buffer=0,
            adults=2,
            children=1,
            infants_in_seat=1,
            infants_on_lap=1,
        )
        self.assertEqual(source.fetch_calls, 3)
        seed = source.fetched_queries[-1]
        shop = source.fetched_queries[-1]
        self.assertEqual(seed.children, 1)
        self.assertEqual(seed.infants_in_seat, 1)
        self.assertEqual(seed.infants_on_lap, 1)
        self.assertEqual(shop.adults, 2)
        self.assertEqual(shop.children, 1)
        self.assertEqual(shop.infants_in_seat, 1)
        self.assertEqual(shop.infants_on_lap, 1)
        self.assertEqual([offer.price for offer in report.offers], [90.0])
        unnamed_source = _flex_shop_source(iberia)
        search_flex("JFK", "LHR", date(2026, 9, 12), 1, source=unnamed_source, baggage_buffer=0)
        unnamed_shop = unnamed_source.fetched_queries[-1]
        self.assertEqual(unnamed_shop.children, 0)
        self.assertEqual(unnamed_shop.infants_in_seat, 0)
        self.assertEqual(unnamed_shop.infants_on_lap, 0)

    def test_flex_named_currency_country_reach_http_source(self) -> None:
        iberia = _card(airline="Iberia", airline_codes=("IB",), price="€90")
        source = _flex_shop_source(iberia)
        with patch("viajante.dates.GoogleFlightsHttpSource", return_value=source) as ctor:
            report = search_flex(
                "JFK",
                "LHR",
                date(2026, 9, 12),
                1,
                currency="usd",
                country="gb",
                baggage_buffer=0,
            )
        ctor.assert_called_once_with(currency="USD", country="GB", proxy=None)
        self.assertEqual(report.currency, "USD")

    def test_flex_unnamed_currency_follows_origin_country_usd(self) -> None:
        iberia = _card(airline="Iberia", airline_codes=("IB",), price="€90")
        source = _flex_shop_source(iberia)
        with patch("viajante.dates.GoogleFlightsHttpSource", return_value=source) as ctor:
            report = search_flex("JFK", "LHR", date(2026, 9, 12), 1, baggage_buffer=0)
        ctor.assert_called_once_with(currency="USD", country=None, proxy=None)
        self.assertEqual(report.currency, "USD")


class FlexCliTests(unittest.TestCase):
    def test_flex_help_mentions_the_window(self) -> None:
        buffer = io.StringIO()
        with patch("sys.stdout", buffer):
            code = main(["flex", "--help"])
        self.assertEqual(code, 0)
        help_text = buffer.getvalue()
        self.assertIn("--around", help_text)
        self.assertIn("--flex", help_text)
        self.assertIn("--nights", help_text)
        self.assertIn("viajante flex BOS-LHR", help_text)
        self.assertIn(str(MAX_FLEX_DAYS), help_text)
        self.assertIn("calendar_then_sweep", help_text)
        self.assertNotIn("fresh shop", help_text)
        architecture = (
            Path(__file__).resolve().parents[1].joinpath("docs", "architecture.md").read_text()
        )
        self.assertIn("`calendar_then_sweep`", architecture)
        self.assertNotIn("one fresh public-page shop", architecture)
        self.assertIn("--bags", help_text)
        self.assertIn("--via", help_text)
        self.assertIn("--no-overnight", help_text)
        self.assertIn("--require-overnight", help_text)
        self.assertIn("--exclude-airports", help_text)
        self.assertIn("--include-airports", help_text)
        self.assertIn("--airlines", help_text)
        self.assertIn("--alliance", help_text)
        self.assertIn("--exclude-alliance", help_text)
        self.assertIn("--children", help_text)
        self.assertIn("--infants-in-seat", help_text)
        self.assertIn("--infants-on-lap", help_text)
        self.assertIn("--currency", help_text)
        self.assertIn("--country", help_text)
        self.assertIn("--price-cap", help_text)
        self.assertIn("--nearby", help_text)
        self.assertIn("--depart-window", help_text)
        self.assertIn("--arrive-before", help_text)
        self.assertIn("--depart-after", help_text)
        self.assertIn("--max-layover", help_text)
        self.assertIn("--min-layover", help_text)
        self.assertIn("--max-duration", help_text)

    def test_flex_forwards_owned_shop_filters(self) -> None:
        with (
            patch("viajante.cli.search_flex") as search,
            patch("viajante.cli._print_flex_report"),
            patch("viajante.cli._flex_exit_code", return_value=0),
        ):
            code = main(
                [
                    "flex",
                    "JFK-LHR",
                    "--around",
                    "2026-09-12",
                    "--flex",
                    "1",
                    "--bags",
                    "1",
                    "--via",
                    "LIS",
                    "--no-overnight",
                    "IST",
                    "--require-overnight",
                    "any",
                    "--exclude-airports",
                    "HND",
                    "--include-airports",
                    "NRT,HND",
                    "--airlines",
                    "IB",
                    "--alliance",
                    "star",
                    "--exclude-alliance",
                    "oneworld",
                    "--price-cap",
                    "200",
                    "--depart-window",
                    "06:00-20:00",
                    "--arrive-before",
                    "10:00",
                    "--depart-after",
                    "18:00",
                    "--max-layover",
                    "3",
                    "--min-layover",
                    "1",
                    "--max-duration",
                    "8",
                ]
            )
        self.assertEqual(code, 0)
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["bags"], 1)
        self.assertEqual(kwargs["via"], ("LIS",))
        self.assertEqual(kwargs["no_overnight"], ("IST",))
        self.assertEqual(kwargs["require_overnight"], ("any",))
        self.assertEqual(kwargs["exclude_airports"], ("HND",))
        self.assertEqual(kwargs["include_airports"], ("NRT", "HND"))
        self.assertEqual(kwargs["airlines"], ("IB",))
        self.assertEqual(kwargs["alliances"], ("star",))
        self.assertEqual(kwargs["exclude_alliances"], ("oneworld",))
        self.assertEqual(kwargs["price_cap"], 200)
        self.assertEqual(kwargs["depart_window"], (6 * 60, 20 * 60))
        self.assertEqual(kwargs["arrive_before"], 10 * 60)
        self.assertEqual(kwargs["depart_after"], 18 * 60)
        self.assertEqual(kwargs["max_layover_hours"], 3)
        self.assertEqual(kwargs["min_layover_hours"], 1)
        self.assertEqual(kwargs["max_duration_hours"], 8)
        self.assertIsNone(kwargs["carry_on"])
        self.assertIsNone(kwargs["exclude_via"])

    def test_flex_unnamed_shop_filters_stay_unset(self) -> None:
        with (
            patch("viajante.cli.search_flex") as search,
            patch("viajante.cli._print_flex_report"),
            patch("viajante.cli._flex_exit_code", return_value=0),
        ):
            code = main(
                [
                    "flex",
                    "JFK-LHR",
                    "--around",
                    "2026-09-12",
                    "--flex",
                    "1",
                ]
            )
        self.assertEqual(code, 0)
        kwargs = search.call_args.kwargs
        self.assertIsNone(kwargs["bags"])
        self.assertIsNone(kwargs["via"])
        self.assertIsNone(kwargs["no_overnight"])
        self.assertIsNone(kwargs["require_overnight"])
        self.assertIsNone(kwargs["exclude_airports"])
        self.assertIsNone(kwargs["include_airports"])
        self.assertIsNone(kwargs["airlines"])
        self.assertIsNone(kwargs["alliances"])
        self.assertIsNone(kwargs["exclude_alliances"])
        self.assertIsNone(kwargs["price_cap"])
        self.assertIsNone(kwargs["depart_window"])
        self.assertIsNone(kwargs["arrive_before"])
        self.assertIsNone(kwargs["depart_after"])
        self.assertIsNone(kwargs["max_layover_hours"])
        self.assertIsNone(kwargs["min_layover_hours"])
        self.assertIsNone(kwargs["max_duration_hours"])
        self.assertFalse(kwargs["nearby"])
        self.assertEqual(kwargs["children"], 0)
        self.assertEqual(kwargs["infants_in_seat"], 0)
        self.assertEqual(kwargs["infants_on_lap"], 0)
        self.assertEqual(kwargs["currency"], "USD")
        self.assertIsNone(kwargs["country"])

    def test_flex_forwards_named_occupancy(self) -> None:
        with (
            patch("viajante.cli.search_flex") as search,
            patch("viajante.cli._print_flex_report"),
            patch("viajante.cli._flex_exit_code", return_value=0),
        ):
            code = main(
                [
                    "flex",
                    "JFK-LHR",
                    "--around",
                    "2026-09-12",
                    "--flex",
                    "1",
                    "--adults",
                    "2",
                    "--children",
                    "1",
                    "--infants-in-seat",
                    "1",
                    "--infants-on-lap",
                    "1",
                ]
            )
        self.assertEqual(code, 0)
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["adults"], 2)
        self.assertEqual(kwargs["children"], 1)
        self.assertEqual(kwargs["infants_in_seat"], 1)
        self.assertEqual(kwargs["infants_on_lap"], 1)

    def test_flex_forwards_named_currency_country(self) -> None:
        with (
            patch("viajante.cli.search_flex") as search,
            patch("viajante.cli._print_flex_report"),
            patch("viajante.cli._flex_exit_code", return_value=0),
        ):
            code = main(
                [
                    "flex",
                    "JFK-LHR",
                    "--around",
                    "2026-09-12",
                    "--flex",
                    "1",
                    "--currency",
                    "usd",
                    "--country",
                    "us",
                ]
            )
        self.assertEqual(code, 0)
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["currency"], "USD")
        self.assertEqual(kwargs["country"], "US")

    def test_past_around_is_rejected_before_search(self) -> None:
        with patch("viajante.cli.search_flex") as search:
            code = main(
                [
                    "flex",
                    "BOS-LHR",
                    "--around",
                    "2020-01-01",
                    "--flex",
                    "3",
                ]
            )
        self.assertEqual(code, 1)
        search.assert_not_called()

    def test_prints_chosen_day_and_fare(self) -> None:
        source = FakeDaySource(
            cards={
                **_shopped(
                    (date(2026, 9, 9), 520.0),
                    (date(2026, 9, 10), 388.0),
                    (date(2026, 9, 11), 410.0),
                ),
                date(2026, 9, 10): (
                    RawFlightCard(
                        airline="British Airways",
                        departure="18:00",
                        arrival="06:00",
                        duration="7 hr",
                        stops="Nonstop",
                        price="€350",
                    ),
                ),
            },
        )
        with patch("viajante.dates.GoogleFlightsHttpSource", return_value=source):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(
                    [
                        "flex",
                        "BOS-LHR",
                        "--around",
                        "2026-09-12",
                        "--flex",
                        "3",
                        "--nights",
                        "7",
                        "--baggage-buffer",
                        "0",
                    ]
                )
        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("BOS -> LHR", output)
        self.assertIn("around 2026-09-12", output)
        self.assertIn("chosen 2026-09-10", output)
        self.assertIn("350 USD", output)
        self.assertIn("rt, 7 nights", output)
        self.assertNotIn("€", output)


class NearbyDateFlexTests(unittest.TestCase):
    def test_dates_nearby_expands_london_and_default_keeps_heathrow(self) -> None:
        priced = _shopped((date(2026, 9, 1), 80.0))
        off_source = FakeDaySource(cards=priced)
        off = search_dates("BOS", "LHR", date(2026, 9, 1), date(2026, 9, 1), source=off_source)
        self.assertIsInstance(off, DateCalendarReport)
        self.assertEqual((off.origin, off.destination), ("BOS", "LHR"))
        self.assertIsNone(off.nearby_label)
        self.assertEqual(off_source.fetch_calls, 1)
        self.assertEqual(off_source.fetched_queries[-1].destination, "LHR")

        on_source = FakeDaySource(cards=priced)
        reports = search_dates(
            "BOS", "LHR", date(2026, 9, 1), date(2026, 9, 1), nearby=True, source=on_source
        )
        self.assertIsInstance(reports, tuple)
        pairs = [(row.origin, row.destination) for row in reports]
        self.assertEqual(pairs[0], ("BOS", "LHR"))
        dests = {dest for _origin, dest in pairs}
        self.assertTrue({"LHR", "LGW", "STN", "LTN", "LCY"} <= dests)
        self.assertNotIn("BQH", dests)
        self.assertTrue(all(row.origin == "BOS" for row in reports))
        self.assertTrue(all(row.nearby_label for row in reports))
        self.assertEqual(reports[0].to_dict()["nearby_label"], "nearby London LHR")
        self.assertEqual({query.destination for query in on_source.fetched_queries}, dests)

    def test_dates_nearby_unknown_city_does_not_invent_codes(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 40.0)))
        report = search_dates(
            "MAD", "BCN", date(2026, 9, 1), date(2026, 9, 1), nearby=True, source=source
        )
        self.assertIsInstance(report, DateCalendarReport)
        self.assertEqual((report.origin, report.destination), ("MAD", "BCN"))
        self.assertIsNone(report.nearby_label)
        self.assertEqual(source.fetch_calls, 1)

    def test_flex_nearby_expands_london_and_default_keeps_heathrow(self) -> None:
        off_source = _flex_shop_source(_card(price="€90"))
        off = search_flex("BOS", "LHR", date(2026, 9, 12), 3, source=off_source, baggage_buffer=0)
        self.assertIsInstance(off, FlexSearchReport)
        self.assertEqual((off.origin, off.destination), ("BOS", "LHR"))
        self.assertIsNone(off.nearby_label)
        self.assertEqual(off_source.fetch_calls, 7)

        on_source = _flex_shop_source(_card(price="€90"))
        reports = search_flex(
            "BOS", "LHR", date(2026, 9, 12), 3, nearby=True, source=on_source, baggage_buffer=0
        )
        self.assertIsInstance(reports, tuple)
        dests = {row.destination for row in reports}
        self.assertEqual(reports[0].destination, "LHR")
        self.assertTrue({"LHR", "LGW", "STN", "LTN", "LCY"} <= dests)
        self.assertNotIn("BQH", dests)
        self.assertTrue(all(row.origin == "BOS" for row in reports))
        self.assertTrue(all(row.nearby_label for row in reports))
        self.assertEqual(reports[0].to_dict()["nearby_label"], "nearby London LHR")
        self.assertEqual(on_source.fetch_calls, len(reports) * 7)  # seven days, no second shop
        self.assertEqual({query.destination for query in on_source.fetched_queries}, dests)

    def test_flex_nearby_unknown_city_does_not_invent_codes(self) -> None:
        source = FakeDaySource(
            cards={
                **_shopped(
                    (date(2026, 9, 11), 80.0), (date(2026, 9, 12), 70.0), (date(2026, 9, 13), 90.0)
                ),
                date(2026, 9, 12): (_card(price="€70"),),
            },
        )
        report = search_flex(
            "MAD", "BCN", date(2026, 9, 12), 1, nearby=True, source=source, baggage_buffer=0
        )
        self.assertIsInstance(report, FlexSearchReport)
        self.assertEqual((report.origin, report.destination), ("MAD", "BCN"))
        self.assertIsNone(report.nearby_label)
        self.assertEqual(source.fetch_calls, 3)


class ExcludeAirportsDateFlexTests(unittest.TestCase):
    def test_dates_named_dest_excluded_is_empty(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 80.0)))
        report = search_dates(
            "BOS",
            "HND",
            date(2026, 9, 1),
            date(2026, 9, 1),
            exclude_airports=("HND",),
            source=source,
        )
        self.assertIsInstance(report, DateCalendarReport)
        self.assertEqual((report.origin, report.destination), ("BOS", "HND"))
        self.assertEqual(report.days, ())
        self.assertEqual(source.fetch_calls, 0)
        unnamed = FakeDaySource(_shopped((date(2026, 9, 1), 80.0)))
        kept = search_dates("BOS", "HND", date(2026, 9, 1), date(2026, 9, 1), source=unnamed)
        self.assertEqual(len(kept.days), 1)
        self.assertEqual(kept.days[0].price, 80.0)
        self.assertEqual(unnamed.fetch_calls, 1)

    def test_dates_named_origin_excluded_is_empty(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 80.0)))
        report = search_dates(
            "HND",
            "SIN",
            date(2026, 9, 1),
            date(2026, 9, 1),
            exclude_airports=("HND",),
            source=source,
        )
        self.assertIsInstance(report, DateCalendarReport)
        self.assertEqual((report.origin, report.destination), ("HND", "SIN"))
        self.assertEqual(report.days, ())
        self.assertEqual(source.fetch_calls, 0)

    def test_dates_nearby_does_not_sneak_excluded_code_back(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 80.0)))
        reports = search_dates(
            "BOS",
            "HND",
            date(2026, 9, 1),
            date(2026, 9, 1),
            nearby=True,
            exclude_airports=("HND",),
            source=source,
        )
        rows = reports if isinstance(reports, tuple) else (reports,)
        dests = {row.destination for row in rows}
        self.assertNotIn("HND", dests)
        self.assertIn("NRT", dests)
        self.assertEqual({query.destination for query in source.fetched_queries}, dests)
        self.assertNotIn("HND", {query.destination for query in source.fetched_queries})

    def test_flex_named_dest_excluded_is_empty(self) -> None:
        source = _flex_shop_source(_card(price="€90"))
        report = search_flex(
            "BOS",
            "HND",
            date(2026, 9, 12),
            3,
            exclude_airports=("HND",),
            source=source,
            baggage_buffer=0,
        )
        self.assertIsInstance(report, FlexSearchReport)
        self.assertEqual((report.origin, report.destination), ("BOS", "HND"))
        self.assertEqual(report.days, ())
        self.assertEqual(report.offers, ())
        self.assertIsNone(report.chosen_date)
        self.assertEqual(source.fetch_calls, 0)
        self.assertEqual(source.fetch_calls, 0)
        unnamed = _flex_shop_source(_card(price="€90"))
        kept = search_flex("BOS", "HND", date(2026, 9, 12), 3, source=unnamed, baggage_buffer=0)
        self.assertEqual(kept.destination, "HND")
        self.assertTrue(kept.offers)
        self.assertEqual(unnamed.fetch_calls, 7)

    def test_flex_nearby_does_not_sneak_excluded_code_back(self) -> None:
        source = _flex_shop_source(_card(price="€90"))
        reports = search_flex(
            "BOS",
            "HND",
            date(2026, 9, 12),
            3,
            nearby=True,
            exclude_airports=("HND",),
            source=source,
            baggage_buffer=0,
        )
        rows = reports if isinstance(reports, tuple) else (reports,)
        dests = {row.destination for row in rows}
        self.assertNotIn("HND", dests)
        self.assertIn("NRT", dests)
        self.assertEqual({query.destination for query in source.fetched_queries}, dests)


class IncludeAirportsDateFlexTests(unittest.TestCase):
    def test_dates_named_dest_in_include_list_keeps(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 80.0)))
        report = search_dates(
            "BOS",
            "NRT",
            date(2026, 9, 1),
            date(2026, 9, 1),
            include_airports=("NRT", "HND"),
            source=source,
        )
        self.assertIsInstance(report, DateCalendarReport)
        self.assertEqual(report.destination, "NRT")
        self.assertEqual(len(report.days), 1)
        self.assertEqual(source.fetch_calls, 1)

    def test_dates_named_dest_not_in_include_list_is_empty(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 80.0)))
        report = search_dates(
            "BOS",
            "KIX",
            date(2026, 9, 1),
            date(2026, 9, 1),
            include_airports=("NRT", "HND"),
            source=source,
        )
        self.assertIsInstance(report, DateCalendarReport)
        self.assertEqual((report.origin, report.destination), ("BOS", "KIX"))
        self.assertEqual(report.days, ())
        self.assertEqual(source.fetch_calls, 0)
        unnamed = FakeDaySource(_shopped((date(2026, 9, 1), 80.0)))
        kept = search_dates("BOS", "KIX", date(2026, 9, 1), date(2026, 9, 1), source=unnamed)
        self.assertEqual(len(kept.days), 1)
        self.assertEqual(unnamed.fetch_calls, 1)

    def test_dates_nearby_keeps_owned_same_city_already_in_list(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 80.0)))
        reports = search_dates(
            "BOS",
            "NRT",
            date(2026, 9, 1),
            date(2026, 9, 1),
            nearby=True,
            include_airports=("HND",),
            source=source,
        )
        rows = reports if isinstance(reports, tuple) else (reports,)
        dests = {row.destination for row in rows}
        self.assertEqual(dests, {"HND"})
        self.assertNotIn("NRT", dests)
        self.assertEqual({query.destination for query in source.fetched_queries}, dests)

    def test_dates_exclude_wins_on_include_overlap(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 80.0)))
        report = search_dates(
            "BOS",
            "HND",
            date(2026, 9, 1),
            date(2026, 9, 1),
            include_airports=("NRT", "HND"),
            exclude_airports=("HND",),
            source=source,
        )
        self.assertEqual(report.days, ())
        self.assertEqual(source.fetch_calls, 0)

    def test_dates_include_is_dests_only_origin_in_list_does_not_keep(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 80.0)))
        report = search_dates(
            "BOS",
            "NRT",
            date(2026, 9, 1),
            date(2026, 9, 1),
            include_airports=("BOS",),
            source=source,
        )
        self.assertEqual(report.days, ())
        self.assertEqual(source.fetch_calls, 0)
        self.assertEqual((report.origin, report.destination), ("BOS", "NRT"))

    def test_flex_named_dest_not_in_include_list_is_empty(self) -> None:
        source = _flex_shop_source(_card(price="€90"))
        report = search_flex(
            "BOS",
            "KIX",
            date(2026, 9, 12),
            3,
            include_airports=("NRT", "HND"),
            source=source,
            baggage_buffer=0,
        )
        self.assertIsInstance(report, FlexSearchReport)
        self.assertEqual((report.origin, report.destination), ("BOS", "KIX"))
        self.assertEqual(report.days, ())
        self.assertEqual(report.offers, ())
        self.assertEqual(source.fetch_calls, 0)
        unnamed = _flex_shop_source(_card(price="€90"))
        kept = search_flex("BOS", "KIX", date(2026, 9, 12), 3, source=unnamed, baggage_buffer=0)
        self.assertEqual(kept.destination, "KIX")
        self.assertTrue(kept.offers)
        self.assertEqual(unnamed.fetch_calls, 7)

    def test_flex_nearby_keeps_owned_same_city_already_in_list(self) -> None:
        source = _flex_shop_source(_card(price="€90"))
        reports = search_flex(
            "BOS",
            "NRT",
            date(2026, 9, 12),
            3,
            nearby=True,
            include_airports=("HND",),
            source=source,
            baggage_buffer=0,
        )
        rows = reports if isinstance(reports, tuple) else (reports,)
        dests = {row.destination for row in rows}
        self.assertEqual(dests, {"HND"})
        self.assertNotIn("NRT", dests)
        self.assertEqual({query.destination for query in source.fetched_queries}, dests)

    def test_flex_exclude_wins_on_include_overlap(self) -> None:
        source = _flex_shop_source(_card(price="€90"))
        report = search_flex(
            "BOS",
            "HND",
            date(2026, 9, 12),
            3,
            include_airports=("NRT", "HND"),
            exclude_airports=("HND",),
            source=source,
            baggage_buffer=0,
        )
        self.assertEqual(report.days, ())
        self.assertEqual(report.offers, ())
        self.assertEqual(source.fetch_calls, 0)


class StopsCompareShopParityTests(unittest.TestCase):
    def test_flex_ranked_top_hides_slow_one_stop_that_compare_keeps(self) -> None:
        source = _flex_shop_source(
            _card(
                airline="Iberia",
                price="€88",
                duration="1 hr 20 min",
                stops="Nonstop",
                departure="09:30",
                arrival="10:50",
            ),
            _card(
                airline="Air Europa",
                price="€69",
                duration="21 hr",
                stops="1 stop",
                layover_city="Palma",
                layover_hours=18.0,
                departure="21:00",
                arrival="18:00",
            ),
        )
        report = search_flex(
            "JFK", "LHR", date(2026, 9, 12), 1, source=source, baggage_buffer=0, top=8
        )
        self.assertEqual([offer.airline for offer in report.offers], ["Iberia"])
        compare = report.stops_compare
        assert compare is not None
        assert compare.nonstop is not None
        assert compare.one_stop is not None
        self.assertEqual(compare.one_stop.airline, "Air Europa")
        self.assertEqual(compare.one_stop.price, 69.0)

    def test_dates_sweep_stamps_compare_from_that_day_shop(self) -> None:
        source = FakeDaySource(
            cards={
                date(2026, 9, 1): (
                    _card(airline="Iberia", price="€88", stops="Nonstop"),
                    _card(
                        airline="Ryanair",
                        price="€49",
                        duration="5 hr",
                        stops="1 stop",
                        layover_city="OPO",
                    ),
                    _card(airline="Vueling", price="€120", stops="Nonstop"),
                ),
                date(2026, 9, 2): (_card(airline="Iberia", price="€38", stops="Nonstop"),),
            },
        )
        report = search_dates(
            "JFK", "LHR", date(2026, 9, 1), date(2026, 9, 2), source=source, baggage_buffer=0
        )
        self.assertEqual(report.fetch_backend, "calendar")
        first = report.days[0].stops_compare
        assert first is not None
        assert first.nonstop is not None
        assert first.one_stop is not None
        self.assertEqual(first.nonstop.price, 88.0)
        self.assertEqual(first.one_stop.price, 49.0)
        self.assertEqual(report.days[0].price, 49.0)
        second = report.days[1].stops_compare
        assert second is not None
        self.assertEqual(second.nonstop.price, 38.0)
        self.assertIsNone(second.one_stop)
        self.assertEqual(set(report.days[1].to_dict(currency="EUR")["stops_compare"]), {"nonstop"})
        self.assertNotIn("stops_compare", report.to_dict())

    def test_dates_sweep_omits_block_when_both_buckets_empty(self) -> None:
        source = FakeDaySource(
            cards={
                date(2026, 9, 1): (
                    _card(
                        airline="China Southern",
                        price="€314",
                        duration="21 hr",
                        stops="2 stops",
                    ),
                ),
            },
        )
        report = search_dates(
            "JFK", "LHR", date(2026, 9, 1), date(2026, 9, 1), max_stops=2, source=source
        )
        self.assertEqual(report.days[0].price, 314.0)
        self.assertEqual(report.days[0].stops_count, 2)
        self.assertIsNone(report.days[0].stops_compare)
        self.assertNotIn("stops_compare", report.days[0].to_dict(currency="EUR"))

    def test_flex_cli_prints_compare(self) -> None:
        source = _flex_shop_source(
            _card(airline="Iberia", price="€88", stops="Nonstop"),
            _card(airline="Ryanair", price="€49", duration="5 hr", stops="1 stop"),
        )
        with patch("viajante.dates.GoogleFlightsHttpSource", return_value=source):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(
                    [
                        "flex",
                        "JFK-LHR",
                        "--around",
                        "2026-09-12",
                        "--flex",
                        "1",
                        "--baggage-buffer",
                        "0",
                    ]
                )
        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("Cheapest nonstop:", output)
        self.assertIn("88 USD", output)
        self.assertIn("Cheapest 1-stop:", output)
        self.assertIn("49 USD", output)


class GoogleFlightsUrlShopParityTests(unittest.TestCase):
    def test_flex_shop_stamps_owned_query_and_offer_urls(self) -> None:
        source = _flex_shop_source(_card(booking_token="tok"))
        report = search_flex("JFK", "LHR", date(2026, 9, 12), 1, source=source, baggage_buffer=0)
        shop = calendar_trip("JFK", "LHR", date(2026, 9, 12), max_stops=1)
        expected_query = google_flights_url(shop, currency="USD")
        expected_offer = expected_query
        self.assertEqual(report.google_flights_url, expected_query)
        self.assertEqual(report.offers[0].google_flights_url, expected_offer)
        self.assertNotIn("booking_token=", report.offers[0].google_flights_url or "")
        payload = report.to_dict()
        self.assertEqual(payload["google_flights_url"], expected_query)
        self.assertEqual(payload["offers"][0]["google_flights_url"], expected_offer)
        self.assertNotIn("booking_token", report.days[0].to_dict(currency="EUR"))

    def test_flex_calendar_only_stamps_query_url_from_around_date(self) -> None:
        miss = search_flex(
            "BOS",
            "LHR",
            date(2026, 9, 12),
            3,
            source=FakeDaySource(_shopped()),
        )
        expected = google_flights_url(
            calendar_trip("BOS", "LHR", date(2026, 9, 12), max_stops=1), currency="USD"
        )
        self.assertEqual(miss.offers, ())
        self.assertEqual(miss.google_flights_url, expected)
        self.assertEqual(miss.to_dict()["google_flights_url"], expected)
        self.assertNotIn("booking_token=", expected)

    def test_flex_omits_url_when_encode_cannot_run(self) -> None:
        source = _flex_shop_source(_card(booking_token="tok"))
        with patch("viajante.dates.google_flights_url", return_value=None):
            report = search_flex(
                "JFK", "LHR", date(2026, 9, 12), 1, source=source, baggage_buffer=0
            )
        self.assertIsNone(report.google_flights_url)
        self.assertNotIn("google_flights_url", report.to_dict())
        self.assertIsNone(report.offers[0].google_flights_url)
        self.assertNotIn("google_flights_url", report.offers[0].to_dict(currency="EUR"))
        self.assertEqual(report.offers[0].booking_token, "tok")

    def test_dates_compact_stamps_query_url_without_inventing_a_token(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 45.0), (date(2026, 9, 2), 38.0)))
        report = search_dates("JFK", "LHR", date(2026, 9, 1), date(2026, 9, 2), source=source)
        seed = calendar_trip("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        day = calendar_trip("JFK", "LHR", date(2026, 9, 2), max_stops=1)
        self.assertEqual(report.fetch_backend, "calendar")
        self.assertEqual(report.google_flights_url, google_flights_url(seed, currency="USD"))
        self.assertEqual(
            report.days[0].google_flights_url, google_flights_url(seed, currency="USD")
        )
        self.assertEqual(report.days[1].google_flights_url, google_flights_url(day, currency="USD"))
        self.assertNotIn("booking_token", report.days[0].to_dict(currency="EUR"))
        self.assertNotIn("booking_token=", report.days[0].google_flights_url or "")
        self.assertNotIn("booking_token=", report.google_flights_url or "")
        cell = DatePriceRow(departure_date=date(2026, 9, 1), price=45.0)
        self.assertIsNone(cell.google_flights_url)
        self.assertNotIn("google_flights_url", cell.to_dict(currency="EUR"))
        self.assertNotIn("booking_token", cell.to_dict(currency="EUR"))

    def test_dates_sweep_stamps_shop_query_url_without_inventing_a_token(self) -> None:
        source = FakeDaySource(
            cards={date(2026, 9, 1): (_card(booking_token="live-tok"),)},
        )
        report = search_dates("JFK", "LHR", date(2026, 9, 1), date(2026, 9, 1), source=source)
        shop = calendar_trip("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        expected = google_flights_url(shop, currency="USD")
        self.assertEqual(report.fetch_backend, "calendar")
        self.assertEqual(report.google_flights_url, expected)
        self.assertEqual(report.days[0].google_flights_url, expected)
        self.assertNotIn("booking_token", report.days[0].to_dict(currency="EUR"))
        self.assertNotIn("booking_token=", report.days[0].google_flights_url or "")

    def test_dates_omits_url_when_encode_cannot_run(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 45.0)))
        with patch("viajante.dates.google_flights_url", return_value=None):
            report = search_dates("JFK", "LHR", date(2026, 9, 1), date(2026, 9, 1), source=source)
        self.assertIsNone(report.google_flights_url)
        self.assertNotIn("google_flights_url", report.to_dict())
        self.assertIsNone(report.days[0].google_flights_url)
        self.assertNotIn("google_flights_url", report.days[0].to_dict(currency="EUR"))

    def test_flex_cli_prints_owned_url(self) -> None:
        source = _flex_shop_source(_card(booking_token="tok"))
        with patch("viajante.dates.GoogleFlightsHttpSource", return_value=source):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(
                    [
                        "flex",
                        "JFK-LHR",
                        "--around",
                        "2026-09-12",
                        "--flex",
                        "1",
                        "--baggage-buffer",
                        "0",
                    ]
                )
        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("https://www.google.com/travel/flights/search?tfs=", output)
        self.assertNotIn("booking_token=", output)

    def test_dates_cli_prints_owned_url(self) -> None:
        source = FakeDaySource(_shopped((date(2026, 9, 1), 45.0)))
        with patch("viajante.dates.GoogleFlightsHttpSource", return_value=source):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(["dates", "JFK-LHR", "--from", "2026-09-01", "--to", "2026-09-01"])
        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("https://www.google.com/travel/flights", output)
        self.assertIn("tfs=", output)
        self.assertNotIn("booking_token=", output)


class DatesBaggageBufferTests(unittest.TestCase):
    def test_named_buffer_changes_sweep_winner_versus_zero(self) -> None:
        cards = {
            date(2026, 9, 1): (
                _card(airline="Ryanair", price="€50"),
                _card(airline="Iberia", price="€90"),
            ),
        }
        off = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 1),
            source=FakeDaySource(cards=cards),
            baggage_buffer=0,
        )
        self.assertEqual(off.days[0].airline, "Ryanair")
        self.assertEqual(off.days[0].price, 50.0)
        self.assertEqual(off.days[0].baggage_buffer, 0)
        named = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 1),
            source=FakeDaySource(cards=cards),
            baggage_buffer=70,
        )
        self.assertEqual(named.days[0].airline, "Iberia")
        self.assertEqual(named.days[0].price, 90.0)
        self.assertEqual(named.days[0].baggage_buffer, 0)
        self.assertNotEqual(named.days[0].price, 120.0)

    def test_unnamed_buffer_ranks_on_fare_alone(self) -> None:
        cards = {
            date(2026, 9, 1): (
                _card(airline="Ryanair", price="€50"),
                _card(airline="Iberia", price="€90"),
            ),
        }
        unnamed = search_dates(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            date(2026, 9, 1),
            source=FakeDaySource(cards=cards),
        )
        self.assertEqual(unnamed.days[0].airline, "Ryanair")
        self.assertEqual(unnamed.days[0].price, 50.0)
        self.assertEqual(unnamed.days[0].baggage_buffer, 0)

    def test_cli_forwards_named_buffer_and_rejects_negative(self) -> None:
        with (
            patch("viajante.cli.search_dates") as search,
            patch("viajante.cli._print_dates_report"),
            patch("viajante.cli._dates_exit_code", return_value=0),
        ):
            code = main(
                [
                    "dates",
                    "JFK-LHR",
                    "--from",
                    "2026-09-01",
                    "--to",
                    "2026-09-02",
                    "--baggage-buffer",
                    "0",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(search.call_args.kwargs["baggage_buffer"], 0)
        with patch("viajante.cli.search_dates") as search:
            self.assertEqual(
                main(
                    [
                        "dates",
                        "JFK-LHR",
                        "--from",
                        "2026-09-01",
                        "--to",
                        "2026-09-02",
                        "--baggage-buffer",
                        "-1",
                    ]
                ),
                1,
            )
        search.assert_not_called()


if __name__ == "__main__":
    unittest.main()
