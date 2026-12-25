from __future__ import annotations

import _isolate  # noqa: F401
import unittest
from datetime import date, datetime
from random import Random
from types import SimpleNamespace
from typing import Sequence
from unittest.mock import patch

from viajante.airports import get_airport, place_label_codes
from viajante.control import SearchDeadline
from viajante.flight_filters import (
    NO_OFFER_FILTERS,
    _overnight_from_owned_clocks,
    parse_depart_window,
    parse_named_clock,
    parse_offer_filters,
    parse_overnight_airports,
    parse_overnight_lists,
    parse_via_airports,
)
from viajante.flight_offers import (
    _normalize_offer,
    _rank_offers,
    _shop_offers,
    compare_nonstop_vs_one_stop,
    is_low_cost,
    offers_from_cards,
)
from viajante.flight_packages import _passes_packaged_filters
from viajante.flight_routes import (
    as_trips,
    drop_excluded_airport_trips,
    expand_nearby_trips,
    keep_included_dest_trips,
    nearby_notes,
    normalize_trip_kind,
    parse_flight_plan,
    parse_route_specs,
)
from viajante.flights import (
    _run_search,
    classify_failure,
    get_flights,
    resolve_fetch_mode,
    search_flights,
)
from viajante.google_flights import (
    GoogleFlightsBlocked,
    GoogleFlightsMarkupError,
    GoogleFlightsRejected,
    NoFlightsFound,
    RawFlightCard,
    google_flights_url,
)
from viajante.models import (
    FlightOffer,
    FlightQuery,
    MultiCity,
    QueryFailure,
    QuerySuccess,
    RawJourneyLeg,
    RawLayover,
    RawSegment,
    RoundTrip,
    SearchErrorCode,
    SearchReport,
)
from viajante.orchestration import (
    BACKOFF_BASE_SECONDS,
    BACKOFF_JITTER_SECONDS,
    MAX_ATTEMPTS,
    REQUEST_DELAY_SECONDS,
    REQUEST_JITTER_SECONDS,
    sweep_inter_query_delay_seconds,
)
from viajante.ratelimit import NOT_SENT


def card(
    *,
    airline: str = "Air",
    departure: str = "08:00",
    arrival: str = "09:00",
    price: str = "99 €",
    duration: str = "1 h",
    stops: str = "Nonstop",
    layover_city: str | None = None,
    layover_hours: float | None = None,
    airline_codes: tuple[str, ...] | None = None,
    flight_numbers: tuple[str, ...] | None = None,
    checked_bags: int | None = None,
    carry_on: int | None = None,
    booking_token: str | None = None,
    legs: tuple[RawJourneyLeg, ...] = (),
) -> RawFlightCard:
    return RawFlightCard(
        airline=airline,
        departure=departure,
        arrival=arrival,
        price=price,
        duration=duration,
        stops=stops,
        layover_city=layover_city,
        layover_hours=layover_hours,
        airline_codes=airline_codes,
        flight_numbers=flight_numbers,
        checked_bags=checked_bags,
        carry_on=carry_on,
        booking_token=booking_token,
        legs=legs,
    )


def overnight_card(
    *,
    city: str = "IST",
    inbound_arr: str | None = "22:00",
    outbound_dep: str | None = "08:00",
    hours: float | None = 10.0,
    price: str = "40 €",
    origin: str = "JFK",
    dest: str = "BKK",
) -> RawFlightCard:
    return card(
        stops="1 stop",
        layover_city=city,
        layover_hours=hours,
        price=price,
        duration="20 h",
        legs=(
            RawJourneyLeg(
                departure="10:00",
                arrival="20:00",
                duration="20 h",
                stops="1 stop",
                segments=(
                    RawSegment(
                        origin=origin,
                        destination=city,
                        departure="10:00",
                        arrival=inbound_arr,
                    ),
                    RawSegment(
                        origin=city,
                        destination=dest,
                        departure=outbound_dep,
                        arrival="20:00",
                    ),
                ),
                layovers=(RawLayover(city=city, hours=hours),),
            ),
        ),
    )


class FakeSource:
    def __init__(self, responses: dict[tuple, object]) -> None:
        self.responses = responses
        self.fetch_calls = 0
        self.reset_calls = 0
        self.closed = False
        self.config = SimpleNamespace(html_lang="en", currency="EUR")

    def fetch(self, query) -> Sequence[RawFlightCard]:
        self.fetch_calls += 1
        if isinstance(query, FlightQuery):
            key = (
                query.origin,
                query.destination,
                query.departure_date.isoformat(),
                query.max_stops,
            )
        else:
            first = query.legs[0]
            key = (
                first.origin,
                first.destination,
                first.departure_date.isoformat(),
                first.max_stops,
            )
        response = self.responses.get(key)
        if isinstance(response, Exception):
            raise response
        if response is None:
            raise RuntimeError("missing fake response")
        return response

    def reset(self) -> None:
        self.reset_calls += 1

    def close(self) -> None:
        self.closed = True


class LowCostClassificationTests(unittest.TestCase):
    def test_matching_ignores_case_and_punctuation(self) -> None:
        for variant in ("Ryanair", "ryanair", "RYANAIR", "EasyJet", "easyJet"):
            with self.subTest(variant=variant):
                self.assertTrue(is_low_cost(variant))
        self.assertTrue(is_low_cost("T'Way Air"))
        self.assertTrue(is_low_cost("Tway Air"))

    def test_european_carriers_on_the_documented_routes_are_covered(self) -> None:
        for airline in ("Vueling", "Wizz Air", "Transavia", "Volotea", "Norwegian"):
            with self.subTest(airline=airline):
                self.assertTrue(is_low_cost(airline))

    def test_full_service_carriers_are_not_penalised(self) -> None:
        for airline in ("Iberia", "Air Europa", "Lufthansa", "Iberia Express", ""):
            with self.subTest(airline=airline):
                self.assertFalse(is_low_cost(airline))

    def test_matching_respects_word_boundaries(self) -> None:
        self.assertFalse(is_low_cost("Peachtree Air"))


class FailureClassificationTests(unittest.TestCase):
    def test_empty_results_are_not_a_fetch_failure(self) -> None:
        error = classify_failure(NoFlightsFound("No options matching your search"))
        self.assertEqual(error.code, SearchErrorCode.NO_RESULTS)
        self.assertEqual(
            error.message,
            "Google Flights returned no flights for this route and date.",
        )

    def test_rejected_shopping_query_is_rejected(self) -> None:
        error = classify_failure(GoogleFlightsRejected("unknown airport"))
        self.assertEqual(error.code, SearchErrorCode.REJECTED)
        self.assertIn("rejected", error.message.casefold())
        self.assertIn("Check the route and dates", error.message)
        self.assertIn("one airport", error.message)
        self.assertNotIn("unknown airport", error.message)

    def test_missing_chromium_is_reported_as_browser_unavailable(self) -> None:
        error = classify_failure(
            RuntimeError("Executable doesn't exist at /ms-playwright/chromium/headless")
        )
        self.assertEqual(error.code, SearchErrorCode.BROWSER_UNAVAILABLE)
        self.assertIn("playwright install chromium", error.message)

    def test_markup_errors_are_markup_drift(self) -> None:
        error = classify_failure(GoogleFlightsMarkupError("no results grid"))
        self.assertEqual(error.code, SearchErrorCode.MARKUP_DRIFT)
        self.assertIn("no results grid", error.message)

    def test_failed_query_is_not_complete_coverage(self):
        query = FlightQuery("JFK", "LHR", date(2027, 1, 23))
        failure = QueryFailure(query, classify_failure(GoogleFlightsMarkupError("missing board")))
        report = SearchReport(datetime(2026, 11, 1), (failure,), currency="USD")
        self.assertFalse(report.coverage.complete)
        self.assertEqual(report.coverage.stopping_reason, "partial_results")

    def test_http_blocks_are_blocked(self) -> None:
        error = classify_failure(GoogleFlightsBlocked("consent wall"))
        self.assertEqual(error.code, SearchErrorCode.BLOCKED)
        self.assertIn("consent wall", error.message)

    def test_unrecognised_failures_keep_their_original_text(self) -> None:
        error = classify_failure(TimeoutError("Timeout 60000ms exceeded"))
        self.assertEqual(error.code, SearchErrorCode.FETCH_FAILED)
        self.assertIn("timed out", error.message.casefold())
        self.assertIn("Wait a minute", error.message)
        self.assertNotIn("Timeout 60000ms exceeded", error.message)


class DetailBlockStopsTests(unittest.TestCase):
    def test_a_block_sends_nothing_more_and_skips_the_pacing_sleep(self) -> None:
        queries = tuple(
            FlightQuery(origin, dest, date(2026, 9, 1), max_stops=1)
            for origin, dest in (("JFK", "LHR"), ("JFK", "CDG"), ("JFK", "AMS"))
        )
        source = FakeSource({("JFK", "LHR", "2026-09-01", 1): GoogleFlightsBlocked("consent wall")})
        sleeps: list[float] = []
        report = _run_search(
            queries,
            top=8,
            source=source,
            sleep=sleeps.append,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10),
            currency="EUR",
        )
        self.assertEqual(source.fetch_calls, 1)
        self.assertEqual([row.status for row in report.queries], ["error", "error", "error"])
        self.assertEqual(report.queries[0].error.code, SearchErrorCode.BLOCKED)
        self.assertTrue(report.queries[1].error.message.startswith(NOT_SENT))
        self.assertEqual(sleeps, [])


class NonRetriableFailureTests(unittest.TestCase):
    def _run(self, exc: Exception) -> tuple:
        source = FakeSource({("JFK", "LHR", "2026-09-01", 1): exc})
        sleeps: list[float] = []
        report = _run_search(
            (FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1),),
            top=8,
            source=source,
            sleep=sleeps.append,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10),
            currency="EUR",
        )
        return report.queries[0], source, sleeps

    def test_no_results_is_not_retried(self) -> None:
        outcome, source, sleeps = self._run(NoFlightsFound())
        self.assertEqual(source.fetch_calls, 1)
        self.assertEqual(source.reset_calls, 0)
        self.assertEqual(sleeps, [])
        self.assertEqual(outcome.error.code, SearchErrorCode.NO_RESULTS)

    def test_missing_browser_is_not_retried(self) -> None:
        outcome, source, sleeps = self._run(RuntimeError("Executable doesn't exist"))
        self.assertEqual(source.fetch_calls, 1)
        self.assertEqual(source.reset_calls, 0)
        self.assertEqual(sleeps, [])
        self.assertEqual(outcome.error.code, SearchErrorCode.BROWSER_UNAVAILABLE)

    def test_markup_errors_are_not_retried(self) -> None:
        outcome, source, sleeps = self._run(GoogleFlightsMarkupError("selectors rotted"))
        self.assertEqual(source.fetch_calls, 1)
        self.assertEqual(source.reset_calls, 0)
        self.assertEqual(sleeps, [])
        self.assertEqual(outcome.error.code, SearchErrorCode.MARKUP_DRIFT)

    def test_rejected_queries_do_not_reset_tls(self) -> None:
        outcome, source, sleeps = self._run(GoogleFlightsRejected("unknown airport"))
        self.assertEqual(source.fetch_calls, 1)
        self.assertEqual(source.reset_calls, 0)
        self.assertEqual(sleeps, [])
        self.assertEqual(outcome.error.code, SearchErrorCode.REJECTED)

    def test_http_blocks_are_not_retried(self) -> None:
        outcome, source, sleeps = self._run(GoogleFlightsBlocked("consent wall"))
        self.assertEqual(source.fetch_calls, 1)
        self.assertEqual(source.reset_calls, 1)
        self.assertEqual(sleeps, [])
        self.assertEqual(outcome.error.code, SearchErrorCode.BLOCKED)

    def test_transient_failures_are_still_retried(self) -> None:
        outcome, source, sleeps = self._run(RuntimeError("network"))
        self.assertEqual(source.fetch_calls, MAX_ATTEMPTS)
        self.assertEqual(len(sleeps), MAX_ATTEMPTS - 1)
        self.assertEqual(outcome.error.code, SearchErrorCode.FETCH_FAILED)


class ProgressTests(unittest.TestCase):
    def test_each_query_is_announced_before_it_runs(self) -> None:
        lines: list[str] = []
        queries = (
            FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1),
            FlightQuery("JFK", "CDG", date(2026, 9, 2), max_stops=1),
        )
        source = FakeSource(
            {
                ("JFK", "LHR", "2026-09-01", 1): (card(),),
                ("JFK", "CDG", "2026-09-02", 1): NoFlightsFound(),
            }
        )
        _run_search(
            queries,
            top=8,
            source=source,
            sleep=lambda _: None,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10),
            progress=lines.append,
            currency="EUR",
        )
        self.assertIn("[1/2] JFK -> LHR 2026-09-01", lines)
        self.assertIn("[2/2] JFK -> CDG 2026-09-02", lines)
        self.assertTrue(any("no_results" in line for line in lines))


