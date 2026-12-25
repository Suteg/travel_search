from __future__ import annotations

import _isolate  # noqa: F401
import json
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from viajante.flights import resolve_fetch_mode, validate_flight_search_args
from viajante.google_flights import GoogleFlightsBlocked, GoogleFlightsMarkupError
from viajante.google_flights_detail import GoogleFlightsSource
from viajante.models import FlightQuery, RoundTrip

OUT = date(2026, 11, 10)
BACK = date(2026, 11, 14)


def _occupancy(adults=2, lap=1):
    controls = {
        "Number of adult passengers": adults,
        "Number of children aged 2 to 11": 0,
        "Number of infants in their own seat": 0,
        "Number of infants on lap": lap,
    }
    return "".join(
        f'<div aria-label="{label}" aria-valuenow="{count}"></div>'
        for label, count in controls.items()
    )


def _itinerary(org, dst, cc, num, day, dep, arr, price):
    leg = [None] * 23
    leg[3], leg[6] = org, dst
    leg[8], leg[10] = dep, arr
    leg[20] = [day.year, day.month, day.day]
    leg[22] = [cc, num, None, "Carrier"]
    flight = [cc, ["Carrier"], [leg], org, None, dep, dst, None, arr, 60]
    return [flight, [[None, price], "tok"]]


def _board(rows, *, adults=2, lap=1):
    """Full browser page: occupancy controls, ds:1 JSON, DOM click rows."""
    items = "".join(
        f'<li><div class="YMlIz FpEdX">€{price}</div>'
        f'<span class="mv1WYe"><div>{dep[0] % 12 or 12}:{dep[1]:02d} '
        f'{"AM" if dep[0] < 12 else "PM"}</div></span>'
        f'<span class="mv1WYe"><div>arr</div></span>'
        f'<div class="Ak5kof"><div>1 hr</div></div>'
        f'<div class="BbR8Ec"><span class="ogfYpf">Nonstop</span></div>'
        f'<div class="sSHqwe tPgKwe ogfYpf"><span>Carrier</span></div>'
        f'<div data-travelimpactmodelwebsiteurl="https://x/{org}-{dst}-{cc}-{num}-{day:%Y%m%d}">'
        f"</div></li>"
        for org, dst, cc, num, day, dep, arr, price in rows
    )
    data = [
        None,
        None,
        [[_itinerary(*row) for row in rows], None, False],
        [[], 0, False],
    ]
    script = f"AF_initDataCallback({{key:'ds:1',data:{json.dumps(data)}}});"
    return (
        f"<html><body>{_occupancy(adults, lap)}"
        f'<script class="ds:1">{script}</script>'
        f'<div role="main"><div jsname="IWWDBc"><ul class="Rk10dc">{items}</ul></div></div>'
        "</body></html>"
    )


class _Row:
    def __init__(self, page):
        self._page = page
        self._index = 0

    @property
    def first(self):
        return self

    def nth(self, index):
        self._index = index
        return self

    def wait_for(self, **_):
        return None

    def click(self, **_):
        self._page.clicks += 1
        self._page.step = min(self._page.step + 1, len(self._page._boards) - 1)


class _Page:
    def __init__(self, boards):
        self._boards = list(boards)
        self.step = 0
        self.clicks = 0
        self.url = "https://www.google.com/travel/flights?tfs=x"

    def goto(self, url, **_):
        self.url = url
        self.step = 0

    def locator(self, selector):
        return _Row(self)

    def evaluate(self, script, arg=None):
        if "querySelector('h3')" in script:
            return f"step:{self.step}"
        if "Where from" in script:
            return False
        return self._boards[self.step]

    def wait_for_function(self, _script, **_):
        return None

    def close(self):
        return None


class _Session:
    def __init__(self, page):
        self._page = page

    def new_page(self):
        return self._page

    def reset(self):
        return None

    def close(self):
        return None


def _source(page):
    return GoogleFlightsSource(
        Path("."), session=_Session(page), currency="EUR", browser_json=True
    )  # type: ignore[arg-type]


class BrowserFetchTests(unittest.TestCase):
    def test_fetch_mode_browser_resolves_and_validates(self):
        self.assertEqual(resolve_fetch_mode("browser"), "browser")
        validate_flight_search_args(top=3, sort="ranked", fetch="browser")

    def test_round_trip_clicks_outbound_and_prices_from_return_board(self):
        first = _board([("TLL", "HEL", "AY", "1028", OUT, [21, 10], [21, 45], 297)])
        last = _board([("HEL", "TLL", "AY", "1019", BACK, [11, 0], [11, 30], 297)])
        page = _Page([first, last])
        trip = RoundTrip("TLL", "HEL", OUT, BACK, adults=2, infants_on_lap=1)
        cards = _source(page).fetch(trip)
        self.assertEqual(page.clicks, 1)
        self.assertEqual(
            [(c.price, c.flight_numbers) for c in cards], [("€297", ("AY1028", "AY1019"))]
        )
        self.assertEqual(len(cards[0].legs), 2)

    def test_duplicate_outbound_rows_best_and_other_sections(self):
        row = ("TLL", "HEL", "AY", "1028", OUT, [21, 10], [21, 45], 297)
        first = _board([row, row])  # same journey in Best and Other
        last = _board([("HEL", "TLL", "AY", "1019", BACK, [11, 0], [11, 30], 297)])
        page = _Page([first, last])
        trip = RoundTrip("TLL", "HEL", OUT, BACK, adults=2, infants_on_lap=1)
        cards = _source(page).fetch(trip)
        self.assertTrue(cards)
        self.assertEqual(cards[0].price, "€297")

    def test_outbound_candidates_bounded_to_eight_clicks(self):
        rows = [
            ("TLL", "HEL", "AY", str(1000 + i), OUT, [8 + i, 0], [8 + i, 35], 200 + i)
            for i in range(10)
        ]
        first = _board(rows)
        last = _board([("HEL", "TLL", "AY", "1019", BACK, [11, 0], [11, 30], 297)])
        page = _Page([first, last])
        trip = RoundTrip("TLL", "HEL", OUT, BACK, adults=2, infants_on_lap=1)
        cards = _source(page).fetch(trip)
        self.assertEqual(page.clicks, 8)
        self.assertTrue(cards)

    def test_occupancy_mismatch_fails_closed(self):
        board = _board(
            [("TLL", "HEL", "AY", "1028", OUT, [21, 10], [21, 45], 297)], lap=0
        )
        trip = FlightQuery("TLL", "HEL", OUT, adults=2, infants_on_lap=1)
        with self.assertRaises(GoogleFlightsMarkupError):
            _source(_Page([board])).fetch(trip)

    def test_one_way_reads_ds1_json(self):
        board = _board([("TLL", "HEL", "AY", "1028", OUT, [21, 10], [21, 45], 150)])
        trip = FlightQuery("TLL", "HEL", OUT, adults=2, infants_on_lap=1)
        cards = _source(_Page([board])).fetch(trip)
        self.assertEqual([(c.price, c.flight_numbers) for c in cards], [("€150", ("AY1028",))])

    def test_recorded_cooldown_blocks_before_any_send(self):
        trip = RoundTrip("TLL", "HEL", OUT, BACK, adults=2, infants_on_lap=1)
        page = _Page([_board([])])
        with patch(
            "viajante.google_flights_detail.rate_limit_status",
            return_value={"at": 9999999000.0, "until": 9999999999.0, "basis": "http_429"},
        ):
            with self.assertRaises(GoogleFlightsBlocked) as ctx:
                _source(page).fetch(trip)
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(page.clicks, 0)


if __name__ == "__main__":
    unittest.main()
