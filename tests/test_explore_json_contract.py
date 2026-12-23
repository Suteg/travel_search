from __future__ import annotations

import _isolate  # noqa: F401
import unittest
from datetime import date, datetime, timezone

from _json_contract import assert_json_serialisable, assert_no_forbidden_keys
from viajante.models import (
    ExploreDestination,
    ExploreReport,
    SearchError,
    SearchErrorCode,
    StopsCompare,
    StopsCompareSide,
)

REPORT_KEYS = {
    "schema_version",
    "searched_at",
    "currency",
    "locale",
    "origin",
    "from",
    "days",
    "fetch_backend",
    "fetch_ms",
    "coverage",
    "destinations",
}
REPORT_ERROR_KEYS = REPORT_KEYS | {"error"}
DESTINATION_KEYS = {"iata", "city", "country", "price"}
DESTINATION_TYPICAL_KEYS = {"typical", "vs_typical", "vs_typical_pct", "typical_deal"}
DESTINATION_SHOP_CLOCK_KEYS = {"duration_hours", "departure", "arrival"}
ERROR_KEYS = {"code", "message"}
EXPLORE_FETCH_BACKENDS = {"explore"}


def _report(*, with_error: bool = False) -> ExploreReport:
    return ExploreReport(
        searched_at=datetime(2026, 8, 11, 10, 32, 0, tzinfo=timezone.utc),
        currency="JPY",
        origin="NRT",
        start_date=date(2026, 9, 1),
        days=7,
        destinations=(
            ExploreDestination(iata="OPO", city="Porto", country="Portugal", price=42.0),
        ),
        fetch_backend="explore",
        fetch_ms=800,
        error=(
            SearchError(
                code=SearchErrorCode.FETCH_FAILED,
                message="Explore catalog fetch failed.",
            )
            if with_error
            else None
        ),
    )


