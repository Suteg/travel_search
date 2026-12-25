from __future__ import annotations

import _isolate  # noqa: F401
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import List, Sequence
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import viajante.booking as booking_module
from viajante.booking import (
    BOOKING_BLOCKED_RESOURCE_TYPES,
    BOOKING_PUBLIC_STATE_FILENAME,
    BOOKING_STATE_FILENAME,
    CONSENT_SELECTORS,
    DISMISS_SELECTORS,
    EMPTY_STATE_SELECTORS,
    FAILURE_HTML_NAME,
    FAILURE_META_NAME,
    PROPERTY_CARD_SELECTOR,
    BookingHotelsSource,
    BookingResultsTimeout,
    BookingSessionExpired,
    HotelPage,
    build_applied_filters,
    detect_booking_session,
)
from viajante.envelope import stamp_search
from viajante.hotels import search_hotels
from viajante.models import HotelQuery


class FakeElement:
    def __init__(self, text: str, href: str | None = None) -> None:
        self.text = text
        self.href = href

    def inner_text(self) -> str:
        return self.text

    def get_attribute(self, name: str) -> str | None:
        return self.href if name == "href" else None


class FakeProviderCard:
    def __init__(
        self,
        elements: dict[str, FakeElement],
        details: str,
    ) -> None:
        self.elements = elements
        self.details = details

    def query_selector(self, selector: str) -> FakeElement | None:
        return self.elements.get(selector)

    def inner_text(self) -> str:
        return self.details


class FakeLocator:
    def __init__(
        self,
        *,
        count: int = 0,
        visible: bool = False,
        wait_error: Exception | None = None,
    ) -> None:
        self._count = count
        self._visible = visible
        self._wait_error = wait_error
        self.click_timeouts: List[int] = []

    @property
    def first(self) -> "FakeLocator":
        return self

    def count(self) -> int:
        return self._count

    def is_visible(self) -> bool:
        return self._visible

    def click(self, *, timeout: int) -> None:
        self.click_timeouts.append(timeout)

    def wait_for(self, *, timeout: int) -> None:
        if self._wait_error is not None:
            raise self._wait_error


class FakePage:
    def __init__(
        self,
        cards: Sequence[FakeProviderCard] = (),
        empty_selectors: Sequence[str] = (),
        locators: dict[str, FakeLocator] | None = None,
        wait_error: Exception | None = None,
    ) -> None:
        self.cards = list(cards)
        self.empty_selectors = set(empty_selectors)
        self.locators = locators or {}
        self.wait_error = wait_error
        self.closed = False
        self.wait_timeouts: List[int] = []
        self.url = ""
        self.html = "<html><body>challenge</body></html>"
        self.screenshot_paths: List[str] = []

    def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
        self.url = url

    def content(self) -> str:
        return self.html

    def screenshot(self, *, path: str) -> None:
        self.screenshot_paths.append(path)
        Path(path).write_bytes(b"png")

    def locator(self, selector: str) -> FakeLocator:
        if selector in self.locators:
            return self.locators[selector]
        result_selector = ", ".join((PROPERTY_CARD_SELECTOR,) + EMPTY_STATE_SELECTORS)
        if selector == result_selector:
            return FakeLocator(count=1, visible=True, wait_error=self.wait_error)
        visible = selector in self.empty_selectors
        return FakeLocator(count=int(visible), visible=visible)

    def query_selector_all(self, selector: str) -> List[FakeProviderCard]:
        return self.cards if selector == PROPERTY_CARD_SELECTOR else []

    def wait_for_timeout(self, timeout: int) -> None:
        self.wait_timeouts.append(timeout)

    def close(self) -> None:
        self.closed = True


class FakeSession:
    def __init__(self, page: FakePage) -> None:
        self.page = page
        self.reset_calls = 0
        self.close_calls = 0
        self.persist_state_on_close = True

    def new_page(self) -> FakePage:
        return self.page

    def reset(self) -> None:
        self.reset_calls += 1

    def close(self) -> None:
        self.close_calls += 1


