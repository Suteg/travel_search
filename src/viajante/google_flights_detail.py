"""Browser detail search and the CSS card parser: the Playwright path behind fetch=detail."""

from __future__ import annotations

import contextlib
import re
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Sequence
from urllib.parse import urlsplit

from selectolax.lexbor import LexborHTMLParser

if TYPE_CHECKING:  # the browser extra is optional
    from playwright.sync_api import Page, Response

from viajante.browser import (
    BrowserSessionConfig,
    ChromiumSession,
    browser_headed,
    browser_profile_dir,
    env_config_kwargs,
    playwright_available,
)
from viajante.consent import save_browser_rejection
from viajante.control import (
    SearchDeadline,
    bounded_ms,
    checkpoint,
)
from viajante.google_capabilities import (
    GoogleFlightsUnsupported,
    matches_leg,
    validate_capabilities,
)
from viajante.google_flights import (
    SCRAPE_LANGUAGE,
    GoogleFlightsBlocked,
    GoogleFlightsMarkupError,
    NoFlightsFound,
    _retry_after_seconds,
    build_search_url,
    looks_blocked,
)
from viajante.google_flights_page import ds1_error_frame_status, parse_shopping_page
from viajante.google_flights_rpc import (
    CompactParseMiss,
    EmptyShoppingResults,
    RawFlightCard,
    ShoppingErrorFrame,
    raw_rpc_error_status,
)
from viajante.models import (
    FETCH_LOCALE,
    FlightLeg,
    MultiCity,
    RawJourneyLeg,
    RawLayover,
    RawSegment,
    RoundTrip,
    Trip,
)
from viajante.parsers import normalize_clock, parse_price
from viajante.ratelimit import (  # noqa: F401 - re-exported for callers and tests
    NOT_SENT,
    RATE_LIMIT_COOLDOWN_SECONDS,
    RATE_LIMIT_MAX_COOLDOWN_SECONDS,
    endpoint_label,
    note_rate_limited,
    rate_limit_advice,
    rate_limit_status,
)
from viajante.storage import default_state_dir

STATE_FILENAME = "pw_state_google.json"


PAGE_TIMEOUT_MS = 60_000


CONSENT_CLICK_TIMEOUT_MS = 5_000


CONSENT_SETTLE_MS = 1_500


# A results page that has finished loading but shows neither results nor an empty state is
# markup drift. Wait this long for the markers before calling it drift; a page still loading
# keeps the full PAGE_TIMEOUT_MS.
READY_PROBE_MS = 20_000


# Tiny unknown shells are a block, not a results-page parse.
_SHORT_SHELL_CHARS = 200


_SHORT_SHELL_MARK = "short unknown shell"


RESULTS_SELECTOR = ".eQ35Ce"


EMPTY_STATE_SELECTOR = "div.QEk4oc.BgYkof"


READY_SELECTOR = f"{RESULTS_SELECTOR}, {EMPTY_STATE_SELECTOR}"


# Multi-city clicks through one board per extra journey; the budget keeps total
# selections on the round-trip scale (~8) regardless of leg count.
_MULTI_CLICK_BUDGET = 8


EMPTY_STATE_TEXT = "No options matching your search"


SECTION_SELECTOR = 'div[jsname="IWWDBc"], div[jsname="YdtKid"]'


CARD_SELECTOR = "ul.Rk10dc li"


# Multi-city boards render their rows without the results container, so a board
# is ready when either the container, the empty state, or a row is attached.
BOARD_READY_SELECTOR = (
    f"""{READY_SELECTOR}, {CARD_SELECTOR}, :text-is("Oops, something went wrong.")"""
)


AIRLINE_SELECTOR = "div.sSHqwe.tPgKwe.ogfYpf span"


TIME_SELECTOR = "span.mv1WYe div"


DURATION_SELECTOR = "div.Ak5kof div"


STOPS_SELECTOR = ".BbR8Ec .ogfYpf"


PRICE_SELECTOR = ".YMlIz.FpEdX"


# HTML fallback cards put the layover sentence on the link aria-label and the
# flown slices on the Travel Impact Model URL. Both are owned card text.
_ARIA_LAYOVER = re.compile(
    r"Layover \(\d+ of \d+\) is an? (?:(\d+) hr(?: (\d+) min)?|(\d+) min) "
    r"layover at .+? in ([^.]+)\.",
    re.IGNORECASE,
)


_IMPACT_SLICE = re.compile(r"([A-Z]{3})-([A-Z]{3})-([A-Z0-9]{2,3})-(\d{1,4}[A-Z]?)-(\d{8})")


# Reject only. AGENTS.md asks for the most privacy-preserving consent choice, so an
# Accept control is never clicked. The explore browser reuses this helper.
CONSENT_SELECTORS = [
    'text="Reject all"',
    'text="Rechazar todo"',
    'button:has-text("Reject")',
]


def _is_wait_timeout(exc: BaseException) -> bool:
    """Playwright timeouts do not subclass the builtin ``TimeoutError``."""
    if isinstance(exc, TimeoutError):
        return True
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
    except ImportError:
        return False
    return isinstance(exc, PlaywrightTimeout)