class ExploreJsonContractTests(unittest.TestCase):
    """A renamed or dropped key is a breaking change for anyone reading --save output."""

    def setUp(self) -> None:
        self.data = _report().to_dict()

    def test_report_keys_are_exactly_the_documented_set(self) -> None:
        self.assertEqual(set(self.data), REPORT_KEYS)

    def test_error_report_adds_only_the_error_key(self) -> None:
        data = _report(with_error=True).to_dict()
        self.assertEqual(set(data), REPORT_ERROR_KEYS)
        self.assertEqual(set(data["error"]), ERROR_KEYS)

    def test_destination_shape_is_exact(self) -> None:
        self.assertEqual(
            set(self.data["destinations"][0]), DESTINATION_KEYS | {"distance_km", "price_per_km"}
        )

    def test_declared_constants_are_stable(self) -> None:
        self.assertEqual(self.data["schema_version"], 2)
        self.assertEqual(self.data["currency"], "JPY")
        self.assertEqual(self.data["locale"], "en")
        self.assertEqual(self.data["origin"], "NRT")
        self.assertEqual(self.data["from"], "2026-09-01")
        self.assertEqual(self.data["days"], 7)
        self.assertEqual(self.data["fetch_backend"], "explore")
        self.assertEqual(self.data["fetch_ms"], 800)
        self.assertFalse(self.data["coverage"]["complete"])
        self.assertEqual(self.data["coverage"]["strategy"], "heuristic")
        self.assertEqual(self.data["coverage"]["stopping_reason"], "shortlist_limit")
        self.assertIn("outside", self.data["coverage"]["unsearched"])

    def test_schema_version_is_2(self) -> None:
        self.assertEqual(self.data["schema_version"], 2)

    def test_fetch_backend_is_in_the_closed_set(self) -> None:
        self.assertIn(self.data["fetch_backend"], EXPLORE_FETCH_BACKENDS)

    def test_forbidden_keys_are_absent(self) -> None:
        assert_no_forbidden_keys(self, self.data)

    def test_timestamp_is_utc_iso_with_a_trailing_z(self) -> None:
        self.assertEqual(self.data["searched_at"], "2026-08-11T10:32:00Z")

    def test_the_whole_report_is_json_serialisable(self) -> None:
        assert_json_serialisable(self.data)

    def test_stops_compare_is_an_extra_dest_key_from_shop(self) -> None:
        dest = ExploreDestination(
            iata="OPO",
            city="Porto",
            country="Portugal",
            price=42.0,
            stops_compare=StopsCompare(
                nonstop=StopsCompareSide(
                    airline="Ryanair",
                    price_text="€42",
                    price=42.0,
                    duration="1 hr",
                    duration_hours=1.0,
                    stops="Nonstop",
                    stops_count=0,
                    departure="07:00",
                    arrival="07:50",
                )
            ),
        )
        data = dest.to_dict(currency="EUR")
        self.assertEqual(set(data), DESTINATION_KEYS | {"stops_compare"})
        self.assertEqual(set(data["stops_compare"]), {"nonstop"})
        self.assertNotIn("one_stop", data["stops_compare"])
        catalog = ExploreDestination(iata="LIS", city="Lisbon", country="Portugal", price=61.0)
        self.assertEqual(set(catalog.to_dict(currency="EUR")), DESTINATION_KEYS)

    def test_google_flights_url_is_an_extra_key_when_present(self) -> None:
        dest = ExploreDestination(
            iata="OPO",
            city="Porto",
            country="Portugal",
            price=42.0,
            google_flights_url="https://www.google.com/travel/flights?tfs=opo",
        )
        data = dest.to_dict(currency="EUR")
        self.assertEqual(set(data), DESTINATION_KEYS | {"google_flights_url"})
        self.assertNotIn("booking_token", data)
        report = ExploreReport(
            searched_at=datetime(2026, 8, 11, 10, 32, 0, tzinfo=timezone.utc),
            origin="NRT",
            start_date=date(2026, 9, 1),
            days=7,
            destinations=(dest,),
            google_flights_url="https://www.google.com/travel/flights?tfs=report",
            currency="EUR",
        ).to_dict()
        self.assertEqual(set(report), REPORT_KEYS | {"google_flights_url"})
        catalog = ExploreDestination(iata="LIS", city="Lisbon", country="Portugal", price=61.0)
        self.assertEqual(set(catalog.to_dict(currency="EUR")), DESTINATION_KEYS)
        self.assertNotIn("booking_token", catalog.to_dict(currency="EUR"))

    def test_typical_is_an_extra_dest_key_when_stamped(self) -> None:
        dest = ExploreDestination(
            iata="OPO",
            city="Porto",
            country="Portugal",
            price=80.0,
            typical=100.0,
            vs_typical="below",
            vs_typical_pct=-20,
        )
        data = dest.to_dict(currency="EUR")
        self.assertEqual(set(data), DESTINATION_KEYS | DESTINATION_TYPICAL_KEYS)
        self.assertEqual(data["typical"], 100.0)
        self.assertEqual(data["vs_typical"], "below")
        self.assertEqual(data["vs_typical_pct"], -20)
        self.assertEqual(data["typical_deal"], "below typical 100 € (−20%)")
        catalog = ExploreDestination(iata="LIS", city="Lisbon", country="Portugal", price=61.0)
        self.assertEqual(set(catalog.to_dict(currency="EUR")), DESTINATION_KEYS)
        self.assertNotIn("typical", catalog.to_dict(currency="EUR"))
        self.assertNotIn("vs_typical", catalog.to_dict(currency="EUR"))
        self.assertNotIn("vs_typical_pct", catalog.to_dict(currency="EUR"))
        self.assertNotIn("typical_deal", catalog.to_dict(currency="EUR"))

    def test_owned_duration_and_clocks_are_extra_dest_keys_when_shopped(self) -> None:
        dest = ExploreDestination(
            iata="OPO",
            city="Porto",
            country="Portugal",
            price=42.0,
            duration_hours=1.0,
            departure="07:00",
            arrival="07:50",
        )
        data = dest.to_dict(currency="EUR")
        self.assertEqual(set(data), DESTINATION_KEYS | DESTINATION_SHOP_CLOCK_KEYS)
        self.assertEqual(data["duration_hours"], 1.0)
        self.assertEqual(data["departure"], "07:00")
        self.assertEqual(data["arrival"], "07:50")
        catalog = ExploreDestination(iata="LIS", city="Lisbon", country="Portugal", price=61.0)
        self.assertEqual(set(catalog.to_dict(currency="EUR")), DESTINATION_KEYS)
        self.assertNotIn("duration_hours", catalog.to_dict(currency="EUR"))
        self.assertNotIn("departure", catalog.to_dict(currency="EUR"))
        self.assertNotIn("arrival", catalog.to_dict(currency="EUR"))
        silent = ExploreDestination(
            iata="FCO",
            city="Rome",
            country="Italy",
            price=90.0,
        )
        self.assertIsNone(silent.duration_hours)
        self.assertNotIn("duration_hours", silent.to_dict(currency="EUR"))

    def test_baggage_buffer_is_an_extra_dest_key_when_shopped(self) -> None:
        dest = ExploreDestination(
            iata="OPO",
            city="Porto",
            country="Portugal",
            price=40.0,
            baggage_buffer=70,
        )
        data = dest.to_dict(currency="EUR")
        self.assertEqual(set(data), DESTINATION_KEYS | {"baggage_buffer"})
        self.assertEqual(data["baggage_buffer"], 70)
        catalog = ExploreDestination(iata="LIS", city="Lisbon", country="Portugal", price=61.0)
        self.assertEqual(set(catalog.to_dict(currency="EUR")), DESTINATION_KEYS)
        self.assertNotIn("baggage_buffer", catalog.to_dict(currency="EUR"))
        self.assertNotIn("needs_bag_verify", catalog.to_dict(currency="EUR"))


if __name__ == "__main__":
    unittest.main()
