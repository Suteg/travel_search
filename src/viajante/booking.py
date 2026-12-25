"""Booking.com URL, consent, and property-card scrape."""

from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

from selectolax.lexbor import LexborHTMLParser

from viajante.browser import BrowserSessionConfig, ChromiumSession, env_config_kwargs
from viajante.models import (
    FETCH_LANGUAGE,
    FETCH_LOCALE,
    AppliedHotelFilters,
    HotelPage,
    HotelQuery,
    ProviderSessionEvidence,
    ProviderSessionState,
    RawHotelCard,
    SearchError,
    SearchErrorCode,
)
from viajante.storage import write_text_atomic

BOOKING_SEARCH_URL = "https://www.booking.com/searchresults.html"
PROPERTY_CARD_SELECTOR = '[data-testid="property-card"]'
EMPTY_STATE_SELECTORS = (
    '[data-testid="searchresults-empty"]',
    '[data-testid="empty-state"]',
    '[data-testid="no-results"]',
)
CONSENT_SELECTORS = (
    "#onetrust-accept-btn-handler",
    'button:has-text("Accept")',
    'button:has-text("Aceptar")',
    'button:has-text("Accept all")',
    'button:has-text("Aceptar todas")',
    '[id*="accept"]',
)
DISMISS_SELECTORS = (
    '[aria-label="Dismiss sign-in info."]',
    '[aria-label="Cerrar información de inicio de sesión."]',
    'button[aria-label*="Dismiss sign-in"]',
    'button[aria-label*="Cerrar información"]',
)
# A seeded (signed-in) Playwright storage state lives under this name. Its
# presence before launch is the operator's statement that member prices are
# expected, so a page that then proves signed out fails loudly instead of
# returning public prices as if they were the member's. Anonymous runs
# persist under a separate name: otherwise the first public run would
# create the seeded file itself and every later public run would fail.
BOOKING_STATE_FILENAME = "pw_state_booking.json"
BOOKING_PUBLIC_STATE_FILENAME = "pw_state_booking_public.json"
BOOKING_BLOCKED_RESOURCE_TYPES = frozenset({"image", "media"})
PAGE_TIMEOUT_MS = 60_000
RESULTS_TIMEOUT_MS = 25_000
OVERLAY_CLICK_TIMEOUT_MS = 3_000
OVERLAY_SETTLE_MS = 800
FAILURE_HTML_NAME = "booking-last-failure.html"
FAILURE_META_NAME = "booking-last-failure.txt"
FAILURE_PNG_NAME = "booking-last-failure.png"


def _page_where(page) -> str:
    """Host and path of the page that failed. The query string names the stay, so it is left out."""
    with contextlib.suppress(Exception):
        parts = urlsplit(str(getattr(page, "url", "") or ""))
        if parts.netloc:
            return f"({parts.netloc}{parts.path})"
    return "(address not read)"


class BookingBlocked(Exception):
    """Booking identified an automated request and served a landing page."""


def _check_booking_access(html: str) -> None:
    if "isRobotRequest" not in html:
        return
    for script in LexborHTMLParser(html).css('script[type="application/json"]'):
        if "isRobotRequest" not in script.text():
            continue
        try:
            flags = json.loads(script.text())
        except ValueError:
            continue
        if (
            isinstance(flags, dict)
            and flags.get("isRobotRequest") is True
            and flags.get("isNormalRequest") is False
            and flags.get("isLanding") is True
        ):
            raise BookingBlocked(
                "Booking served an automated-request landing page. Stay availability is unknown."
            )


class BookingSessionExpired(Exception):
    """A seeded Booking session state existed, but the page proved signed out.

    Returning the public prices would present them as the member's, so the
    search fails instead. ``evidence`` carries the observed indicators.
    """

    def __init__(self, message: str, evidence: ProviderSessionEvidence) -> None:
        super().__init__(message)
        self.evidence = evidence


# Indicator kinds, in the order they are reported. Account indicators are
# read from the page header when one is present, so a footer sign-in link
# cannot contradict a signed-in header (and vice versa). Genius marketing
# copy ("sign in to unlock Genius discounts") is not an indicator: only a
# structured Genius badge or a "Genius Level N" label counts, and only as
# observed evidence alongside the account indicators. Conflicting
# indicators, or none, leave the state unknown; unknown never proves
# signed in. No account name or avatar detail is read or reported.
_SESSION_EVIDENCE_ORDER = (
    "account_menu",
    "account_link",
    "genius_badge",
    "genius_level",
    "sign_in_control",
    "register_control",
)
_SIGNED_IN_EVIDENCE = frozenset({"account_menu", "account_link", "genius_badge", "genius_level"})
_SIGNED_OUT_EVIDENCE = frozenset({"sign_in_control", "register_control"})
_GENIUS_LEVEL = re.compile(r"\bgenius level [123]\b")
_GENIUS_PROMO_WORDS = ("sign in", "unlock", "join", "register")


