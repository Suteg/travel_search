from __future__ import annotations

import _isolate  # noqa: F401
import io
import json
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

from viajante.airports import airport_geo
from viajante.cli import main
from viajante.cli_report import _print_explore_report
from viajante.envelope import stamp_search
from viajante.explore import MAX_EXPLORE_TOP, month_window, search_explore
from viajante.flight_filters import parse_depart_window, parse_named_clock
from viajante.flight_offers import _normalize_offer
from viajante.google_capabilities import GoogleFlightsUnsupported
from viajante.google_flights import (
    GoogleFlightsBlocked,
    NoFlightsFound,
    RawFlightCard,
    google_flights_url,
)
from viajante.google_flights_public import (
    GoogleFlightsMarkupError,
    PublicGoogleFlightsHttpSource,
)
from viajante.google_flights_rpc import (
    CompactExplorePlace,
    CompactParseMiss,
    explore_request_constraints,
    explore_request_echo,
    parse_explore_catalog,
)
from viajante.models import (
    ExploreDestination,
    ExploreReport,
    FlightQuery,
    RawJourneyLeg,
    RawLayover,
    RawSegment,
    SearchErrorCode,
)
from viajante.tfs import encode_explore_tfs


class _FrozenDate(date):
    @classmethod
    def today(cls) -> date:
        return date(2026, 8, 20)


_patchers: list[object] = []


def setUpModule() -> None:
    p1 = patch("viajante.explore.date", _FrozenDate)
    p2 = patch("viajante.cli.date", _FrozenDate)
    p1.start()
    p2.start()
    _patchers.extend([p1, p2])


def tearDownModule() -> None:
    while _patchers:
        _patchers.pop().stop()  # type: ignore[attr-defined]


def _explore_row(iata: str, city: str, country: str) -> list[object]:
    row: list[object] = [None] * 29
    row[0] = "/m/x"
    row[1] = [0.0, 0.0]
    row[2] = city
    row[4] = country
    row[15] = iata
    return row


def _explore_body(*places: tuple[str, str, str]) -> str:
    dests = [_explore_row(*place) for place in places]
    data: list[object] = [None, None, None, [dests, None, None, []], None, None, None, None, None]
    wrb = [["wrb.fr", None, json.dumps(data, separators=(",", ":"))]]
    raw = json.dumps(wrb, separators=(",", ":"))
    return f")]}}'\n\n{len(raw)}\n{raw}"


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
    price: str = "€28",
    origin: str = "JFK",
    dest: str = "OPO",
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


class FakeExploreSource:
    def __init__(
        self,
        places: tuple[CompactExplorePlace, ...] | Exception,
        prices: dict[str, tuple[RawFlightCard, ...]] | None = None,
    ) -> None:
        self.places = places
        self.prices = prices or {}
        self.closed = False
        self.fetched_queries: list[FlightQuery] = []
        self.explore_origins: list[str] = []
        self.explore_occupancy: list[tuple[int, int, int, int]] = []
        self.config = SimpleNamespace(html_lang="en", currency="EUR")

    def fetch_explore(
        self,
        origin,
        departure_date,
        *,
        adults=1,
        cabin="economy",
        children=0,
        infants_in_seat=0,
        infants_on_lap=0,
    ):
        self.explore_origins.append(origin)
        self.explore_occupancy.append((adults, children, infants_in_seat, infants_on_lap))
        if isinstance(self.places, Exception):
            raise self.places
        return self.places

    def fetch(self, query: FlightQuery):
        self.fetched_queries.append(query)
        return self.prices.get(query.destination, ())

    def close(self) -> None:
        self.closed = True


