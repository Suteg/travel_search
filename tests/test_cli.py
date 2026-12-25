from __future__ import annotations

import _isolate  # noqa: F401
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional
from unittest.mock import patch

import viajante
from viajante.cli import main
from viajante.cli_report import (
    _format_clock,
    _join_cancellation_rows,
    _print_dates_report,
    _print_flex_report,
    _print_report,
)
from viajante.mcp_handlers import search_flights_tool, search_trip_tool
from viajante.models import (
    AppliedHotelFilters,
    CancellationEvidence,
    DateCalendarReport,
    DatePriceRow,
    FlexSearchReport,
    FlightLeg,
    FlightOffer,
    FlightQuery,
    HotelOffer,
    HotelQuery,
    HotelQueryFailure,
    HotelQuerySuccess,
    HotelSearchReport,
    LodgingKind,
    MultiCity,
    PriceInsight,
    PropertyTypeEvidence,
    QueryFailure,
    QuerySuccess,
    RawJourneyLeg,
    RoundTrip,
    SearchError,
    SearchErrorCode,
    SearchReport,
    StopsCompare,
    StopsCompareSide,
    TripSearchReport,
    TripTotal,
    VsTypical,
)
from viajante.models_flights import Requirements
from viajante.recommend import recommend_offers
from viajante.storage import write_json_atomic
from viajante.trip import search_trip

FUTURE_DATE = date.today() + timedelta(days=30)
PAST_DATE = date.today() - timedelta(days=1)
ROUTE = f"JFK-LHR:{FUTURE_DATE.isoformat()}"
RT_ROUTE = f"LAX-NRT:{FUTURE_DATE.isoformat()}:{(FUTURE_DATE + timedelta(days=3)).isoformat()}"

QUERY = FlightQuery("JFK", "LHR", FUTURE_DATE, max_stops=1)
SEARCHED_AT = datetime(2026, 8, 10, 9, 0, 0)


def _offer(
    *,
    airline: Optional[str] = "Example Air",
    departure: Optional[str] = "08:40",
    arrival: Optional[str] = "11:30",
    duration: Optional[str] = "2 h 50 min",
    duration_hours: Optional[float] = 2.8333333333333335,
    stops: Optional[str] = "Nonstop",
    stops_count: Optional[int] = 0,
    price: float = 129.0,
    baggage_buffer: int = 0,
    needs_bag_verify: bool = False,
    layover_city: Optional[str] = None,
    layover_hours: Optional[float] = None,
    booking_token: Optional[str] = None,
    typical: Optional[float] = None,
    vs_typical: Optional[VsTypical] = None,
    vs_typical_pct: Optional[int] = None,
    checked_bags: Optional[int] = None,
    carry_on: Optional[int] = None,
    flight_numbers: Optional[tuple[str, ...]] = None,
) -> FlightOffer:
    return FlightOffer(
        airline=airline,
        departure=departure,
        arrival=arrival,
        price_text=f"{price:.0f} USD",
        price=price,
        duration=duration,
        duration_hours=duration_hours,
        stops=stops,
        stops_count=stops_count,
        layover_city=layover_city,
        layover_hours=layover_hours,
        baggage_buffer=baggage_buffer,
        needs_bag_verify=needs_bag_verify,
        booking_token=booking_token,
        typical=typical,
        vs_typical=vs_typical,
        vs_typical_pct=vs_typical_pct,
        checked_bags=checked_bags,
        carry_on=carry_on,
        flight_numbers=flight_numbers,
    )


def _report(
    *offers: FlightOffer,
    stops_compare: Optional[StopsCompare] = None,
    currency: str = "USD",
) -> SearchReport:
    shown = offers or (_offer(),)
    return SearchReport(
        searched_at=SEARCHED_AT,
        currency=currency,
        queries=(
            QuerySuccess(
                query=QUERY,
                raw_count=3,
                eligible_count=len(shown),
                offers=shown,
                stops_compare=stops_compare,
            ),
        ),
    )


def _rendered(report: SearchReport, *, sort: str = "ranked") -> str:
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        _print_report(report, sort=sort)
    return buffer.getvalue()


class RecommendationPrintTests(unittest.TestCase):
    def test_prints_labels_relaxation_and_unknowns(self) -> None:
        offer = _offer(stops_count=1)
        recommendation = recommend_offers([offer], Requirements(max_stops=0), currency="USD")
        report = SearchReport(
            searched_at=SEARCHED_AT,
            currency="USD",
            queries=(
                QuerySuccess(
                    query=QUERY,
                    raw_count=1,
                    eligible_count=0,
                    offers=(),
                    recommendation=recommendation,
                ),
            ),
        )
        text = _rendered(report)
        self.assertIn("[top_score, lowest_price, shortest]", text)
        self.assertIn("Relaxed requirements: max_stops", text)
        self.assertIn("Fare rules (refund, change) not shown", text)
        self.assertIn("Note: No offer met every stated requirement", text)


