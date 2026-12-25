from __future__ import annotations

import _isolate  # noqa: F401
import json
import time
import unittest
from datetime import date, datetime
from pathlib import Path
from random import Random
from urllib.parse import parse_qs, unquote, urlparse

from viajante.google_flights import SWEEP_TRANSPORT_STATUS, SweepHttpResponse
from viajante.google_hotels import GoogleHotelsSource, build_applied_filters
from viajante.google_hotels_rpc import (
    EmptyHotelResults,
    HotelsParseMiss,
    HotelsRejected,
    build_hotels_inner,
    build_hotels_request,
    parse_hotels_page,
    parse_public_stay,
)
from viajante.google_hotels_url import hotel_navigation_params
from viajante.hotels import _run_search
from viajante.models import HotelQuery, HotelQuerySuccess, SearchErrorCode
from viajante.models_hotels import child_party_entry

QUERY = HotelQuery("Prague", date(2026, 12, 4), date(2026, 12, 7))


def _wrap_wrb(payload: object, *, rpc: str = "AtySUc") -> str:
    inner = json.dumps(payload, separators=(",", ":"))
    frame = json.dumps([["wrb.fr", rpc, inner, None, None, 1]], separators=(",", ":"))
    return ")]}'\n\n" + frame


def _hotel_record(
    *,
    title: str = "Plus Prague Hostel",
    nightly: str = "€14",
    stay_total: str = "€77",
    address: str | None = "Přívozní 1",
    rating: float | None = 4.0,
) -> list:
    streets = [[[address]]] if address else None
    rating_block = [[rating, 10]] if rating is not None else None
    return [
        None,
        title,
        [[50.1, 14.4], streets],
        None,
        None,
        None,
        [
            None,
            None,
            [
                None,
                [nightly, "€26", 13.67, None, 14],
                None,
                None,
                ["/travel/clk/hi?qid=tok"],
                None,
                None,
                None,
                [[2026, 12, 4], [2026, 12, 7], 3, None, 0],
                ["€41", stay_total],
            ],
        ],
        rating_block,
        None,
        "0xredacted",
        None,
        ["Simple dorms."],
        None,
        1,
        None,
        None,
        None,
        None,
        None,
        None,
        "ChgIredacted",
    ]


def _search_payload(*records: list) -> list:
    entries = [[8, {"397419284": [record]}] for record in records]
    return [
        [[[9, entries]]],
        [1, "Prague hotels"],
    ]


class HotelsEncodeTests(unittest.TestCase):
    def test_request_meta_tail_is_present(self) -> None:
        inner = build_hotels_inner(QUERY, currency="CZK")
        self.assertEqual(inner[0], "Prague hotels")
        self.assertEqual(inner[2], [1, None, None, None, None, None, 13, None, 0])
        self.assertEqual(inner[1][0], 1)
        self.assertIsNone(inner[1][1])
        self.assertEqual(inner[1][4][0][3], 1)
        self.assertEqual(inner[1][4][0][4], 3)
        self.assertEqual(inner[1][4][0][6], "CZK")
        self.assertEqual(inner[1][2][1][1][2], 3)

    def test_entire_home_asks_for_vacation_rentals(self) -> None:
        query = HotelQuery("Prague", date(2026, 12, 4), date(2026, 12, 7), entire_home=True)
        self.assertEqual(build_hotels_inner(query, currency="CZK")[1][0], 2)

    def test_non_default_adults_emit_an_extras_block(self) -> None:
        query = HotelQuery("Prague", date(2026, 12, 4), date(2026, 12, 7), adults=1)
        self.assertEqual(build_hotels_inner(query, currency="CZK")[1][1], [[[3]], 1])

    def test_rooms_change_the_occupancy_block(self) -> None:
        dates = (date(2026, 12, 4), date(2026, 12, 7))
        default = HotelQuery("Prague", *dates, adults=2, rooms=1)
        one_adult = HotelQuery("Prague", *dates, adults=1, rooms=1)
        two_rooms = HotelQuery("Prague", *dates, adults=2, rooms=2)
        four_rooms = HotelQuery("Prague", *dates, adults=2, rooms=4)
        self.assertIsNone(build_hotels_inner(default, currency="CZK")[1][1])
        self.assertEqual(build_hotels_inner(one_adult, currency="CZK")[1][1], [[[3]], 1])
        self.assertEqual(build_hotels_inner(two_rooms, currency="CZK")[1][1], [[[3], [3]], 2])
        self.assertEqual(build_hotels_inner(four_rooms, currency="CZK")[1][1], [[[3], [3]], 4])
        self.assertNotEqual(
            build_hotels_inner(two_rooms, currency="CZK")[1][1],
            build_hotels_inner(four_rooms, currency="CZK")[1][1],
        )
        self.assertNotEqual(
            build_hotels_inner(two_rooms, currency="CZK"),
            build_hotels_inner(four_rooms, currency="CZK"),
        )

    def test_child_party_entries_carry_exact_age(self) -> None:
        self.assertEqual(
            [child_party_entry(age) for age in (0, 1, 7, 12, 15, 17)],
            [(2, 0), (2, 1), (2, 7), (2, 12), (2, 15), (2, 17)],
        )
        for bad in (-1, 18, True, 1.5, "7"):
            with self.assertRaises(ValueError):
                child_party_entry(bad)  # type: ignore[arg-type]

    def test_children_emit_extras_even_with_default_adults_and_room(self) -> None:
        query = HotelQuery(
            "Prague", date(2026, 12, 4), date(2026, 12, 7), adults=2, rooms=1, child_ages=(1, 7, 15)
        )
        inner = build_hotels_inner(query, currency="EUR")
        self.assertEqual(inner[1][1], [[[3], [3], [2, 1], [2, 7], [2, 15]], 1])
        self.assertEqual(inner[1][2][1][5], [3])

    def test_child_ages_validation_and_dict(self) -> None:
        query = HotelQuery("Prague", date(2026, 12, 4), date(2026, 12, 7), child_ages=[1, 7])
        self.assertEqual(query.child_ages, (1, 7))
        self.assertEqual(query.to_dict()["child_ages"], [1, 7])
        for bad in ((-1,), (18,), (True,), ("7",), "7", 7):
            with self.assertRaises(ValueError):
                HotelQuery("Prague", date(2026, 12, 4), date(2026, 12, 7), child_ages=bad)  # type: ignore[arg-type]

    def test_ts_mirrors_child_entries_and_count(self) -> None:
        import base64

        def fields(data: bytes):
            out, i = [], 0
            while i < len(data):
                tag, shift = 0, 0
                while True:
                    tag |= (data[i] & 0x7F) << shift
                    i += 1
                    shift += 7
                    if not data[i - 1] & 0x80:
                        break
                number, wire = tag >> 3, tag & 7
                if wire == 0:
                    value, shift = 0, 0
                    while True:
                        value |= (data[i] & 0x7F) << shift
                        i += 1
                        shift += 7
                        if not data[i - 1] & 0x80:
                            break
                    out.append((number, value))
                else:
                    length, shift = 0, 0
                    while True:
                        length |= (data[i] & 0x7F) << shift
                        i += 1
                        shift += 7
                        if not data[i - 1] & 0x80:
                            break
                    out.append((number, data[i : i + length]))
                    i += length
            return out

        query = HotelQuery(
            "Prague", date(2026, 12, 4), date(2026, 12, 7), adults=2, child_ages=(1, 7)
        )
        params = parse_qs(hotel_navigation_params(query, currency="EUR", html_lang="en"))
        ts = base64.urlsafe_b64decode(params["ts"][0] + "=" * (-len(params["ts"][0]) % 4))
        context = fields(ts)
        party = fields(next(v for n, v in context if n == 2))
        entries = [fields(v) for n, v in party if n == 1]
        self.assertEqual(entries, [[(1, 3)], [(1, 3)], [(1, 2), (2, 1)], [(1, 2), (2, 7)]])
        self.assertIn((2, 1), party)  # rooms
        stay = fields(next(v for n, v in context if n == 3))
        inner = fields(next(v for n, v in stay if n == 2))
        self.assertEqual(fields(next(v for n, v in inner if n == 6)), [(2, 2)])

    def test_request_url_is_batchexecute_with_named_currency(self) -> None:
        url, body = build_hotels_request(QUERY, currency="CZK")
        parsed = urlparse(url)
        self.assertEqual(parsed.path, "/_/TravelFrontendUi/data/batchexecute")
        query = parse_qs(parsed.query)
        self.assertEqual(query["hl"], ["en"])
        self.assertEqual(query["curr"], ["CZK"])
        self.assertTrue(body.startswith("f.req="))
        envelope = json.loads(unquote(body[len("f.req=") :]))
        self.assertEqual(envelope[0][0][0], "AtySUc")


