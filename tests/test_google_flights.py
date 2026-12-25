from __future__ import annotations

import _isolate  # noqa: F401
import base64
import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from viajante import google_flights
from viajante.flight_offers import _normalize_offer
from viajante.google_capabilities import GoogleFlightsUnsupported
from viajante.google_flights import (
    GoogleFlightsBlocked,
    GoogleFlightsMarkupError,
    NoFlightsFound,
    _consent_reject_form,
    _is_consent_interstitial,
    build_search_params,
    build_search_url,
    google_flights_url,
    looks_blocked,
)
from viajante.google_flights_detail import (
    EMPTY_STATE_TEXT,
    GoogleFlightsSource,
    extract_main_html,
    parse_flight_cards,
    parse_http_flight_cards,
)
from viajante.google_flights_rpc import (
    CompactParseMiss,
    EmptyShoppingResults,
    ShoppingRejected,
    parse_shopping_body,
)
from viajante.models import FlightLeg, FlightQuery, MultiCity, RoundTrip
from viajante.tfs import _encode_legs, _varint, encode_tfs

GOLDEN_TFS_DIRECT = "GhwSCjIwMjYtMTItMDQoAGoFEgNNQURyBRIDQkNOQgEBSAGYAQI="
GOLDEN_TFS_ONE_STOP = "GhwSCjIwMjYtMTItMDQoAWoFEgNNQURyBRIDQkNOQgEBSAGYAQI="
GOLDEN_TFS_TWO_STOP = "GhwSCjIwMjYtMTItMDQoAmoFEgNNQURyBRIDQkNOQgEBSAGYAQI="
GOLDEN_TFS_TWO_ADULTS = "GhwSCjIwMjYtMTItMDQoAGoFEgNNQURyBRIDQkNOQgIBAUgBmAEC"
GOLDEN_TFS_BUSINESS = "GhwSCjIwMjYtMTItMDQoAGoFEgNNQURyBRIDQkNOQgEBSAOYAQI="
GOLDEN_TFS_ROUND_TRIP = (
    "GhwSCjIwMjYtMTAtMDkoAWoFEgNNQURyBRIDT1BPGhwSCjIwMjYtMTAtMTIoAWoFEgNPUE9yBRIDTUFEQgEBSAGYAQE="
)
GOLDEN_URL_DIRECT = (
    "https://www.google.com/travel/flights?"
    "tfs=GhwSCjIwMjYtMTItMDQoAGoFEgNNQURyBRIDQkNOQgEBSAGYAQI%3D"
    "&hl=en&tfu=EgQIABABIgA&curr=EUR"
)