class ExploreSearchTests(unittest.TestCase):
    def test_prices_the_shortlist(self) -> None:
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
            ),
            prices={
                "OPO": (
                    RawFlightCard(
                        airline="Ryanair",
                        departure="07:00",
                        arrival="07:50",
                        duration="1 hr",
                        stops="Nonstop",
                        price="€28",
                    ),
                ),
                "LIS": (
                    RawFlightCard(
                        airline="Iberia",
                        departure="09:00",
                        arrival="09:50",
                        duration="1 hr",
                        stops="Nonstop",
                        price="€61",
                    ),
                ),
            },
        )
        report = search_explore("NRT", date(2026, 9, 1), days=7, top=2, source=source)
        self.assertEqual(report.origin, "NRT")
        self.assertEqual(report.destinations[0].iata, "OPO")
        self.assertEqual(report.destinations[0].price, 28.0)
        self.assertEqual(report.destinations[1].iata, "LIS")
        self.assertEqual(report.destinations[1].price, 61.0)
        self.assertTrue(source.closed)

    def test_named_price_cap_drops_dests_without_an_owned_under_cap_fare(self) -> None:
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
            ),
            prices={
                "OPO": (
                    RawFlightCard(
                        airline="Ryanair",
                        departure="07:00",
                        arrival="07:50",
                        duration="1 hr",
                        stops="Nonstop",
                        price="€28",
                    ),
                ),
                "LIS": (
                    RawFlightCard(
                        airline="Iberia",
                        departure="09:00",
                        arrival="09:50",
                        duration="1 hr",
                        stops="Nonstop",
                        price="€250",
                    ),
                ),
            },
        )
        report = search_explore(
            "NRT", date(2026, 9, 1), days=7, top=3, price_cap=200, source=source
        )
        self.assertEqual([row.iata for row in report.destinations], ["OPO"])
        self.assertEqual(report.destinations[0].price, 28.0)
        unnamed = search_explore("NRT", date(2026, 9, 1), days=7, top=3, source=source)
        self.assertEqual([row.iata for row in unnamed.destinations], ["OPO", "LIS", "FCO"])
        self.assertIsNone(unnamed.destinations[2].price)

    def test_named_bags_via_airlines_drop_dests_whose_surviving_fare_contradicts(self) -> None:
        silent = _card(
            airline_codes=("IB",),
            stops="1 stop",
            layover_city="LIS",
            price="€40",
        )
        too_few = _card(
            checked_bags=0,
            carry_on=1,
            airline_codes=("IB",),
            stops="1 stop",
            layover_city="LIS",
            price="€28",
        )
        enough = _card(
            checked_bags=1,
            carry_on=1,
            airline_codes=("IB",),
            stops="1 stop",
            layover_city="LIS",
            price="€55",
        )
        via_lis = _card(
            airline_codes=("IB",),
            stops="1 stop",
            layover_city="LIS",
            price="€80",
        )
        via_dxb = _card(
            airline_codes=("IB",),
            stops="1 stop",
            layover_city="DXB",
            price="€60",
        )
        ryanair = _card(
            airline="Ryanair",
            airline_codes=("FR",),
            stops="1 stop",
            layover_city="LIS",
            price="€35",
        )
        over_cap = _card(
            airline_codes=("IB",),
            stops="1 stop",
            layover_city="LIS",
            price="€250",
        )
        extra = _card(
            checked_bags=1,
            airline_codes=("IB",),
            stops="1 stop",
            layover_city="LIS",
            price="€70",
        )
        filters = dict(bags=1, carry_on=1, via=("LIS",), airlines=("IB",), price_cap=200)
        self.assertIsNotNone(_normalize_offer(silent, 1, baggage_buffer=0, **filters))
        self.assertIsNone(_normalize_offer(too_few, 1, baggage_buffer=0, **filters))
        self.assertIsNotNone(_normalize_offer(enough, 1, baggage_buffer=0, **filters))
        self.assertIsNotNone(_normalize_offer(via_lis, 1, baggage_buffer=0, **filters))
        self.assertIsNone(_normalize_offer(via_dxb, 1, baggage_buffer=0, **filters))
        self.assertIsNone(_normalize_offer(ryanair, 1, baggage_buffer=0, **filters))
        self.assertIsNone(_normalize_offer(over_cap, 1, baggage_buffer=0, **filters))
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
                CompactExplorePlace("BCN", "Barcelona", "Spain"),
            ),
            prices={
                "OPO": (silent, too_few, enough),
                "LIS": (via_lis, via_dxb, ryanair, over_cap),
                "FCO": (too_few, via_dxb, ryanair, over_cap),
                "BCN": (extra,),
            },
        )
        report = search_explore("NRT", date(2026, 9, 1), days=7, top=3, source=source, **filters)
        self.assertEqual([row.iata for row in report.destinations], ["OPO", "LIS"])
        self.assertEqual(report.destinations[0].price, 40.0)
        self.assertEqual(report.destinations[1].price, 80.0)
        self.assertEqual(
            [query.destination for query in source.fetched_queries], ["OPO", "LIS", "FCO"]
        )
        self.assertEqual(source.fetched_queries[0].bags, 1)
        self.assertEqual(source.fetched_queries[0].carry_on, 1)
        self.assertEqual(source.fetched_queries[0].airlines, ("IB",))
        self.assertEqual(source.fetched_queries[0].price_cap, 200)
        unnamed = search_explore("NRT", date(2026, 9, 1), days=7, top=3, source=source)
        by_iata = {row.iata: row.price for row in unnamed.destinations}
        self.assertEqual(set(by_iata), {"OPO", "LIS", "FCO"})
        self.assertEqual(by_iata["OPO"], 28.0)
        self.assertEqual(by_iata["LIS"], 35.0)
        self.assertEqual(by_iata["FCO"], 28.0)
        self.assertNotIn("BCN", by_iata)
        self.assertIsNone(source.fetched_queries[-1].bags)

    def test_exclude_via_and_exclude_airlines_match_normalize(self) -> None:
        keep = _card(stops="1 stop", layover_city="OPO", airline_codes=("IB",), price="€100")
        drop_via = _card(stops="1 stop", layover_city="LIS", airline_codes=("IB",), price="€80")
        drop_airline = _card(
            airline="Ryanair",
            airline_codes=("FR",),
            stops="1 stop",
            layover_city="OPO",
            price="€70",
        )
        filters = dict(exclude_via=("LIS",), exclude_airlines=("FR",))
        self.assertIsNotNone(_normalize_offer(keep, 1, baggage_buffer=0, **filters))
        self.assertIsNone(_normalize_offer(drop_via, 1, baggage_buffer=0, **filters))
        self.assertIsNone(_normalize_offer(drop_airline, 1, baggage_buffer=0, **filters))
        source = FakeExploreSource(
            (
                CompactExplorePlace("BCN", "Barcelona", "Spain"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
            ),
            prices={
                "BCN": (keep, drop_via, drop_airline),
                "FCO": (drop_via, drop_airline),
            },
        )
        report = search_explore("NRT", date(2026, 9, 1), days=7, top=2, source=source, **filters)
        self.assertEqual([row.iata for row in report.destinations], ["BCN"])
        self.assertEqual(report.destinations[0].price, 100.0)
        unnamed = search_explore("NRT", date(2026, 9, 1), days=7, top=2, source=source)
        by_iata = {row.iata: row.price for row in unnamed.destinations}
        self.assertEqual(set(by_iata), {"BCN", "FCO"})
        self.assertEqual(by_iata["FCO"], 70.0)
        self.assertEqual(by_iata["BCN"], 70.0)

    def test_named_depart_window_drops_dests_without_an_in_window_fare(self) -> None:
        morning = _card(departure="08:00", price="€90")
        evening = _card(departure="21:00", price="€28")
        silent = _card(departure=None, price="€40")
        window = parse_depart_window("7-12")
        self.assertIsNotNone(_normalize_offer(morning, 1, baggage_buffer=0, depart_window=window))
        self.assertIsNone(_normalize_offer(evening, 1, baggage_buffer=0, depart_window=window))
        self.assertIsNone(_normalize_offer(silent, 1, baggage_buffer=0, depart_window=window))
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
            ),
            prices={
                "OPO": (morning, evening),
                "LIS": (evening, silent),
                "FCO": (silent,),
            },
        )
        report = search_explore(
            "NRT", date(2026, 9, 1), days=7, top=3, source=source, depart_window=window
        )
        self.assertEqual([row.iata for row in report.destinations], ["OPO"])
        self.assertEqual(report.destinations[0].price, 90.0)
        unnamed = search_explore("NRT", date(2026, 9, 1), days=7, top=3, source=source)
        by_iata = {row.iata: row.price for row in unnamed.destinations}
        self.assertEqual(set(by_iata), {"OPO", "LIS", "FCO"})
        self.assertEqual(by_iata["OPO"], 28.0)
        self.assertEqual(by_iata["LIS"], 28.0)
        self.assertEqual(by_iata["FCO"], 40.0)

    def test_named_arrive_before_drops_dests_without_an_on_time_fare(self) -> None:
        early = _card(arrival="09:00", price="€90")
        late = _card(arrival="23:00", price="€28")
        silent = _card(arrival=None, price="€40")
        bound = parse_named_clock("10:00", role="arrive-before")
        self.assertIsNotNone(_normalize_offer(early, 1, baggage_buffer=0, arrive_before=bound))
        self.assertIsNone(_normalize_offer(late, 1, baggage_buffer=0, arrive_before=bound))
        self.assertIsNone(_normalize_offer(silent, 1, baggage_buffer=0, arrive_before=bound))
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
            ),
            prices={
                "OPO": (early, late),
                "LIS": (late, silent),
                "FCO": (silent,),
            },
        )
        report = search_explore(
            "NRT", date(2026, 9, 1), days=7, top=3, source=source, arrive_before=bound
        )
        self.assertEqual([row.iata for row in report.destinations], ["OPO"])
        self.assertEqual(report.destinations[0].price, 90.0)
        unnamed = search_explore("NRT", date(2026, 9, 1), days=7, top=3, source=source)
        by_iata = {row.iata: row.price for row in unnamed.destinations}
        self.assertEqual(set(by_iata), {"OPO", "LIS", "FCO"})
        self.assertEqual(by_iata["OPO"], 28.0)
        self.assertEqual(by_iata["LIS"], 28.0)
        self.assertEqual(by_iata["FCO"], 40.0)

    def test_named_depart_after_drops_dests_without_a_late_enough_fare(self) -> None:
        late = _card(departure="19:00", price="€90")
        early = _card(departure="08:00", price="€28")
        silent = _card(departure=None, price="€40")
        bound = parse_named_clock("18:00", role="depart-after")
        self.assertIsNotNone(_normalize_offer(late, 1, baggage_buffer=0, depart_after=bound))
        self.assertIsNone(_normalize_offer(early, 1, baggage_buffer=0, depart_after=bound))
        self.assertIsNone(_normalize_offer(silent, 1, baggage_buffer=0, depart_after=bound))
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
            ),
            prices={
                "OPO": (late, early),
                "LIS": (early, silent),
                "FCO": (silent,),
            },
        )
        report = search_explore(
            "NRT", date(2026, 9, 1), days=7, top=3, source=source, depart_after=bound
        )
        self.assertEqual([row.iata for row in report.destinations], ["OPO"])
        self.assertEqual(report.destinations[0].price, 90.0)
        unnamed = search_explore("NRT", date(2026, 9, 1), days=7, top=3, source=source)
        by_iata = {row.iata: row.price for row in unnamed.destinations}
        self.assertEqual(set(by_iata), {"OPO", "LIS", "FCO"})
        self.assertEqual(by_iata["OPO"], 28.0)
        self.assertEqual(by_iata["LIS"], 28.0)
        self.assertEqual(by_iata["FCO"], 40.0)

    def test_named_layover_and_duration_drop_dests_without_an_eligible_shop(self) -> None:
        nonstop = _card(stops="Nonstop", duration="1 hr 20 min", price="€90")
        short_hop = _card(
            stops="1 stop",
            layover_city="LIS",
            layover_hours=2.0,
            duration="4 hr",
            price="€70",
        )
        overnight = _card(
            stops="1 stop",
            layover_city="LIS",
            layover_hours=18.0,
            duration="20 hr",
            price="€28",
        )
        silent = _card(stops="1 stop", layover_hours=None, duration="4 hr", price="€40")
        long_elapsed = _card(stops="Nonstop", duration="12 hr", price="€35")
        filters = dict(max_layover_hours=3.0, min_layover_hours=1.0, max_duration_hours=5.0)
        self.assertIsNotNone(_normalize_offer(nonstop, 1, baggage_buffer=0, **filters))
        self.assertIsNotNone(_normalize_offer(short_hop, 1, baggage_buffer=0, **filters))
        self.assertIsNone(_normalize_offer(overnight, 1, baggage_buffer=0, **filters))
        self.assertIsNone(_normalize_offer(silent, 1, baggage_buffer=0, **filters))
        self.assertIsNone(_normalize_offer(long_elapsed, 1, baggage_buffer=0, **filters))
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
            ),
            prices={
                "OPO": (nonstop, overnight),
                "LIS": (overnight, silent),
                "FCO": (overnight, long_elapsed),
            },
        )
        report = search_explore("NRT", date(2026, 9, 1), days=7, top=3, source=source, **filters)
        self.assertEqual([row.iata for row in report.destinations], ["OPO"])
        self.assertEqual(report.destinations[0].price, 90.0)
        unnamed = search_explore("NRT", date(2026, 9, 1), days=7, top=3, source=source)
        by_iata = {row.iata: row.price for row in unnamed.destinations}
        self.assertEqual(set(by_iata), {"OPO", "LIS", "FCO"})
        self.assertEqual(by_iata["OPO"], 28.0)
        self.assertEqual(by_iata["LIS"], 28.0)
        self.assertEqual(by_iata["FCO"], 28.0)

    def test_named_no_overnight_drops_dests_whose_cheapest_shop_is_overnight(self) -> None:
        daytime = _overnight_card(
            city="IST",
            inbound_arr="12:00",
            outbound_dep="14:00",
            hours=2.0,
            price="€90",
            dest="OPO",
        )
        overnight = _overnight_card(
            city="IST",
            inbound_arr="22:00",
            outbound_dep="08:00",
            hours=10.0,
            price="€28",
            dest="LIS",
        )
        unknown = _card(stops="1 stop", layover_city="IST", layover_hours=18.0, price="€40")
        nonstop = _card(stops="Nonstop", price="€70")
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
            ),
            prices={
                "OPO": (daytime, overnight),
                "LIS": (overnight,),
                "FCO": (unknown, nonstop),
            },
        )
        report = search_explore(
            "NRT", date(2026, 9, 1), days=7, top=3, source=source, no_overnight=("IST",)
        )
        self.assertEqual([row.iata for row in report.destinations], ["FCO", "OPO"])
        self.assertEqual(report.destinations[0].price, 70.0)
        self.assertEqual(report.destinations[1].price, 90.0)
        unnamed = search_explore("NRT", date(2026, 9, 1), days=7, top=3, source=source)
        by_iata = {row.iata: row.price for row in unnamed.destinations}
        self.assertEqual(set(by_iata), {"OPO", "LIS", "FCO"})
        self.assertEqual(by_iata["OPO"], 28.0)
        self.assertEqual(by_iata["LIS"], 28.0)
        self.assertEqual(by_iata["FCO"], 40.0)

    def test_named_require_overnight_keeps_only_owned_overnight_dests(self) -> None:
        overnight = _overnight_card(
            city="IST",
            inbound_arr="22:00",
            outbound_dep="08:00",
            hours=10.0,
            price="€80",
            dest="OPO",
        )
        daytime = _overnight_card(
            city="IST",
            inbound_arr="12:00",
            outbound_dep="14:00",
            hours=2.0,
            price="€28",
            dest="LIS",
        )
        unknown = _card(stops="1 stop", layover_city="IST", layover_hours=18.0, price="€40")
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
            ),
            prices={"OPO": (overnight,), "LIS": (daytime,), "FCO": (unknown,)},
        )
        report = search_explore(
            "NRT", date(2026, 9, 1), days=7, top=3, source=source, require_overnight=("IST",)
        )
        self.assertEqual([row.iata for row in report.destinations], ["OPO"])
        self.assertEqual(report.destinations[0].price, 80.0)

    def test_named_overnight_contradiction_does_not_pick_one(self) -> None:
        overnight = _overnight_card(
            city="IST",
            inbound_arr="22:00",
            outbound_dep="08:00",
            hours=10.0,
            price="€28",
            dest="OPO",
        )
        daytime = _overnight_card(
            city="IST",
            inbound_arr="12:00",
            outbound_dep="14:00",
            hours=2.0,
            price="€90",
            dest="LIS",
        )
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
            ),
            prices={"OPO": (overnight,), "LIS": (daytime,)},
        )
        report = search_explore(
            "NRT",
            date(2026, 9, 1),
            days=7,
            top=2,
            source=source,
            no_overnight=("IST",),
            require_overnight=("IST",),
        )
        self.assertEqual(report.destinations, ())

    def test_explore_catalog_places_stay_unfiltered_for_named_overnight(self) -> None:
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
            ),
            prices={},
        )
        report = search_explore(
            "NRT", date(2026, 9, 1), days=7, top=2, source=source, no_overnight=("any",)
        )
        self.assertEqual([row.iata for row in report.destinations], [])

    def test_named_alliance_rides_dest_shop_catalog_places_stay(self) -> None:
        iberia = _card(airline="Iberia", airline_codes=("IB",), price="€61")
        ryanair = _card(airline="Ryanair", airline_codes=("FR",), price="€28")
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
            ),
            prices={"OPO": (ryanair,), "LIS": (iberia, ryanair), "FCO": (iberia,)},
        )
        report = search_explore(
            "NRT",
            date(2026, 9, 1),
            days=7,
            top=3,
            source=source,
            alliances=("star",),
            exclude_alliances=("oneworld",),
        )
        self.assertEqual(source.explore_origins, ["NRT"])
        self.assertEqual(
            [query.destination for query in source.fetched_queries], ["OPO", "LIS", "FCO"]
        )
        shop = source.fetched_queries[0]
        self.assertEqual(shop.alliances, ("star",))
        self.assertEqual(shop.exclude_alliances, ("oneworld",))
        by_iata = {row.iata: row.price for row in report.destinations}
        self.assertEqual(set(by_iata), {"OPO", "LIS", "FCO"})
        self.assertEqual(by_iata["OPO"], 28.0)
        self.assertEqual(by_iata["LIS"], 28.0)
        self.assertEqual(by_iata["FCO"], 61.0)
        unnamed = search_explore("NRT", date(2026, 9, 1), days=7, top=3, source=source)
        self.assertEqual({row.iata for row in unnamed.destinations}, {"OPO", "LIS", "FCO"})
        self.assertIsNone(source.fetched_queries[-1].alliances)
        self.assertIsNone(source.fetched_queries[-1].exclude_alliances)

    def test_named_occupancy_rides_dest_shop_unnamed_stays_default(self) -> None:
        iberia = _card(airline="Iberia", airline_codes=("IB",), price="€61")
        ryanair = _card(airline="Ryanair", airline_codes=("FR",), price="€28")
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
            ),
            prices={"OPO": (ryanair,), "LIS": (iberia,)},
        )
        report = search_explore(
            "NRT",
            date(2026, 9, 1),
            days=7,
            top=2,
            source=source,
            adults=2,
            children=1,
            infants_in_seat=1,
            infants_on_lap=1,
        )
        self.assertEqual(source.explore_origins, ["NRT"])
        self.assertEqual(source.explore_occupancy, [(2, 1, 1, 1)])
        shop = source.fetched_queries[0]
        self.assertEqual(shop.adults, 2)
        self.assertEqual(shop.children, 1)
        self.assertEqual(shop.infants_in_seat, 1)
        self.assertEqual(shop.infants_on_lap, 1)
        self.assertEqual({row.iata for row in report.destinations}, {"OPO", "LIS"})
        unnamed = search_explore("NRT", date(2026, 9, 1), days=7, top=2, source=source)
        self.assertEqual(source.explore_occupancy[-1], (1, 0, 0, 0))
        unnamed_shop = source.fetched_queries[-1]
        self.assertEqual(unnamed_shop.children, 0)
        self.assertEqual(unnamed_shop.infants_in_seat, 0)
        self.assertEqual(unnamed_shop.infants_on_lap, 0)
        self.assertEqual({row.iata for row in unnamed.destinations}, {"OPO", "LIS"})

    def test_named_currency_country_reach_http_source(self) -> None:
        source = FakeExploreSource((CompactExplorePlace("OPO", "Porto", "Portugal"),))
        with patch("viajante.explore.GoogleFlightsHttpSource", return_value=source) as ctor:
            report = search_explore(
                "JFK",
                date(2026, 9, 1),
                days=7,
                top=1,
                currency="usd",
                country="us",
            )
        ctor.assert_called_once_with(currency="USD", country="US", proxy=None)
        self.assertEqual(report.currency, "USD")

    def test_unnamed_currency_follows_origin_country_usd(self) -> None:
        source = FakeExploreSource((CompactExplorePlace("OPO", "Porto", "Portugal"),))
        with patch("viajante.explore.GoogleFlightsHttpSource", return_value=source) as ctor:
            report = search_explore("JFK", date(2026, 9, 1), days=7, top=1)
        ctor.assert_called_once_with(currency="USD", country=None, proxy=None)
        self.assertEqual(report.currency, "USD")

    def test_named_proxy_reaches_http_source(self) -> None:
        source = FakeExploreSource((CompactExplorePlace("OPO", "Porto", "Portugal"),))
        with patch("viajante.explore.GoogleFlightsHttpSource", return_value=source) as ctor:
            search_explore(
                "JFK",
                date(2026, 9, 1),
                days=7,
                top=1,
                proxy="http://127.0.0.1:8080",
            )
        ctor.assert_called_once_with(currency="USD", country=None, proxy="http://127.0.0.1:8080")
        with self.assertRaises(ValueError):
            search_explore("XXX", date(2026, 9, 1))