def query(**overrides: object) -> HotelQuery:
    values = {
        "location": "Lisboa",
        "check_in": date(2026, 12, 4),
        "check_out": date(2026, 12, 8),
        "adults": 2,
        "rooms": 1,
        "min_rating": None,
        "entire_home": False,
        "free_cancellation": True,
    }
    values.update(overrides)
    return HotelQuery(**values)


def provider_card(
    *,
    title: str | None = "Casa Azul",
    total_price: str | None = "400 €",
    rating: str | None = "8,7 Fabuloso\n1.234 comentarios",
    address: str | None = "Centro, Lisboa",
    link: str | None = "/hotel/pt/casa-azul.html?aid=123#reviews",
    details: str = "Free cancellation · Entire home",
) -> FakeProviderCard:
    elements = {}
    if title is not None:
        elements['[data-testid="title"]'] = FakeElement(title)
    if total_price is not None:
        elements['[data-testid="price-and-discounted-price"]'] = FakeElement(total_price)
    if rating is not None:
        elements['[data-testid="review-score"]'] = FakeElement(rating)
    if address is not None:
        elements['[data-testid="address-link"]'] = FakeElement(address)
    if link is not None:
        elements['a[data-testid="title-link"]'] = FakeElement("", href=link)
    return FakeProviderCard(elements, details)


class AppliedFiltersTests(unittest.TestCase):
    def test_default_url_and_free_cancellation_chip(self) -> None:
        applied = build_applied_filters(query(), currency="EUR")
        params = parse_qs(urlparse(applied.url).query)

        self.assertEqual(applied.chips, ("fc=2",))
        self.assertEqual(
            params,
            {
                "ss": ["Lisboa"],
                "checkin": ["2026-12-04"],
                "checkout": ["2026-12-08"],
                "group_adults": ["2"],
                "no_rooms": ["1"],
                "group_children": ["0"],
                "selected_currency": ["EUR"],
                "lang": ["en"],
                "order": ["price"],
                "nflt": ["fc=2"],
            },
        )

    def test_children_send_count_and_repeated_age_params(self) -> None:
        applied = build_applied_filters(query(child_ages=(1, 7)), currency="EUR")
        params = parse_qs(urlparse(applied.url).query)
        self.assertEqual(params["group_children"], ["2"])
        self.assertEqual(params["age"], ["1", "7"])
        self.assertEqual(params["nflt"], ["fc=2"])  # ages are occupancy, not an nflt chip
        self.assertEqual(applied.chips, ("fc=2", "group_children=2", "age=1", "age=7"))

    def test_non_refundable_opt_in_has_no_filter_chip(self) -> None:
        applied = build_applied_filters(query(free_cancellation=False), currency="EUR")

        self.assertEqual(applied.chips, ())
        params = parse_qs(urlparse(applied.url).query)
        self.assertNotIn("nflt", params)
        self.assertEqual(params["order"], ["price"])

    def test_entire_home_uses_exact_chips(self) -> None:
        applied = build_applied_filters(query(entire_home=True), currency="EUR")

        self.assertEqual(
            applied.chips,
            ("fc=2", "privacy_type=3", "ht_id=201"),
        )
        self.assertEqual(
            parse_qs(urlparse(applied.url).query)["nflt"],
            ["fc=2;privacy_type=3;ht_id=201"],
        )

    def test_applied_filters_follow_lang_and_currency_args(self) -> None:
        applied = build_applied_filters(query(), html_lang="en", currency="USD")
        params = parse_qs(urlparse(applied.url).query)
        self.assertEqual(params["lang"], ["en"])
        self.assertEqual(params["selected_currency"], ["USD"])