def _uvarint(buf: bytes, index: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        byte = buf[index]
        index += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, index
        shift += 7


def _proto_fields(buf: bytes) -> list[tuple[int, object]]:
    index = 0
    fields: list[tuple[int, object]] = []
    while index < len(buf):
        key, index = _uvarint(buf, index)
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, index = _uvarint(buf, index)
            fields.append((field, value))
        elif wire == 2:
            length, index = _uvarint(buf, index)
            fields.append((field, buf[index : index + length]))
            index += length
        else:
            raise AssertionError(f"unexpected tfs wire {wire}")
    return fields


def _tfs_leg(payload: object) -> tuple[str, str, str]:
    assert isinstance(payload, bytes)
    inner = dict(_proto_fields(payload))
    origin_msg = inner[13]
    destination_msg = inner[14]
    day = inner[2]
    assert isinstance(origin_msg, bytes)
    assert isinstance(destination_msg, bytes)
    assert isinstance(day, bytes)
    origin = dict(_proto_fields(origin_msg))[2]
    destination = dict(_proto_fields(destination_msg))[2]
    assert isinstance(origin, bytes)
    assert isinstance(destination, bytes)
    return origin.decode("ascii"), destination.decode("ascii"), day.decode("ascii")


def build_card(
    *,
    airline: str = "Iberia",
    departure: str = "08:40",
    arrival: str = "11:30",
    duration: str = "2 hr 50 min",
    stops: str = "Nonstop",
    price: str = "€129",
    aria_label: str | None = None,
    impact_itinerary: str | None = None,
) -> str:
    owned = ""
    if aria_label:
        owned += f'<div aria-label="{aria_label}"></div>'
    if impact_itinerary:
        owned += (
            "<div data-travelimpactmodelwebsiteurl="
            '"https://www.travelimpactmodel.org/lookup/flight?itinerary='
            f'{impact_itinerary}"></div>'
        )
    return (
        "<li>"
        f"{owned}"
        f'<div class="sSHqwe tPgKwe ogfYpf"><span>{airline}</span></div>'
        f'<span class="mv1WYe"><div>{departure}</div><div>{arrival}</div></span>'
        f'<div class="Ak5kof"><div>{duration}</div></div>'
        f'<div class="BbR8Ec"><div class="ogfYpf">{stops}</div></div>'
        f'<div class="YMlIz FpEdX"><span>{price}</span></div>'
        "</li>"
    )


def build_results_page(*cards: str, include_other: bool = False) -> str:
    best = f'<div jsname="IWWDBc"><ul class="Rk10dc">{"".join(cards)}</ul></div>'
    if not include_other:
        return best
    other = (
        '<div jsname="YdtKid"><ul class="Rk10dc">'
        + build_card(airline="Vueling", price="€99", stops="1 stop")
        + "<li><div>More flights</div></li>"
        + "</ul></div>"
    )
    return best + other


def build_empty_page() -> str:
    return f'<div class="QEk4oc BgYkof"><div>{EMPTY_STATE_TEXT}</div></div>'


class QueryEncodingTests(unittest.TestCase):
    def test_direct_query_matches_the_golden_url(self) -> None:
        query = FlightQuery("MAD", "BCN", date(2026, 12, 4), max_stops=0)
        self.assertEqual(build_search_url(query, currency="EUR"), GOLDEN_URL_DIRECT)
        params = build_search_params(query, currency="EUR")
        self.assertEqual(params["tfs"], GOLDEN_TFS_DIRECT)
        self.assertEqual(params["hl"], "en")
        self.assertEqual(params["curr"], "EUR")
        self.assertEqual(params["tfu"], "EgQIABABIgA")

    def test_one_stop_query_changes_only_the_max_stops_field(self) -> None:
        query = FlightQuery("MAD", "BCN", date(2026, 12, 4), max_stops=1)
        params = build_search_params(query, currency="EUR")
        self.assertEqual(params["tfs"], GOLDEN_TFS_ONE_STOP)
        parsed = parse_qs(urlparse(build_search_url(query, currency="EUR")).query)
        self.assertEqual(parsed["tfs"], [GOLDEN_TFS_ONE_STOP])
        self.assertEqual(parsed["hl"], ["en"])
        self.assertEqual(parsed["curr"], ["EUR"])
        self.assertEqual(parsed["tfu"], ["EgQIABABIgA"])

    def test_two_adults_query_matches_the_golden_tfs(self) -> None:
        params = build_search_params(
            FlightQuery("MAD", "BCN", date(2026, 12, 4), max_stops=0, adults=2),
            currency="EUR",
        )
        self.assertEqual(params["tfs"], GOLDEN_TFS_TWO_ADULTS)
        self.assertEqual(params["hl"], "en")
        self.assertEqual(params["curr"], "EUR")

    def test_google_flights_url_opens_the_results_page_in_a_browser(self) -> None:
        # A browser shows the Flights home for /travel/flights?tfs= (the sweep's fetch path)
        # and for a lone booking_token; /travel/flights/search?tfs= opens the results.
        query = FlightQuery("MAD", "BCN", date(2026, 12, 4), max_stops=0)
        url = google_flights_url(query, currency="EUR")
        self.assertEqual(
            url, GOLDEN_URL_DIRECT.replace("/travel/flights?", "/travel/flights/search?")
        )
        self.assertNotIn("booking_token", url or "")

    def test_google_flights_url_encodes_multi_city_from_owned_tfs(self) -> None:
        trip = MultiCity(
            (
                FlightLeg("JFK", "LHR", date(2026, 9, 1)),
                FlightLeg("LHR", "CDG", date(2026, 9, 3)),
            )
        )
        url = google_flights_url(trip, currency="EUR")
        parsed = parse_qs(urlparse(url).query)
        self.assertEqual(parsed["tfs"], [encode_tfs(trip)])
        self.assertEqual(parsed["hl"], ["en"])

    def test_google_flights_url_keeps_occupancy_and_currency(self) -> None:
        solo = google_flights_url(
            FlightQuery("JFK", "LHR", date(2026, 12, 4), max_stops=0), currency="EUR"
        )
        family = google_flights_url(
            FlightQuery(
                "JFK",
                "LHR",
                date(2026, 12, 4),
                max_stops=0,
                adults=2,
                children=1,
            ),
            currency="USD",
            country="US",
        )
        parsed = parse_qs(urlparse(family).query)
        self.assertEqual(parsed["hl"], ["en"])
        self.assertEqual(parsed["curr"], ["USD"])
        self.assertEqual(parsed["gl"], ["US"])
        self.assertNotEqual(parsed["tfs"], parse_qs(urlparse(solo).query)["tfs"])

    def test_business_cabin_query_matches_the_golden_tfs(self) -> None:
        params = build_search_params(
            FlightQuery(
                "MAD",
                "BCN",
                date(2026, 12, 4),
                max_stops=0,
                cabin="business",
            ),
            currency="EUR",
        )
        self.assertEqual(params["tfs"], GOLDEN_TFS_BUSINESS)
        self.assertEqual(params["hl"], "en")
        self.assertEqual(params["curr"], "EUR")

    def test_two_stop_one_way_uses_tfs_field_five_value_two(self) -> None:
        encoded = _encode_legs(
            (FlightLeg("MAD", "BCN", date(2026, 12, 4), max_stops=2),),
            adults=1,
            cabin="economy",
            trip_kind=2,
        )
        self.assertEqual(encoded, GOLDEN_TFS_TWO_STOP)
        self.assertIn(b"\x28\x02", base64.b64decode(encoded))

    def test_child_and_lap_infant_use_distinct_passenger_types(self) -> None:
        encoded = _encode_legs(
            (FlightLeg("JFK", "LHR", date(2026, 12, 4), max_stops=0),),
            adults=2,
            children=1,
            infants_in_seat=1,
            infants_on_lap=1,
            cabin="economy",
            trip_kind=2,
        )
        packed = base64.b64decode(encoded)
        # Field 8 packed enums, in encoder order (adults, child, seated
        # infant, lap infant): adult=1, child=2, infant in seat=4,
        # infant on lap=3. Google's enum puts lap before seat; the reverse
        # priced a lap infant as a seated infant.
        self.assertIn(b"\x42\x05\x01\x01\x02\x04\x03", packed)
        two_adults = base64.b64decode(GOLDEN_TFS_TWO_ADULTS)
        self.assertIn(b"\x42\x02\x01\x01", two_adults)
        self.assertNotIn(b"\x02\x04\x03", two_adults)

    def test_lap_and_seat_infant_codes_are_pinned_separately(self) -> None:
        # Each infant kind alone, so a swap cannot hide behind both codes
        # being present in one packed field.
        leg = (FlightLeg("JFK", "LHR", date(2026, 12, 4), max_stops=0),)
        lap = base64.b64decode(
            _encode_legs(leg, adults=2, infants_on_lap=1, cabin="economy", trip_kind=2)
        )
        seat = base64.b64decode(
            _encode_legs(leg, adults=2, infants_in_seat=1, cabin="economy", trip_kind=2)
        )
        # Field 8, length 3: two adults (1, 1) then lap=3 / seat=4.
        self.assertIn(b"\x42\x03\x01\x01\x03", lap)
        self.assertNotIn(b"\x42\x03\x01\x01\x04", lap)
        self.assertIn(b"\x42\x03\x01\x01\x04", seat)
        self.assertNotIn(b"\x42\x03\x01\x01\x03", seat)

    def test_negative_varint_is_refused_instead_of_looping(self) -> None:
        # A negative int never shifts down to zero; the encoder must raise, not hang.
        with self.assertRaisesRegex(ValueError, "must not be negative"):
            _varint(-1)
        self.assertEqual(_varint(300), b"\xac\x02")

    def test_round_trip_repeats_flight_data_and_sets_trip_kind(self) -> None:
        trip = RoundTrip("MAD", "OPO", date(2026, 10, 9), date(2026, 10, 12), max_stops=1)
        self.assertEqual(encode_tfs(trip), GOLDEN_TFS_ROUND_TRIP)
        self.assertEqual(build_search_params(trip, currency="EUR")["tfs"], GOLDEN_TFS_ROUND_TRIP)

    def test_carrier_filters_encode_per_leg_fields_six_and_seven(self) -> None:
        trip = FlightQuery(
            "MAD",
            "BCN",
            date(2026, 12, 4),
            max_stops=1,
            airlines=("IB", "VY"),
            exclude_airlines=("FR",),
            alliances=("oneworld",),
            exclude_alliances=("star",),
        )
        fields = _proto_fields(base64.b64decode(encode_tfs(trip)))
        (leg,) = [payload for field, payload in fields if field == 3]
        leg_fields = _proto_fields(leg)
        include = [value.decode("ascii") for field, value in leg_fields if field == 6]
        exclude = [value.decode("ascii") for field, value in leg_fields if field == 7]
        self.assertEqual(include, ["IB", "VY", "ONEWORLD"])
        self.assertEqual(exclude, ["FR", "STAR_ALLIANCE"])

    def test_multi_city_tfs_repeats_legs_and_sets_trip_kind(self) -> None:
        trip = MultiCity(
            (
                FlightLeg("JFK", "LHR", date(2026, 9, 1)),
                FlightLeg("LHR", "CDG", date(2026, 9, 3)),
            )
        )
        encoded = encode_tfs(trip)
        fields = _proto_fields(base64.b64decode(encoded))
        flights = [payload for field, payload in fields if field == 3]
        self.assertEqual(len(flights), 2)
        self.assertEqual(_tfs_leg(flights[0]), ("JFK", "LHR", "2026-09-01"))
        self.assertEqual(_tfs_leg(flights[1]), ("LHR", "CDG", "2026-09-03"))
        self.assertEqual([value for field, value in fields if field == 19], [3])
        self.assertEqual(
            encoded,
            _encode_legs(trip.legs, adults=1, cabin="economy", trip_kind=3),
        )

    def test_open_jaw_yvr_lhr_lgw_encodes_tfs(self) -> None:
        trip = MultiCity(
            (
                FlightLeg("YVR", "LHR", date(2026, 10, 9)),
                FlightLeg("LGW", "YVR", date(2026, 10, 13)),
            )
        )
        encoded = encode_tfs(trip)
        fields = _proto_fields(base64.b64decode(encoded))
        flights = [payload for field, payload in fields if field == 3]
        self.assertEqual(
            [_tfs_leg(payload) for payload in flights],
            [("YVR", "LHR", "2026-10-09"), ("LGW", "YVR", "2026-10-13")],
        )
        self.assertEqual([value for field, value in fields if field == 19], [3])
        params = build_search_params(trip, currency="EUR")
        self.assertEqual(params["tfs"], encoded)
        self.assertEqual(params["hl"], "en")
        parsed = parse_qs(urlparse(build_search_url(trip, currency="EUR")).query)
        self.assertEqual(parsed["tfs"], [encoded])
        self.assertEqual(parsed["hl"], ["en"])

    def test_html_lang_and_currency_args_reach_url_params(self) -> None:
        params = build_search_params(
            FlightQuery("JFK", "LHR", date(2026, 12, 4), max_stops=0),
            html_lang="en",
            currency="USD",
        )
        self.assertEqual(params["hl"], "en")
        self.assertEqual(params["curr"], "USD")
        self.assertNotIn("gl", params)

    def test_country_arg_reaches_url_params(self) -> None:
        params = build_search_params(
            FlightQuery("JFK", "LHR", date(2026, 12, 4), max_stops=0),
            html_lang="en",
            currency="GBP",
            country="GB",
        )
        self.assertEqual(params["hl"], "en")
        self.assertEqual(params["curr"], "GBP")
        self.assertEqual(params["gl"], "GB")


class OwnedCardParserTests(unittest.TestCase):
    def test_nonstop_survives_direct_only_search(self) -> None:
        card = parse_flight_cards(build_results_page(build_card(stops="Nonstop")))[0]
        offer = _normalize_offer(card, max_stops=0)
        self.assertIsNotNone(offer)
        assert offer is not None
        self.assertEqual(offer.stops, "Nonstop")
        self.assertEqual(offer.stops_count, 0)

    def test_every_priced_card_is_kept(self) -> None:
        cards_html = [build_card(price=f"€{eur}", stops="Nonstop") for eur in (129, 154, 188)]
        cards = parse_flight_cards(build_results_page(*cards_html))
        self.assertEqual(len(cards), 3)
        kept = [
            offer
            for offer in (_normalize_offer(card, max_stops=0) for card in cards)
            if offer is not None
        ]
        self.assertEqual(len(kept), 3)

    def test_secondary_group_keeps_priced_cards_and_skips_structural_rows(self) -> None:
        cards = parse_flight_cards(build_results_page(build_card(price="€129"), include_other=True))
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[1].airline, "Vueling")
        self.assertEqual(cards[1].price, "€99")

    def test_html_fallback_keeps_owned_layover_and_flight_numbers(self) -> None:
        label = (
            "Departs at 1:05 PM and arrives at 7:30 PM. Total duration 6 hr 25 min. "
            "Layover (1 of 1) is a 2 hr 25 min layover at Amsterdam Airport Schiphol "
            "in Amsterdam."
        )
        card = parse_flight_cards(
            build_results_page(
                build_card(
                    airline="KLM",
                    departure="1:05 PM on Wed, Nov 18",
                    arrival="7:30 PM on Wed, Nov 18",
                    duration="6 hr 25 min",
                    stops="1 stop",
                    price="€109",
                    aria_label=label,
                    impact_itinerary="MAD-AMS-KL-1504-20261118,AMS-PRG-KL-1359-20261118",
                )
            )
        )[0]
        self.assertEqual(card.layover_city, "Amsterdam")
        self.assertAlmostEqual(card.layover_hours or 0, 2 + 25 / 60)
        self.assertEqual(card.flight_numbers, ("KL1504", "KL1359"))
        self.assertEqual(card.legs[0].segments[0].origin, "MAD")
        self.assertEqual(card.legs[0].segments[0].carrier, "KL")
        self.assertEqual(card.legs[0].segments[0].departure_date, date(2026, 11, 18))
        self.assertEqual(card.legs[0].segments[1].destination, "PRG")
        offer = _normalize_offer(card, max_stops=1)
        assert offer is not None
        self.assertEqual(offer.departure, "13:05")
        self.assertEqual(offer.arrival, "19:30")
        self.assertEqual(offer.layover_city, "Amsterdam")
        self.assertEqual(offer.flight_numbers, ("KL1504", "KL1359"))

    def test_html_layover_keeps_longest_stop_and_digit_carrier(self) -> None:
        label = (
            "Layover (1 of 2) is a 35 min layover at Brussels Airport in Brussels. "
            "Layover (2 of 2) is a 10 hr layover at Frankfurt Airport in Frankfurt am Main."
        )
        card = parse_flight_cards(
            build_results_page(
                build_card(
                    stops="2 stops",
                    aria_label=label,
                    impact_itinerary="ATH-PRG-A3-701-20261118",
                )
            )
        )[0]
        self.assertEqual(card.layover_city, "Frankfurt am Main")
        self.assertEqual(card.layover_hours, 10.0)
        self.assertEqual(card.flight_numbers, ("A3701",))
        self.assertEqual(card.legs[0].segments[0].carrier, "A3")

    def test_plain_html_card_does_not_invent_layover_or_flight_numbers(self) -> None:
        card = parse_flight_cards(build_results_page(build_card(stops="1 stop")))[0]
        self.assertIsNone(card.layover_city)
        self.assertIsNone(card.layover_hours)
        self.assertIsNone(card.flight_numbers)
        self.assertEqual(card.legs, ())

    def test_one_stop_is_filtered_by_max_stops_but_kept_otherwise(self) -> None:
        card = parse_flight_cards(build_results_page(build_card(stops="1 stop")))[0]
        self.assertIsNone(_normalize_offer(card, max_stops=0))
        offer = _normalize_offer(card, max_stops=1)
        self.assertIsNotNone(offer)
        assert offer is not None
        self.assertEqual(offer.stops, "1 stop")
        self.assertEqual(offer.stops_count, 1)

    def test_raw_price_and_duration_reach_the_offer(self) -> None:
        card = parse_flight_cards(
            build_results_page(build_card(price="€1,234.56", duration="2 hr 50 min"))
        )[0]
        self.assertEqual(card.price, "€1,234.56")
        offer = _normalize_offer(card, max_stops=1)
        assert offer is not None
        self.assertEqual(offer.price_text, "€1,234.56")
        self.assertEqual(offer.price, 1234.56)
        self.assertAlmostEqual(offer.duration_hours or 0, 2 + 50 / 60)

    def test_spanish_stop_labels_are_raw_only(self) -> None:
        card = parse_flight_cards(
            build_results_page(build_card(stops="Sin escalas", price="1.234,56 €"))
        )[0]
        self.assertEqual(card.stops, "Sin escalas")
        self.assertEqual(card.price, "1.234,56 €")
        skipped = _normalize_offer(card, max_stops=0)
        self.assertIsNone(skipped)
        self.assertIsNone(_normalize_offer(card, max_stops=1))

    def test_cards_beat_stale_empty_state_markup(self) -> None:
        html = build_empty_page() + build_results_page(build_card(price="€88"))
        cards = parse_flight_cards(html)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].price, "€88")

    def test_explicit_empty_state_raises_no_flights_found(self) -> None:
        with self.assertRaises(NoFlightsFound) as ctx:
            parse_flight_cards(build_empty_page())
        self.assertEqual(ctx.exception.observed_text, EMPTY_STATE_TEXT)

    def test_empty_card_list_is_no_flights_found(self) -> None:
        with self.assertRaises(NoFlightsFound):
            parse_flight_cards('<div jsname="IWWDBc"><ul class="Rk10dc"></ul></div>')

    def test_unknown_markup_raises_markup_error(self) -> None:
        html = "<div>" + ("completely unrelated page " * 20) + "</div>"
        with self.assertRaises(GoogleFlightsMarkupError):
            parse_flight_cards(html)

    def test_short_unknown_shell_is_blocked(self) -> None:
        html = "x" * 89
        with self.assertRaises(GoogleFlightsBlocked) as ctx:
            parse_flight_cards(html)
        self.assertIn("short unknown shell", str(ctx.exception))
        self.assertIn("89", str(ctx.exception))


