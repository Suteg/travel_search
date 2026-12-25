from __future__ import annotations

import _isolate  # noqa: F401
import base64
import json
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from random import Random
from typing import Any
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

from selectolax.lexbor import LexborHTMLParser

from viajante.control import SearchCancelled, SearchDeadline
from viajante.dates import search_dates, search_flex
from viajante.envelope import stamp_search
from viajante.flight_filters import OfferFilters
from viajante.flights import _run_search
from viajante.google_capabilities import GoogleFlightsUnsupported, validate_capabilities
from viajante.google_flights import (
    SWEEP_RETRY_BACKOFF_SECONDS,
    SWEEP_TRANSPORT_STATUS,
    GoogleFlightsBlocked,
    NoFlightsFound,
    SweepHttpResponse,
    SweepTransportError,
    reset_shared_chrome_sweep_client,
    shared_chrome_sweep_client,
)
from viajante.google_flights_page import page_tree, shared_page_tree
from viajante.google_flights_public import (
    GoogleFlightsMarkupError,
    PublicGoogleFlightsHttpSource,
)
from viajante.google_flights_rpc import (
    RawFlightCard,
    _looks_like_itinerary,
    _offered_itineraries,
    _wrb_json,
)
from viajante.models import (
    FlightQuery,
    MultiCity,
    ProviderShop,
    RawJourneyLeg,
    RawSegment,
    RoundTrip,
)
from viajante.storage import reports_payload

OUT = date(2027, 3, 14)
BACK = date(2027, 3, 25)


def _leg(origin: str, dest: str, day: date, clock: str, flight: str) -> RawJourneyLeg:
    return RawJourneyLeg(
        clock,
        "20:00",
        "10 hr",
        "nonstop",
        (RawSegment(origin, dest, clock, "20:00", "Test Air", flight, day, "TA"),),
    )


def _card(origin: str, dest: str, day: date, clock: str, flight: str, price: str) -> RawFlightCard:
    return RawFlightCard(
        "Test Air",
        clock,
        "20:00",
        "10 hr",
        "nonstop",
        price,
        flight_numbers=(flight,),
        legs=(_leg(origin, dest, day, clock, flight),),
    )


def _context(*, adults=2, currency="EUR", cabin="Economy", airlines_chip=None):
    controls = {
        "adult passengers": adults,
        "children aged 2 to 11": 0,
        "infants in their own seat": 0,
        "infants on lap": 0,
    }
    return (
        f'<button aria-label="Currency {currency}"></button><div role="combobox">{cabin}</div>'
        + "".join(
            f'<div aria-label="Number of {label}"><span aria-live="polite">{count}</span></div>'
            for label, count in controls.items()
        )
        + (f'<button aria-label="{airlines_chip}"></button>' if airlines_chip else "")
    )


def _ds1(catalog):
    data = [None] * 7 + [[None, [[], catalog]]]
    return (
        '<script class="ds:1">AF_initDataCallback('
        f"{{key:'ds:1',data:{json.dumps(data)}}});</script>"
    )


def _ds1_error_frame(status: int = 13) -> str:
    # Live shape, captured 2026-10-16: ds:1 = [status, null, [[...ErrorResponse...]]]
    # when the backend fails a burst of day shops.
    frame = [
        status,
        None,
        [["type.googleapis.com/travel.frontend.flights.ErrorResponse", [[None, [[1]]], 0]]],
    ]
    return (
        '<script class="ds:1">AF_initDataCallback('
        f"{{key:'ds:1',data:{json.dumps(frame)}}});</script>"
    )


def _bags_chip(count: int, *, kind: str = "carry-on", selected: bool = True) -> str:
    label = (
        f"{count} {kind} bag{'s' if count != 1 else ''}, Bags, Selected"
        if selected
        else "Bags, Not selected"
    )
    return f'<button aria-label="{label}"></button>'


def _source() -> PublicGoogleFlightsHttpSource:
    return PublicGoogleFlightsHttpSource(currency="EUR", client=object())


def _round_trip_card(day: date, nights: int, price: str = "€340") -> RawFlightCard:
    return RawFlightCard(
        "Test Air",
        "08:00",
        "19:00",
        "10 hr",
        "nonstop",
        price,
        flight_numbers=("TA101", "TA202"),
        legs=(
            _leg("HAN", "SIN", day, "08:00", "TA101"),
            _leg("SIN", "HAN", date.fromordinal(day.toordinal() + nights), "09:00", "TA202"),
        ),
    )