class ExploreSortTests(unittest.TestCase):
    def test_named_duration_sort_orders_by_owned_hours_not_fare(self) -> None:
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
            ),
            prices={
                "OPO": (
                    _card(price="€40", duration="8 hr", departure="06:00", arrival="14:00"),
                    _card(price="€90", duration="1 hr", departure="09:00", arrival="10:00"),
                ),
                "FCO": (_card(price="€120", duration="2 hr", departure="08:00", arrival="10:00"),),
                "LIS": (_card(price="€50", duration="5 hr", departure="07:00", arrival="12:00"),),
            },
        )
        unnamed = search_explore("NRT", date(2026, 9, 1), days=7, top=3, source=source)
        self.assertEqual([row.iata for row in unnamed.destinations], ["OPO", "LIS", "FCO"])
        self.assertEqual(unnamed.destinations[0].price, 40.0)
        self.assertEqual(unnamed.destinations[0].duration_hours, 8.0)
        self.assertNotEqual(unnamed.destinations[0].duration_hours, 1.0)
        ranked = search_explore(
            "NRT", date(2026, 9, 1), days=7, top=3, sort="duration", source=source
        )
        self.assertEqual([row.iata for row in ranked.destinations], ["FCO", "LIS", "OPO"])
        self.assertEqual([row.duration_hours for row in ranked.destinations], [2.0, 5.0, 8.0])
        self.assertEqual(ranked.destinations[0].price, 120.0)
        self.assertEqual(ranked.destinations[2].duration_hours, 8.0)

    def test_unnamed_sort_stays_cheapest_first(self) -> None:
        source = FakeExploreSource(
            (
                CompactExplorePlace("FCO", "Rome", "Italy"),
                CompactExplorePlace("OPO", "Porto", "Portugal"),
            ),
            prices={
                "FCO": (_card(price="€200", duration="1 hr"),),
                "OPO": (_card(price="€40", duration="8 hr"),),
            },
        )
        report = search_explore("NRT", date(2026, 9, 1), days=7, top=2, source=source)
        self.assertEqual([row.iata for row in report.destinations], ["OPO", "FCO"])
        priced = search_explore("NRT", date(2026, 9, 1), days=7, top=2, sort="price", source=source)
        self.assertEqual([row.iata for row in priced.destinations], ["OPO", "FCO"])
        fare = search_explore("NRT", date(2026, 9, 1), days=7, top=2, sort="fare", source=source)
        self.assertEqual([row.iata for row in fare.destinations], ["OPO", "FCO"])

    def test_missing_duration_is_not_given_made_up_hours(self) -> None:
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
            ),
            prices={
                "OPO": (_card(price="€90", duration="2 hr"),),
                "LIS": (
                    _card(
                        price="€20",
                        duration=None,
                        departure=None,
                        arrival=None,
                    ),
                ),
            },
        )
        report = search_explore(
            "NRT", date(2026, 9, 1), days=7, top=3, sort="duration", source=source
        )
        self.assertEqual([row.iata for row in report.destinations], ["OPO", "LIS", "FCO"])
        by_iata = {row.iata: row for row in report.destinations}
        self.assertEqual(by_iata["OPO"].duration_hours, 2.0)
        self.assertIsNone(by_iata["LIS"].duration_hours)
        self.assertNotIn("duration_hours", by_iata["LIS"].to_dict(currency="EUR"))
        self.assertIsNone(by_iata["FCO"].price)
        self.assertIsNone(by_iata["FCO"].duration_hours)
        self.assertNotIn("duration_hours", by_iata["FCO"].to_dict(currency="EUR"))
        self.assertNotEqual(by_iata["LIS"].duration_hours, 0.0)
        self.assertNotEqual(by_iata["FCO"].duration_hours, 0.0)

    def test_departure_sort_uses_owned_clock_of_cheapest_offer(self) -> None:
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
            ),
            prices={
                "OPO": (_card(price="€30", duration="2 hr", departure="18:00", arrival="20:00"),),
                "LIS": (_card(price="€80", duration="2 hr", departure="07:00", arrival="09:00"),),
            },
        )
        unnamed = search_explore("NRT", date(2026, 9, 1), days=7, top=2, source=source)
        self.assertEqual([row.iata for row in unnamed.destinations], ["OPO", "LIS"])
        ranked = search_explore(
            "NRT", date(2026, 9, 1), days=7, top=2, sort="departure", source=source
        )
        self.assertEqual([row.iata for row in ranked.destinations], ["LIS", "OPO"])
        self.assertEqual(ranked.destinations[0].departure, "07:00")
        self.assertEqual(ranked.destinations[1].departure, "18:00")

    def test_unknown_sort_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            search_explore("NRT", date(2026, 9, 1), sort="fastest")  # type: ignore[arg-type]