def _http_page(inner: str) -> str:
    return (
        f'<html><body><div role="main">{inner}</div>'
        "<footer>chrome chrome chrome</footer></body></html>"
    )


class HttpSweepParseTests(unittest.TestCase):
    def test_block_message_omits_redirect_and_search_parameters(self) -> None:
        response = google_flights.SweepHttpResponse(
            200, "unusual traffic", "https://consent.google.com/c/o?continue=private"
        )
        with self.assertRaises(GoogleFlightsBlocked) as ctx:
            google_flights.raise_for_sweep_response(response, "https://google.com/?q=private")
        self.assertIn("consent.google.com", str(ctx.exception))
        self.assertNotIn("private", str(ctx.exception))

    def test_http_body_yields_the_same_raw_cards(self) -> None:
        html = _http_page(build_results_page(build_card(price="€39", airline="Vueling")))
        cards = parse_http_flight_cards(html)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].airline, "Vueling")
        self.assertEqual(cards[0].price, "€39")
        self.assertEqual(cards[0].stops, "Nonstop")
        offer = _normalize_offer(cards[0], max_stops=1)
        assert offer is not None
        self.assertEqual(offer.price_text, "€39")
        self.assertEqual(offer.price, 39.0)

    def test_extract_main_drops_chrome_outside_main(self) -> None:
        inner = build_results_page(build_card(price="€88"))
        extracted = extract_main_html(_http_page(inner))
        self.assertIn("€88", extracted)
        self.assertNotIn("chrome chrome chrome", extracted)

    def test_http_empty_state_is_no_flights(self) -> None:
        with self.assertRaises(NoFlightsFound):
            parse_http_flight_cards(_http_page(build_empty_page()))

    def test_http_unknown_shell_is_markup_error(self) -> None:
        inner = "<div>" + ("completely unrelated page " * 20) + "</div>"
        with self.assertRaises(GoogleFlightsMarkupError):
            parse_http_flight_cards(_http_page(inner))

    def test_consent_and_sorry_urls_are_blocks(self) -> None:
        self.assertTrue(looks_blocked("<html></html>", "https://consent.google.com/ml"))
        self.assertTrue(looks_blocked("<html></html>", "https://www.google.com/sorry/index"))
        self.assertTrue(looks_blocked("Our systems have detected unusual traffic", ""))
        self.assertFalse(looks_blocked(_http_page(build_results_page(build_card())), ""))

    def test_consent_reject_form_prefers_set_eom(self) -> None:
        html = """
        <form action="/save">
          <input name="continue" value="https://www.google.com/travel/flights">
          <input name="escs" value="tok">
          <input name="set_sc" value="true">
          <input name="set_eom" value="false">
        </form>
        <form action="/save">
          <input name="continue" value="https://www.google.com/travel/flights">
          <input name="escs" value="tok">
          <input name="set_eom" value="true">
        </form>
        """
        url = "https://consent.google.com/m?continue=https://www.google.com/travel/flights"
        parsed = _consent_reject_form(html, url)
        self.assertIsNotNone(parsed)
        action, data = parsed
        self.assertEqual(action, "https://consent.google.com/save")
        self.assertEqual(data["set_eom"], "true")
        self.assertNotIn("set_sc", data)

    def test_consent_reject_form_skips_sorry(self) -> None:
        html = '<form action="/save"><input name="set_eom" value="true"></form>'
        self.assertFalse(_is_consent_interstitial("https://www.google.com/sorry/index"))
        self.assertIsNone(_consent_reject_form(html, "https://www.google.com/sorry/index"))


def _itinerary(
    *,
    airline: str = "Iberia",
    code: str = "IB",
    dep: tuple[int, int] = (8, 40),
    arr: tuple[int, int] = (11, 30),
    minutes: int = 170,
    price: int = 129,
    legs: int = 1,
    bags: tuple[int, int] | None = None,
) -> list[object]:
    flight = [
        code,
        [airline],
        [[] for _ in range(legs)],
        "JFK",
        None,
        list(dep),
        "LHR",
        None,
        list(arr),
        minutes,
    ]
    fare: list[object] = [[None, price], "tok"]
    if bags is not None:
        fare.append(list(bags))
    return [flight, fare]


def _compact_body(*itineraries: list[object], other: tuple[list[object], ...] = ()) -> str:
    data: list[object] = [
        None,
        None,
        [list(itineraries), None, False],
        [list(other), len(other), False],
    ]
    wrb = [["wrb.fr", None, json.dumps(data, separators=(",", ":"))]]
    raw = json.dumps(wrb, separators=(",", ":"))
    return f")]}}'\n\n{len(raw)}\n{raw}"