def _with_google_evidence(record: list) -> list:
    """Slots seen in a live AtySUc capture: type tags, class, occupancy echo, place, chips."""
    record = json.loads(json.dumps(record))
    record[2] += [None] * (32 - len(record[2]))
    record[2][31] = [[["gcid:hostel", True], ["gcid:hotel", False]]]
    record[3] = ["2-star hotel"]
    record[6][1] = record[6][1] or []
    stay = record[6][1]
    stay += [None] * (19 - len(stay))
    stay[13] = [5, None, 3]
    stay[16] = [[50.0, 14.3], [50.2, 14.6]]
    stay[18] = [None, "Prague", "0xredacted"]
    record[10] = [None, None, None, ["Essential info", [["Entire apartment"], ["Sleeps 5"]]]]
    return record


class HotelsEvidenceTests(unittest.TestCase):
    def test_page_carries_type_class_occupancy_and_resolved_place(self) -> None:
        body = _wrap_wrb(_search_payload(_with_google_evidence(_hotel_record())))
        page = parse_hotels_page(body)
        card = page.cards[0]
        self.assertEqual(card.place_types, ("hostel",))
        self.assertEqual(card.class_label, "2-star hotel")
        self.assertEqual(card.priced_adults, 5)
        self.assertEqual(page.resolved_place, "Prague")
        self.assertEqual(page.place_bounds, (50.0, 14.3, 50.2, 14.6))
        self.assertIn("Sleeps 5", card.details)

    def test_missing_slots_stay_none_not_guessed(self) -> None:
        page = parse_hotels_page(_wrap_wrb(_search_payload(_hotel_record())))
        card = page.cards[0]
        self.assertEqual(card.place_types, ())
        self.assertIsNone(card.class_label)
        self.assertIsNone(card.priced_adults)
        self.assertEqual(card.photos, ())
        self.assertIsNone(page.resolved_place)
        self.assertIsNone(page.place_bounds)