class ExploreCliTests(unittest.TestCase):
    def test_unknown_origin_is_rejected_before_search(self) -> None:
        with patch("viajante.cli.search_explore") as search:
            code = main(["explore", "XXX", "--from", "2026-09-01"])
        self.assertEqual(code, 1)
        search.assert_not_called()

    def test_prints_dest_table(self) -> None:
        source = FakeExploreSource(
            (CompactExplorePlace("OPO", "Porto", "Portugal"),),
            prices={
                "OPO": (
                    RawFlightCard(
                        airline="Ryanair",
                        departure="07:00",
                        arrival="07:50",
                        duration="1 hr",
                        stops="Nonstop",
                        price="€28",
                    ),
                )
            },
        )
        with patch("viajante.explore.GoogleFlightsHttpSource", return_value=source):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(["explore", "NRT", "--from", "2026-09-01", "--days", "7"])
        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("OPO", output)
        self.assertIn("Porto", output)
        self.assertIn("28 JPY", output)

    def test_explore_header_does_not_call_days_a_window(self) -> None:
        report = ExploreReport(
            searched_at=datetime(2026, 8, 20, 12, 0, 0),
            origin="JFK",
            start_date=date(2026, 9, 15),
            days=7,
            destinations=(),
            currency="EUR",
        )
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            _print_explore_report(report)
        output = buffer.getvalue()
        self.assertIn("7-day stay; dests priced on this date", output)
        self.assertNotIn("7-day window", output)

    def test_explore_help_has_examples(self) -> None:
        buffer = io.StringIO()
        with patch("sys.stdout", buffer):
            code = main(["explore", "--help"])
        self.assertEqual(code, 0)
        help_text = buffer.getvalue()
        self.assertIn("viajante explore JFK", help_text)
        self.assertIn("--bags", help_text)
        self.assertIn("--via", help_text)
        self.assertIn("--no-overnight", help_text)
        self.assertIn("--require-overnight", help_text)
        self.assertIn("--exclude-airports", help_text)
        self.assertIn("--include-airports", help_text)
        self.assertIn("--exclude-regions", help_text)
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
        self.assertIn("--sort", help_text)
        self.assertIn("--sort duration", help_text)
        self.assertIn("--baggage-buffer", help_text)

    def test_explore_forwards_owned_shop_filters(self) -> None:
        with (
            patch("viajante.cli.search_explore") as search,
            patch("viajante.cli._print_explore_report"),
        ):
            search.return_value = ExploreReport(
                searched_at=datetime(2026, 9, 1),
                origin="NRT",
                start_date=date(2026, 9, 1),
                days=7,
                destinations=(),
                currency="JPY",
            )
            code = main(
                [
                    "explore",
                    "NRT",
                    "--from",
                    "2026-09-01",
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
                    "--exclude-regions",
                    "asia",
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

    def test_explore_unnamed_shop_filters_stay_unset(self) -> None:
        with (
            patch("viajante.cli.search_explore") as search,
            patch("viajante.cli._print_explore_report"),
        ):
            search.return_value = ExploreReport(
                searched_at=datetime(2026, 9, 1),
                origin="NRT",
                start_date=date(2026, 9, 1),
                days=7,
                destinations=(),
                currency="JPY",
            )
            code = main(["explore", "NRT", "--from", "2026-09-01"])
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
        self.assertIsNone(kwargs["exclude_regions"])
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
        self.assertEqual(kwargs["currency"], "JPY")
        self.assertIsNone(kwargs["country"])
        self.assertEqual(kwargs["sort"], "price")
        self.assertEqual(kwargs["baggage_buffer"], 0)

    def test_explore_forwards_named_sort_duration(self) -> None:
        with (
            patch("viajante.cli.search_explore") as search,
            patch("viajante.cli._print_explore_report"),
        ):
            search.return_value = ExploreReport(
                searched_at=datetime(2026, 9, 1),
                origin="NRT",
                start_date=date(2026, 9, 1),
                days=7,
                destinations=(),
                currency="JPY",
            )
            code = main(["explore", "NRT", "--from", "2026-09-01", "--sort", "duration"])
        self.assertEqual(code, 0)
        self.assertEqual(search.call_args.kwargs["sort"], "duration")

    def test_explore_cli_prints_duration_sort_order(self) -> None:
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
            ),
            prices={
                "OPO": (_card(price="€40", duration="8 hr"),),
                "FCO": (_card(price="€120", duration="2 hr"),),
            },
        )
        with patch("viajante.explore.GoogleFlightsHttpSource", return_value=source):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(
                    [
                        "explore",
                        "NRT",
                        "--from",
                        "2026-09-01",
                        "--days",
                        "7",
                        "--sort",
                        "duration",
                    ]
                )
        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertLess(output.index("FCO"), output.index("OPO"))
        self.assertIn("2h", output)
        self.assertIn("8h", output)

    def test_explore_forwards_named_occupancy(self) -> None:
        with (
            patch("viajante.cli.search_explore") as search,
            patch("viajante.cli._print_explore_report"),
        ):
            search.return_value = ExploreReport(
                searched_at=datetime(2026, 9, 1),
                origin="NRT",
                start_date=date(2026, 9, 1),
                days=7,
                destinations=(),
                currency="JPY",
            )
            code = main(
                [
                    "explore",
                    "NRT",
                    "--from",
                    "2026-09-01",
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

    def test_explore_forwards_named_currency_country(self) -> None:
        with (
            patch("viajante.cli.search_explore") as search,
            patch("viajante.cli._print_explore_report"),
        ):
            search.return_value = ExploreReport(
                searched_at=datetime(2026, 9, 1),
                origin="NRT",
                start_date=date(2026, 9, 1),
                days=7,
                destinations=(),
                currency="JPY",
            )
            code = main(
                [
                    "explore",
                    "JFK",
                    "--from",
                    "2026-09-01",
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


class NearbyExploreTests(unittest.TestCase):
    def test_nearby_expands_london_origin_and_default_keeps_heathrow(self) -> None:
        places = (CompactExplorePlace("OPO", "Porto", "Portugal"),)
        prices = {
            "OPO": (
                _card(
                    airline="Ryanair",
                    departure="07:00",
                    arrival="07:50",
                    duration="1 hr",
                    stops="Nonstop",
                    price="€28",
                ),
            )
        }
        off_source = FakeExploreSource(places, prices=prices)
        off = search_explore("LHR", date(2026, 9, 15), days=7, top=1, source=off_source)
        self.assertEqual(off.origin, "LHR")
        self.assertIsNone(off.nearby_label)
        self.assertEqual(off_source.explore_origins, ["LHR"])

        on_source = FakeExploreSource(places, prices=prices)
        reports = search_explore(
            "LHR", date(2026, 9, 15), days=7, top=1, nearby=True, source=on_source
        )
        self.assertIsInstance(reports, tuple)
        origins = [row.origin for row in reports]
        self.assertEqual(origins[0], "LHR")
        self.assertTrue({"LHR", "LGW", "STN", "LTN", "LCY"} <= set(origins))
        self.assertNotIn("BQH", origins)
        self.assertTrue(all(row.nearby_label for row in reports))
        self.assertEqual(reports[0].to_dict()["nearby_label"], "nearby London LHR")
        self.assertEqual(on_source.explore_origins, origins)

    def test_nearby_stops_when_an_airport_is_rate_limited(self) -> None:
        source = FakeExploreSource(GoogleFlightsBlocked("rate limited", status=429))
        report = search_explore("LHR", date(2026, 9, 15), days=7, top=1, nearby=True, source=source)
        self.assertEqual(source.explore_origins, ["LHR"])
        self.assertEqual(report.origin, "LHR")
        self.assertIsNotNone(report.error)
        assert report.error is not None
        self.assertTrue(report.error.rate_limited)

    def test_nearby_unknown_city_does_not_invent_codes(self) -> None:
        source = FakeExploreSource((CompactExplorePlace("OPO", "Porto", "Portugal"),))
        report = search_explore("MAD", date(2026, 9, 1), days=7, top=1, nearby=True, source=source)
        self.assertEqual(report.origin, "MAD")
        self.assertIsNone(report.nearby_label)
        self.assertEqual(source.explore_origins, ["MAD"])

    def test_explore_nearby_flag_forwards(self) -> None:
        with (
            patch("viajante.cli.search_explore") as search,
            patch("viajante.cli._print_explore_report"),
        ):
            search.return_value = ExploreReport(
                searched_at=datetime(2026, 9, 1),
                origin="NRT",
                start_date=date(2026, 9, 1),
                days=7,
                destinations=(),
                currency="JPY",
            )
            err = io.StringIO()
            with patch("sys.stderr", err):
                code = main(["explore", "LHR", "--from", "2026-09-15", "--nearby"])
        self.assertEqual(code, 0)
        self.assertTrue(search.call_args.kwargs["nearby"])
        self.assertIn("nearby London", err.getvalue())


class ExcludeAirportsExploreTests(unittest.TestCase):
    def test_named_exclude_drops_hnd_unnamed_still_lists_it(self) -> None:
        places = (
            CompactExplorePlace("HND", "Tokyo", "Japan"),
            CompactExplorePlace("NRT", "Tokyo", "Japan"),
            CompactExplorePlace("KIX", "Osaka", "Japan"),
        )
        prices = {
            "HND": (_card(price="€40"),),
            "NRT": (_card(price="€55"),),
            "KIX": (_card(price="€70"),),
        }
        named = FakeExploreSource(places, prices=prices)
        report = search_explore(
            "SIN", date(2026, 9, 15), days=7, top=3, exclude_airports=("HND",), source=named
        )
        iata = [row.iata for row in report.destinations]
        self.assertEqual(iata, ["NRT", "KIX"])
        self.assertNotIn("HND", iata)
        self.assertEqual([query.destination for query in named.fetched_queries], ["NRT", "KIX"])
        unnamed = FakeExploreSource(places, prices=prices)
        kept = search_explore("SIN", date(2026, 9, 15), days=7, top=3, source=unnamed)
        unnamed_iata = [row.iata for row in kept.destinations]
        self.assertEqual(unnamed_iata, ["HND", "NRT", "KIX"])
        self.assertEqual(
            [query.destination for query in unnamed.fetched_queries], ["HND", "NRT", "KIX"]
        )

    def test_named_exclude_does_not_invent_a_replacement_dest(self) -> None:
        places = (
            CompactExplorePlace("HND", "Tokyo", "Japan"),
            CompactExplorePlace("NRT", "Tokyo", "Japan"),
        )
        source = FakeExploreSource(places, prices={"HND": (_card(price="€40"),)})
        report = search_explore(
            "SIN", date(2026, 9, 15), days=7, top=2, exclude_airports=("HND",), source=source
        )
        iata = [row.iata for row in report.destinations]
        self.assertEqual(iata, ["NRT"])
        self.assertIsNone(report.destinations[0].price)
        self.assertNotIn("TYO", iata)
        self.assertNotIn("HND", iata)
        self.assertEqual([query.destination for query in source.fetched_queries], ["NRT"])

    def test_nearby_does_not_sneak_excluded_origin_back(self) -> None:
        places = (CompactExplorePlace("OPO", "Porto", "Portugal"),)
        prices = {"OPO": (_card(price="€28"),)}
        source = FakeExploreSource(places, prices=prices)
        reports = search_explore(
            "HND",
            date(2026, 9, 15),
            days=7,
            top=1,
            nearby=True,
            exclude_airports=("HND",),
            source=source,
        )
        rows = reports if isinstance(reports, tuple) else (reports,)
        origins = [row.origin for row in rows]
        self.assertNotIn("HND", origins)
        self.assertIn("NRT", origins)
        self.assertEqual(source.explore_origins, origins)
        named_only = FakeExploreSource(places, prices=prices)
        empty = search_explore(
            "HND", date(2026, 9, 15), days=7, top=1, exclude_airports=("HND",), source=named_only
        )
        self.assertEqual(empty.origin, "HND")
        self.assertEqual(empty.destinations, ())
        self.assertEqual(named_only.explore_origins, [])


class IncludeAirportsExploreTests(unittest.TestCase):
    def test_named_include_keeps_only_nrt_and_hnd(self) -> None:
        places = (
            CompactExplorePlace("HND", "Tokyo", "Japan"),
            CompactExplorePlace("NRT", "Tokyo", "Japan"),
            CompactExplorePlace("KIX", "Osaka", "Japan"),
        )
        prices = {
            "HND": (_card(price="€40"),),
            "NRT": (_card(price="€55"),),
            "KIX": (_card(price="€70"),),
        }
        named = FakeExploreSource(places, prices=prices)
        report = search_explore(
            "SIN",
            date(2026, 9, 15),
            days=7,
            top=3,
            include_airports=("NRT", "HND"),
            source=named,
        )
        iata = [row.iata for row in report.destinations]
        self.assertEqual(iata, ["HND", "NRT"])
        self.assertNotIn("KIX", iata)
        self.assertEqual([query.destination for query in named.fetched_queries], ["HND", "NRT"])
        unnamed = FakeExploreSource(places, prices=prices)
        kept = search_explore("SIN", date(2026, 9, 15), days=7, top=3, source=unnamed)
        unnamed_iata = [row.iata for row in kept.destinations]
        self.assertEqual(unnamed_iata, ["HND", "NRT", "KIX"])
        self.assertEqual(
            [query.destination for query in unnamed.fetched_queries], ["HND", "NRT", "KIX"]
        )

    def test_named_include_empty_when_no_catalog_overlap(self) -> None:
        places = (
            CompactExplorePlace("HND", "Tokyo", "Japan"),
            CompactExplorePlace("NRT", "Tokyo", "Japan"),
        )
        source = FakeExploreSource(places, prices={"HND": (_card(price="€40"),)})
        report = search_explore(
            "SIN",
            date(2026, 9, 15),
            days=7,
            top=3,
            include_airports=("LHR",),
            source=source,
        )
        self.assertEqual(report.destinations, ())
        self.assertEqual(source.fetched_queries, [])
        self.assertNotIn("LHR", [row.iata for row in report.destinations])
        self.assertNotIn("TYO", [row.iata for row in report.destinations])

    def test_exclude_wins_on_include_overlap(self) -> None:
        places = (
            CompactExplorePlace("HND", "Tokyo", "Japan"),
            CompactExplorePlace("NRT", "Tokyo", "Japan"),
            CompactExplorePlace("KIX", "Osaka", "Japan"),
        )
        prices = {
            "HND": (_card(price="€40"),),
            "NRT": (_card(price="€55"),),
            "KIX": (_card(price="€70"),),
        }
        source = FakeExploreSource(places, prices=prices)
        report = search_explore(
            "SIN",
            date(2026, 9, 15),
            days=7,
            top=3,
            include_airports=("NRT", "HND"),
            exclude_airports=("HND",),
            source=source,
        )
        iata = [row.iata for row in report.destinations]
        self.assertEqual(iata, ["NRT"])
        self.assertNotIn("HND", iata)
        self.assertNotIn("KIX", iata)
        self.assertNotIn("TYO", iata)
        self.assertEqual([query.destination for query in source.fetched_queries], ["NRT"])


class ExcludeRegionsExploreTests(unittest.TestCase):
    def test_named_asia_drops_asia_tz_unnamed_keeps_them(self) -> None:
        places = (
            CompactExplorePlace("HND", "Tokyo", "Japan"),
            CompactExplorePlace("LHR", "London", "United Kingdom"),
            CompactExplorePlace("AKL", "Auckland", "New Zealand"),
        )
        prices = {
            "HND": (_card(price="€40"),),
            "LHR": (_card(price="€55"),),
            "AKL": (_card(price="€70"),),
        }
        named = FakeExploreSource(places, prices=prices)
        report = search_explore(
            "NRT",
            date(2026, 9, 15),
            days=7,
            top=3,
            exclude_regions=("asia",),
            source=named,
        )
        iata = [row.iata for row in report.destinations]
        self.assertEqual(iata, ["LHR", "AKL"])
        self.assertNotIn("HND", iata)
        self.assertEqual(report.origin, "NRT")
        self.assertEqual([query.destination for query in named.fetched_queries], ["LHR", "AKL"])
        unnamed = FakeExploreSource(places, prices=prices)
        kept = search_explore("NRT", date(2026, 9, 15), days=7, top=3, source=unnamed)
        unnamed_iata = [row.iata for row in kept.destinations]
        self.assertEqual(unnamed_iata, ["HND", "LHR", "AKL"])
        self.assertEqual(
            [query.destination for query in unnamed.fetched_queries], ["HND", "LHR", "AKL"]
        )

    def test_min_distance_drops_near_and_unlocated_places_before_top(self) -> None:
        places = tuple(CompactExplorePlace(code, code, "") for code in ("HND", "ZZZ", "LHR"))
        source = FakeExploreSource(places, prices={"LHR": (_card(price="€55"),)})
        report = search_explore(
            "NRT", date(2026, 9, 15), days=7, top=1, min_distance_km=3000, source=source
        )
        self.assertEqual([row.iata for row in report.destinations], ["LHR"])

    def test_unknown_tz_drops_under_named_filter(self) -> None:
        places = (
            CompactExplorePlace("OPO", "Porto", "Portugal"),
            CompactExplorePlace("LHR", "London", "United Kingdom"),
        )
        prices = {"OPO": (_card(price="€10"),), "LHR": (_card(price="€55"),)}
        real_geo = airport_geo

        def fake_geo(code: str):
            if code.strip().upper() == "OPO":
                return None
            return real_geo(code)

        with patch("viajante.airports.airport_geo", side_effect=fake_geo):
            named = FakeExploreSource(places, prices=prices)
            report = search_explore(
                "NRT",
                date(2026, 9, 15),
                days=7,
                top=3,
                exclude_regions=("asia",),
                source=named,
            )
            iata = [row.iata for row in report.destinations]
            self.assertEqual(iata, ["LHR"])
            self.assertNotIn("OPO", iata)
            self.assertEqual([query.destination for query in named.fetched_queries], ["LHR"])
        unnamed = FakeExploreSource(places, prices=prices)
        kept = search_explore("NRT", date(2026, 9, 15), days=7, top=3, source=unnamed)
        self.assertEqual([row.iata for row in kept.destinations], ["OPO", "LHR"])

    def test_empty_shortlist_does_not_invent_dests(self) -> None:
        places = (
            CompactExplorePlace("HND", "Tokyo", "Japan"),
            CompactExplorePlace("ICN", "Seoul", "South Korea"),
        )
        source = FakeExploreSource(places, prices={"HND": (_card(price="€40"),)})
        report = search_explore(
            "NRT",
            date(2026, 9, 15),
            days=7,
            top=3,
            exclude_regions=("asia",),
            source=source,
        )
        self.assertEqual(report.origin, "NRT")
        self.assertEqual(report.destinations, ())
        self.assertEqual(source.fetched_queries, [])
        self.assertNotIn("LHR", [row.iata for row in report.destinations])
        self.assertNotIn("AKL", [row.iata for row in report.destinations])
        self.assertNotIn("SYD", [row.iata for row in report.destinations])

    def test_include_exclude_iata_still_win_then_region_is_additional(self) -> None:
        places = (
            CompactExplorePlace("HND", "Tokyo", "Japan"),
            CompactExplorePlace("NRT", "Tokyo", "Japan"),
            CompactExplorePlace("LHR", "London", "United Kingdom"),
        )
        prices = {
            "HND": (_card(price="€40"),),
            "NRT": (_card(price="€55"),),
            "LHR": (_card(price="€70"),),
        }
        source = FakeExploreSource(places, prices=prices)
        report = search_explore(
            "SIN",
            date(2026, 9, 15),
            days=7,
            top=3,
            include_airports=("NRT", "HND", "LHR"),
            exclude_airports=("HND",),
            exclude_regions=("asia",),
            source=source,
        )
        iata = [row.iata for row in report.destinations]
        self.assertEqual(iata, ["LHR"])
        self.assertNotIn("HND", iata)
        self.assertNotIn("NRT", iata)
        self.assertEqual([query.destination for query in source.fetched_queries], ["LHR"])


class TypicalExploreDestTests(unittest.TestCase):
    def test_batched_source_prices_all_dests_in_one_dispatch(self) -> None:
        class Batched(FakeExploreSource):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.batches: list[list[str]] = []

            def fetch_many(self, trips):
                self.batches.append([trip.destination for trip in trips])
                return [self.prices.get(trip.destination) or NoFlightsFound() for trip in trips]

        source = Batched(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
            ),
            prices={"OPO": (_card(price="€80"),)},
        )
        report = search_explore("NRT", date(2026, 9, 1), days=7, top=2, source=source)
        self.assertEqual(source.batches, [["OPO", "LIS"]])
        self.assertEqual(source.fetched_queries, [])
        by_iata = {row.iata: row for row in report.destinations}
        self.assertEqual(by_iata["OPO"].price, 80.0)
        self.assertIsNone(by_iata["LIS"].price)


class MonthWindowTests(unittest.TestCase):
    def test_the_current_month_starts_today_and_a_future_month_starts_on_day_one(self) -> None:
        today = date(2026, 10, 9)
        self.assertEqual(month_window("2026-10", today=today), (date(2026, 10, 9), 23))
        self.assertEqual(month_window("2026-11", today=today), (date(2026, 11, 1), 30))

    def test_a_malformed_month_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "YYYY-MM"):
            month_window("2026-13")


class FailedBatchExploreTests(unittest.TestCase):
    def test_a_failed_batch_is_recorded_per_destination_not_resent(self) -> None:
        class FailingBatch(FakeExploreSource):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.batch_calls = 0

            def fetch_many(self, trips):
                self.batch_calls += 1
                raise TimeoutError("Timeout 35000ms exceeded")

        source = FailingBatch(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("LIS", "Lisbon", "Portugal"),
            ),
            prices={"OPO": (_card(price="€80"),)},
        )
        report = search_explore("NRT", date(2026, 9, 1), days=7, top=2, source=source)
        self.assertEqual(source.batch_calls, 1)
        self.assertEqual(source.fetched_queries, [])
        self.assertEqual(len(report.pricing_errors), 2)
        self.assertTrue(
            all(row.error.code == SearchErrorCode.FETCH_FAILED for row in report.pricing_errors)
        )


class StopsCompareExploreShopTests(unittest.TestCase):
    def test_shopped_dest_stamps_compare_from_owned_offers(self) -> None:
        source = FakeExploreSource(
            (CompactExplorePlace("OPO", "Porto", "Portugal"),),
            prices={
                "OPO": (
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
            },
        )
        report = search_explore("NRT", date(2026, 9, 1), days=7, top=1, source=source)
        dest = report.destinations[0]
        self.assertEqual(dest.price, 49.0)
        compare = dest.stops_compare
        assert compare is not None
        assert compare.nonstop is not None
        assert compare.one_stop is not None
        self.assertEqual(compare.nonstop.price, 88.0)
        self.assertEqual(compare.one_stop.price, 49.0)
        self.assertEqual(compare.one_stop.layover_city, "OPO")
        payload = dest.to_dict(currency="EUR")["stops_compare"]
        self.assertEqual(payload["nonstop"]["price"], 88.0)
        self.assertEqual(payload["one_stop"]["price"], 49.0)

    def test_catalog_place_without_shop_offers_omits_compare(self) -> None:
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
            ),
            prices={
                "OPO": (_card(airline="Ryanair", price="€28", stops="Nonstop"),),
            },
        )
        report = search_explore("NRT", date(2026, 9, 1), days=7, top=2, source=source)
        by_iata = {row.iata: row for row in report.destinations}
        self.assertEqual(by_iata["OPO"].price, 28.0)
        assert by_iata["OPO"].stops_compare is not None
        self.assertEqual(by_iata["OPO"].stops_compare.nonstop.price, 28.0)
        self.assertIsNone(by_iata["OPO"].stops_compare.one_stop)
        self.assertIsNone(by_iata["FCO"].price)
        self.assertIsNone(by_iata["FCO"].stops_compare)
        self.assertNotIn("stops_compare", by_iata["FCO"].to_dict(currency="EUR"))
        catalog = ExploreDestination(iata="LIS", city="Lisbon", country="Portugal", price=61.0)
        self.assertIsNone(catalog.stops_compare)
        self.assertNotIn("stops_compare", catalog.to_dict(currency="EUR"))

    def test_omits_empty_side_and_block(self) -> None:
        only_one = FakeExploreSource(
            (CompactExplorePlace("OPO", "Porto", "Portugal"),),
            prices={
                "OPO": (
                    _card(
                        airline="Ryanair",
                        price="€49",
                        duration="5 hr",
                        stops="1 stop",
                    ),
                ),
            },
        )
        report = search_explore("NRT", date(2026, 9, 1), days=7, top=1, source=only_one)
        compare = report.destinations[0].stops_compare
        assert compare is not None
        self.assertIsNone(compare.nonstop)
        self.assertEqual(compare.one_stop.price, 49.0)
        self.assertEqual(
            set(report.destinations[0].to_dict(currency="EUR")["stops_compare"]), {"one_stop"}
        )
        two_stop = FakeExploreSource(
            (CompactExplorePlace("OPO", "Porto", "Portugal"),),
            prices={
                "OPO": (
                    _card(
                        airline="China Southern",
                        price="€314",
                        duration="21 hr",
                        stops="2 stops",
                    ),
                ),
            },
        )
        report = search_explore(
            "NRT", date(2026, 9, 1), days=7, top=1, max_stops=2, source=two_stop
        )
        dest = report.destinations[0]
        self.assertEqual(dest.price, 314.0)
        self.assertIsNone(dest.stops_compare)
        self.assertNotIn("stops_compare", dest.to_dict(currency="EUR"))

    def test_explore_cli_prints_compare_for_shopped_dest(self) -> None:
        source = FakeExploreSource(
            (CompactExplorePlace("OPO", "Porto", "Portugal"),),
            prices={
                "OPO": (
                    _card(airline="Iberia", price="€88", stops="Nonstop"),
                    _card(airline="Ryanair", price="€49", duration="5 hr", stops="1 stop"),
                ),
            },
        )
        with patch("viajante.explore.GoogleFlightsHttpSource", return_value=source):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(["explore", "NRT", "--from", "2026-09-01", "--days", "7"])
        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("Cheapest nonstop:", output)
        self.assertIn("Cheapest 1-stop:", output)
        self.assertIn("49 JPY", output)