def _normalized_text(element) -> str:
    return " ".join(element.text(separator=" ").split()).casefold()


def detect_booking_session(
    html: str, *, seeded_state_present: bool
) -> ProviderSessionEvidence:
    """Classify the Booking account session from results-page markup.

    Conservative by design: signed_in needs a signed-in indicator and no
    signed-out indicator, signed_out the reverse, anything else is
    unknown. Selectors rest on Booking header markup knowledge and are
    unproven against a real signed-in page until a session is seeded.
    """
    found: set[str] = set()
    if html:
        tree = LexborHTMLParser(html)
        header = tree.css_first("header")
        scope = header if header is not None else tree
        for element in scope.css("a, button"):
            testid = (element.attributes.get("data-testid") or "").casefold()
            href = (element.attributes.get("href") or "").casefold()
            aria = (element.attributes.get("aria-label") or "").casefold()
            text = _normalized_text(element)
            if "sign-in" in testid or "signin" in testid or "sign-in" in href or text == "sign in":
                found.add("sign_in_control")
            if "register" in testid or text == "register":
                found.add("register_control")
            if (
                any(token in testid for token in ("profile", "account-menu", "user-menu", "avatar"))
                or "your account" in aria
                or "account menu" in aria
                or "manage your account" in aria
            ):
                found.add("account_menu")
            if "myaccount" in href or "account.booking.com/mysettings" in href:
                found.add("account_link")
        for element in tree.css("[data-testid]"):
            testid = (element.attributes.get("data-testid") or "").casefold()
            if "genius" in testid and "sign in" not in _normalized_text(element):
                found.add("genius_badge")
        for element in tree.css("div, span, p, a, button"):
            text = _normalized_text(element)
            if (
                len(text) <= 120
                and _GENIUS_LEVEL.search(text)
                and not any(word in text for word in _GENIUS_PROMO_WORDS)
            ):
                found.add("genius_level")
                break
    signed_in = bool(found & _SIGNED_IN_EVIDENCE)
    signed_out = bool(found & _SIGNED_OUT_EVIDENCE)
    if signed_in and not signed_out:
        state = ProviderSessionState.SIGNED_IN
    elif signed_out and not signed_in:
        state = ProviderSessionState.SIGNED_OUT
    else:
        state = ProviderSessionState.UNKNOWN
    return ProviderSessionEvidence(
        state=state,
        seeded_state_present=seeded_state_present,
        genius_observed=bool(found & {"genius_badge", "genius_level"}),
        evidence=tuple(name for name in _SESSION_EVIDENCE_ORDER if name in found),
    )


class BookingStayMismatch(Exception):
    """Booking displayed a different stay from the one requested."""


def _check_stay_dates(page, query: HotelQuery) -> None:
    location = urlsplit(getattr(page, "url", "") or "")
    if (
        location.path.startswith("/city/")
        and not {"checkin", "checkout"} <= parse_qs(location.query).keys()
    ):
        raise BookingStayMismatch(
            "Booking opened a city page without the requested dates. Availability is unknown."
        )
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    for field, expected in (("start", query.check_in), ("end", query.check_out)):
        element = page.locator(f'[data-testid="date-display-field-{field}"]').first
        if not element.is_visible():
            continue
        label = " ".join(element.inner_text().split())
        match = re.fullmatch(r"[A-Za-z]{3} (\d{1,2}) ([A-Za-z]{3})(?: (\d{4}))?", label)
        if not match:
            continue
        day, month, year = match.groups()
        if (
            int(day) != expected.day
            or month != months[expected.month - 1]
            or (year and int(year) != expected.year)
        ):
            raise BookingStayMismatch(
                f"Booking displayed {label} instead of {expected.isoformat()}. "
                "The requested stay did not load. Availability is unknown."
            )


class BookingResultsTimeout(TimeoutError):
    """Cards or empty state never appeared; likely consent, challenge, or markup drift."""