class BookingHotelsSourceTests(unittest.TestCase):
    def source_for(self, page: FakePage, state_dir: Path) -> BookingHotelsSource:
        return BookingHotelsSource(state_dir, session=FakeSession(page), currency="EUR")

    def test_default_session_uses_booking_browser_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = BookingHotelsSource(Path(tmp), currency="EUR")
            config = source.config
            self.assertEqual(config.state_filename, BOOKING_PUBLIC_STATE_FILENAME)
            self.assertEqual(config.locale, "en-US")
            self.assertEqual(config.html_lang, "en")
            self.assertEqual(config.currency, "EUR")
            self.assertEqual(config.viewport, {"width": 1280, "height": 900})
            self.assertIsNone(config.user_agent)
            self.assertEqual(config.blocked_types(), BOOKING_BLOCKED_RESOURCE_TYPES)
            self.assertNotIn("font", config.blocked_types())
            self.assertIs(source._session._config, config)

    def test_genius_signin_popup_is_dismissed(self) -> None:
        button = FakeLocator(count=1, visible=True)
        page = FakePage(locators={DISMISS_SELECTORS[0]: button})

        BookingHotelsSource._dismiss_overlays(page)

        self.assertEqual(button.click_timeouts, [3_000])
        self.assertEqual(page.wait_timeouts, [800])

    def test_visible_consent_button_is_clicked(self) -> None:
        button = FakeLocator(count=1, visible=True)
        page = FakePage(locators={CONSENT_SELECTORS[0]: button})

        BookingHotelsSource._dismiss_overlays(page)

        self.assertEqual(button.click_timeouts, [3_000])
        self.assertEqual(page.wait_timeouts, [800])

    def test_robot_landing_is_blocked_before_cards_or_empty(self):
        page = FakePage(empty_selectors=(EMPTY_STATE_SELECTORS[0],))
        page.html = (
            '<script type="application/json">{"isRobotRequest":true,'
            '"isNormalRequest":false,"isLanding":true}</script>'
        )
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(booking_module.BookingBlocked):
            self.source_for(page, Path(tmp)).fetch(
                query(), build_applied_filters(query(), currency="EUR"), 24
            )
        self.assertTrue(page.closed)

    def test_city_redirect_without_stay_fails_before_waiting(self):
        page = FakePage()
        page.url = "https://www.booking.com/city/fr/example.en-gb.html"
        with self.assertRaisesRegex(booking_module.BookingStayMismatch, "city page"):
            booking_module._check_stay_dates(page, query())

    def test_wrong_dates_reject_even_a_recognized_empty_state(self) -> None:
        day = FakeLocator(count=1, visible=True)
        page = FakePage(
            empty_selectors=(EMPTY_STATE_SELECTORS[0],),
            locators={'[data-testid="date-display-field-start"]': day},
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(day, "inner_text", create=True, return_value="Sun 20 Dec"),
        ):
            with self.assertRaisesRegex(booking_module.BookingStayMismatch, "2026-12-04"):
                self.source_for(page, Path(tmp)).fetch(
                    query(), build_applied_filters(query(), currency="EUR"), 24
                )
        self.assertTrue(page.closed)

    def test_selector_timeout_closes_page_and_propagates(self) -> None:
        page = FakePage(wait_error=RuntimeError("selector timeout"))

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            source = self.source_for(page, state_dir)
            with self.assertRaises(BookingResultsTimeout):
                source.fetch(query(), build_applied_filters(query(), currency="EUR"), 24)
            self.assertTrue((state_dir / FAILURE_HTML_NAME).exists())
            meta = (state_dir / FAILURE_META_NAME).read_text(encoding="utf-8")
            self.assertIn("url:", meta)

        self.assertTrue(page.closed)

    def test_recognized_empty_state_returns_empty_page_and_closes_page(self) -> None:
        page = FakePage(empty_selectors=(EMPTY_STATE_SELECTORS[0],))

        with tempfile.TemporaryDirectory() as tmp:
            source = self.source_for(page, Path(tmp))
            result = source.fetch(query(), build_applied_filters(query(), currency="EUR"), 24)

        self.assertEqual(result.cards, ())
        self.assertIsInstance(result, HotelPage)
        self.assertTrue(page.closed)

    def test_unrecognized_no_card_state_raises_and_closes_page(self) -> None:
        page = FakePage()

        with tempfile.TemporaryDirectory() as tmp:
            source = self.source_for(page, Path(tmp))
            with self.assertRaises(RuntimeError):
                source.fetch(query(), build_applied_filters(query(), currency="EUR"), 24)
            self.assertTrue((Path(tmp) / FAILURE_HTML_NAME).exists())

        self.assertTrue(page.closed)

    def test_malformed_cards_are_skipped_while_good_cards_survive(self) -> None:
        page = FakePage(cards=(provider_card(title=None), provider_card(title="Good")))

        with tempfile.TemporaryDirectory() as tmp:
            source = self.source_for(page, Path(tmp))
            result = source.fetch(query(), build_applied_filters(query(), currency="EUR"), 24)

        self.assertEqual([row.title for row in result.cards], ["Good"])
        self.assertEqual(result.page_errors[0].code.value, "cards_unparsed")
        self.assertEqual(result.page_errors[0].diagnostics, {"seen": 2, "parsed": 1})
        self.assertTrue(page.closed)

    def test_card_exception_keeps_rows_and_marks_envelope_partial(self) -> None:
        broken = provider_card(title="Broken")
        page = FakePage(cards=(broken, provider_card(title="Good")))
        with tempfile.TemporaryDirectory() as tmp:
            source = self.source_for(page, Path(tmp))
            original = source._extract_card

            def extract(card):
                if card is broken:
                    raise ValueError("unexpected card")
                return original(card)

            with (
                patch.object(source, "_extract_card", side_effect=extract),
                patch("viajante.hotels.BookingHotelsSource", return_value=source),
                patch("viajante.hotels.playwright_available", return_value=True),
            ):
                report = search_hotels([query()], source="booking", currency="EUR")
        payload = stamp_search(dict(report.to_dict()))
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["completeness"], "partial")
        self.assertEqual(payload["error_code"], "cards_unparsed")
        row = payload["queries"][0]
        self.assertEqual([offer["title"] for offer in row["offers"]], ["Good"])
        self.assertEqual(row["page_errors"][0]["diagnostics"], {"seen": 2, "parsed": 1})
        self.assertTrue(page.closed)

    def test_all_malformed_cards_still_fail_the_page(self) -> None:
        page = FakePage(cards=(provider_card(title=None),))
        with tempfile.TemporaryDirectory() as tmp:
            source = self.source_for(page, Path(tmp))
            with self.assertRaisesRegex(RuntimeError, "none could be parsed"):
                source.fetch(query(), build_applied_filters(query(), currency="EUR"), 24)
        self.assertTrue(page.closed)

    def test_unparsed_page_failure_names_the_page_and_counts_without_the_query(self) -> None:
        page = FakePage(cards=(provider_card(title=None),))
        with tempfile.TemporaryDirectory() as tmp:
            source = self.source_for(page, Path(tmp))
            with self.assertRaises(RuntimeError) as caught:
                source.fetch(query(), build_applied_filters(query(), currency="EUR"), 24)
        message = str(caught.exception)
        self.assertIn("www.booking.com/searchresults.html", message)
        self.assertIn("listed 1 property cards", message)
        self.assertNotIn("?", message)

    def test_a_page_with_no_known_state_says_availability_is_unknown(self) -> None:
        page = FakePage()
        with tempfile.TemporaryDirectory() as tmp:
            source = self.source_for(page, Path(tmp))
            with self.assertRaises(RuntimeError) as caught:
                source.fetch(query(), build_applied_filters(query(), currency="EUR"), 24)
        message = str(caught.exception)
        self.assertIn("neither property cards nor a known empty state", message)
        self.assertIn("availability is unknown", message)
        self.assertIn("www.booking.com/searchresults.html", message)

    def test_fetch_honors_limit(self) -> None:
        page = FakePage(
            cards=(
                provider_card(title="One"),
                provider_card(title="Two"),
                provider_card(title="Three"),
            )
        )

        with tempfile.TemporaryDirectory() as tmp:
            source = self.source_for(page, Path(tmp))
            result = source.fetch(query(), build_applied_filters(query(), currency="EUR"), 2)

        self.assertEqual([row.title for row in result.cards], ["One", "Two"])
        self.assertEqual(result.page_errors, ())

    def test_fetch_cleans_relative_link_and_keeps_rating_first_line(self) -> None:
        page = FakePage(cards=(provider_card(),))

        with tempfile.TemporaryDirectory() as tmp:
            source = self.source_for(page, Path(tmp))
            result = source.fetch(query(), build_applied_filters(query(), currency="EUR"), 24)

        extracted = result.cards[0]
        self.assertEqual(extracted.rating, "8,7 Fabuloso")
        self.assertEqual(
            extracted.link,
            "https://www.booking.com/hotel/pt/casa-azul.html",
        )
        self.assertTrue(page.closed)

    def test_blank_price_crosses_the_card_boundary(self) -> None:
        page = FakePage(cards=(provider_card(total_price=None),))

        with tempfile.TemporaryDirectory() as tmp:
            source = self.source_for(page, Path(tmp))
            result = source.fetch(query(), build_applied_filters(query(), currency="EUR"), 24)

        self.assertEqual(len(result.cards), 1)
        self.assertEqual(result.cards[0].total_price, "")
        self.assertTrue(page.closed)

    def test_close_and_reset_delegate_to_session(self) -> None:
        session = FakeSession(FakePage())
        with tempfile.TemporaryDirectory() as tmp:
            source = BookingHotelsSource(Path(tmp), session=session, currency="EUR")
            source.reset()
            source.close()
        self.assertEqual(session.reset_calls, 1)
        self.assertEqual(session.close_calls, 1)

    def test_module_has_no_city_specific_or_private_policy(self) -> None:
        source = Path(booking_module.__file__).read_text(encoding="utf-8").casefold()

        for forbidden in ("praga", "prague", "median", "suburb", "tram"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, source)


