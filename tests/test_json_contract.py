from __future__ import annotations

import _isolate  # noqa: F401
import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

from _json_contract import assert_json_serialisable, assert_no_forbidden_keys
from viajante.google_flights import google_flights_url
from viajante.models import (
    FlightLeg,
    FlightOffer,
    FlightQuery,
    MultiCity,
    PriceInsight,
    QueryFailure,
    QuerySuccess,
    RawJourneyLeg,
    RawLayover,
    RoundTrip,
    SearchError,
    SearchErrorCode,
    SearchReport,
    StopsCompare,
    StopsCompareSide,
)

REPORT_KEYS = {
    "schema_version",
    "searched_at",
    "currency",
    "locale",
    "fetch_backend",
    "fetch_ms",
    "coverage",
    "queries",
}
QUERY_KEYS = {
    "trip",
    "origin",
    "destination",
    "departure_date",
    "max_stops",
    "adults",
    "cabin",
}
SUCCESS_KEYS = {
    "status",
    "query",
    "raw_count",
    "eligible_count",
    "offers",
    "price_insight",
    "distance_km",
}
INSIGHT_KEYS = {
    "source",
    "level",
    "lowest",
    "typical_range",
    "currency",
    "page_label",
    "history",
}
FAILURE_KEYS = {"status", "query", "error"}
OFFER_KEYS = {
    "airline",
    "departure",
    "arrival",
    "price_text",
    "price",
    "typical",
    "vs_typical",
    "vs_typical_pct",
    "typical_deal",
    "duration",
    "duration_hours",
    "stops",
    "stops_count",
    "layover_city",
    "layover_hours",
    "flight_numbers",
    "booking_token",
    "baggage_buffer",
    "needs_bag_verify",
    "legs",
    "evidence",
    "completeness",
}
ERROR_KEYS = {"code", "message"}
STOPS_COMPARE_SIDE_KEYS = {
    "airline",
    "departure",
    "arrival",
    "price_text",
    "price",
    "duration",
    "duration_hours",
    "stops",
    "stops_count",
    "layover_city",
    "layover_hours",
}
FLIGHT_FETCH_BACKENDS = {"sweep", "detail", "sweep_then_detail"}


def _report() -> SearchReport:
    query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
    url = google_flights_url(query, currency="USD")
    offer = FlightOffer(
        airline="JetBlue",
        departure="07:15",
        arrival="08:40",
        price_text="$39",
        price=39.0,
        duration="1 hr 25 min",
        duration_hours=1.4166666666666667,
        stops="Nonstop",
        stops_count=0,
        layover_city=None,
        layover_hours=None,
        baggage_buffer=70,
        needs_bag_verify=True,
        google_flights_url=url,
    )
    return SearchReport(
        searched_at=datetime(2026, 8, 11, 10, 32, 0, tzinfo=timezone.utc),
        currency="USD",
        fetch_backend="sweep",
        fetch_ms=2410,
        queries=(
            QuerySuccess(
                query=query,
                raw_count=24,
                eligible_count=1,
                offers=(offer,),
                google_flights_url=url,
            ),
            QueryFailure(
                query=query,
                error=SearchError(
                    code=SearchErrorCode.NO_RESULTS,
                    message="Google Flights returned no flights for this route and date.",
                ),
                google_flights_url=url,
            ),
        ),
    )