def build_applied_filters(
    query: HotelQuery,
    *,
    html_lang: str = FETCH_LANGUAGE,
    currency: str,
) -> AppliedHotelFilters:
    chips: list[str] = []
    if query.free_cancellation:
        # Booking's free-cancellation filter is fc=2; oos=1 is "only show available properties".
        chips.append("fc=2")
    if query.entire_home:
        chips.extend(("privacy_type=3", "ht_id=201"))

    # Booking prices children by age: group_children is the count and each
    # child needs its own repeated age parameter (0-17).
    params: list[tuple[str, str]] = [
        ("ss", query.location),
        ("checkin", query.check_in.isoformat()),
        ("checkout", query.check_out.isoformat()),
        ("group_adults", str(query.adults)),
        ("no_rooms", str(query.rooms)),
        ("group_children", str(len(query.child_ages))),
    ]
    params.extend(("age", str(age)) for age in query.child_ages)
    params.extend(
        [
            ("selected_currency", currency),
            ("lang", html_lang),
            ("order", "price"),
        ]
    )
    if chips:
        params.append(("nflt", ";".join(chips)))
    if query.child_ages:
        # Applied occupancy, reported beside the nflt filter chips above; the
        # ages themselves ride in the URL parameters, not in nflt.
        chips.append(f"group_children={len(query.child_ages)}")
        chips.extend(f"age={age}" for age in query.child_ages)
    return AppliedHotelFilters(
        chips=tuple(chips),
        url=f"{BOOKING_SEARCH_URL}?{urlencode(params)}",
        # Google-only filters have no Booking mapping yet; never drop them silently.
        not_applied=query.google_only_filters(),
        url_context="stay",
    )