class HotelsParseTests(unittest.TestCase):
    def test_fixture_uses_the_stay_total_not_the_nightly(self) -> None:
        body = _wrap_wrb(_search_payload(_hotel_record()))
        cards = parse_hotels_page(body).cards
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].title, "Plus Prague Hostel")
        self.assertEqual(cards[0].total_price, "€77")
        self.assertNotEqual(cards[0].total_price, "€14")
        self.assertEqual(cards[0].address, "Přívozní 1")
        self.assertEqual(cards[0].rating, "4")
        self.assertEqual(cards[0].link, "https://www.google.com/travel/hotels/entity/ChgIredacted")

    def test_card_carries_owned_coordinates_and_review_count(self) -> None:
        card = parse_hotels_page(_wrap_wrb(_search_payload(_hotel_record()))).cards[0]
        self.assertEqual((card.latitude, card.longitude, card.review_count), (50.1, 14.4, 10))

    def test_card_keeps_the_first_google_photo(self) -> None:
        # Live shape (London capture): record[5][1] is [[_, [url, ...]], ...].
        lh3 = "https://lh3.googleusercontent.com/grass-cs/p{}=s287-w287-h192-n-k-no-v1"
        record = _hotel_record()
        record[5] = [
            None,
            [
                [None, [lh3.format(1)]],
                [None, ["https://evil.example/p.jpg"]],
                [None, None],
                [None, [lh3.format(2)]],
                [None, [lh3.format(1)]],
                [None, [lh3.format(3)]],
                [None, [lh3.format(4)]],
            ],
        ]
        body = _wrap_wrb(_search_payload(record))
        card = parse_hotels_page(body).cards[0]
        self.assertEqual(card.photos, (lh3.format(1),))
        client = _ScriptedHotelClient([SweepHttpResponse(200, body, "https://www.google.com/")] * 2)
        report = _run_search(
            (QUERY,),
            top=1,
            source=GoogleHotelsSource(client=client, currency="EUR"),
            sleep=lambda _: None,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10),
            provider="google-hotels",
            currency="EUR",
        )
        self.assertEqual(report.to_dict()["queries"][0]["offers"][0]["photos"], list(card.photos))

    def test_missing_stay_total_is_a_parse_miss(self) -> None:
        record = _hotel_record()
        record[6][2][9] = None
        with self.assertRaises(HotelsParseMiss):
            parse_hotels_page(_wrap_wrb(_search_payload(record)))

    def test_single_element_stay_total_slot_parses(self) -> None:
        record = _hotel_record()
        record[6][2][9] = ["€71"]
        cards = parse_hotels_page(_wrap_wrb(_search_payload(record))).cards
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].total_price, "€71")

    def test_pair_slot_with_missing_total_does_not_fall_back(self) -> None:
        for slot in (["€14", None], ["€14", ""]):
            with self.subTest(slot=slot):
                record = _hotel_record()
                record[6][2][9] = slot
                with self.assertRaises(HotelsParseMiss):
                    parse_hotels_page(_wrap_wrb(_search_payload(record)))

    def test_search_echo_without_hotels_is_empty(self) -> None:
        with self.assertRaises(EmptyHotelResults):
            parse_hotels_page(_wrap_wrb([[[[9, []]]], [1, "Prague hotels"]]))

    def test_null_wrb_payload_is_rejected(self) -> None:
        frame = json.dumps([["wrb.fr", "AtySUc", None, None, None, 1]], separators=(",", ":"))
        with self.assertRaises(HotelsRejected):
            parse_hotels_page(")]}'\n\n" + frame)

    def test_unknown_shell_is_a_parse_miss(self) -> None:
        with self.assertRaises(HotelsParseMiss):
            parse_hotels_page(_wrap_wrb(["not", "hotels"]))

    def test_dict_shaped_slot_is_a_parse_miss_not_an_uncaught_keyerror(self) -> None:
        for mutate in (
            lambda record: record.__setitem__(6, {"unexpected": "shape"}),
            lambda record: record[6].__setitem__(2, {"unexpected": "shape"}),
        ):
            with self.subTest(mutate=mutate):
                record = _hotel_record()
                mutate(record)
                with self.assertRaises(HotelsParseMiss):
                    parse_hotels_page(_wrap_wrb(_search_payload(record)))

    def test_closed_title_is_not_a_property(self) -> None:
        body = _wrap_wrb(
            _search_payload(
                _hotel_record(title="closed", stay_total="€122"),
                _hotel_record(title="Plus Prague Hostel", stay_total="€95"),
            )
        )
        cards = parse_hotels_page(body).cards
        self.assertEqual([card.title for card in cards], ["Plus Prague Hostel"])


class _ScriptedHotelClient:
    def __init__(self, replies: list[object]) -> None:
        self._replies = list(replies)
        self.posts: list[str] = []

    def post(
        self,
        url: str,
        *,
        data: str,
        headers: object,
        timeout: float,
    ) -> SweepHttpResponse:
        del data, headers, timeout
        self.posts.append(url)
        reply = self._replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        if not isinstance(reply, SweepHttpResponse):
            raise TypeError(f"unexpected scripted hotel reply: {type(reply)!r}")
        return reply

    def get(self, url: str, *, timeout: float) -> SweepHttpResponse:
        raise AssertionError("Google Hotels sweep posts only")

    def close(self) -> None:
        return None


class _TransportDownClient:
    """Multiplexed transport whose every request raises before a response."""

    def __init__(self) -> None:
        self.post_many_calls = 0
        self.posts = 0

    def post_many(self, jobs, *, timeout: float) -> list[SweepHttpResponse]:
        self.post_many_calls += 1
        self.posts += len(jobs)
        return [SweepHttpResponse(SWEEP_TRANSPORT_STATUS, "ConnectError: reset") for _ in jobs]

    def post(self, url: str, *, data: str, headers: object, timeout: float):
        raise AssertionError("a multiplexed search must not fall back to single posts")

    def get(self, url: str, *, timeout: float) -> SweepHttpResponse:
        raise AssertionError("Google Hotels sweep posts only")

    def close(self) -> None:
        return None