class CliTests(unittest.TestCase):
    def test_validation_before_search(self) -> None:
        with patch("viajante.cli.search_flights") as search:
            code = main(["flights", "BADROUTE"])
            self.assertEqual(code, 1)
            search.assert_not_called()

    def test_invalid_max_stops(self) -> None:
        with patch("viajante.cli.search_flights") as search:
            with redirect_stdout(io.StringIO()):
                code = main(["flights", ROUTE, "--max-stops", "3"])
            self.assertEqual(code, 1)
            search.assert_not_called()

    def test_max_stops_two_reaches_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                code = main(["flights", ROUTE, "--max-stops", "2"])
        self.assertEqual(code, 0)
        self.assertEqual(search.call_args.args[0][0].max_stops, 2)

    def test_prints_results(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()):
            with patch("viajante.cli._print_report") as printer:
                code = main(["flights", ROUTE])
                self.assertEqual(code, 0)
                printer.assert_called_once()

    def test_price_insight_line_restates_the_page_fields(self) -> None:
        insight = PriceInsight(
            level="typical",
            lowest=26.0,
            typical_range=(25.0, 75.0),
            currency="EUR",
            page_label="Prices are currently typical",
        )
        report = SearchReport(
            searched_at=SEARCHED_AT,
            currency="EUR",
            queries=(
                QuerySuccess(
                    query=QUERY,
                    raw_count=1,
                    eligible_count=1,
                    offers=(_offer(price=26.0),),
                    price_insight=insight,
                ),
            ),
        )
        text = _rendered(report)
        self.assertIn("Google price level: typical · typical 25 €–75 € · lowest 26 €", text)
        self.assertNotIn("Price history", text)
        self.assertNotIn("Google price level", _rendered(_report()))
        with_history = SearchReport(
            searched_at=SEARCHED_AT,
            currency="EUR",
            queries=(
                QuerySuccess(
                    query=QUERY,
                    raw_count=1,
                    eligible_count=1,
                    offers=(_offer(price=26.0),),
                    price_insight=PriceInsight(
                        level="typical",
                        lowest=26.0,
                        typical_range=(25.0, 75.0),
                        currency="EUR",
                        page_label="Prices are currently typical",
                        history=(("2026-08-17", 36.0), ("2026-10-17", 26.0)),
                    ),
                ),
            ),
        )
        history = _rendered(with_history)
        self.assertIn("Price history: min 26 € · max 36 € · last 26 € (2026-10-17)", history)

    def test_price_history_flag_reaches_the_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                self.assertEqual(main(["flights", ROUTE]), 0)
        self.assertIs(search.call_args.kwargs["include_price_history"], False)
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                self.assertEqual(main(["flights", ROUTE, "--price-history"]), 0)
        self.assertIs(search.call_args.kwargs["include_price_history"], True)

    def test_save_only_when_requested(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()):
            with patch("viajante.cli.write_json_atomic") as writer:
                with patch("viajante.cli._print_report"):
                    main(["flights", ROUTE])
                writer.assert_not_called()

    def test_atomic_save(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()):
            with patch("viajante.cli._print_report"), redirect_stdout(io.StringIO()):
                with tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp) / "out.json"
                    code = main(["flights", ROUTE, "--save", str(out)])
                    self.assertEqual(code, 0)
                    self.assertTrue(out.exists())
                    self.assertFalse(out.with_suffix(".json.tmp").exists())
                    data = json.loads(out.read_text(encoding="utf-8"))
                    self.assertEqual(data["schema_version"], 2)

    def test_failed_search_returns_nonzero(self) -> None:
        report = SearchReport(
            searched_at=SEARCHED_AT,
            queries=(
                QueryFailure(
                    query=QUERY,
                    error=SearchError(
                        SearchErrorCode.FETCH_FAILED,
                        "Google Flights search failed after 3 attempts.",
                    ),
                ),
            ),
            currency="EUR",
        )
        with patch("viajante.cli.search_flights", return_value=report):
            with patch("viajante.cli._print_report"):
                self.assertEqual(main(["flights", ROUTE]), 2)

    def test_partial_failure_returns_three(self) -> None:
        report = SearchReport(
            searched_at=SEARCHED_AT,
            queries=(
                QuerySuccess(query=QUERY, raw_count=3, eligible_count=1, offers=(_offer(),)),
                QueryFailure(
                    query=QUERY,
                    error=SearchError(SearchErrorCode.FETCH_FAILED, "boom"),
                ),
            ),
            currency="EUR",
        )
        with patch("viajante.cli.search_flights", return_value=report):
            with patch("viajante.cli._print_report"):
                self.assertEqual(main(["flights", ROUTE]), 3)

    def test_baggage_buffer_flag_reaches_the_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(["flights", ROUTE, "--baggage-buffer", "0"])
        self.assertEqual(search.call_args.kwargs["baggage_buffer"], 0)

    def test_adults_and_cabin_reach_parsed_queries(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                code = main(["flights", ROUTE, "--adults", "2", "--cabin", "business"])
        self.assertEqual(code, 0)
        queries = search.call_args.args[0]
        self.assertEqual(queries[0].adults, 2)
        self.assertEqual(queries[0].cabin, "business")

    def test_children_and_infants_reach_parsed_queries(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                code = main(
                    [
                        "flights",
                        ROUTE,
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
        queries = search.call_args.args[0]
        self.assertEqual(queries[0].adults, 2)
        self.assertEqual(queries[0].children, 1)
        self.assertEqual(queries[0].infants_in_seat, 1)
        self.assertEqual(queries[0].infants_on_lap, 1)

    def test_currency_and_country_reach_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                code = main(["flights", ROUTE, "--currency", "usd", "--country", "us"])
        self.assertEqual(code, 0)
        self.assertEqual(search.call_args.kwargs["currency"], "USD")
        self.assertEqual(search.call_args.kwargs["country"], "US")

    def test_split_tickets_keep_echo_only_filters(self) -> None:
        class _Split:
            error = None

            def to_dict(self):
                return {}

        with (
            patch("viajante.cli.search_flights", return_value=_report()) as flights,
            patch("viajante.cli.search_split_tickets", return_value=_Split()) as split,
            patch("viajante.cli._print_report"),
            patch("viajante.cli._print_split_report"),
        ):
            code = main(
                [
                    "flights",
                    ROUTE,
                    "--split-tickets",
                    "--split-via",
                    "BOS",
                    "--less-emissions",
                    "--hide-separate-tickets",
                ]
            )
        self.assertEqual(code, 0)
        self.assertIs(flights.call_args.kwargs["less_emissions"], True)
        self.assertIs(flights.call_args.kwargs["hide_separate_tickets"], True)
        self.assertIs(split.call_args.kwargs["less_emissions"], True)
        self.assertIs(split.call_args.kwargs["hide_separate_tickets"], True)

    def test_mixed_origin_routes_ask_for_currency_before_search(self) -> None:
        day = FUTURE_DATE.isoformat()
        mixed = [f"JFK-LHR:{day}", f"NRT-LHR:{day}"]
        err = io.StringIO()
        with patch("viajante.cli.search_flights") as search, redirect_stderr(err):
            code = main(["flights", *mixed])
        self.assertEqual(code, 1)
        search.assert_not_called()
        self.assertIn("currency", err.getvalue().casefold())
        with (
            patch("viajante.cli.search_flights", return_value=_report()) as named,
            patch("viajante.cli._print_report"),
        ):
            code = main(["flights", *mixed, "--currency", "USD"])
        self.assertEqual(code, 0)
        self.assertEqual(named.call_args.kwargs["currency"], "USD")
        with (
            patch("viajante.cli.search_flights", return_value=_report()) as same,
            patch("viajante.cli._print_report"),
        ):
            code = main(["flights", f"JFK-LHR:{day}", f"LAX-NRT:{day}"])
        self.assertEqual(code, 0)
        self.assertEqual(same.call_args.kwargs["currency"], "USD")
        stay = HotelQuery("London", FUTURE_DATE, FUTURE_DATE + timedelta(days=2))
        with patch("viajante.trip.search_flights") as library:
            with self.assertRaises(ValueError) as caught:
                search_trip(
                    (
                        FlightQuery("JFK", "LHR", FUTURE_DATE),
                        FlightQuery("NRT", "LHR", FUTURE_DATE),
                    ),
                    stay,
                )
        library.assert_not_called()
        self.assertIn("currency", str(caught.exception).casefold())
        with patch("viajante.mcp_handlers.search_flights") as flights:
            with self.assertRaises(ValueError) as caught:
                search_flights_tool(mixed)
        flights.assert_not_called()
        self.assertIn("currency", str(caught.exception).casefold())
        with patch("viajante.trip.search_flights") as trip_flights:
            with self.assertRaises(ValueError) as caught:
                search_trip_tool(mixed, "London")
        trip_flights.assert_not_called()
        self.assertIn("currency", str(caught.exception).casefold())

    def test_proxy_reaches_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                code = main(["flights", ROUTE, "--proxy", "http://127.0.0.1:8080"])
        self.assertEqual(code, 0)
        self.assertEqual(search.call_args.kwargs["proxy"], "http://127.0.0.1:8080")

    def test_lap_infants_over_adults_is_rejected_before_searching(self) -> None:
        with patch("viajante.cli.search_flights") as search:
            self.assertEqual(
                main(["flights", ROUTE, "--adults", "1", "--infants-on-lap", "2"]),
                1,
            )
            search.assert_not_called()

    def test_invalid_currency_is_rejected_before_searching(self) -> None:
        with patch("viajante.cli.search_flights") as search:
            self.assertEqual(main(["flights", ROUTE, "--currency", "euro"]), 1)
            search.assert_not_called()

    def test_bags_flags_reach_parsed_queries(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                code = main(["flights", ROUTE, "--bags", "1", "--carry-on"])
        self.assertEqual(code, 0)
        queries = search.call_args.args[0]
        self.assertEqual(queries[0].bags, 1)
        self.assertEqual(queries[0].carry_on, 1)

    def test_bags_default_stays_unset(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(["flights", ROUTE])
        queries = search.call_args.args[0]
        self.assertIsNone(queries[0].bags)
        self.assertIsNone(queries[0].carry_on)
        self.assertIsNone(queries[0].price_cap)

    def test_price_cap_flag_reaches_parsed_queries(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                code = main(["flights", ROUTE, "--price-cap", "200"])
        self.assertEqual(code, 0)
        queries = search.call_args.args[0]
        self.assertEqual(queries[0].price_cap, 200)

    def test_price_cap_default_stays_unset(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(["flights", ROUTE])
        queries = search.call_args.args[0]
        self.assertIsNone(queries[0].price_cap)

    def test_non_positive_price_cap_is_rejected_before_searching(self) -> None:
        with patch("viajante.cli.search_flights") as search:
            self.assertEqual(main(["flights", ROUTE, "--price-cap", "0"]), 1)
            self.assertEqual(main(["flights", ROUTE, "--price-cap", "-1"]), 1)
            search.assert_not_called()

    def test_nearby_expands_london_and_keeps_named_open_jaw(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                err = io.StringIO()
                with redirect_stderr(err):
                    code = main(
                        [
                            "flights",
                            f"BOS-LHR:{FUTURE_DATE.isoformat()}",
                            "--nearby",
                        ]
                    )
        self.assertEqual(code, 0)
        queries = search.call_args.args[0]
        dests = {query.destination for query in queries}
        self.assertGreater(len(queries), 1)
        self.assertEqual(queries[0].origin, "BOS")
        self.assertEqual(queries[0].destination, "LHR")
        self.assertTrue({"LHR", "LGW", "STN"} <= dests)
        self.assertIn("nearby London", err.getvalue())
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                code = main(
                    [
                        "flights",
                        f"YVR-LHR:{FUTURE_DATE.isoformat()}",
                        f"LGW-YVR:{(FUTURE_DATE + timedelta(days=4)).isoformat()}",
                        "--trip",
                        "rt",
                        "--nearby",
                    ]
                )
        self.assertEqual(code, 0)
        trips = search.call_args.args[0]
        self.assertEqual(len(trips), 1)
        self.assertEqual(
            [(leg.origin, leg.destination) for leg in trips[0].legs],
            [("YVR", "LHR"), ("LGW", "YVR")],
        )

    def test_nearby_default_keeps_named_heathrow(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(["flights", f"BOS-LHR:{FUTURE_DATE.isoformat()}"])
        queries = search.call_args.args[0]
        self.assertEqual(len(queries), 1)
        self.assertEqual(queries[0].destination, "LHR")
        self.assertIsNone(queries[0].nearby_label)

    def test_negative_bags_is_rejected_before_searching(self) -> None:
        with patch("viajante.cli.search_flights") as search:
            self.assertEqual(main(["flights", ROUTE, "--bags", "-1"]), 1)
            search.assert_not_called()

    def test_zero_adults_is_rejected_before_searching(self) -> None:
        with patch("viajante.cli.search_flights") as search:
            self.assertEqual(main(["flights", ROUTE, "--adults", "0"]), 1)
            search.assert_not_called()

    def test_negative_baggage_buffer_is_rejected_before_searching(self) -> None:
        with patch("viajante.cli.search_flights") as search:
            self.assertEqual(main(["flights", ROUTE, "--baggage-buffer", "-1"]), 1)
            search.assert_not_called()

    def test_layover_and_via_errors_name_the_cli_flags(self) -> None:
        cases = {
            ("--max-layover", "-1"): "--max-layover must not be negative",
            ("--min-layover", "3", "--max-layover", "1"): (
                "--min-layover must be at or below --max-layover"
            ),
            ("--via", "DXB", "--exclude-via", "DXB"): (
                "--via and --exclude-via must not share a code"
            ),
        }
        with patch("viajante.cli.search_flights") as search:
            for flags, message in cases.items():
                with self.subTest(flags=flags), redirect_stderr(io.StringIO()) as err:
                    route = f"JFK-LHR:{FUTURE_DATE.isoformat()}"
                    self.assertEqual(main(["flights", route, *flags]), 1)
                    self.assertIn(message, err.getvalue())
            search.assert_not_called()

    def test_past_dates_are_rejected_before_starting_chromium(self) -> None:
        with patch("viajante.cli.search_flights") as search:
            code = main(["flights", f"JFK-LHR:{PAST_DATE.isoformat()}"])
            self.assertEqual(code, 1)
            search.assert_not_called()

    def test_today_is_accepted(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(["flights", f"JFK-LHR:{date.today().isoformat()}"])
            search.assert_called_once()

    def test_non_finite_layover_bounds_are_rejected_before_searching(self) -> None:
        with patch("viajante.cli.search_flights") as search:
            for value in ("nan", "inf", "-inf"):
                with self.subTest(value=value):
                    self.assertEqual(main(["flights", ROUTE, "--max-layover", value]), 1)
            self.assertEqual(main(["flights", ROUTE, "--min-layover", "nan"]), 1)
            self.assertEqual(main(["flights", ROUTE, "--max-duration", "inf"]), 1)
            search.assert_not_called()

    def test_hidden_city_rejects_bad_currency_before_search(self) -> None:
        with patch("viajante.cli.search_hidden_city") as search:
            err = io.StringIO()
            with redirect_stderr(err):
                code = main(["hidden-city", ROUTE, "--currency", "XX"])
            self.assertEqual(code, 1)
            self.assertIn("error:", err.getvalue())
            search.assert_not_called()

    def test_hidden_city_rejects_same_airport_pair_before_search(self) -> None:
        with patch("viajante.cli.search_hidden_city") as search:
            err = io.StringIO()
            with redirect_stderr(err):
                code = main(["hidden-city", f"AAA-AAA:{FUTURE_DATE.isoformat()}"])
            self.assertEqual(code, 1)
            self.assertIn("must differ", err.getvalue())
            search.assert_not_called()

    def test_hotels_skiplagged_limits_are_rejected_before_search(self) -> None:
        out_date = (FUTURE_DATE + timedelta(days=2)).isoformat()
        with patch("viajante.cli.search_hotels") as search:
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(
                    main(
                        [
                            "hotels",
                            "Paris",
                            FUTURE_DATE.isoformat(),
                            out_date,
                            "--currency",
                            "EUR",
                            "--source",
                            "skiplagged",
                            "--adults",
                            "20",
                        ]
                    ),
                    1,
                )
                self.assertEqual(
                    main(
                        [
                            "hotels",
                            "Paris",
                            FUTURE_DATE.isoformat(),
                            out_date,
                            "--currency",
                            "EUR",
                            "--source",
                            "skiplagged",
                            "--entire-home",
                        ]
                    ),
                    1,
                )
            self.assertIn("error:", err.getvalue())
            search.assert_not_called()

    def test_hotels_past_check_in_is_rejected_before_search(self) -> None:
        with patch("viajante.cli.search_hotels") as search:
            self.assertEqual(
                main(
                    [
                        "hotels",
                        "Paris",
                        PAST_DATE.isoformat(),
                        FUTURE_DATE.isoformat(),
                        "--currency",
                        "EUR",
                    ]
                ),
                1,
            )
            search.assert_not_called()


class ReportRenderingTests(unittest.TestCase):
    def test_missing_fields_never_render_as_none(self) -> None:
        blank = _offer(
            airline=None,
            departure=None,
            arrival=None,
            duration=None,
            duration_hours=None,
            stops=None,
            stops_count=None,
        )
        output = _rendered(_report(blank))
        self.assertNotIn("None", output)
        self.assertIn("? -> ?", output)

    def test_stops_are_shown(self) -> None:
        output = _rendered(_report(_offer(stops_count=0), _offer(stops_count=2)))
        self.assertIn("direct", output)
        self.assertIn("2 stops", output)

    def test_ranking_note_shows_the_effective_total(self) -> None:
        low_cost = _offer(airline="Ryanair", price=50.0, baggage_buffer=70, needs_bag_verify=True)
        output = _rendered(_report(low_cost))
        self.assertIn("50 USD", output)
        self.assertIn("120 USD ranked", output)
        self.assertNotIn("(+70 bag", output)

    def test_disabled_buffer_still_flags_the_carrier(self) -> None:
        low_cost = _offer(airline="Ryanair", price=50.0, baggage_buffer=0, needs_bag_verify=True)
        output = _rendered(_report(low_cost))
        self.assertIn("[baggage?]", output)
        self.assertNotIn("ranked", output)

    def test_typical_label_prints_only_when_owned(self) -> None:
        with_typical = _rendered(
            _report(
                _offer(
                    price=289.0,
                    typical=340.0,
                    vs_typical="below",
                    vs_typical_pct=-15,
                )
            )
        )
        self.assertIn("below typical 340 USD (−15%)", with_typical)
        silent = _rendered(_report(_offer(price=289.0)))
        self.assertNotIn("typical", silent)

    def test_non_eur_currency_does_not_print_euro_glyph(self) -> None:
        output = _rendered(
            _report(
                _offer(
                    price=289.0,
                    typical=340.0,
                    vs_typical="below",
                    vs_typical_pct=-15,
                ),
                currency="USD",
            )
        )
        self.assertIn("289 USD", output)
        self.assertIn("below typical 340 USD (−15%)", output)
        self.assertNotIn("€", output)
        self.assertNotIn("cheapest", _rendered(_report(_offer(price=289.0))))

    def test_parsed_bag_counts_print_when_present(self) -> None:
        output = _rendered(_report(_offer(checked_bags=1, carry_on=1)))
        self.assertIn("1 checked", output)
        self.assertIn("1 carry-on", output)
        self.assertNotIn("None", output)
        silent = _rendered(_report(_offer(price=289.0)))
        self.assertNotIn("typical", silent)
        output = _rendered(_report(_offer()))
        self.assertIn("Verify checked baggage on Google Flights before booking.", output)

    def test_baggage_reminder_omitted_when_all_queries_fail(self) -> None:
        report = SearchReport(
            searched_at=SEARCHED_AT,
            queries=(
                QueryFailure(
                    query=QUERY,
                    error=SearchError(SearchErrorCode.FETCH_FAILED, "blocked"),
                ),
            ),
            currency="EUR",
        )
        output = _rendered(report)
        self.assertNotIn("Verify checked baggage", output)
        self.assertIn("ERROR: blocked", output)
        self.assertIn("https://www.google.com/travel/flights", output)
        self.assertIn("tfs=", output)

    def test_long_airline_names_are_truncated_visibly(self) -> None:
        output = _rendered(_report(_offer(airline="A" * 60)))
        self.assertIn("…", output)
        self.assertNotIn("A" * 41, output)

    def test_search_url_prints_once_per_query_even_with_booking_tokens(self) -> None:
        output = _rendered(
            _report(_offer(booking_token="aaa"), _offer(airline="Other Air", booking_token="bbb"))
        )
        self.assertEqual(output.count("https://www.google.com/travel/flights/search?"), 1)
        self.assertNotIn("booking_token=", output)
        self.assertIn("tfs=", output)

    def test_flight_success_prints_eligible_counts(self) -> None:
        output = _rendered(_report(_offer()))
        self.assertIn("Raw: 3; eligible: 1; shown: 1", output)

    def test_empty_eligible_still_prints_counts(self) -> None:
        report = SearchReport(
            searched_at=SEARCHED_AT,
            queries=(QuerySuccess(query=QUERY, raw_count=5, eligible_count=0, offers=()),),
            currency="EUR",
        )
        output = _rendered(report)
        self.assertIn("(no eligible offers)", output)
        self.assertIn("Raw: 5; eligible: 0; shown: 0", output)
        self.assertIn("Verify checked baggage", output)
        self.assertIn("https://www.google.com/travel/flights", output)
        self.assertIn("tfs=", output)
        self.assertNotIn("Cheapest nonstop:", output)
        self.assertNotIn("Cheapest 1-stop:", output)

    def test_stops_compare_prints_both_english_sides(self) -> None:
        compare = StopsCompare(
            nonstop=StopsCompareSide.from_offer(_offer(airline="Iberia", price=88.0)),
            one_stop=StopsCompareSide.from_offer(
                _offer(
                    airline="Ryanair",
                    price=49.0,
                    duration="5 h",
                    stops="1 stop",
                    stops_count=1,
                    layover_city="OPO",
                    layover_hours=2.0,
                )
            ),
        )
        output = _rendered(_report(_offer(airline="Iberia", price=88.0), stops_compare=compare))
        self.assertIn("Cheapest nonstop:", output)
        self.assertIn("88 USD", output)
        self.assertIn("Iberia", output)
        self.assertIn("Cheapest 1-stop:", output)
        self.assertIn("49 USD", output)
        self.assertIn("Ryanair", output)
        self.assertIn("OPO", output)
        self.assertNotIn("no nonstop", output)

    def test_stops_compare_prints_no_nonstop_when_only_connections(self) -> None:
        compare = StopsCompare(
            one_stop=StopsCompareSide.from_offer(
                _offer(
                    airline="Ryanair",
                    price=49.0,
                    duration="5 h",
                    stops="1 stop",
                    stops_count=1,
                )
            )
        )
        output = _rendered(
            _report(
                _offer(
                    airline="Ryanair",
                    price=49.0,
                    duration="5 h",
                    stops="1 stop",
                    stops_count=1,
                ),
                stops_compare=compare,
            )
        )
        self.assertIn("Cheapest nonstop:  no nonstop", output)
        self.assertIn("Cheapest 1-stop:", output)
        self.assertIn("49 USD", output)

    def test_stops_compare_omits_one_stop_line_when_only_nonstop(self) -> None:
        compare = StopsCompare(nonstop=StopsCompareSide.from_offer(_offer()))
        output = _rendered(_report(stops_compare=compare))
        self.assertIn("Cheapest nonstop:", output)
        self.assertNotIn("Cheapest 1-stop:", output)
        self.assertNotIn("no nonstop", output)

    def test_stops_compare_omitted_from_print_when_absent(self) -> None:
        output = _rendered(_report(_offer()))
        self.assertNotIn("Cheapest nonstop:", output)
        self.assertNotIn("Cheapest 1-stop:", output)

    def test_clock_strips_weekday_tail(self) -> None:
        self.assertEqual(_format_clock("10:35 AM on Fri, Oct 9"), "10:35 AM")
        self.assertEqual(_format_clock("1:10 PM on Sat, Oct 10"), "1:10 PM")
        output = _rendered(
            _report(
                _offer(
                    departure="10:35 AM on Fri, Oct 9",
                    arrival="1:10 PM on Sat, Oct 10",
                )
            )
        )
        self.assertIn("10:35 AM -> 1:10 PM", output)
        self.assertNotIn("on Fri", output)

    def test_sort_flag_reaches_the_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(["flights", ROUTE, "--sort", "fare"])
        self.assertEqual(search.call_args.kwargs["sort"], "fare")

    def test_clock_depart_window_and_departure_sort_reach_the_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(
                    [
                        "flights",
                        ROUTE,
                        "--depart-window",
                        "06:00-20:00",
                        "--sort",
                        "departure",
                    ]
                )
        self.assertEqual(search.call_args.kwargs["depart_window"], (6 * 60, 20 * 60))
        self.assertEqual(search.call_args.kwargs["sort"], "departure")

    def test_named_clock_filters_reach_the_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(
                    [
                        "flights",
                        ROUTE,
                        "--arrive-before",
                        "10:00",
                        "--depart-after",
                        "18:00",
                    ]
                )
        self.assertEqual(search.call_args.kwargs["arrive_before"], 10 * 60)
        self.assertEqual(search.call_args.kwargs["depart_after"], 18 * 60)

    def test_unnamed_clock_filters_stay_unset(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(["flights", ROUTE])
        self.assertIsNone(search.call_args.kwargs["arrive_before"])
        self.assertIsNone(search.call_args.kwargs["depart_after"])

    def test_sort_price_reaches_the_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(["flights", ROUTE, "--sort", "price"])
        self.assertEqual(search.call_args.kwargs["sort"], "price")

    def test_max_layover_flag_reaches_the_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(["flights", ROUTE, "--max-layover", "10"])
        self.assertEqual(search.call_args.kwargs["max_layover_hours"], 10)

    def test_duration_and_min_layover_flags_reach_the_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(
                    [
                        "flights",
                        ROUTE,
                        "--max-duration",
                        "4",
                        "--min-layover",
                        "1",
                    ]
                )
        self.assertEqual(search.call_args.kwargs["max_duration_hours"], 4)
        self.assertEqual(search.call_args.kwargs["min_layover_hours"], 1)

    def test_via_flags_reach_the_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(
                    [
                        "flights",
                        ROUTE,
                        "--via",
                        "IST",
                        "--exclude-via",
                        "DXB",
                        "--exclude-airports",
                        "HND",
                        "--include-airports",
                        "NRT,HND",
                    ]
                )
        self.assertEqual(search.call_args.kwargs["via"], ("IST",))
        self.assertEqual(search.call_args.kwargs["exclude_via"], ("DXB",))
        self.assertEqual(search.call_args.kwargs["exclude_airports"], ("HND",))
        self.assertEqual(search.call_args.kwargs["include_airports"], ("NRT", "HND"))

    def test_overnight_flags_reach_the_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(
                    [
                        "flights",
                        ROUTE,
                        "--no-overnight",
                        "IST",
                        "--require-overnight",
                        "IST",
                    ]
                )
        self.assertEqual(search.call_args.kwargs["no_overnight"], ("IST",))
        self.assertEqual(search.call_args.kwargs["require_overnight"], ("IST",))

    def test_layover_is_visible_on_one_stop_rows(self) -> None:
        output = _rendered(
            _report(
                _offer(
                    airline="Tap Air Portugal",
                    departure="13:40",
                    arrival="09:00",
                    duration="20 hr 20 min",
                    duration_hours=20 + 20 / 60,
                    stops="1 stop",
                    stops_count=1,
                    price=74.0,
                    layover_city="Lisbon",
                    layover_hours=18.0,
                )
            )
        )
        self.assertIn("13:40 -> 09:00", output)
        self.assertIn("Lisbon", output)
        self.assertIn("18h", output)

    def test_round_trip_header_and_return_clocks(self) -> None:
        trip = RoundTrip("JFK", "CDG", date(2026, 12, 3), date(2026, 12, 9))
        offer = _offer(departure="07:00", arrival="09:30")
        object.__setattr__(
            offer,
            "legs",
            (
                RawJourneyLeg(departure="07:00", arrival="09:30", duration="2 hr 30 min"),
                RawJourneyLeg(departure="14:00", arrival="16:20", duration="2 hr 20 min"),
            ),
        )
        report = SearchReport(
            searched_at=SEARCHED_AT,
            queries=(QuerySuccess(query=trip, raw_count=1, eligible_count=1, offers=(offer,)),),
            currency="EUR",
        )
        output = _rendered(report)
        self.assertIn("2026-12-03 / 2026-12-09", output)
        self.assertIn("round-trip", output)
        self.assertIn("07:00 -> 09:30", output)
        self.assertIn("return", output)
        self.assertIn("14:00 -> 16:20", output)

    def test_round_trip_without_a_return_leg_is_marked_unknown(self) -> None:
        trip = RoundTrip("MAD", "PRG", date(2026, 12, 3), date(2026, 12, 8))
        offer = _offer(departure="15:30", arrival="21:45", flight_numbers=("LO434", "LO529"))
        report = SearchReport(
            searched_at=SEARCHED_AT,
            currency="EUR",
            queries=(QuerySuccess(query=trip, raw_count=1, eligible_count=1, offers=(offer,)),),
        )
        output = _rendered(report)
        self.assertIn("LO434", output)
        self.assertIn("LO529", output)
        self.assertIn("return  unknown", output)
        self.assertNotIn("return  2", output)

    def test_filter_flags_reach_the_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(
                    [
                        "flights",
                        ROUTE,
                        "--airlines",
                        "IB,I2",
                        "--exclude-airlines",
                        "FR,RK",
                        "--depart-window",
                        "7-12",
                        "--sort",
                        "duration",
                    ]
                )
        self.assertEqual(search.call_args.kwargs["airlines"], ("IB", "I2"))
        self.assertEqual(search.call_args.kwargs["exclude_airlines"], ("FR", "RK"))
        self.assertEqual(search.call_args.kwargs["depart_window"], (7 * 60, 12 * 60 + 59))
        self.assertEqual(search.call_args.kwargs["sort"], "duration")

    def test_alliance_flags_reach_the_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(
                    [
                        "flights",
                        ROUTE,
                        "--alliance",
                        "oneworld",
                        "--exclude-alliance",
                        "star",
                    ]
                )
        self.assertEqual(search.call_args.kwargs["alliances"], ("oneworld",))
        self.assertEqual(search.call_args.kwargs["exclude_alliances"], ("star",))

    def test_fetch_flag_reaches_the_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(["flights", ROUTE, "--fetch", "sweep"])
        self.assertEqual(search.call_args.kwargs["fetch"], "sweep")

    def test_fetch_defaults_to_auto(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                main(["flights", ROUTE])
        self.assertEqual(search.call_args.kwargs["fetch"], "auto")

    def test_trip_rt_and_multi_reject_bad_grammar(self) -> None:
        cases = (
            ["flights", "--trip", "rt", "JFK-LHR:2026-09-01"],
            ["flights", "--trip", "multi", "JFK-LHR:2026-09-01"],
        )
        for argv in cases:
            with self.subTest(argv=argv):
                stderr = io.StringIO()
                with patch("viajante.cli.search_flights") as search:
                    with redirect_stderr(stderr):
                        code = main(argv)
                self.assertEqual(code, 1)
                self.assertTrue(stderr.getvalue().startswith("error:"))
                search.assert_not_called()

    def test_trip_round_trip_alias_reaches_search(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                code = main(
                    [
                        "flights",
                        "--trip",
                        "round-trip",
                        RT_ROUTE,
                        "--fetch",
                        "sweep",
                    ]
                )
        self.assertEqual(code, 0)
        self.assertEqual(type(search.call_args.args[0][0]).__name__, "RoundTrip")

    def test_trip_rt_reaches_search_as_one_package(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                code = main(["flights", "--trip", "rt", RT_ROUTE, "--fetch", "sweep"])
        self.assertEqual(code, 0)
        trips = search.call_args.args[0]
        self.assertEqual(len(trips), 1)
        self.assertEqual(type(trips[0]).__name__, "RoundTrip")

    def test_trip_one_way_keeps_rt_sugar(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                code = main(["flights", "--trip", "one-way", RT_ROUTE, "--currency", "USD"])
        self.assertEqual(code, 0)
        self.assertEqual(len(search.call_args.args[0]), 2)

    def test_rt_sugar_builds_return_leg(self) -> None:
        with patch("viajante.cli.search_flights", return_value=_report()) as search:
            with patch("viajante.cli._print_report"):
                code = main(["flights", RT_ROUTE, "--currency", "USD"])
        self.assertEqual(code, 0)
        queries = search.call_args.args[0]
        self.assertEqual(len(queries), 2)
        self.assertEqual(queries[0].origin, "LAX")
        self.assertEqual(queries[0].destination, "NRT")
        self.assertEqual(queries[0].departure_date, FUTURE_DATE)
        self.assertEqual(queries[1].origin, "NRT")
        self.assertEqual(queries[1].destination, "LAX")
        self.assertEqual(queries[1].departure_date, FUTURE_DATE + timedelta(days=3))

    def test_best_pair_line_uses_sort_key(self) -> None:
        outbound = FlightQuery("LAX", "NRT", date(2026, 10, 9), max_stops=1)
        inbound = FlightQuery("NRT", "LAX", date(2026, 10, 12), max_stops=1)
        report = SearchReport(
            searched_at=SEARCHED_AT,
            currency="USD",
            queries=(
                QuerySuccess(
                    query=outbound,
                    raw_count=1,
                    eligible_count=1,
                    offers=(
                        _offer(
                            airline="Ryanair",
                            price=75.0,
                            baggage_buffer=70,
                            needs_bag_verify=True,
                        ),
                    ),
                ),
                QuerySuccess(
                    query=inbound,
                    raw_count=1,
                    eligible_count=1,
                    offers=(_offer(airline="TAP", price=80.0),),
                ),
            ),
        )
        ranked = _rendered(report, sort="ranked")
        self.assertIn("Best pair (ranked):", ranked)
        self.assertIn("LAX->NRT 145 USD ranked", ranked)
        self.assertIn("NRT->LAX 80 USD ranked", ranked)
        self.assertIn("= 225 USD", ranked)
        fare = _rendered(report, sort="fare")
        self.assertIn("Best pair (fare):", fare)
        self.assertIn("LAX->NRT 75 USD fare", fare)
        self.assertIn("= 155 USD", fare)

    def test_best_pair_only_sums_two_one_ways(self) -> None:
        one = FlightQuery("JFK", "LHR", date(2027, 3, 15))
        multi = MultiCity(
            (
                FlightLeg("LHR", "NRT", date(2027, 3, 20)),
                FlightLeg("NRT", "SIN", date(2027, 3, 24)),
            )
        )
        packaged = RoundTrip("LHR", "JFK", date(2027, 4, 1), date(2027, 4, 8))
        back = FlightQuery("JFK", "LHR", date(2027, 4, 1))
        for queries in (
            (
                QuerySuccess(query=one, raw_count=1, eligible_count=1, offers=(_offer(),)),
                QuerySuccess(query=multi, raw_count=1, eligible_count=1, offers=(_offer(),)),
            ),
            (
                QuerySuccess(query=packaged, raw_count=1, eligible_count=1, offers=(_offer(),)),
                QuerySuccess(query=back, raw_count=1, eligible_count=1, offers=(_offer(),)),
            ),
        ):
            printed = _rendered(
                SearchReport(searched_at=SEARCHED_AT, currency="USD", queries=queries)
            )
            self.assertNotIn("Best pair", printed)
            self.assertIn("JFK", printed)

    def test_best_pair_does_not_sum_fares_for_a_time_sort(self) -> None:
        outbound = FlightQuery("LAX", "NRT", date(2026, 10, 9), max_stops=1)
        inbound = FlightQuery("NRT", "LAX", date(2026, 10, 12), max_stops=1)
        report = SearchReport(
            searched_at=SEARCHED_AT,
            currency="USD",
            queries=(
                QuerySuccess(
                    query=outbound, raw_count=1, eligible_count=1, offers=(_offer(price=75.0),)
                ),
                QuerySuccess(
                    query=inbound, raw_count=1, eligible_count=1, offers=(_offer(price=80.0),)
                ),
            ),
        )
        for sort in ("duration", "departure", "arrival"):
            self.assertNotIn("Best pair", _rendered(report, sort=sort))
        self.assertIn("Best pair (fare)", _rendered(report, sort="price"))

    def test_flights_help_preserves_examples_epilog(self) -> None:
        buffer = io.StringIO()
        with patch("sys.stdout", buffer):
            code = main(["flights", "--help"])
        self.assertEqual(code, 0)
        help_text = buffer.getvalue()
        self.assertIn("Examples:", help_text)
        self.assertIn("viajante flights JFK-LHR", help_text)
        self.assertIn("JFK-NRT:2027-04-09:2027-04-20", help_text)
        self.assertIn("--trip", help_text)
        self.assertIn("--sort", help_text)
        self.assertIn("--fetch", help_text)
        self.assertIn("--fetch sweep", help_text)
        self.assertIn("--proxy", help_text)
        self.assertIn("--max-layover", help_text)
        self.assertIn("--min-layover", help_text)
        self.assertIn("--via", help_text)
        self.assertIn("--exclude-via", help_text)
        self.assertIn("--no-overnight", help_text)
        self.assertIn("--require-overnight", help_text)
        self.assertIn("--exclude-airports", help_text)
        self.assertIn("--include-airports", help_text)
        self.assertNotIn("--exclude-regions", help_text)
        self.assertIn("--max-duration", help_text)
        self.assertIn("--airlines", help_text)
        self.assertIn("--exclude-airlines", help_text)
        self.assertIn("--alliance", help_text)
        self.assertIn("--exclude-alliance", help_text)
        self.assertIn("--depart-window", help_text)
        self.assertIn("--arrive-before", help_text)
        self.assertIn("--depart-after", help_text)
        self.assertIn("--bags", help_text)
        self.assertIn("--carry-on", help_text)
        self.assertIn("--price-cap", help_text)
        self.assertIn("--nearby", help_text)
        self.assertIn("duration", help_text)
        self.assertIn("departure", help_text)
        self.assertIn("06:00-20:00", help_text)

    def test_root_help_preserves_flight_examples_and_lists_subcommands(self) -> None:
        buffer = io.StringIO()
        with patch("sys.stdout", buffer):
            code = main(["--help"])
        self.assertEqual(code, 0)
        help_text = buffer.getvalue()
        self.assertIn("flights", help_text)
        self.assertIn("hotels", help_text)
        self.assertIn("trip", help_text)
        self.assertIn("dates", help_text)
        self.assertIn("flex", help_text)
        self.assertIn("explore", help_text)
        self.assertIn("airports", help_text)
        self.assertIn("hidden-city", help_text)
        self.assertIn("awards", help_text)
        self.assertIn("points", help_text)
        self.assertIn("bench", help_text)
        self.assertIn("Examples:", help_text)
        self.assertIn("viajante flights JFK-LHR", help_text)


def _sample_hotel_report(
    *,
    offers: tuple[HotelOffer, ...] = (),
    raw_count: int = 5,
    eligible_count: int = 3,
    currency: str = "EUR",
) -> HotelSearchReport:
    query = HotelQuery("Prague", date(2026, 12, 4), date(2026, 12, 7))
    applied = AppliedHotelFilters(chips=("fc=2",), url="https://example.test")
    return HotelSearchReport(
        searched_at=datetime(2026, 8, 10, 9, 0, 0),
        currency=currency,
        queries=(
            HotelQuerySuccess(
                query=query,
                applied=applied,
                raw_count=raw_count,
                eligible_count=eligible_count,
                offers=offers,
            ),
        ),
    )


def _sample_hotel_offer(*, total_price: str = "420 €") -> HotelOffer:
    return HotelOffer(
        title="Old Town Apartment",
        address="Prague 1, Czech Republic",
        total_price_text=total_price,
        total_price=420.0,
        rating="8.9",
        rating_score=8.9,
        details="Free cancellation · Entire home",
        cancellation_evidence=CancellationEvidence.FREE,
        property_type_evidence=PropertyTypeEvidence.ENTIRE_HOME,
        lodging_kind=LodgingKind.ENTIRE_HOME,
        bedrooms=2,
        bathrooms=1,
        beds=2,
        link="https://www.booking.com/hotel/example.html",
    )


class PublicApiTests(unittest.TestCase):
    def test_exports_hotel_api(self) -> None:
        for name in (
            "FlightQuery",
            "SearchReport",
            "get_flights",
            "search_flights",
            "HotelQuery",
            "HotelSearchReport",
            "CancellationEvidence",
            "PropertyTypeEvidence",
            "search_hotels",
            "search_trip",
            "search_dates",
            "search_flex",
            "search_explore",
            "lookup_airports",
            "search_hidden_city",
            "compare_award",
            "SearchError",
            "SearchErrorCode",
            "QueryFailure",
            "QuerySuccess",
            "ItineraryValidationReport",
            "validate_itinerary",
        ):
            self.assertTrue(hasattr(viajante, name), msg=name)
        self.assertEqual(
            set(viajante.__all__),
            {
                "AwardCompareReport",
                "AwardOffer",
                "CancellationEvidence",
                "ConstraintCheck",
                "DateCalendarReport",
                "EvidenceCompleteness",
                "ExploreReport",
                "FlexSearchReport",
                "FlightLeg",
                "FlightQuery",
                "HiddenCityReport",
                "HotelQuery",
                "HotelSearchReport",
                "ItineraryValidationReport",
                "MultiCity",
                "OfferEvidence",
                "PointsBalance",
                "PropertyTypeEvidence",
                "QueryFailure",
                "QuerySuccess",
                "RoundTrip",
                "SearchCoverage",
                "SearchError",
                "SearchErrorCode",
                "SearchReport",
                "Trip",
                "TripSearchReport",
                "compare_award",
                "get_flights",
                "get_hotel_details",
                "load_award_offer",
                "lookup_airports",
                "search_dates",
                "search_explore",
                "search_flex",
                "search_flights",
                "search_hidden_city",
                "search_hotels",
                "search_trip",
                "transfer_paths",
                "validate_itinerary",
            },
        )


class HotelCliTests(unittest.TestCase):
    def test_hotels_help_returns_zero_without_search(self) -> None:
        with patch("viajante.cli.search_hotels") as search:
            code = main(["hotels", "--help"])
            self.assertEqual(code, 0)
            search.assert_not_called()

    def test_default_hotel_source_and_booking_only_options(self) -> None:
        base = ["hotels", "Prague", "2026-12-04", "2026-12-07", "--currency", "CZK"]
        for options, provider in [
            ([], "google"),
            (["--compare-cancellation"], "booking"),
            (["--min-rating", "8"], "booking"),
            (["--source", "booking"], "booking"),
        ]:
            with patch("viajante.cli.search_hotels", return_value=_sample_hotel_report()) as run:
                with patch("viajante.cli._print_hotel_report"):
                    self.assertEqual(main(base + options), 0)
                self.assertEqual(run.call_args.kwargs["source"], provider)

    def test_valid_args_build_exact_hotel_query(self) -> None:
        with patch("viajante.cli.search_hotels", return_value=_sample_hotel_report()) as search:
            with patch("viajante.cli._print_hotel_report"):
                code = main(
                    [
                        "hotels",
                        "Prague",
                        "2026-12-04",
                        "2026-12-07",
                        "--currency",
                        "CZK",
                        "--adults",
                        "2",
                        "--rooms",
                        "1",
                        "--top",
                        "5",
                        "--min-rating",
                        "8.0",
                        "--entire-home",
                    ]
                )
                self.assertEqual(code, 0)
                search.assert_called_once()
                queries, kwargs = search.call_args
                self.assertEqual(kwargs["top"], 5)
                self.assertEqual(kwargs["currency"], "CZK")
                self.assertTrue(callable(kwargs["progress"]))
                self.assertEqual(len(queries[0]), 1)
                query = queries[0][0]
                self.assertEqual(
                    query,
                    HotelQuery(
                        location="Prague",
                        check_in=date(2026, 12, 4),
                        check_out=date(2026, 12, 7),
                        adults=2,
                        rooms=1,
                        min_rating=8.0,
                        entire_home=True,
                        free_cancellation=True,
                    ),
                )

    def test_google_hotel_filter_flags_build_the_query(self) -> None:
        with patch("viajante.cli.search_hotels", return_value=_sample_hotel_report()) as search:
            with patch("viajante.cli._print_hotel_report"):
                code = main(
                    [
                        "hotels",
                        "Prague",
                        "2026-12-04",
                        "2026-12-07",
                        "--currency",
                        "EUR",
                        "--source",
                        "google",
                        "--amenities",
                        "pool,spa",
                        "--star-classes",
                        "4,5",
                        "--property-types",
                        "hotel,spa_hotel",
                        "--min-nightly-price",
                        "50",
                        "--max-nightly-price",
                        "250",
                    ]
                )
        self.assertEqual(code, 0)
        query = search.call_args[0][0][0]
        self.assertEqual(query.amenities, ("pool", "spa"))
        self.assertEqual(query.star_classes, (4, 5))
        self.assertEqual(query.property_types, ("hotel", "spa_hotel"))
        self.assertEqual((query.min_nightly_price, query.max_nightly_price), (50.0, 250.0))
        with patch("viajante.cli.search_hotels") as search:
            code = main(
                [
                    "hotels",
                    "Prague",
                    "2026-12-04",
                    "2026-12-07",
                    "--currency",
                    "EUR",
                    "--star-classes",
                    "four",
                ]
            )
        self.assertEqual(code, 1)
        search.assert_not_called()

    def test_compare_cancellation_builds_two_queries(self) -> None:
        with patch("viajante.cli.search_hotels", return_value=_sample_hotel_report()) as search:
            with patch("viajante.cli._print_hotel_report"):
                code = main(
                    [
                        "hotels",
                        "Prague",
                        "2026-12-04",
                        "2026-12-07",
                        "--currency",
                        "CZK",
                        "--compare-cancellation",
                    ]
                )
                self.assertEqual(code, 0)
                queries = search.call_args[0][0]
                self.assertEqual(len(queries), 2)
                self.assertTrue(queries[0].free_cancellation)
                self.assertFalse(queries[1].free_cancellation)
                self.assertEqual(queries[0].location, queries[1].location)
                self.assertEqual(queries[0].check_in, queries[1].check_in)

    def test_join_cancellation_rows_matches_by_normalized_identity(self) -> None:
        free = _sample_hotel_offer()
        open_match = HotelOffer(
            title="  Old Town Apartment ",
            address="Prague 1,   Czech Republic",
            total_price_text="380 €",
            total_price=380.0,
            rating="8.9",
            rating_score=8.9,
            details="Non-refundable",
            cancellation_evidence=CancellationEvidence.NON_REFUNDABLE,
            property_type_evidence=PropertyTypeEvidence.ENTIRE_HOME,
            lodging_kind=LodgingKind.ENTIRE_HOME,
            bedrooms=2,
            bathrooms=1,
            beds=2,
            link=None,
        )
        open_only = HotelOffer(
            title="Other Stay",
            address="Prague 2",
            total_price_text="200 €",
            total_price=200.0,
            rating=None,
            rating_score=None,
            details="",
            cancellation_evidence=CancellationEvidence.UNKNOWN,
            property_type_evidence=PropertyTypeEvidence.UNKNOWN,
            lodging_kind=LodgingKind.UNKNOWN,
            bedrooms=None,
            bathrooms=None,
            beds=None,
            link=None,
        )
        rows = _join_cancellation_rows((free,), (open_match, open_only))
        self.assertEqual(len(rows), 2)
        first = rows[0]
        self.assertEqual(first[0].title, "Other Stay")
        self.assertIsNone(first[1])
        self.assertIsNotNone(first[2])
        matched = rows[1]
        self.assertIsNotNone(matched[1])
        self.assertIsNotNone(matched[2])
        assert matched[2] is not None
        self.assertEqual(matched[2].total_price, 380.0)

    def test_compare_output_prints_join_when_both_succeed(self) -> None:
        free_query = HotelQuery("Prague", date(2026, 12, 4), date(2026, 12, 7))
        open_query = HotelQuery(
            "Prague",
            date(2026, 12, 4),
            date(2026, 12, 7),
            free_cancellation=False,
        )
        applied_free = AppliedHotelFilters(chips=("fc=2",), url="https://example.test")
        applied_open = AppliedHotelFilters(chips=(), url="https://example.test")
        free_offer = _sample_hotel_offer()
        open_offer = HotelOffer(
            title="Old Town Apartment",
            address="Prague 1, Czech Republic",
            total_price_text="380 €",
            total_price=380.0,
            rating="8.9",
            rating_score=8.9,
            details="Non-refundable",
            cancellation_evidence=CancellationEvidence.NON_REFUNDABLE,
            property_type_evidence=PropertyTypeEvidence.ENTIRE_HOME,
            lodging_kind=LodgingKind.ENTIRE_HOME,
            bedrooms=2,
            bathrooms=1,
            beds=2,
            link=None,
        )
        report = HotelSearchReport(
            searched_at=datetime(2026, 8, 10, 9, 0, 0),
            queries=(
                HotelQuerySuccess(
                    query=free_query,
                    applied=applied_free,
                    raw_count=1,
                    eligible_count=1,
                    offers=(free_offer,),
                ),
                HotelQuerySuccess(
                    query=open_query,
                    applied=applied_open,
                    raw_count=1,
                    eligible_count=1,
                    offers=(open_offer,),
                ),
            ),
            currency="EUR",
        )
        with patch("viajante.cli.search_hotels", return_value=report):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(
                    [
                        "hotels",
                        "Prague",
                        "2026-12-04",
                        "2026-12-07",
                        "--currency",
                        "CZK",
                        "--compare-cancellation",
                    ]
                )
            self.assertEqual(code, 0)
            output = buffer.getvalue().casefold()
            self.assertIn("cancellation compare", output)
            self.assertIn("free cancel 420 €", output)
            self.assertIn("no free cancel 380 €", output)
            self.assertIn("delta 40 €", output)
            self.assertIn("lodging: entire home", output)

    def test_compare_output_skips_join_when_one_query_fails(self) -> None:
        free_query = HotelQuery("Prague", date(2026, 12, 4), date(2026, 12, 7))
        open_query = HotelQuery(
            "Prague",
            date(2026, 12, 4),
            date(2026, 12, 7),
            free_cancellation=False,
        )
        applied = AppliedHotelFilters(chips=("fc=2",), url="https://example.test")
        report = HotelSearchReport(
            searched_at=datetime(2026, 8, 10, 9, 0, 0),
            queries=(
                HotelQuerySuccess(
                    query=free_query,
                    applied=applied,
                    raw_count=1,
                    eligible_count=1,
                    offers=(_sample_hotel_offer(),),
                ),
                HotelQueryFailure(
                    query=open_query,
                    applied=AppliedHotelFilters(chips=(), url="https://example.test"),
                    error=SearchError(
                        SearchErrorCode.FETCH_FAILED,
                        "Booking.com hotel search failed after 3 attempts.",
                    ),
                ),
            ),
            currency="EUR",
        )
        with patch("viajante.cli.search_hotels", return_value=report):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(
                    [
                        "hotels",
                        "Prague",
                        "2026-12-04",
                        "2026-12-07",
                        "--currency",
                        "CZK",
                        "--compare-cancellation",
                    ]
                )
            self.assertEqual(code, 3)
            output = buffer.getvalue().casefold()
            self.assertNotIn("cancellation compare", output)
            self.assertIn("error:", output)

    def test_compare_cancellation_rejects_allow_non_refundable(self) -> None:
        with patch("viajante.cli.search_hotels") as search:
            code = main(
                [
                    "hotels",
                    "Prague",
                    "2026-12-04",
                    "2026-12-07",
                    "--currency",
                    "CZK",
                    "--compare-cancellation",
                    "--allow-non-refundable",
                ]
            )
            self.assertEqual(code, 1)
            search.assert_not_called()

    def test_allow_non_refundable_flips_cancellation_only(self) -> None:
        with patch("viajante.cli.search_hotels", return_value=_sample_hotel_report()) as search:
            with patch("viajante.cli._print_hotel_report"):
                main(
                    [
                        "hotels",
                        "Prague",
                        "2026-12-04",
                        "2026-12-07",
                        "--currency",
                        "CZK",
                        "--allow-non-refundable",
                    ]
                )
                query = search.call_args[0][0][0]
                self.assertFalse(query.free_cancellation)
                self.assertFalse(query.entire_home)
                self.assertIsNone(query.min_rating)

    def test_google_source_reaches_search(self) -> None:
        with patch("viajante.cli.search_hotels", return_value=_sample_hotel_report()) as search:
            with patch("viajante.cli._print_hotel_report"):
                code = main(
                    [
                        "hotels",
                        "Prague",
                        "2026-12-04",
                        "2026-12-07",
                        "--currency",
                        "CZK",
                        "--source",
                        "google",
                    ]
                )
        self.assertEqual(code, 0)
        self.assertEqual(search.call_args.kwargs["source"], "google")

    def test_google_source_rejects_compare_cancellation(self) -> None:
        with patch("viajante.cli.search_hotels") as search:
            code = main(
                [
                    "hotels",
                    "Prague",
                    "2026-12-04",
                    "2026-12-07",
                    "--currency",
                    "CZK",
                    "--source",
                    "google",
                    "--compare-cancellation",
                ]
            )
        self.assertEqual(code, 1)
        search.assert_not_called()

    def test_google_source_rejects_min_rating_above_five(self) -> None:
        with patch("viajante.cli.search_hotels") as search:
            code = main(
                [
                    "hotels",
                    "Prague",
                    "2026-12-04",
                    "2026-12-07",
                    "--currency",
                    "CZK",
                    "--source",
                    "google",
                    "--min-rating",
                    "8.5",
                ]
            )
        self.assertEqual(code, 1)
        search.assert_not_called()

    def test_validation_before_search(self) -> None:
        cases = [
            ["hotels", "Prague", "not-a-date", "2026-12-07"],
            ["hotels", "Prague", "2026-12-07", "2026-12-04"],
            ["hotels", "Prague", "2026-12-04", "2026-12-04"],
            ["hotels", "   ", "2026-12-04", "2026-12-07"],
            ["hotels", "Prague", "2026-12-04", "2026-12-07", "--adults", "0"],
            ["hotels", "Prague", "2026-12-04", "2026-12-07", "--rooms", "0"],
            ["hotels", "Prague", "2026-12-04", "2026-12-07", "--top", "0"],
            ["hotels", "Prague", "2026-12-04", "2026-12-07", "--min-rating", "11"],
            ["hotels", "Prague", "2026-12-04", "2026-12-07", "--min-rating", "-1"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                with patch("viajante.cli.search_hotels") as search:
                    self.assertEqual(main(argv), 1)
                    search.assert_not_called()

    def test_child_ages_forward_and_validate(self) -> None:
        report = _sample_hotel_report(offers=(_sample_hotel_offer(),))
        with patch("viajante.cli.search_hotels", return_value=report) as search:
            with redirect_stdout(io.StringIO()):
                code = main(
                    [
                        "hotels",
                        "Prague",
                        "2026-12-04",
                        "2026-12-07",
                        "--currency",
                        "EUR",
                        "--source",
                        "google",
                        "--child-ages",
                        "1,7",
                    ]
                )
        self.assertEqual(code, 0)
        self.assertEqual(search.call_args.args[0][0].child_ages, (1, 7))
        for bad in ("18", "x", "1,,7", ""):
            with patch("viajante.cli.search_hotels") as search:
                self.assertEqual(
                    main(
                        [
                            "hotels",
                            "Prague",
                            "2026-12-04",
                            "2026-12-07",
                            "--currency",
                            "EUR",
                            "--child-ages",
                            bad,
                        ]
                    ),
                    1,
                )
                search.assert_not_called()

    def test_entire_home_help_is_strict_filter_wording(self) -> None:
        buffer = io.StringIO()
        with patch("sys.stdout", buffer):
            code = main(["hotels", "--help"])
        self.assertEqual(code, 0)
        help_text = buffer.getvalue().casefold()
        self.assertNotIn("prefer entire", help_text)
        self.assertIn("entire home", help_text)
        self.assertIn("unknown", help_text)
        self.assertIn("compare-cancellation", help_text)
        self.assertNotIn("--proxy", buffer.getvalue())

    def test_default_filter_gloss_and_booking_chips(self) -> None:
        report = _sample_hotel_report(offers=(_sample_hotel_offer(),))
        with patch("viajante.cli.search_hotels", return_value=report):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                main(["hotels", "Prague", "2026-12-04", "2026-12-07", "--currency", "CZK"])
            output = buffer.getvalue()
            lowered = output.casefold()
            self.assertIn("free cancellation required", lowered)
            self.assertIn("booking chips: fc=2", lowered)

    def test_non_refundable_opt_out_filter_gloss(self) -> None:
        query = HotelQuery(
            "Prague",
            date(2026, 12, 4),
            date(2026, 12, 7),
            free_cancellation=False,
        )
        applied = AppliedHotelFilters(chips=(), url="https://example.test")
        report = HotelSearchReport(
            searched_at=datetime(2026, 8, 10, 9, 0, 0),
            queries=(
                HotelQuerySuccess(
                    query=query,
                    applied=applied,
                    raw_count=1,
                    eligible_count=1,
                    offers=(_sample_hotel_offer(),),
                ),
            ),
            currency="EUR",
        )
        with patch("viajante.cli.search_hotels", return_value=report):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                main(
                    [
                        "hotels",
                        "Prague",
                        "2026-12-04",
                        "2026-12-07",
                        "--currency",
                        "CZK",
                        "--allow-non-refundable",
                    ]
                )
            output = buffer.getvalue().casefold()
            self.assertIn("non-refundable rates allowed", output)
            self.assertIn("booking chips: (none)", output)

    def test_success_output_contract(self) -> None:
        report = _sample_hotel_report(
            offers=(_sample_hotel_offer(total_price="419,50 €"),),
        )
        with patch("viajante.cli.search_hotels", return_value=report):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(["hotels", "Prague", "2026-12-04", "2026-12-07", "--currency", "CZK"])
            self.assertEqual(code, 0)
            output = buffer.getvalue()
            self.assertIn("Prague", output)
            self.assertIn("2026-12-04", output)
            self.assertIn("2026-12-07", output)
            self.assertIn("3 night", output)
            self.assertIn("free cancellation required", output.casefold())
            self.assertIn("booking chips: fc=2", output.casefold())
            self.assertIn("420 € total stay", output)
            self.assertIn("rating 8.9", output)
            self.assertIn("Old Town Apartment", output)
            self.assertIn("Prague 1, Czech Republic", output)
            self.assertIn("cancellation: free", output.casefold())
            self.assertIn("lodging: entire home", output.casefold())
            self.assertIn("2 bedrooms, 1 bathroom, 2 beds", output.casefold())
            self.assertNotIn("fabuloso", output.casefold())
            self.assertIn("raw cards: 5", output.casefold())
            self.assertIn("eligible: 3", output.casefold())
            self.assertIn("shown: 1", output.casefold())
            self.assertIn("booking.com", output.casefold())

    def test_non_eur_hotel_currency_does_not_print_euro_glyph(self) -> None:
        report = _sample_hotel_report(
            offers=(_sample_hotel_offer(),),
            currency="CZK",
        )
        with patch("viajante.cli.search_hotels", return_value=report):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(["hotels", "Prague", "2026-12-04", "2026-12-07", "--currency", "CZK"])
            self.assertEqual(code, 0)
            output = buffer.getvalue()
            self.assertIn("420 CZK total stay", output)
            self.assertNotIn("€", output)

    def test_entire_home_output_shows_property_evidence(self) -> None:
        query = HotelQuery(
            "Prague",
            date(2026, 12, 4),
            date(2026, 12, 7),
            entire_home=True,
        )
        applied = AppliedHotelFilters(
            chips=("fc=2", "privacy_type=3", "ht_id=201"),
            url="https://example.test",
        )
        report = HotelSearchReport(
            searched_at=datetime(2026, 8, 10, 9, 0, 0),
            queries=(
                HotelQuerySuccess(
                    query=query,
                    applied=applied,
                    raw_count=5,
                    eligible_count=3,
                    offers=(_sample_hotel_offer(),),
                ),
            ),
            currency="EUR",
        )
        with patch("viajante.cli.search_hotels", return_value=report):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                main(
                    [
                        "hotels",
                        "Prague",
                        "2026-12-04",
                        "2026-12-07",
                        "--currency",
                        "CZK",
                        "--entire-home",
                    ]
                )
            output = buffer.getvalue().casefold()
            self.assertIn("entire homes/apartments required", output)
            self.assertIn("lodging: entire home", output)
            self.assertIn("booking chips:", output)

    def test_silent_cancellation_when_fc_filter_applied(self) -> None:
        silent = HotelOffer(
            title="Quiet Stay",
            address="Prague 1",
            total_price_text="200 €",
            total_price=200.0,
            rating="8,7 Fabuloso",
            rating_score=8.7,
            details="Wifi",
            cancellation_evidence=CancellationEvidence.UNKNOWN,
            property_type_evidence=PropertyTypeEvidence.UNKNOWN,
            lodging_kind=LodgingKind.UNKNOWN,
            bedrooms=None,
            bathrooms=None,
            beds=None,
            link=None,
        )
        report = _sample_hotel_report(offers=(silent,))
        with patch("viajante.cli.search_hotels", return_value=report):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                main(["hotels", "Prague", "2026-12-04", "2026-12-07", "--currency", "CZK"])
            output = buffer.getvalue().casefold()
            self.assertIn("rating 8.7", output)
            self.assertNotIn("fabuloso", output)
            self.assertIn("filter applied; card silent", output)
            self.assertNotIn("cancellation: unknown", output)

    def test_empty_success_output(self) -> None:
        report = _sample_hotel_report(offers=(), raw_count=2, eligible_count=0)
        with patch("viajante.cli.search_hotels", return_value=report):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(["hotels", "Prague", "2026-12-04", "2026-12-07", "--currency", "CZK"])
            self.assertEqual(code, 0)
            output = buffer.getvalue()
            self.assertIn("(no eligible stays)", output)
            self.assertIn("shown: 0", output.casefold())

    def test_failure_output_and_exit_code(self) -> None:
        query = HotelQuery("Prague", date(2026, 12, 4), date(2026, 12, 7))
        applied = AppliedHotelFilters(chips=("fc=2",), url="https://example.test")
        report = HotelSearchReport(
            searched_at=datetime(2026, 8, 10, 9, 0, 0),
            queries=(
                HotelQueryFailure(
                    query=query,
                    applied=applied,
                    error=SearchError(
                        SearchErrorCode.FETCH_FAILED,
                        "Booking.com hotel search failed after 3 attempts.",
                    ),
                ),
            ),
            currency="EUR",
        )
        with patch("viajante.cli.search_hotels", return_value=report):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(["hotels", "Prague", "2026-12-04", "2026-12-07", "--currency", "CZK"])
            self.assertEqual(code, 2)
            output = buffer.getvalue()
            self.assertIn("ERROR:", output)
            self.assertIn("free cancellation required", output.casefold())
            self.assertIn("booking chips: fc=2", output.casefold())
            self.assertNotIn("verify the final total stay", output.casefold())

    def test_save_only_when_requested(self) -> None:
        with patch("viajante.cli.search_hotels", return_value=_sample_hotel_report()):
            with patch("viajante.cli.write_json_atomic") as writer:
                main(["hotels", "Prague", "2026-12-04", "2026-12-07", "--currency", "CZK"])
                writer.assert_not_called()

    def test_atomic_save(self) -> None:
        with patch("viajante.cli.search_hotels", return_value=_sample_hotel_report()):
            with patch(
                "viajante.cli.write_json_atomic",
                wraps=write_json_atomic,
            ) as writer:
                with tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp) / "out.json"
                    code = main(
                        [
                            "hotels",
                            "Prague",
                            "2026-12-04",
                            "2026-12-07",
                            "--currency",
                            "CZK",
                            "--save",
                            str(out),
                        ]
                    )
                    self.assertEqual(code, 0)
                    writer.assert_called_once()
                    self.assertTrue(out.exists())
                    data = json.loads(out.read_text(encoding="utf-8"))
                    self.assertEqual(data["schema_version"], 2)
                    self.assertEqual(data["price_basis"], "total_stay")

    def test_hotel_rooms_city_help_names_the_qualifier(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["hotel-rooms", "--help"])
        self.assertEqual(code, 0)
        self.assertIn("Paris, FR", out.getvalue())
        self.assertIn("UK is GB", out.getvalue())

    def test_hotel_rooms_bad_date_names_the_field(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            code = main(["hotel-rooms", "15 March", "2027-03-20", "--hotel-id", "1"])
        self.assertEqual(code, 1)
        self.assertIn("check-in", err.getvalue())
        self.assertIn("YYYY-MM-DD", err.getvalue())
        err = io.StringIO()
        with redirect_stderr(err):
            code = main(
                ["hotel-rooms", "2027-03-15", "next-friday", "--name", "Inn", "--city", "Lisbon"]
            )
        self.assertEqual(code, 1)
        text = err.getvalue()
        self.assertIn("check-out", text)
        self.assertIn("YYYY-MM-DD", text)


class TripCliTests(unittest.TestCase):
    return_date = FUTURE_DATE + timedelta(days=4)
    route = f"SIN-MEL:{FUTURE_DATE.isoformat()}:{return_date.isoformat()}"

    def test_trip_help_returns_zero_without_search(self) -> None:
        with patch("viajante.cli.search_trip") as search:
            buffer = io.StringIO()
            with patch("sys.stdout", buffer):
                code = main(["trip", "--help"])
            self.assertEqual(code, 0)
            search.assert_not_called()
            text = buffer.getvalue()
            self.assertIn("--hotel", text)
            self.assertIn("total stay", text)

    def test_trip_prints_owned_fare_stay_and_sum(self) -> None:
        flights = SearchReport(
            searched_at=SEARCHED_AT,
            currency="SGD",
            fetch_backend="sweep",
            fetch_ms=10,
            queries=(
                QuerySuccess(
                    query=RoundTrip(
                        "SIN", "MEL", FUTURE_DATE, FUTURE_DATE + timedelta(days=4), adults=2
                    ),
                    raw_count=1,
                    eligible_count=1,
                    offers=(_offer(price=412, baggage_buffer=0),),
                ),
            ),
        )
        stay = HotelOffer(
            title="Southbank Stay",
            address="Melbourne",
            total_price_text="246 SGD",
            total_price=246.0,
            rating="8.9",
            rating_score=8.9,
            details="Free cancellation",
            cancellation_evidence=CancellationEvidence.FREE,
            property_type_evidence=PropertyTypeEvidence.ENTIRE_HOME,
            lodging_kind=LodgingKind.ENTIRE_HOME,
            bedrooms=1,
            bathrooms=1,
            beds=1,
            link=None,
        )
        hotels = HotelSearchReport(
            searched_at=SEARCHED_AT,
            currency="SGD",
            fetch_backend="google",
            fetch_ms=8,
            provider="google-hotels",
            queries=(
                HotelQuerySuccess(
                    query=HotelQuery(
                        "Melbourne", FUTURE_DATE, FUTURE_DATE + timedelta(days=4), adults=2
                    ),
                    applied=AppliedHotelFilters(chips=(), url="https://example.test"),
                    raw_count=1,
                    eligible_count=1,
                    offers=(stay,),
                ),
            ),
        )
        report = TripSearchReport(
            searched_at=SEARCHED_AT,
            currency="SGD",
            flights=flights,
            hotels=hotels,
            trip_total=TripTotal(
                flight_fare=412.0,
                hotel_stay=246.0,
                total=658.0,
                nights=4,
            ),
            fetch_ms=18,
        )
        with patch("viajante.cli.search_trip", return_value=report) as search:
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(
                    [
                        "trip",
                        self.route,
                        "--hotel",
                        "Melbourne",
                        "--trip",
                        "rt",
                        "--adults",
                        "2",
                    ]
                )
        self.assertEqual(code, 0)
        search.assert_called_once()
        output = buffer.getvalue()
        self.assertIn("412 SGD fare", output)
        self.assertIn("246 SGD stay", output)
        self.assertIn("total stay", output)
        self.assertIn("= 658 SGD", output)
        trips = search.call_args.args[0]
        hotel_query = search.call_args.args[1]
        self.assertEqual(trips[0].adults, 2)
        self.assertEqual(hotel_query.adults, 2)
        self.assertEqual(hotel_query.location, "Melbourne")
        self.assertEqual(hotel_query.check_in, FUTURE_DATE)
        self.assertEqual(hotel_query.check_out, FUTURE_DATE + timedelta(days=4))
        self.assertEqual(search.call_args.kwargs["hotel_source"], "booking")

    def test_trip_omits_sum_when_total_missing(self) -> None:
        flights = SearchReport(
            searched_at=SEARCHED_AT,
            fetch_backend="sweep",
            queries=(
                QuerySuccess(
                    query=RoundTrip("SIN", "MEL", FUTURE_DATE, FUTURE_DATE + timedelta(days=4)),
                    raw_count=1,
                    eligible_count=1,
                    offers=(_offer(price=412),),
                ),
            ),
            currency="EUR",
        )
        hotels = _sample_hotel_report()
        report = TripSearchReport(
            searched_at=SEARCHED_AT,
            flights=flights,
            hotels=hotels,
            trip_total=None,
            currency="EUR",
        )
        with patch("viajante.cli.search_trip", return_value=report):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(
                    [
                        "trip",
                        self.route,
                        "--hotel",
                        "Melbourne",
                        "--trip",
                        "rt",
                    ]
                )
        self.assertEqual(code, 0)
        self.assertNotIn("Trip total:", buffer.getvalue())

    def test_one_way_without_checkout_fails_before_search(self) -> None:
        with patch("viajante.cli.search_trip") as search:
            code = main(["trip", f"SIN-MEL:{FUTURE_DATE.isoformat()}", "--hotel", "Melbourne"])
        self.assertEqual(code, 1)
        search.assert_not_called()

    def test_trip_help_lists_owned_shop_filters(self) -> None:
        with patch("viajante.cli.search_trip") as search:
            buffer = io.StringIO()
            with patch("sys.stdout", buffer):
                code = main(["trip", "--help"])
        self.assertEqual(code, 0)
        search.assert_not_called()
        help_text = buffer.getvalue()
        self.assertIn("--bags", help_text)
        self.assertIn("--via", help_text)
        self.assertIn("--no-overnight", help_text)
        self.assertIn("--require-overnight", help_text)
        self.assertIn("--exclude-airports", help_text)
        self.assertIn("--include-airports", help_text)
        self.assertIn("--airlines", help_text)
        self.assertIn("--alliance", help_text)
        self.assertIn("--exclude-alliance", help_text)
        self.assertIn("--price-cap", help_text)
        self.assertIn("--nearby", help_text)
        self.assertIn("--max-layover", help_text)
        self.assertIn("--min-layover", help_text)
        self.assertIn("--max-duration", help_text)

    def test_trip_forwards_owned_shop_filters(self) -> None:
        with (
            patch("viajante.cli.search_trip") as search,
            patch("viajante.cli._print_report"),
            patch("viajante.cli._print_hotel_report"),
            patch("viajante.cli._print_trip_total"),
        ):
            search.return_value = TripSearchReport(
                searched_at=SEARCHED_AT,
                flights=_report(),
                hotels=_sample_hotel_report(),
                trip_total=None,
                currency="EUR",
            )
            code = main(
                [
                    "trip",
                    self.route,
                    "--hotel",
                    "Melbourne",
                    "--trip",
                    "rt",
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
                    "--price-cap",
                    "200",
                    "--arrive-before",
                    "10:00",
                    "--depart-after",
                    "18:00",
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
        self.assertEqual(kwargs["price_cap"], 200)
        self.assertEqual(kwargs["arrive_before"], 10 * 60)
        self.assertEqual(kwargs["depart_after"], 18 * 60)
        trip = search.call_args.args[0][0]
        self.assertEqual(trip.bags, 1)
        self.assertEqual(trip.carry_on, 1)
        self.assertEqual(trip.price_cap, 200)

    def test_trip_unnamed_shop_filters_stay_unset(self) -> None:
        with (
            patch("viajante.cli.search_trip") as search,
            patch("viajante.cli._print_report"),
            patch("viajante.cli._print_hotel_report"),
            patch("viajante.cli._print_trip_total"),
        ):
            search.return_value = TripSearchReport(
                searched_at=SEARCHED_AT,
                flights=_report(),
                hotels=_sample_hotel_report(),
                trip_total=None,
                currency="EUR",
            )
            code = main(
                [
                    "trip",
                    self.route,
                    "--hotel",
                    "Melbourne",
                    "--trip",
                    "rt",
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
        self.assertIsNone(kwargs["price_cap"])
        self.assertIsNone(kwargs["arrive_before"])
        self.assertIsNone(kwargs["depart_after"])
        trip = search.call_args.args[0][0]
        self.assertIsNone(trip.bags)
        self.assertIsNone(trip.carry_on)
        self.assertIsNone(trip.price_cap)

    def test_trip_nearby_expands_london_and_default_keeps_heathrow(self) -> None:
        back = FUTURE_DATE + timedelta(days=4)
        fake = TripSearchReport(
            searched_at=SEARCHED_AT,
            flights=_report(),
            hotels=_sample_hotel_report(),
            trip_total=None,
            currency="EUR",
        )
        with (
            patch("viajante.cli.search_trip", return_value=fake) as search,
            patch("viajante.cli._print_report"),
            patch("viajante.cli._print_hotel_report"),
            patch("viajante.cli._print_trip_total"),
        ):
            err = io.StringIO()
            with redirect_stderr(err):
                code = main(
                    [
                        "trip",
                        f"BOS-LHR:{FUTURE_DATE.isoformat()}:{back.isoformat()}",
                        "--hotel",
                        "London",
                        "--trip",
                        "rt",
                        "--nearby",
                    ]
                )
        self.assertEqual(code, 0)
        trips = search.call_args.args[0]
        dests = {trip.destination for trip in trips}
        self.assertGreater(len(trips), 1)
        self.assertEqual((trips[0].origin, trips[0].destination), ("BOS", "LHR"))
        self.assertTrue({"LHR", "LGW", "STN"} <= dests)
        self.assertIn("nearby London", err.getvalue())
        with (
            patch("viajante.cli.search_trip", return_value=fake) as search,
            patch("viajante.cli._print_report"),
            patch("viajante.cli._print_hotel_report"),
            patch("viajante.cli._print_trip_total"),
        ):
            code = main(
                [
                    "trip",
                    f"BOS-LHR:{FUTURE_DATE.isoformat()}:{back.isoformat()}",
                    "--hotel",
                    "London",
                    "--trip",
                    "rt",
                ]
            )
        self.assertEqual(code, 0)
        trips = search.call_args.args[0]
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0].destination, "LHR")
        self.assertIsNone(trips[0].nearby_label)


class IncompleteEvidencePrintTests(unittest.TestCase):
    def test_flight_date_and_flex_print_limits_already_on_the_result(self) -> None:
        unparsed = SearchError(
            code=SearchErrorCode.CARDS_UNPARSED,
            message="2 cards skipped",
            diagnostics={"seen": 4, "parsed": 2},
        )
        round_trip = SearchReport(
            searched_at=SEARCHED_AT,
            currency="USD",
            queries=(
                QuerySuccess(
                    query=RoundTrip("JFK", "LHR", date(2027, 3, 15), date(2027, 3, 22)),
                    raw_count=0,
                    eligible_count=0,
                    offers=(),
                    empty_reason="filtered_out",
                    scope_bound=True,
                    page_errors=(unparsed,),
                    price_insight_error="markup_drift",
                ),
            ),
        )
        multi = SearchReport(
            searched_at=SEARCHED_AT,
            currency="USD",
            queries=(
                QuerySuccess(
                    query=MultiCity(
                        (
                            FlightLeg("JFK", "LHR", date(2027, 4, 1)),
                            FlightLeg("LHR", "NRT", date(2027, 4, 4)),
                            FlightLeg("NRT", "SIN", date(2027, 4, 8)),
                        )
                    ),
                    raw_count=1,
                    eligible_count=1,
                    offers=(_offer(),),
                    scope_bound=True,
                ),
            ),
        )
        printed = _rendered(round_trip)
        self.assertIn("empty_reason: filtered_out", printed)
        self.assertIn("scope_bound: public_page_outbound_limit 8", printed)
        self.assertIn("cards_unparsed: 2 cards skipped (seen 4, parsed 2)", printed)
        self.assertIn("price_insight_error: markup_drift", printed)
        self.assertIn("scope_bound: multi_city_leader_limit 4", _rendered(multi))

        day = date(2027, 3, 15)
        calendar = DateCalendarReport(
            searched_at=SEARCHED_AT,
            origin="GRU",
            destination="SIN",
            start_date=day,
            end_date=day,
            days=(
                DatePriceRow(
                    departure_date=day,
                    status="empty",
                    empty_reason="provider_empty",
                    scope_bound=True,
                    page_errors=(unparsed,),
                ),
            ),
            currency="BRL",
        )
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            _print_dates_report(calendar)
        dates = buffer.getvalue()
        self.assertIn("scope_bound: public_page_outbound_limit 8", dates)
        self.assertIn("2027-03-15", dates)
        self.assertIn("No fares came back for this exact query", dates)
        self.assertIn("cards_unparsed: 2 cards skipped (seen 4, parsed 2)", dates)

        flex = FlexSearchReport(
            searched_at=SEARCHED_AT,
            origin="NRT",
            destination="GRU",
            around=day,
            flex_days=1,
            start_date=day,
            end_date=day,
            days=(
                DatePriceRow(
                    departure_date=day,
                    price=400.0,
                    scope_bound=True,
                    page_errors=(unparsed,),
                ),
            ),
            chosen_date=day,
            offers=(_offer(),),
            currency="JPY",
        )
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            _print_flex_report(flex)
        flexed = buffer.getvalue()
        self.assertIn("scope_bound: public_page_outbound_limit 8", flexed)
        self.assertIn("cards_unparsed: 2 cards skipped (seen 4, parsed 2)", flexed)


class ModuleEntryTests(unittest.TestCase):
    def test_python_dash_m_runs_the_same_cli(self) -> None:
        ran = subprocess.run(
            [sys.executable, "-m", "viajante", "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(ran.stdout.split()[0], "viajante")


if __name__ == "__main__":
    unittest.main()