class JsonContractTests(unittest.TestCase):
    """A renamed or dropped key is a breaking change for anyone reading --save output."""

    def setUp(self) -> None:
        self.data = _report().to_dict()

    def test_report_keys_are_exactly_the_documented_set(self) -> None:
        self.assertEqual(set(self.data), REPORT_KEYS)

    def test_success_and_failure_shapes_are_exact(self) -> None:
        success, failure = self.data["queries"]
        self.assertEqual(set(success), SUCCESS_KEYS)
        self.assertEqual(set(failure), FAILURE_KEYS)
        self.assertIsNone(success["price_insight"])
        self.assertNotIn("price_insight_error", success)
        self.assertEqual(set(success["query"]), QUERY_KEYS | {"google_flights_url"})
        self.assertEqual(
            set(success["offers"][0]), OFFER_KEYS | {"google_flights_url", "price_per_km"}
        )
        self.assertTrue(
            str(success["query"]["google_flights_url"]).startswith(
                "https://www.google.com/travel/flights/search?"
            )
        )
        self.assertEqual(
            success["query"]["google_flights_url"],
            success["offers"][0]["google_flights_url"],
        )
        self.assertEqual(set(failure["query"]), QUERY_KEYS | {"google_flights_url"})
        self.assertEqual(set(failure["error"]), ERROR_KEYS)

    def test_declared_constants_are_stable(self) -> None:
        self.assertEqual(self.data["schema_version"], 2)
        self.assertEqual(self.data["currency"], "USD")
        self.assertEqual(self.data["locale"], "en")
        self.assertEqual(self.data["fetch_backend"], "sweep")
        self.assertEqual(self.data["fetch_ms"], 2410)

    def test_timestamp_is_utc_iso_with_a_trailing_z(self) -> None:
        self.assertEqual(self.data["searched_at"], "2026-08-11T10:32:00Z")

    def test_a_nonstop_offer_carries_a_real_stop_count(self) -> None:
        offer = self.data["queries"][0]["offers"][0]
        self.assertEqual(offer["stops_count"], 0)
        self.assertIsNotNone(offer["stops"])
        self.assertEqual(len(offer["legs"]), 1)
        self.assertEqual(offer["legs"][0]["departure"], offer["departure"])
        self.assertEqual(offer["price"], 39.0)
        self.assertEqual(offer["price_text"], "$39")
        self.assertIsInstance(offer["price"], float)
        self.assertIsInstance(offer["price_text"], str)

    def test_missing_typical_baseline_is_null_not_invented(self) -> None:
        offer = self.data["queries"][0]["offers"][0]
        self.assertIsNone(offer["typical"])
        self.assertIsNone(offer["vs_typical"])
        self.assertIsNone(offer["vs_typical_pct"])
        self.assertIsNone(offer["typical_deal"])

    def test_missing_bag_counts_are_omitted_not_invented(self) -> None:
        offer = self.data["queries"][0]["offers"][0]
        self.assertNotIn("checked_bags", offer)
        self.assertNotIn("carry_on", offer)
        query = self.data["queries"][0]["query"]
        self.assertNotIn("bags", query)
        self.assertNotIn("carry_on", query)
        self.assertNotIn("children", query)
        self.assertNotIn("infants_in_seat", query)
        self.assertNotIn("infants_on_lap", query)
        self.assertNotIn("airlines", query)
        self.assertNotIn("alliances", query)

    def test_occupancy_counts_are_extra_query_keys(self) -> None:
        query = FlightQuery(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            adults=2,
            children=1,
            infants_in_seat=1,
            infants_on_lap=1,
        )
        data = query.to_dict()
        self.assertEqual(data["adults"], 2)
        self.assertEqual(data["children"], 1)
        self.assertEqual(data["infants_in_seat"], 1)
        self.assertEqual(data["infants_on_lap"], 1)
        self.assertEqual(set(data), QUERY_KEYS | {"children", "infants_in_seat", "infants_on_lap"})

    def test_carrier_filters_are_extra_query_keys(self) -> None:
        query = FlightQuery(
            "JFK",
            "LHR",
            date(2026, 9, 1),
            airlines=("BA", "KL"),
            exclude_airlines=("DL",),
            alliances=("oneworld",),
            exclude_alliances=("star",),
        )
        data = query.to_dict()
        self.assertEqual(data["airlines"], ["BA", "KL"])
        self.assertEqual(data["exclude_airlines"], ["DL"])
        self.assertEqual(data["alliances"], ["oneworld"])
        self.assertEqual(data["exclude_alliances"], ["star"])
        self.assertEqual(
            set(data),
            QUERY_KEYS | {"airlines", "exclude_airlines", "alliances", "exclude_alliances"},
        )

    def test_parsed_bag_counts_are_extra_offer_keys(self) -> None:
        offer = FlightOffer(
            airline="Ryanair",
            departure="07:15",
            arrival="08:40",
            price_text="€64",
            price=64.0,
            duration="1 hr 25 min",
            duration_hours=1.42,
            stops="Nonstop",
            stops_count=0,
            baggage_buffer=0,
            needs_bag_verify=False,
            checked_bags=1,
            carry_on=1,
        )
        data = offer.to_dict(currency="EUR")
        self.assertEqual(data["checked_bags"], 1)
        self.assertEqual(data["carry_on"], 1)
        self.assertEqual(set(data), OFFER_KEYS | {"checked_bags", "carry_on"})

    def test_owned_typical_serialises_with_a_coarse_label(self) -> None:
        offer = FlightOffer(
            airline="Norse Atlantic",
            departure="21:15",
            arrival="09:40",
            price_text="€289",
            price=289.0,
            duration="7 hr 25 min",
            duration_hours=7.42,
            stops="Nonstop",
            stops_count=0,
            baggage_buffer=70,
            needs_bag_verify=True,
            typical=340.0,
            vs_typical="below",
            vs_typical_pct=-15,
        )
        data = offer.to_dict(currency="EUR")
        self.assertEqual(data["typical"], 340.0)
        self.assertEqual(data["vs_typical"], "below")
        self.assertEqual(data["vs_typical_pct"], -15)
        self.assertEqual(data["typical_deal"], "below typical 340 € (−15%)")
        self.assertEqual(set(data), OFFER_KEYS)
        self.assertNotIn("cheapest_date", data)
        self.assertNotIn("cheapest", data)
        self.assertEqual(offer.to_dict("USD")["typical_deal"], "below typical 340 USD (−15%)")
        self.assertNotIn("€", offer.to_dict("USD")["typical_deal"])

    def test_search_report_to_dict_uses_report_currency_not_euro_default(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 15))
        offer = FlightOffer(
            airline="Norse Atlantic",
            departure="21:15",
            arrival="09:40",
            price_text="289 USD",
            price=289.0,
            duration="7 hr 25 min",
            duration_hours=7.42,
            stops="Nonstop",
            stops_count=0,
            baggage_buffer=0,
            needs_bag_verify=True,
            typical=340.0,
            vs_typical="below",
            vs_typical_pct=-15,
        )
        report = SearchReport(
            searched_at=datetime(2026, 9, 1, 12, 0, 0),
            queries=(
                QuerySuccess(
                    query=query,
                    raw_count=1,
                    eligible_count=1,
                    offers=(offer,),
                ),
            ),
            currency="USD",
        )
        deal = report.to_dict()["queries"][0]["offers"][0]["typical_deal"]
        self.assertEqual(deal, "below typical 340 USD (−15%)")
        self.assertNotIn("€", deal)

    def test_two_stop_offer_hides_string_layover_city(self) -> None:
        offer = FlightOffer(
            airline="Iberia",
            departure="07:00",
            arrival="22:00",
            price_text="€199",
            price=199.0,
            duration="15 hr",
            duration_hours=15.0,
            stops="2 stops",
            stops_count=2,
            layover_city=None,
            layover_hours=None,
            baggage_buffer=0,
            needs_bag_verify=False,
            legs=(
                RawJourneyLeg(
                    departure="07:00",
                    arrival="22:00",
                    duration="15 hr",
                    stops="2 stops",
                    layovers=(
                        RawLayover(city="LIS", hours=2.0),
                        RawLayover(city="GRU", hours=3.5),
                    ),
                ),
            ),
        )
        data = offer.to_dict(currency="EUR")
        self.assertIsNone(data["layover_city"])
        self.assertEqual([row["city"] for row in data["legs"][0]["layovers"]], ["LIS", "GRU"])

    def test_error_codes_serialise_as_their_string_values(self) -> None:
        self.assertEqual(self.data["queries"][1]["error"]["code"], "no_results")

    def test_schema_version_is_2(self) -> None:
        self.assertEqual(self.data["schema_version"], 2)

    def test_fetch_backend_is_in_the_closed_set(self) -> None:
        self.assertIn(self.data["fetch_backend"], FLIGHT_FETCH_BACKENDS)

    def test_forbidden_keys_are_absent(self) -> None:
        assert_no_forbidden_keys(self, self.data)

    def test_the_whole_report_is_json_serialisable(self) -> None:
        assert_json_serialisable(self.data)

    def test_round_trip_query_carries_return_date_and_trip_kind(self) -> None:
        query = RoundTrip("JFK", "CDG", date(2026, 12, 3), date(2026, 12, 9))
        offer = FlightOffer(
            airline="Iberia",
            departure="07:00",
            arrival="09:30",
            price_text="€209",
            price=209.0,
            duration="2 hr 30 min",
            duration_hours=2.5,
            stops="Nonstop",
            stops_count=0,
            baggage_buffer=0,
            needs_bag_verify=False,
            legs=(
                RawJourneyLeg(departure="07:00", arrival="09:30", duration="2 hr 30 min"),
                RawJourneyLeg(departure="14:00", arrival="16:20", duration="2 hr 20 min"),
            ),
        )
        data = QuerySuccess(query=query, raw_count=1, eligible_count=1, offers=(offer,)).to_dict(
            currency="EUR"
        )
        self.assertEqual(data["query"]["trip"], "rt")
        self.assertEqual(data["query"]["return_date"], "2026-12-09")
        self.assertEqual(data["query"]["departure_date"], "2026-12-03")
        self.assertEqual(len(data["offers"][0]["legs"]), 2)
        self.assertEqual(data["offers"][0]["legs"][1]["departure"], "14:00")
        self.assertEqual(data["offers"][0]["legs"][1]["arrival"], "16:20")
        self.assertNotIn("stops_compare", data)

    def test_stops_compare_is_an_extra_success_key(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        nonstop = StopsCompareSide.from_offer(
            FlightOffer(
                airline="JetBlue",
                departure="07:15",
                arrival="08:40",
                price_text="$39",
                price=39.0,
                duration="1 hr 25 min",
                duration_hours=1.42,
                stops="Nonstop",
                stops_count=0,
                baggage_buffer=70,
                needs_bag_verify=True,
            )
        )
        one_stop = StopsCompareSide.from_offer(
            FlightOffer(
                airline="Ryanair",
                departure="06:00",
                arrival="10:00",
                price_text="€29",
                price=29.0,
                duration="4 hr",
                duration_hours=4.0,
                stops="1 stop",
                stops_count=1,
                layover_city="OPO",
                layover_hours=1.5,
                baggage_buffer=70,
                needs_bag_verify=True,
            )
        )
        data = QuerySuccess(
            query=query,
            raw_count=2,
            eligible_count=2,
            offers=(),
            stops_compare=StopsCompare(nonstop=nonstop, one_stop=one_stop),
        ).to_dict(currency="EUR")
        self.assertEqual(set(data), SUCCESS_KEYS | {"stops_compare"})
        self.assertEqual(set(data["stops_compare"]), {"nonstop", "one_stop"})
        self.assertEqual(set(data["stops_compare"]["nonstop"]), STOPS_COMPARE_SIDE_KEYS)
        self.assertEqual(set(data["stops_compare"]["one_stop"]), STOPS_COMPARE_SIDE_KEYS)
        self.assertEqual(data["stops_compare"]["nonstop"]["price"], 39.0)
        self.assertEqual(data["stops_compare"]["one_stop"]["price"], 29.0)
        self.assertEqual(data["stops_compare"]["one_stop"]["layover_city"], "OPO")

    def test_price_insight_keys_and_drift_are_additive(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        insight = PriceInsight(
            level="typical",
            lowest=293.0,
            typical_range=(170.0, 465.0),
            currency="USD",
            page_label="Prices are currently typical",
            history=(("2026-08-17", 300.0),),
        )
        data = QuerySuccess(
            query=query,
            raw_count=1,
            eligible_count=0,
            offers=(),
            price_insight=insight,
        ).to_dict(currency="USD")
        self.assertEqual(set(data["price_insight"]), INSIGHT_KEYS)
        self.assertEqual(data["price_insight"]["source"], "google_flights")
        self.assertEqual(data["price_insight"]["history"], [{"date": "2026-08-17", "price": 300.0}])
        self.assertNotIn("price_insight_error", data)
        drifted = QuerySuccess(
            query=query,
            raw_count=1,
            eligible_count=0,
            offers=(),
            price_insight_error="markup_drift",
        ).to_dict(currency="USD")
        self.assertIsNone(drifted["price_insight"])
        self.assertEqual(drifted["price_insight_error"], "markup_drift")
        self.assertEqual(set(drifted), SUCCESS_KEYS | {"price_insight_error"})

    def test_distance_and_below_typical_low_come_only_from_owned_values(self) -> None:
        offer = self.offer(price=99.0)
        insight = PriceInsight(
            level="low",
            lowest=99.0,
            typical_range=(170.0, 465.0),
            currency="USD",
            page_label="Prices are currently low",
        )
        one_way = FlightQuery("JFK", "LHR", date(2026, 9, 1))
        packaged = RoundTrip("JFK", "LHR", date(2026, 9, 1), date(2026, 9, 8))

        def row(query, currency="USD", insight=insight, offer=offer):
            return QuerySuccess(
                query=query,
                raw_count=1,
                eligible_count=1,
                offers=(offer,),
                price_insight=insight,
            ).to_dict(currency=currency)

        single, both = row(one_way), row(packaged)
        self.assertAlmostEqual(single["distance_km"], 5540, delta=10)
        self.assertAlmostEqual(both["distance_km"], 2 * single["distance_km"], delta=1)
        self.assertEqual(
            single["offers"][0]["price_per_km"], round(99.0 / single["distance_km"], 4)
        )
        self.assertEqual(single["offers"][0]["below_typical_low_amount"], 71.0)
        self.assertEqual(single["offers"][0]["below_typical_low_pct"], 41.8)
        for absent in (
            row(one_way, currency="GBP"),
            row(one_way, insight=None),
            row(one_way, offer=self.offer(price=170.0)),
        ):
            self.assertNotIn("below_typical_low_amount", absent["offers"][0])
            self.assertNotIn("below_typical_low_pct", absent["offers"][0])
        with patch("viajante.airports.airport_geo", return_value=None):
            unknown = row(one_way)
        self.assertNotIn("distance_km", unknown)
        self.assertNotIn("price_per_km", unknown["offers"][0])

    @staticmethod
    def offer(price: float) -> FlightOffer:
        return FlightOffer(
            airline="JetBlue",
            departure="07:15",
            arrival="19:40",
            price_text=f"${price:g}",
            price=price,
            duration="7 hr 25 min",
            duration_hours=7.42,
            stops="Nonstop",
            stops_count=0,
            baggage_buffer=0,
            needs_bag_verify=False,
        )

    def test_stops_compare_omits_an_empty_side(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1), max_stops=1)
        one_stop = StopsCompareSide(
            airline="Ryanair",
            price_text="€29",
            price=29.0,
            duration="4 hr",
            duration_hours=4.0,
            stops="1 stop",
            stops_count=1,
            departure="06:00",
            arrival="10:00",
        )
        data = QuerySuccess(
            query=query,
            raw_count=1,
            eligible_count=1,
            offers=(),
            stops_compare=StopsCompare(one_stop=one_stop),
        ).to_dict(currency="EUR")
        self.assertEqual(set(data["stops_compare"]), {"one_stop"})
        self.assertNotIn("nonstop", data["stops_compare"])

    def test_google_flights_url_is_an_extra_key_on_query_and_offer(self) -> None:
        query = FlightQuery("JFK", "LHR", date(2026, 9, 1))
        url = google_flights_url(query, currency="USD")
        offer = FlightOffer(
            airline="JetBlue",
            departure="07:15",
            arrival="08:40",
            price_text="$39",
            price=39.0,
            duration="1 hr 25 min",
            duration_hours=1.42,
            stops="Nonstop",
            stops_count=0,
            baggage_buffer=0,
            needs_bag_verify=False,
            booking_token="tok",
            google_flights_url=url,
        )
        data = QuerySuccess(
            query=query,
            raw_count=1,
            eligible_count=1,
            offers=(offer,),
            google_flights_url=url,
        ).to_dict(currency="EUR")
        self.assertEqual(data["query"]["google_flights_url"], url)
        self.assertEqual(data["offers"][0]["google_flights_url"], url)
        self.assertEqual(data["offers"][0]["booking_token"], "tok")

    def test_multi_city_carries_an_owned_google_flights_search_url(self) -> None:
        trip = MultiCity(
            (
                FlightLeg("JFK", "LHR", date(2026, 9, 1)),
                FlightLeg("LHR", "CDG", date(2026, 9, 3)),
            )
        )
        url = google_flights_url(trip, currency="EUR")
        self.assertIsNotNone(url)
        self.assertIn("tfs=", url or "")
        offer = FlightOffer(
            airline="Iberia",
            departure="07:00",
            arrival="08:20",
            price_text="€90",
            price=90.0,
            duration="1 hr 20 min",
            duration_hours=1.33,
            stops="Nonstop",
            stops_count=0,
            baggage_buffer=0,
            needs_bag_verify=False,
            google_flights_url=url,
        )
        data = QuerySuccess(
            query=trip,
            raw_count=1,
            eligible_count=1,
            offers=(offer,),
            google_flights_url=url,
        ).to_dict(currency="EUR")
        self.assertEqual(data["query"]["google_flights_url"], url)
        self.assertEqual(data["offers"][0]["google_flights_url"], url)


if __name__ == "__main__":
    unittest.main()