SIGNED_IN_HTML = """
<html><body>
<header>
  <a href="https://www.booking.com/myaccount.html" data-testid="header-profile">Account</a>
</header>
<div data-testid="property-card">
  <span data-testid="genius-discount-badge">Genius</span>
</div>
<footer><a href="https://account.booking.com/sign-in">Sign in</a></footer>
</body></html>
"""

SIGNED_OUT_HTML = """
<html><body>
<header>
  <a href="https://account.booking.com/register" data-testid="header-register-button">Register</a>
  <a href="https://account.booking.com/sign-in" data-testid="header-sign-in-button">Sign in</a>
</header>
<div>Sign in to unlock Genius Level 2 discounts</div>
</body></html>
"""


class BookingSessionDetectionTests(unittest.TestCase):
    def test_signed_in_header_with_genius_badge(self) -> None:
        evidence = detect_booking_session(SIGNED_IN_HTML, seeded_state_present=True)
        self.assertEqual(evidence.state.value, "signed_in")
        self.assertTrue(evidence.genius_observed)
        self.assertTrue(evidence.seeded_state_present)
        self.assertIn("account_menu", evidence.evidence)
        self.assertIn("genius_badge", evidence.evidence)

    def test_signed_out_header_genius_promo_is_not_signed_in(self) -> None:
        evidence = detect_booking_session(SIGNED_OUT_HTML, seeded_state_present=False)
        self.assertEqual(evidence.state.value, "signed_out")
        self.assertFalse(evidence.genius_observed)
        self.assertEqual(evidence.evidence, ("sign_in_control", "register_control"))

    def test_no_indicators_is_unknown_never_signed_in(self) -> None:
        evidence = detect_booking_session(
            "<html><body><div data-testid='property-card'>Hotel</div></body></html>",
            seeded_state_present=True,
        )
        self.assertEqual(evidence.state.value, "unknown")
        self.assertEqual(evidence.evidence, ())

    def test_conflicting_indicators_are_unknown(self) -> None:
        html = """
        <header>
          <button data-testid="header-profile">Account</button>
          <a href="https://account.booking.com/sign-in">Sign in</a>
        </header>
        """
        evidence = detect_booking_session(html, seeded_state_present=True)
        self.assertEqual(evidence.state.value, "unknown")

    def test_genius_level_label_alone_is_signed_in_evidence(self) -> None:
        html = "<header></header><div><span>You're Genius Level 3</span></div>"
        evidence = detect_booking_session(html, seeded_state_present=True)
        self.assertEqual(evidence.state.value, "signed_in")
        self.assertTrue(evidence.genius_observed)