class PublicFlightsSourceTests(unittest.TestCase):
    def test_one_way_fails_closed_on_route_date_and_stop_mismatch(self) -> None:
        source = _source()
        query = FlightQuery("HAN", "SIN", OUT, max_stops=0, adults=2)
        wrong = (
            _card("SGN", "SIN", OUT, "08:00", "TA1", "€100"),
            _card("HAN", "SIN", date(2027, 3, 15), "08:00", "TA2", "€100"),
            RawFlightCard(
                "Test Air",
                "08:00",
                "20:00",
                "10 hr",
                "1 stop",
                "€100",
                legs=(
                    RawJourneyLeg(
                        "08:00",
                        "20:00",
                        "10 hr",
                        "1 stop",
                        (
                            RawSegment(
                                "HAN", "BKK", "08:00", "12:00", "Test Air", "TA3", OUT, "TA"
                            ),
                            RawSegment(
                                "BKK", "SIN", "14:00", "20:00", "Test Air", "TA4", OUT, "TA"
                            ),
                        ),
                    ),
                ),
            ),
        )
        with patch.object(source, "_read_page", return_value=wrong):
            with self.assertRaisesRegex(Exception, "did not prove the requested route"):
                source.fetch(query)

    def test_checked_bags_alliance_exclusion_and_multi_city_fail_before_any_get(self) -> None:
        class NoNetwork:
            def get(self, *args, **kwargs):
                raise AssertionError("unsupported query must not send a request")

        source = PublicGoogleFlightsHttpSource(currency="EUR", client=NoNetwork())
        for query in (
            # Checked bags have no provable echo on the public page.
            FlightQuery("HAN", "SIN", OUT, adults=2, bags=1),
            FlightQuery("HAN", "SIN", OUT, adults=2, bags=1, carry_on=1),
            FlightQuery("HAN", "SIN", OUT, adults=2, carry_on=0),
            FlightQuery("HAN", "SIN", OUT, adults=2, exclude_alliances=("star",)),
            MultiCity(
                (
                    FlightQuery("HAN", "SIN", OUT, adults=2).legs[0],
                    FlightQuery("SIN", "HAN", BACK, adults=2).legs[0],
                ),
                adults=2,
            ),
        ):
            with self.subTest(query=query), self.assertRaises(GoogleFlightsUnsupported):
                source.fetch(query)

    def test_bag_count_encodes_into_tfs_and_requires_the_chip_echo(self) -> None:
        class GetOnly:
            def __init__(self):
                self.urls = []

            def get(self, url, *, timeout):
                self.urls.append(url)
                return SweepHttpResponse(200, _context() + _bags_chip(1), url)

        client = GetOnly()
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client)
        query = FlightQuery("HAN", "SIN", OUT, adults=2, carry_on=1, max_stops=0)
        card = _card("HAN", "SIN", OUT, "08:00", "TA101", "€100")
        with patch("viajante.google_flights_public.parse_shopping_page", return_value=(card,)):
            cards = source.fetch(query)
        self.assertEqual(cards, (card,))
        self.assertEqual(len(client.urls), 1)
        tfs = parse_qs(urlparse(client.urls[0]).query)["tfs"][0]
        payload = base64.b64decode(tfs)
        # Field 13 BaggageFilter: carry_on=1 at field 2, checked=0 at field 3.
        self.assertIn(b"\x6a\x04\x10\x01\x18\x00", payload)

    def test_missing_or_mismatched_bag_echo_fails_closed(self) -> None:
        for html, query in (
            (_context(), FlightQuery("HAN", "SIN", OUT, adults=2, carry_on=1)),
            (
                _context() + _bags_chip(0, selected=False),
                FlightQuery("HAN", "SIN", OUT, adults=2, carry_on=1),
            ),
            (
                _context() + _bags_chip(2),
                FlightQuery("HAN", "SIN", OUT, adults=2, carry_on=1),
            ),
            (
                _context() + _bags_chip(1, kind="checked"),
                FlightQuery("HAN", "SIN", OUT, adults=2, carry_on=1),
            ),
        ):
            source = _source()
            with self.subTest(html=html):
                with self.assertRaisesRegex(Exception, "baggage filter"):
                    source._verify_context(html, query)

    def test_airline_and_alliance_filters_pass_capability_preflight(self) -> None:
        for query in (
            FlightQuery("HAN", "SIN", OUT, airlines=("BA",)),
            FlightQuery("HAN", "SIN", OUT, exclude_airlines=("BA",)),
            FlightQuery("HAN", "SIN", OUT, alliances=("star",)),
        ):
            with self.subTest(query=query):
                validate_capabilities(query)

    def test_offer_link_preserves_query_and_selects_only_proven_outbound(self):
        from viajante.flight_evidence import _offer_search_url
        from viajante.google_flights import google_flights_url
        from viajante.tfs import encode_tfs_selected_outbound

        trip = RoundTrip("HAN", "SIN", OUT, BACK, adults=2)
        url = google_flights_url(trip, currency="EUR", country="ES")
        offer = _round_trip_card(OUT, (BACK - OUT).days)
        expected = parse_qs(urlparse(url).query)
        expected["tfs"] = [encode_tfs_selected_outbound(trip, offer.legs[0])]
        self.assertEqual(parse_qs(urlparse(_offer_search_url(trip, offer, url)).query), expected)
        self.assertEqual(
            _offer_search_url(trip, _card("HAN", "SIN", OUT, "08:00", "TA101", "€100"), url), url
        )

    def test_round_trip_replaces_outbound_package_reference_with_provider_total(self) -> None:
        source = _source()
        query = RoundTrip("HAN", "SIN", OUT, BACK, adults=2, max_stops=0)
        outbound = _card("HAN", "SIN", OUT, "08:00", "TA101", "€100")
        returned = _card("SIN", "HAN", BACK, "09:00", "TA202", "€340")
        reads = []

        def read(trip, selected=None):
            reads.append(selected)
            return (outbound,) if selected is None else (returned,)

        with patch.object(source, "_read_page", side_effect=read):
            offers = source.fetch(query)
        self.assertEqual(len(reads), 2)
        self.assertIsNone(reads[0])
        self.assertIsNotNone(reads[1])
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].price, "€340")
        self.assertEqual(len(offers[0].legs), 2)
        self.assertEqual(offers[0].legs[1].segments[0].flight_number, "TA202")
        self.assertTrue(source.scope_bound)

    def test_single_round_trip_reads_its_return_pages_in_one_multiplexed_batch(self) -> None:
        class Client:
            def __init__(self) -> None:
                self.gets: list[str] = []
                self.batches: list[list[str]] = []

            def get(self, url, *, timeout):
                self.gets.append(url)
                return SweepHttpResponse(200, "outbound", url)

            def get_many(self, urls, *, timeout):
                self.batches.append(list(urls))
                return [SweepHttpResponse(200, "return", url) for url in urls]

            def close(self) -> None:
                return None

        outbound = _card("HAN", "SIN", OUT, "08:00", "TA101", "€100")
        returned = _card("SIN", "HAN", BACK, "09:00", "TA202", "€340")
        client = Client()
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client)
        query = RoundTrip("HAN", "SIN", OUT, BACK, adults=2, max_stops=0)

        def parse(response, url, trip=None, **_extra):
            return (outbound,) if response.text == "outbound" else (returned,)

        with (
            patch.object(source, "_parse_response", side_effect=parse),
            patch.object(PublicGoogleFlightsHttpSource, "_selected_echo", return_value=True),
        ):
            offers = source.fetch(query)
        self.assertEqual(len(client.gets), 1)
        self.assertEqual(len(client.batches), 1)
        self.assertEqual(len(client.batches[0]), 1)
        self.assertEqual([offer.price for offer in offers], ["€340"])
        self.assertTrue(source.scope_bound)

    def test_equal_priced_return_options_are_preserved(self) -> None:
        source = _source()
        query = RoundTrip("HAN", "SIN", OUT, BACK, adults=2, max_stops=0)
        outbound = _card("HAN", "SIN", OUT, "08:00", "TA101", "€100")
        returns = (
            _card("SIN", "HAN", BACK, "09:00", "TA202", "€340"),
            _card("SIN", "HAN", BACK, "11:00", "TA204", "€340"),
        )
        with patch.object(source, "_read_page", side_effect=[(outbound,), returns]):
            offers = source.fetch(query)
        self.assertEqual(len(offers), 2)
        self.assertEqual([offer.price for offer in offers], ["€340", "€340"])
        self.assertEqual(
            [offer.legs[1].segments[0].flight_number for offer in offers], ["TA202", "TA204"]
        )

    def test_wrong_selected_outbound_echo_cannot_prove_a_complete_rt(self) -> None:
        query = RoundTrip("HAN", "SIN", OUT, BACK, adults=2, max_stops=0)
        outbound = _card("HAN", "SIN", OUT, "08:00", "TA101", "€100")
        returned = _card("SIN", "HAN", BACK, "09:00", "TA202", "€340")
        wrong = "<div>SGN–SIN 8:00 AM Choose return round trip</div>"
        client = Mock(spec=["get"])
        client.get.side_effect = [
            SweepHttpResponse(200, _context()),
            SweepHttpResponse(200, _context() + wrong),
        ]
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client)
        with patch(
            "viajante.google_flights_public.parse_shopping_page",
            side_effect=[(outbound,), (returned,)],
        ):
            with self.assertRaisesRegex(
                GoogleFlightsMarkupError, "Selected outbound echo was not proven"
            ):
                source.fetch(query)
        self.assertEqual(client.get.call_count, 2)

    def test_public_transport_is_get_only(self) -> None:
        query = FlightQuery("HAN", "SIN", OUT, adults=2, max_stops=0)
        good = _card("HAN", "SIN", OUT, "08:00", "TA101", "€100")

        class GetOnly:
            def __init__(self):
                self.urls = []

            def get(self, url, *, timeout):
                self.urls.append(url)
                return SweepHttpResponse(200, _context(), url)

        client = GetOnly()
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client)
        with patch("viajante.google_flights_public.parse_shopping_page", return_value=(good,)):
            cards = source.fetch(query)
        self.assertEqual(cards, (good,))
        self.assertEqual(len(client.urls), 1)
        self.assertIn("/travel/flights?", client.urls[0])
        self.assertFalse(hasattr(client, "post"))

    def test_serial_get_stops_after_429_and_marks_pending_request_unsent(self) -> None:
        class SerialClient:
            def __init__(self):
                self.urls = []

            def get(self, url, *, timeout):
                self.urls.append(url)
                return SweepHttpResponse(429, "", url)

        source = PublicGoogleFlightsHttpSource(currency="EUR", client=SerialClient())
        urls = [
            "https://www.google.com/travel/flights?a=1",
            "https://www.google.com/travel/flights?a=2",
        ]
        result = source._serial_gets(source._injected_client, urls)
        self.assertEqual(len(source._injected_client.urls), 1)
        self.assertEqual(len(result), 2)
        pending = result[1]
        self.assertEqual(pending.status, 0)
        self.assertFalse(pending.request_sent)
        self.assertEqual(pending.attempts, 0)
        self.assertTrue(pending.stopped)