class FlightsOrchestrationTests(unittest.TestCase):
    def test_retry_reset_backoff_and_continue(self) -> None:
        q_ok = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        q_fail = FlightQuery("JFK", "CDG", date(2026, 9, 2), max_stops=1)
        source = FakeSource(
            {
                ("JFK", "LHR", "2026-09-01", 1): (card(airline="Air One"),),
                ("JFK", "CDG", "2026-09-02", 1): RuntimeError("network"),
            }
        )
        sleeps: list[float] = []
        expected_rng = Random(0)
        inter_query = REQUEST_DELAY_SECONDS + expected_rng.uniform(0, REQUEST_JITTER_SECONDS)
        expected_backoffs = [
            BACKOFF_BASE_SECONDS * (2**attempt) + expected_rng.uniform(0, BACKOFF_JITTER_SECONDS)
            for attempt in range(MAX_ATTEMPTS - 1)
        ]

        report = _run_search(
            (q_ok, q_fail),
            top=8,
            source=source,
            sleep=sleeps.append,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10, 9, 0, 0),
            currency="EUR",
        )

        self.assertEqual(source.reset_calls, MAX_ATTEMPTS)
        self.assertEqual(source.fetch_calls, 1 + MAX_ATTEMPTS)
        self.assertIsInstance(report.queries[0], QuerySuccess)
        self.assertIsInstance(report.queries[1], QueryFailure)
        self.assertEqual(report.queries[1].error.code.value, "fetch_failed")
        self.assertEqual(len(sleeps), len(expected_backoffs) + 1)
        self.assertAlmostEqual(sleeps[0], inter_query)
        for got, want in zip(sleeps[1:], expected_backoffs, strict=True):
            self.assertAlmostEqual(got, want)

    def test_zero_retry_backoff_skips_sleep_on_transient_failure(self) -> None:
        source = FakeSource({("JFK", "LHR", "2026-09-01", 1): RuntimeError("network")})
        sleeps: list[float] = []
        report = _run_search(
            (FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1),),
            top=8,
            source=source,
            sleep=sleeps.append,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10, 9, 0, 0),
            retry_backoff=lambda _attempt, _rng: 0.0,
            currency="EUR",
        )
        self.assertEqual(source.fetch_calls, MAX_ATTEMPTS)
        self.assertEqual(source.reset_calls, MAX_ATTEMPTS)
        self.assertEqual(sleeps, [])
        self.assertIsInstance(report.queries[0], QueryFailure)
        self.assertEqual(report.queries[0].error.code.value, "fetch_failed")

    def test_flight_search_never_makes_a_typical_calendar_lookup(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)

        class Source(FakeSource):
            def fetch_calendar(self, *_args):
                raise AssertionError("an ordinary flight search has no automatic typical")

        report = _run_search(
            (query,),
            top=8,
            source=Source({("JFK", "LHR", "2026-09-01", 1): (card(airline="Iberia"),)}),
            sleep=lambda _seconds: None,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10, 9, 0, 0),
            currency="EUR",
        )
        offer = report.queries[0].offers[0]
        self.assertEqual(offer.airline, "Iberia")
        self.assertIsNone(offer.typical)
        self.assertIsNone(offer.vs_typical)

    def test_many_one_ways_use_one_batch_when_source_offers_it(self) -> None:
        q1 = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        q2 = FlightQuery("JFK", "CDG", date(2026, 9, 2), max_stops=1)

        class BatchSource(FakeSource):
            def __init__(self) -> None:
                super().__init__(
                    {
                        ("JFK", "LHR", "2026-09-01", 1): (card(airline="Iberia"),),
                        ("JFK", "CDG", "2026-09-02", 1): (card(airline="British Airways"),),
                    }
                )
                self.batch_calls = 0

            def fetch(self, query):  # type: ignore[no-untyped-def]
                raise AssertionError("batched one-ways should not call fetch")

            def fetch_many(self, queries):
                self.batch_calls += 1
                return [FakeSource.fetch(self, query) for query in queries]

        source = BatchSource()
        sleeps: list[float] = []
        report = _run_search(
            (q1, q2),
            top=8,
            source=source,
            sleep=sleeps.append,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10, 9, 0, 0),
            currency="EUR",
        )
        self.assertEqual(source.batch_calls, 1)
        self.assertEqual(source.reset_calls, 0)
        self.assertEqual(sleeps, [])
        self.assertIsInstance(report.queries[0], QuerySuccess)
        self.assertIsInstance(report.queries[1], QuerySuccess)
        self.assertEqual(report.queries[0].offers[0].airline, "Iberia")
        self.assertEqual(report.queries[1].offers[0].airline, "British Airways")

    def test_a_deadline_inside_the_batch_is_final_and_resends_nothing(self) -> None:
        q1 = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        q2 = FlightQuery("JFK", "CDG", date(2026, 9, 2), max_stops=1)

        class DeadlineSource(FakeSource):
            def fetch(self, query):  # type: ignore[no-untyped-def]
                raise AssertionError("a spent deadline must not fall back to per-query sends")

            def fetch_many(self, queries):
                raise SearchDeadline()

        source = DeadlineSource({})
        report = _run_search(
            (q1, q2),
            top=8,
            source=source,
            sleep=lambda _seconds: None,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10, 9, 0, 0),
            currency="EUR",
        )
        self.assertEqual(source.fetch_calls, 0)
        self.assertEqual(
            [type(row).__name__ for row in report.queries], ["QueryFailure", "QueryFailure"]
        )
        self.assertEqual([row.error.code.value for row in report.queries], ["deadline"] * 2)

    def test_max_stops_zero_keeps_only_nonstop(self) -> None:
        nonstop = card(stops="Nonstop", price="100 €")
        one_stop = card(stops="1 stop", price="80 €", departure="10:00", arrival="13:00")
        self.assertIsNotNone(_normalize_offer(nonstop, max_stops=0))
        self.assertIsNone(_normalize_offer(one_stop, max_stops=0))
        self.assertIsNotNone(_normalize_offer(one_stop, max_stops=1))

    def test_bag_request_drops_only_offers_that_contradict_parsed_counts(self) -> None:
        missing = card(price="80 €")
        too_few = card(price="70 €", checked_bags=0, carry_on=1)
        enough = card(price="90 €", checked_bags=1, carry_on=1)
        self.assertIsNotNone(_normalize_offer(missing, max_stops=1, bags=1, carry_on=1))
        self.assertIsNone(_normalize_offer(too_few, max_stops=1, bags=1, carry_on=1))
        kept = _normalize_offer(enough, max_stops=1, bags=1, carry_on=1)
        assert kept is not None
        self.assertEqual(kept.checked_bags, 1)
        self.assertEqual(kept.carry_on, 1)

    def test_parsed_bag_counts_clear_the_lcc_guess(self) -> None:
        raw = card(airline="Ryanair", price="50 €", checked_bags=1, carry_on=0)
        offer = _normalize_offer(raw, max_stops=1)
        assert offer is not None
        self.assertEqual(offer.baggage_buffer, 0)
        self.assertFalse(offer.needs_bag_verify)

    def test_requested_bags_without_parsed_counts_do_not_invent_a_fee(self) -> None:
        raw = card(airline="Ryanair", price="50 €")
        offer = _normalize_offer(raw, max_stops=1, bags=1)
        assert offer is not None
        self.assertEqual(offer.baggage_buffer, 0)
        self.assertTrue(offer.needs_bag_verify)
        self.assertNotIn("checked_bags", offer.to_dict(currency="EUR"))

    def test_parse_flight_plan_keeps_bags_unset_by_default(self) -> None:
        plan = parse_flight_plan(["JFK-LHR:2026-09-01"], max_stops=1, bags=1, carry_on=1)
        self.assertEqual(plan[0].bags, 1)
        self.assertEqual(plan[0].carry_on, 1)
        default = parse_flight_plan(["JFK-LHR:2026-09-01"], max_stops=1)
        self.assertIsNone(default[0].bags)
        self.assertIsNone(default[0].carry_on)
        self.assertIsNone(default[0].price_cap)

    def test_named_price_cap_drops_owned_fares_above_the_cap(self) -> None:
        under = card(price="199 €")
        at_cap = card(price="200 €")
        over = card(price="201 €")
        self.assertIsNotNone(_normalize_offer(under, 1, price_cap=200))
        self.assertIsNotNone(_normalize_offer(at_cap, 1, price_cap=200))
        self.assertIsNone(_normalize_offer(over, 1, price_cap=200))
        self.assertIsNotNone(_normalize_offer(over, 1))
        four_hundred = card(price="400 €")
        over_four = card(price="401 €")
        self.assertIsNotNone(_normalize_offer(four_hundred, 1, price_cap=400))
        self.assertIsNone(_normalize_offer(over_four, 1, price_cap=400))

    def test_parse_flight_plan_keeps_price_cap_on_the_query(self) -> None:
        plan = parse_flight_plan(["JFK-LHR:2026-09-01"], max_stops=1, price_cap=200)
        self.assertEqual(plan[0].price_cap, 200)
        unnamed = parse_flight_plan(["JFK-LHR:2026-09-01"], max_stops=1)
        self.assertIsNone(unnamed[0].price_cap)

    def test_out_back_without_trip_is_two_one_ways_not_packaged(self) -> None:
        from datetime import timedelta

        out = (date.today() + timedelta(days=30)).isoformat()
        back = (date.today() + timedelta(days=33)).isoformat()
        default = parse_flight_plan([f"JFK-LHR:{out}:{back}"], max_stops=1)
        self.assertIsInstance(default, tuple)
        self.assertEqual(len(default), 2)
        self.assertEqual(default[0].origin, "JFK")
        self.assertEqual(default[1].origin, "LHR")
        packaged = parse_flight_plan([f"JFK-LHR:{out}:{back}"], trip="rt", max_stops=1)
        self.assertIsInstance(packaged, RoundTrip)

    def test_unlabelled_stops_are_rejected_when_only_direct_flights_are_wanted(self) -> None:
        unknown = card(stops="Unknown", price="90 €", departure="14:00", arrival="15:00")
        self.assertIsNone(_normalize_offer(unknown, max_stops=0))
        self.assertIsNone(_normalize_offer(unknown, max_stops=1))

    def test_eligible_count_is_zero_when_all_offers_fail_normalize(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=0)
        source = FakeSource(
            {
                ("JFK", "LHR", "2026-09-01", 0): (
                    card(stops="Unknown", price="90 €", departure="14:00", arrival="15:00"),
                    card(stops="1 stop", price="80 €", departure="10:00", arrival="13:00"),
                ),
            }
        )
        report = _run_search(
            (query,),
            top=8,
            source=source,
            sleep=lambda _: None,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10),
            currency="EUR",
        )
        outcome = report.queries[0]
        self.assertIsInstance(outcome, QuerySuccess)
        self.assertEqual(outcome.raw_count, 2)
        self.assertEqual(outcome.eligible_count, 0)
        self.assertEqual(outcome.offers, ())
        self.assertIsNone(outcome.stops_compare)
        self.assertNotIn("stops_compare", outcome.to_dict(currency="EUR"))

    def test_rank_dedupe_and_baggage(self) -> None:
        offers = (
            FlightOffer(
                airline="Ryanair",
                departure="07:00",
                arrival="09:00",
                price_text="50 €",
                price=50.0,
                duration="2 h",
                duration_hours=2.0,
                stops="Directo",
                stops_count=0,
                baggage_buffer=70,
                needs_bag_verify=True,
            ),
            FlightOffer(
                airline="Legacy",
                departure="08:00",
                arrival="10:00",
                price_text="100 €",
                price=100.0,
                duration="2 h",
                duration_hours=2.0,
                stops="Directo",
                stops_count=0,
                baggage_buffer=0,
                needs_bag_verify=False,
            ),
            FlightOffer(
                airline="Ryanair",
                departure="07:00",
                arrival="09:00",
                price_text="50 €",
                price=50.0,
                duration="2 h",
                duration_hours=2.0,
                stops="Directo",
                stops_count=0,
                baggage_buffer=70,
                needs_bag_verify=True,
            ),
        )
        ranked = _rank_offers(offers, top=5)
        self.assertEqual(len(ranked), 2)
        self.assertEqual(ranked[0].airline, "Legacy")
        self.assertEqual(ranked[1].airline, "Ryanair")
        by_fare = _rank_offers(offers, top=5, sort="fare")
        self.assertEqual(by_fare[0].airline, "Ryanair")
        self.assertEqual(by_fare[1].airline, "Legacy")

    def test_rank_keeps_itineraries_that_share_clocks_but_not_the_route(self) -> None:
        shared = dict(
            airline="BA",
            departure="08:00",
            arrival="16:00",
            price_text="500 USD",
            price=500.0,
            duration="8 h",
            duration_hours=8.0,
            stops="1 stop",
            stops_count=1,
            baggage_buffer=0,
            needs_bag_verify=False,
        )
        via_london = FlightOffer(**shared, layover_city="London", flight_numbers=("BA178", "BA456"))
        via_paris = FlightOffer(**shared, layover_city="Paris", flight_numbers=("BA180", "BA790"))
        ranked = _rank_offers((via_london, via_paris), top=5, sort="fare")
        self.assertEqual(
            [offer.flight_numbers for offer in ranked],
            [("BA178", "BA456"), ("BA180", "BA790")],
        )

    def test_raw_normalized_pairing(self) -> None:
        raw = card(
            airline="Air",
            departure="08:40",
            arrival="11:30",
            price="129 €",
            duration="2 h 50 min",
            stops="Nonstop",
        )
        offer = _normalize_offer(raw, max_stops=1)
        assert offer is not None
        self.assertEqual(offer.price_text, "129 €")
        self.assertEqual(offer.price, 129.0)
        self.assertEqual(offer.duration, "2 h 50 min")
        self.assertAlmostEqual(offer.duration_hours or 0, 2 + 50 / 60)
        self.assertEqual(offer.stops, "Nonstop")
        self.assertEqual(offer.stops_count, 0)

    def test_dedupe_keeps_flights_that_differ_only_in_stops(self) -> None:
        def offer(stops_count: int, hours: float) -> FlightOffer:
            return FlightOffer(
                airline="Iberia",
                departure="08:00",
                arrival="09:00",
                price_text="100 €",
                price=100.0,
                duration=f"{hours} h",
                duration_hours=hours,
                stops="Nonstop" if stops_count == 0 else "1 stop",
                stops_count=stops_count,
                baggage_buffer=0,
                needs_bag_verify=False,
            )

        ranked = _rank_offers((offer(0, 1.0), offer(1, 2.5)), top=5)
        self.assertEqual(len(ranked), 2)

    def test_parse_route_specs(self) -> None:
        queries = parse_route_specs(["JFK-LHR:2026-09-01,2026-09-02"], max_stops=0)
        self.assertEqual(len(queries), 2)
        self.assertEqual(queries[0].max_stops, 0)

    def test_parse_round_trip_sugar(self) -> None:
        queries = parse_route_specs(["LAX-NRT:2026-10-09:2026-10-12"], max_stops=1)
        legs = [
            (query.origin, query.destination, query.departure_date.isoformat()) for query in queries
        ]
        self.assertEqual(legs, [("LAX", "NRT", "2026-10-09"), ("NRT", "LAX", "2026-10-12")])

    def test_parse_rejects_mixed_rt_and_comma_dates(self) -> None:
        with self.assertRaises(ValueError):
            parse_route_specs(["LAX-NRT:2026-10-09:2026-10-12,2026-10-13"], max_stops=1)

    def test_parse_rejects_return_on_or_before_outbound(self) -> None:
        with self.assertRaises(ValueError):
            parse_route_specs(["LAX-NRT:2026-10-12:2026-10-09"], max_stops=1)

    def test_parse_flight_plan_one_way_keeps_sugar(self) -> None:
        plan = parse_flight_plan(
            ["LAX-NRT:2026-10-09:2026-10-12"],
            trip="one-way",
            max_stops=1,
        )
        self.assertIsInstance(plan, tuple)
        self.assertEqual(len(as_trips(plan)), 2)

    def test_parse_flight_plan_rt(self) -> None:
        plan = parse_flight_plan(
            ["LAX-NRT:2026-10-09:2026-10-12"],
            trip="rt",
            max_stops=1,
            adults=2,
        )
        self.assertIsInstance(plan, RoundTrip)
        assert isinstance(plan, RoundTrip)
        self.assertEqual(plan.origin, "LAX")
        self.assertEqual(plan.destination, "NRT")
        self.assertEqual(plan.adults, 2)
        self.assertEqual(len(as_trips(plan)), 1)
        with self.assertRaises(ValueError):
            parse_flight_plan(["JFK-LHR:2026-09-01"], trip="rt", max_stops=1)
        with self.assertRaises(ValueError):
            parse_flight_plan(
                ["LAX-NRT:2026-10-09:2026-10-12", "CDG-JFK:2026-10-15"],
                trip="rt",
                max_stops=1,
            )
        with self.assertRaises(ValueError):
            parse_flight_plan(["JFK-LHR:2026-09-01,2026-09-02"], trip="rt", max_stops=1)
        alias = parse_flight_plan(
            ["LAX-NRT:2026-10-09:2026-10-12"],
            trip="round-trip",
            max_stops=1,
        )
        self.assertIsInstance(alias, RoundTrip)
        self.assertEqual(normalize_trip_kind("oneway"), "one-way")
        self.assertEqual(normalize_trip_kind("one_way"), "one-way")
        self.assertEqual(normalize_trip_kind("round_trip"), "rt")

    def test_parse_flight_plan_rt_open_jaw_is_packaged_multi(self) -> None:
        plan = parse_flight_plan(
            ["YVR-LHR:2026-10-09", "LGW-YVR:2026-10-13"],
            trip="rt",
            max_stops=1,
            adults=2,
            children=1,
        )
        self.assertIsInstance(plan, MultiCity)
        assert isinstance(plan, MultiCity)
        self.assertEqual(
            [(leg.origin, leg.destination, leg.departure_date) for leg in plan.legs],
            [
                ("YVR", "LHR", date(2026, 10, 9)),
                ("LGW", "YVR", date(2026, 10, 13)),
            ],
        )
        self.assertEqual(plan.adults, 2)
        self.assertEqual(plan.children, 1)
        self.assertEqual(len(as_trips(plan)), 1)
        mirrored = parse_flight_plan(
            ["YVR-LHR:2026-10-09:2026-10-13"],
            trip="rt",
            max_stops=1,
        )
        self.assertIsInstance(mirrored, RoundTrip)
        assert isinstance(mirrored, RoundTrip)
        self.assertEqual(mirrored.destination, "LHR")
        self.assertEqual(mirrored.legs[1].origin, "LHR")

    def test_nearby_expands_one_way_and_skips_named_open_jaw(self) -> None:
        queries = parse_route_specs(["BOS-LHR:2026-09-18"], max_stops=1)
        off = expand_nearby_trips(queries, nearby=False)
        self.assertEqual([(item.origin, item.destination) for item in off], [("BOS", "LHR")])
        expanded = expand_nearby_trips(queries, nearby=True)
        pairs = [(item.origin, item.destination) for item in expanded]
        self.assertEqual(pairs[0], ("BOS", "LHR"))
        dests = {dest for _origin, dest in pairs}
        self.assertTrue({"LHR", "LGW", "STN", "LTN", "LCY"} <= dests)
        self.assertTrue(all(origin == "BOS" for origin, _dest in pairs))
        self.assertNotIn("BQH", dests)
        self.assertTrue(all(item.nearby_label for item in expanded))
        self.assertIn("nearby London LGW", [item.nearby_label for item in expanded])
        notes = nearby_notes(expanded)
        self.assertEqual(len(notes), 1)
        self.assertIn("London", notes[0])
        self.assertIn("LHR", notes[0])
        self.assertIn("LGW", notes[0])

        tokyo = expand_nearby_trips(
            parse_route_specs(["LAX-NRT:2026-11-03"], max_stops=1),
            nearby=True,
        )
        tokyo_dests = {item.destination for item in tokyo}
        self.assertEqual(tokyo[0].destination, "NRT")
        self.assertEqual(tokyo_dests, {"NRT", "HND"})
        dropped = drop_excluded_airport_trips(tokyo, ("HND",))
        self.assertEqual({item.destination for item in dropped}, {"NRT"})
        self.assertNotIn("HND", [item.destination for item in dropped])
        notes_ex = nearby_notes(tokyo, exclude_airports=("HND",))
        self.assertTrue(all("HND" not in note for note in notes_ex))

        mad = expand_nearby_trips(
            parse_route_specs(["MAD-BCN:2026-09-01"], max_stops=1),
            nearby=True,
        )
        self.assertEqual([(item.origin, item.destination) for item in mad], [("MAD", "BCN")])
        self.assertIsNone(mad[0].nearby_label)

        packaged = parse_flight_plan(
            ["BOS-LHR:2026-10-09:2026-10-12"],
            trip="rt",
            max_stops=1,
        )
        rt_alts = expand_nearby_trips((packaged,), nearby=True)
        self.assertGreater(len(rt_alts), 1)
        self.assertIsInstance(rt_alts[0], RoundTrip)
        self.assertEqual(
            (rt_alts[0].origin, rt_alts[0].destination),
            ("BOS", "LHR"),
        )
        self.assertTrue({"LHR", "LGW"} <= {item.destination for item in rt_alts})
        self.assertTrue(all(item.origin == "BOS" for item in rt_alts))

        open_jaw = parse_flight_plan(
            ["YVR-LHR:2026-10-09", "LGW-YVR:2026-10-13"],
            trip="rt",
            max_stops=1,
        )
        kept = expand_nearby_trips((open_jaw,), nearby=True)
        self.assertEqual(len(kept), 1)
        self.assertIsInstance(kept[0], MultiCity)
        self.assertEqual(
            [(leg.origin, leg.destination) for leg in kept[0].legs],
            [("YVR", "LHR"), ("LGW", "YVR")],
        )
        excluded_jaw = drop_excluded_airport_trips(kept, ("LGW",))
        self.assertEqual(excluded_jaw, ())

    def test_named_exclude_airports_empties_without_inventing_a_substitute(self) -> None:
        query = FlightQuery("BOS", "HND", date(2026, 10, 9), max_stops=1)
        with patch("viajante.flights.GoogleFlightsHttpSource") as ctor:
            report = search_flights((query,), top=1, fetch="sweep", exclude_airports=("HND",))
        ctor.assert_not_called()
        self.assertEqual(len(report.queries), 1)
        result = report.queries[0]
        self.assertIsInstance(result, QuerySuccess)
        self.assertEqual(result.query.destination, "HND")
        self.assertEqual(result.offers, ())
        self.assertEqual(result.raw_count, 0)
        unnamed = FlightQuery("BOS", "HND", date(2026, 10, 9), max_stops=1)
        source = FakeSource({("BOS", "HND", "2026-10-09", 1): (card(airline="ANA"),)})
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            kept = search_flights((unnamed,), top=1, fetch="sweep")
        self.assertEqual(kept.queries[0].offers[0].airline, "ANA")
        self.assertEqual(source.fetch_calls, 1)

    def test_nearby_exclude_keeps_owned_same_city_and_drops_hnd(self) -> None:
        nrt = FlightQuery("BOS", "NRT", date(2026, 10, 9), max_stops=1)
        hnd = FlightQuery(
            "BOS", "HND", date(2026, 10, 9), max_stops=1, nearby_label="nearby Tokyo HND"
        )
        nrt_l = FlightQuery(
            "BOS", "NRT", date(2026, 10, 9), max_stops=1, nearby_label="nearby Tokyo NRT"
        )
        source = FakeSource({("BOS", "NRT", "2026-10-09", 1): (card(airline="JAL"),)})
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            report = search_flights((nrt_l, hnd), top=1, fetch="sweep", exclude_airports=("HND",))
        self.assertEqual(len(report.queries), 1)
        self.assertEqual(report.queries[0].query.destination, "NRT")
        self.assertEqual(report.queries[0].offers[0].airline, "JAL")
        self.assertEqual(source.fetch_calls, 1)
        seed_only = drop_excluded_airport_trips((nrt,), ("HND",))
        self.assertEqual(seed_only, (nrt,))

    def test_named_include_airports_keeps_dest_in_list(self) -> None:
        query = FlightQuery("BOS", "NRT", date(2026, 10, 9), max_stops=1)
        source = FakeSource({("BOS", "NRT", "2026-10-09", 1): (card(airline="JAL"),)})
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            report = search_flights((query,), top=1, fetch="sweep", include_airports=("NRT", "HND"))
        self.assertEqual(report.queries[0].query.destination, "NRT")
        self.assertEqual(report.queries[0].offers[0].airline, "JAL")
        self.assertEqual(source.fetch_calls, 1)

    def test_named_include_airports_empties_when_dest_not_in_list(self) -> None:
        query = FlightQuery("BOS", "KIX", date(2026, 10, 9), max_stops=1)
        with patch("viajante.flights.GoogleFlightsHttpSource") as ctor:
            report = search_flights((query,), top=1, fetch="sweep", include_airports=("NRT", "HND"))
        ctor.assert_not_called()
        self.assertEqual(len(report.queries), 1)
        result = report.queries[0]
        self.assertIsInstance(result, QuerySuccess)
        self.assertEqual(result.query.destination, "KIX")
        self.assertEqual(result.offers, ())
        unnamed = FlightQuery("BOS", "KIX", date(2026, 10, 9), max_stops=1)
        source = FakeSource({("BOS", "KIX", "2026-10-09", 1): (card(airline="JAL"),)})
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            kept = search_flights((unnamed,), top=1, fetch="sweep")
        self.assertEqual(kept.queries[0].offers[0].airline, "JAL")
        self.assertEqual(source.fetch_calls, 1)

    def test_nearby_include_keeps_owned_same_city_already_in_list(self) -> None:
        nrt = FlightQuery(
            "BOS", "NRT", date(2026, 10, 9), max_stops=1, nearby_label="nearby Tokyo NRT"
        )
        hnd = FlightQuery(
            "BOS", "HND", date(2026, 10, 9), max_stops=1, nearby_label="nearby Tokyo HND"
        )
        source = FakeSource({("BOS", "HND", "2026-10-09", 1): (card(airline="ANA"),)})
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            report = search_flights((nrt, hnd), top=1, fetch="sweep", include_airports=("HND",))
        self.assertEqual(len(report.queries), 1)
        self.assertEqual(report.queries[0].query.destination, "HND")
        self.assertEqual(report.queries[0].offers[0].airline, "ANA")
        self.assertEqual(source.fetch_calls, 1)
        seed_only = keep_included_dest_trips(
            (FlightQuery("BOS", "NRT", date(2026, 10, 9), max_stops=1),),
            ("HND",),
        )
        self.assertEqual(seed_only, ())

    def test_include_then_exclude_drops_overlap(self) -> None:
        query = FlightQuery("BOS", "HND", date(2026, 10, 9), max_stops=1)
        with patch("viajante.flights.GoogleFlightsHttpSource") as ctor:
            report = search_flights(
                (query,),
                top=1,
                fetch="sweep",
                include_airports=("NRT", "HND"),
                exclude_airports=("HND",),
            )
        ctor.assert_not_called()
        self.assertEqual(report.queries[0].offers, ())
        self.assertEqual(report.queries[0].query.destination, "HND")

    def test_include_is_dests_only_origin_in_list_does_not_keep(self) -> None:
        query = FlightQuery("BOS", "NRT", date(2026, 10, 9), max_stops=1)
        with patch("viajante.flights.GoogleFlightsHttpSource") as ctor:
            report = search_flights((query,), top=1, fetch="sweep", include_airports=("BOS",))
        ctor.assert_not_called()
        self.assertEqual(report.queries[0].offers, ())
        self.assertEqual(report.queries[0].query.destination, "NRT")
        self.assertEqual(report.queries[0].query.origin, "BOS")

    def test_parse_flight_plan_occupancy(self) -> None:
        plan = parse_flight_plan(
            ["LAX-NRT:2026-10-09:2026-10-12"],
            trip="rt",
            max_stops=1,
            adults=2,
            children=1,
            infants_in_seat=1,
            infants_on_lap=1,
        )
        self.assertIsInstance(plan, RoundTrip)
        assert isinstance(plan, RoundTrip)
        self.assertEqual(plan.adults, 2)
        self.assertEqual(plan.children, 1)
        self.assertEqual(plan.infants_in_seat, 1)
        self.assertEqual(plan.infants_on_lap, 1)

    def test_parse_flight_plan_multi(self) -> None:
        plan = parse_flight_plan(
            ["JFK-LHR:2026-09-01", "LHR-CDG:2026-09-04"],
            trip="multi",
            max_stops=0,
        )
        self.assertIsInstance(plan, MultiCity)
        assert isinstance(plan, MultiCity)
        self.assertEqual(len(plan.legs), 2)
        self.assertEqual(plan.legs[1].origin, "LHR")
        self.assertEqual(len(as_trips(plan)), 1)
        with self.assertRaises(ValueError):
            parse_flight_plan(["JFK-LHR:2026-09-01"], trip="multi", max_stops=1)
        with self.assertRaises(ValueError):
            parse_flight_plan(
                ["LAX-NRT:2026-10-09:2026-10-12", "OPO-LIS:2026-10-15"],
                trip="multi",
                max_stops=1,
            )
        with self.assertRaises(ValueError):
            parse_flight_plan(
                ["JFK-LHR:2026-09-01,2026-09-02", "LHR-CDG:2026-09-04"],
                trip="multi",
                max_stops=1,
            )

    def test_round_trip_search_fetches_once(self) -> None:
        trip = RoundTrip("LAX", "NRT", date(2026, 10, 9), date(2026, 10, 12), max_stops=1)
        source = FakeSource(
            {("LAX", "NRT", "2026-10-09", 1): (card(airline="TAP", price="120 €"),)}
        )
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            report = search_flights((trip,), top=3, fetch="sweep")
        self.assertEqual(source.fetch_calls, 1)
        self.assertEqual(len(report.queries), 1)
        query = report.queries[0].query
        self.assertEqual(query.origin, "LAX")
        self.assertEqual(query.destination, "NRT")
        self.assertEqual(query.to_dict()["trip"], "rt")
        self.assertEqual(query.to_dict()["return_date"], "2026-10-12")
        assert isinstance(report.queries[0], QuerySuccess)
        self.assertEqual(report.queries[0].offers[0].price, 120.0)

    def test_round_trip_filters_check_return_journey_and_its_layovers(self) -> None:
        trip = RoundTrip("JFK", "LHR", date(2027, 4, 1), date(2027, 4, 7), max_stops=1)
        outbound = RawJourneyLeg("08:00", "16:00", "8 h", "Nonstop")

        def return_leg(departure: str, inbound: str, onward: str) -> RawJourneyLeg:
            return RawJourneyLeg(
                departure,
                "21:00",
                "8 h",
                "1 stop",
                segments=(
                    RawSegment(origin="LHR", destination="BOS", arrival=inbound),
                    RawSegment(origin="BOS", destination="JFK", departure=onward),
                ),
                layovers=(RawLayover(city="BOS", hours=2),),
            )

        cards = (
            card(price="100 €", legs=(outbound, return_leg("08:00", "12:00", "14:00"))),
            card(price="110 €", legs=(outbound, return_leg("06:00", "12:00", "14:00"))),
            card(price="120 €", legs=(outbound, return_leg("08:00", "23:00", "01:00"))),
        )
        source = FakeSource({("JFK", "LHR", "2027-04-01", 1): cards})
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            report = search_flights(
                (trip,),
                fetch="sweep",
                currency="USD",
                depart_after=7 * 60,
                no_overnight=("any",),
            )
        result = report.queries[0]
        assert isinstance(result, QuerySuccess)
        self.assertEqual([offer.price for offer in result.offers], [100.0])
        self.assertEqual((result.raw_count, result.eligible_count), (3, 1))

    def test_package_duration_cap_is_per_journey(self) -> None:
        trip = RoundTrip("JFK", "LHR", date(2027, 6, 1), date(2027, 6, 8), max_stops=0)
        legs = (
            RawJourneyLeg("08:00", "14:00", "6 h", "Nonstop"),
            RawJourneyLeg("09:00", "15:00", "6 h", "Nonstop"),
        )
        long_return = (
            RawJourneyLeg("08:00", "14:00", "6 h", "Nonstop"),
            RawJourneyLeg("09:00", "21:00", "12 h", "Nonstop"),
        )
        source = FakeSource(
            {
                ("JFK", "LHR", "2027-06-01", 0): (
                    card(price="400 €", duration="6 h", stops="Nonstop", legs=legs),
                    card(price="500 €", duration="6 h", stops="Nonstop", legs=long_return),
                )
            }
        )
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            report = search_flights((trip,), fetch="sweep", currency="USD", max_duration_hours=8)
        result = report.queries[0]
        assert isinstance(result, QuerySuccess)
        self.assertEqual([offer.price for offer in result.offers], [400.0])

    def test_empty_success_carries_the_envelope_empty_reason(self) -> None:
        day = date(2027, 6, 1)
        query = FlightQuery("JFK", "LHR", day)
        key = ("JFK", "LHR", day.isoformat(), 1)
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=FakeSource({key: ()})):
            empty = search_flights((query,), fetch="sweep")
        self.assertEqual(empty.queries[0].empty_reason, "provider_empty")
        with patch(
            "viajante.flights.GoogleFlightsHttpSource", return_value=FakeSource({key: (card(),)})
        ):
            removed = search_flights((query,), fetch="sweep", via=["CDG"])
            kept = search_flights((query,), fetch="sweep")
        self.assertEqual(removed.queries[0].offers, ())
        self.assertGreater(removed.queries[0].raw_count, 0)
        self.assertEqual(removed.queries[0].empty_reason, "filtered_out")
        self.assertTrue(kept.queries[0].offers)
        self.assertIsNone(kept.queries[0].empty_reason)

    def test_search_refuses_origins_that_do_not_share_a_currency(self) -> None:
        day = date(2027, 6, 1)
        mixed = (
            FlightQuery("JFK", "LHR", day),
            FlightQuery("LHR", "CDG", day),
        )
        same = (
            FlightQuery("JFK", "LHR", day),
            FlightQuery("LAX", "NRT", day),
        )
        source = FakeSource(
            {
                ("JFK", "LHR", day.isoformat(), 1): (card(),),
                ("LHR", "CDG", day.isoformat(), 1): (card(),),
                ("LAX", "NRT", day.isoformat(), 1): (card(),),
            }
        )
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source) as ctor:
            with self.assertRaises(ValueError) as caught:
                search_flights(mixed, fetch="sweep")
        message = str(caught.exception)
        self.assertIn("JFK USD", message)
        self.assertIn("LHR GBP", message)
        self.assertIn("--currency", message)
        ctor.assert_not_called()
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source) as ctor:
            search_flights(same, fetch="sweep")
        self.assertEqual(ctor.call_args.kwargs["currency"], "USD")
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source) as ctor:
            search_flights(mixed, fetch="sweep", currency="USD")
        self.assertEqual(ctor.call_args.kwargs["currency"], "USD")

    def test_search_rejects_a_same_metro_airport_pair(self) -> None:
        day = date(2027, 6, 1)
        metro = FlightQuery("LHR", "LGW", day)
        with patch("viajante.flights.GoogleFlightsHttpSource") as ctor:
            with self.assertRaises(ValueError) as caught:
                search_flights((metro,), fetch="sweep")
        self.assertIn("origin LHR", str(caught.exception))
        self.assertIn("destination LGW", str(caught.exception))
        self.assertIn("same metro LON", str(caught.exception))
        ctor.assert_not_called()
        round_trip = RoundTrip("JFK", "EWR", day, date(2027, 6, 8))
        with patch("viajante.flights.GoogleFlightsHttpSource") as ctor:
            with self.assertRaises(ValueError) as caught:
                search_flights((round_trip,), fetch="sweep")
        self.assertIn("same metro NYC", str(caught.exception))
        ctor.assert_not_called()

    def test_search_stamps_google_flights_urls(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        source = FakeSource(
            {("JFK", "LHR", "2026-09-01", 1): (card(airline="Iberia", booking_token="tok"),)}
        )
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            report = search_flights((query,), top=1, fetch="sweep")
        result = report.queries[0]
        assert isinstance(result, QuerySuccess)
        expected_query = google_flights_url(query, currency="EUR")
        expected_offer = expected_query
        self.assertEqual(result.google_flights_url, expected_query)
        self.assertEqual(result.offers[0].google_flights_url, expected_offer)
        self.assertEqual(result.offers[0].booking_token, "tok")
        evidence = result.offers[0].evidence
        self.assertIsNotNone(evidence)
        assert evidence is not None
        self.assertEqual(evidence.query, query.to_dict())
        self.assertEqual(evidence.currency, "EUR")
        self.assertEqual(evidence.fetch_backend, "sweep")
        self.assertEqual(evidence.query_url, expected_query)
        self.assertEqual(evidence.offer_url, expected_offer)
        self.assertEqual(evidence.url_kind, "query")
        self.assertTrue(evidence.evidence_id.startswith("gf_"))
        payload = report.to_dict()
        self.assertEqual(payload["queries"][0]["query"]["google_flights_url"], expected_query)
        self.assertEqual(payload["queries"][0]["offers"][0]["google_flights_url"], expected_offer)
        self.assertEqual(payload["coverage"]["attempted"], 1)
        self.assertTrue(payload["coverage"]["complete"])
        self.assertEqual(payload["coverage"]["strategy"], "finite")
        self.assertIn("outside", payload["coverage"]["unsearched"])

    def test_offer_completeness_does_not_invent_segments(self) -> None:
        aggregate = _normalize_offer(card(), 1)
        self.assertIsNotNone(aggregate)
        assert aggregate is not None
        self.assertEqual(aggregate.completeness.segment_airports, "unknown")
        self.assertEqual(aggregate.completeness.segment_operators, "unknown")
        self.assertEqual(aggregate.completeness.segment_clocks, "unknown")

        detailed = _normalize_offer(
            card(
                legs=(
                    RawJourneyLeg(
                        departure="08:00",
                        arrival="12:00",
                        segments=(
                            RawSegment(
                                origin="JFK",
                                destination="LHR",
                                departure="08:00",
                                arrival="12:00",
                                airline="BA",
                                flight_number="BA178",
                            ),
                        ),
                    ),
                ),
                checked_bags=1,
            ),
            1,
        )
        self.assertIsNotNone(detailed)
        assert detailed is not None
        self.assertEqual(detailed.completeness.segment_airports, "known")
        self.assertEqual(detailed.completeness.segment_operators, "known")
        self.assertEqual(detailed.completeness.flight_numbers, "known")
        self.assertEqual(detailed.completeness.segment_clocks, "known")
        self.assertEqual(detailed.completeness.baggage, "known")

    def test_a_layover_without_a_city_is_not_known(self) -> None:
        unnamed = _normalize_offer(
            card(
                stops="1 stop",
                layover_hours=2.0,
                price="80 €",
                legs=(
                    RawJourneyLeg(
                        departure="08:00",
                        arrival="16:00",
                        duration="8 h",
                        stops="1 stop",
                        layovers=(RawLayover(city=None, hours=2.0),),
                    ),
                ),
            ),
            1,
        )
        named = _normalize_offer(
            card(
                stops="1 stop",
                layover_city="LIS",
                layover_hours=2.0,
                price="80 €",
                legs=(
                    RawJourneyLeg(
                        departure="08:00",
                        arrival="16:00",
                        duration="8 h",
                        stops="1 stop",
                        layovers=(RawLayover(city="LIS", hours=2.0),),
                    ),
                ),
            ),
            1,
        )
        assert unnamed is not None and named is not None
        self.assertEqual(unnamed.completeness.layovers, "unknown")
        self.assertEqual(named.completeness.layovers, "known")
        self.assertEqual(_normalize_offer(card(stops="Nonstop"), 1).completeness.layovers, "known")

    def test_search_closes_source(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        source = FakeSource({("JFK", "LHR", "2026-09-01", 1): (card(airline="Air One"),)})
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            search_flights((query,), top=1)
        self.assertTrue(source.closed)

    def test_sweep_skips_the_browser_inter_query_delay(self) -> None:
        queries = (
            FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1),
            FlightQuery("LAX", "NRT", date(2026, 10, 9), max_stops=1),
        )
        source = FakeSource(
            {
                ("JFK", "LHR", "2026-09-01", 1): (card(),),
                ("LAX", "NRT", "2026-10-09", 1): (card(airline="Ryanair"),),
            }
        )
        sleeps: list[float] = []
        _run_search(
            queries,
            top=8,
            source=source,
            sleep=sleeps.append,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10),
            inter_query_delay=sweep_inter_query_delay_seconds,
            currency="EUR",
        )
        self.assertEqual(sleeps, [0.0])

    def test_search_sweep_does_not_construct_chromium(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        source = FakeSource({("JFK", "LHR", "2026-09-01", 1): (card(airline="Iberia"),)})
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            with patch("viajante.flights.GoogleFlightsSource") as detail:
                report = search_flights((query,), top=1, fetch="sweep")
        detail.assert_not_called()
        self.assertEqual(report.fetch_backend, "sweep")
        self.assertIsInstance(report.fetch_ms, int)
        self.assertGreaterEqual(report.fetch_ms or 0, 0)
        self.assertTrue(source.closed)

    def test_detail_passes_requested_proxy_to_browser_source(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2099, 9, 1), max_stops=1)
        source = FakeSource({("JFK", "LHR", "2099-09-01", 1): (card(),)})
        with patch("viajante.flights.GoogleFlightsSource", return_value=source) as detail:
            search_flights((query,), top=1, fetch="detail", proxy="http://proxy.example:8080")
        self.assertEqual(detail.call_args.kwargs["proxy"], "http://proxy.example:8080")

    def test_auto_uses_sweep_for_three_queries(self) -> None:
        queries = (
            FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1),
            FlightQuery("LAX", "NRT", date(2026, 10, 9), max_stops=1),
            FlightQuery("NRT", "LAX", date(2026, 10, 12), max_stops=1),
        )
        source = FakeSource(
            {
                ("JFK", "LHR", "2026-09-01", 1): (card(),),
                ("LAX", "NRT", "2026-10-09", 1): (card(),),
                ("NRT", "LAX", "2026-10-12", 1): (card(),),
            }
        )
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            with patch("viajante.flights.GoogleFlightsSource") as detail:
                report = search_flights(queries, top=1, currency="USD")
        detail.assert_not_called()
        self.assertEqual(report.fetch_backend, "sweep")

    def test_sweep_fallback_without_chromium_keeps_the_sweep_error(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        sweep = FakeSource(
            {
                ("JFK", "LHR", "2026-09-01", 1): GoogleFlightsBlocked(
                    "short unknown shell (89 chars)"
                )
            }
        )
        lines: list[str] = []
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=sweep):
            with patch("viajante.flights.GoogleFlightsSource") as detail:
                report = search_flights((query,), top=1, fetch="sweep", progress=lines.append)
        detail.assert_not_called()
        self.assertEqual(report.fetch_backend, "sweep")
        self.assertIsInstance(report.queries[0], QueryFailure)
        self.assertEqual(report.queries[0].error.code, SearchErrorCode.BLOCKED)
        self.assertIn("short unknown shell", report.queries[0].error.message)
        self.assertFalse(any("falling back to detail" in line for line in lines))

    def test_rejected_sweep_query_does_not_open_chromium(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        sweep = FakeSource(
            {("JFK", "LHR", "2026-09-01", 1): GoogleFlightsRejected("unknown airport")}
        )
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=sweep):
            with patch("viajante.flights.GoogleFlightsSource") as detail:
                report = search_flights((query,), top=1, fetch="sweep")
        detail.assert_not_called()
        self.assertEqual(report.fetch_backend, "sweep")
        self.assertIsInstance(report.queries[0], QueryFailure)
        self.assertEqual(report.queries[0].error.code, SearchErrorCode.REJECTED)

    def test_markup_miss_after_sweep_does_not_open_chromium(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        sweep = FakeSource(
            {("JFK", "LHR", "2026-09-01", 1): GoogleFlightsMarkupError("no results grid")}
        )
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=sweep):
            with patch("viajante.flights.GoogleFlightsSource") as detail:
                report = search_flights((query,), top=1, fetch="sweep")
        detail.assert_not_called()
        self.assertEqual(report.fetch_backend, "sweep")
        self.assertEqual(report.queries[0].error.code, SearchErrorCode.MARKUP_DRIFT)

    def test_twelve_and_twenty_four_hour_clocks_dedupe(self) -> None:
        ampm = _normalize_offer(
            card(
                airline="Iberia",
                departure="1:40 PM",
                arrival="9:00 AM",
                price="74 €",
                duration="20 hr 20 min",
                stops="1 stop",
            ),
            max_stops=1,
        )
        hhmm = _normalize_offer(
            card(
                airline="Iberia",
                departure="13:40",
                arrival="09:00",
                price="74 €",
                duration="20 hr 20 min",
                stops="1 stop",
            ),
            max_stops=1,
        )
        assert ampm is not None and hhmm is not None
        ranked = _rank_offers((ampm, hhmm), top=5)
        self.assertEqual(len(ranked), 1)
        self.assertEqual(ranked[0].departure, "13:40")
        self.assertEqual(ranked[0].arrival, "09:00")

    def test_max_layover_drops_overnight_connections(self) -> None:
        overnight = card(
            airline="Tap Air Portugal",
            departure="13:40",
            arrival="09:00",
            price="74 €",
            duration="20 hr 20 min",
            stops="1 stop",
            layover_city="Lisbon",
            layover_hours=18.0,
        )
        self.assertIsNone(_normalize_offer(overnight, max_stops=1, max_layover_hours=10))
        short = card(airline="Air Europa", departure="10:35", arrival="10:50", price="58 €")
        self.assertIsNotNone(_normalize_offer(short, max_stops=1, max_layover_hours=10))