class BrowserWarmupUnavailable(RuntimeError):
    """The browser extra/Chromium needed for sync warm-up is not installed."""


def _is_sync_url(url: str) -> bool:
    parts = urlsplit(url or "")
    return parts.path == "/sgsync" and (
        parts.hostname == "google.com" or (parts.hostname or "").endswith(".google.com")
    )


def _is_context_destroyed(exc: BaseException) -> bool:
    text = str(exc).casefold()
    return "execution context was destroyed" in text or "context was destroyed" in text


def _settle_sync(page: Page) -> None:
    """Let Google's /sgsync JS check finish and navigate back, bounded.

    The sync page redirects itself once its script runs; evaluating during
    that navigation destroys the execution context. Wait for the URL to
    leave /sgsync (or load state to settle) instead of racing it. A sync
    page that never completes is a block, distinct from a loaded board.
    """
    for _ in range(3):
        checkpoint()
        if not _is_sync_url(getattr(page, "url", "") or ""):
            return
        try:
            page.wait_for_url(
                lambda url: not _is_sync_url(url),
                timeout=bounded_ms(PAGE_TIMEOUT_MS),
            )
        except SearchDeadline:
            raise
        except Exception as exc:
            checkpoint()
            if _is_sync_url(getattr(page, "url", "") or ""):
                raise GoogleFlightsBlocked(
                    "Google Flights sync verification did not complete in the browser. "
                    "Flight results did not load; availability is unknown."
                ) from exc
    if _is_sync_url(getattr(page, "url", "") or ""):
        raise GoogleFlightsBlocked(
            "Google Flights sync verification did not complete in the browser. "
            "Flight results did not load; availability is unknown."
        )


def _evaluate(page: Page, script: str, arg=None):
    """page.evaluate that survives a sync/consent navigation destroying context."""
    last: BaseException | None = None
    for _ in range(3):
        checkpoint()
        _settle_sync(page)
        try:
            return page.evaluate(script) if arg is None else page.evaluate(script, arg)
        except SearchDeadline:
            raise
        except Exception as exc:
            if not _is_context_destroyed(exc):
                raise
            last = exc
            checkpoint()
            _settle_sync(page)
            with contextlib.suppress(Exception):
                page.wait_for_load_state("domcontentloaded", timeout=bounded_ms(PAGE_TIMEOUT_MS))
    raise GoogleFlightsMarkupError(
        "Browser page kept navigating (sync verification) while it was being read. "
        "Flight results did not load; availability is unknown."
    ) from last


def _goto_settled(page: Page, url: str) -> None:
    page.goto(url, wait_until="domcontentloaded", timeout=bounded_ms(PAGE_TIMEOUT_MS))
    _settle_sync(page)


def _text_or_none(node) -> Optional[str]:
    if node is None:
        return None
    text = node.text(strip=True)
    return text or None


def _aria_layover(label: str) -> tuple[Optional[str], Optional[float]]:
    best_city: Optional[str] = None
    best_hours: Optional[float] = None
    for match in _ARIA_LAYOVER.finditer(label):
        hours_text, mins_text, only_mins, city = match.groups()
        if only_mins:
            hours = int(only_mins) / 60.0
        elif hours_text:
            hours = int(hours_text) + (int(mins_text) / 60.0 if mins_text else 0.0)
        else:
            continue
        if best_hours is None or hours > best_hours:
            best_hours = hours
            best_city = city.strip() or None
    return best_city, best_hours


def _impact_date(text: str) -> Optional[date]:
    if len(text) != 8 or not text.isdigit():
        return None
    try:
        return date(int(text[0:4]), int(text[4:6]), int(text[6:8]))
    except ValueError:
        return None


def _impact_segments(item) -> tuple[RawSegment, ...]:
    node = item.css_first("[data-travelimpactmodelwebsiteurl]")
    if node is None:
        return ()
    url = node.attributes.get("data-travelimpactmodelwebsiteurl") or ""
    segments: list[RawSegment] = []
    for origin, dest, code, number, day in _IMPACT_SLICE.findall(url):
        if not any(char.isalpha() for char in code):
            continue
        on = _impact_date(day)
        if on is None:
            continue
        segments.append(
            RawSegment(
                origin=origin,
                destination=dest,
                flight_number=f"{code}{number}",
                departure_date=on,
                carrier=code,
            )
        )
    return tuple(segments)