if __name__ == "__main__":
    unittest.main()


class PublicContextTests(unittest.TestCase):
    def test_blank_airports_do_not_prove_an_empty_route(self):
        html = (
            _context()
            + '<input aria-label="Where from? " value=""><input aria-label="Where to? " value="">'
            + "<script class='ds:1'>AF_initDataCallback({key:'ds:1',data:[[],[]]});</script>"
        )
        with self.assertRaisesRegex(GoogleFlightsMarkupError, "both airports blank"):
            _source()._parse_response(
                SweepHttpResponse(200, html),
                "https://www.google.com/travel/flights/search",
                FlightQuery("HAN", "SIN", OUT, adults=2),
            )

    def test_context_requires_exact_currency_party_and_cabin(self):
        source = _source()
        query = FlightQuery("HAN", "SIN", OUT, adults=2, max_stops=0)
        source._verify_context(_context(), query)
        source._verify_context(_context(cabin="Economy (include Basic)"), query)
        for html in (
            _context(currency="USD"),
            _context(adults=1),
            _context(cabin="Business"),
            _context(cabin="Economy (exclude Basic)"),
            "<html></html>",
        ):
            with self.subTest(html=html), self.assertRaisesRegex(Exception, "did not echo"):
                source._verify_context(html, query)

    def test_currency_control_must_be_unambiguous(self):
        query = FlightQuery("HAN", "SIN", OUT, adults=2)
        html = _context().replace(
            '<button aria-label="Currency EUR"></button>',
            '<div role="button" aria-label=" Currency   EUR "></div>',
        )
        _source()._verify_context(html, query)
        with self.assertRaisesRegex(GoogleFlightsMarkupError, "currency"):
            _source()._verify_context(html + '<button aria-label="Currency USD"></button>', query)

    def test_carrier_request_requires_airlines_chip_echo(self):
        source = _source()
        html = _context(airlines_chip="Airlines, Selected")
        for query in (
            FlightQuery("HAN", "SIN", OUT, adults=2, airlines=("BA",)),
            FlightQuery("HAN", "SIN", OUT, adults=2, exclude_airlines=("BA",)),
            FlightQuery("HAN", "SIN", OUT, adults=2, alliances=("star",)),
        ):
            with self.subTest(query=query):
                source._verify_context(html, query)
        missing = _context() + '<button aria-label="Airlines, Not selected"></button>'
        for query in (
            FlightQuery("HAN", "SIN", OUT, adults=2, airlines=("BA",)),
            FlightQuery("HAN", "SIN", OUT, adults=2, exclude_airlines=("BA",)),
            FlightQuery("HAN", "SIN", OUT, adults=2, alliances=("star",)),
        ):
            with (
                self.subTest(query=query),
                self.assertRaisesRegex(
                    GoogleFlightsMarkupError, "did not echo the requested airline filter"
                ),
            ):
                source._verify_context(missing, query)
        # No carrier filters: the chip state is not asserted.
        source._verify_context(missing, FlightQuery("HAN", "SIN", OUT, adults=2))

    def test_live_occupancy_counter_reads_aria_valuenow(self) -> None:
        # Captured 2026-11-05: the live region says "1 adult passenger" and the
        # bare number sits on an aria-hidden sibling. The labelled control's
        # aria-valuenow is the count.
        source = _source()
        snippet = (
            Path(__file__).parent
            / "fixtures"
            / "google_flights"
            / "occupancy-snippet-2026-11-05.html"
        ).read_text(encoding="utf-8")
        page = (
            '<button aria-label="Currency EUR"></button><div role="combobox">Economy</div>'
            + snippet
        )
        query = FlightQuery("HAN", "SIN", OUT)
        source._verify_context(page, query)
        drifted = snippet.replace(
            'aria-valuenow="1" aria-label="Number of adult passengers"',
            'aria-valuenow="2" aria-label="Number of adult passengers"',
            1,
        )
        self.assertNotEqual(drifted, snippet)
        with self.assertRaisesRegex(GoogleFlightsMarkupError, "passenger occupancy"):
            source._verify_context(
                '<button aria-label="Currency EUR"></button>'
                '<div role="combobox">Economy</div>' + drifted,
                query,
            )

    def test_alliance_include_requires_catalog_token_echo(self):
        source = _source()
        query = FlightQuery("HAN", "SIN", OUT, alliances=("star",))
        # data[7][1][1] gains ["STAR_ALLIANCE", "Star Alliance"] when applied.
        source._verify_carrier_filters(
            _ds1([["LH", "Lufthansa"], ["STAR_ALLIANCE", "Star Alliance"]]),
            (),
            query,
        )
        with self.assertRaisesRegex(GoogleFlightsMarkupError, "alliance filter"):
            source._verify_carrier_filters(_ds1([["LH", "Lufthansa"], ["UA", "United"]]), (), query)
        with self.assertRaisesRegex(GoogleFlightsMarkupError, "alliance filter"):
            source._verify_carrier_filters("<html></html>", (), query)

    def test_airline_include_must_hold_on_every_card(self):
        source = _source()
        query = FlightQuery("HAN", "SIN", OUT, airlines=("BA",))
        matching = RawFlightCard(
            "British Airways",
            "08:00",
            "20:00",
            "10 hr",
            "nonstop",
            "€100",
            airline_codes=("BA", "AA"),
        )
        violating = RawFlightCard(
            "Test Air",
            "08:00",
            "20:00",
            "10 hr",
            "nonstop",
            "€100",
            airline_codes=("TA",),
        )
        source._verify_carrier_filters("", (matching,), query)
        with self.assertRaisesRegex(GoogleFlightsMarkupError, "airline filter"):
            source._verify_carrier_filters("", (matching, violating), query)
        # Codeshare marketing codes count: BA may sit in codeshares only.
        codeshare_only = RawFlightCard(
            "American",
            "08:00",
            "20:00",
            "10 hr",
            "nonstop",
            "€100",
            airline_codes=("AA", "BA"),
        )
        source._verify_carrier_filters("", (codeshare_only,), query)
        # Unknown carrier data cannot prove an include.
        unknown = RawFlightCard("American", "08:00", "20:00", "10 hr", "nonstop", "€100")
        with self.assertRaisesRegex(GoogleFlightsMarkupError, "airline filter"):
            source._verify_carrier_filters("", (unknown,), query)
        # Unioned include skips the per-card airline check.
        union = FlightQuery("HAN", "SIN", OUT, airlines=("BA",), alliances=("star",))
        html = _ds1([["STAR_ALLIANCE", "Star Alliance"], ["LH", "Lufthansa"]])
        source._verify_carrier_filters(html, (violating,), union)

    def test_selected_echo_normalizes_provider_unicode_spaces(self):
        outbound = _leg("HAN", "SIN", OUT, "09:35", "TA101")
        html = (
            "<body>Search results HAN–SIN Sat, Nov 14 9:35\u202fAM–2:10\u202fPM "
            "Choose return round trip</body>"
        )
        self.assertTrue(_source()._selected_echo(html, outbound))

    def test_second_blocking_response_reports_two_attempts(self):
        class Client:
            def __init__(self):
                self.calls = 0

            def get(self, url, *, timeout):
                self.calls += 1
                return SweepHttpResponse(503 if self.calls == 1 else 429, "", url)

        client = Client()
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client, sleep=lambda _: None)
        query = FlightQuery("HAN", "SIN", OUT, adults=2, max_stops=0)
        with self.assertRaises(Exception) as caught:
            source.fetch(query)
        self.assertEqual(caught.exception.diagnostics["attempts"], 2)
        self.assertEqual(client.calls, 2)