class ShopOffersSinglePassTests(unittest.TestCase):
    def test_named_bounds_require_known_duration_and_connections(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2099, 1, 1), max_stops=2)
        partial = RawJourneyLeg(
            departure="08:00",
            arrival="17:00",
            duration="9 h",
            stops="2 stops",
            layovers=(RawLayover("ORD", 2.0), RawLayover("DEN", None)),
        )
        cards = (
            card(price="10 €", duration=""),
            card(price="20 €", stops="1 stop", layover_hours=None, duration="4 h"),
            card(price="25 €", stops="1 stop", layover_hours=float("nan"), duration="4 h"),
            card(price="30 €", stops="2 stops", layover_hours=2.0, duration="9 h", legs=(partial,)),
            card(price="40 €", stops="1 stop", layover_hours=2.0, duration="4 h"),
        )
        source = FakeSource({("JFK", "LHR", "2099-01-01", 2): cards})
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            report = search_flights(
                (query,),
                currency="EUR",
                max_duration_hours=10,
                min_layover_hours=1,
                max_layover_hours=3,
            )
        self.assertEqual([offer.price for offer in report.queries[0].offers], [40.0])

    def test_one_parse_gives_the_enforced_and_relaxed_walks(self) -> None:
        cards = (
            card(price="100 €", departure="07:00", arrival="08:00", duration="1 h"),
            card(
                price="90 €",
                stops="1 stop",
                layover_city="Paris",
                layover_hours=2.0,
                departure="09:00",
                arrival="15:00",
                duration="6 h",
            ),
            card(
                price="80 €", stops="2 stops", departure="10:00", arrival="20:00", duration="10 h"
            ),
            card(price="70 €", departure="22:00", arrival="23:00", duration="1 h"),
            card(price="not priced", departure="08:00", arrival="09:00", duration="1 h"),
        )
        trip = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        filters = parse_offer_filters(depart_window=(6 * 60, 12 * 60), max_duration_hours=5.0)
        pool, eligible = _shop_offers(cards, trip, filters, baggage_buffer=0)
        self.assertEqual([offer.price for offer in eligible], [100.0])
        self.assertEqual([offer.price for offer in pool], [100.0, 90.0, 80.0, 70.0])