class ShoppingRpcTests(unittest.TestCase):
    def test_compact_price_text_uses_quote_currency_not_a_euro_glyph(self) -> None:
        item = _itinerary(price=199)
        euro = parse_shopping_body(_compact_body(item), currency="EUR")[0]
        usd = parse_shopping_body(_compact_body(item), currency="USD")[0]
        self.assertEqual(euro.price, "€199")
        self.assertEqual(usd.price, "199 USD")
        self.assertNotIn("€", usd.price)

    def test_journey_list_keeps_outbound_clocks_and_package_price(self) -> None:
        outbound = _itinerary(airline="Iberia", dep=(8, 0), arr=(9, 10), minutes=70, price=40)[0]
        inbound = _itinerary(airline="Iberia", dep=(18, 0), arr=(19, 20), minutes=80, price=40)[0]
        item = [[outbound, inbound], [[None, 199], "tok"]]
        card = parse_shopping_body(_compact_body(item), currency="EUR")[0]
        self.assertEqual(card.departure, "08:00")
        self.assertEqual(card.arrival, "09:10")
        self.assertEqual(card.price, "€199")
        self.assertEqual(card.booking_token, "tok")
        self.assertEqual(len(card.legs), 2)
        self.assertEqual(card.legs[1].departure, "18:00")
        self.assertEqual(card.legs[1].arrival, "19:20")
        offer = _normalize_offer(card, max_stops=1)
        assert offer is not None
        self.assertEqual(len(offer.legs), 2)
        self.assertEqual(offer.legs[1].departure, "18:00")
        self.assertEqual(offer.to_dict(currency="EUR")["legs"][1]["arrival"], "19:20")

    def test_wrapped_round_trip_pair_keeps_return_leg(self) -> None:
        outbound = _itinerary(airline="Iberia", dep=(8, 0), arr=(9, 10), minutes=70, price=40)[0]
        inbound = _itinerary(airline="TAP", dep=(18, 0), arr=(19, 20), minutes=80, price=40)[0]
        inbound[3] = "OPO"
        inbound[6] = "JFK"
        item = [[[outbound], [inbound]], [[None, 199], "tok"]]
        card = parse_shopping_body(_compact_body(item), currency="EUR")[0]
        self.assertEqual(len(card.legs), 2)
        self.assertEqual(card.legs[0].departure, "08:00")
        self.assertEqual(card.legs[1].departure, "18:00")
        self.assertEqual(card.legs[1].arrival, "19:20")
        offer = _normalize_offer(card, max_stops=1)
        assert offer is not None
        data = offer.to_dict(currency="EUR")
        self.assertEqual(len(data["legs"]), 2)
        self.assertEqual(data["legs"][1]["departure"], "18:00")
        self.assertEqual(data["legs"][1]["arrival"], "19:20")

    def test_sibling_return_flight_keeps_return_leg(self) -> None:
        outbound = _itinerary(airline="Iberia", dep=(8, 0), arr=(9, 10), minutes=70, price=40)[0]
        inbound = _itinerary(airline="Iberia", dep=(18, 0), arr=(19, 20), minutes=80, price=40)[0]
        inbound[3] = "OPO"
        inbound[6] = "JFK"
        item = [outbound, [[None, 199], "tok"], inbound]
        card = parse_shopping_body(_compact_body(item), currency="EUR")[0]
        self.assertEqual(len(card.legs), 2)
        self.assertEqual(card.legs[1].arrival, "19:20")
        offer = _normalize_offer(card, max_stops=1)
        assert offer is not None
        self.assertEqual(len(offer.to_dict(currency="EUR")["legs"]), 2)

    def test_live_shaped_round_trip_keeps_return_airports(self) -> None:
        day_out = [2026, 10, 9]
        day_back = [2026, 10, 12]
        outbound = _live_flight(
            code="TP",
            airline="Tap Air Portugal",
            legs=[
                _live_leg(
                    origin="JFK",
                    origin_name="John F. Kennedy International Airport",
                    dest="OPO",
                    dest_name="Francisco Sá Carneiro Airport",
                    dep=[8, 0],
                    arr=[9, 10],
                    minutes=70,
                    dep_date=day_out,
                    arr_date=day_out,
                )
            ],
            origin="JFK",
            dest="OPO",
            dep_date=day_out,
            dep=[8, 0],
            arr_date=day_out,
            arr=[9, 10],
            minutes=70,
        )
        inbound = _live_flight(
            code="TP",
            airline="Tap Air Portugal",
            legs=[
                _live_leg(
                    origin="OPO",
                    origin_name="Francisco Sá Carneiro Airport",
                    dest="JFK",
                    dest_name="John F. Kennedy International Airport",
                    dep=[18, 0],
                    arr=[19, 20],
                    minutes=80,
                    dep_date=day_back,
                    arr_date=day_back,
                )
            ],
            origin="OPO",
            dest="JFK",
            dep_date=day_back,
            dep=[18, 0],
            arr_date=day_back,
            arr=[19, 20],
            minutes=80,
        )
        item = [[outbound, inbound], [[None, 199], "tok"]]
        card = parse_shopping_body(_compact_body(item), currency="EUR")[0]
        self.assertEqual(len(card.legs), 2)
        self.assertEqual(card.legs[0].departure, "08:00")
        self.assertEqual(card.legs[1].departure, "18:00")
        self.assertEqual(card.legs[1].arrival, "19:20")
        offer = _normalize_offer(card, max_stops=1)
        assert offer is not None
        data = offer.to_dict(currency="EUR")
        self.assertEqual(len(data["legs"]), 2)
        self.assertEqual(data["legs"][1]["arrival"], "19:20")

    def test_round_trip_flight_numbers_cover_both_journeys(self) -> None:
        day_out = [2026, 10, 9]
        day_back = [2026, 10, 12]
        outbound = _live_flight(
            code="TP",
            airline="Tap Air Portugal",
            legs=[
                _live_leg(
                    origin="JFK",
                    origin_name="John F. Kennedy International Airport",
                    dest="OPO",
                    dest_name="Francisco Sá Carneiro Airport",
                    dep=[8, 0],
                    arr=[9, 10],
                    minutes=70,
                    dep_date=day_out,
                    arr_date=day_out,
                    number="1013",
                )
            ],
            origin="JFK",
            dest="OPO",
            dep_date=day_out,
            dep=[8, 0],
            arr_date=day_out,
            arr=[9, 10],
            minutes=70,
        )
        inbound = _live_flight(
            code="IB",
            airline="Iberia",
            legs=[
                _live_leg(
                    origin="OPO",
                    origin_name="Francisco Sá Carneiro Airport",
                    dest="JFK",
                    dest_name="John F. Kennedy International Airport",
                    dep=[18, 0],
                    arr=[19, 20],
                    minutes=80,
                    dep_date=day_back,
                    arr_date=day_back,
                    code="IB",
                    number="6250",
                    airline="Iberia",
                )
            ],
            origin="OPO",
            dest="JFK",
            dep_date=day_back,
            dep=[18, 0],
            arr_date=day_back,
            arr=[19, 20],
            minutes=80,
        )
        card = parse_shopping_body(
            _compact_body([[outbound, inbound], [[None, 199], "tok"]]), currency="EUR"
        )[0]
        self.assertEqual(card.flight_numbers, ("TP1013", "IB6250"))
        self.assertEqual(card.airline_codes, ("TP", "IB"))

    def test_a_leg_without_an_ident_does_not_publish_a_partial_number_list(self) -> None:
        day = [2026, 10, 9]
        known = _live_leg(
            origin="JFK",
            origin_name="John F. Kennedy International Airport",
            dest="LIS",
            dest_name="Humberto Delgado Airport",
            dep=[13, 40],
            arr=[14, 5],
            minutes=85,
            dep_date=day,
            arr_date=day,
            number="1013",
        )
        unknown = _live_leg(
            origin="LIS",
            origin_name="Humberto Delgado Airport",
            dest="OPO",
            dest_name="Francisco Sá Carneiro Airport",
            dep=[16, 0],
            arr=[17, 5],
            minutes=65,
            dep_date=day,
            arr_date=day,
            number="1922",
        )
        unknown[22] = None
        flight = _live_flight(
            code="TP",
            airline="Tap Air Portugal",
            legs=[known, unknown],
            origin="JFK",
            dest="OPO",
            dep_date=day,
            dep=[13, 40],
            arr_date=day,
            arr=[17, 5],
            minutes=205,
        )
        card = parse_shopping_body(_compact_body(_priced(flight, 199)), currency="EUR")[0]
        self.assertIsNone(card.legs[0].segments[1].flight_number)
        self.assertIsNone(card.flight_numbers)

    def test_outbound_only_compact_does_not_invent_a_return_leg(self) -> None:
        # Packaged --trip rt still encodes return_date on the query. If the
        # shopping body only has the outbound flight, we must not fake a return.
        card = parse_shopping_body(_compact_body(_iberia_late_nonstop()), currency="EUR")[0]
        self.assertEqual(len(card.legs), 1)
        offer = _normalize_offer(card, max_stops=1)
        assert offer is not None
        self.assertEqual(len(offer.to_dict(currency="EUR")["legs"]), 1)

    def test_compact_body_yields_raw_card_fields(self) -> None:
        body = _compact_body(
            _itinerary(
                airline="Air Europa",
                dep=(17, 5),
                arr=(21, 10),
                minutes=245,
                price=83,
                legs=2,
            )
        )
        cards = parse_shopping_body(body, currency="EUR")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].airline, "Air Europa")
        self.assertEqual(cards[0].departure, "17:05")
        self.assertEqual(cards[0].arrival, "21:10")
        self.assertEqual(cards[0].duration, "4 hr 5 min")
        self.assertEqual(cards[0].stops, "1 stop")
        self.assertEqual(cards[0].price, "€83")
        offer = _normalize_offer(cards[0], max_stops=1)
        assert offer is not None
        self.assertEqual(offer.price, 83.0)
        self.assertEqual(offer.stops_count, 1)
        self.assertEqual(offer.duration_hours, 4 + 5 / 60)
        self.assertIsNone(cards[0].checked_bags)
        self.assertIsNone(cards[0].carry_on)
        self.assertNotIn("checked_bags", offer.to_dict(currency="EUR"))
        self.assertNotIn("carry_on", offer.to_dict(currency="EUR"))

    def test_fare_bags_pair_is_parsed_and_otherwise_omitted(self) -> None:
        with_bags = parse_shopping_body(
            _compact_body(_itinerary(price=91, bags=(1, 1))), currency="EUR"
        )[0]
        self.assertEqual(with_bags.checked_bags, 1)
        self.assertEqual(with_bags.carry_on, 1)
        offer = _normalize_offer(with_bags, max_stops=1)
        assert offer is not None
        self.assertEqual(offer.checked_bags, 1)
        self.assertEqual(offer.carry_on, 1)
        self.assertEqual(offer.to_dict(currency="EUR")["checked_bags"], 1)
        self.assertFalse(offer.needs_bag_verify)
        self.assertEqual(offer.baggage_buffer, 0)
        missing = parse_shopping_body(_compact_body(_itinerary(price=91)), currency="EUR")[0]
        self.assertIsNone(missing.checked_bags)
        self.assertIsNone(missing.carry_on)

    def test_owned_bags_fixture_parses_the_fare_pair(self) -> None:
        body = (Path(__file__).resolve().parent / "bench" / "shopping-bags.wrb").read_text(
            encoding="utf-8"
        )
        card = parse_shopping_body(body, currency="EUR")[0]
        self.assertEqual(card.airline, "Ryanair")
        self.assertEqual(card.checked_bags, 1)
        self.assertEqual(card.carry_on, 1)
        self.assertEqual(card.price, "€64")

    def test_missing_itinerary_arrival_uses_last_leg(self) -> None:
        item = _itinerary(dep=(13, 40), arr=(16, 20), minutes=160, price=74, legs=2)
        item[0][8] = None
        first = [None] * 11
        first[8] = [13, 40]
        first[10] = [14, 30]
        last = [None] * 11
        last[8] = [15, 10]
        last[10] = [16, 20]
        item[0][2] = [first, last]
        card = parse_shopping_body(_compact_body(item), currency="EUR")[0]
        self.assertEqual(card.departure, "13:40")
        self.assertEqual(card.arrival, "16:20")

    def test_midnight_and_noon_clocks(self) -> None:
        body = _compact_body(
            _itinerary(dep=(0, 10), arr=(12, 0), minutes=60, price=40, legs=1),
        )
        card = parse_shopping_body(body, currency="EUR")[0]
        self.assertEqual(card.departure, "00:10")
        self.assertEqual(card.arrival, "12:00")
        self.assertEqual(card.duration, "1 hr")
        self.assertEqual(card.stops, "Nonstop")

    def test_empty_itinerary_slots_are_no_flights(self) -> None:
        with self.assertRaises(EmptyShoppingResults):
            parse_shopping_body(_compact_body(), currency="EUR")

    def test_unreadable_body_is_compact_miss(self) -> None:
        with self.assertRaises(CompactParseMiss):
            parse_shopping_body("not a shopping payload", currency="EUR")