class PublicErrorFrameTests(unittest.TestCase):
    def test_error_frame_without_currency_controls_retains_provider_status(self):
        response = SweepHttpResponse(200, _ds1_error_frame(13), "https://www.google.com/travel")
        with self.assertRaises(GoogleFlightsBlocked) as caught:
            _source()._parse_response(response, response.url, FlightQuery("HAN", "SIN", OUT))
        self.assertEqual(caught.exception.diagnostics["rpc_status"], 13)

    def test_error_frame_page_is_blocked_not_markup_drift(self):
        source = _source()
        response = SweepHttpResponse(
            200, _context() + _ds1_error_frame(13), "https://www.google.com/travel/flights"
        )
        with self.assertRaises(GoogleFlightsBlocked) as caught:
            source._parse_response(response, response.url, FlightQuery("HAN", "SIN", OUT, adults=2))
        self.assertIsNone(caught.exception.status)
        self.assertEqual((caught.exception.diagnostics or {}).get("rpc_status"), 13)
        self.assertIn("paused this request", str(caught.exception))
        self.assertIn("15-30", str(caught.exception))

    def test_error_frame_days_are_blocked_and_not_replayed(self):
        class GetManyOnly:
            def __init__(self):
                self.calls = 0

            def get_many(self, urls, *, timeout):
                self.calls += 1
                return [
                    SweepHttpResponse(200, _context() + _ds1_error_frame(13), url) for url in urls
                ]

            def get(self, *args, **kwargs):
                raise AssertionError("a blocked calendar batch must not start a fresh GET")

        client = GetManyOnly()
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client)
        report = search_dates(
            "HAN",
            "SIN",
            date(2027, 3, 14),
            date(2027, 3, 15),
            adults=2,
            max_stops=0,
            currency="EUR",
            source=source,
        )
        self.assertEqual(client.calls, 1)
        self.assertEqual([row.status for row in report.days], ["error", "error"])
        self.assertTrue(all(row.error is not None for row in report.days))
        self.assertTrue(all(row.error.code.value == "blocked" for row in report.days))

    def test_frame_day_suppresses_replay_for_the_whole_batch(self):
        # Intended behavior, grounded in fetch_many: any GoogleFlightsBlocked with
        # status in {None, 403, 429} skips _plan_replay for the batch, so a
        # transport-failure sibling loses the replay it would otherwise get.
        # A provider block stops all NEW requests; in-flight siblings still finish.
        class MixedGetMany:
            def __init__(self):
                self.calls = 0

            def get_many(self, urls, *, timeout):
                self.calls += 1
                return [
                    SweepHttpResponse(200, _context() + _ds1_error_frame(13), urls[0]),
                    SweepHttpResponse(SWEEP_TRANSPORT_STATUS, "curl: (28) timeout", urls[1]),
                ]

            def get(self, *args, **kwargs):
                raise AssertionError("no fresh GET after a provider block")

        client = MixedGetMany()
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client)
        report = search_dates(
            "HAN",
            "SIN",
            date(2027, 3, 14),
            date(2027, 3, 15),
            adults=2,
            max_stops=0,
            currency="EUR",
            source=source,
        )
        self.assertEqual(client.calls, 1)
        self.assertEqual([row.status for row in report.days], ["error", "error"])
        self.assertEqual(report.days[0].error.code.value, "blocked")
        self.assertEqual(report.days[1].error.code.value, "fetch_failed")

    def test_transport_failure_without_a_block_still_replays_once(self):
        # Control: the suppression above comes from the block, not from the
        # transport failure itself, which keeps its one replay.
        day = date(2027, 3, 14)
        card = _card("HAN", "SIN", day, "08:00", "TA101", "€41")

        class FlakyOnce:
            def __init__(self):
                self.calls = 0

            def get_many(self, urls, *, timeout):
                self.calls += 1
                if self.calls == 1:
                    return [
                        SweepHttpResponse(SWEEP_TRANSPORT_STATUS, "curl: (28) timeout", url)
                        for url in urls
                    ]
                return [SweepHttpResponse(200, _context(), url) for url in urls]

            def get(self, *args, **kwargs):
                raise AssertionError("replays stay inside get_many")

        client = FlakyOnce()
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client)
        with patch("viajante.google_flights_public.parse_shopping_page", return_value=(card,)):
            report = search_dates(
                "HAN",
                "SIN",
                day,
                day,
                adults=2,
                max_stops=0,
                currency="EUR",
                source=source,
            )
        self.assertEqual(client.calls, 2)
        self.assertEqual([row.status for row in report.days], ["ok"])


