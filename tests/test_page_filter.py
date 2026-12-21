"""The streaming page filter drops only what no check reads. Offline."""

from __future__ import annotations

import _isolate  # noqa: F401
import asyncio
import unittest
from types import SimpleNamespace

from test_google_flights_public import OUT, _itinerary_row, _results_page
from viajante.google_flights import (
    HOTELS_PAGE_URL,
    SEARCH_URL,
    ChromeSweepClient,
    SweepHttpResponse,
)
from viajante.google_flights_public import PublicGoogleFlightsHttpSource
from viajante.models import FlightQuery
from viajante.page_filter import _CARD_BYTES, _DRAIN_BYTES, PageFilter, filter_page

CARD = b"<li class=c><div jsdata=x>" + b"<span>7:25 PM</span>" * 300 + b"</div></li>"
STYLE = b"<style nonce=n>" + b".a{color:red}" * 200 + b"</style>"
SCRIPT = b"<script nonce=n>window.x=1;</script>"


def _streamed(body: bytes, size: int) -> bytes:
    page = PageFilter()
    for start in range(0, len(body), size):
        assert page.feed(body[start : start + size]) == len(body[start : start + size])
    return page.result()


class PageFilterTests(unittest.TestCase):
    def test_styles_scripts_and_plain_cards_go_and_the_rest_stays(self) -> None:
        body = b"<html>" + STYLE + b"<p>a</p>" + SCRIPT + b"<ul>" + CARD * 3 + b"</ul>z</html>"
        self.assertEqual(filter_page(body), b"<html><p>a</p><ul></ul>z</html>")

    def test_anything_a_check_reads_is_kept(self) -> None:
        for marker in (
            b'<button aria-label="Currency EUR"></button>',
            b'<button aria-label=" Currency EUR"></button>',
            b'<button aria-label="Less emissions, Emissions, Selected"></button>',
            b'<div role="combobox">Economy</div>',
            b'<div role="heading">Prices are currently low</div>',
            b'<div aria-label="Number of adult passengers" aria-valuenow="1"></div>',
            b'<span aria-live="polite">1</span>',
            b'<input aria-label="Where from? " value="">',
            b"<div>Choose return</div>",
            b"<div>round trip</div>",
            b"<p>Our systems have detected unusual traffic</p>",
            b'<form action="/save"></form>',
            b'<script class="ds:1">AF_initDataCallback({});</script>',
            b"<script>AF_initDataCallback({key: 'ds:0'});</script>",
            b'<a href="https://www.google.com/sorry/index">x</a>',
        ):
            with self.subTest(marker=marker):
                card = CARD.replace(b"</div></li>", marker + b"</div></li>")
                self.assertIn(marker, filter_page(b"<ul>" + CARD + card + b"</ul>"))
        block = b"<script>document.write('unusual traffic')</script>"
        self.assertEqual(filter_page(block), block)

    def test_a_kept_item_still_loses_the_plain_cards_inside_it(self) -> None:
        body = b'<li><h2 role="heading">x</h2><ul>' + CARD + b"</ul></li>"
        self.assertEqual(filter_page(body), b'<li><h2 role="heading">x</h2><ul></ul></li>')

    def test_small_items_stay_so_header_text_is_unchanged(self) -> None:
        body = b"<ul><li>Tue, Feb 16</li><li>7:25 PM</li></ul>"
        self.assertLess(len(body), _CARD_BYTES)
        self.assertEqual(filter_page(body), body)

    def test_unclosed_elements_are_kept_except_css(self) -> None:
        self.assertEqual(filter_page(b"a<script>x"), b"a<script>x")
        self.assertEqual(filter_page(b"a" + CARD[:-5]), b"a" + CARD[:-5])
        self.assertEqual(filter_page(b"a<style>x"), b"a")

    def test_chunk_boundaries_do_not_change_the_page(self) -> None:
        unit = STYLE + SCRIPT + CARD + b'<b role="combobox">Economy</b><li>x</li>'
        small = filter_page(unit)
        for size in range(1, 40):
            self.assertEqual(_streamed(unit, size), small)
        body = unit * (3 * _DRAIN_BYTES // len(unit))
        whole = filter_page(body)
        self.assertEqual(whole, small * (len(body) // len(unit)))
        for size in (997, 11_003, _DRAIN_BYTES - 1, _DRAIN_BYTES + 5):
            self.assertEqual(_streamed(body, size), whole)

    def test_a_filtered_results_page_parses_like_the_whole_page(self) -> None:
        trip = FlightQuery("JFK", "LHR", OUT)
        page = _results_page([_itinerary_row("JFK", "LHR", h, 420 + h) for h in range(8, 12)])
        body = STYLE + SCRIPT + b"<ul>" + CARD * 50 + b"</ul>" + page.encode()
        source = PublicGoogleFlightsHttpSource(currency="USD", client=object())
        url = source._url(trip)

        def cards(data: bytes):
            return source._parse_response(SweepHttpResponse(200, data.decode(), url), url, trip)

        reduced = filter_page(body)
        self.assertLess(len(reduced), len(body) / 10)
        self.assertEqual(cards(reduced), cards(body))
        self.assertEqual(len(cards(reduced)), 4)


class ClientFilterTests(unittest.TestCase):
    def test_only_flight_and_hotel_result_pages_are_filtered(self) -> None:
        body = STYLE + b"<p>x</p>"
        calls = []

        class Session:
            async def get(self, url, *, timeout, allow_redirects, content_callback=None):
                calls.append(content_callback is not None)
                response = SimpleNamespace(url=url, content=b"" if content_callback else body)
                if content_callback:
                    content_callback(body)
                return response

        client = ChromeSweepClient.__new__(ChromeSweepClient)
        client._session = Session()
        flights = asyncio.run(client._get_page(SEARCH_URL + "?tfs=x", 1))
        hotels = asyncio.run(client._get_page(HOTELS_PAGE_URL + "?q=x", 1))
        other = asyncio.run(client._get_page("https://www.google.com/travel/explore?q=x", 1))
        self.assertEqual(flights.content, b"<p>x</p>")
        self.assertEqual(hotels.content, b"<p>x</p>")
        self.assertEqual(other.content, body)
        self.assertEqual(calls, [True, True, False])


if __name__ == "__main__":
    unittest.main()