def _live_leg(
    *,
    origin: str,
    origin_name: str,
    dest: str,
    dest_name: str,
    dep: list[object],
    arr: list[object],
    minutes: int,
    dep_date: list[int],
    arr_date: list[int],
    code: str = "TP",
    number: str = "1013",
    airline: str = "Tap Air Portugal",
    operated_by: str | None = None,
    dest_day_offset: int | None = None,
    arr_day_offset: int | None = None,
) -> list[object]:
    # Live shopping legs are ~33 slots; clocks may omit a zero minute.
    return [
        None,
        None,
        operated_by,
        origin,
        origin_name,
        dest_name,
        dest,
        dest_day_offset,
        dep,
        arr_day_offset,
        arr,
        minutes,
        [],
        1,
        "28 in",
        None,
        1,
        "Airbus A321neo",
        None,
        False,
        dep_date,
        arr_date,
        [code, number, None, airline],
        None,
        None,
        1,
        None,
        None,
        None,
        None,
        "28 inches",
        54000,
        1,
    ]


def _live_flight(
    *,
    code: str,
    airline: str,
    legs: list[object],
    origin: str,
    dest: str,
    dep_date: list[int],
    dep: list[object],
    arr_date: list[int],
    arr: list[object],
    minutes: int,
    stops: int | None = None,
    layover: list[object] | None = None,
) -> list[object]:
    flight: list[object] = [None] * 25
    flight[0] = code
    flight[1] = [airline]
    flight[2] = legs
    flight[3] = origin
    flight[4] = dep_date
    flight[5] = dep
    flight[6] = dest
    flight[7] = arr_date
    flight[8] = arr
    flight[9] = minutes
    flight[10] = stops
    flight[12] = False
    flight[13] = layover
    return flight


def _priced(flight: list[object], price: int, bags: tuple[int, int] | None = None) -> list[object]:
    fare: list[object] = [[None, price], "tok"]
    if bags is not None:
        fare.append(list(bags))
    return [flight, fare]


def _tap_long_layover() -> list[object]:
    dep_date = [2026, 10, 9]
    arr_date = [2026, 10, 10]
    legs = [
        _live_leg(
            origin="JFK",
            origin_name="John F. Kennedy International Airport",
            dest="LIS",
            dest_name="Humberto Delgado Airport",
            dep=[13, 40],
            arr=[14, 5],
            minutes=85,
            dep_date=dep_date,
            arr_date=dep_date,
            number="1013",
        ),
        _live_leg(
            origin="LIS",
            origin_name="Humberto Delgado Airport",
            dest="OPO",
            dest_name="Francisco Sá Carneiro Airport",
            dep=[8, 5],
            arr=[9],
            minutes=55,
            dep_date=arr_date,
            arr_date=arr_date,
            number="1922",
            dest_day_offset=1,
        ),
    ]
    return _priced(
        _live_flight(
            code="TP",
            airline="Tap Air Portugal",
            legs=legs,
            origin="JFK",
            dest="OPO",
            dep_date=dep_date,
            dep=[13, 40],
            arr_date=arr_date,
            arr=[9],
            minutes=1220,
            stops=1,
            layover=[
                [
                    1080,
                    "LIS",
                    "LIS",
                    None,
                    "Humberto Delgado Airport",
                    "Lisbon",
                    "Humberto Delgado Airport",
                    "Lisbon",
                ]
            ],
        ),
        74,
    )


def _iberia_late_nonstop() -> list[object]:
    day = [2026, 9, 15]
    legs = [
        _live_leg(
            origin="JFK",
            origin_name="John F. Kennedy International Airport",
            dest="PMI",
            dest_name="Palma de Mallorca Airport",
            dep=[23, 10],
            arr=[0, 30],
            minutes=80,
            dep_date=day,
            arr_date=[2026, 9, 16],
            code="I2",
            number="3915",
            airline="Iberia Express",
            dest_day_offset=None,
            arr_day_offset=1,
        )
    ]
    return _priced(
        _live_flight(
            code="I2",
            airline="Iberia Express",
            legs=legs,
            origin="JFK",
            dest="PMI",
            dep_date=day,
            dep=[23, 10],
            arr_date=[2026, 9, 16],
            arr=[0, 30],
            minutes=80,
        ),
        88,
    )


def _iberia_fco_late_evening() -> list[object]:
    day = [2026, 9, 15]
    next_day = [2026, 9, 16]
    legs = [
        _live_leg(
            origin="JFK",
            origin_name="John F. Kennedy International Airport",
            dest="FCO",
            dest_name="Leonardo da Vinci International Airport",
            dep=[21, 50],
            arr=[24, 5],
            minutes=135,
            dep_date=day,
            arr_date=next_day,
            code="IB",
            number="3234",
            airline="Iberia",
            arr_day_offset=1,
        )
    ]
    return _priced(
        _live_flight(
            code="IB",
            airline="Iberia",
            legs=legs,
            origin="JFK",
            dest="FCO",
            dep_date=day,
            dep=[21, 50],
            arr_date=next_day,
            arr=[24, 5],
            minutes=135,
        ),
        79,
    )


def _ryanair_fco_late_evening() -> list[object]:
    day = [2026, 9, 15]
    next_day = [2026, 9, 16]
    legs = [
        _live_leg(
            origin="JFK",
            origin_name="John F. Kennedy International Airport",
            dest="FCO",
            dest_name="Leonardo da Vinci International Airport",
            dep=[22, 15],
            arr=[24, 30],
            minutes=135,
            dep_date=day,
            arr_date=next_day,
            code="FR",
            number="5994",
            airline="Ryanair",
            arr_day_offset=1,
        )
    ]
    flight = _live_flight(
        code="FR",
        airline="Ryanair",
        legs=legs,
        origin="JFK",
        dest="FCO",
        dep_date=day,
        dep=[22, 15],
        arr_date=next_day,
        arr=next_day,
        minutes=135,
    )
    return _priced(flight, 41)


def _iberia_fco_omitted_midnight_hour() -> list[object]:
    day = [2026, 9, 15]
    next_day = [2026, 9, 16]
    legs = [
        _live_leg(
            origin="JFK",
            origin_name="John F. Kennedy International Airport",
            dest="FCO",
            dest_name="Leonardo da Vinci International Airport",
            dep=[21, 50],
            arr=[None, 5],
            minutes=135,
            dep_date=day,
            arr_date=next_day,
            code="IB",
            number="3234",
            airline="Iberia",
            arr_day_offset=1,
        )
    ]
    return _priced(
        _live_flight(
            code="IB",
            airline="Iberia",
            legs=legs,
            origin="JFK",
            dest="FCO",
            dep_date=day,
            dep=[21, 50],
            arr_date=next_day,
            arr=[None, 5],
            minutes=135,
        ),
        79,
    )


def _ryanair_fco_omitted_midnight_hour() -> list[object]:
    day = [2026, 9, 15]
    next_day = [2026, 9, 16]
    legs = [
        _live_leg(
            origin="JFK",
            origin_name="John F. Kennedy International Airport",
            dest="FCO",
            dest_name="Leonardo da Vinci International Airport",
            dep=[22, 15],
            arr=[None, 30],
            minutes=135,
            dep_date=day,
            arr_date=next_day,
            code="FR",
            number="5994",
            airline="Ryanair",
            arr_day_offset=1,
        )
    ]
    flight = _live_flight(
        code="FR",
        airline="Ryanair",
        legs=legs,
        origin="JFK",
        dest="FCO",
        dep_date=day,
        dep=[22, 15],
        arr_date=next_day,
        arr=next_day,
        minutes=135,
    )
    return _priced(flight, 41)


def _two_stop_mad_icn() -> list[object]:
    legs = [
        _live_leg(
            origin="JFK",
            origin_name="John F. Kennedy International Airport",
            dest="HEL",
            dest_name="Helsinki Airport",
            dep=[11, 0],
            arr=[16, 20],
            minutes=260,
            dep_date=[2026, 9, 22],
            arr_date=[2026, 9, 22],
            code="AY",
            number="1662",
            airline="Finnair",
        ),
        _live_leg(
            origin="HEL",
            origin_name="Helsinki Airport",
            dest="NRT",
            dest_name="Narita International Airport",
            dep=[17, 50],
            arr=[10, 15],
            minutes=565,
            dep_date=[2026, 9, 22],
            arr_date=[2026, 9, 23],
            code="AY",
            number="61",
            airline="Finnair",
            arr_day_offset=1,
        ),
        _live_leg(
            origin="NRT",
            origin_name="Narita International Airport",
            dest="ICN",
            dest_name="Incheon International Airport",
            dep=[12, 0],
            arr=[14, 30],
            minutes=150,
            dep_date=[2026, 9, 23],
            arr_date=[2026, 9, 23],
            code="JL",
            number="5237",
            airline="Japan Airlines",
        ),
    ]
    return _priced(
        _live_flight(
            code="AY",
            airline="Finnair",
            legs=legs,
            origin="JFK",
            dest="ICN",
            dep_date=[2026, 9, 22],
            dep=[11, 0],
            arr_date=[2026, 9, 23],
            arr=[14, 30],
            minutes=1290,
            stops=2,
            layover=[
                [
                    90,
                    "HEL",
                    "HEL",
                    None,
                    "Helsinki Airport",
                    "Helsinki",
                    "Helsinki Airport",
                    "Helsinki",
                ],
                [
                    105,
                    "NRT",
                    "NRT",
                    None,
                    "Narita International Airport",
                    "Tokyo",
                    "Narita International Airport",
                    "Tokyo",
                ],
            ],
        ),
        520,
    )