class GoogleFlightsUrlShopParityTests(unittest.TestCase):
    def test_shopped_dest_stamps_owned_query_url(self) -> None:
        source = FakeExploreSource(
            (CompactExplorePlace("OPO", "Porto", "Portugal"),),
            prices={"OPO": (_card(booking_token="tok"),)},
        )
        report = search_explore("NRT", date(2026, 9, 1), days=7, top=1, source=source)
        shop = FlightQuery("NRT", "OPO", date(2026, 9, 1), max_stops=1)
        expected = google_flights_url(shop, currency="JPY")
        dest = report.destinations[0]
        self.assertEqual(dest.google_flights_url, expected)
        self.assertEqual(dest.to_dict(currency="EUR")["google_flights_url"], expected)
        self.assertNotIn("booking_token=", dest.google_flights_url or "")
        self.assertNotIn("booking_token", dest.to_dict(currency="EUR"))
        self.assertIsNone(report.google_flights_url)
        self.assertNotIn("google_flights_url", report.to_dict())

    def test_catalog_place_does_not_invent_a_token_or_url(self) -> None:
        catalog = ExploreDestination(iata="LIS", city="Lisbon", country="Portugal", price=61.0)
        self.assertIsNone(catalog.google_flights_url)
        self.assertNotIn("google_flights_url", catalog.to_dict(currency="EUR"))
        self.assertNotIn("booking_token", catalog.to_dict(currency="EUR"))
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
            ),
            prices={"OPO": (_card(airline="Ryanair", price="€28", stops="Nonstop"),)},
        )
        report = search_explore("NRT", date(2026, 9, 1), days=7, top=2, source=source)
        by_iata = {row.iata: row for row in report.destinations}
        self.assertIsNotNone(by_iata["OPO"].google_flights_url)
        self.assertNotIn("booking_token=", by_iata["OPO"].google_flights_url or "")
        self.assertNotIn("booking_token", by_iata["FCO"].to_dict(currency="EUR"))
        self.assertNotIn("booking_token=", by_iata["FCO"].google_flights_url or "")

    def test_omits_url_when_encode_cannot_run(self) -> None:
        source = FakeExploreSource(
            (CompactExplorePlace("OPO", "Porto", "Portugal"),),
            prices={"OPO": (_card(),)},
        )
        with patch("viajante.explore.google_flights_url", return_value=None):
            report = search_explore("NRT", date(2026, 9, 1), days=7, top=1, source=source)
        self.assertIsNone(report.google_flights_url)
        self.assertNotIn("google_flights_url", report.to_dict())
        self.assertIsNone(report.destinations[0].google_flights_url)
        self.assertNotIn("google_flights_url", report.destinations[0].to_dict(currency="EUR"))

    def test_explore_cli_prints_dest_url(self) -> None:
        source = FakeExploreSource(
            (CompactExplorePlace("OPO", "Porto", "Portugal"),),
            prices={"OPO": (_card(),)},
        )
        with patch("viajante.explore.GoogleFlightsHttpSource", return_value=source):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main(["explore", "NRT", "--from", "2026-09-01", "--days", "7"])
        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("https://www.google.com/travel/flights", output)
        self.assertIn("tfs=", output)
        self.assertNotIn("booking_token=", output)