class PublicCalendarIntegrationTests(unittest.TestCase):
    def _responses(self, start: date):
        return (
            SweepHttpResponse(200, _context(), "https://www.google.com/travel/flights"),
            SweepHttpResponse(429, "slow down", "https://www.google.com/travel/flights"),
            SweepHttpResponse(
                0,
                "Not sent. Remaining batch stopped after a provider block.",
                "https://www.google.com/travel/flights",
                request_sent=False,
                attempts=0,
                stopped=True,
            ),
        )

    def test_search_dates_keeps_priced_day_and_reports_stopped_days_as_unknown(self):
        start = date(2027, 3, 14)
        card = _card("HAN", "SIN", start, "08:00", "TA101", "€41")

        class GetManyOnly:
            def __init__(self):
                self.calls = 0
                self.sent_urls = []

            def get_many(self, urls, *, timeout):
                self.calls += 1
                self.sent_urls.extend(urls[:2])
                return self_outer._responses(start)

            def get(self, *args, **kwargs):
                raise AssertionError("a stopped calendar batch must not start a fresh GET")

        self_outer = self
        client = GetManyOnly()
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client)
        with patch("viajante.google_flights_public.parse_shopping_page", return_value=(card,)):
            report = search_dates(
                "HAN",
                "SIN",
                start,
                date(2027, 3, 16),
                adults=2,
                max_stops=0,
                currency="EUR",
                source=source,
            )
        self.assertEqual(client.calls, 1)
        self.assertEqual(len(client.sent_urls), 2)
        self.assertEqual(report.days[0].price, 41)
        self.assertEqual(report.days[0].status, "ok")
        self.assertEqual([row.status for row in report.days], ["ok", "error", "error"])
        self.assertTrue(all(row.error is not None for row in report.days[1:]))
        self.assertTrue(all(row.error.code.value == "blocked" for row in report.days[1:]))

    def test_search_flex_keeps_priced_grid_without_a_post_block_shop(self):
        around = date(2027, 3, 15)
        card = _card("HAN", "SIN", date(2027, 3, 14), "08:00", "TA101", "€41")

        class GetManyOnly:
            def __init__(self):
                self.calls = 0
                self.sent_urls = []

            def get_many(self, urls, *, timeout):
                self.calls += 1
                self.sent_urls.extend(urls[:2])
                return self_outer._responses(date(2027, 3, 14))

            def get(self, *args, **kwargs):
                raise AssertionError("flex must not start a fresh shop after the 429")

        self_outer = self
        client = GetManyOnly()
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client)
        with patch("viajante.google_flights_public.parse_shopping_page", return_value=(card,)):
            report = search_flex(
                "HAN",
                "SIN",
                around,
                1,
                adults=2,
                max_stops=0,
                currency="EUR",
                source=source,
            )
        self.assertEqual(client.calls, 1)
        self.assertEqual(len(client.sent_urls), 2)
        self.assertEqual(len(report.days), 3)
        self.assertEqual(report.days[0].price, 41)
        self.assertTrue(all(row.error is not None for row in report.days[1:]))
        self.assertIsNone(report.chosen_date)
        self.assertEqual(report.offers, ())

    def test_context_mismatch_is_unknown_not_provider_empty_in_dates(self):
        start = date(2027, 3, 14)
        card = _card("HAN", "SIN", start, "08:00", "TA101", "€41")

        class WrongContext:
            def get_many(self, urls, *, timeout):
                return [SweepHttpResponse(200, _context(currency="USD"), urls[0])]

        source = PublicGoogleFlightsHttpSource(currency="EUR", client=WrongContext())
        with patch("viajante.google_flights_public.parse_shopping_page", return_value=(card,)):
            report = search_dates(
                "HAN",
                "SIN",
                start,
                start,
                adults=2,
                max_stops=0,
                currency="EUR",
                source=source,
            )
        self.assertEqual(report.days[0].status, "error")
        self.assertEqual(report.days[0].error.code.value, "markup_drift")
        self.assertIsNone(report.days[0].price)


class PublicPartialRoundTripTests(unittest.TestCase):
    def test_deadline_after_first_package_keeps_it_and_records_partial_metadata(self):
        source = _source()
        query = RoundTrip("HAN", "SIN", OUT, BACK, adults=2, max_stops=0)
        first_out = _card("HAN", "SIN", OUT, "08:00", "TA101", "€100")
        second_out = _card("HAN", "SIN", OUT, "10:00", "TA103", "€110")
        returned = _card("SIN", "HAN", BACK, "09:00", "TA202", "€340")
        pages = [(first_out, second_out), (returned,)]
        checks = 0

        def deadline_on_second_outbound():
            nonlocal checks
            checks += 1
            if checks == 2:
                raise SearchDeadline()

        with (
            patch.object(source, "_read_page", side_effect=pages) as read,
            patch(
                "viajante.google_flights_public.checkpoint",
                side_effect=deadline_on_second_outbound,
            ),
        ):
            offers = source.fetch(query)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].price, "€340")
        self.assertEqual(len(offers[0].legs), 2)
        partial_error, scope_bound = source.metadata_for(query)
        self.assertIsInstance(partial_error, SearchDeadline)
        self.assertTrue(scope_bound)

    def test_cancellation_base_exception_propagates_before_any_get(self):
        class NoNetwork:
            def __init__(self):
                self.calls = 0

            def get(self, url, *, timeout):
                self.calls += 1
                raise AssertionError("cancelled before request")

        client = NoNetwork()
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client)
        query = FlightQuery("HAN", "SIN", OUT, adults=2, max_stops=0)
        with (
            patch("viajante.google_flights_public.checkpoint", side_effect=SearchCancelled()),
            self.assertRaises(SearchCancelled),
        ):
            source.fetch(query)
        self.assertEqual(client.calls, 0)