def _iberia_hour_only_arrival() -> list[object]:
    day = [2026, 10, 9]
    legs = [
        _live_leg(
            origin="JFK",
            origin_name="John F. Kennedy International Airport",
            dest="OPO",
            dest_name="Francisco Sá Carneiro Airport",
            dep=[19, 40],
            arr=[20],
            minutes=80,
            dep_date=day,
            arr_date=day,
            code="IB",
            number="1153",
            airline="Iberia",
            operated_by="Air Nostrum for Iberia",
        )
    ]
    return _priced(
        _live_flight(
            code="IB",
            airline="Iberia",
            legs=legs,
            origin="JFK",
            dest="OPO",
            dep_date=day,
            dep=[19, 40],
            arr_date=day,
            arr=[20],
            minutes=80,
        ),
        95,
    )


def _longhaul_cz_hour_only_dep() -> list[object]:
    legs = [
        _live_leg(
            origin="JFK",
            origin_name="John F. Kennedy International Airport",
            dest="CAN",
            dest_name="Guangzhou Baiyun International Airport",
            dep=[21],
            arr=[16, 10],
            minutes=790,
            dep_date=[2026, 9, 22],
            arr_date=[2026, 9, 23],
            code="CZ",
            number="378",
            airline="China Southern",
            arr_day_offset=1,
        ),
        _live_leg(
            origin="CAN",
            origin_name="Guangzhou Baiyun International Airport",
            dest="ICN",
            dest_name="Incheon International Airport",
            dep=[17, 20],
            arr=[21, 50],
            minutes=210,
            dep_date=[2026, 9, 23],
            arr_date=[2026, 9, 23],
            code="CZ",
            number="339",
            airline="China Southern",
            dest_day_offset=1,
        ),
    ]
    return _priced(
        _live_flight(
            code="CZ",
            airline="China Southern",
            legs=legs,
            origin="JFK",
            dest="ICN",
            dep_date=[2026, 9, 22],
            dep=[21],
            arr_date=[2026, 9, 23],
            arr=[21, 50],
            minutes=1070,
            stops=1,
            layover=[
                [
                    70,
                    "CAN",
                    "CAN",
                    None,
                    "Guangzhou Baiyun International Airport",
                    "Guangzhou",
                    "Guangzhou Baiyun International Airport",
                    "Guangzhou",
                ]
            ],
        ),
        314,
    )


def _longhaul_etihad() -> list[object]:
    legs = [
        _live_leg(
            origin="JFK",
            origin_name="John F. Kennedy International Airport",
            dest="AUH",
            dest_name="Zayed International Airport",
            dep=[10, 45],
            arr=[19, 40],
            minutes=415,
            dep_date=[2026, 9, 22],
            arr_date=[2026, 9, 22],
            code="EY",
            number="102",
            airline="Etihad",
        ),
        _live_leg(
            origin="AUH",
            origin_name="Zayed International Airport",
            dest="ICN",
            dest_name="Incheon International Airport",
            dep=[21, 15],
            arr=[10, 55],
            minutes=520,
            dep_date=[2026, 9, 22],
            arr_date=[2026, 9, 23],
            code="EY",
            number="822",
            airline="Etihad",
            arr_day_offset=1,
        ),
    ]
    return _priced(
        _live_flight(
            code="EY",
            airline="Etihad",
            legs=legs,
            origin="JFK",
            dest="ICN",
            dep_date=[2026, 9, 22],
            dep=[10, 45],
            arr_date=[2026, 9, 23],
            arr=[10, 55],
            minutes=1030,
            stops=1,
            layover=[
                [
                    95,
                    "AUH",
                    "AUH",
                    None,
                    "Zayed International Airport",
                    "Abu Dhabi",
                    "Zayed International Airport",
                    "Abu Dhabi",
                ]
            ],
        ),
        420,
    )


def _error_response_body() -> str:
    wrb = [
        [
            "wrb.fr",
            None,
            None,
            None,
            None,
            [
                3,
                None,
                [
                    [
                        "type.googleapis.com/travel.frontend.flights.ErrorResponse",
                        [[None, [[1, 2, 3], None, None, None, None, [[0]]], 0, "x", "y"], 0],
                    ]
                ],
            ],
        ]
    ]
    raw = json.dumps(wrb, separators=(",", ":"))
    return f")]}}'\n\n{len(raw)}\n{raw}"


