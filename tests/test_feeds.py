"""Offline tests: a feed gives route and date hints from home, and nothing else."""

from __future__ import annotations

import _isolate  # noqa: F401
import unittest
from datetime import date
from html import escape

from viajante.feeds import FeedError, check_feed_url, feed_hints, feed_label

HOMES = ("JFK", "EWR", "LGA", "LHR", "GRU")


def _feed(*titles: str) -> bytes:
    items = "".join(f"<item><title>{escape(t)}</title></item>" for t in titles)
    return f"<rss><channel>{items}</channel></rss>".encode()


def _one(title: str):
    _count, hints = feed_hints(_feed(title), HOMES)
    return hints[0] if hints else None


class FeedHintTests(unittest.TestCase):
    def test_routes_from_home_are_read_and_others_are_not(self) -> None:
        cases = {
            "New York to Tokyo, Japan for only $450 roundtrip": ("JFK", "NRT"),
            "NEW YORK TO LONDON FOR USD 299": ("JFK", "LHR"),
            "JFK-NRT $399": ("JFK", "NRT"),
            "Cheap flights to Miami from Sao Paulo": ("GRU", "MIA"),
            "Sydney to London for AUD 899": None,
            "New York to Newark": None,
            "Win a trip to paradise": None,
        }
        for title, route in cases.items():
            with self.subTest(title):
                hint = _one(title)
                self.assertEqual(hint and (hint.origins[0], hint.destinations[0]), route)

    def test_dates_are_kept_and_a_past_item_is_dropped(self) -> None:
        year = date.today().year + 1
        hint = _one(f"JFK-NRT 1 March {year} or {year}-03-04")
        assert hint is not None
        self.assertEqual(hint.dates, (date(year, 3, 1), date(year, 3, 4)))
        self.assertIsNone(_one(f"JFK-NRT 1 March {date.today().year}"))

    def test_a_body_that_is_not_a_plain_feed_is_refused(self) -> None:
        bomb = b'<!DOCTYPE rss [<!ENTITY a "aaaa">]><rss><channel>&a;</channel></rss>'
        for body in (b"<html><body/></html>", b"not xml", bomb):
            with self.subTest(body), self.assertRaises(FeedError):
                feed_hints(body, HOMES)

    def test_the_label_drops_tokens_and_only_http_is_accepted(self) -> None:
        self.assertEqual(
            feed_label("https://user:secret@example.com/deals.xml?token=abc"),
            "example.com/deals.xml",
        )
        with self.assertRaises(ValueError):
            check_feed_url("file:///etc/passwd")


if __name__ == "__main__":
    unittest.main()