class BookingSessionBehaviorTests(unittest.TestCase):
    def source_for(self, page: FakePage, state_dir: Path) -> BookingHotelsSource:
        return BookingHotelsSource(state_dir, session=FakeSession(page), currency="EUR")

    def test_seeded_state_file_selects_seeded_browser_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            (state_dir / BOOKING_STATE_FILENAME).write_text("{}", encoding="utf-8")
            source = BookingHotelsSource(state_dir, currency="EUR")
            self.assertEqual(source.config.state_filename, BOOKING_STATE_FILENAME)

    def test_seeded_and_signed_out_fails_loudly_without_persisting(self) -> None:
        page = FakePage(cards=(provider_card(),))
        page.html = SIGNED_OUT_HTML
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            (state_dir / BOOKING_STATE_FILENAME).write_text("{}", encoding="utf-8")
            source = self.source_for(page, state_dir)
            with self.assertRaises(BookingSessionExpired) as caught:
                source.fetch(query(), build_applied_filters(query(), currency="EUR"), 24)
            self.assertEqual(caught.exception.evidence.state.value, "signed_out")
            self.assertTrue(caught.exception.evidence.seeded_state_present)
            self.assertFalse(source._session.persist_state_on_close)
        self.assertTrue(page.closed)

    def test_unseeded_and_signed_out_returns_cards_with_metadata(self) -> None:
        page = FakePage(cards=(provider_card(),))
        page.html = SIGNED_OUT_HTML
        with tempfile.TemporaryDirectory() as tmp:
            source = self.source_for(page, Path(tmp))
            result = source.fetch(query(), build_applied_filters(query(), currency="EUR"), 24)
        self.assertEqual([row.title for row in result.cards], ["Casa Azul"])
        self.assertIsNotNone(result.provider_session)
        assert result.provider_session is not None
        self.assertEqual(result.provider_session.state.value, "signed_out")
        self.assertFalse(result.provider_session.seeded_state_present)

    def test_seeded_and_unknown_returns_cards_with_unknown_metadata(self) -> None:
        page = FakePage(cards=(provider_card(),))
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            (state_dir / BOOKING_STATE_FILENAME).write_text("{}", encoding="utf-8")
            source = self.source_for(page, state_dir)
            result = source.fetch(query(), build_applied_filters(query(), currency="EUR"), 24)
        assert result.provider_session is not None
        self.assertEqual(result.provider_session.state.value, "unknown")
        self.assertTrue(result.provider_session.seeded_state_present)

    def test_seeded_expired_search_is_session_expired_not_public_prices(self) -> None:
        page = FakePage(cards=(provider_card(),))
        page.html = SIGNED_OUT_HTML
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            (state_dir / BOOKING_STATE_FILENAME).write_text("{}", encoding="utf-8")
            source = self.source_for(page, state_dir)
            with (
                patch("viajante.hotels.BookingHotelsSource", return_value=source),
                patch("viajante.hotels.playwright_available", return_value=True),
                patch("viajante.hotels.default_state_dir", return_value=state_dir),
            ):
                report = search_hotels([query()], source="booking", currency="EUR")
        payload = report.to_dict()
        row = payload["queries"][0]
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["error"]["code"], "session_expired")
        diagnostics = row["error"]["diagnostics"]["provider_session"]
        self.assertEqual(diagnostics["state"], "signed_out")
        self.assertTrue(diagnostics["seeded_state_present"])
        stamped = stamp_search(dict(payload))
        self.assertEqual(stamped["empty_reason"], "not_loaded")
        self.assertEqual(stamped["error_code"], "session_expired")

    def test_signed_in_session_surfaces_in_result_metadata(self) -> None:
        page = FakePage(cards=(provider_card(),))
        page.html = SIGNED_IN_HTML
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            (state_dir / BOOKING_STATE_FILENAME).write_text("{}", encoding="utf-8")
            source = self.source_for(page, state_dir)
            with (
                patch("viajante.hotels.BookingHotelsSource", return_value=source),
                patch("viajante.hotels.playwright_available", return_value=True),
                patch("viajante.hotels.default_state_dir", return_value=state_dir),
            ):
                report = search_hotels([query()], source="booking", currency="EUR")
        row = report.to_dict()["queries"][0]
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["provider_session"]["state"], "signed_in")
        self.assertTrue(row["provider_session"]["genius_observed"])


if __name__ == "__main__":
    unittest.main()