def _extract_card(item) -> Optional[RawFlightCard]:
    price = _text_or_none(item.css_first(PRICE_SELECTOR))
    if price is None:
        return None
    times = item.css(TIME_SELECTOR)
    departure = _text_or_none(times[0]) if len(times) > 0 else None
    arrival = _text_or_none(times[1]) if len(times) > 1 else None
    duration = _text_or_none(item.css_first(DURATION_SELECTOR))
    stops = _text_or_none(item.css_first(STOPS_SELECTOR))
    label_node = item.css_first("[aria-label]")
    label = ""
    if label_node is not None:
        label = label_node.attributes.get("aria-label") or ""
    layover_city, layover_hours = _aria_layover(label)
    segments = _impact_segments(item)
    flight_numbers = (
        tuple(segment.flight_number for segment in segments if segment.flight_number) or None
    )
    legs: tuple[RawJourneyLeg, ...] = ()
    if segments or layover_city is not None or layover_hours is not None:
        layovers: tuple[RawLayover, ...] = ()
        if layover_city is not None or layover_hours is not None:
            layovers = (RawLayover(city=layover_city, hours=layover_hours),)
        legs = (
            RawJourneyLeg(
                departure=departure,
                arrival=arrival,
                duration=duration,
                stops=stops,
                segments=segments,
                layovers=layovers,
            ),
        )
    return RawFlightCard(
        airline=_text_or_none(item.css_first(AIRLINE_SELECTOR)),
        departure=departure,
        arrival=arrival,
        duration=duration,
        stops=stops,
        price=price,
        layover_city=layover_city,
        layover_hours=layover_hours,
        flight_numbers=flight_numbers,
        legs=legs,
    )


def _has_empty_state(parser: LexborHTMLParser) -> bool:
    if parser.css_first(EMPTY_STATE_SELECTOR) is not None:
        return True
    body = parser.body
    if body is None:
        return False
    return EMPTY_STATE_TEXT.casefold() in body.text(separator=" ").casefold()


def extract_main_html(html: str) -> str:
    parser = LexborHTMLParser(html)
    main = parser.css_first('[role="main"]')
    if main is None:
        return html
    return main.html or html


def parse_http_flight_cards(html: str) -> tuple[RawFlightCard, ...]:
    return parse_flight_cards(extract_main_html(html))


def _multi_identity(card: RawFlightCard) -> tuple[object, ...]:
    """Owned segment routes/numbers/dates and the board's departure clock."""
    departure = normalize_clock(card.departure)
    if departure is None or len(card.legs) != 1 or not card.legs[0].segments:
        raise GoogleFlightsMarkupError("The selected journey has an incomplete identity.")
    segments = card.legs[0].segments
    identity = tuple(
        (s.origin, s.destination, s.departure_date, s.carrier, s.flight_number) for s in segments
    )
    if any(value is None or value == "" for row in identity for value in row):
        raise GoogleFlightsMarkupError("The selected journey has an incomplete identity.")
    return departure, identity


def _multi_row_index(board: Sequence[tuple[int, RawFlightCard]], wanted: RawFlightCard) -> int:
    """DOM index of the board row matching the complete owned identity.

    Google repeats the same journey in several sections (Best / Top /
    Other), so identical identity rows are normal, not ambiguity: rows
    that also agree on arrival, airline and price are the same journey
    and any of them is the same click. Price separates genuinely
    different offers of one journey. Fail closed only when no row
    matches the wanted price, i.e. the offers are indistinguishable
    from the wanted one yet priced differently.
    """
    identity = _multi_identity(wanted)
    matches = []
    for index, card in board:
        try:
            same = _multi_identity(card) == identity
        except GoogleFlightsMarkupError:
            continue
        if same:
            matches.append((index, card))
    if not matches:
        raise GoogleFlightsMarkupError(
            "The selected journey no longer appears on the reloaded board."
        )
    if len(matches) == 1:
        return matches[0][0]
    # Secondary identity: arrival clock and airline, when the wanted
    # card carries them and at least one match agrees.
    arrival = normalize_clock(wanted.arrival)
    if arrival is not None:
        narrowed = [(i, c) for i, c in matches if normalize_clock(c.arrival) == arrival]
        if narrowed:
            matches = narrowed
    if wanted.airline:
        narrowed = [
            (i, c)
            for i, c in matches
            if (c.airline or "").casefold() == wanted.airline.casefold()
        ]
        if narrowed:
            matches = narrowed
    if len(matches) == 1:
        return matches[0][0]
    wanted_price = parse_price(wanted.price)
    if wanted_price is not None:
        priced = [(i, c) for i, c in matches if parse_price(c.price) == wanted_price]
        if priced:
            # Same journey, same price (section duplicates): equivalent.
            return priced[0][0]
    raise GoogleFlightsMarkupError("The selected journey is ambiguous on the reloaded board.")


def parse_flight_cards(html: str) -> tuple[RawFlightCard, ...]:
    parser = LexborHTMLParser(html)
    cards: list[RawFlightCard] = []
    for section in parser.css(SECTION_SELECTOR):
        for item in section.css(CARD_SELECTOR):
            card = _extract_card(item)
            if card is not None:
                cards.append(card)
    if cards:
        return tuple(cards)
    # Empty result lists and grounded empty-state copy both mean no flights.
    # Unknown shells without either signal are markup drift, except a tiny
    # shell which is a block, not a parse of a results page.
    empty_state = _has_empty_state(parser)
    if empty_state or parser.css_first("ul.Rk10dc") is not None:
        raise NoFlightsFound(EMPTY_STATE_TEXT if empty_state else "")
    n = len(html)
    if n < _SHORT_SHELL_CHARS:
        raise GoogleFlightsBlocked(
            f"Google Flights returned a {_SHORT_SHELL_MARK} ({n} chars of main HTML)"
        )
    raise GoogleFlightsMarkupError(f"no results grid and no empty state in {n} chars of main HTML")