class ExploreBaggageBufferTests(unittest.TestCase):
    def test_ranked_buffer_reorders_shopped_dests_versus_zero(self) -> None:
        places = (
            CompactExplorePlace("OPO", "Porto", "Portugal"),
            CompactExplorePlace("LIS", "Lisbon", "Portugal"),
        )
        prices = {
            "OPO": (_card(airline="Ryanair", price="€40"),),
            "LIS": (_card(airline="Iberia", price="€90"),),
        }
        by_fare = search_explore(
            "NRT",
            date(2026, 9, 1),
            days=7,
            top=2,
            source=FakeExploreSource(places, prices),
            baggage_buffer=70,
        )
        self.assertEqual([row.iata for row in by_fare.destinations], ["OPO", "LIS"])
        self.assertEqual(by_fare.destinations[0].price, 40.0)
        ranked_off = search_explore(
            "NRT",
            date(2026, 9, 1),
            days=7,
            top=2,
            sort="ranked",
            baggage_buffer=0,
            source=FakeExploreSource(places, prices),
        )
        self.assertEqual([row.iata for row in ranked_off.destinations], ["OPO", "LIS"])
        ranked = search_explore(
            "NRT",
            date(2026, 9, 1),
            days=7,
            top=2,
            sort="ranked",
            baggage_buffer=70,
            source=FakeExploreSource(places, prices),
        )
        self.assertEqual([row.iata for row in ranked.destinations], ["LIS", "OPO"])
        self.assertEqual(ranked.destinations[0].price, 90.0)
        self.assertEqual(ranked.destinations[1].price, 40.0)
        self.assertEqual(ranked.destinations[1].baggage_buffer, 70)
        self.assertNotEqual(ranked.destinations[1].price, 110.0)

    def test_unnamed_sort_ignores_buffer_and_unnamed_buffer_is_zero(self) -> None:
        places = (
            CompactExplorePlace("OPO", "Porto", "Portugal"),
            CompactExplorePlace("LIS", "Lisbon", "Portugal"),
        )
        prices = {
            "OPO": (_card(airline="Ryanair", price="€40"),),
            "LIS": (_card(airline="Iberia", price="€90"),),
        }
        unnamed = search_explore(
            "NRT", date(2026, 9, 1), days=7, top=2, source=FakeExploreSource(places, prices)
        )
        self.assertEqual([row.iata for row in unnamed.destinations], ["OPO", "LIS"])
        default_ranked = search_explore(
            "NRT",
            date(2026, 9, 1),
            days=7,
            top=2,
            sort="ranked",
            source=FakeExploreSource(places, prices),
        )
        self.assertEqual([row.iata for row in default_ranked.destinations], ["OPO", "LIS"])

    def test_catalog_only_dest_omits_buffer_stamp(self) -> None:
        source = FakeExploreSource(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("FCO", "Rome", "Italy"),
            ),
            prices={"OPO": (_card(airline="Ryanair", price="€40"),)},
        )
        report = search_explore(
            "NRT", date(2026, 9, 1), days=7, top=2, sort="ranked", source=source
        )
        by_iata = {row.iata: row for row in report.destinations}
        self.assertEqual(by_iata["OPO"].price, 40.0)
        self.assertEqual(by_iata["OPO"].baggage_buffer, 0)
        self.assertIsNone(by_iata["FCO"].price)
        self.assertIsNone(by_iata["FCO"].baggage_buffer)
        self.assertNotIn("baggage_buffer", by_iata["FCO"].to_dict(currency="EUR"))
        self.assertNotIn("needs_bag_verify", by_iata["FCO"].to_dict(currency="EUR"))

    def test_cli_forwards_named_buffer(self) -> None:
        with (
            patch("viajante.cli.search_explore") as search,
            patch("viajante.cli._print_explore_report"),
        ):
            search.return_value = ExploreReport(
                searched_at=datetime(2026, 9, 1),
                origin="NRT",
                start_date=date(2026, 9, 1),
                days=7,
                destinations=(),
                currency="JPY",
            )
            code = main(
                [
                    "explore",
                    "NRT",
                    "--from",
                    "2026-09-01",
                    "--sort",
                    "ranked",
                    "--baggage-buffer",
                    "0",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(search.call_args.kwargs["baggage_buffer"], 0)
        self.assertEqual(search.call_args.kwargs["sort"], "ranked")


def _explore_token(origin: str = "JFK", dest: str = "YQB", day: str = "2026-11-14") -> str:
    import base64

    raw = b"hdr" + f"\x12\x15{origin}-{dest}:{day}_".encode() + b"\x1a\x03USD"
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _explore_card(kgmid: str, city: str, country: str) -> list[object]:
    row: list[object] = [None] * 29
    row[0] = kgmid
    row[1] = [45.5, -73.6]
    row[2] = city
    row[4] = country
    return row


def _explore_priced(kgmid: str, iata: str, origin: str = "JFK") -> list[object]:
    row: list[object] = [None] * 7
    row[0] = kgmid
    row[1] = [[None, 208], _explore_token(origin, iata)]
    row[6] = ["DL", "Delta", 1, 300, None, iata, "/m/02_286", None, 0]
    return row


def _explore_catalog_body(*priced_rows: list[object], origin_echo: str = "JFK") -> str:
    cards = [
        _explore_card("/m/0pmp2", "Quebec City", "Canada"),
        _explore_card("/m/043bv", "Card Only", "Nowhere"),
    ]
    main: list[object] = [None] * 9
    main[3] = [cards]
    main[6] = [["New York", [40.7, -74.0], "/m/02_286", origin_echo, "x"]]
    priced_chunk: list[object] = [None] * 5
    priced_chunk[4] = [list(priced_rows)]

    def _chunk(payload: object) -> str:
        row = json.dumps(
            [["wrb.fr", None, json.dumps(payload, separators=(",", ":"))]],
            separators=(",", ":"),
        )
        return f"{len(row)}\n{row}"

    return ")]}'\n\n" + "\n".join(_chunk(x) for x in (main, priced_chunk))


def _explore_post(
    origin: str = "JFK",
    day: str = "2026-11-14",
    occupancy: list[int] | None = None,
    cabin: object = 1,
) -> str:
    from urllib.parse import quote

    journey: list[object] = [
        [[[origin, 0]]],
        [],
        None,
        0,
        None,
        None,
        day,
    ]
    constraints: list[object] = [None] * 14
    constraints[2] = 2
    constraints[5] = cabin
    constraints[6] = occupancy if occupancy is not None else [1, 0, 0, 0]
    constraints[13] = [journey]
    inner = json.dumps([[], None, None, constraints], separators=(",", ":"))
    return "f.req=" + quote(json.dumps([None, inner], separators=(",", ":")), safe="")


class PublicExploreCatalogTests(unittest.TestCase):
    def test_encode_explore_tfs_is_the_page_verified_shape(self):
        import base64

        raw = base64.b64decode(encode_explore_tfs("JFK", date(2026, 11, 14)))
        self.assertEqual(
            raw,
            b"\x08\x1c\x10\x03\x1a\x15\x12\n2026-11-14j\x07\x08\x01\x12\x03JFK",
        )

    def test_request_echo_reads_page_issued_constraints(self):
        echo = explore_request_echo(explore_request_constraints(_explore_post()))
        self.assertIsNotNone(echo)
        self.assertEqual(echo.origins, frozenset({"JFK"}))
        self.assertEqual(echo.dates, frozenset({"2026-11-14"}))
        self.assertEqual(echo.cabin, 1)
        self.assertEqual(echo.occupancy, [1, 0, 0, 0])

    def test_request_constraints_reject_foreign_post(self):
        self.assertIsNone(explore_request_constraints(None))
        self.assertIsNone(explore_request_constraints("f.req=not-json"))
        self.assertIsNone(explore_request_constraints("other=1"))

    def test_catalog_joins_priced_rows_to_cards(self):
        body = _explore_catalog_body(
            _explore_priced("/m/0pmp2", "YQB"),
            _explore_priced("/m/noc", "ZZZ"),  # no card row for this kgmid
        )
        page = parse_explore_catalog(body, origins=frozenset({"JFK"}))
        self.assertEqual(page.origin_echo, "JFK")
        self.assertEqual(page.currencies, frozenset({"USD"}))
        self.assertEqual(page.priced, 2)
        self.assertEqual(page.cards, 2)
        self.assertEqual(
            page.places,
            (CompactExplorePlace(iata="YQB", city="Quebec City", country="Canada"),),
        )

    def test_catalog_drops_rows_that_do_not_prove_the_origin(self):
        body = _explore_catalog_body(_explore_priced("/m/0pmp2", "YQB", origin="LAX"))
        page = parse_explore_catalog(body, origins=frozenset({"JFK"}))
        self.assertEqual(page.places, ())
        self.assertEqual(page.priced, 1)

    def test_catalog_without_cards_is_a_parse_miss(self):
        with self.assertRaises(CompactParseMiss):
            parse_explore_catalog(")]}'\n\n14\n[[13]]", origins=frozenset({"JFK"}))

    def test_fetch_explore_refuses_non_default_occupancy_before_network(self):
        source = PublicGoogleFlightsHttpSource(currency="USD", client=object())
        source._explore_page = lambda url: self.fail("no request may run")
        with self.assertRaises(GoogleFlightsUnsupported):
            source.fetch_explore("JFK", date(2026, 11, 14), adults=2)
        with self.assertRaises(GoogleFlightsUnsupported):
            source.fetch_explore("JFK", date(2026, 11, 14), cabin="business")

    def test_fetch_explore_returns_only_proven_places(self):
        source = PublicGoogleFlightsHttpSource(currency="USD", client=object())
        body = _explore_catalog_body(
            _explore_priced("/m/0pmp2", "YQB"),
            _explore_priced("/m/0yyc", "LAX", origin="LAX"),
        )
        source._explore_page = lambda url: [(_explore_post(), body)]
        places = source.fetch_explore("JFK", date(2026, 11, 14))
        self.assertEqual(
            places,
            (CompactExplorePlace(iata="YQB", city="Quebec City", country="Canada"),),
        )

    def test_fetch_explore_cards_without_priced_rows_is_markup_drift(self):
        source = PublicGoogleFlightsHttpSource(currency="USD", client=object())
        body = _explore_catalog_body()
        source._explore_page = lambda url: [(_explore_post(), body)]
        with self.assertRaisesRegex(GoogleFlightsMarkupError, "no priced rows"):
            source.fetch_explore("JFK", date(2026, 11, 14))

    def test_fetch_explore_fails_when_request_echo_is_foreign(self):
        source = PublicGoogleFlightsHttpSource(currency="USD", client=object())
        body = _explore_catalog_body(_explore_priced("/m/0pmp2", "YQB"))
        source._explore_page = lambda url: [(_explore_post(origin="LAX"), body)]
        with self.assertRaises(GoogleFlightsMarkupError):
            source.fetch_explore("JFK", date(2026, 11, 14))

    def test_fetch_explore_status_13_stops_and_records_the_shared_cooldown(self):
        from viajante.google_flights import GoogleFlightsBlocked
        from viajante.ratelimit import GOOGLE_RATE_LIMIT_FILE, rate_limit_status
        from viajante.storage import default_state_dir

        source = PublicGoogleFlightsHttpSource(currency="USD", client=object())
        clean = _explore_catalog_body(_explore_priced("/m/0pmp2", "YQB"))
        throttled = ")]}'\n\n60\n" + json.dumps([["wrb.fr", None, None, None, None, [13]]])
        source._explore_page = lambda url: [(_explore_post(), clean), (_explore_post(), throttled)]
        self.addCleanup((default_state_dir() / GOOGLE_RATE_LIMIT_FILE).unlink, missing_ok=True)
        with self.assertRaises(GoogleFlightsBlocked) as caught:
            source.fetch_explore("JFK", date(2026, 11, 14))
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(rate_limit_status()["basis"], "heuristic_rpc_13")

    def test_fetch_explore_fails_on_currency_mismatch(self):
        source = PublicGoogleFlightsHttpSource(currency="EUR", client=object())
        body = _explore_catalog_body(_explore_priced("/m/0pmp2", "YQB"))
        source._explore_page = lambda url: [(_explore_post(), body)]
        with self.assertRaises(GoogleFlightsMarkupError):
            source.fetch_explore("JFK", date(2026, 11, 14))

    def test_catalog_reads_a_wrb_row_that_is_not_first_and_a_list_payload(self):
        cards = [
            _explore_card("/m/0pmp2", "Quebec City", "Canada"),
        ]
        main: list[object] = [None] * 9
        main[3] = [cards]
        main[6] = [["New York", [40.7, -74.0], "/m/02_286", "JFK", "x"]]
        priced: list[object] = [None] * 5
        priced[4] = [[_explore_priced("/m/0pmp2", "YQB")]]

        def chunk(rows: list[object]) -> str:
            raw = json.dumps(rows, separators=(",", ":"))
            return f"{len(raw)}\n{raw}"

        leading = chunk(
            [
                ["other", None],
                ["wrb.fr", None, json.dumps(main, separators=(",", ":"))],
            ]
        )
        decoded = chunk([["wrb.fr", None, priced]])
        body = ")]}'\n\n" + leading + "\n" + decoded
        page = parse_explore_catalog(body, origins=frozenset({"JFK"}))
        self.assertEqual(
            page.places,
            (CompactExplorePlace(iata="YQB", city="Quebec City", country="Canada"),),
        )

    def test_html_without_a_catalog_is_drift_and_an_interstitial_is_a_block(self):
        source = PublicGoogleFlightsHttpSource(currency="USD", client=object())
        shell = (
            "<!doctype html><html><script>"
            "AF_initDataCallback({key:'ds:1',data:[1]});</script></html>"
        )
        source._explore_page = lambda url: [(_explore_post(), shell)]
        with self.assertRaises(GoogleFlightsMarkupError) as drift:
            source.fetch_explore("JFK", date(2026, 11, 14))
        self.assertIn("wrb.fr", str(drift.exception))
        consent = "<html><a href='https://consent.google.com/ml'>consent</a></html>"
        source._explore_page = lambda url: [(_explore_post(), consent)]
        with self.assertRaises(GoogleFlightsBlocked) as blocked:
            source.fetch_explore("JFK", date(2026, 11, 14))
        self.assertIn("consent.google", str(blocked.exception))
        self.assertIsNone(blocked.exception.status)


class MetroExploreTests(unittest.TestCase):
    def test_a_metro_origin_merges_the_cheapest_fare_and_names_the_airport(self):
        class Source:
            def __init__(self) -> None:
                self.origins: list[str] = []

            def fetch_explore(self, origin, departure_date, **kwargs):
                self.origins.append(origin)
                if origin == "MXP":
                    return (CompactExplorePlace("FCO", "Rome", "Italy"),)
                if origin == "LIN":
                    return (
                        CompactExplorePlace("FCO", "Rome", "Italy"),
                        CompactExplorePlace("NAP", "Naples", "Italy"),
                    )
                return (CompactExplorePlace("NAP", "Naples", "Italy"),)

            def fetch(self, query: FlightQuery):
                fares = {
                    ("MXP", "FCO"): "€90",
                    ("LIN", "FCO"): "€70",
                    ("LIN", "NAP"): "€110",
                    ("BGY", "NAP"): "€40",
                }
                return (_card(price=fares[(query.origin, query.destination)]),)

            def close(self) -> None:
                pass

        source = Source()
        report = search_explore(
            "MIL", date(2026, 12, 1), days=31, top=5, currency="EUR", source=source
        )
        self.assertEqual(source.origins, ["MXP", "LIN", "BGY"])
        self.assertEqual(report.origin, "MIL")
        self.assertEqual(report.currency, "EUR")
        self.assertEqual(report.nearby_label, "metro MIL")
        by_iata = {row.iata: row for row in report.destinations}
        self.assertEqual(by_iata["FCO"].price, 70.0)
        self.assertEqual(by_iata["FCO"].origin_airport, "LIN")
        self.assertEqual(by_iata["NAP"].price, 40.0)
        self.assertEqual(by_iata["NAP"].origin_airport, "BGY")

    def test_an_unpriced_member_keeps_a_month_not_loaded_row(self) -> None:
        class Source:
            def fetch_explore(self, origin, departure_date, **kwargs):
                return (CompactExplorePlace("FCO", "Rome", "Italy"),)

            def fetch(self, query: FlightQuery):
                if query.origin == "BGY":
                    return (_card(price=""),)
                raise NoFlightsFound()

            def close(self) -> None:
                return None

        report = search_explore(
            "MIL", date(2026, 12, 1), days=31, top=5, currency="EUR", source=Source()
        )
        fco = next(row for row in report.destinations if row.iata == "FCO")
        self.assertIsNone(fco.price)
        self.assertEqual(fco.empty_reason, "not_loaded")
        self.assertEqual(fco.shopped_date, "2026-12-01")

    def test_a_metro_search_stops_when_a_member_is_rate_limited(self):
        class Source:
            def __init__(self) -> None:
                self.origins: list[str] = []

            def fetch_explore(self, origin, departure_date, **kwargs):
                self.origins.append(origin)
                if origin == "LIN":
                    raise GoogleFlightsBlocked("rate limited", status=429)
                return (CompactExplorePlace("FCO", "Rome", "Italy"),)

            def fetch(self, query: FlightQuery):
                return (_card(price="€80"),)

            def close(self) -> None:
                pass

        source = Source()
        report = search_explore("MIL", date(2026, 12, 1), days=7, currency="EUR", source=source)
        self.assertEqual(source.origins, ["MXP", "LIN"])
        self.assertEqual(report.error.code, SearchErrorCode.BLOCKED)
        self.assertTrue(report.error.rate_limited)
        self.assertEqual([row.iata for row in report.destinations], ["FCO"])
        self.assertIn("BGY", report.coverage.unsearched or "")

    def test_nearby_with_a_metro_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "metro"):
            search_explore(
                "MIL",
                date(2026, 12, 1),
                nearby=True,
                currency="EUR",
                source=FakeExploreSource(()),
            )


class ExploreTopClampTests(unittest.TestCase):
    def test_top_above_30_is_clamped_and_named(self):
        codes = (
            "LHR",
            "CDG",
            "FRA",
            "AMS",
            "FCO",
            "MAD",
            "LIS",
            "BCN",
            "MUC",
            "ZRH",
            "VIE",
            "CPH",
            "OSL",
            "HEL",
            "DUB",
            "BRU",
            "WAW",
            "PRG",
            "BUD",
            "ATH",
            "IST",
            "DXB",
            "DOH",
            "SIN",
            "HND",
            "NRT",
            "ICN",
            "SYD",
            "LAX",
            "SFO",
            "ORD",
        )
        places = tuple(CompactExplorePlace(code, "City", "Country") for code in codes)
        source = FakeExploreSource(places, prices={"LHR": (_card(price="€40"),)})
        report = search_explore(
            "JFK", date(2026, 12, 1), days=1, top=40, currency="USD", source=source
        )
        self.assertEqual(len(source.fetched_queries), MAX_EXPLORE_TOP)
        self.assertEqual(report.warnings, ("top 40 is above 30; clamped to 30",))
        stamped = stamp_search(report.to_dict())
        self.assertEqual(stamped["warnings"], ["top 40 is above 30; clamped to 30"])
        self.assertEqual(stamped["status"], "ok")

    def test_top_must_still_be_positive(self):
        with self.assertRaisesRegex(ValueError, "positive"):
            search_explore(
                "JFK", date(2026, 12, 1), top=0, currency="USD", source=FakeExploreSource(())
            )


class ExploreWindowMissTests(unittest.TestCase):
    def _source(self) -> FakeExploreSource:
        class Source(FakeExploreSource):
            def fetch(self, query: FlightQuery):
                self.fetched_queries.append(query)
                if query.destination == "ZAD":
                    raise NoFlightsFound()
                return self.prices.get(query.destination, ())

        return Source(
            (
                CompactExplorePlace("OPO", "Porto", "Portugal"),
                CompactExplorePlace("ZAD", "Zadar", "Croatia"),
            ),
            prices={"OPO": (_card(price="€80"),)},
        )

    def test_a_month_window_does_not_call_one_empty_date_no_results(self):
        report = search_explore(
            "BRU",
            date(2026, 12, 1),
            days=31,
            top=2,
            currency="EUR",
            source=self._source(),
        )
        by_iata = {row.iata: row for row in report.destinations}
        self.assertEqual(by_iata["OPO"].price, 80.0)
        self.assertIsNone(by_iata["ZAD"].price)
        self.assertEqual(by_iata["ZAD"].empty_reason, "not_loaded")
        self.assertEqual(by_iata["ZAD"].shopped_date, "2026-12-01")
        self.assertEqual(report.pricing_errors, ())
        stamped = stamp_search(report.to_dict())
        self.assertEqual(stamped["status"], "ok")
        self.assertIsNone(stamped["empty_reason"])
        self.assertNotEqual(stamped["empty_reason"], "provider_empty")
        self.assertIsNone(stamped["error_code"])

    def test_a_month_with_only_empty_shops_is_not_provider_empty(self):
        source = FakeExploreSource((CompactExplorePlace("ZAD", "Zadar", "Croatia"),))

        def fetch(query: FlightQuery):
            source.fetched_queries.append(query)
            raise NoFlightsFound()

        source.fetch = fetch
        report = search_explore(
            "BRU", date(2026, 12, 1), days=31, top=1, currency="EUR", source=source
        )
        self.assertEqual(report.destinations[0].empty_reason, "not_loaded")
        self.assertEqual(report.destinations[0].shopped_date, "2026-12-01")
        self.assertEqual(report.pricing_errors, ())
        stamped = stamp_search(report.to_dict())
        self.assertEqual(stamped["empty_reason"], "not_loaded")
        self.assertNotEqual(stamped["empty_reason"], "provider_empty")
        self.assertNotEqual(stamped.get("error_code"), "no_results")

    def test_a_one_day_window_still_records_no_results(self):
        report = search_explore(
            "BRU",
            date(2026, 12, 1),
            days=1,
            top=2,
            currency="EUR",
            source=self._source(),
        )
        self.assertEqual(len(report.pricing_errors), 1)
        self.assertEqual(report.pricing_errors[0].error.code, SearchErrorCode.NO_RESULTS)
        zad = next(row for row in report.destinations if row.iata == "ZAD")
        self.assertIsNone(zad.empty_reason)


if __name__ == "__main__":
    unittest.main()