class PublicStayTests(unittest.TestCase):
    def page(self, query, *, currency="EUR", change=None):
        params = build_hotels_inner(query, currency=currency)[1]
        from viajante.google_hotels_rpc import party_entries

        params[1] = [party_entries(query), query.rooms]
        record = _hotel_record()
        record[6][2].extend([None] * 5 + [currency])
        if change:
            record[6][2][change[0]] = change[1]
        data = _search_payload(record)
        data[1] = [params, "Prague vacation rentals" if query.entire_home else "Prague hotels"]
        return "<script>AF_initDataCallback({key:'ds:0',data:" + json.dumps(data) + "});</script>"

    def test_echo_checks_dates_currency_rooms_and_filters(self):
        from dataclasses import replace

        party = replace(QUERY, adults=6, rooms=2)
        html = self.page(party)
        page = parse_public_stay(html, party, "EUR")
        self.assertEqual(page.cards[0].total_price, "€77")
        for changed in (
            QUERY,
            replace(party, rooms=1),
            replace(party, free_cancellation=False),
            replace(party, entire_home=True),
            replace(party, check_out=date(2026, 12, 8)),
        ):
            with self.assertRaises(HotelsParseMiss):
                parse_public_stay(html, changed, "EUR")
        with self.assertRaises(HotelsParseMiss):
            parse_public_stay(html, party, "USD")
        for index, value in [(15, "USD"), (8, [])]:
            bad = self.page(party, change=(index, value))
            with self.assertRaises(HotelsParseMiss):
                parse_public_stay(bad, party, "EUR")

    def test_echo_checks_children_and_child_count(self):
        from dataclasses import replace

        party = replace(QUERY, child_ages=(1, 7))
        html = self.page(party)
        self.assertEqual(len(parse_public_stay(html, party, "EUR").cards), 1)
        for changed in (
            QUERY,
            replace(party, child_ages=(7,)),
            replace(party, child_ages=(1, 9)),  # exact ages are echoed, so 9 is not 7
        ):
            with self.assertRaises(HotelsParseMiss):
                parse_public_stay(html, changed, "EUR")
        # A page echoing the party but not the child count in the dates slot drifts.
        data = json.loads(html.split("data:", 1)[1].rsplit("});", 1)[0])
        data[1][0][2][1][5] = [0]
        bad = "<script>AF_initDataCallback({key:'ds:0',data:" + json.dumps(data) + "});</script>"
        with self.assertRaises(HotelsParseMiss):
            parse_public_stay(bad, party, "EUR")

    def test_hyphens_can_be_spaces_but_a_different_place_is_not_an_echo(self):
        from dataclasses import replace

        q = replace(QUERY, location="Saint-Lary-Soulan")
        html = self.page(q).replace("Prague hotels", "Saint Lary Soulan hotels")
        self.assertEqual(len(parse_public_stay(html, q, "EUR").cards), 1)
        with self.assertRaises(HotelsParseMiss):
            parse_public_stay(html.replace("Soulan", "Other"), q, "EUR")

    def test_public_page_get_and_rental_query(self):
        from dataclasses import replace
        from unittest.mock import Mock

        q = replace(QUERY, entire_home=True)
        client = Mock()
        client.get.return_value = SweepHttpResponse(200, self.page(q))
        result = GoogleHotelsSource(client=client, currency="EUR", public_page=True).fetch(
            q, build_applied_filters(q, currency="EUR"), 24
        )
        self.assertEqual(len(result.cards), 1)
        self.assertIn("Prague+vacation+rentals", client.get.call_args.args[0])
        client.post.assert_not_called()


