from __future__ import annotations

import _isolate  # noqa: F401
import inspect
import io
import json
import subprocess
import sys
import threading
import types
import unittest
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from viajante import mcp_handlers
from viajante.explore import DEFAULT_EXPLORE_TOP
from viajante.mcp_handlers import (
    compare_awards_tool,
    lookup_airports_tool,
    lookup_transfers_tool,
    search_dates_tool,
    search_explore_tool,
    search_flex_tool,
    search_flights_tool,
    search_hidden_city_tool,
    search_hotel_rooms_tool,
    search_hotels_tool,
    search_trip_tool,
    validate_itinerary_tool,
)

FUTURE = (date.today() + timedelta(days=30)).isoformat()
FUTURE_OUT = (date.today() + timedelta(days=33)).isoformat()
FUTURE_END = (date.today() + timedelta(days=36)).isoformat()
PAST = (date.today() - timedelta(days=1)).isoformat()


def _report(**payload: object) -> MagicMock:
    report = MagicMock()
    report.to_dict.return_value = {
        "schema_version": 2,
        **payload,
    }
    return report


class McpHandlerTests(unittest.TestCase):
    def setUp(self) -> None:
        mcp_handlers._CACHE.clear()

    def test_handlers_do_not_import_the_sdk(self) -> None:
        code = (
            "import sys, viajante.mcp_handlers;"
            "sys.exit(any(m == 'mcp' or m.startswith('mcp.') for m in sys.modules))"
        )
        subprocess.run([sys.executable, "-c", code], check=True)

    def test_lookup_airports_returns_dicts(self) -> None:
        rows = lookup_airports_tool("NRT", limit=3)
        self.assertGreaterEqual(len(rows), 1)
        self.assertIn("iata", rows[0])
        self.assertNotIn("success", rows[0])

    def test_lookup_london_ranks_passenger_airports_first(self) -> None:
        rows = lookup_airports_tool("london", limit=8)
        codes = [row["iata"] for row in rows]
        self.assertLess(codes.index("LHR"), codes.index("BQH") if "BQH" in codes else len(codes))
        self.assertTrue({"LHR", "LGW", "STN"} <= set(codes[:5]))

    def test_search_flights_returns_report_to_dict(self) -> None:
        fake = _report(queries=[], currency="USD")
        with patch("viajante.mcp_handlers.search_flights", return_value=fake) as search:
            payload = search_flights_tool([f"JFK-LHR:{FUTURE}"], top=3)
        search.assert_called_once()
        self.assertEqual(payload["schema_version"], 2)
        self.assertIn("queries", payload)
        self.assertNotIn("success", payload)
        self.assertNotIn("flights", payload)

    def test_search_flights_accepts_cli_filters_and_round_trip_alias(self) -> None:
        fake = _report(queries=[], currency="USD")
        with patch("viajante.mcp_handlers.search_flights", return_value=fake) as search:
            search_flights_tool(
                [f"JFK-CDG:{FUTURE}:{FUTURE_OUT}"],
                trip="round-trip",
                airlines="IB,I2",
                exclude_airlines="FR",
                depart_window="7-12",
                arrive_before="10:00",
                depart_after="18:00",
                max_duration=8,
                min_layover=1,
                max_layover=6,
                via="IST",
                exclude_via="DXB",
                no_overnight="IST",
                require_overnight="any",
                exclude_airports="HND",
                include_airports="NRT,HND",
                baggage_buffer=0,
                sort="duration",
            )
        kwargs = search.call_args.kwargs
        self.assertEqual(type(search.call_args.args[0][0]).__name__, "RoundTrip")
        self.assertEqual(kwargs["airlines"], ("IB", "I2"))
        self.assertEqual(kwargs["exclude_airlines"], ("FR",))
        self.assertEqual(kwargs["depart_window"], (7 * 60, 12 * 60 + 59))
        self.assertEqual(kwargs["arrive_before"], 10 * 60)
        self.assertEqual(kwargs["depart_after"], 18 * 60)
        self.assertEqual(kwargs["max_duration_hours"], 8)
        self.assertEqual(kwargs["min_layover_hours"], 1)
        self.assertEqual(kwargs["max_layover_hours"], 6)
        self.assertEqual(kwargs["via"], ("IST",))
        self.assertEqual(kwargs["exclude_via"], ("DXB",))
        self.assertEqual(kwargs["no_overnight"], ("IST",))
        self.assertEqual(kwargs["require_overnight"], ("any",))
        self.assertEqual(kwargs["exclude_airports"], ("HND",))
        self.assertEqual(kwargs["include_airports"], ("NRT", "HND"))
        self.assertEqual(kwargs["baggage_buffer"], 0)
        self.assertEqual(kwargs["sort"], "duration")

    def test_search_flights_forwards_proxy(self) -> None:
        fake = _report(queries=[], currency="USD")
        with patch("viajante.mcp_handlers.search_flights", return_value=fake) as search:
            search_flights_tool(
                [f"JFK-LHR:{FUTURE}"],
                proxy="http://127.0.0.1:8080",
            )
        self.assertEqual(search.call_args.kwargs["proxy"], "http://127.0.0.1:8080")
        with patch("viajante.mcp_handlers.search_flights", return_value=fake) as search:
            search_flights_tool([f"JFK-LHR:{FUTURE}"])
        self.assertIsNone(search.call_args.kwargs["proxy"])

    def test_search_flights_accepts_clock_window_and_price_sort(self) -> None:
        fake = _report(queries=[], currency="USD")
        with patch("viajante.mcp_handlers.search_flights", return_value=fake) as search:
            search_flights_tool(
                [f"JFK-LHR:{FUTURE}"],
                depart_window="06:00-20:00",
                sort="price",
            )
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["depart_window"], (6 * 60, 20 * 60))
        self.assertEqual(kwargs["sort"], "price")

    def test_search_flights_nearby_expands_before_search(self) -> None:
        fake = _report(queries=[], currency="USD")
        with patch("viajante.mcp_handlers.search_flights", return_value=fake) as search:
            search_flights_tool([f"BOS-LHR:{FUTURE}"], nearby=True)
        trips = search.call_args.args[0]
        dests = {trip.destination for trip in trips}
        self.assertGreater(len(trips), 1)
        self.assertEqual(trips[0].destination, "LHR")
        self.assertTrue({"LHR", "LGW", "STN"} <= dests)
        with patch("viajante.mcp_handlers.search_flights", return_value=fake) as search:
            search_flights_tool(
                [f"YVR-LHR:{FUTURE}", f"LGW-YVR:{FUTURE_OUT}"],
                trip="rt",
                nearby=True,
            )
        packed = search.call_args.args[0]
        self.assertEqual(len(packed), 1)
        self.assertEqual(
            [(leg.origin, leg.destination) for leg in packed[0].legs],
            [("YVR", "LHR"), ("LGW", "YVR")],
        )

    def test_search_flights_accepts_alliance_filters(self) -> None:
        fake = _report(queries=[], currency="USD")
        with patch("viajante.mcp_handlers.search_flights", return_value=fake) as search:
            search_flights_tool(
                [f"LHR-JFK:{FUTURE}"],
                alliance="oneworld",
                exclude_alliance="star",
            )
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["alliances"], ("oneworld",))
        self.assertEqual(kwargs["exclude_alliances"], ("star",))

    def test_search_flights_accepts_bags_and_carry_on(self) -> None:
        fake = _report(queries=[], currency="USD")
        with patch("viajante.mcp_handlers.search_flights", return_value=fake) as search:
            search_flights_tool([f"NRT-SIN:{FUTURE}"], bags=1, carry_on=1)
        trip = search.call_args.args[0][0]
        self.assertEqual(trip.bags, 1)
        self.assertEqual(trip.carry_on, 1)

    def test_search_flights_accepts_named_price_cap(self) -> None:
        fake = _report(queries=[], currency="USD")
        with patch("viajante.mcp_handlers.search_flights", return_value=fake) as search:
            search_flights_tool([f"GRU-EZE:{FUTURE}"], price_cap=200)
        trip = search.call_args.args[0][0]
        self.assertEqual(trip.price_cap, 200)
        with patch("viajante.mcp_handlers.search_flights", return_value=fake) as search:
            search_flights_tool([f"JFK-LHR:{FUTURE}"])
        self.assertIsNone(search.call_args.args[0][0].price_cap)

    def test_search_flights_accepts_occupancy_and_locale_params(self) -> None:
        fake = _report(queries=[], currency="USD")
        with patch("viajante.mcp_handlers.search_flights", return_value=fake) as search:
            search_flights_tool(
                [f"JFK-LHR:{FUTURE}"],
                adults=2,
                children=1,
                infants_in_seat=1,
                infants_on_lap=1,
                currency="usd",
                country="us",
            )
        trip = search.call_args.args[0][0]
        self.assertEqual(trip.adults, 2)
        self.assertEqual(trip.children, 1)
        self.assertEqual(trip.infants_in_seat, 1)
        self.assertEqual(trip.infants_on_lap, 1)
        self.assertEqual(search.call_args.kwargs["currency"], "USD")
        self.assertEqual(search.call_args.kwargs["country"], "us")

    def test_past_flight_date_fails_before_search(self) -> None:
        with patch("viajante.mcp_handlers.search_flights") as search:
            with self.assertRaises(ValueError):
                search_flights_tool([f"JFK-LHR:{PAST}"])
        search.assert_not_called()

    def test_search_dates_does_not_pass_fetch(self) -> None:
        fake = _report(days=[])
        with patch("viajante.mcp_handlers.search_dates", return_value=fake) as search:
            payload = search_dates_tool("JFK-LHR", FUTURE, FUTURE_OUT)
        kwargs = search.call_args.kwargs
        self.assertNotIn("fetch", kwargs)
        self.assertEqual(kwargs["trip"], "one-way")
        self.assertIsNone(kwargs["nights"])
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
        self.assertEqual(kwargs["children"], 0)
        self.assertEqual(kwargs["infants_in_seat"], 0)
        self.assertEqual(kwargs["infants_on_lap"], 0)
        self.assertEqual(kwargs["currency"], "USD")
        self.assertIsNone(kwargs["country"])
        self.assertEqual(payload["schema_version"], 2)
        self.assertIsNone(kwargs.get("sort"))

    def test_search_dates_forwards_named_sort(self) -> None:
        fake = _report(days=[])
        with patch("viajante.mcp_handlers.search_dates", return_value=fake) as search:
            search_dates_tool("GRU-EZE", FUTURE, FUTURE_OUT, sort="duration")
        self.assertEqual(search.call_args.kwargs["sort"], "duration")

    def test_search_dates_unnamed_buffer_uses_the_default(self) -> None:
        fake = _report(days=[])
        with patch("viajante.mcp_handlers.search_dates", return_value=fake) as search:
            search_dates_tool("JFK-LHR", FUTURE, FUTURE_OUT)
        self.assertEqual(search.call_args.kwargs["baggage_buffer"], 0)

    def test_search_dates_forwards_named_buffer(self) -> None:
        fake = _report(days=[])
        with patch("viajante.mcp_handlers.search_dates", return_value=fake) as search:
            search_dates_tool("JFK-LHR", FUTURE, FUTURE_OUT, baggage_buffer=0)
        self.assertEqual(search.call_args.kwargs["baggage_buffer"], 0)

    def test_search_dates_forwards_named_occupancy(self) -> None:
        fake = _report(days=[])
        with patch("viajante.mcp_handlers.search_dates", return_value=fake) as search:
            search_dates_tool(
                "JFK-LHR",
                FUTURE,
                FUTURE_OUT,
                adults=2,
                children=1,
                infants_in_seat=1,
                infants_on_lap=1,
            )
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["adults"], 2)
        self.assertEqual(kwargs["children"], 1)
        self.assertEqual(kwargs["infants_in_seat"], 1)
        self.assertEqual(kwargs["infants_on_lap"], 1)

    def test_search_dates_forwards_named_currency_country(self) -> None:
        fake = _report(days=[])
        with patch("viajante.mcp_handlers.search_dates", return_value=fake) as search:
            search_dates_tool("JFK-LHR", FUTURE, FUTURE_OUT, currency="usd", country="us")
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["currency"], "USD")
        self.assertEqual(kwargs["country"], "us")

    def test_search_dates_forwards_owned_shop_filters(self) -> None:
        fake = _report(days=[])
        with patch("viajante.mcp_handlers.search_dates", return_value=fake) as search:
            search_dates_tool(
                "JFK-LHR",
                FUTURE,
                FUTURE_OUT,
                bags=1,
                carry_on=1,
                via="LIS",
                exclude_via="DXB",
                no_overnight="IST",
                require_overnight="IST",
                exclude_airports="HND",
                include_airports="NRT,HND",
                airlines="IB",
                exclude_airlines="FR",
                alliance="star",
                exclude_alliance="oneworld",
                price_cap=200,
                depart_window="7-12",
                arrive_before="10:00",
                depart_after="18:00",
                max_layover=3,
                min_layover=1,
                max_duration=8,
            )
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

    def test_search_dates_nearby_forwards(self) -> None:
        fake = _report(days=[])
        with patch("viajante.mcp_handlers.search_dates", return_value=fake) as search:
            search_dates_tool("BOS-LHR", FUTURE, FUTURE_OUT, nearby=True)
        self.assertTrue(search.call_args.kwargs["nearby"])
        with patch("viajante.mcp_handlers.search_dates", return_value=fake) as search:
            search_dates_tool("JFK-LHR", FUTURE, FUTURE_OUT)
        self.assertFalse(search.call_args.kwargs["nearby"])

    def test_search_dates_nearby_tuple_wraps_queries(self) -> None:
        first = _report(origin="BOS", destination="LHR")
        second = _report(origin="BOS", destination="LGW")
        with patch("viajante.mcp_handlers.search_dates", return_value=(first, second)):
            payload = search_dates_tool("BOS-LHR", FUTURE, FUTURE_OUT, nearby=True)
        self.assertEqual(
            payload["queries"],
            [first.to_dict.return_value, second.to_dict.return_value],
        )
        self.assertNotIn("origin", payload)

    def test_search_dates_accepts_nights_as_round_trip(self) -> None:
        fake = _report(days=[], trip="rt", nights=5)
        with patch("viajante.mcp_handlers.search_dates", return_value=fake) as search:
            payload = search_dates_tool("BOS-LHR", FUTURE, FUTURE_OUT, nights=5)
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["trip"], "rt")
        self.assertEqual(kwargs["nights"], 5)
        self.assertEqual(payload["trip"], "rt")
        self.assertEqual(payload["nights"], 5)

    def test_search_dates_round_trip_without_nights_fails_before_search(self) -> None:
        with patch("viajante.mcp_handlers.search_dates") as search:
            with self.assertRaises(ValueError):
                search_dates_tool("BOS-LHR", FUTURE, FUTURE_OUT, trip="rt")
        search.assert_not_called()

    def test_past_date_window_fails_before_search(self) -> None:
        with patch("viajante.mcp_handlers.search_dates") as search:
            with self.assertRaises(ValueError):
                search_dates_tool("JFK-LHR", PAST, FUTURE)
        search.assert_not_called()

    def test_flight_failure_payload_carries_no_price_keys(self) -> None:
        from datetime import date as _date
        from datetime import datetime

        from viajante.models import (
            FlightQuery,
            QueryFailure,
            SearchError,
            SearchErrorCode,
            SearchReport,
        )

        query = FlightQuery("JFK", "LHR", _date.fromisoformat(FUTURE))
        report = SearchReport(
            searched_at=datetime(2026, 8, 11, 10, 32, 0),
            queries=(
                QueryFailure(
                    query=query,
                    error=SearchError(SearchErrorCode.BLOCKED, "blocked"),
                ),
            ),
            currency="USD",
        )
        with patch("viajante.mcp_handlers.search_flights", return_value=report):
            payload = search_flights_tool([f"JFK-LHR:{FUTURE}"])
        text = str(payload)
        self.assertNotIn("flight_fare", text)
        self.assertNotIn("hotel_stay", text)
        failure = payload["queries"][0]
        self.assertEqual(failure["status"], "error")
        self.assertNotIn("offers", failure)
        self.assertNotIn("price", str(failure.get("error")))

    def test_gru_origin_proves_brl_at_handler(self) -> None:
        with patch("viajante.mcp_handlers.search_flights") as search:
            fake = _report(queries=[], currency="BRL")
            search.return_value = fake
            payload = search_flights_tool([f"GRU-SCL:{FUTURE}"])
        self.assertEqual(search.call_args.kwargs.get("currency"), "BRL")
        self.assertEqual(payload["currency"], "BRL")

    def test_search_flex_calendar_then_one_shop(self) -> None:
        fake = _report(
            chosen_date=FUTURE,
            days=[],
            offers=[],
            typical=None,
            vs_typical=None,
            trip="rt",
            nights=7,
        )
        with patch("viajante.mcp_handlers.search_flex", return_value=fake) as search:
            payload = search_flex_tool("BOS-LHR", FUTURE, 3, nights=7)
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["trip"], "rt")
        self.assertEqual(kwargs["nights"], 7)
        self.assertEqual(search.call_args.args[3], 3)
        self.assertEqual(payload["nights"], 7)
        self.assertNotIn("fetch", kwargs)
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
        self.assertEqual(kwargs["children"], 0)
        self.assertEqual(kwargs["infants_in_seat"], 0)
        self.assertEqual(kwargs["infants_on_lap"], 0)
        self.assertEqual(kwargs["currency"], "USD")
        self.assertEqual(kwargs["baggage_buffer"], 0)
        self.assertIsNone(kwargs["country"])

    def test_search_flex_forwards_named_occupancy(self) -> None:
        fake = _report(chosen_date=FUTURE, days=[], offers=[])
        with patch("viajante.mcp_handlers.search_flex", return_value=fake) as search:
            search_flex_tool(
                "BOS-LHR",
                FUTURE,
                3,
                adults=2,
                children=1,
                infants_in_seat=1,
                infants_on_lap=1,
            )
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["adults"], 2)
        self.assertEqual(kwargs["children"], 1)
        self.assertEqual(kwargs["infants_in_seat"], 1)
        self.assertEqual(kwargs["infants_on_lap"], 1)

    def test_search_flex_forwards_named_currency_country(self) -> None:
        fake = _report(chosen_date=FUTURE, days=[], offers=[])
        with patch("viajante.mcp_handlers.search_flex", return_value=fake) as search:
            search_flex_tool("JFK-LHR", FUTURE, 3, currency="usd", country="us")
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["currency"], "USD")
        self.assertEqual(kwargs["country"], "us")

    def test_search_flex_forwards_owned_shop_filters(self) -> None:
        fake = _report(chosen_date=FUTURE, days=[], offers=[])
        with patch("viajante.mcp_handlers.search_flex", return_value=fake) as search:
            search_flex_tool(
                "BOS-LHR",
                FUTURE,
                3,
                bags=1,
                via="IST",
                no_overnight="any",
                require_overnight="IST",
                exclude_airports="HND",
                include_airports="NRT,HND",
                airlines="BA",
                alliance="oneworld",
                exclude_alliance="star",
                price_cap=400,
                depart_window="06:00-20:00",
                arrive_before="10:00",
                depart_after="18:00",
                max_layover=3,
                min_layover=1,
                max_duration=8,
            )
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["bags"], 1)
        self.assertEqual(kwargs["via"], ("IST",))
        self.assertEqual(kwargs["no_overnight"], ("any",))
        self.assertEqual(kwargs["require_overnight"], ("IST",))
        self.assertEqual(kwargs["exclude_airports"], ("HND",))
        self.assertEqual(kwargs["include_airports"], ("NRT", "HND"))
        self.assertEqual(kwargs["airlines"], ("BA",))
        self.assertEqual(kwargs["alliances"], ("oneworld",))
        self.assertEqual(kwargs["exclude_alliances"], ("star",))
        self.assertEqual(kwargs["price_cap"], 400)
        self.assertEqual(kwargs["depart_window"], (6 * 60, 20 * 60))
        self.assertEqual(kwargs["arrive_before"], 10 * 60)
        self.assertEqual(kwargs["depart_after"], 18 * 60)
        self.assertEqual(kwargs["max_layover_hours"], 3)
        self.assertEqual(kwargs["min_layover_hours"], 1)
        self.assertEqual(kwargs["max_duration_hours"], 8)

    def test_search_flex_nearby_forwards(self) -> None:
        fake = _report(days=[], offers=[])
        with patch("viajante.mcp_handlers.search_flex", return_value=fake) as search:
            search_flex_tool("BOS-LHR", FUTURE, 3, nearby=True)
        self.assertTrue(search.call_args.kwargs["nearby"])
        with patch("viajante.mcp_handlers.search_flex", return_value=fake) as search:
            search_flex_tool("SYD-AKL", FUTURE, 3)
        self.assertFalse(search.call_args.kwargs["nearby"])

    def test_search_flex_past_around_fails_before_search(self) -> None:
        with patch("viajante.mcp_handlers.search_flex") as search:
            with self.assertRaises(ValueError):
                search_flex_tool("BOS-LHR", PAST, 3)
        search.assert_not_called()

    def test_search_explore_defaults_match_cli_and_accepts_filters(self) -> None:
        fake = _report(destinations=[])
        with patch("viajante.mcp_handlers.search_explore", return_value=fake) as search:
            payload = search_explore_tool(
                "GRU",
                FUTURE,
                adults=2,
                cabin="business",
                max_stops=0,
            )
        self.assertEqual(search.call_args.kwargs["top"], DEFAULT_EXPLORE_TOP)
        self.assertEqual(search.call_args.kwargs["adults"], 2)
        self.assertEqual(search.call_args.kwargs["cabin"], "business")
        self.assertEqual(search.call_args.kwargs["max_stops"], 0)
        self.assertEqual(payload["schema_version"], 2)
        self.assertNotIn("success", payload)
        self.assertIsNone(search.call_args.kwargs["bags"])
        self.assertIsNone(search.call_args.kwargs["via"])
        self.assertIsNone(search.call_args.kwargs["no_overnight"])
        self.assertIsNone(search.call_args.kwargs["require_overnight"])
        self.assertIsNone(search.call_args.kwargs["exclude_airports"])
        self.assertIsNone(search.call_args.kwargs["include_airports"])
        self.assertIsNone(search.call_args.kwargs["exclude_regions"])
        self.assertIsNone(search.call_args.kwargs["airlines"])
        self.assertIsNone(search.call_args.kwargs["alliances"])
        self.assertIsNone(search.call_args.kwargs["exclude_alliances"])
        self.assertIsNone(search.call_args.kwargs["depart_window"])
        self.assertIsNone(search.call_args.kwargs["arrive_before"])
        self.assertIsNone(search.call_args.kwargs["depart_after"])
        self.assertIsNone(search.call_args.kwargs["max_layover_hours"])
        self.assertIsNone(search.call_args.kwargs["min_layover_hours"])
        self.assertIsNone(search.call_args.kwargs["max_duration_hours"])
        self.assertEqual(search.call_args.kwargs["children"], 0)
        self.assertEqual(search.call_args.kwargs["infants_in_seat"], 0)
        self.assertEqual(search.call_args.kwargs["infants_on_lap"], 0)
        self.assertEqual(search.call_args.kwargs["currency"], "BRL")
        self.assertIsNone(search.call_args.kwargs["country"])
        self.assertEqual(search.call_args.kwargs["sort"], "price")
        with patch("viajante.mcp_handlers.search_explore", return_value=fake) as search:
            search_explore_tool("SIN", FUTURE, price_cap=200)
        self.assertEqual(search.call_args.kwargs["price_cap"], 200)

    def test_search_explore_unnamed_buffer_uses_the_default(self) -> None:
        fake = _report(destinations=[])
        with patch("viajante.mcp_handlers.search_explore", return_value=fake) as search:
            search_explore_tool("NRT", FUTURE)
        self.assertEqual(search.call_args.kwargs["baggage_buffer"], 0)

    def test_search_explore_forwards_named_buffer(self) -> None:
        fake = _report(destinations=[])
        with patch("viajante.mcp_handlers.search_explore", return_value=fake) as search:
            search_explore_tool("NRT", FUTURE, baggage_buffer=0, sort="ranked")
        self.assertEqual(search.call_args.kwargs["baggage_buffer"], 0)
        self.assertEqual(search.call_args.kwargs["sort"], "ranked")

    def test_search_explore_forwards_named_occupancy(self) -> None:
        fake = _report(destinations=[])
        with patch("viajante.mcp_handlers.search_explore", return_value=fake) as search:
            search_explore_tool(
                "SYD",
                FUTURE,
                adults=2,
                children=1,
                infants_in_seat=1,
                infants_on_lap=1,
            )
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["adults"], 2)
        self.assertEqual(kwargs["children"], 1)
        self.assertEqual(kwargs["infants_in_seat"], 1)
        self.assertEqual(kwargs["infants_on_lap"], 1)

    def test_search_explore_forwards_named_currency_country(self) -> None:
        fake = _report(destinations=[])
        with patch("viajante.mcp_handlers.search_explore", return_value=fake) as search:
            search_explore_tool("JFK", FUTURE, currency="usd", country="us")
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["currency"], "USD")
        self.assertEqual(kwargs["country"], "us")

    def test_search_explore_forwards_owned_shop_filters(self) -> None:
        fake = _report(destinations=[])
        with patch("viajante.mcp_handlers.search_explore", return_value=fake) as search:
            search_explore_tool(
                "SIN",
                FUTURE,
                bags=1,
                carry_on=1,
                via="LIS",
                exclude_via="DXB",
                no_overnight="IST",
                require_overnight="IST",
                exclude_airports="HND",
                include_airports="NRT,HND",
                exclude_regions="asia",
                airlines="IB",
                exclude_airlines="FR",
                alliance="star",
                exclude_alliance="oneworld",
                price_cap=200,
                depart_window="7-12",
                arrive_before="10:00",
                depart_after="18:00",
                max_layover=3,
                min_layover=1,
                max_duration=8,
            )
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["bags"], 1)
        self.assertEqual(kwargs["carry_on"], 1)
        self.assertEqual(kwargs["via"], ("LIS",))
        self.assertEqual(kwargs["exclude_via"], ("DXB",))
        self.assertEqual(kwargs["no_overnight"], ("IST",))
        self.assertEqual(kwargs["require_overnight"], ("IST",))
        self.assertEqual(kwargs["exclude_airports"], ("HND",))
        self.assertEqual(kwargs["include_airports"], ("NRT", "HND"))
        self.assertEqual(kwargs["exclude_regions"], ("asia",))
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

    def test_search_explore_nearby_forwards(self) -> None:
        fake = _report(destinations=[])
        with patch("viajante.mcp_handlers.search_explore", return_value=fake) as search:
            search_explore_tool("LHR", FUTURE, nearby=True)
        self.assertTrue(search.call_args.kwargs["nearby"])
        with patch("viajante.mcp_handlers.search_explore", return_value=fake) as search:
            search_explore_tool("NRT", FUTURE)
        self.assertFalse(search.call_args.kwargs["nearby"])

    def test_search_explore_forwards_named_sort(self) -> None:
        fake = _report(destinations=[])
        with patch("viajante.mcp_handlers.search_explore", return_value=fake) as search:
            search_explore_tool("NRT", FUTURE, sort="duration")
        self.assertEqual(search.call_args.kwargs["sort"], "duration")

    def test_search_hotels_defaults_to_google(self) -> None:
        fake = _report(provider="google-hotels", queries=[])
        with patch("viajante.mcp_handlers.search_hotels", return_value=fake) as search:
            payload = search_hotels_tool("Prague", FUTURE, FUTURE_OUT, currency="CZK")
        self.assertEqual(search.call_args.kwargs["source"], "google")
        self.assertEqual(search.call_args.kwargs["currency"], "CZK")
        self.assertEqual(payload["provider"], "google-hotels")
        self.assertNotIn("success", payload)

    def test_search_hotels_forwards_google_filters(self) -> None:
        fake = _report(provider="google-hotels", queries=[])
        with patch("viajante.mcp_handlers.search_hotels", return_value=fake) as search:
            search_hotels_tool(
                "Prague",
                FUTURE,
                FUTURE_OUT,
                currency="EUR",
                amenities=["pool", "spa"],
                star_classes=[4],
                property_types=["hotel"],
                min_nightly_price=50,
                max_nightly_price=250,
            )
        query = search.call_args.args[0][0]
        self.assertEqual(query.amenities, ("pool", "spa"))
        self.assertEqual(query.star_classes, (4,))
        self.assertEqual(query.property_types, ("hotel",))
        self.assertEqual((query.min_nightly_price, query.max_nightly_price), (50.0, 250.0))

    def test_hotel_filter_schema_carries_catalogs(self) -> None:
        from viajante.mcp_schema import describe_input

        schema = {
            "properties": {
                name: {"anyOf": [{"type": "array"}, {"type": "null"}]}
                for name in ("property_types", "amenities", "star_classes")
            }
        }
        described = describe_input("search_trip", schema)
        props = described["properties"]
        self.assertIn("spa_hotel", props["property_types"]["anyOf"][0]["items"]["enum"])
        self.assertIn("apartment", props["property_types"]["anyOf"][0]["items"]["enum"])
        self.assertIn("ev_charger", props["amenities"]["anyOf"][0]["items"]["enum"])
        self.assertEqual(props["star_classes"]["anyOf"][0]["items"]["maximum"], 5)
        self.assertIn("not_applied", props["amenities"]["description"])

    def test_search_hotels_stays_runs_one_query_per_block(self) -> None:
        fake = _report(provider="google-hotels", queries=[])
        stays = [
            {"location": "Prague", "check_in": FUTURE, "check_out": FUTURE_OUT, "adults": 4},
            {"location": "Prague", "check_in": FUTURE_OUT, "check_out": FUTURE_END},
        ]
        with patch("viajante.mcp_handlers.search_hotels", return_value=fake) as search:
            search_hotels_tool(stays=stays, adults=3, currency="EUR")
        queries = search.call_args.args[0]
        self.assertEqual([q.adults for q in queries], [4, 3])
        self.assertEqual([q.check_in.isoformat() for q in queries], [FUTURE, FUTURE_OUT])

    def test_search_hotels_child_ages_top_level_and_per_stay(self) -> None:
        fake = _report(provider="google-hotels", queries=[])
        stays = [
            {"location": "Prague", "check_in": FUTURE, "check_out": FUTURE_OUT, "child_ages": [7]},
            {"location": "Prague", "check_in": FUTURE_OUT, "check_out": FUTURE_END},
        ]
        with patch("viajante.mcp_handlers.search_hotels", return_value=fake) as search:
            search_hotels_tool(stays=stays, child_ages=[1], currency="EUR")
        queries = search.call_args.args[0]
        self.assertEqual([q.child_ages for q in queries], [(7,), (1,)])
        with patch("viajante.mcp_handlers.search_hotels") as search:
            with self.assertRaises(ValueError):
                search_hotels_tool("Prague", FUTURE, FUTURE_OUT, child_ages=[18], currency="EUR")
            with self.assertRaises(ValueError):
                search_hotels_tool(
                    "Prague", FUTURE, FUTURE_OUT, child_ages=[1], source="skiplagged"
                )
        search.assert_not_called()

    def test_search_hotels_stays_rejects_mixed_empty_and_oversized(self) -> None:
        stay = {"location": "Prague", "check_in": FUTURE, "check_out": FUTURE_OUT}
        cases = {
            "mixed": lambda: search_hotels_tool("Prague", stays=[stay], currency="EUR"),
            "empty": lambda: search_hotels_tool(stays=[], currency="EUR"),
            "oversized": lambda: search_hotels_tool(stays=[stay] * 9, currency="EUR"),
            "unknown key": lambda: search_hotels_tool(stays=[{**stay, "beds": 3}], currency="EUR"),
            "missing dates": lambda: search_hotels_tool(
                stays=[{"location": "Prague"}], currency="EUR"
            ),
        }
        with patch("viajante.mcp_handlers.search_hotels") as search:
            for name, call in cases.items():
                with self.subTest(case=name):
                    with self.assertRaises(ValueError):
                        call()
        search.assert_not_called()

    def test_search_hotel_rooms_forwards_party_and_rejects_past_check_in(self) -> None:
        fake = _report(provider="skiplagged", rates=())
        with patch("viajante.mcp_handlers.search_hotel_rooms", return_value=fake) as search:
            search_hotel_rooms_tool(FUTURE, FUTURE_OUT, hotel_id=25584, adults=5, rooms=2)
        self.assertEqual(search.call_args.args[0], 25584)
        self.assertEqual(
            search.call_args.kwargs,
            {"hotel_name": None, "city": None, "adults": 5, "rooms": 2},
        )
        with patch("viajante.mcp_handlers.search_hotel_rooms") as search:
            with self.assertRaises(ValueError):
                search_hotel_rooms_tool("2020-01-01", "2020-01-04", hotel_id=25584)
        search.assert_not_called()

    def test_search_hotels_unnamed_currency_is_ok_only_for_skiplagged(self) -> None:
        fake = _report(provider="skiplagged", queries=[])
        with patch("viajante.mcp_handlers.search_hotels", return_value=fake) as search:
            search_hotels_tool("Prague", FUTURE, FUTURE_OUT, source="skiplagged")
        self.assertEqual(search.call_args.kwargs["currency"], "USD")

    def test_search_hotels_forwards_the_named_point_and_rejects_a_malformed_one(self) -> None:
        fake = _report(provider="google-hotels", queries=[])
        with patch("viajante.mcp_handlers.search_hotels", return_value=fake) as search:
            search_hotels_tool(
                "Prague", FUTURE, FUTURE_OUT, currency="EUR", near={"lat": 50.0875, "lng": 14.4213}
            )
        self.assertEqual(search.call_args.kwargs["near"], (50.0875, 14.4213))
        with patch("viajante.mcp_handlers.search_hotels") as search:
            for bad in ({"lat": 50.0}, {"lat": 1, "lng": 2, "z": 3}, [50.0, 14.0]):
                with self.subTest(near=bad):
                    with self.assertRaises(ValueError):
                        search_hotels_tool("Prague", FUTURE, FUTURE_OUT, currency="EUR", near=bad)
        search.assert_not_called()

    def test_search_hotels_requires_currency(self) -> None:
        with patch("viajante.mcp_handlers.search_hotels") as search:
            with self.assertRaises(ValueError) as ctx:
                search_hotels_tool("Prague", FUTURE, FUTURE_OUT)
        search.assert_not_called()
        self.assertIn("--currency", str(ctx.exception))
        self.assertIn("does not convert", str(ctx.exception).lower())

    def test_search_trip_returns_nested_reports_and_omits_invented_total(self) -> None:
        fake = _report(
            flights={"queries": []},
            hotels={"price_basis": "total_stay", "queries": []},
        )
        with patch("viajante.mcp_handlers.search_trip", return_value=fake) as search:
            payload = search_trip_tool(
                [f"SIN-MEL:{FUTURE}:{FUTURE_OUT}"],
                "Melbourne",
                trip="rt",
                adults=2,
                rooms=1,
            )
        search.assert_called_once()
        self.assertEqual(payload["schema_version"], 2)
        self.assertIn("flights", payload)
        self.assertIn("hotels", payload)
        self.assertEqual(payload["hotels"]["price_basis"], "total_stay")
        self.assertNotIn("trip_total", payload)
        kwargs = search.call_args.kwargs
        self.assertEqual(kwargs["hotel_source"], "google")
        self.assertEqual(kwargs["currency"], "SGD")
        self.assertEqual(kwargs["baggage_buffer"], 0)
        trip = search.call_args.args[0][0]
        self.assertEqual(type(trip).__name__, "RoundTrip")
        self.assertEqual(trip.adults, 2)
        hotel = search.call_args.args[1]
        self.assertEqual(hotel.adults, 2)
        self.assertEqual(hotel.rooms, 1)
        self.assertEqual(hotel.location, "Melbourne")

    def test_search_trip_unnamed_shop_filters_stay_unset(self) -> None:
        fake = _report(
            flights={"queries": []},
            hotels={"price_basis": "total_stay", "queries": []},
        )
        with patch("viajante.mcp_handlers.search_trip", return_value=fake) as search:
            search_trip_tool(
                [f"SIN-MEL:{FUTURE}:{FUTURE_OUT}"],
                "Melbourne",
                trip="rt",
            )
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
        self.assertIsNone(trip.price_cap)

    def test_search_trip_forwards_owned_shop_filters(self) -> None:
        fake = _report(
            flights={"queries": []},
            hotels={"price_basis": "total_stay", "queries": []},
        )
        with patch("viajante.mcp_handlers.search_trip", return_value=fake) as search:
            search_trip_tool(
                [f"SIN-MEL:{FUTURE}:{FUTURE_OUT}"],
                "Melbourne",
                trip="rt",
                bags=1,
                carry_on=1,
                via="LIS",
                exclude_via="DXB",
                no_overnight="IST",
                require_overnight="IST",
                exclude_airports="HND",
                include_airports="NRT,HND",
                airlines="IB",
                exclude_airlines="FR",
                price_cap=200,
                arrive_before="10:00",
                depart_after="18:00",
            )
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

    def test_search_trip_nearby_expands_before_search(self) -> None:
        fake = _report(
            flights={"queries": []},
            hotels={"price_basis": "total_stay", "queries": []},
        )
        with patch("viajante.mcp_handlers.search_trip", return_value=fake) as search:
            search_trip_tool(
                [f"BOS-LHR:{FUTURE}:{FUTURE_OUT}"],
                "London",
                trip="rt",
                nearby=True,
            )
        trips = search.call_args.args[0]
        dests = {trip.destination for trip in trips}
        self.assertGreater(len(trips), 1)
        self.assertEqual(trips[0].destination, "LHR")
        self.assertTrue({"LHR", "LGW", "STN"} <= dests)
        with patch("viajante.mcp_handlers.search_trip", return_value=fake) as search:
            search_trip_tool(
                [f"BOS-LHR:{FUTURE}:{FUTURE_OUT}"],
                "London",
                trip="rt",
            )
        kept = search.call_args.args[0]
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].destination, "LHR")
        self.assertIsNone(kept[0].nearby_label)

    def test_search_trip_past_check_in_fails_before_search(self) -> None:
        with patch("viajante.mcp_handlers.search_trip") as search:
            with self.assertRaises(ValueError):
                search_trip_tool(
                    [f"SIN-MEL:{FUTURE}:{FUTURE_OUT}"],
                    "Melbourne",
                    check_in=PAST,
                    check_out=FUTURE_OUT,
                )
        search.assert_not_called()

    def test_google_hotels_reject_min_rating_above_five(self) -> None:
        with patch("viajante.mcp_handlers.search_hotels") as search:
            with self.assertRaises(ValueError):
                search_hotels_tool("Prague", FUTURE, FUTURE_OUT, min_rating=8.5, source="google")
        search.assert_not_called()

    def test_search_hidden_city_returns_report(self) -> None:
        fake = _report(source="skiplagged", offers=[], currency="USD")
        with patch("viajante.mcp_handlers.search_hidden_city", return_value=fake) as search:
            payload = search_hidden_city_tool("JFK-LHR", FUTURE)
        search.assert_called_once()
        self.assertEqual(payload["source"], "skiplagged")
        self.assertNotIn("success", payload)

    def test_compare_awards_is_local_math(self) -> None:
        payload = compare_awards_tool(
            {
                "origin": "JFK",
                "destination": "LHR",
                "departure_date": FUTURE,
                "program": "aeroplan",
                "points": 70000,
                "evidence": "user_supplied",
            },
            cash_price=1200,
            currency="USD",
            balances=[{"program": "MR", "balance": 90000}],
        )
        self.assertIn("cpp_cents", payload)
        self.assertEqual(payload["award"]["evidence"], "user_supplied")
        self.assertTrue(payload["transfer_paths"][0]["covers"])

    def test_compare_awards_infers_origin_currency(self) -> None:
        payload = compare_awards_tool(
            {
                "origin": "JFK",
                "destination": "LHR",
                "departure_date": FUTURE,
                "program": "aeroplan",
                "points": 70000,
                "evidence": "user_supplied",
            },
            cash_price=1200,
        )
        self.assertEqual(payload["currency"], "USD")
        self.assertIn("cpp_cents", payload)

    def test_lookup_transfers_does_not_invent_partners(self) -> None:
        payload = lookup_transfers_tool("not-a-program", 50000)
        self.assertEqual(payload["transfer_paths"], [])

    def test_validate_itinerary_is_local_strict_v2_math(self) -> None:
        payload = validate_itinerary_tool([], {}, currency="USD")
        self.assertEqual(payload["schema_version"], 2)
        self.assertIsNone(payload["feasible"])
        with self.assertRaisesRegex(ValueError, "unsupported itinerary constraints"):
            validate_itinerary_tool([], {"optimal": True}, currency="USD")

    def test_overlapping_search_is_rejected(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def fake(*_args: Any, **_kwargs: Any) -> MagicMock:
            started.set()
            self.assertTrue(release.wait(2))
            return _report(queries=[])

        with patch("viajante.mcp_handlers.search_flights", fake):
            worker = threading.Thread(target=lambda: search_flights_tool([f"JFK-LHR:{FUTURE}"]))
            worker.start()
            self.assertTrue(started.wait(2))
            with self.assertRaises(ValueError) as ctx:
                search_flights_tool([f"JFK-LHR:{FUTURE_OUT}"])
            self.assertIn("already running", str(ctx.exception))
            rows = lookup_airports_tool("NRT", limit=1)
            self.assertGreaterEqual(len(rows), 1)
            validation = validate_itinerary_tool([], {}, currency="USD")
            self.assertEqual(validation["schema_version"], 2)
            release.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())