class PublicRoundTripCoverageTests(unittest.TestCase):
    def test_rt_date_and_flex_reports_keep_bounded_scope_and_additive_page_error(self):
        start = date(2027, 3, 14)
        nights = 11
        source = _source()
        page_error = GoogleFlightsMarkupError("one outbound return page was not readable")

        def fetch_package(trip):
            source._query_meta[trip] = (page_error, True)
            return (_round_trip_card(trip.departure_date, nights),)

        with patch.object(source, "fetch", side_effect=fetch_package):
            dated = search_dates(
                "HAN",
                "SIN",
                start,
                start,
                trip="rt",
                nights=nights,
                adults=2,
                max_stops=0,
                currency="EUR",
                source=source,
            )
            flexed = search_flex(
                "HAN",
                "SIN",
                start + timedelta(days=1),
                1,
                trip="rt",
                nights=nights,
                adults=2,
                max_stops=0,
                currency="EUR",
                source=source,
            )

        for report in (dated, flexed):
            self.assertTrue(report.days)
            self.assertTrue(all(row.scope_bound for row in report.days))
            self.assertTrue(
                all(
                    len(row.page_errors) == 1 and row.page_errors[0].code.value == "markup_drift"
                    for row in report.days
                )
            )
            self.assertEqual(report.coverage.strategy, "heuristic")
            self.assertFalse(report.coverage.complete)
            self.assertEqual(report.coverage.scope["public_page_outbound_limit"], 8)
            envelope = stamp_search(report.to_dict())
            self.assertEqual(envelope["completeness"], "partial")
            self.assertEqual(envelope["status"], "ok")

        self.assertEqual(dated.days[0].price, 340)
        self.assertEqual(flexed.days[0].page_errors[0].code.value, "markup_drift")
        self.assertTrue(flexed.offers)

    def test_one_way_calendar_coverage_remains_finite_and_unbounded(self):
        start = date(2027, 3, 14)
        source = _source()
        card = _card("HAN", "SIN", start, "08:00", "TA101", "€100")

        with patch.object(source, "fetch_many", return_value=[(card,)]):
            report = search_dates(
                "HAN",
                "SIN",
                start,
                start,
                adults=2,
                max_stops=0,
                currency="EUR",
                source=source,
            )
        self.assertFalse(report.days[0].scope_bound)
        self.assertEqual(report.coverage.strategy, "finite")
        self.assertTrue(report.coverage.complete)
        self.assertNotIn("public_page_outbound_limit", report.coverage.scope)


class PublicPackageEmptyTests(unittest.TestCase):
    def test_empty_selected_returns_do_not_prove_no_round_trip_flights(self):

        source = _source()
        query = RoundTrip("HAN", "SIN", OUT, BACK, adults=2, max_stops=0)
        outbound = _card("HAN", "SIN", OUT, "08:00", "TA101", "€100")
        with patch.object(source, "_read_page", side_effect=[(outbound,), NoFlightsFound()]):
            with self.assertRaises(GoogleFlightsMarkupError):
                source.fetch(query)


class SweepPolicyPinTests(unittest.TestCase):
    """The public client's replay policy, counted in GETs: a block is never repeated."""

    QUERY = FlightQuery("HAN", "SIN", OUT, adults=2, max_stops=0)

    class _Pages:
        """Answers each GET with one page; ``get_many`` is one batch."""

        def __init__(self, page) -> None:
            self.page = page
            self.gets = 0
            self.batches = 0

        def get(self, url, *, timeout):
            self.gets += 1
            return self.page(url)

        def get_many(self, urls, *, timeout):
            self.batches += 1
            return [self.get(url, timeout=timeout) for url in urls]

    def test_sync_page_replays_once_without_misreporting_currency(self) -> None:
        sync = SweepHttpResponse(200, "<html></html>", "https://www.google.com/sgsync")
        client = self._Pages(lambda _: sync)
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client, sleep=lambda _: None)
        with self.assertRaisesRegex(GoogleFlightsMarkupError, "sync page") as ctx:
            source.fetch(self.QUERY)
        self.assertEqual(client.gets, 2)
        self.assertEqual(ctx.exception.diagnostics["attempts"], 2)
        client = self._Pages(lambda _: sync)
        pages, _ = source._get_pages(client, ["https://www.google.com/travel/flights"])
        self.assertEqual((client.gets, pages[0].attempts), (2, 2))

    def test_sync_and_blank_form_clear_cookies_before_the_retry(self) -> None:
        sync = SweepHttpResponse(200, "<html></html>", "https://www.google.com/sgsync")
        blank_html = (
            _context()
            + '<input aria-label="Where from? " value="">'
            + '<input aria-label="Where to? " value="">'
            + "<script>AF_initDataCallback({key:'ds:1',data:[[],[]]});</script>"
        )
        blank = SweepHttpResponse(
            200, blank_html, "https://www.google.com/travel/flights/search"
        )
        for page in (sync, blank):
            client = self._Pages(lambda _url, page=page: page)
            client.clears = 0

            def _clear(client=client):
                client.clears += 1

            client.clear_cookies_keep_consent = _clear
            source = PublicGoogleFlightsHttpSource(
                currency="EUR", client=client, sleep=lambda _: None
            )
            with self.assertRaises(GoogleFlightsMarkupError):
                source.fetch(self.QUERY)
            self.assertEqual((client.gets, client.clears), (2, 1))

    def test_a_consent_wall_is_one_attempt_on_both_paths(self) -> None:
        consent = "https://consent.google.com/m?continue=https://www.google.com/travel"
        sleeps: list[float] = []
        single = self._Pages(lambda url: SweepHttpResponse(200, "<html></html>", consent))
        with self.assertRaises(GoogleFlightsBlocked) as caught:
            PublicGoogleFlightsHttpSource(currency="EUR", client=single, sleep=sleeps.append).fetch(
                self.QUERY
            )
        self.assertIsNone(caught.exception.status)
        batch = self._Pages(lambda url: SweepHttpResponse(200, "<html></html>", consent))
        result = PublicGoogleFlightsHttpSource(
            currency="EUR", client=batch, sleep=sleeps.append
        ).fetch_many([self.QUERY])[0]
        self.assertIsInstance(result, GoogleFlightsBlocked)
        self.assertEqual((single.gets, batch.gets, sleeps), (1, 1, []))

    def test_a_tiny_shell_is_one_get_alone_and_one_replay_in_a_batch(self) -> None:
        sleeps: list[float] = []
        single = self._Pages(lambda url: SweepHttpResponse(200, "<div>loading</div>", url))
        with self.assertRaises(GoogleFlightsMarkupError):
            PublicGoogleFlightsHttpSource(currency="EUR", client=single, sleep=sleeps.append).fetch(
                self.QUERY
            )
        self.assertEqual((single.gets, sleeps), (1, []))
        batch = self._Pages(lambda url: SweepHttpResponse(200, "<div>loading</div>", url))
        result = PublicGoogleFlightsHttpSource(
            currency="EUR", client=batch, sleep=sleeps.append
        ).fetch_many([self.QUERY])[0]
        self.assertIsInstance(result, GoogleFlightsMarkupError)
        self.assertEqual((batch.gets, batch.batches, sleeps), (2, 2, [SWEEP_RETRY_BACKOFF_SECONDS]))

    def test_a_403_in_one_batch_is_one_get_many_and_no_sibling_replay(self) -> None:
        good = _card("HAN", "SIN", OUT, "08:00", "VN100", "€100")
        urls_seen: list[str] = []

        def page(url: str) -> SweepHttpResponse:
            urls_seen.append(url)
            status = 403 if len(urls_seen) == 2 else 200
            return SweepHttpResponse(status, _context() if status == 200 else "", url)

        client = self._Pages(page)
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client, sleep=lambda _: None)
        with (
            patch.object(PublicGoogleFlightsHttpSource, "_verify_context"),
            patch("viajante.google_flights_public.parse_shopping_page", return_value=(good,)),
        ):
            results = source.fetch_many([self.QUERY, self.QUERY, self.QUERY])
        self.assertEqual((client.batches, client.gets), (1, 3))
        self.assertEqual(
            [type(results[i]).__name__ for i in range(3)],
            ["tuple", "GoogleFlightsBlocked", "tuple"],
        )
        self.assertEqual(results[1].status, 403)

    def test_two_sources_with_one_proxy_share_a_client_and_a_new_proxy_closes_it(self) -> None:
        made: list[object] = []
        closed: list[object] = []

        class FakeChrome:
            def __init__(self, *, proxy: str | None = None) -> None:
                self.proxy = proxy
                made.append(self)

            def close(self) -> None:
                closed.append(self)

        def client_for(proxy: str):
            return PublicGoogleFlightsHttpSource(currency="EUR", proxy=proxy)._ensure_client()

        with patch("viajante.google_flights.ChromeSweepClient", FakeChrome):
            reset_shared_chrome_sweep_client()
            try:
                first = client_for("http://one.example:8080")
                self.assertIs(client_for("http://one.example:8080"), first)
                self.assertEqual((len(made), closed), (1, []))
                second = client_for("http://two.example:8080")
                self.assertIsNot(second, first)
                self.assertEqual(closed, [first])
                self.assertIs(shared_chrome_sweep_client(proxy="http://two.example:8080"), second)
            finally:
                reset_shared_chrome_sweep_client()