class LiveShapedCompactTests(unittest.TestCase):
    def test_tap_one_stop_hour_only_arrival_and_layover(self) -> None:
        card = parse_shopping_body(_compact_body(_tap_long_layover()), currency="EUR")[0]
        self.assertEqual(card.airline, "Tap Air Portugal")
        self.assertEqual(card.departure, "13:40")
        self.assertEqual(card.arrival, "09:00")
        self.assertEqual(card.duration, "20 hr 20 min")
        self.assertEqual(card.stops, "1 stop")
        self.assertEqual(card.layover_city, "Lisbon")
        self.assertEqual(card.layover_hours, 18.0)
        self.assertEqual(card.flight_numbers, ("TP1013", "TP1922"))
        self.assertEqual(card.airline_codes, ("TP",))
        self.assertEqual(card.booking_token, "tok")
        offer = _normalize_offer(card, max_stops=1)
        assert offer is not None
        self.assertEqual(offer.arrival, "09:00")
        self.assertEqual(offer.layover_city, "Lisbon")
        self.assertEqual(offer.layover_hours, 18.0)
        self.assertEqual(offer.flight_numbers, ("TP1013", "TP1922"))
        self.assertEqual(offer.booking_token, "tok")

    def test_codeshare_marketing_codes_feed_airline_codes(self) -> None:
        day = [2026, 10, 9]
        leg = _live_leg(
            origin="JFK",
            origin_name="John F. Kennedy International Airport",
            dest="LHR",
            dest_name="Heathrow Airport",
            dep=[23, 10],
            arr=[11, 10],
            minutes=420,
            dep_date=day,
            arr_date=day,
            code="AA",
            number="100",
            airline="American",
        )
        # Codeshare rows live at leg slot 15: [code, number, _, carrier name].
        leg[15] = [["BA", "1511", None, "British Airways"]]
        card = parse_shopping_body(
            _compact_body(
                _priced(
                    _live_flight(
                        code="AA",
                        airline="American",
                        legs=[leg],
                        origin="JFK",
                        dest="LHR",
                        dep_date=day,
                        dep=[23, 10],
                        arr_date=day,
                        arr=[11, 10],
                        minutes=420,
                        stops=0,
                    ),
                    60000,
                )
            ),
            currency="USD",
        )[0]
        self.assertEqual(card.flight_numbers, ("AA100",))
        self.assertEqual(card.airline_codes, ("AA", "BA"))

    def test_digit_carrier_and_integer_flight_number_stay_owned(self) -> None:
        day = [2026, 10, 9]
        leg = _live_leg(
            origin="MAD",
            origin_name="Adolfo Suárez Madrid-Barajas Airport",
            dest="ATH",
            dest_name="Athens International Airport",
            dep=[13, 5],
            arr=[15, 40],
            minutes=155,
            dep_date=day,
            arr_date=day,
            code="A3",
            number="701",
            airline="Aegean",
        )
        leg[22][1] = 701
        card = parse_shopping_body(
            _compact_body(
                _priced(
                    _live_flight(
                        code="A3",
                        airline="Aegean",
                        legs=[leg],
                        origin="MAD",
                        dest="ATH",
                        dep_date=day,
                        dep=[13, 5],
                        arr_date=day,
                        arr=[15, 40],
                        minutes=155,
                    ),
                    120,
                )
            ),
            currency="EUR",
        )[0]
        self.assertEqual(card.flight_numbers, ("A3701",))
        self.assertEqual(card.legs[0].segments[0].carrier, "A3")
        self.assertEqual(card.legs[0].segments[0].departure_date, date(2026, 10, 9))
        self.assertEqual(card.legs[0].segments[0].arrival_date, date(2026, 10, 9))

    def test_next_day_arrival_keeps_its_own_owned_date(self) -> None:
        out_day, in_day = [2026, 10, 9], [2026, 10, 10]
        leg = _live_leg(
            origin="JFK",
            origin_name="John F. Kennedy International Airport",
            dest="LHR",
            dest_name="London Heathrow Airport",
            dep=[22, 30],
            arr=[10, 25],
            minutes=415,
            dep_date=out_day,
            arr_date=in_day,
            code="BA",
            number="178",
            airline="British Airways",
        )
        card = parse_shopping_body(
            _compact_body(
                _priced(
                    _live_flight(
                        code="BA",
                        airline="British Airways",
                        legs=[leg],
                        origin="JFK",
                        dest="LHR",
                        dep_date=out_day,
                        dep=[22, 30],
                        arr_date=in_day,
                        arr=[10, 25],
                        minutes=415,
                    ),
                    480,
                )
            ),
            currency="USD",
        )[0]
        segment = card.legs[0].segments[0]
        self.assertEqual(segment.departure_date, date(2026, 10, 9))
        self.assertEqual(segment.arrival_date, date(2026, 10, 10))
        self.assertEqual(segment.arrival, "10:25")
        self.assertEqual(segment.to_dict()["arrival_date"], "2026-10-10")

    def test_layover_from_legs_when_itinerary_block_is_missing(self) -> None:
        item = _tap_long_layover()
        item[0][13] = None
        card = parse_shopping_body(_compact_body(item), currency="EUR")[0]
        self.assertEqual(card.arrival, "09:00")
        self.assertEqual(card.layover_city, "LIS")
        self.assertEqual(card.layover_hours, 18.0)

    def test_iberia_hour_only_arrival_is_not_null(self) -> None:
        card = parse_shopping_body(_compact_body(_iberia_hour_only_arrival()), currency="EUR")[0]
        self.assertEqual(card.departure, "19:40")
        self.assertEqual(card.arrival, "20:00")
        self.assertIsNone(card.layover_city)
        self.assertIsNone(card.layover_hours)

    def test_late_iberia_nonstop_keeps_next_day_arrival(self) -> None:
        card = parse_shopping_body(_compact_body(_iberia_late_nonstop()), currency="EUR")[0]
        self.assertEqual(card.departure, "23:10")
        self.assertEqual(card.arrival, "00:30")
        self.assertEqual(card.stops, "Nonstop")

    def test_late_evening_mad_fco_arrivals_are_not_null(self) -> None:
        iberia = parse_shopping_body(_compact_body(_iberia_fco_late_evening()), currency="EUR")[0]
        self.assertEqual(iberia.airline, "Iberia")
        self.assertEqual(iberia.departure, "21:50")
        self.assertEqual(iberia.arrival, "00:05")
        ryanair = parse_shopping_body(_compact_body(_ryanair_fco_late_evening()), currency="EUR")[0]
        self.assertEqual(ryanair.airline, "Ryanair")
        self.assertEqual(ryanair.departure, "22:15")
        self.assertEqual(ryanair.arrival, "00:30")

    def test_fco_late_bench_fixtures_keep_arrivals_in_json(self) -> None:
        root = Path(__file__).resolve().parent / "bench"
        cases = (
            ("shopping-iberia-fco-late.wrb", "Iberia", "21:50", "00:05"),
            ("shopping-ryanair-fco-late.wrb", "Ryanair", "22:15", "00:30"),
        )
        for name, airline, dep, arr in cases:
            with self.subTest(name=name):
                card = parse_shopping_body(
                    (root / name).read_text(encoding="utf-8"), currency="EUR"
                )[0]
                self.assertEqual(card.airline, airline)
                self.assertEqual(card.departure, dep)
                self.assertEqual(card.arrival, arr)
                offer = _normalize_offer(card, max_stops=1)
                assert offer is not None
                data = offer.to_dict(currency="EUR")
                self.assertEqual(data["departure"], dep)
                self.assertEqual(data["arrival"], arr)
                self.assertEqual(data["legs"][0]["arrival"], arr)

    def test_omitted_midnight_hour_is_not_null(self) -> None:
        iberia = parse_shopping_body(
            _compact_body(_iberia_fco_omitted_midnight_hour()), currency="EUR"
        )[0]
        self.assertEqual(iberia.departure, "21:50")
        self.assertEqual(iberia.arrival, "00:05")
        ryanair = parse_shopping_body(
            _compact_body(_ryanair_fco_omitted_midnight_hour()), currency="EUR"
        )[0]
        self.assertEqual(ryanair.departure, "22:15")
        self.assertEqual(ryanair.arrival, "00:30")
        offer = _normalize_offer(ryanair, max_stops=1)
        assert offer is not None
        self.assertEqual(offer.to_dict(currency="EUR")["arrival"], "00:30")

    def test_two_stop_card_keeps_both_layover_cities(self) -> None:
        card = parse_shopping_body(_compact_body(_two_stop_mad_icn()), currency="EUR")[0]
        self.assertEqual(card.stops, "2 stops")
        offer = _normalize_offer(card, max_stops=2)
        assert offer is not None
        self.assertEqual(offer.stops_count, 2)
        cities = [row.city for row in offer.legs[0].layovers]
        self.assertEqual(cities, ["Helsinki", "Tokyo"])
        data = offer.to_dict(currency="EUR")
        self.assertIsNone(data["layover_city"])
        self.assertEqual(
            [row["city"] for row in data["legs"][0]["layovers"]], ["Helsinki", "Tokyo"]
        )

    def test_longhaul_group_starting_with_hour_only_departure_parses(self) -> None:
        body = _compact_body(_longhaul_cz_hour_only_dep(), other=(_longhaul_etihad(),))
        cards = parse_shopping_body(body, currency="EUR")
        self.assertEqual(len(cards), 2)
        by_airline = {card.airline: card for card in cards}
        cz = by_airline["China Southern"]
        self.assertEqual(cz.departure, "21:00")
        self.assertEqual(cz.arrival, "21:50")
        self.assertEqual(cz.duration, "17 hr 50 min")
        self.assertEqual(cz.stops, "1 stop")
        self.assertEqual(cz.price, "€314")
        self.assertEqual(cz.layover_city, "Guangzhou")
        self.assertAlmostEqual(cz.layover_hours or 0, 70 / 60)
        ey = by_airline["Etihad"]
        self.assertEqual(ey.departure, "10:45")
        self.assertEqual(ey.arrival, "10:55")
        self.assertEqual(ey.layover_city, "Abu Dhabi")

    def test_hour_only_departure_as_only_best_itinerary_is_not_empty(self) -> None:
        cards = parse_shopping_body(_compact_body(_longhaul_cz_hour_only_dep()), currency="EUR")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].airline, "China Southern")
        self.assertEqual(cards[0].departure, "21:00")

    def test_shopping_error_response_is_rejected_not_a_compact_miss(self) -> None:
        with self.assertRaises(ShoppingRejected) as ctx:
            parse_shopping_body(_error_response_body(), currency="EUR")
        message = str(ctx.exception).lower()
        self.assertIn("try one airport", message)
        self.assertNotIn("unknown airport", message)
        self.assertNotIn("invalid query", message)


def _multi_board_html(rows) -> str:
    """Synthetic results board a card parser can read like the real DOM."""
    items = "".join(
        f'<li><div class="YMlIz FpEdX">{price}</div>'
        f'<span class="mv1WYe"><div>{dep}</div></span>'
        f'<span class="mv1WYe"><div>arr</div></span>'
        f'<div class="Ak5kof"><div>1 hr</div></div>'
        f'<div class="BbR8Ec"><span class="ogfYpf">Nonstop</span></div>'
        f'<div class="sSHqwe tPgKwe ogfYpf"><span>Carrier</span></div>'
        f'<div data-travelimpactmodelwebsiteurl="https://x/{org}-{dst}-{cc}-{num}-{day}">'
        f"</div></li>"
        for org, dst, cc, num, day, dep, price in rows
    )
    return f'<div jsname="IWWDBc"><ul class="Rk10dc">{items}</ul></div>'


class _MultiRow:
    """One locator chain: ``.first`` waits, ``.nth(i).click()`` advances a board."""

    def __init__(self, page, selector: str = "") -> None:
        self._page = page
        self._selector = selector
        self._index = 0

    @property
    def first(self):
        return self

    def nth(self, index):
        self._index = index
        return self

    def wait_for(self, **_):
        # A wait only resolves when the fake DOM carries one of its selectors.
        dom = self._page.dom_selectors
        if dom is not None and not any(part.strip() in dom for part in self._selector.split(",")):
            raise TimeoutError(f"never attached: {self._selector}")
        return None

    def click(self, **_):
        self._page.row_indexes.append(self._index)
        self._page.clicks += 1
        self._page.step = min(self._page.step + 1, len(self._page._boards) - 1)


class _MultiPage:
    """Fake detail page serving one board innerHTML per click step."""

    def __init__(self, boards, *, fail_after_clicks=(), dom_selectors=None) -> None:
        self._boards = list(boards)
        self._fail = set(fail_after_clicks)
        self.dom_selectors = dom_selectors
        self.step = 0
        self.clicks = 0
        self.row_indexes: list[int] = []
        self.url = "https://www.google.com/travel/flights?tfs=x"

    def goto(self, url, **_):
        self.url = url
        self.step = 0

    def locator(self, selector):
        return _MultiRow(self, selector)

    def evaluate(self, script):
        if "querySelector('h3')" in script:
            return f"step:{self.step}"
        return self._boards[self.step]

    def wait_for_function(self, _script, **_):
        if self.clicks in self._fail:
            raise TimeoutError("board never advanced")

    def close(self):
        return None


class _MultiSession:
    def __init__(self, page) -> None:
        self._page = page

    def new_page(self):
        return self._page