class _FakeFastMCP:
    def __init__(self, name: str, **kwargs: object) -> None:
        self.name = name
        self.instructions = kwargs.get("instructions")
        self.tools: list[str] = []
        self.tool_functions: list[Any] = []
        self.tool_kwargs: dict[str, dict[str, object]] = {}
        self.resources: dict[str, Any] = {}

    def tool(self, *_args: object, **kwargs: object):
        def deco(fn: Any) -> Any:
            self.tools.append(fn.__name__)
            self.tool_functions.append(fn)
            self.tool_kwargs[fn.__name__] = kwargs
            return fn

        return deco

    def resource(self, uri: str, **_kwargs: object):
        def deco(fn: Any) -> Any:
            self.resources[uri] = fn
            return fn

        return deco


def _sdk_module_names() -> tuple[str, ...]:
    return ("mcp", "mcp.server", "mcp.server.mcpserver", "mcp.server.caching", "mcp.types")


class McpServerImportTests(unittest.TestCase):
    def test_help_does_not_import_fastmcp(self) -> None:
        from viajante.mcp_server import main

        for name in _sdk_module_names():
            self.assertNotIn(name, sys.modules)
        buffer = io.StringIO()
        with patch("sys.stdout", buffer):
            main(["--help"])
        help_text = buffer.getvalue()
        for name in _sdk_module_names():
            self.assertNotIn(name, sys.modules)
        self.assertIn("viajante-mcp", help_text)
        self.assertIn("uvx", help_text)
        self.assertIn("search_flights", help_text)
        self.assertIn("search_flex", help_text)
        self.assertIn("search_trip", help_text)
        self.assertIn("search_hidden_city", help_text)
        self.assertIn("validate_itinerary", help_text)
        self.assertIn("recheck_offer", help_text)
        self.assertIn("stdio", help_text)

    def test_build_server_registers_tools_without_sdk(self) -> None:
        for name in _sdk_module_names():
            self.assertNotIn(name, sys.modules)
        fake_mcp = types.ModuleType("mcp")
        fake_server = types.ModuleType("mcp.server")
        fake_fastmcp = types.ModuleType("mcp.server.mcpserver")
        fake_fastmcp.MCPServer = _FakeFastMCP
        fake_types = types.ModuleType("mcp.types")

        def tool_result(*, content, structured_content):
            self.assertEqual(len(content), 1)
            self.assertEqual(content[0].type, "text")
            self.assertEqual(json.loads(content[0].text), structured_content)
            return structured_content

        fake_types.ToolAnnotations = lambda **kw: kw
        fake_types.TextContent = types.SimpleNamespace
        fake_types.CallToolResult = tool_result
        fake_caching = types.ModuleType("mcp.server.caching")
        fake_caching.CacheHint = lambda **kw: kw
        fake_mcp.server = fake_server
        fake_mcp.types = fake_types
        fake_server.mcpserver = fake_fastmcp
        fake_server.caching = fake_caching
        sys.modules["mcp"] = fake_mcp
        sys.modules["mcp.server"] = fake_server
        sys.modules["mcp.server.mcpserver"] = fake_fastmcp
        sys.modules["mcp.server.caching"] = fake_caching
        sys.modules["mcp.types"] = fake_types

        def _drop_fakes() -> None:
            for name in _sdk_module_names():
                sys.modules.pop(name, None)

        self.addCleanup(_drop_fakes)

        from viajante import mcp_server
        from viajante.mcp_server import build_server

        server = build_server()
        self.assertIsInstance(server, _FakeFastMCP)
        self.assertEqual(server.name, "viajante")
        self.assertIsInstance(server.instructions, str)
        assert isinstance(server.instructions, str)
        self.assertIn("Calendar → search_dates", server.instructions)
        self.assertIn('get_guide(topic="choose")', server.instructions)
        self.assertIn("viajante://guide", server.instructions)
        self.assertIn("viajante://guide", server.resources)
        self.assertIn(
            "search_dates uses bounded per-day public-page GETs",
            server.resources["viajante://guide"](),
        )
        self.assertEqual(
            server.tools,
            [
                "get_runtime_info",
                "search_flights",
                "get_hotel_details",
                "search_dates",
                "search_flex",
                "search_explore",
                "search_deals",
                "search_hotels",
                "search_hotel_rooms",
                "search_trip",
                "search_split_tickets",
                "lookup_airports",
                "search_hidden_city",
                "compare_awards",
                "lookup_transfers",
                "combine_flights",
                "validate_itinerary",
                "recheck_offer",
                "plan_stay_blocks",
                "split_stay_costs",
                "verify_answer",
                "price_history",
                "watch_price",
                "get_travel_memory",
                "manage_profile",
                "get_guide",
            ],
        )
        tools = dict(zip(server.tools, server.tool_functions, strict=True))
        self.assertIn("fetch", inspect.signature(tools["search_flights"]).parameters)
        self.assertNotIn("fetch", inspect.signature(tools["search_dates"]).parameters)
        self.assertIn("max_distance_km", inspect.signature(tools["search_hotels"]).parameters)
        self.assertEqual(tools["get_runtime_info"]()["hotel_schema_version"], 2)
        self.assertIn("viajante://guide", tools["get_guide"]()["guide"])

        # Exercise the registered adapters: every argument must reach the correct
        # worker unchanged, with no incidental local variables or shape changes.
        import asyncio

        searches = {
            "search_flights",
            "search_dates",
            "search_flex",
            "search_explore",
            "search_deals",
            "search_hotels",
            "search_hotel_rooms",
            "search_trip",
            "search_split_tickets",
            "search_hidden_city",
            "recheck_offer",
            "watch_price",
        }

        async def check_forwarding() -> None:
            for name, function in tools.items():
                if name in {"get_runtime_info", "get_guide"}:
                    continue
                signature = inspect.signature(function)
                named = {param: object() for param in signature.parameters}
                if name in {"get_hotel_details", "watch_price"}:
                    response = {"owned": True}
                    with patch(
                        "viajante.mcp_server.run_mcp_tool",
                        new_callable=AsyncMock,
                        return_value=response,
                    ) as search:
                        self.assertEqual(await function(**named), response)
                        self.assertEqual(search.await_args.kwargs, named)
                    required = {
                        key: named[key]
                        for key, param in signature.parameters.items()
                        if param.default is inspect.Parameter.empty
                    }
                    bound = signature.bind(**required)
                    bound.apply_defaults()
                    with patch(
                        "viajante.mcp_server.run_lookup_tool",
                        new_callable=AsyncMock,
                        return_value=response,
                    ) as look:
                        self.assertEqual(await function(**required), response)
                        self.assertEqual(look.await_args.kwargs, bound.arguments)
                    continue
                runner = "run_mcp_tool" if name in searches else "run_lookup_tool"
                response = [{"iata": "JFK"}] if name == "lookup_airports" else {"owned": True}
                with (
                    self.subTest(tool=name),
                    patch(
                        f"viajante.mcp_server.{runner}",
                        new_callable=AsyncMock,
                        return_value=response,
                    ) as dispatch,
                ):
                    result = await function(**named)
                    self.assertEqual(result, response)
                    self.assertEqual(dispatch.await_args.kwargs, named)
                    self.assertEqual(len(dispatch.await_args.args), 1)
                    self.assertIs(dispatch.await_args.args[0], getattr(mcp_server, name + "_tool"))
                    inspect.signature(dispatch.await_args.args[0]).bind(**named)
                    dispatch.reset_mock()
                    required = {
                        key: named[key]
                        for key, param in signature.parameters.items()
                        if param.default is inspect.Parameter.empty
                    }
                    bound = signature.bind(**required)
                    bound.apply_defaults()
                    self.assertEqual(await function(**required), response)
                    self.assertEqual(dispatch.await_args.kwargs, bound.arguments)

        asyncio.run(check_forwarding())

        from viajante import evidence, mcp_handlers

        payload = {
            "currency": "EUR",
            "queries": [
                {
                    "query": {
                        "location": "Prague",
                        "check_in": "2099-07-01",
                        "check_out": "2099-07-04",
                        "adults": 2,
                        "rooms": 1,
                    },
                    "offers": [{"title": "Czech Inn", "total_price": 150}],
                }
            ],
        }
        evidence.clear()
        owned = mcp_handlers._owned(payload)
        selection_id = owned["queries"][0]["offers"][0]["selection_id"]

        async def read_while_a_search_holds_the_worker() -> None:
            self.assertTrue(mcp_server._SEARCH_BUSY.acquire(blocking=False))
            try:
                result = await tools["get_hotel_details"](selection_id=selection_id)
            finally:
                mcp_server._SEARCH_BUSY.release()
                evidence.clear()
            self.assertEqual((result["status"], result["completeness"]), ("ok", "complete"))

        asyncio.run(read_while_a_search_holds_the_worker())