class GoogleHotelsFetchTests(unittest.TestCase):
    def test_concurrent_forbidden_does_not_hide_sibling_rate_limit(self) -> None:
        url = "https://www.google.com/travel/search"
        until = time.time() + 120
        rated = HotelQuery("Prague", date(2099, 12, 4), date(2099, 12, 7), min_rating=4.5)

        class Batched:
            def __init__(self, first):
                self.first = first

            def post_many(self, jobs, *, timeout):
                blocked = SweepHttpResponse(429, "", url, rate_limit="wait", retry_until=until)
                forbidden = SweepHttpResponse(403, "", url)
                return [blocked, forbidden] if self.first else [forbidden, blocked]

        for first in (True, False):
            with self.subTest(rate_limit_first=first):
                report = _run_search(
                    (rated,),
                    top=1,
                    source=GoogleHotelsSource(client=Batched(first), currency="EUR"),
                    sleep=lambda _: None,
                    random_gen=Random(0),
                    now=lambda: datetime(2026, 8, 10),
                    provider="google-hotels",
                    currency="EUR",
                )
                self.assertTrue(report.queries[0].error.rate_limited)
                self.assertEqual(report.queries[0].error.retry_until, until)

    def test_block_during_replay_is_not_hidden_by_a_transient_sibling(self) -> None:
        url = "https://www.google.com/travel/search"
        until = time.time() + 120
        rated = HotelQuery("Prague", date(2099, 12, 4), date(2099, 12, 7), min_rating=4.5)

        class Batched:
            def __init__(self):
                self.calls = 0

            def post_many(self, jobs, *, timeout):
                self.calls += 1
                second = (
                    SweepHttpResponse(500, "", url)
                    if self.calls == 1
                    else SweepHttpResponse(429, "", url, rate_limit="wait", retry_until=until)
                )
                return [SweepHttpResponse(500, "", url), second]

        client = Batched()
        report = _run_search(
            (rated,),
            top=1,
            source=GoogleHotelsSource(client=client, currency="EUR"),
            sleep=lambda _: None,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10),
            provider="google-hotels",
            currency="EUR",
        )
        self.assertEqual(client.calls, 2)
        error = report.queries[0].error
        self.assertTrue(error.rate_limited)
        self.assertEqual(error.retry_until, until)

    def test_unsent_primary_keeps_the_sibling_block_expiry(self) -> None:
        url = "https://www.google.com/travel/search"
        until = time.time() + 120
        rated = HotelQuery("Prague", date(2099, 12, 4), date(2099, 12, 7), min_rating=4.5)

        class Batched:
            def post_many(self, jobs, *, timeout):
                return [
                    SweepHttpResponse(
                        0, "Not sent.", url, request_sent=False, attempts=0, stopped=True
                    ),
                    SweepHttpResponse(429, "", url, rate_limit="wait", retry_until=until),
                ]

        report = _run_search(
            (rated,),
            top=1,
            source=GoogleHotelsSource(client=Batched(), currency="EUR"),
            sleep=lambda _: None,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10),
            provider="google-hotels",
            currency="EUR",
        )
        error = report.queries[0].error
        self.assertTrue(error.rate_limited)
        self.assertEqual(error.retry_until, until)
        self.assertTrue(error.message.startswith("Not sent."))

    def test_a_block_stops_serial_dispatch_and_transient_sibling_replay(self) -> None:
        url = "https://www.google.com/travel/search"
        rated = HotelQuery("Prague", date(2099, 12, 4), date(2099, 12, 7), min_rating=4.5)

        class Serial:
            def __init__(self):
                self.calls = 0

            def post(self, *args, **kwargs):
                self.calls += 1
                return SweepHttpResponse(429, "", url)

        class Batched:
            def __init__(self):
                self.calls = 0

            def post_many(self, jobs, *, timeout):
                self.calls += 1
                return [SweepHttpResponse(500, "", url), SweepHttpResponse(429, "", url)]

        for client in (Serial(), Batched()):
            with self.subTest(client=type(client).__name__):
                report = _run_search(
                    (rated,),
                    top=1,
                    source=GoogleHotelsSource(client=client, currency="EUR"),
                    sleep=lambda _: None,
                    random_gen=Random(0),
                    now=lambda: datetime(2026, 8, 10),
                    provider="google-hotels",
                    currency="EUR",
                )
                self.assertEqual(client.calls, 1)
                self.assertEqual(report.queries[0].error.code, SearchErrorCode.BLOCKED)
                self.assertTrue(report.queries[0].error.rate_limited)

    def test_unadvised_rpc_13_is_a_block_not_a_parse_error(self) -> None:
        body = ')]}\'\n\n[["wrb.fr",null,null,null,null,[13],"generic"]]'
        client = _ScriptedHotelClient([SweepHttpResponse(200, body, "https://www.google.com/")])
        report = _run_search(
            (QUERY,),
            top=1,
            source=GoogleHotelsSource(client=client, currency="EUR"),
            sleep=lambda _: None,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10),
            provider="google-hotels",
            currency="EUR",
        )
        error = report.queries[0].error
        self.assertEqual(error.code, SearchErrorCode.BLOCKED)
        self.assertTrue(error.rate_limited)
        self.assertIsNone(error.retry_until)

    def test_failed_relevance_transport_keeps_primary_cards_and_marks_partial(self):
        from viajante.envelope import stamp_search
        from viajante.evidence import failure_codes

        url = "https://www.google.com/travel/search"
        body = _wrap_wrb(_search_payload(_hotel_record(title="Good", rating=4.6)))
        rated = HotelQuery("Prague", date(2099, 12, 4), date(2099, 12, 7), min_rating=4.5)
        for message, timed_out in (("ConnectionError: reset", False), ("Timeout: timed out", True)):
            with self.subTest(message=message):
                client = _ScriptedHotelClient(
                    [
                        SweepHttpResponse(200, body, url),
                        SweepHttpResponse(SWEEP_TRANSPORT_STATUS, message, url),
                        SweepHttpResponse(SWEEP_TRANSPORT_STATUS, message, url),
                    ]
                )
                sleeps = []
                report = _run_search(
                    (rated,),
                    top=1,
                    source=GoogleHotelsSource(client=client, currency="EUR"),
                    sleep=sleeps.append,
                    random_gen=Random(0),
                    now=lambda: datetime(2026, 8, 10),
                    provider="google-hotels",
                    currency="EUR",
                )
                result = report.queries[0]
                self.assertIsInstance(result, HotelQuerySuccess)
                self.assertEqual([offer.title for offer in result.offers], ["Good"])
                self.assertEqual(len(client.posts), 3)
                self.assertEqual(sleeps, [])
                payload = stamp_search(dict(report.to_dict()))
                self.assertEqual((payload["status"], payload["completeness"]), ("ok", "partial"))
                self.assertEqual(payload["coverage"]["stopping_reason"], "additional_page_failed")
                self.assertEqual(failure_codes(payload), ["fetch_failed"])
                self.assertEqual(result.page_errors[0].timeout, timed_out)

    def test_multi_post_transport_failure_replays_once_with_no_backoff_ladder(self) -> None:
        rated = HotelQuery("Prague", date(2026, 12, 4), date(2026, 12, 7), min_rating=4.5)
        client = _TransportDownClient()
        sleeps: list[float] = []
        report = _run_search(
            (rated,),
            top=1,
            source=GoogleHotelsSource(client=client, currency="CZK"),
            sleep=sleeps.append,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10, 10, 0, 0),
            provider="google-hotels",
            currency="CZK",
        )
        self.assertEqual((client.post_many_calls, client.posts), (2, 4))
        self.assertEqual(sleeps, [])
        failure = report.queries[0]
        self.assertEqual(failure.error.code.value, "fetch_failed")
        self.assertFalse(failure.error.rate_limited)

    def test_unsent_sibling_job_429_is_still_rate_limited(self) -> None:
        url = "https://www.google.com/travel/search"
        rated = HotelQuery("Prague", date(2099, 12, 4), date(2099, 12, 7), min_rating=4.5)

        class _Throttled:
            def post_many(self, jobs, *, timeout: float) -> list[SweepHttpResponse]:
                # First job was never sent after its sibling hit a real 429: the
                # transport stamps the status but no cooldown advice.
                return [
                    SweepHttpResponse(429, "", url),
                    SweepHttpResponse(429, "", url, rate_limit="pause advice"),
                ]

            def close(self) -> None:
                return None

        report = _run_search(
            (rated,),
            top=1,
            source=GoogleHotelsSource(client=_Throttled(), currency="CZK"),
            sleep=lambda _: None,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10),
            provider="google-hotels",
            currency="CZK",
        )
        failure = report.queries[0]
        self.assertEqual(failure.error.code.value, "blocked")
        self.assertTrue(failure.error.rate_limited)

    def test_temporary_network_failure_can_retry(self) -> None:
        body = _wrap_wrb(_search_payload(_hotel_record()))
        client = _ScriptedHotelClient(
            [
                ConnectionError("temporary"),
                SweepHttpResponse(200, body, "https://www.google.com/travel/search"),
            ]
        )
        source = GoogleHotelsSource(client=client, currency="CZK")
        sleeps: list[float] = []
        report = _run_search(
            (QUERY,),
            top=1,
            source=source,
            sleep=sleeps.append,
            random_gen=Random(0),
            now=lambda: datetime(2026, 8, 10, 10, 0, 0),
            provider="google-hotels",
            currency="EUR",
        )
        self.assertEqual(len(client.posts), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertIsInstance(report.queries[0], HotelQuerySuccess)

    def test_optional_widening_stops_at_first_block_and_keeps_first_success(self):
        from viajante.google_hotels_rpc import HotelsBlocked

        class Serial(_ScriptedHotelClient):
            def post_many(self, jobs, *, timeout):
                raise AssertionError("optional widening must wait for the price page")

        blocked = SweepHttpResponse(429, "", rate_limit="wait")
        client = Serial([blocked])
        applied = build_applied_filters(QUERY, currency="CZK")
        with self.assertRaises(HotelsBlocked):
            GoogleHotelsSource(client=client, currency="CZK", widen=True).fetch(QUERY, applied, 24)
        self.assertEqual(len(client.posts), 1)
        body = _wrap_wrb(_search_payload(_hotel_record(title="By the lift")))
        client = Serial([SweepHttpResponse(200, body), blocked])
        page = GoogleHotelsSource(client=client, currency="CZK", widen=True).fetch(
            QUERY, applied, 24
        )
        self.assertEqual([c.title for c in page.cards], ["By the lift"])
        self.assertTrue(page.page_errors[0].rate_limited)

    def test_wide_search_uses_relevance_even_if_the_price_page_is_empty(self):
        empty = _wrap_wrb([[[[9, []]]], [1, "Prague hotels"]])
        other = _wrap_wrb(_search_payload(_hotel_record(title="By the lift")))
        client = _ScriptedHotelClient([SweepHttpResponse(200, body) for body in (empty, other)])
        page = GoogleHotelsSource(client=client, currency="CZK", widen=True).fetch(
            QUERY, build_applied_filters(QUERY, currency="CZK"), 24
        )
        self.assertEqual([card.title for card in page.cards], ["By the lift"])
        self.assertEqual(len(client.posts), 2)

    def test_min_rating_adds_a_relevance_page_and_survives_its_miss(self) -> None:
        cheap = _wrap_wrb(_search_payload(_hotel_record(title="Cheap", rating=2.0)))
        good = _wrap_wrb(_search_payload(_hotel_record(title="Good", rating=4.6)))
        url = "https://www.google.com/travel/search"
        rated = HotelQuery("Prague", date(2026, 12, 4), date(2026, 12, 7), min_rating=4.5)
        client = _ScriptedHotelClient([SweepHttpResponse(200, cheap, url)] * 2)
        GoogleHotelsSource(client=client, currency="CZK").fetch(
            QUERY, build_applied_filters(QUERY, currency="CZK"), 24
        )
        self.assertEqual(len(client.posts), 1)
        client = _ScriptedHotelClient(
            [SweepHttpResponse(200, cheap, url), SweepHttpResponse(200, good, url)]
        )
        page = GoogleHotelsSource(client=client, currency="CZK").fetch(
            rated, build_applied_filters(rated, currency="CZK"), 24
        )
        self.assertEqual([card.title for card in page.cards], ["Cheap", "Good"])
        client = _ScriptedHotelClient(
            [SweepHttpResponse(200, cheap, url), SweepHttpResponse(200, "junk", url)]
        )
        page = GoogleHotelsSource(client=client, currency="CZK").fetch(
            rated, build_applied_filters(rated, currency="CZK"), 24
        )
        self.assertEqual([card.title for card in page.cards], ["Cheap"])

    def test_a_failed_widening_page_is_recorded_and_a_server_error_is_replayed(self) -> None:
        cheap = _wrap_wrb(_search_payload(_hotel_record(title="Cheap", rating=2.0)))
        good = _wrap_wrb(_search_payload(_hotel_record(title="Good", rating=4.6)))
        url = "https://www.google.com/travel/search"
        rated = HotelQuery("Prague", date(2026, 12, 4), date(2026, 12, 7), min_rating=4.5)

        def fetch(*responses: SweepHttpResponse):
            client = _ScriptedHotelClient([SweepHttpResponse(200, cheap, url), *responses])
            return GoogleHotelsSource(client=client, currency="CZK").fetch(
                rated, build_applied_filters(rated, currency="CZK"), 24
            )

        blocked = fetch(SweepHttpResponse(429, "", url))
        self.assertEqual([error.code for error in blocked.page_errors], [SearchErrorCode.BLOCKED])
        drift = fetch(SweepHttpResponse(200, "junk", url))
        self.assertEqual(
            [error.code for error in drift.page_errors], [SearchErrorCode.MARKUP_DRIFT]
        )
        recovered = fetch(SweepHttpResponse(500, "", url), SweepHttpResponse(200, good, url))
        self.assertEqual([card.title for card in recovered.cards], ["Cheap", "Good"])
        self.assertEqual(recovered.page_errors, ())

    def test_relevance_page_leaves_the_sort_slot_empty(self) -> None:
        self.assertEqual(build_hotels_inner(QUERY, currency="CZK")[1][4][0][4], 3)
        self.assertIsNone(build_hotels_inner(QUERY, currency="CZK", sort=None)[1][4][0][4])


class GoogleAppliedFiltersTests(unittest.TestCase):
    def test_default_chips_and_en_url(self) -> None:
        applied = build_applied_filters(QUERY, currency="CZK")
        self.assertEqual(applied.chips, ("free_cancellation=1",))
        self.assertIn("hl=en", applied.url)
        self.assertIn("curr=CZK", applied.url)
        self.assertIn("travel/search", applied.url)

    def test_child_ages_chip(self) -> None:
        from dataclasses import replace

        applied = build_applied_filters(replace(QUERY, child_ages=(1, 7)), currency="EUR")
        self.assertIn("child_ages=1,7", applied.chips)

    def test_entire_home_chip(self) -> None:
        query = HotelQuery("Prague", date(2026, 12, 4), date(2026, 12, 7), entire_home=True)
        applied = build_applied_filters(query, currency="CZK")
        self.assertIn("property_type=vacation_rentals", applied.chips)


def _filtered_query(**overrides):
    values = {
        "min_rating": 4.0,
        "amenities": ("spa", "pool"),
        "star_classes": (4,),
        "max_nightly_price": 250,
        "property_types": ("spa_hotel", "hotel"),
    }
    values.update(overrides)
    return HotelQuery("Prague", date(2026, 12, 4), date(2026, 12, 7), **values)


def _proto_fields(payload: bytes) -> dict[int, list]:
    """Minimal protobuf reader: field number to varint/bytes values."""
    fields: dict[int, list] = {}
    pos = 0

    def varint() -> int:
        nonlocal pos
        result = shift = 0
        while True:
            byte = payload[pos]
            pos += 1
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7

    while pos < len(payload):
        key = varint()
        field, wire = key >> 3, key & 7
        if wire == 0:
            value: object = varint()
        elif wire == 2:
            length = varint()
            value = payload[pos : pos + length]
            pos += length
        else:  # pragma: no cover - the encoder only writes these two wires
            raise AssertionError(f"unexpected wire type {wire}")
        fields.setdefault(field, []).append(value)
    return fields


class GoogleHotelFilterTests(unittest.TestCase):
    def test_inner_slots_carry_every_server_filter(self) -> None:
        record = build_hotels_inner(_filtered_query(), currency="EUR")[1][4]
        self.assertEqual(
            record,
            [[[6, 10], [4], None, 1, 3, None, "EUR", None], None, [], [None, [None, 250], 1], 8],
        )

    def test_nightly_price_slot_shapes(self) -> None:
        cases = [
            ({}, [None, None, 1]),
            ({"max_nightly_price": 250}, [None, [None, 250], 1]),
            ({"min_nightly_price": 50}, [[None, 50], None, 1]),
            (
                {"min_nightly_price": 50, "max_nightly_price": 250},
                [[None, 50], [None, 250], 1],
            ),
        ]
        for overrides, slot in cases:
            with self.subTest(overrides=overrides):
                query = HotelQuery("Prague", date(2026, 12, 4), date(2026, 12, 7), **overrides)
                self.assertEqual(build_hotels_inner(query, currency="EUR")[1][4][3], slot)

    def test_guest_rating_threshold_is_the_loosest_at_or_below(self) -> None:
        cases = [
            (None, None),
            (3.4, None),
            (3.5, 7),
            (3.9, 7),
            (4.0, 8),
            (4.2, 8),
            (4.5, 9),
            (5.0, 9),
        ]
        for min_rating, code in cases:
            with self.subTest(min_rating=min_rating):
                query = HotelQuery(
                    "Prague", date(2026, 12, 4), date(2026, 12, 7), min_rating=min_rating
                )
                record = build_hotels_inner(query, currency="EUR")[1][4]
                self.assertEqual(record[4] if len(record) > 4 else None, code)

    def test_filter_validation(self) -> None:
        bad = [
            {"property_types": ("apartment",)},  # rental subtype in hotel mode
            {"property_types": ("castle",)},
            {"entire_home": True, "property_types": ("hotel",)},
            {"amenities": ("helipad",)},
            {"amenities": "pool"},
            {"star_classes": (0,)},
            {"star_classes": (6,)},
            {"star_classes": (True,)},
            {"min_nightly_price": 99.5},
            {"max_nightly_price": 0},
            {"min_nightly_price": 300, "max_nightly_price": 250},
        ]
        for overrides in bad:
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    _filtered_query(**overrides)
        rental = _filtered_query(entire_home=True, property_types=("villa", "apartment"))
        self.assertEqual(rental.property_types, ("apartment", "villa"))

    def test_ts_mirrors_the_filter_slots(self) -> None:
        from base64 import urlsafe_b64decode

        from viajante.google_hotels_url import hotel_navigation_params, navigation_omits

        query = _filtered_query(min_nightly_price=50)
        params = parse_qs(hotel_navigation_params(query, currency="EUR", html_lang="en", sort=3))
        ts = params["ts"][0]
        context = _proto_fields(urlsafe_b64decode(ts + "=" * (-len(ts) % 4)))
        record = _proto_fields(context[5][0])
        filters = _proto_fields(record[1][0])
        self.assertEqual(filters[1], [bytes([6, 10])])  # packed amenity IDs
        self.assertEqual(filters[2], [bytes([4])])  # packed star classes
        self.assertEqual(filters[4], [1])  # free cancellation
        self.assertEqual(filters[5], [3])  # sort
        self.assertEqual(filters[7], [b"EUR"])
        price = _proto_fields(record[4][0])
        self.assertEqual(_proto_fields(price[1][0])[2], [50])
        self.assertEqual(_proto_fields(price[2][0])[2], [250])
        self.assertEqual(price[3], [1])
        self.assertEqual(record[5], [8])  # guest-rating code
        self.assertEqual(navigation_omits(query), ("property_types",))
        exact = _filtered_query(min_rating=4.2)
        self.assertEqual(navigation_omits(exact), ("property_types", "min_rating"))

    def test_chips_name_what_ran_and_what_the_url_omits(self) -> None:
        applied = build_applied_filters(_filtered_query(min_rating=4.2), currency="EUR")
        self.assertEqual(
            applied.chips,
            (
                "free_cancellation=1",
                "property_types_local=hotel,spa_hotel",
                "amenities=pool,spa",
                "star_class=4",
                "guest_rating>=4",
                "min_rating_local=4.2",
                "nightly_price<=250",
                "url_omits=property_types,min_rating",
            ),
        )
        self.assertEqual(applied.not_applied, ())

    def test_other_sources_stamp_google_filters_not_applied(self) -> None:
        from viajante.booking import build_applied_filters as booking_filters
        from viajante.skiplagged_hotels import build_applied_filters as skiplagged_filters

        query = _filtered_query(min_nightly_price=50)
        expected = (
            "property_types",
            "star_classes",
            "amenities",
            "min_nightly_price",
            "max_nightly_price",
        )
        self.assertEqual(booking_filters(query, currency="EUR").not_applied, expected)
        self.assertEqual(
            skiplagged_filters(query, currency="USD").not_applied,
            ("free_cancellation",) + expected,
        )

    def test_echo_mismatch_is_markup_drift(self) -> None:
        query = _filtered_query()
        html = PublicStayTests().page(query)
        self.assertEqual(len(parse_public_stay(html, query, "EUR").cards), 1)
        # Each mutation rewrites one echoed slot in the ds:0 record.
        mutations = [
            ("amenities dropped", lambda record: record[0].__setitem__(0, None)),
            ("amenities changed", lambda record: record[0].__setitem__(0, [6])),
            ("star dropped", lambda record: record[0].__setitem__(1, None)),
            ("price changed", lambda record: record[3].__setitem__(1, [None, 300])),
            ("price dropped", lambda record: record.__setitem__(3, [None, None, 1])),
            ("rating dropped", lambda record: record.pop()),
            ("rating changed", lambda record: record.__setitem__(4, 7)),
        ]
        for name, mutate in mutations:
            with self.subTest(name=name):
                params = build_hotels_inner(query, currency="EUR")[1]
                params[1] = [[[3]] * query.adults, query.rooms]
                mutate(params[4])
                record = _hotel_record()
                record[6][2].extend([None] * 5 + ["EUR"])
                data = _search_payload(record)
                data[1] = [params, "Prague hotels"]
                bad = (
                    "<script>AF_initDataCallback({key:'ds:0',data:"
                    + json.dumps(data)
                    + "});</script>"
                )
                with self.assertRaises(HotelsParseMiss):
                    parse_public_stay(bad, query, "EUR")

    def test_local_subtype_filter_needs_observed_tags(self) -> None:
        from dataclasses import replace

        from viajante.hotels import _is_eligible, _normalize_card
        from viajante.models import RawHotelCard

        card = RawHotelCard(
            title="Spa Place",
            address="Prague 1",
            total_price="€77",
            rating="4.5",
            details="",
            link=None,
            place_types=("spa_hotel",),
        )
        offer = _normalize_card(card)
        self.assertIsNotNone(offer)
        query = _filtered_query()
        self.assertTrue(_is_eligible(offer, query, local_property_types=True))
        unknown = replace(offer, place_types=())
        self.assertFalse(_is_eligible(unknown, query, local_property_types=True))
        # Other sources stamp the filter not_applied and keep the row.
        self.assertTrue(_is_eligible(unknown, query))
        hostel = replace(offer, place_types=("hostel",))
        self.assertFalse(_is_eligible(hostel, query, local_property_types=True))
        other = _filtered_query(property_types=("other",))
        self.assertTrue(
            _is_eligible(replace(offer, place_types=("lodging",)), other, local_property_types=True)
        )
        self.assertFalse(_is_eligible(offer, other, local_property_types=True))
        self.assertFalse(_is_eligible(unknown, other, local_property_types=True))


class ModuleBoundaryTests(unittest.TestCase):
    def test_google_hotels_modules_do_not_import_playwright(self) -> None:
        root = Path(__file__).resolve().parents[1] / "src" / "viajante"
        for name in ("google_hotels.py", "google_hotels_rpc.py"):
            text = (root / name).read_text(encoding="utf-8")
            self.assertNotIn("playwright", text.casefold())


class PricedPartyChildAgesTests(unittest.TestCase):
    def test_label_and_json_carry_child_ages(self) -> None:
        import contextlib
        import io
        from dataclasses import replace

        from viajante.cli_report import _print_hotel_offer_details
        from viajante.hotels import _fetch_hotel_query_once
        from viajante.models import HotelPage, RawHotelCard

        query = replace(QUERY, child_ages=(1, 7))
        applied = build_applied_filters(query, currency="EUR")
        card = RawHotelCard(
            title="Spa Hotel", address=None, total_price="€110", rating="4.6",
            details="", link=None, priced_adults=2,
        )

        class _Source:
            def fetch(self, *_args):
                return HotelPage(cards=(card,))

        result = _fetch_hotel_query_once(
            _Source(), query, applied, currency="EUR", near=None,
            max_distance_km=None, top=3, fetch_limit=24,
        )
        offer = result.offers[0]
        self.assertEqual(offer.priced_child_ages, (1, 7))
        self.assertEqual(offer.to_dict()["priced_child_ages"], [1, 7])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            _print_hotel_offer_details(offer, query=query, applied=applied)
        self.assertIn("Priced party: 2 adult(s), child ages 1, 7", out.getvalue())


if __name__ == "__main__":
    unittest.main()