class MultiCityDetailTests(unittest.TestCase):
    """The detail source completes multi-city packages by clicking boards."""

    @staticmethod
    def _source(page) -> GoogleFlightsSource:
        return GoogleFlightsSource(Path("."), session=_MultiSession(page), currency="GBP")  # type: ignore[arg-type]

    def test_round_trip_detail_uses_the_return_board_price(self) -> None:
        first = _multi_board_html(
            [("LHR", "JFK", "AA", "103", "20261110", "10:15 AM on Tue, Nov 10", "£500")]
        )
        last = _multi_board_html(
            [("JFK", "LHR", "BA", "112", "20261114", "9:00 AM on Sat, Nov 14", "£795")]
        )
        trip = RoundTrip("LHR", "JFK", date(2026, 11, 10), date(2026, 11, 14))
        source = self._source(_MultiPage([first, last]))
        cards = source.fetch(trip)
        self.assertEqual(
            [(c.price, c.flight_numbers) for c in cards], [("£795", ("AA103", "BA112"))]
        )
        self.assertEqual(source.metadata_for(trip), (None, True))

    def test_two_leg_package_uses_last_board_total(self) -> None:
        board1 = _multi_board_html(
            [
                (
                    "LHR",
                    "JFK",
                    "AA",
                    "103",
                    "20261110",
                    "10:15 AM on Tue, Nov 10",
                    "£500",
                ),
                (
                    "LHR",
                    "JFK",
                    "BA",
                    "113",
                    "20261110",
                    "4:40 PM on Tue, Nov 10",
                    "£400",
                ),
            ]
        )
        board2 = _multi_board_html(
            [
                (
                    "JFK",
                    "LAX",
                    "AA",
                    "201",
                    "20261114",
                    "9:00 AM on Sat, Nov 14",
                    "£1,200",
                ),
                (
                    "JFK",
                    "LAX",
                    "DL",
                    "55",
                    "20261114",
                    "1:00 PM on Sat, Nov 14",
                    "£1,300",
                ),
            ]
        )
        trip = MultiCity(
            (
                FlightLeg("LHR", "JFK", date(2026, 11, 10)),
                FlightLeg("JFK", "LAX", date(2026, 11, 14)),
            )
        )
        source = self._source(_MultiPage([board1, board2]))
        cards = source.fetch(trip)
        self.assertEqual(len(cards), 4)  # 2 first-leg candidates x 2 last-board rows
        for card in cards:
            self.assertEqual(len(card.legs), 2)
            self.assertEqual(card.legs[0].segments[0].origin, "LHR")
            self.assertEqual(card.legs[0].segments[0].destination, "JFK")
            self.assertEqual(card.legs[1].segments[0].origin, "JFK")
            self.assertEqual(card.legs[1].segments[0].destination, "LAX")
            self.assertIn(card.price, {"£1,200", "£1,300"})
            self.assertEqual(len(card.flight_numbers or ()), 2)
        self.assertEqual(source.metadata_for(trip), (None, True))

    def test_board_without_results_container_still_completes(self) -> None:
        # Live multi-city boards render the rows without the results container
        # (.eQ35Ce) or the empty-state node; the readiness wait must accept rows.
        board1 = _multi_board_html(
            [("LHR", "JFK", "AA", "103", "20261110", "10:15 AM on Tue, Nov 10", "£500")]
        )
        board2 = _multi_board_html(
            [("JFK", "LAX", "AA", "201", "20261114", "9:00 AM on Sat, Nov 14", "£1,200")]
        )
        trip = MultiCity(
            (
                FlightLeg("LHR", "JFK", date(2026, 11, 10)),
                FlightLeg("JFK", "LAX", date(2026, 11, 14)),
            )
        )
        page = _MultiPage([board1, board2], dom_selectors={"ul.Rk10dc li"})
        cards = self._source(page).fetch(trip)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].price, "£1,200")

    def test_three_leg_package_picks_cheapest_middle_board_row(self) -> None:
        board1 = _multi_board_html(
            [
                (
                    "LHR",
                    "JFK",
                    "AA",
                    "103",
                    "20261110",
                    "10:15 AM on Tue, Nov 10",
                    "£500",
                ),
            ]
        )
        board2 = _multi_board_html(
            [
                (
                    "JFK",
                    "LAX",
                    "AA",
                    "201",
                    "20261114",
                    "9:00 AM on Sat, Nov 14",
                    "£900",
                ),
                (
                    "JFK",
                    "LAX",
                    "DL",
                    "55",
                    "20261114",
                    "1:00 PM on Sat, Nov 14",
                    "£700",
                ),
            ]
        )
        board3 = _multi_board_html(
            [
                (
                    "LAX",
                    "LHR",
                    "BA",
                    "282",
                    "20261118",
                    "8:00 PM on Wed, Nov 18",
                    "£2,400",
                ),
            ]
        )
        trip = MultiCity(
            (
                FlightLeg("LHR", "JFK", date(2026, 11, 10)),
                FlightLeg("JFK", "LAX", date(2026, 11, 14)),
                FlightLeg("LAX", "LHR", date(2026, 11, 18)),
            )
        )
        page = _MultiPage([board1, board2, board3])
        cards = self._source(page).fetch(trip)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(len(card.legs), 3)
        self.assertEqual(card.price, "£2,400")  # Provider package total, never a sum.
        # The cheapest middle-board row (DL55 £700) was the chosen continuation.
        self.assertEqual(card.flight_numbers, ("AA103", "DL55", "BA282"))

    def test_board_echo_mismatch_is_not_a_package(self) -> None:
        board1 = _multi_board_html(
            [
                (
                    "LHR",
                    "JFK",
                    "AA",
                    "103",
                    "20261110",
                    "10:15 AM on Tue, Nov 10",
                    "£500",
                ),
            ]
        )
        wrong_leg = _multi_board_html(
            [
                (
                    "LAX",
                    "LHR",
                    "BA",
                    "282",
                    "20261118",
                    "8:00 PM on Wed, Nov 18",
                    "£900",
                ),
            ]
        )
        trip = MultiCity(
            (
                FlightLeg("LHR", "JFK", date(2026, 11, 10)),
                FlightLeg("JFK", "LAX", date(2026, 11, 14)),
            )
        )
        source = self._source(_MultiPage([board1, wrong_leg]))
        with self.assertRaisesRegex(
            GoogleFlightsMarkupError, "did not prove the requested journey"
        ):
            source.fetch(trip)

    def test_failed_follow_up_preserves_completed_packages(self) -> None:
        board1 = _multi_board_html(
            [
                (
                    "LHR",
                    "JFK",
                    "AA",
                    "103",
                    "20261110",
                    "10:15 AM on Tue, Nov 10",
                    "£500",
                ),
                (
                    "LHR",
                    "JFK",
                    "BA",
                    "113",
                    "20261110",
                    "4:40 PM on Tue, Nov 10",
                    "£400",
                ),
            ]
        )
        board2 = _multi_board_html(
            [
                (
                    "JFK",
                    "LAX",
                    "AA",
                    "201",
                    "20261114",
                    "9:00 AM on Sat, Nov 14",
                    "£1,200",
                ),
            ]
        )
        trip = MultiCity(
            (
                FlightLeg("LHR", "JFK", date(2026, 11, 10)),
                FlightLeg("JFK", "LAX", date(2026, 11, 14)),
            )
        )
        # The second candidate's click never advances its board.
        page = _MultiPage([board1, board2], fail_after_clicks={2})
        source = self._source(page)
        cards = source.fetch(trip)
        self.assertEqual(len(cards), 1)
        error, scope_bound = source.metadata_for(trip)
        self.assertIsInstance(error, GoogleFlightsMarkupError)
        self.assertTrue(scope_bound)

    def test_multi_city_with_bags_still_fails_before_the_browser(self) -> None:
        trip = MultiCity(
            (
                FlightLeg("LHR", "JFK", date(2026, 11, 10)),
                FlightLeg("JFK", "LAX", date(2026, 11, 14)),
            ),
            bags=1,
        )

        class NoBrowser:
            def new_page(self):
                raise AssertionError("unsupported filter must not open the browser")

        source = GoogleFlightsSource(Path("."), session=NoBrowser(), currency="GBP")  # type: ignore[arg-type]
        with self.assertRaises(GoogleFlightsUnsupported):
            source.fetch(trip)

    def test_multi_row_index_matches_owned_identity(self) -> None:
        from viajante.google_flights_detail import (
            _multi_row_index,
        )

        cards = parse_flight_cards(
            _multi_board_html(
                [
                    ("LHR", "JFK", "AA", "103", "20261110", "10:15 AM", "£1"),
                    ("LHR", "JFK", "BA", "113", "20261110", "4:40 PM", "£2"),
                ]
            )
        )
        board = [(0, cards[0]), (2, cards[1])]
        self.assertEqual(_multi_row_index(board, board[1][1]), 2)
        different_clock = replace(cards[1], departure="5:40 PM")
        with self.assertRaises(GoogleFlightsMarkupError):
            _multi_row_index(board, different_clock)


class DetailSorryPageTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"VIAJANTE_STATE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def test_sorry_redirect_fails_fast_without_waiting_for_cards(self) -> None:
        class SorryPage:
            url = (
                "https://www.google.com/sorry/index?continue=https://www.google.com/travel/flights"
            )

            def goto(self, url: str, **_: object) -> None:
                return None

            def locator(self, selector: str) -> object:
                raise AssertionError("must not wait for result cards on /sorry/")

            def close(self) -> None:
                return None

        class Session:
            def new_page(self) -> SorryPage:
                return SorryPage()

        source = GoogleFlightsSource(Path("."), session=Session(), currency="EUR")  # type: ignore[arg-type]
        with self.assertRaisesRegex(GoogleFlightsBlocked, "blocked the browser"):
            source.fetch(FlightQuery("JFK", "LHR", date(2026, 11, 10)))


if __name__ == "__main__":
    unittest.main()


class LooksBlockedMemoTests(unittest.TestCase):
    """One response is checked once; a different page or URL is checked again."""

    def test_large_pages_check_whole_markers_without_folding_the_entire_body(self):
        padding = "✈" * 80000
        for phrase in (
            "OUR SYSTEMS HAVE DETECTED UNUSUAL TRAFFIC",
            "Unusual Traﬃc from your computer network",
            "our ſystems have detected unusual traffic",
            "unusual traffic",
            "traffic from your computer network",
            "",
        ):
            with self.subTest(phrase=phrase):
                body = padding + phrase + padding
                expected = any(m in body.casefold() for m in google_flights.BLOCK_BODY_MARKERS)
                response = google_flights.SweepHttpResponse(200, body)
                with patch.object(
                    google_flights, "_looks_blocked", wraps=google_flights._looks_blocked
                ) as scan:
                    self.assertEqual(response.blocked, expected)
                    self.assertEqual(response.blocked, expected)
                    self.assertEqual(scan.call_count, 1)
                memo = getattr(google_flights._BLOCKED_MEMO, "entry", None)
                self.assertTrue(memo is None or memo[0] is not body)

    def test_the_same_page_and_url_are_checked_once(self) -> None:
        page = "".join(["<html>", "results", "</html>"])
        same_text = "".join(["<html>", "results", "</html>"])
        real = google_flights._looks_blocked
        with patch("viajante.google_flights._looks_blocked", wraps=real) as check:
            self.assertFalse(google_flights.looks_blocked(page, "https://www.google.com/a"))
            self.assertFalse(google_flights.looks_blocked(page, "https://www.google.com/a"))
            self.assertEqual(check.call_count, 1)
            google_flights.looks_blocked(page, "https://www.google.com/b")
            self.assertEqual(check.call_count, 2)
            google_flights.looks_blocked(same_text, "https://www.google.com/b")
            self.assertEqual(check.call_count, 3)