class McpWorkerTests(unittest.TestCase):
    def test_tool_body_runs_off_the_asyncio_loop(self) -> None:
        import asyncio
        import threading

        from viajante.mcp_server import run_mcp_tool

        def body() -> tuple[bool, str]:
            try:
                asyncio.get_running_loop()
                loop_running = True
            except RuntimeError:
                loop_running = False
            return loop_running, threading.current_thread().name

        async def main() -> tuple[bool, str]:
            return await run_mcp_tool(body)

        loop_running, name = asyncio.run(main())
        self.assertFalse(loop_running)
        self.assertTrue(name.startswith("viajante-mcp"))

    def test_second_search_fails_before_queueing(self) -> None:
        import asyncio

        from viajante.mcp_server import run_lookup_tool, run_mcp_tool

        started = threading.Event()
        release = threading.Event()

        def body() -> str:
            started.set()
            self.assertTrue(release.wait(2))
            return "ok"

        async def main() -> None:
            first = asyncio.create_task(run_mcp_tool(body))
            for _ in range(50):
                if started.is_set():
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(started.is_set())
            with self.assertRaises(ValueError) as ctx:
                await run_mcp_tool(body)
            self.assertIn("already running", str(ctx.exception))
            rows = await run_lookup_tool(lookup_airports_tool, "NRT", limit=1)
            self.assertGreaterEqual(len(rows), 1)
            self.assertEqual(rows[0]["iata"], "NRT")
            release.set()
            self.assertEqual(await first, "ok")

        asyncio.run(main())


class ReadmeContractTests(unittest.TestCase):
    def test_mcp_examples_use_real_tool_arguments(self) -> None:
        text = Path("docs/usage.md").read_text(encoding="utf-8")
        self.assertIn("start=", text)
        self.assertIn("around=", text)
        self.assertIn("location=", text)
        self.assertNotIn("from_date", text)
        self.assertNotIn("hotel_location", text)
        self.assertNotIn("start_date", text)

    def test_project_mcp_json_points_at_viajante_mcp(self) -> None:
        data = json.loads(Path(".cursor/mcp.json").read_text(encoding="utf-8"))
        server = data["mcpServers"]["viajante"]
        self.assertEqual(server["command"], "uv")
        self.assertIn("viajante-mcp", server["args"])
        self.assertIn("mcp", server["args"])

    def test_skill_does_not_bake_calendar_dates(self) -> None:
        skill = Path(".cursor/skills/viajante/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("[mcp.md](mcp.md)", skill)
        self.assertNotRegex(skill, r"20\d{2}-\d{2}-\d{2}")
        mcp = Path(".cursor/skills/viajante/mcp.md").read_text(encoding="utf-8")
        self.assertIn("viajante-mcp", mcp)


if __name__ == "__main__":
    unittest.main()