class SharedPageTreeTests(unittest.TestCase):
    """One fetched public page is parsed into one HTML tree, however many checks read it."""

    @staticmethod
    def _page() -> str:
        wrb = (Path(__file__).parent / "bench" / "shopping-longhaul-group.wrb").read_text(
            encoding="utf-8"
        )
        data = _wrb_json(wrb, kind="shopping")
        return (
            "<html><body>"
            + _context(adults=2)
            + "<script class=\"ds:1\">AF_initDataCallback({key:'ds:1',hash:'1',data:"
            + json.dumps(data)
            + ",sideChannel:{}});</script></body></html>"
        )

    def test_a_page_parse_builds_its_html_tree_once(self) -> None:
        html = self._page()
        trip = FlightQuery("MAD", "ICN", OUT, max_stops=1, adults=2)
        url = "https://www.google.com/travel/flights?tfs=shared-tree"
        built: list[str] = []

        def counting(text: str) -> LexborHTMLParser:
            built.append(text)
            return LexborHTMLParser(text)

        with patch("viajante.google_flights_page.LexborHTMLParser", counting):
            cards = _source()._parse_response(SweepHttpResponse(200, html, url), url, trip)

        self.assertTrue(cards)
        self.assertEqual(len(built), 1)

    def test_shared_tree_serves_only_the_page_it_was_opened_for(self) -> None:
        page = "".join(["<p>", "one</p>"])
        other = "".join(["<p>", "one</p>"])
        self.assertIsNot(page, other)

        with shared_page_tree(page):
            first = page_tree(page)
            self.assertIs(page_tree(page), first)
            self.assertIsNot(page_tree(other), first)

        self.assertIsNot(page_tree(page), first)


def _collect_itineraries(data: list[Any]) -> list[Any]:
    """The itinerary rows the page listed, as the test fixture edits them."""
    return [item for item in _offered_itineraries(data) if _looks_like_itinerary(item)]


class UnpricedPageTests(unittest.TestCase):
    """Google answers a price cap below its cheapest fare with the flights listed unpriced."""

    @staticmethod
    def _unpriced_page(*, price_chip: bool) -> str:
        wrb = (Path(__file__).parent / "bench" / "shopping-longhaul-group.wrb").read_text(
            encoding="utf-8"
        )
        data = _wrb_json(wrb, kind="shopping")
        for item in _collect_itineraries(data):
            item[1] = None
        chip = '<button aria-label="up to €400, Price, Selected"></button>' if price_chip else ""
        return (
            "<html><body>"
            + _context(adults=2)
            + chip
            + "<script class=\"ds:1\">AF_initDataCallback({key:'ds:1',hash:'1',data:"
            + json.dumps(data)
            + ",sideChannel:{}});</script></body></html>"
        )

    def _parse(self, html: str, provider: ProviderShop | None) -> None:
        trip = FlightQuery("MAD", "ICN", OUT, max_stops=1, adults=2, provider=provider)
        url = "https://www.google.com/travel/flights?tfs=unpriced"
        _source()._parse_response(SweepHttpResponse(200, html, url), url, trip)

    def test_a_sent_price_cap_that_prices_nothing_is_an_empty_search(self) -> None:
        with self.assertRaises(NoFlightsFound):
            self._parse(self._unpriced_page(price_chip=True), ProviderShop(max_price=400))

    def test_unpriced_flights_without_a_sent_cap_stay_markup_drift(self) -> None:
        with self.assertRaisesRegex(GoogleFlightsMarkupError, "no priced offers"):
            self._parse(self._unpriced_page(price_chip=False), None)


def _itinerary_row(origin: str, dest: str, hour: int, price: int = 420) -> list[object]:
    """One public-page itinerary row with an owned segment the route check can match."""
    day = [OUT.year, OUT.month, OUT.day]
    dep = [hour, 0]
    arr = [hour + 2, 0]
    leg: list[object] = [None] * 23
    leg[3] = origin
    leg[6] = dest
    leg[8] = dep
    leg[10] = arr
    leg[11] = 120
    leg[20] = day
    leg[21] = day
    leg[22] = ["BA", "178", None, "British Airways"]
    flight: list[object] = [None] * 12
    flight[0] = "BA"
    flight[1] = ["British Airways"]
    flight[2] = [leg]
    flight[3] = origin
    flight[5] = dep
    flight[6] = dest
    flight[8] = arr
    flight[9] = 120
    return [flight, [[None, price], "tok"]]


def _results_page(rows: list[object]) -> str:
    data = [None, None, [rows, None, False], [[], 0, False]]
    return (
        "<html><body>"
        + _context(adults=1, currency="USD")
        + "<script class=\"ds:1\">AF_initDataCallback({key:'ds:1',data:"
        + json.dumps(data)
        + "});</script></body></html>"
    )