class BookingHotelsSource:
    def __init__(
        self,
        state_dir: Path,
        session: Optional[ChromiumSession] = None,
        config: Optional[BrowserSessionConfig] = None,
        *,
        currency: str,
    ) -> None:
        self._state_dir = state_dir
        # Captured before any launch: a seeded state file already on disk
        # means member prices are expected from this source.
        self._seeded_state_present = (state_dir / BOOKING_STATE_FILENAME).exists()
        self._config = config or BrowserSessionConfig(
            state_filename=(
                BOOKING_STATE_FILENAME
                if self._seeded_state_present
                else BOOKING_PUBLIC_STATE_FILENAME
            ),
            locale=FETCH_LOCALE,
            html_lang=FETCH_LANGUAGE,
            currency=currency,
            viewport={"width": 1280, "height": 900},
            blocked_resource_types=BOOKING_BLOCKED_RESOURCE_TYPES,
            **env_config_kwargs(),  # type: ignore[arg-type]
        )
        self._session = session or ChromiumSession(state_dir, self._config)

    @property
    def config(self) -> BrowserSessionConfig:
        return self._config

    @staticmethod
    def _click_first_visible(page, selectors: Tuple[str, ...]) -> bool:
        for selector in selectors:
            try:
                button = page.locator(selector).first
                if button.count() > 0 and button.is_visible():
                    button.click(timeout=OVERLAY_CLICK_TIMEOUT_MS)
                    page.wait_for_timeout(OVERLAY_SETTLE_MS)
                    return True
            except Exception:
                continue
        return False

    @classmethod
    def _dismiss_overlays(cls, page) -> None:
        cls._click_first_visible(page, CONSENT_SELECTORS)
        cls._click_first_visible(page, DISMISS_SELECTORS)

    def _record_failure(self, page) -> None:
        url = ""
        html = ""
        with contextlib.suppress(Exception):
            url = str(getattr(page, "url", "") or "")
        with contextlib.suppress(Exception):
            html = page.content()
        write_text_atomic(f"url: {url}\n", self._state_dir / FAILURE_META_NAME)
        if html:
            write_text_atomic(html, self._state_dir / FAILURE_HTML_NAME)
        with contextlib.suppress(Exception):
            page.screenshot(path=str(self._state_dir / FAILURE_PNG_NAME))

    @staticmethod
    def _clean_link(link: Optional[str]) -> Optional[str]:
        if not link:
            return None
        absolute = urljoin("https://www.booking.com/", link)
        parsed = urlsplit(absolute)
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))

    @classmethod
    def _extract_card(cls, card) -> Optional[RawHotelCard]:
        title_element = card.query_selector('[data-testid="title"]')
        price_element = card.query_selector('[data-testid="price-and-discounted-price"]')
        if title_element is None:
            return None

        title = title_element.inner_text().strip()
        if not title:
            return None
        total_price = price_element.inner_text().strip() if price_element is not None else ""

        rating_element = card.query_selector('[data-testid="review-score"]')
        address_element = card.query_selector('[data-testid="address-link"]')
        if address_element is None:
            address_element = card.query_selector('[data-testid="address"]')
        link_element = card.query_selector('a[data-testid="title-link"]')

        rating = None
        if rating_element is not None:
            rating_text = rating_element.inner_text()
            rating = rating_text.splitlines()[0].strip() if rating_text else None
        address = address_element.inner_text().strip() if address_element is not None else None
        link = (
            cls._clean_link(link_element.get_attribute("href"))
            if link_element is not None
            else None
        )
        return RawHotelCard(
            title=title,
            address=address or None,
            total_price=total_price,
            rating=rating or None,
            details=card.inner_text(),
            link=link,
        )

    def _check_session(self, page, *, seeded: bool) -> ProviderSessionEvidence:
        """Observe the account session on the loaded results page.

        A seeded state file plus a page that proves signed out is an
        expired (or unloaded) member session: fail loudly rather than
        return public prices as the member's, and keep the anonymous
        browser state from overwriting the seeded file on close. Without
        a seed, and whenever the page does not prove signed out, the
        evidence is only reported; unknown never proves signed in.
        """
        html = ""
        with contextlib.suppress(Exception):
            html = page.content()
        evidence = detect_booking_session(html, seeded_state_present=seeded)
        if seeded and evidence.state is ProviderSessionState.SIGNED_OUT:
            with contextlib.suppress(Exception):
                self._session.persist_state_on_close = False
            raise BookingSessionExpired(
                "A seeded Booking session state file "
                f"({BOOKING_STATE_FILENAME}) existed before launch, but the "
                "results page shows a signed-out session, so these would be "
                "public prices, not member prices. Re-seed the signed-in "
                "session state, or delete that file to search public prices.",
                evidence,
            )
        return evidence

    @staticmethod
    def _has_empty_state(page) -> bool:
        for selector in EMPTY_STATE_SELECTORS:
            try:
                if page.locator(selector).first.is_visible():
                    return True
            except Exception:
                continue
        return False

    def fetch(
        self,
        query: HotelQuery,
        applied: AppliedHotelFilters,
        limit: int,
    ) -> HotelPage:
        if limit <= 0:
            raise ValueError("limit must be positive")
        # A state file seeded after construction still counts: it existed
        # before this launch, even if this source's browser config was
        # built for the public state file and cannot load it.
        seeded = self._seeded_state_present or (
            self._state_dir / BOOKING_STATE_FILENAME
        ).exists()
        page = self._session.new_page()
        try:
            page.goto(
                applied.url,
                wait_until="domcontentloaded",
                timeout=PAGE_TIMEOUT_MS,
            )
            _check_booking_access(page.content())
            self._dismiss_overlays(page)
            _check_stay_dates(page, query)
            result_selector = ", ".join((PROPERTY_CARD_SELECTOR,) + EMPTY_STATE_SELECTORS)
            try:
                page.locator(result_selector).first.wait_for(timeout=RESULTS_TIMEOUT_MS)
            except Exception as exc:
                self._record_failure(page)
                message = str(exc)
                if "timeout" in type(exc).__name__.casefold() or "timeout" in message.casefold():
                    raise BookingResultsTimeout(message) from exc
                raise
            _check_stay_dates(page, query)
            session_evidence = self._check_session(page, seeded=seeded)
            provider_cards = page.query_selector_all(PROPERTY_CARD_SELECTOR)
            if not provider_cards:
                if self._has_empty_state(page):
                    return HotelPage(cards=(), provider_session=session_evidence)
                self._record_failure(page)
                raise RuntimeError(
                    f"Booking results page {_page_where(page)} shows neither property cards nor "
                    "a known empty state, so availability is unknown. "
                    "A failure dump was saved in the state directory."
                )

            cards: list[RawHotelCard] = []
            for provider_card in provider_cards[:limit]:
                try:
                    extracted = self._extract_card(provider_card)
                    if extracted is not None:
                        cards.append(extracted)
                except Exception:
                    continue
            if not cards:
                self._record_failure(page)
                raise RuntimeError(
                    f"Booking results page {_page_where(page)} listed "
                    f"{len(provider_cards[:limit])} "
                    "property cards and none could be parsed, so availability is unknown. "
                    "A failure dump was saved in the state directory."
                )
            seen = len(provider_cards[:limit])
            errors: tuple[SearchError, ...] = ()
            if len(cards) < seen:
                errors = (
                    SearchError(
                        SearchErrorCode.CARDS_UNPARSED,
                        "Some Booking property cards could not be parsed.",
                        diagnostics={"seen": seen, "parsed": len(cards)},
                    ),
                )
            return HotelPage(
                cards=tuple(cards), page_errors=errors, provider_session=session_evidence
            )
        finally:
            with contextlib.suppress(Exception):
                page.close()

    def reset(self) -> None:
        self._session.reset()

    def close(self) -> None:
        self._session.close()