_DETAIL_UNPROVEN = (
    "bags",
    "carry_on",
    "airlines",
    "exclude_airlines",
    "alliances",
    "exclude_alliances",
)


class GoogleFlightsSource:
    def __init__(
        self,
        state_dir: Path,
        session: Optional[ChromiumSession] = None,
        config: Optional[BrowserSessionConfig] = None,
        *,
        currency: str,
        country: Optional[str] = None,
        proxy: Optional[str] = None,
        browser_json: bool = False,
    ) -> None:
        # browser_json (--fetch browser): read the board's ds:1 JSON payload
        # first, DOM cards only as fallback/click targets. detail keeps DOM.
        self._browser_json = browser_json
        self._config = config or BrowserSessionConfig(
            state_filename=STATE_FILENAME,
            locale=FETCH_LOCALE,
            html_lang=SCRAPE_LANGUAGE,
            currency=currency,
            proxy=proxy,
            country=country,
            profile_dir=browser_profile_dir(state_dir),
            headed=browser_headed(),
            **env_config_kwargs(),  # type: ignore[arg-type]
        )
        self._session = session or ChromiumSession(state_dir, self._config)
        self._responses: list[Response] = []
        self.partial_error: Optional[BaseException] = None
        self.scope_bound = False
        self._query_meta: dict[Trip, tuple[BaseException | None, bool]] = {}

    @property
    def config(self) -> BrowserSessionConfig:
        return self._config

    def fetch(self, trip: Trip) -> tuple[RawFlightCard, ...]:
        # Detail reads no page echo, so a bag or carrier filter it sends stays unproven.
        unproven = [key for key in _DETAIL_UNPROVEN if getattr(trip, key, None) is not None]
        if unproven:
            raise GoogleFlightsUnsupported(
                "Not sent. Browser detail cannot verify these requested capabilities: "
                + ", ".join(unproven)
                + ". The public-page sweep verifies carry-on and airline or alliance includes."
            )
        # The public page bootstraps no multi-city results; the browser UI renders them.
        validate_capabilities(trip, allow_multi_city=True)
        if isinstance(trip, (MultiCity, RoundTrip)):
            return self._fetch_multi(trip)
        if self._browser_json:
            html = self._fetch_html(
                build_search_url(
                    trip,
                    html_lang=self._config.html_lang,
                    currency=self._config.currency,
                    country=self._config.country,
                ),
                trip,
                full=True,
            )
            return self._browser_oneway_cards(html, trip)
        return parse_flight_cards(
            self._fetch_html(
                build_search_url(
                    trip,
                    html_lang=self._config.html_lang,
                    currency=self._config.currency,
                    country=self._config.country,
                ),
                trip,
            )
        )

    def _check_pause(self) -> None:
        checkpoint()
        state = rate_limit_status()
        if state is not None:
            raise GoogleFlightsBlocked(
                rate_limit_advice(state, sent=False),
                status=429,
                retry_until=state["until"],
                diagnostics={
                    "request_sent": False,
                    "attempts": 0,
                    "cooldown_basis": state.get("basis"),
                },
            )

    def _observe(self, response: Response) -> None:
        # Keep handles only. Playwright cannot read the body until it has arrived.
        parts = urlsplit(response.url)
        if parts.hostname != "www.google.com":
            return
        if (
            parts.path
            == "/_/FlightsFrontendUi/data/travel.frontend.flights."
            "FlightsFrontendService/GetShoppingResults"
            or (response.status == 429 and response.request.resource_type == "document")
        ):
            self._responses.append(response)

    def _check_board(self, page: Page) -> None:
        # Observe only the page's own responses. Never send or replay an RPC.
        pending, self._responses = self._responses, []
        for response in pending:
            rpc = None
            if response.status != 429:
                try:
                    rpc = raw_rpc_error_status(response.text())
                except SearchDeadline:
                    raise
                except Exception:
                    checkpoint()
                    continue
                if rpc != 13:
                    continue
            checkpoint()
            endpoint = endpoint_label(response.url)
            state = None
            if not self._config.proxy:
                state = (
                    note_rate_limited(_retry_after_seconds(response), endpoint=endpoint)
                    if response.status == 429
                    else note_rate_limited(
                        basis="heuristic_rpc_13", cause="rpc_13", endpoint=endpoint
                    )
                )
            raise GoogleFlightsBlocked(
                rate_limit_advice(state) if state else "Google paused this browser request.",
                status=429,
                retry_until=state["until"] if state else None,
                diagnostics={
                    "request_sent": True,
                    "attempts": 1,
                    "http_status": response.status,
                    "rpc_status": rpc,
                    "endpoint": endpoint,
                    "cooldown_basis": state.get("basis") if state else None,
                },
            )
        if (
            hasattr(page, "get_by_text")
            and page.get_by_text("Oops, something went wrong.", exact=True).first.is_visible()
        ):
            raise GoogleFlightsMarkupError("Google could not load the requested flight board.")

    def _fetch_multi(self, trip: MultiCity | RoundTrip) -> tuple[RawFlightCard, ...]:
        """Complete round-trip and multi-city packages by clicking through the real board UI.

        The public results page returns a shell for multi-city searches; the
        browser renders each journey's board after the previous selection. Each
        emitted card is a complete provider package: every journey leg comes
        from an owned board row echoed against the request, priced by the
        provider's own package total on the last board (never a sum of one-way
        fares). Coverage is bounded to a few first-journey candidates; middle
        journeys take their cheapest displayed continuation. Completed packages
        survive a failed follow-up.
        """
        self._check_pause()
        self.partial_error = None
        self.scope_bound = True  # Bounded first-journey coverage, like the RT cap.
        url = build_search_url(
            trip,
            html_lang=self._config.html_lang,
            currency=self._config.currency,
            country=self._config.country,
        )
        page = self._session.new_page()
        self._responses.clear()
        if hasattr(page, "on"):
            page.on("response", self._observe)
        complete: list[RawFlightCard] = []
        try:
            _goto_settled(page, url)
            if "consent.google" in page.url:
                self._dismiss_consent(page)
                _settle_sync(page)
            if looks_blocked("", page.url):
                self._check_board(page)
                raise GoogleFlightsBlocked("Google Flights blocked the browser request.")
            if isinstance(trip, RoundTrip):
                self._restore_airports(page, trip)
            leaders = sorted(
                self._multi_board(page, trip.legs[0], trip),
                key=lambda ic: parse_price(ic[1].price) or float("inf"),
            )
            budget = max(2, _MULTI_CLICK_BUDGET // (len(trip.legs) - 1))
            for index, (_first_index, leader) in enumerate(leaders[:budget]):
                checkpoint()
                try:
                    if index:
                        self._multi_reset(page, url, trip)
                    # Re-locate the candidate on the (re)loaded board by owned
                    # identity; row order is not guaranteed across reloads.
                    board = self._multi_board(page, trip.legs[0], trip)
                    dom_index = _multi_row_index(board, leader)
                    selected_leader = next(card for row, card in board if row == dom_index)
                    path = [selected_leader.legs[0]]
                    self._multi_click(page, dom_index)
                    for leg in trip.legs[1:-1]:
                        checkpoint()
                        continuations = sorted(
                            self._multi_board(page, leg, trip),
                            key=lambda ic: parse_price(ic[1].price) or float("inf"),
                        )
                        next_index, next_card = continuations[0]
                        path.append(next_card.legs[0])
                        self._multi_click(page, next_index)
                    finals = self._multi_board(page, trip.legs[-1], trip)
                except SearchDeadline:
                    if not complete:
                        raise
                    self.partial_error = SearchDeadline()
                    break
                except Exception as exc:
                    self.partial_error = exc
                    if isinstance(exc, GoogleFlightsBlocked):
                        break
                else:
                    for _last_index, last in finals:
                        selected = tuple(path) + (last.legs[0],)
                        complete.append(
                            replace(
                                selected_leader,
                                price=last.price,
                                booking_token=last.booking_token,
                                legs=selected,
                                flight_numbers=tuple(
                                    segment.flight_number
                                    for journey in selected
                                    for segment in journey.segments
                                    if segment.flight_number
                                ),
                            )
                        )
            if not complete:
                if self.partial_error is not None and not isinstance(
                    self.partial_error, NoFlightsFound
                ):
                    raise self.partial_error
                raise GoogleFlightsMarkupError(
                    "No complete flight package was proved by the browser pages."
                )
        finally:
            with contextlib.suppress(Exception):
                page.close()
        self._query_meta[trip] = (self.partial_error, self.scope_bound)
        return tuple(complete)


    def _verify_occupancy(self, html: str, trip: Trip) -> None:
        """Passenger echo on the browser board, same labels sweep verifies."""
        root = LexborHTMLParser(html)
        occupancy = {
            "Number of adult passengers": trip.adults,
            "Number of children aged 2 to 11": trip.children,
            "Number of infants in their own seat": trip.infants_in_seat,
            "Number of infants on lap": trip.infants_on_lap,
        }
        for label, expected in occupancy.items():
            node = root.css_first(f'[aria-label="{label}"]')
            echoed = node.attributes.get("aria-valuenow") if node is not None else None
            if echoed is None and node is not None:
                live = node.css_first('[aria-live="polite"]')
                echoed = None if live is None else live.text(strip=True)
            if echoed is None or str(echoed).strip() != str(expected):
                raise GoogleFlightsMarkupError(
                    "Browser page did not echo the requested passenger occupancy."
                )

    def _json_cards(self, html: str, trip: Trip) -> tuple[RawFlightCard, ...] | None:
        """ds:1 JSON cards from the browser page, or None to fall back to DOM.

        The payload is extracted as balanced JSON, never executed. An error
        frame is a provider block, not a DOM-fallback case.
        """
        if ds1_error_frame_status(html) is not None:
            raise GoogleFlightsBlocked(
                "Google Flights paused this browser request. Availability is unknown."
            )
        try:
            cards = parse_shopping_page(html, currency=self._config.currency)
        except EmptyShoppingResults as exc:
            raise NoFlightsFound() from exc
        except ShoppingErrorFrame as exc:
            raise GoogleFlightsBlocked(
                "Google Flights paused this browser request. Availability is unknown."
            ) from exc
        except CompactParseMiss:
            return None
        self._verify_occupancy(html, trip)
        return cards

    def _browser_oneway_cards(self, html: str, trip: Trip) -> tuple[RawFlightCard, ...]:
        cards = self._json_cards(html, trip)
        if cards is None:
            return parse_flight_cards(extract_main_html(html))
        matched = tuple(card for card in cards if matches_leg(card, trip.legs[0]))
        if not matched:
            raise GoogleFlightsMarkupError(
                "Browser JSON rows did not prove the requested route, date and stops."
            )
        return matched

    @staticmethod
    def _card_identity(card: RawFlightCard) -> tuple[object, ...] | None:
        if len(card.legs) != 1 or not card.legs[0].segments:
            return None
        segments = card.legs[0].segments
        identity = tuple(
            (s.origin, s.destination, s.departure_date, s.flight_number) for s in segments
        )
        if any(value is None or value == "" for row in identity for value in row):
            return None
        return normalize_clock(card.departure), identity

    def _json_board(
        self, html: str, leg: FlightLeg, trip: Trip
    ) -> list[tuple[int, RawFlightCard]] | None:
        """JSON board rows paired with DOM indexes for clicking, or None.

        Round-trip UX: the outbound board lists outbound journeys; return
        options exist only after clicking one. JSON gives structured rows,
        the DOM row is the click target — pairing is by owned identity
        (segments + departure clock), never by position alone.
        """
        cards = self._json_cards(html, trip)
        if cards is None:
            return None
        matched = [card for card in cards if matches_leg(card, leg)]
        if not matched:
            return None
        parser = LexborHTMLParser(extract_main_html(html))
        dom: dict[tuple[object, ...], int] = {}
        for position, item in enumerate(parser.css(CARD_SELECTOR)):
            dom_card = _extract_card(item)
            if dom_card is None:
                continue
            identity = self._card_identity(dom_card)
            if identity is not None and identity not in dom:
                dom[identity] = position
        board: list[tuple[int, RawFlightCard]] = []
        for card in matched:
            identity = self._card_identity(card)
            if identity is None or identity not in dom:
                return None  # unclickable JSON row: DOM board owns this board
            board.append((dom[identity], card))
        return board

    def _multi_board(
        self, page: Page, leg: FlightLeg, trip: Trip | None = None
    ) -> list[tuple[int, RawFlightCard]]:
        """(DOM row index, card) pairs echoing the requested journey leg.

        The index counts every ``ul.Rk10dc li`` in document order so the row can
        be clicked back with ``locator(CARD_SELECTOR).nth(index)``.
        """
        try:
            page.locator(BOARD_READY_SELECTOR).first.wait_for(timeout=bounded_ms(PAGE_TIMEOUT_MS))
        except SearchDeadline:
            raise
        except Exception as exc:
            if _is_wait_timeout(exc):
                self._check_board(page)
                checkpoint()  # a wait the deadline cut short is a deadline, not a drifted board
            raise
        checkpoint()
        self._check_board(page)
        if self._browser_json and trip is not None:
            full = _evaluate(page, "() => document.documentElement?.outerHTML || ''")
            board = self._json_board(full, leg, trip)
            if board:
                return board
        html = _evaluate(page, "() => document.querySelector('[role=\"main\"]')?.innerHTML || ''")
        matched: list[tuple[int, RawFlightCard]] = []
        parser = LexborHTMLParser(html)
        for position, item in enumerate(parser.css(CARD_SELECTOR)):
            card = _extract_card(item)
            if card is not None and matches_leg(card, leg):
                matched.append((position, card))
        if not matched:
            raise GoogleFlightsMarkupError(
                "Browser board rows did not prove the requested journey."
            )
        return matched

    def metadata_for(self, trip: Trip):
        return self._query_meta.get(trip, (None, False))

    @staticmethod
    def _multi_sig(page: Page) -> str:
        return _evaluate(
            page,
            "() => {"
            "const m = document.querySelector('[role=\"main\"]');"
            "if (!m) return '';"
            "const h = m.querySelector('h3');"
            "const r = m.querySelector('ul.Rk10dc li');"
            "return (h ? h.textContent : '') + '|' + (r ? r.textContent : '');}",
        )

    @staticmethod
    def _human_click(page: Page, locator) -> None:
        """Scroll, move, pause, click — bounded jitter, plain click fallback.

        Behavioral detection flags instant synthetic clicks; a short
        human-ish approach costs under a second per candidate.
        """
        import random

        try:
            locator.scroll_into_view_if_needed(timeout=bounded_ms(5000))
            box = locator.bounding_box(timeout=bounded_ms(5000))
            if box:
                x = box["x"] + box["width"] * random.uniform(0.3, 0.7)
                y = box["y"] + box["height"] * random.uniform(0.3, 0.7)
                page.mouse.move(x, y, steps=random.randint(8, 20))
                page.wait_for_timeout(random.randint(250, 700))
                page.mouse.click(x, y, delay=random.randint(40, 120))
                return
        except Exception:
            checkpoint()
        locator.click(timeout=bounded_ms(CONSENT_CLICK_TIMEOUT_MS))

    def _multi_click(self, page: Page, dom_index: int) -> None:
        """Click one board row and wait for the board to advance."""
        self._check_pause()
        prev_sig = self._multi_sig(page)
        self._human_click(page, page.locator(CARD_SELECTOR).nth(dom_index))
        try:
            page.wait_for_function(
                "(prev) => {"
                "const m = document.querySelector('[role=\"main\"]');"
                "if (!m) return false;"
                "const h = m.querySelector('h3');"
                "const r = m.querySelector('ul.Rk10dc li');"
                "const sig = (h ? h.textContent : '') + '|' + (r ? r.textContent : '');"
                "return (r !== null && sig !== prev) || "
                "m.innerText.includes('Oops, something went wrong.');}",
                arg=prev_sig,
                timeout=bounded_ms(PAGE_TIMEOUT_MS),
            )
        except SearchDeadline:
            raise
        except Exception as exc:
            checkpoint()  # a wait the deadline cut short is a deadline, not a drifted board
            self._check_board(page)
            raise GoogleFlightsMarkupError(
                "The clicked board did not advance to the next journey."
            ) from exc

    def _multi_reset(self, page: Page, url: str, trip: Trip | None = None) -> None:
        """Return to the first journey's board for the next candidate."""
        self._check_pause()
        try:
            _goto_settled(page, url)
            if looks_blocked("", page.url):
                self._check_board(page)
                raise GoogleFlightsBlocked("Google Flights blocked the browser request.")
            if isinstance(trip, RoundTrip):
                self._restore_airports(page, trip)
            page.locator(BOARD_READY_SELECTOR).first.wait_for(timeout=bounded_ms(PAGE_TIMEOUT_MS))
        except (SearchDeadline, GoogleFlightsBlocked):
            raise
        except Exception as exc:
            checkpoint()  # a wait the deadline cut short is a deadline, not a drifted board
            self._check_board(page)
            raise GoogleFlightsMarkupError("Could not reload the first journey board.") from exc

    def reset(self) -> None:
        self._session.reset()

    def close(self) -> None:
        self._session.close()

    def _restore_airports(self, page: Page, trip: Trip) -> None:
        """Google sometimes opens a dated form with both airport inputs blank."""
        blank = _evaluate(
            page,
            """() => ['Where from', 'Where to'].every(label => {
            const input = document.querySelector('input[aria-label^="' + label + '"]');
            return input && input.value === '' && input.getClientRects().length > 0;
        })""",
        )
        if blank is not True:
            return
        leg = trip.legs[0]
        for label, code in (("Where from", leg.origin), ("Where to", leg.destination)):
            checkpoint()
            field = page.locator(f'input[aria-label^="{label}"]').first
            field.click(timeout=bounded_ms(5000))
            editor = page.locator('input[role="combobox"][aria-expanded="true"]:visible')
            editor.fill(code, timeout=bounded_ms(5000))
            # The airport code is a separate span; a city name containing it is not a match.
            option = page.locator('[role="option"]:visible').filter(
                has=page.get_by_text(code, exact=True)
            )
            option.click(timeout=bounded_ms(6000))
            page.locator(f'input[aria-label^="{label}"][aria-label$=" {code}"]').first.wait_for(
                timeout=bounded_ms(5000)
            )
        page.get_by_role("button", name="Search", exact=True).first.click(timeout=bounded_ms(5000))
        page.locator(BOARD_READY_SELECTOR).first.wait_for(timeout=bounded_ms(READY_PROBE_MS))
        self._check_board(page)

    def _fetch_html(self, url: str, trip: Trip | None = None, *, full: bool = False) -> str:
        self._check_pause()
        page = self._session.new_page()
        self._responses.clear()
        if hasattr(page, "on"):
            page.on("response", self._observe)
        try:
            try:
                _goto_settled(page, url)
                if "consent.google" in page.url:
                    self._dismiss_consent(page)
                    _settle_sync(page)
                if looks_blocked("", page.url):
                    self._check_board(page)
                    raise GoogleFlightsBlocked("Google Flights blocked the browser request.")
                if trip is not None:
                    self._restore_airports(page, trip)
                self._await_results(page)
                self._check_board(page)
                return _evaluate(
                    page,
                    "() => document.documentElement?.outerHTML || ''"
                    if full
                    else "() => document.querySelector('[role=\"main\"]')?.innerHTML || ''",
                )
            except SearchDeadline:
                raise
            except Exception as exc:
                if _is_wait_timeout(exc):
                    checkpoint()
                    self._check_board(page)
                raise
        finally:
            with contextlib.suppress(Exception):
                page.close()

    @staticmethod
    def _await_results(page) -> None:
        ready = page.locator(BOARD_READY_SELECTOR).first
        try:
            ready.wait_for(timeout=bounded_ms(READY_PROBE_MS))
            return
        except SearchDeadline:
            raise
        except Exception as exc:
            if not _is_wait_timeout(exc):
                raise
        checkpoint()  # a wait the deadline cut short is a deadline, not a drifted board
        if _evaluate(page, "() => document.readyState") == "complete":
            raise GoogleFlightsMarkupError(
                "Results page finished loading with no results grid and no empty state."
            )
        try:
            ready.wait_for(timeout=bounded_ms(PAGE_TIMEOUT_MS))
        except SearchDeadline:
            raise
        except Exception as exc:
            if _is_wait_timeout(exc):
                checkpoint()
            raise

    @staticmethod
    def _dismiss_consent(page) -> None:
        declined = False
        for selector in CONSENT_SELECTORS:
            try:
                click_ms = bounded_ms(CONSENT_CLICK_TIMEOUT_MS)
                button = page.locator(selector).first
                if button.count() > 0:
                    button.click(timeout=click_ms)
                    declined = True
                    break
            except SearchDeadline:
                raise
            except Exception:
                checkpoint()
                continue
        page.wait_for_timeout(bounded_ms(CONSENT_SETTLE_MS))
        if declined:
            with contextlib.suppress(AttributeError, OSError):
                save_browser_rejection(page)


def warm_google_search(
    url: str,
    *,
    currency: str,
    country: Optional[str] = None,
    proxy: Optional[str] = None,
    state_dir: Optional[Path] = None,
    session: Optional[ChromiumSession] = None,
) -> bool:
    """Open a search URL in headless Chromium so /sgsync JS can complete.

    Warm-up only: no fares are read here; the sweep retry owns the result.
    Browser storage state persists in pw_state_google.json (0600) so the
    next search reuses the verified session instead of warming every time.
    Raises BrowserWarmupUnavailable when the browser extra is missing, and
    GoogleFlightsBlocked on 429/sync-that-never-completes (never retried).
    """
    if session is None and not playwright_available():
        raise BrowserWarmupUnavailable(
            "browser warm-up unavailable: install viajante[browser] and Chromium "
            "(playwright install chromium)"
        )
    checkpoint()
    state = rate_limit_status()
    if state is not None and not proxy:
        raise GoogleFlightsBlocked(
            rate_limit_advice(state, sent=False),
            status=429,
            retry_until=state["until"],
            diagnostics={
                "request_sent": False,
                "attempts": 0,
                "cooldown_basis": state.get("basis"),
            },
        )
    own_session = session is None
    if session is None:
        warm_state_dir = state_dir or default_state_dir()
        config = BrowserSessionConfig(
            state_filename=STATE_FILENAME,
            locale=FETCH_LOCALE,
            html_lang=SCRAPE_LANGUAGE,
            currency=currency,
            proxy=proxy,
            country=country,
            profile_dir=browser_profile_dir(warm_state_dir),
            headed=browser_headed(),
            **env_config_kwargs(),  # type: ignore[arg-type]
        )
        session = ChromiumSession(warm_state_dir, config)
    page = session.new_page()
    statuses: list[int] = []

    def _observe(response) -> None:
        if response.status == 429 and response.request.resource_type == "document":
            statuses.append(429)

    try:
        if hasattr(page, "on"):
            page.on("response", _observe)
        try:
            _goto_settled(page, url)
        except Exception as exc:
            if "executable" in str(exc).casefold() or "playwright install" in str(exc).casefold():
                raise BrowserWarmupUnavailable(
                    "browser warm-up unavailable: Chromium is not installed "
                    "(playwright install chromium)"
                ) from exc
            raise
        if "consent.google" in (page.url or ""):
            GoogleFlightsSource._dismiss_consent(page)
            _settle_sync(page)
        if statuses:
            state = None if proxy else note_rate_limited(endpoint=endpoint_label(url))
            raise GoogleFlightsBlocked(
                rate_limit_advice(state) if state else "Google paused this browser request.",
                status=429,
                retry_until=state["until"] if state else None,
                diagnostics={"request_sent": True, "attempts": 1, "http_status": 429},
            )
        if looks_blocked("", page.url or ""):
            raise GoogleFlightsBlocked("Google Flights blocked the browser warm-up request.")
        # Let the board's own scripts settle, bounded; results are not read.
        with contextlib.suppress(Exception):
            page.wait_for_load_state("domcontentloaded", timeout=bounded_ms(READY_PROBE_MS))
        _settle_sync(page)
        session.persist_state()
        return True
    finally:
        with contextlib.suppress(Exception):
            page.close()
        if own_session:
            session.close()