class FetchModeTests(unittest.TestCase):
    def test_auto_and_sweep_are_the_public_sweep(self) -> None:
        self.assertEqual(resolve_fetch_mode("auto"), "sweep")
        self.assertEqual(resolve_fetch_mode("sweep"), "sweep")

    def test_detail_is_explicit_only(self) -> None:
        self.assertEqual(resolve_fetch_mode("detail"), "detail")
        self.assertEqual(resolve_fetch_mode("browser"), "browser")
        with self.assertRaises(ValueError):
            resolve_fetch_mode("bogus")  # type: ignore[arg-type]


class CarrierShoppingOverlayTests(unittest.TestCase):
    def test_search_stamps_airline_filters_on_the_fetched_trip(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        source = FakeSource({("JFK", "LHR", "2026-09-01", 1): (card(airline="Iberia"),)})
        seen: list[object] = []
        original = source.fetch

        def fetch(trip):
            seen.append(trip)
            return original(trip)

        source.fetch = fetch  # type: ignore[method-assign]
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            search_flights((query,), top=1, fetch="sweep", airlines=("BA", "KL"))
        self.assertEqual(seen[0].airlines, ("BA", "KL"))  # type: ignore[attr-defined]

    def test_auto_uses_sweep_when_carrier_filters_are_set(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        source = FakeSource({("JFK", "LHR", "2026-09-01", 1): (card(),)})
        with patch("viajante.flights.GoogleFlightsHttpSource", return_value=source):
            with patch("viajante.flights.GoogleFlightsSource") as detail:
                report = search_flights((query,), top=1, airlines=("BA",))
        detail.assert_not_called()
        self.assertEqual(report.fetch_backend, "sweep")


class GetFlightsTests(unittest.TestCase):
    def test_route_spec_matches_parse_flight_plan(self) -> None:
        spec = "JFK-LHR:2026-10-01"
        parsed = parse_flight_plan((spec,), max_stops=1)
        fake = SearchReport(
            searched_at=datetime(2026, 8, 10),
            currency="USD",
            queries=(),
        )
        with patch("viajante.flights.search_flights", return_value=fake) as search:
            report = get_flights(spec, fetch="sweep", top=1)
        self.assertIs(report, fake)
        self.assertEqual(search.call_args.args[0], parsed)
        self.assertEqual(search.call_args.kwargs["fetch"], "sweep")
        self.assertEqual(search.call_args.kwargs["top"], 1)

    def test_sequence_of_route_specs(self) -> None:
        specs = ("JFK-LHR:2026-10-01", "JFK-CDG:2026-10-02")
        parsed = parse_flight_plan(specs, max_stops=1)
        fake = SearchReport(
            searched_at=datetime(2026, 8, 10),
            currency="USD",
            queries=(),
        )
        with patch("viajante.flights.search_flights", return_value=fake) as search:
            get_flights(list(specs), fetch="sweep")
        self.assertEqual(search.call_args.args[0], parsed)

    def test_prose_is_rejected(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            get_flights("Flights JFK-LHR on 2026-10-01")
        self.assertIn("route spec", str(ctx.exception))

    def test_proxy_is_forwarded(self) -> None:
        fake = SearchReport(
            searched_at=datetime(2026, 8, 10),
            currency="USD",
            queries=(),
        )
        with patch("viajante.flights.search_flights", return_value=fake) as search:
            get_flights("JFK-LHR:2026-10-01", proxy="http://127.0.0.1:8080")
        self.assertEqual(search.call_args.kwargs["proxy"], "http://127.0.0.1:8080")

    def test_named_kwargs_overlay_route_spec(self) -> None:
        fake = SearchReport(
            searched_at=datetime(2026, 8, 10),
            currency="USD",
            queries=(),
        )
        with patch("viajante.flights.search_flights", return_value=fake) as search:
            get_flights(
                "JFK-LHR:2026-10-15",
                adults=2,
                children=1,
                bags=1,
                cabin="business",
                max_stops=0,
                price_cap=500,
                fetch="sweep",
            )
        trip = search.call_args.args[0][0]
        self.assertEqual(trip.adults, 2)
        self.assertEqual(trip.children, 1)
        self.assertEqual(trip.bags, 1)
        self.assertEqual(trip.cabin, "business")
        self.assertEqual(trip.max_stops, 0)
        self.assertEqual(trip.price_cap, 500)

    def test_named_kwargs_overlay_built_trip(self) -> None:
        fake = SearchReport(
            searched_at=datetime(2026, 8, 10),
            currency="USD",
            queries=(),
        )
        query = FlightQuery("JFK", "LHR", date(2026, 10, 15), adults=1, cabin="economy")
        with patch("viajante.flights.search_flights", return_value=fake) as search:
            get_flights(query, bags=1, adults=2, fetch="sweep")
        trip = search.call_args.args[0][0]
        self.assertEqual(trip.adults, 2)
        self.assertEqual(trip.bags, 1)
        self.assertEqual(trip.cabin, "economy")

    def test_unset_kwargs_leave_built_trip(self) -> None:
        fake = SearchReport(
            searched_at=datetime(2026, 8, 10),
            currency="USD",
            queries=(),
        )
        query = FlightQuery("JFK", "LHR", date(2026, 10, 15), adults=3, cabin="first")
        with patch("viajante.flights.search_flights", return_value=fake) as search:
            get_flights(query, fetch="sweep")
        trip = search.call_args.args[0][0]
        self.assertEqual(trip.adults, 3)
        self.assertEqual(trip.cabin, "first")


class OfferFilterTests(unittest.TestCase):
    def test_include_airlines_keeps_matching_codes(self) -> None:
        iberia = card(airline="Iberia", airline_codes=("IB",), price="100 €")
        ryanair = card(airline="Ryanair", airline_codes=("FR",), price="40 €", departure="09:00")
        self.assertIsNotNone(_normalize_offer(iberia, 1, airlines=("IB", "I2")))
        self.assertIsNone(_normalize_offer(ryanair, 1, airlines=("IB", "I2")))

    def test_exclude_airlines_drops_matching_names(self) -> None:
        air_europa = card(airline="Air Europa", airline_codes=("UX",), price="90 €")
        iberia = card(airline="Iberia", airline_codes=("IB",), price="100 €")
        self.assertIsNone(_normalize_offer(air_europa, 1, exclude_airlines=("UX",)))
        self.assertIsNotNone(_normalize_offer(iberia, 1, exclude_airlines=("UX",)))

    def test_exclude_airlines_drops_a_card_without_carrier_evidence(self) -> None:
        silent = card(airline="", airline_codes=(), price="90 €")
        self.assertIsNone(_normalize_offer(silent, 1, exclude_airlines=("UX",)))
        self.assertIsNotNone(_normalize_offer(silent, 1))

    def test_exclude_wins_over_include_on_same_carrier(self) -> None:
        mixed = card(airline="American", airline_codes=("AA", "BA"), price="100 €")
        self.assertIsNone(_normalize_offer(mixed, 1, airlines=("AA",), exclude_airlines=("BA",)))

    def test_codeshare_codes_satisfy_include_and_exclude(self) -> None:
        codeshared = card(airline="American", airline_codes=("AA", "BA"), price="100 €")
        other = card(airline="Delta", airline_codes=("DL",), price="100 €")
        self.assertIsNotNone(_normalize_offer(codeshared, 1, airlines=("BA",)))
        self.assertIsNone(_normalize_offer(codeshared, 1, exclude_airlines=("BA",)))
        self.assertIsNotNone(_normalize_offer(other, 1, exclude_airlines=("BA",)))

    def test_alliance_include_keeps_member_cards_locally(self) -> None:
        # An alliance include qualifies cards through member marketing carriers
        # we cannot enumerate; the local airline-only check must not drop them.
        lufthansa = card(airline="Lufthansa", airline_codes=("LH",), price="100 €")
        union = FlightQuery("JFK", "LHR", date(2026, 9, 1), airlines=("BA",), alliances=("star",))
        self.assertEqual(len(offers_from_cards([lufthansa], union, NO_OFFER_FILTERS)), 1)
        airline_only = FlightQuery("JFK", "LHR", date(2026, 9, 1), airlines=("BA",))
        self.assertEqual(offers_from_cards([lufthansa], airline_only, NO_OFFER_FILTERS), [])

    def test_depart_window_keeps_local_hours(self) -> None:
        early = card(departure="06:45", price="80 €")
        mid = card(departure="09:10", price="90 €")
        late = card(departure="13:00", price="70 €")
        window = parse_depart_window("7-12")
        self.assertEqual(window, (7 * 60, 12 * 60 + 59))
        self.assertIsNone(_normalize_offer(early, 1, depart_window=window))
        self.assertIsNotNone(_normalize_offer(mid, 1, depart_window=window))
        self.assertIsNone(_normalize_offer(late, 1, depart_window=window))

    def test_depart_window_clocks_are_inclusive_minutes(self) -> None:
        window = parse_depart_window("06:00-20:00")
        self.assertEqual(window, (6 * 60, 20 * 60))
        self.assertIsNone(
            _normalize_offer(card(departure="05:59", price="80 €"), 1, depart_window=window)
        )
        self.assertIsNotNone(
            _normalize_offer(card(departure="06:00", price="80 €"), 1, depart_window=window)
        )
        self.assertIsNotNone(
            _normalize_offer(card(departure="20:00", price="80 €"), 1, depart_window=window)
        )
        self.assertIsNone(
            _normalize_offer(card(departure="20:01", price="80 €"), 1, depart_window=window)
        )
        hour_window = parse_depart_window("6-20")
        self.assertIsNotNone(
            _normalize_offer(card(departure="20:45", price="80 €"), 1, depart_window=hour_window)
        )

    def test_parse_depart_window_rejects_backwards_range(self) -> None:
        with self.assertRaises(ValueError):
            parse_depart_window("20:00-06:00")
        with self.assertRaises(ValueError):
            parse_depart_window("20-6")

    def test_arrive_before_drops_late_arrival(self) -> None:
        early = card(arrival="09:00", price="90 €")
        on_bound = card(arrival="10:00", price="80 €")
        late = card(arrival="23:00", price="40 €")
        silent = card(arrival=None, price="70 €")
        bound = parse_named_clock("10:00", role="arrive-before")
        self.assertEqual(bound, 10 * 60)
        self.assertIsNotNone(_normalize_offer(early, 1, arrive_before=bound))
        self.assertIsNotNone(_normalize_offer(on_bound, 1, arrive_before=bound))
        self.assertIsNone(_normalize_offer(late, 1, arrive_before=bound))
        self.assertIsNone(_normalize_offer(silent, 1, arrive_before=bound))
        self.assertIsNotNone(_normalize_offer(late, 1))
        self.assertIsNotNone(_normalize_offer(silent, 1))

    def test_depart_after_drops_early_depart(self) -> None:
        late = card(departure="19:00", price="90 €")
        on_bound = card(departure="18:00", price="80 €")
        early = card(departure="08:00", price="40 €")
        silent = card(departure=None, price="70 €")
        bound = parse_named_clock("18:00", role="depart-after")
        self.assertEqual(bound, 18 * 60)
        self.assertIsNotNone(_normalize_offer(late, 1, depart_after=bound))
        self.assertIsNotNone(_normalize_offer(on_bound, 1, depart_after=bound))
        self.assertIsNone(_normalize_offer(early, 1, depart_after=bound))
        self.assertIsNone(_normalize_offer(silent, 1, depart_after=bound))
        self.assertIsNotNone(_normalize_offer(early, 1))
        self.assertIsNotNone(_normalize_offer(silent, 1))

    def test_parse_named_clock_unnamed_stays_unset(self) -> None:
        self.assertIsNone(parse_named_clock(None, role="arrive-before"))
        with self.assertRaises(ValueError):
            parse_named_clock("", role="arrive-before")
        with self.assertRaises(ValueError):
            parse_named_clock("morning", role="arrive-before")
        with self.assertRaises(ValueError):
            parse_named_clock("late", role="depart-after")

    def test_max_duration_drops_long_elapsed_time(self) -> None:
        short = card(duration="1 h 20 min", price="90 €")
        long = card(duration="6 h", price="40 €")
        self.assertIsNotNone(_normalize_offer(short, 1, max_duration_hours=4))
        self.assertIsNone(_normalize_offer(long, 1, max_duration_hours=4))

    def test_min_layover_checks_every_connection_not_only_the_longest(self) -> None:
        # Two stops: a 30-minute connection at ORD and a 3 h connection at DEN. The summary
        # layover is the longest one, so only the per-layover hours expose the short connection.
        leg = RawJourneyLeg(
            departure="08:00",
            arrival="20:00",
            duration="12 h",
            stops="2 stops",
            layovers=(RawLayover("ORD", 0.5), RawLayover("DEN", 3.0)),
        )
        two_stop = card(
            stops="2 stops", layover_city="DEN", layover_hours=3.0, price="75 €", legs=(leg,)
        )
        self.assertIsNone(_normalize_offer(two_stop, 2, min_layover_hours=1))
        self.assertIsNotNone(_normalize_offer(two_stop, 2, min_layover_hours=0.25))

    def test_a_package_reports_its_worst_stops_and_summed_time_not_the_outbound(self) -> None:
        package = card(
            stops="Nonstop",
            duration="6 hr",
            price="700 €",
            legs=(
                RawJourneyLeg(departure="08:00", arrival="14:00", duration="6 hr", stops="Nonstop"),
                RawJourneyLeg(departure="09:00", arrival="15:00", duration="30 hr", stops="1 stop"),
            ),
        )
        offer = _normalize_offer(package, 1)
        assert offer is not None
        self.assertEqual(offer.stops_count, 1)
        self.assertEqual(offer.stops, "1 stop")
        self.assertEqual(offer.duration_hours, 36.0)
        self.assertEqual(offer.duration, "36 hr 0 min")

    def test_a_package_with_an_unknown_leg_reports_unknown_totals(self) -> None:
        package = card(
            stops="Nonstop",
            duration="6 hr",
            price="700 €",
            legs=(
                RawJourneyLeg(departure="08:00", arrival="14:00", duration="6 hr", stops="Nonstop"),
                RawJourneyLeg(departure="09:00", arrival="15:00", duration=None, stops=None),
            ),
        )
        offer = _normalize_offer(package, 1)
        assert offer is not None
        self.assertIsNone(offer.stops_count)
        self.assertIsNone(offer.stops)
        self.assertIsNone(offer.duration_hours)
        self.assertIsNone(offer.duration)

    def test_min_layover_keeps_nonstops_and_drops_short_connections(self) -> None:
        nonstop = card(stops="Nonstop", price="80 €")
        short_hop = card(
            stops="1 stop",
            layover_hours=0.5,
            layover_city="LIS",
            price="70 €",
        )
        long_hop = card(
            stops="1 stop",
            layover_hours=3.0,
            layover_city="LIS",
            price="75 €",
        )
        self.assertIsNotNone(_normalize_offer(nonstop, 1, min_layover_hours=1))
        self.assertIsNone(_normalize_offer(short_hop, 1, min_layover_hours=1))
        self.assertIsNotNone(_normalize_offer(long_hop, 1, min_layover_hours=1))

    def test_via_keeps_parsed_layover_city_or_iata(self) -> None:
        lis = get_airport("LIS")
        assert lis is not None
        city = card(
            stops="1 stop",
            layover_city=lis.city,
            layover_hours=18.0,
            price="74 €",
        )
        iata = card(
            stops="1 stop",
            layover_city="LIS",
            layover_hours=3.0,
            price="70 €",
        )
        other = card(
            stops="1 stop",
            layover_city="DXB",
            layover_hours=4.0,
            price="80 €",
        )
        nonstop = card(stops="Nonstop", price="90 €")
        silent = card(stops="1 stop", price="60 €")
        self.assertIsNotNone(_normalize_offer(city, 1, via=("LIS",)))
        self.assertIsNotNone(_normalize_offer(iata, 1, via=("LIS",)))
        self.assertIsNone(_normalize_offer(other, 1, via=("LIS",)))
        self.assertIsNone(_normalize_offer(nonstop, 1, via=("LIS",)))
        self.assertIsNone(_normalize_offer(silent, 1, via=("LIS",)))

    def test_exclude_via_requires_owned_connection_locations(self) -> None:
        dxb = get_airport("DXB")
        assert dxb is not None
        city = card(
            stops="1 stop",
            layover_city=dxb.city,
            layover_hours=5.0,
            price="80 €",
        )
        code = card(
            stops="1 stop",
            layover_city="DXB",
            layover_hours=5.0,
            price="82 €",
        )
        other = card(
            stops="1 stop",
            layover_city="LIS",
            layover_hours=3.0,
            price="70 €",
        )
        silent = card(stops="1 stop", price="60 €")
        nonstop = card(stops="Nonstop", price="90 €")
        self.assertIsNone(_normalize_offer(city, 1, exclude_via=("DXB",)))
        self.assertIsNone(_normalize_offer(code, 1, exclude_via=("DXB",)))
        self.assertIsNotNone(_normalize_offer(other, 1, exclude_via=("DXB",)))
        self.assertIsNone(_normalize_offer(silent, 1, exclude_via=("DXB",)))
        self.assertIsNotNone(_normalize_offer(nonstop, 1, exclude_via=("DXB",)))

    def test_via_and_exclude_via_use_leg_layovers(self) -> None:
        silent = card(stops="2 stops", price="120 €")
        ist = get_airport("IST")
        doh = get_airport("DOH")
        assert ist is not None and doh is not None
        with_legs = card(
            stops="2 stops",
            price="120 €",
            legs=(
                RawJourneyLeg(
                    departure="08:00",
                    arrival="22:00",
                    duration="14 h",
                    stops="2 stops",
                    segments=(
                        RawSegment(origin="JFK", destination="IST"),
                        RawSegment(origin="IST", destination="DOH"),
                        RawSegment(origin="DOH", destination="SIN"),
                    ),
                    layovers=(
                        RawLayover(city=ist.city, hours=2.0),
                        RawLayover(city=doh.city, hours=1.5),
                    ),
                ),
            ),
        )
        self.assertIsNotNone(_normalize_offer(with_legs, 2, via=("IST",)))
        self.assertIsNone(_normalize_offer(with_legs, 2, exclude_via=("IST",)))
        self.assertIsNone(_normalize_offer(with_legs, 2, via=("DXB",)))
        self.assertIsNone(_normalize_offer(silent, 2, exclude_via=("IST",)))

    def test_a_city_label_does_not_prove_a_different_airport(self) -> None:
        gatwick = card(
            stops="1 stop",
            layover_city="London",
            layover_hours=10.0,
            price="80 €",
            legs=(
                RawJourneyLeg(
                    departure="08:00",
                    arrival="18:00",
                    duration="10 h",
                    stops="1 stop",
                    segments=(
                        RawSegment(origin="JFK", destination="LGW", arrival="22:00"),
                        RawSegment(origin="LGW", destination="CDG", departure="08:00"),
                    ),
                    layovers=(RawLayover(city="London", hours=10.0),),
                ),
            ),
        )
        self.assertIsNotNone(_normalize_offer(gatwick, 1, via=("LGW",)))
        self.assertIsNone(_normalize_offer(gatwick, 1, via=("LHR",)))
        self.assertIsNotNone(_normalize_offer(gatwick, 1, exclude_via=("LHR",)))
        self.assertIsNone(_normalize_offer(gatwick, 1, exclude_via=("LGW",)))
        self.assertIsNotNone(_normalize_offer(gatwick, 1, no_overnight=("LHR",)))
        self.assertIsNone(_normalize_offer(gatwick, 1, require_overnight=("LHR",)))
        self.assertIsNotNone(_normalize_offer(gatwick, 1, require_overnight=("LGW",)))
        london = card(
            stops="1 stop",
            layover_city="London",
            layover_hours=10.0,
            price="70 €",
            legs=(
                RawJourneyLeg(
                    departure="08:00",
                    arrival="18:00",
                    duration="10 h",
                    stops="1 stop",
                    segments=(
                        RawSegment(origin="JFK", destination="London", arrival="22:00"),
                        RawSegment(origin="London", destination="CDG", departure="08:00"),
                    ),
                    layovers=(RawLayover(city="London", hours=10.0),),
                ),
            ),
        )
        self.assertIsNone(_normalize_offer(london, 1, via=("LHR",)))
        self.assertIsNone(_normalize_offer(london, 1, via=("LGW",)))
        self.assertIsNone(_normalize_offer(london, 1, require_overnight=("LHR",)))
        self.assertIsNone(_normalize_offer(london, 1, no_overnight=("LHR",)))
        self.assertIsNone(_normalize_offer(london, 1, exclude_via=("LHR",)))
        lisbon = get_airport("LIS")
        rome = get_airport("FCO")
        assert lisbon is not None and rome is not None
        self.assertEqual(place_label_codes(lisbon.city), ("LIS",))
        self.assertEqual(place_label_codes(rome.city), ("FCO",))
        self.assertGreater(len(place_label_codes("London")), 1)
        self.assertIsNotNone(
            _normalize_offer(
                card(stops="1 stop", layover_city=lisbon.city, layover_hours=2.0, price="74 €"),
                1,
                via=("LIS",),
            )
        )
        self.assertIsNotNone(
            _normalize_offer(
                card(stops="1 stop", layover_city=rome.city, layover_hours=2.0, price="90 €"),
                1,
                via=("FCO",),
            )
        )

    def test_package_layover_is_unset_and_via_still_reads_every_journey(self) -> None:
        # The card summary is the outbound's longest layover, so it is also one of that leg's
        # layovers (as the parsers build it). The package keeps only the leg-level layovers.
        outbound = RawJourneyLeg(
            departure="08:00",
            arrival="12:00",
            duration="8 h",
            stops="1 stop",
            segments=(
                RawSegment(origin="JFK", destination="BOS"),
                RawSegment(origin="BOS", destination="LHR"),
            ),
            layovers=(RawLayover(city=get_airport("BOS").city, hours=3.0),),
        )
        returned = RawJourneyLeg(
            departure="18:00",
            arrival="06:00",
            duration="12 h",
            stops="1 stop",
            segments=(
                RawSegment(origin="LHR", destination="IST"),
                RawSegment(origin="IST", destination="JFK"),
            ),
            layovers=(RawLayover(city=get_airport("IST").city, hours=2.0),),
        )
        package = card(
            stops="1 stop",
            price="500 €",
            layover_city=get_airport("BOS").city,
            layover_hours=3.0,
            legs=(outbound, returned),
        )
        trip = RoundTrip("JFK", "LHR", date(2026, 12, 3), date(2026, 12, 9))
        offer = _normalize_offer(package, 2)
        assert offer is not None
        self.assertIsNone(offer.layover_city)
        self.assertIsNone(offer.layover_hours)
        for code in ("BOS", "IST"):
            with self.subTest(via=code):
                filters = parse_offer_filters(via=(code,))
                self.assertTrue(_passes_packaged_filters(offer, trip, filters))
        self.assertFalse(_passes_packaged_filters(offer, trip, parse_offer_filters(via=("DXB",))))

    def test_parse_overnight_airports_accepts_any_and_known_iata(self) -> None:
        self.assertEqual(parse_overnight_airports("IST"), ("IST",))
        self.assertEqual(parse_overnight_airports("any"), ("any",))
        self.assertEqual(parse_overnight_airports("IST,any"), ("IST", "any"))
        with self.assertRaises(ValueError):
            parse_overnight_airports("ZZZ")
        with self.assertRaises(ValueError):
            parse_overnight_airports("")

    def test_no_overnight_drops_owned_overnight_and_unknown_clock(self) -> None:
        overnight = overnight_card(
            city="IST", inbound_arr="22:00", outbound_dep="08:00", hours=10.0
        )
        daytime = overnight_card(city="IST", inbound_arr="12:00", outbound_dep="14:00", hours=2.0)
        other_night = overnight_card(
            city="DXB", inbound_arr="22:00", outbound_dep="08:00", hours=10.0, price="50 €"
        )
        unknown_clock = card(
            stops="1 stop",
            layover_city="IST",
            layover_hours=18.0,
            price="30 €",
        )
        nonstop = card(stops="Nonstop", price="90 €")
        self.assertIsNone(_normalize_offer(overnight, 1, no_overnight=("IST",)))
        self.assertIsNotNone(_normalize_offer(daytime, 1, no_overnight=("IST",)))
        self.assertIsNotNone(_normalize_offer(other_night, 1, no_overnight=("IST",)))
        self.assertIsNone(_normalize_offer(unknown_clock, 1, no_overnight=("IST",)))
        self.assertIsNotNone(_normalize_offer(nonstop, 1, no_overnight=("IST",)))
        self.assertIsNone(_normalize_offer(overnight, 1, no_overnight=("any",)))
        self.assertIsNotNone(_normalize_offer(daytime, 1, no_overnight=("any",)))
        self.assertIsNotNone(_normalize_offer(unknown_clock, 1))
        silent_city = overnight_card(
            city="", inbound_arr="22:00", outbound_dep="08:00", hours=10.0, price="35 €"
        )
        connecting_silent = card(stops="1 stop", price="30 €")
        self.assertIsNone(_normalize_offer(silent_city, 1, no_overnight=("IST",)))
        self.assertIsNone(_normalize_offer(connecting_silent, 1, no_overnight=("IST",)))

    def test_no_overnight_named_city_keeps_a_provably_short_unknown_layover(self) -> None:
        # One owned short connection whose airport the card does not name. It
        # provably is not a night, so it cannot violate a named-city constraint.
        short_unknown = card(
            stops="1 stop",
            layover_city="IST",
            layover_hours=2.0,
            price="30 €",
            legs=(
                RawJourneyLeg(
                    departure="10:00",
                    arrival="20:00",
                    duration="10 hr",
                    stops="1 stop",
                    segments=(
                        RawSegment(
                            origin="JFK",
                            destination=None,
                            departure="10:00",
                            arrival="12:00",
                        ),
                        RawSegment(
                            origin=None,
                            destination="BKK",
                            departure="13:00",
                            arrival="20:00",
                        ),
                    ),
                    layovers=(RawLayover(city=None, hours=1.0),),
                ),
            ),
        )
        self.assertIsNotNone(_normalize_offer(short_unknown, 1, no_overnight=("IST",)))
        self.assertIsNotNone(_normalize_offer(short_unknown, 1, no_overnight=("any",)))

    def test_require_overnight_keeps_only_owned_overnight(self) -> None:
        overnight = overnight_card(
            city="IST", inbound_arr="22:00", outbound_dep="08:00", hours=10.0
        )
        daytime = overnight_card(city="IST", inbound_arr="12:00", outbound_dep="14:00", hours=2.0)
        other_night = overnight_card(
            city="DXB", inbound_arr="22:00", outbound_dep="08:00", hours=10.0, price="50 €"
        )
        unknown_clock = card(
            stops="1 stop",
            layover_city="IST",
            layover_hours=18.0,
            price="30 €",
        )
        nonstop = card(stops="Nonstop", price="90 €")
        self.assertIsNotNone(_normalize_offer(overnight, 1, require_overnight=("IST",)))
        self.assertIsNone(_normalize_offer(daytime, 1, require_overnight=("IST",)))
        self.assertIsNone(_normalize_offer(other_night, 1, require_overnight=("IST",)))
        self.assertIsNone(_normalize_offer(unknown_clock, 1, require_overnight=("IST",)))
        self.assertIsNone(_normalize_offer(nonstop, 1, require_overnight=("IST",)))
        self.assertIsNotNone(_normalize_offer(overnight, 1, require_overnight=("any",)))
        self.assertIsNone(_normalize_offer(daytime, 1, require_overnight=("any",)))

    def test_overnight_contradiction_keeps_both_and_empties(self) -> None:
        overnight = overnight_card(
            city="IST", inbound_arr="22:00", outbound_dep="08:00", hours=10.0
        )
        daytime = overnight_card(city="IST", inbound_arr="12:00", outbound_dep="14:00", hours=2.0)
        both = dict(no_overnight=("IST",), require_overnight=("IST",))
        self.assertIsNone(_normalize_offer(overnight, 1, **both))
        self.assertIsNone(_normalize_offer(daytime, 1, **both))
        parsed_no, parsed_require = parse_overnight_lists(("IST",), ("IST",))
        self.assertEqual(parsed_no, ("IST",))
        self.assertEqual(parsed_require, ("IST",))

    def test_unknown_layover_clock_does_not_invent_a_night(self) -> None:
        silent = card(stops="1 stop", layover_city="IST", layover_hours=18.0, price="30 €")
        self.assertIsNone(_overnight_from_owned_clocks(None, None, 18.0))
        self.assertIsNone(_normalize_offer(silent, 1, require_overnight=("IST",)))
        self.assertIsNone(_normalize_offer(silent, 1, no_overnight=("IST",)))
        self.assertIsNotNone(_normalize_offer(silent, 1))
        connecting_silent = card(stops="1 stop", price="30 €")
        self.assertIsNone(_normalize_offer(connecting_silent, 1, require_overnight=("any",)))
        self.assertIsNone(_normalize_offer(connecting_silent, 1, no_overnight=("any",)))
        self.assertIsNotNone(_normalize_offer(connecting_silent, 1))

    def test_parse_via_airports_rejects_unknown_and_overlap(self) -> None:
        self.assertEqual(parse_via_airports("IST,DXB"), ("IST", "DXB"))
        with self.assertRaises(ValueError):
            parse_via_airports("ZZZ")
        with self.assertRaises(ValueError):
            parse_via_airports("")
        query = FlightQuery("JFK", "SIN", date(2026, 11, 3), max_stops=1)
        with self.assertRaises(ValueError):
            search_flights((query,), top=1, via=("IST",), exclude_via=("IST",))

    def test_duration_sort_orders_by_hours_then_fare(self) -> None:
        slow = FlightOffer(
            airline="Slow",
            departure="08:00",
            arrival="14:00",
            price_text="80 €",
            price=80.0,
            duration="6 h",
            duration_hours=6.0,
            stops="Nonstop",
            stops_count=0,
            baggage_buffer=0,
            needs_bag_verify=False,
        )
        fast = FlightOffer(
            airline="Fast",
            departure="09:00",
            arrival="10:20",
            price_text="120 €",
            price=120.0,
            duration="1 h 20 min",
            duration_hours=1 + 20 / 60,
            stops="Nonstop",
            stops_count=0,
            baggage_buffer=0,
            needs_bag_verify=False,
        )
        ranked = _rank_offers((slow, fast), top=5, sort="duration")
        self.assertEqual(ranked[0].airline, "Fast")
        self.assertEqual(ranked[1].airline, "Slow")

    def test_price_sort_orders_by_cabin_fare(self) -> None:
        cheap = FlightOffer(
            airline="Cheap",
            departure="21:00",
            arrival="22:20",
            price_text="40 €",
            price=40.0,
            duration="1 h 20 min",
            duration_hours=1 + 20 / 60,
            stops="Nonstop",
            stops_count=0,
            baggage_buffer=70,
            needs_bag_verify=True,
        )
        dear = FlightOffer(
            airline="Dear",
            departure="09:00",
            arrival="10:20",
            price_text="90 €",
            price=90.0,
            duration="1 h 20 min",
            duration_hours=1 + 20 / 60,
            stops="Nonstop",
            stops_count=0,
            baggage_buffer=0,
            needs_bag_verify=False,
        )
        by_price = _rank_offers((dear, cheap), top=5, sort="price")
        by_fare = _rank_offers((dear, cheap), top=5, sort="fare")
        ranked = _rank_offers((dear, cheap), top=5, sort="ranked")
        self.assertEqual([offer.airline for offer in by_price], ["Cheap", "Dear"])
        self.assertEqual([offer.airline for offer in by_fare], ["Cheap", "Dear"])
        self.assertEqual([offer.airline for offer in ranked], ["Dear", "Cheap"])

    def test_departure_and_arrival_sort_use_clocks(self) -> None:
        late = FlightOffer(
            airline="Late",
            departure="19:40",
            arrival="21:00",
            price_text="80 €",
            price=80.0,
            duration="1 h 20 min",
            duration_hours=1 + 20 / 60,
            stops="Nonstop",
            stops_count=0,
            baggage_buffer=0,
            needs_bag_verify=False,
        )
        early = FlightOffer(
            airline="Early",
            departure="06:15",
            arrival="22:10",
            price_text="120 €",
            price=120.0,
            duration="15 h 55 min",
            duration_hours=15 + 55 / 60,
            stops="1 stop",
            stops_count=1,
            baggage_buffer=0,
            needs_bag_verify=False,
        )
        by_depart = _rank_offers((late, early), top=5, sort="departure")
        by_arrive = _rank_offers((late, early), top=5, sort="arrival")
        self.assertEqual([offer.airline for offer in by_depart], ["Early", "Late"])
        self.assertEqual([offer.airline for offer in by_arrive], ["Late", "Early"])

    def test_ranked_sort_hides_overnight_hops_on_short_haul(self) -> None:
        nonstop = FlightOffer(
            airline="Iberia",
            departure="09:30",
            arrival="10:50",
            price_text="€88",
            price=88.0,
            duration="1 hr 20 min",
            duration_hours=1 + 20 / 60,
            stops="Nonstop",
            stops_count=0,
            baggage_buffer=0,
            needs_bag_verify=False,
        )
        overnight = FlightOffer(
            airline="Air Europa",
            departure="21:00",
            arrival="18:00",
            price_text="€69",
            price=69.0,
            duration="21 hr",
            duration_hours=21.0,
            stops="1 stop",
            stops_count=1,
            layover_city="Palma",
            layover_hours=18.0,
            baggage_buffer=0,
            needs_bag_verify=False,
        )
        ranked = _rank_offers((overnight, nonstop), top=5, sort="ranked")
        self.assertEqual([offer.airline for offer in ranked], ["Iberia"])
        fare = _rank_offers((overnight, nonstop), top=5, sort="fare")
        self.assertEqual(fare[0].airline, "Air Europa")

    def test_ranked_sort_keeps_long_haul_one_stops(self) -> None:
        one_stop = FlightOffer(
            airline="Korean Air",
            departure="10:00",
            arrival="16:00",
            price_text="€400",
            price=400.0,
            duration="17 hr",
            duration_hours=17.0,
            stops="1 stop",
            stops_count=1,
            baggage_buffer=0,
            needs_bag_verify=False,
        )
        two_stop = FlightOffer(
            airline="China Southern",
            departure="21:00",
            arrival="21:50",
            price_text="€314",
            price=314.0,
            duration="17 hr 50 min",
            duration_hours=17 + 50 / 60,
            stops="2 stops",
            stops_count=2,
            baggage_buffer=0,
            needs_bag_verify=False,
        )
        ranked = _rank_offers((one_stop, two_stop), top=5, sort="ranked")
        self.assertEqual(len(ranked), 2)
        self.assertEqual(ranked[0].airline, "China Southern")


def _fare_offer(
    *,
    airline: str,
    price: float,
    stops_count: int,
    duration_hours: float = 2.0,
    duration: str = "2 h",
    layover_city: str | None = None,
    layover_hours: float | None = None,
    baggage_buffer: int = 0,
    needs_bag_verify: bool = False,
    stops: str | None = None,
) -> FlightOffer:
    if stops is None:
        if stops_count == 0:
            stops = "Nonstop"
        elif stops_count == 1:
            stops = "1 stop"
        else:
            stops = f"{stops_count} stops"
    return FlightOffer(
        airline=airline,
        departure="08:00",
        arrival="10:00",
        price_text=f"{price:.0f} €",
        price=price,
        duration=duration,
        duration_hours=duration_hours,
        stops=stops,
        stops_count=stops_count,
        layover_city=layover_city,
        layover_hours=layover_hours,
        baggage_buffer=baggage_buffer,
        needs_bag_verify=needs_bag_verify,
    )


class StopsCompareTests(unittest.TestCase):
    def test_picks_cheapest_cabin_fare_in_each_bucket(self) -> None:
        compare = compare_nonstop_vs_one_stop(
            (
                _fare_offer(airline="Iberia", price=120.0, stops_count=0),
                _fare_offer(airline="Vueling", price=90.0, stops_count=0),
                _fare_offer(airline="Ryanair", price=55.0, stops_count=1),
                _fare_offer(airline="Air Europa", price=80.0, stops_count=1),
            )
        )
        assert compare is not None
        assert compare.nonstop is not None
        assert compare.one_stop is not None
        self.assertEqual(compare.nonstop.airline, "Vueling")
        self.assertEqual(compare.nonstop.price, 90.0)
        self.assertEqual(compare.one_stop.airline, "Ryanair")
        self.assertEqual(compare.one_stop.price, 55.0)

    def test_uses_fare_not_ranked_buffer(self) -> None:
        compare = compare_nonstop_vs_one_stop(
            (
                _fare_offer(
                    airline="Ryanair",
                    price=40.0,
                    stops_count=0,
                    baggage_buffer=70,
                    needs_bag_verify=True,
                ),
                _fare_offer(airline="Iberia", price=100.0, stops_count=0),
            )
        )
        assert compare is not None
        assert compare.nonstop is not None
        self.assertEqual(compare.nonstop.airline, "Ryanair")
        self.assertEqual(compare.nonstop.price, 40.0)
        self.assertIsNone(compare.one_stop)

    def test_omits_empty_one_stop_side(self) -> None:
        compare = compare_nonstop_vs_one_stop(
            (_fare_offer(airline="Iberia", price=88.0, stops_count=0),)
        )
        assert compare is not None
        assert compare.nonstop is not None
        self.assertEqual(compare.nonstop.airline, "Iberia")
        self.assertIsNone(compare.one_stop)
        self.assertEqual(set(compare.to_dict()), {"nonstop"})

    def test_omits_empty_nonstop_side(self) -> None:
        compare = compare_nonstop_vs_one_stop(
            (_fare_offer(airline="Ryanair", price=49.0, stops_count=1),)
        )
        assert compare is not None
        assert compare.one_stop is not None
        self.assertIsNone(compare.nonstop)
        self.assertEqual(compare.one_stop.airline, "Ryanair")
        self.assertEqual(set(compare.to_dict()), {"one_stop"})

    def test_omits_block_when_no_zero_or_one_stop(self) -> None:
        two_stop = _fare_offer(airline="China Southern", price=314.0, stops_count=2)
        unknown = FlightOffer(
            airline="Mystery",
            departure="08:00",
            arrival="10:00",
            price_text="40 €",
            price=40.0,
            duration="2 h",
            duration_hours=2.0,
            stops="Unknown",
            stops_count=None,
            baggage_buffer=0,
            needs_bag_verify=False,
        )
        self.assertIsNone(compare_nonstop_vs_one_stop((two_stop, unknown)))

    def test_tie_breaks_on_shorter_duration(self) -> None:
        compare = compare_nonstop_vs_one_stop(
            (
                _fare_offer(
                    airline="Slow",
                    price=100.0,
                    stops_count=0,
                    duration_hours=3.0,
                    duration="3 h",
                ),
                _fare_offer(
                    airline="Fast",
                    price=100.0,
                    stops_count=0,
                    duration_hours=1.5,
                    duration="1 h 30 min",
                ),
            )
        )
        assert compare is not None
        assert compare.nonstop is not None
        self.assertEqual(compare.nonstop.airline, "Fast")

    def test_search_keeps_hidden_ranked_one_stop_in_compare(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        source = FakeSource(
            {
                ("JFK", "LHR", "2026-09-01", 1): (
                    card(
                        airline="Iberia",
                        price="88 €",
                        duration="1 hr 20 min",
                        stops="Nonstop",
                        departure="09:30",
                        arrival="10:50",
                    ),
                    card(
                        airline="Air Europa",
                        price="69 €",
                        duration="21 hr",
                        stops="1 stop",
                        layover_city="Palma",
                        layover_hours=18.0,
                        departure="21:00",
                        arrival="18:00",
                    ),
                ),
            }
        )
        report = _run_search(
            (query,),
            top=8,
            source=source,
            sleep=lambda _: None,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10),
            baggage_buffer=0,
            currency="EUR",
        )
        outcome = report.queries[0]
        self.assertIsInstance(outcome, QuerySuccess)
        self.assertEqual([offer.airline for offer in outcome.offers], ["Iberia"])
        compare = outcome.stops_compare
        assert compare is not None
        assert compare.nonstop is not None
        assert compare.one_stop is not None
        self.assertEqual(compare.nonstop.airline, "Iberia")
        self.assertEqual(compare.nonstop.price, 88.0)
        self.assertEqual(compare.one_stop.airline, "Air Europa")
        self.assertEqual(compare.one_stop.price, 69.0)
        payload = outcome.to_dict(currency="EUR")["stops_compare"]
        self.assertEqual(payload["nonstop"]["price"], 88.0)
        self.assertEqual(payload["one_stop"]["price"], 69.0)
        self.assertEqual(payload["one_stop"]["layover_city"], "Palma")

    def test_search_with_max_stops_zero_omits_one_stop_side(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=0)
        source = FakeSource(
            {
                ("JFK", "LHR", "2026-09-01", 0): (
                    card(airline="Iberia", price="88 €", stops="Nonstop"),
                    card(airline="Ryanair", price="49 €", stops="1 stop"),
                ),
            }
        )
        report = _run_search(
            (query,),
            top=8,
            source=source,
            sleep=lambda _: None,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10),
            baggage_buffer=0,
            currency="EUR",
        )
        outcome = report.queries[0]
        self.assertIsInstance(outcome, QuerySuccess)
        assert outcome.stops_compare is not None
        assert outcome.stops_compare.nonstop is not None
        self.assertEqual(outcome.stops_compare.nonstop.price, 88.0)
        self.assertIsNone(outcome.stops_compare.one_stop)
        self.assertNotIn("one_stop", outcome.to_dict(currency="EUR")["stops_compare"])


class ChildPartyThinWarningTests(unittest.TestCase):
    def test_thin_and_empty_child_party_results_warn(self) -> None:
        from datetime import date as _date

        from viajante.models import SearchError
        from viajante.models_flights import CHILD_PARTY_THIN_WARNING

        day = _date(2027, 2, 12)
        lap = FlightQuery("TLL", "HEL", day, adults=2, infants_on_lap=1)
        thin = QuerySuccess(query=lap, raw_count=3, eligible_count=0, offers=(),
                            empty_reason="provider_empty")
        self.assertEqual(thin.warnings, (CHILD_PARTY_THIN_WARNING,))
        self.assertEqual(thin.to_dict("EUR")["warnings"], [CHILD_PARTY_THIN_WARNING])
        empty = QueryFailure(
            lap, SearchError(code=SearchErrorCode.NO_RESULTS, message="none")
        )
        self.assertEqual(empty.warnings, (CHILD_PARTY_THIN_WARNING,))

    def test_full_board_and_adults_only_do_not_warn(self) -> None:
        from datetime import date as _date

        day = _date(2027, 2, 12)
        lap = FlightQuery("TLL", "HEL", day, adults=2, infants_on_lap=1)
        full = QuerySuccess(query=lap, raw_count=64, eligible_count=0, offers=(),
                            empty_reason="filtered_out")
        self.assertEqual(full.warnings, ())
        adults = FlightQuery("TLL", "HEL", day, adults=2)
        thin = QuerySuccess(query=adults, raw_count=0, eligible_count=0, offers=(),
                            empty_reason="provider_empty")
        self.assertEqual(thin.warnings, ())


if __name__ == "__main__":
    unittest.main()