class _FixedPage:
    def __init__(self, html: str) -> None:
        self.html = html

    def get(self, url: str, timeout: float | None = None) -> SweepHttpResponse:
        return SweepHttpResponse(200, self.html, url)


def _search_page(html: str, *, filters: OfferFilters | None = None):
    source = PublicGoogleFlightsHttpSource(currency="USD", client=_FixedPage(html))
    report = _run_search(
        (FlightQuery("JFK", "LHR", OUT, max_stops=0, adults=1),),
        top=8,
        source=source,
        sleep=lambda _seconds: None,
        random_gen=Random(0),
        now=lambda: datetime(2026, 10, 27),
        currency="USD",
        filters=filters or OfferFilters(),
    )
    return report, stamp_search(reports_payload(report))


class UnparsedCardTests(unittest.TestCase):
    def test_one_malformed_card_keeps_parsed_rows_and_marks_the_query_partial(self) -> None:
        good = _itinerary_row("JFK", "LHR", 8, 420)
        malformed = _itinerary_row("JFK", "LHR", 12, 900)
        malformed[1] = None
        report, payload = _search_page(_results_page([good, malformed]))
        query = report.queries[0]
        self.assertEqual(query.status, "ok")
        self.assertEqual(len(query.offers), 1)
        self.assertEqual(query.offers[0].price, 420)
        self.assertEqual(query.raw_count, 1)
        self.assertEqual(len(query.page_errors), 1)
        error = query.page_errors[0]
        self.assertEqual(error.code.value, "cards_unparsed")
        self.assertEqual(error.diagnostics, {"seen": 2, "parsed": 1})
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["completeness"], "partial")
        self.assertEqual(payload["error_code"], "cards_unparsed")
        self.assertIsNone(payload["empty_reason"])
        row = payload["queries"][0]
        self.assertEqual(row["page_errors"][0]["diagnostics"], {"seen": 2, "parsed": 1})

    def test_every_card_failing_stays_markup_drift(self) -> None:
        first = _itinerary_row("JFK", "LHR", 8)
        second = _itinerary_row("JFK", "LHR", 12)
        first[1] = None
        second[1] = None
        report, payload = _search_page(_results_page([first, second]))
        self.assertEqual(report.queries[0].status, "error")
        self.assertEqual(report.queries[0].error.code.value, "markup_drift")
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["completeness"], "blocked")
        self.assertEqual(payload["error_code"], "markup_drift")
        self.assertNotIn("cards_unparsed", json.dumps(payload))

    def test_route_matching_and_local_filters_are_not_unparsed(self) -> None:
        kept = _itinerary_row("JFK", "LHR", 8, 400)
        other_route = _itinerary_row("JFK", "CDG", 10, 300)
        report, payload = _search_page(_results_page([kept, other_route]))
        self.assertEqual(report.queries[0].raw_count, 1)
        self.assertEqual(report.queries[0].offers[0].price, 400)
        self.assertEqual(report.queries[0].page_errors, ())
        self.assertEqual(payload["completeness"], "complete")
        self.assertIsNone(payload["error_code"])

        early = _itinerary_row("JFK", "LHR", 8, 400)
        late = _itinerary_row("JFK", "LHR", 21, 500)
        report, payload = _search_page(
            _results_page([early, late]),
            filters=OfferFilters(depart_after=18 * 60),
        )
        self.assertEqual(report.queries[0].raw_count, 2)
        self.assertEqual(report.queries[0].eligible_count, 1)
        self.assertEqual(report.queries[0].offers[0].price, 500)
        self.assertEqual(report.queries[0].page_errors, ())
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["completeness"], "complete")
        self.assertIsNone(payload["error_code"])
        self.assertIsNone(payload["empty_reason"])


class BatchFailureAfterSendTests(unittest.TestCase):
    """A batch that fails after its requests went out settles each trip and never raises.

    flights.py re-runs a batch that raises query by query, so a raise here would send the
    queries that were already answered a second time.
    """

    def test_one_way_batch_error_after_send_settles_each_trip_without_resending(self) -> None:
        class Client:
            def __init__(self) -> None:
                self.batches: list[list[str]] = []

            def get_many(self, urls, *, timeout):
                self.batches.append(list(urls))
                raise RuntimeError("batch broke after sending")

            def close(self) -> None:
                return None

        client = Client()
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client)
        results = source.fetch_many(
            [FlightQuery("HAN", "SIN", OUT, adults=2), FlightQuery("HAN", "SIN", BACK, adults=2)]
        )
        self.assertEqual(len(client.batches), 1)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(isinstance(item, RuntimeError) for item in results))

    def test_replay_error_keeps_the_first_answers_and_sends_no_further_batch(self) -> None:
        class Client:
            def __init__(self) -> None:
                self.batches: list[list[str]] = []

            def get_many(self, urls, *, timeout):
                self.batches.append(list(urls))
                if len(self.batches) == 1:
                    return [
                        SweepHttpResponse(200, "answered", urls[0]),
                        SweepHttpResponse(SWEEP_TRANSPORT_STATUS, "TimeoutError: lost", urls[1]),
                    ]
                raise RuntimeError("replay batch broke after sending")

            def close(self) -> None:
                return None

        client = Client()
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client)
        answered = _card("HAN", "SIN", OUT, "08:00", "TA101", "€100")

        def parse(response, url, trip=None, **_extra):
            if response.text == "answered":
                return (answered,)
            raise SweepTransportError("TimeoutError: lost")

        with (
            patch.object(source, "_parse_response", side_effect=parse),
            patch.object(source, "_sleep"),
        ):
            results = source.fetch_many(
                [
                    FlightQuery("HAN", "SIN", OUT, adults=2),
                    FlightQuery("HAN", "SIN", BACK, adults=2),
                ]
            )
        self.assertEqual(len(client.batches), 2)
        self.assertEqual(results[0], (answered,))
        self.assertIsInstance(results[1], SweepTransportError)

    def test_round_trip_batch_error_after_send_settles_each_trip_without_resending(self) -> None:
        class Client:
            def __init__(self) -> None:
                self.batches: list[list[str]] = []

            def get_many(self, urls, *, timeout):
                self.batches.append(list(urls))
                raise RuntimeError("round-trip batch broke after sending")

            def close(self) -> None:
                return None

        client = Client()
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=client)
        results = source.fetch_many(
            [
                RoundTrip("HAN", "SIN", OUT, BACK, adults=2, max_stops=0),
                RoundTrip("HAN", "SIN", OUT, BACK + timedelta(days=1), adults=2, max_stops=0),
            ]
        )
        self.assertEqual(len(client.batches), 1)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(isinstance(item, RuntimeError) for item in results))
