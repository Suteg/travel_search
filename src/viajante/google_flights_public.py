"""Google Flights public-page transport, without unsigned shopping RPC calls."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date
from typing import Any, Callable, Mapping, Optional, Sequence, cast
from urllib.parse import urlencode, urlsplit

from viajante.airports import same_city_iata
from viajante.carriers import ALLIANCE_TFS_CODE, _airline_filter_hit
from viajante.control import SearchDeadline, checkpoint
from viajante.google_capabilities import (
    GoogleFlightsUnsupported,
    matches_leg,
    validate_capabilities,
)
from viajante.google_flights import (
    RPC_THROTTLE_STATUS,
    SEARCH_URL,
    SWEEP_RETRY_BACKOFF_SECONDS,
    SWEEP_TRANSPORT_STATUS,
    GoogleFlightsBlocked,
    GoogleFlightsHttpSource,
    GoogleFlightsMarkupError,
    GoogleFlightsRejected,
    NoFlightsFound,
    SweepHttpResponse,
    SweepTransportError,
    build_search_params,
    looks_blocked,
    raise_for_sweep_response,
    response_diagnostics,
)
from viajante.google_flights_explore_browser import capture_catalog, explore_session
from viajante.google_flights_page import (
    ds1_error_frame_status,
    extract_ds1_data,
    page_tree,
    parse_shopping_page,
    price_insight_from_page,
    shared_page_tree,
)
from viajante.google_flights_rpc import (
    CompactExplorePlace,
    CompactParseMiss,
    EmptyShoppingResults,
    RawFlightCard,
    ShoppingErrorFrame,
    UnpricedShoppingResults,
    explore_request_constraints,
    explore_request_echo,
    parse_explore_catalog,
    raw_rpc_error_status,
)
from viajante.models import (
    FlightCabin,
    FlightQuery,
    PriceInsight,
    ProviderShop,
    RawJourneyLeg,
    RoundTrip,
    SearchError,
    SearchErrorCode,
    Trip,
)
from viajante.orchestration import classify_failure as classify_provider_failure
from viajante.parsers import parse_price, parse_stops_count
from viajante.ratelimit import (
    PAUSE_MESSAGE,
    note_rate_limited,
    note_repeated_throttle,
    rate_limit_advice,
    rate_limit_status,
    recorded_expiry,
)
from viajante.storage import default_state_dir, write_text_atomic
from viajante.sweep_config import get_sweep_config
from viajante.tfs import CABIN_SEAT, encode_explore_tfs, encode_tfs_selected_outbound

MAX_PUBLIC_OUTBOUNDS = 8


def _ranked_outbounds(cards: Sequence[RawFlightCard]) -> tuple[RawFlightCard, ...]:
    ranked = sorted(cards, key=lambda card: parse_price(card.price) or float("inf"))
    return tuple(ranked[:MAX_PUBLIC_OUTBOUNDS])


# (day index, packages read so far, unread outbound, its listed fare) -> read its return page?
CanChange = Callable[[int, Sequence[RawFlightCard], RawFlightCard, float], bool]


def _listed_fare(card: RawFlightCard) -> float:
    """The outbound card's fare as a lower bound. An unpriced card bounds nothing."""
    return parse_price(card.price) or 0.0


class _DayReturns:
    """One calendar day's outbound candidates and the return pages read for them."""

    def __init__(self, outbounds: tuple[RawFlightCard, ...]) -> None:
        self.outbounds = outbounds
        self.slots: list[Any] = [None] * len(outbounds)
        self.sent = False

    def first_wave(self) -> list[int]:
        """The cheapest nonstop and the cheapest connecting outbounds, with fare ties."""
        cheapest: dict[bool, float] = {}
        wanted = []
        for slot, card in enumerate(self.outbounds):
            nonstop = parse_stops_count(card.legs[0].stops) == 0
            listed = _listed_fare(card)
            if listed <= cheapest.setdefault(nonstop, listed):
                wanted.append(slot)
        return wanted

    def packages(self, trip: RoundTrip) -> list[RawFlightCard]:
        return [
            _package_card(outbound, returned)
            for outbound, cards in zip(self.outbounds, self.slots, strict=True)
            if isinstance(cards, tuple)
            for returned in cards
            if matches_leg(returned, trip.legs[1])
        ]


def _cached_return_reader(
    outcomes: Sequence[object],
) -> Callable[[RoundTrip, RawFlightCard], Any]:
    """Return pages already fetched, in the order ``_round_trip_packages`` asks for them."""
    pending = iter(outcomes)

    def read_return(_trip: RoundTrip, _outbound: RawFlightCard) -> Any:
        outcome = next(pending)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return read_return


def _response_halts(response: SweepHttpResponse) -> bool:
    """A provider block: do not retry this batch or start another one.

    Status 599 is a transport failure, including pages the client never sent
    because an earlier request in the same batch raised. Those are replayed
    once. A 429, 403, or unsent page after a real block is not.
    """
    if response.deadline or response.status == SWEEP_TRANSPORT_STATUS:
        return False
    if response.stopped and not response.request_sent:
        return True
    if response.rate_limited:
        return True
    if response.status in {403, 429}:
        return True
    if raw_rpc_error_status(response.text) == RPC_THROTTLE_STATUS:
        return True
    return response.blocked


def _sent_batch_block(responses: Sequence[SweepHttpResponse]) -> SweepHttpResponse | None:
    sent = [r for r in responses if r.request_sent and _response_halts(r)]
    return next(
        (
            r
            for r in sent
            if r.status == 429
            or r.rate_limited
            or raw_rpc_error_status(r.text) == RPC_THROTTLE_STATUS
        ),
        sent[0] if sent else None,
    )


def _batch_block_provenance(responses: Sequence[SweepHttpResponse]) -> list[SweepHttpResponse]:
    """Attach a sent block's provenance to siblings the batch did not send."""
    block = _sent_batch_block(responses)
    if block is None:
        return list(responses)
    limited = (
        block.status == 429
        or block.rate_limited
        or raw_rpc_error_status(block.text) == RPC_THROTTLE_STATUS
    )
    return [
        replace(
            r,
            status=0,
            text="Not sent. Remaining batch stopped after a provider block.",
            rate_limited=limited,
            retry_until=block.retry_until,
            cooldown_basis=block.cooldown_basis,
        )
        if r.stopped and not r.request_sent
        else r
        for r in responses
    ]


class _SyncPage(GoogleFlightsMarkupError):
    """An intermediate Google page, with no flight context to verify."""


class _BlankFormPage(GoogleFlightsMarkupError):
    """The search form with both airports blank: the route never loaded."""


def _is_blank_form(html: str) -> bool:
    if "Where from?" not in html or "Where to?" not in html:
        return False
    root = page_tree(html)
    airports = [
        root.css_first(f'input[aria-label^="Where {side}?"]') for side in ("from", "to")
    ]
    return all(n is not None and n.attributes.get("value") == "" for n in airports)


def _is_sync_page(response: SweepHttpResponse) -> bool:
    url = urlsplit(response.url)
    return (
        response.status == 200
        and url.path == "/sgsync"
        and (url.hostname == "google.com" or (url.hostname or "").endswith(".google.com"))
        and not response.blocked
        and not response.rate_limited
        and not response.deadline
    )


def _response_retriable(response: SweepHttpResponse) -> bool:
    """Once-retry, matching ``_read_page_retry``: transport failures, sync pages and HTTP 5xx.

    A transport failure is retriable even when this page was not sent: the
    client stopped the rest of the batch after the first one raised.
    """
    if response.deadline:
        return False
    if response.status == SWEEP_TRANSPORT_STATUS:
        return True
    if response.stopped or not response.request_sent:
        return False
    if response.status >= 500 or _is_sync_page(response):
        return True
    return response.status == 200 and _is_blank_form(response.text)


EXPLORE_URL = "https://www.google.com/travel/explore"
_EXPLORE_OCCUPANCY = [1, 0, 0, 0]


NO_RESULTS_MESSAGE = "Google Flights returned no flights for this route and date."


def trip_label(trip: Trip | None) -> str:
    """The route and dates a query asked for, as the caller wrote them: ``JFK-LHR 2027-03-01``."""
    if trip is None:
        return ""
    return ", ".join(
        f"{leg.origin}-{leg.destination} {leg.departure_date.isoformat()}" for leg in trip.legs
    )


REJECTED_MESSAGE = (
    "Google Flights rejected this query. Check the route and dates, or try one airport."
)
UNREADABLE_PAGE = (
    "Google Flights returned a page that could not be read. "
    "Wait and retry this one search once. If it persists, run viajante on your own computer."
)


def _unreadable_page(label: str) -> str:
    return UNREADABLE_PAGE.replace(
        "a page that could not be read.", f"a page for {label} that could not be read.", 1
    )


def classify_failure(exc: BaseException) -> SearchError:
    label = getattr(exc, "trip_label", "")
    if isinstance(exc, NoFlightsFound):
        return SearchError(
            code=SearchErrorCode.NO_RESULTS,
            message=f"Google Flights returned no flights for {label}."
            if label
            else NO_RESULTS_MESSAGE,
            diagnostics=getattr(exc, "diagnostics", None),
        )
    if isinstance(exc, GoogleFlightsUnsupported):
        return SearchError(
            code=SearchErrorCode.REJECTED,
            message=str(exc),
            diagnostics={
                "request_sent": False,
                "attempts": 0,
                "http_status": None,
                "rpc_status": None,
                "endpoint": "www.google.com/travel/flights",
                "cooldown_basis": None,
            },
        )
    if isinstance(exc, GoogleFlightsRejected):
        return SearchError(
            code=SearchErrorCode.REJECTED,
            message=(
                f"Google Flights rejected the query for {label}. "
                "Check the route and dates, or try one airport."
                if label
                else REJECTED_MESSAGE
            ),
            diagnostics=getattr(exc, "diagnostics", None),
        )
    if isinstance(exc, GoogleFlightsBlocked):
        return SearchError(
            code=SearchErrorCode.BLOCKED,
            message=str(exc) or "Google Flights blocked the request.",
            rate_limited=exc.status == 429,
            retry_until=exc.retry_until if exc.status == 429 else None,
            diagnostics=getattr(exc, "diagnostics", None),
        )
    if isinstance(exc, GoogleFlightsMarkupError):
        detail = str(exc).strip()
        message = detail if detail and "Error:" not in detail and "Exception:" not in detail else ""
        return SearchError(
            code=SearchErrorCode.MARKUP_DRIFT,
            message=message or (UNREADABLE_PAGE if not label else _unreadable_page(label)),
            diagnostics=getattr(exc, "diagnostics", None),
        )
    return classify_provider_failure(exc)


def _catalog_parse_error(body: str, exc: CompactParseMiss) -> BaseException:
    """A catalog body with no readable ``wrb.fr`` payload.

    A consent or sorry page is a block, and the message names the marker.
    Other HTML is markup drift: the page did not return a catalog. A bare
    miss that is not HTML is also drift, not a fetch failure and not a block.
    No owned capture shows this catalog inside ``AF_initDataCallback``, so an
    HTML page is not mined for destinations.
    """
    if looks_blocked(body):
        return GoogleFlightsBlocked(
            "Google Explore returned a block page instead of a catalog. " + str(exc)
        )
    sample = body.lstrip()[:4000].casefold()
    if "consent.google" in sample or "/sorry/" in sample:
        marker = "consent.google" if "consent.google" in sample else "/sorry/"
        return GoogleFlightsBlocked(
            "Google Explore returned an interstitial ("
            + marker
            + ") instead of a catalog. "
            + str(exc)
        )
    if sample.startswith("<") or "<html" in sample or "<!doctype" in sample:
        return GoogleFlightsMarkupError(
            "Google Explore catalog response was HTML without a wrb.fr payload. " + str(exc)
        )
    return GoogleFlightsMarkupError(str(exc))


def _carrier_catalog_tokens(data: object) -> set[str] | None:
    """Tokens listed in the page's airline filter catalog (ds:1 ``data[7][1][1]``).

    The public page injects each applied carrier filter token (airline code or
    alliance enum) as an extra ``[code, name]`` row in this list; that is the
    provider-owned echo proving the filter was registered.
    """
    if not isinstance(data, list) or len(data) <= 7:
        return None
    try:
        rows = data[7][1][1]
    except (TypeError, IndexError, KeyError):
        return None
    if not isinstance(rows, list):
        return None
    return {row[0] for row in rows if isinstance(row, list) and row and isinstance(row[0], str)}


def _replay_response(first: object, response: SweepHttpResponse) -> SweepHttpResponse:
    """A replayed page is attempt 2 only when its first attempt was sent. An unsent page's
    replay is its first send, so its diagnostics must not claim a second attempt."""
    if isinstance(first, SweepHttpResponse):
        first_sent = first.request_sent
    else:
        first_sent = bool((getattr(first, "diagnostics", None) or {}).get("request_sent"))
    return replace(response, attempts=2) if first_sent and response.request_sent else response


def _package_card(outbound: RawFlightCard, returned: RawFlightCard) -> RawFlightCard:
    """One round-trip package: the outbound card carrying the return leg's fare and carriers.

    The fare, token and bag evidence come from the return card, since that card priced the
    package. Carriers come from both legs, so an exclusion on either leg still applies.
    Flight numbers are both legs in order, or unknown when either leg has none.
    """
    sides = (outbound, returned)
    if any(side.airline_codes is None and not side.airline for side in sides):
        codes, airline = None, ""
    else:
        codes = None
        if outbound.airline_codes is not None and returned.airline_codes is not None:
            codes = tuple(dict.fromkeys(outbound.airline_codes + returned.airline_codes))
        airline = ", ".join(dict.fromkeys(side.airline for side in sides if side.airline))
    return replace(
        outbound,
        airline=airline,
        airline_codes=codes,
        price=returned.price,
        booking_token=returned.booking_token,
        checked_bags=returned.checked_bags,
        carry_on=returned.carry_on,
        legs=(outbound.legs[0], returned.legs[0]),
        flight_numbers=(
            outbound.flight_numbers + returned.flight_numbers
            if outbound.flight_numbers and returned.flight_numbers
            else None
        ),
    )


_PRICE_CHIP = re.compile(r"^up to (.*), Price, Selected$")
_DURATION_CHIP = re.compile(r"^Under (?:(\d+) hr)?(?: ?(\d+) min)?, Duration, Selected$")
_LAYOVER_CHIP = re.compile(
    r"^Layover: Max (?:(\d+) hr)?(?: ?(\d+) min)?, Connecting airports, Selected$"
)
_LESS_EMISSIONS_CHIP = "Less emissions, Emissions, Selected"
_HIDE_SEPARATE_CHIP = (
    "Hide separate & self-transfer tickets, Separate & self-transfer tickets, Selected"
)
_TIMES_CHIP = "Times, Selected"
_ECHOED_PROVIDER_FIELDS = frozenset(
    {
        "max_price",
        "earliest_departure_hour",
        "latest_departure_hour",
        "earliest_arrival_hour",
        "latest_arrival_hour",
        "max_duration_minutes",
        "max_layover_minutes",
        "less_emissions",
        "hide_separate_tickets",
    }
)


def _chip_minutes(match: re.Match[str]) -> int | None:
    hours, minutes = match.group(1), match.group(2)
    if hours is None and minutes is None:
        return None
    return int(hours or 0) * 60 + int(minutes or 0)


def _verify_provider_echo(labels: set[str], provider: ProviderShop) -> None:
    """Each option Google was sent must show as a selected chip, at least as loose as asked.

    A looser echoed bound only keeps more rows, which the caller's local filter trims.
    A tighter one could drop rows the local filter keeps, so it is a markup drift.
    """
    unsupported = [
        name
        for name, value in vars(provider).items()
        if name not in _ECHOED_PROVIDER_FIELDS and value is not None and value is not False
    ]
    if unsupported:
        raise GoogleFlightsMarkupError(
            "Public page cannot verify the requested provider options: " + ", ".join(unsupported)
        )
    chips = {label for label in labels if label}
    clock_fields = (
        provider.earliest_departure_hour,
        provider.latest_departure_hour,
        provider.earliest_arrival_hour,
        provider.latest_arrival_hour,
    )
    if any(value is not None for value in clock_fields) and _TIMES_CHIP not in chips:
        raise GoogleFlightsMarkupError("Public page did not echo the requested time filter.")
    if provider.max_price is not None:
        prices = [
            int(re.sub(r"\D", "", match.group(1)))
            for match in (_PRICE_CHIP.match(label) for label in chips)
            if match and re.search(r"\d", match.group(1))
        ]
        if not prices or min(prices) < provider.max_price:
            raise GoogleFlightsMarkupError("Public page did not echo the requested price cap.")
    for field, pattern, label in (
        (provider.max_duration_minutes, _DURATION_CHIP, "duration"),
        (provider.max_layover_minutes, _LAYOVER_CHIP, "layover"),
    ):
        if field is None:
            continue
        parsed_chips = [
            _chip_minutes(match) for match in (pattern.match(c) for c in chips) if match
        ]
        echoed = [minutes for minutes in parsed_chips if minutes is not None]
        if not echoed or min(echoed) < field:
            raise GoogleFlightsMarkupError(f"Public page did not echo the requested {label} limit.")
    if provider.less_emissions and _LESS_EMISSIONS_CHIP not in chips:
        raise GoogleFlightsMarkupError("Public page did not echo the requested emissions filter.")
    if provider.hide_separate_tickets and _HIDE_SEPARATE_CHIP not in chips:
        raise GoogleFlightsMarkupError(
            "Public page did not echo the requested separate-ticket filter."
        )


MARKUP_FAILURE_HTML = "google-last-markup-failure.html"
MARKUP_FAILURE_NOTE = "google-last-markup-failure.txt"


def keep_markup_failure(html: str, check: str) -> None:
    """Keep the page that failed a markup check, for diagnosis, in the local state dir only.

    The page is Google's own results markup. It stays in the state dir, never in the checkout.
    A write error never changes the search result.
    """
    try:
        state = default_state_dir()
        state.mkdir(parents=True, exist_ok=True)
        write_text_atomic(html, state / MARKUP_FAILURE_HTML)
        write_text_atomic(f"check: {check}\n", state / MARKUP_FAILURE_NOTE)
    except OSError:
        return


class PublicGoogleFlightsHttpSource(GoogleFlightsHttpSource):
    """Read server-rendered ds:1 data; complete RTs with owned outbound selections."""

    transport = "public_page"

    def __init__(self, **kwargs) -> None:
        get_sweep_config()  # Validate even with an injected client, before network.
        super().__init__(**kwargs)
        self.partial_error: BaseException | None = None
        self.scope_bound = False
        self._listed_fares_hold = True
        self._query_meta: dict[Trip, tuple[BaseException | None, bool]] = {}
        self._price_insights: dict[Trip, tuple[PriceInsight | None, str | None]] = {}
        self._card_pages: dict[int, dict[str, tuple[int, int]]] = {}
        self._stopped_error: GoogleFlightsBlocked | None = None
        self._browser_warmed = False
        self._warmup_error: str | None = None
        self._warmup_enabled = self._injected_client is None
        self._explore_browser = explore_session(
            html_lang=self._html_lang,
            currency=self._currency,
            country=self._country,
            proxy=self._proxy,
        )

    def _url(self, trip: Trip, outbound: RawJourneyLeg | None = None) -> str:
        params = build_search_params(
            trip, html_lang=self._html_lang, currency=self._currency, country=self._country
        )
        if outbound is not None:
            if not isinstance(trip, RoundTrip):
                raise GoogleFlightsUnsupported("Selected outbound requires a round-trip query.")
            params["tfs"] = encode_tfs_selected_outbound(trip, outbound)
        return SEARCH_URL + "?" + urlencode(params)

    def _check_stopped(self, endpoint: str) -> None:
        if self._stopped_error is not None:
            error = self._stopped_error
            raise GoogleFlightsBlocked(
                "Not sent. Remaining search stopped after a provider block.",
                status=error.status,
                retry_until=error.retry_until,
                diagnostics={
                    "http_status": None,
                    "rpc_status": None,
                    "request_sent": False,
                    "attempts": 0,
                    "endpoint": endpoint,
                    "cooldown_basis": (error.diagnostics or {}).get("cooldown_basis"),
                },
            )

    def _ensure_client(self):
        self._check_stopped("www.google.com/travel/flights")
        return super()._ensure_client()

    def _parse_response(
        self,
        response: SweepHttpResponse,
        url: str,
        trip: Trip | None = None,
        *,
        capture_insight: bool = False,
        selected: RawJourneyLeg | None = None,
    ) -> tuple[RawFlightCard, ...]:
        """Read one page. A failure that names no cause of its own says which query and
        which request it was: the route and dates asked for and the response's diagnostics."""
        try:
            return self._parse_page(
                response, url, trip, capture_insight=capture_insight, selected=selected
            )
        except (GoogleFlightsMarkupError, GoogleFlightsRejected, NoFlightsFound) as exc:
            if getattr(exc, "diagnostics", None) is None:
                exc.diagnostics = response_diagnostics(response, url)
            if trip is not None and not getattr(exc, "trip_label", ""):
                exc.trip_label = trip_label(trip)
            raise

    def _parse_page(
        self,
        response: SweepHttpResponse,
        url: str,
        trip: Trip | None = None,
        *,
        capture_insight: bool = False,
        selected: RawJourneyLeg | None = None,
    ) -> tuple[RawFlightCard, ...]:
        try:
            raise_for_sweep_response(response, url)
        except GoogleFlightsBlocked as exc:
            if (
                exc.status in {None, 403, 429}
                and (response.request_sent or self._stopped_error is None)
                and (
                    self._stopped_error is None
                    or self._stopped_error.status != 429
                    or exc.status == 429
                )
            ):
                self._stopped_error = exc
            raise
        if _is_sync_page(response):
            raise _SyncPage(
                "Google returned an intermediate sync page. Flight results did not load."
            )
        html = response.text
        with shared_page_tree(html):
            # Provider error frames have no controls. Classify them before checking
            # currency, but never accept cards without the requested context.
            if trip is not None and ds1_error_frame_status(html) is None:
                self._verify_context(html, trip)
            try:
                cards = parse_shopping_page(html, currency=self._currency)
            except EmptyShoppingResults as exc:
                if trip is not None:
                    self._verify_carrier_filters(html, (), trip)
                raise NoFlightsFound() from exc
            except ShoppingErrorFrame as exc:
                # An owned error frame is the provider's answer, not unreadable markup:
                # like an RPC error status it neither proves nor disproves availability.
                # A burst of status 13 records the shared cooldown; one frame does not.
                diagnostics = response_diagnostics(response, url)
                diagnostics["rpc_status"] = exc.status
                state = None
                if (
                    exc.status == RPC_THROTTLE_STATUS
                    and not response.throttle_observed
                    and self._proxy is None
                ):
                    state = note_repeated_throttle(endpoint=url)
                cooled = state is not None or (
                    exc.status == RPC_THROTTLE_STATUS and response.rate_limited
                )
                unknown = (
                    PAUSE_MESSAGE
                    if exc.status == RPC_THROTTLE_STATUS
                    else (
                        "Google Flights could not return this search. "
                        "Availability is unknown. Wait a minute and retry this one search."
                    )
                )
                if cooled:
                    until = recorded_expiry(state) if state is not None else response.retry_until
                    basis = (state or {}).get("basis", response.cooldown_basis)
                    advice = (
                        rate_limit_advice(state, reason=f"RPC status {RPC_THROTTLE_STATUS}")
                        if state is not None
                        else response.rate_limit
                    )
                    raise GoogleFlightsBlocked(
                        advice or unknown,
                        status=429,
                        retry_until=until,
                        diagnostics={**diagnostics, "cooldown_basis": basis},
                    ) from exc
                raise GoogleFlightsBlocked(unknown, diagnostics=diagnostics) from exc
            except UnpricedShoppingResults as exc:
                provider = getattr(trip, "provider", None)
                if trip is None or provider is None or provider.max_price is None:
                    raise GoogleFlightsMarkupError(str(exc)) from exc
                # Below its cheapest fare, Google echoes the cap and lists the flights unpriced.
                self._verify_carrier_filters(html, (), trip)
                raise NoFlightsFound() from exc
            except CompactParseMiss as exc:
                if _is_blank_form(html):
                    raise _BlankFormPage(
                        "Google returned a form with both airports blank. "
                        "The route did not load. Availability is unknown."
                    ) from exc
                raise GoogleFlightsMarkupError(str(exc)) from exc
            if capture_insight and trip is not None:
                # A bad insight slot must not fail the search that already parsed.
                self._price_insights[trip] = self._insight_from_page(html)
            if trip is not None:
                self._verify_carrier_filters(html, cards, trip)
                self._note_parsed_cards(trip, url, cards)
            if selected is not None and not self._selected_echo(html, selected):
                raise GoogleFlightsMarkupError(
                    "Selected outbound echo was not proven on the return page."
                )
            return cards

    def _verify_context(self, html: str, trip: Trip) -> None:
        root = page_tree(html)
        labels = {
            " ".join((node.attributes.get("aria-label") or "").split())
            for node in root.css('button[aria-label], [role="button"][aria-label]')
        }
        currencies = {label for label in labels if re.fullmatch(r"Currency [A-Z]{3}", label)}
        if currencies != {f"Currency {self._currency}"}:
            raise GoogleFlightsMarkupError("Public page did not echo the requested quote currency.")
        occupancy = {
            "Number of adult passengers": trip.adults,
            "Number of children aged 2 to 11": trip.children,
            "Number of infants in their own seat": trip.infants_in_seat,
            "Number of infants on lap": trip.infants_on_lap,
        }
        # The live region is now a phrase ("1 adult passenger"). The count is
        # aria-valuenow on the labelled control. Older pages only had the number.
        for label, expected in occupancy.items():
            node = root.css_first(f'[aria-label="{label}"]')
            echoed = node.attributes.get("aria-valuenow") if node is not None else None
            if echoed is None and node is not None:
                live = node.css_first('[aria-live="polite"]')
                echoed = None if live is None else live.text(strip=True)
            if echoed is None or str(echoed).strip() != str(expected):
                keep_markup_failure(html, f"occupancy echo: {label}")
                raise GoogleFlightsMarkupError(
                    "Public page did not echo the requested passenger occupancy."
                )
        # Some markets label the default economy cabin "Economy (include Basic)";
        # "exclude Basic" is a fare filter nobody asked for, so it does not match.
        cabins = {
            "economy": {"Economy", "Economy (include Basic)"},
            "premium-economy": {"Premium economy"},
            "business": {"Business"},
            "first": {"First"},
        }[trip.cabin]
        if not cabins & {node.text(strip=True) for node in root.css('[role="combobox"]')}:
            raise GoogleFlightsMarkupError("Public page did not echo the requested cabin.")
        for count, kind in ((trip.carry_on, "carry-on"), (trip.bags, "checked")):
            if not count:
                continue
            chip = rf"(?<!\d){count} {kind} bags?"
            if not any(
                label and re.search(chip, label) and "Bags, Selected" in label for label in labels
            ):
                raise GoogleFlightsMarkupError(
                    "Public page did not echo the requested baggage filter."
                )
        if (
            trip.airlines or trip.exclude_airlines or trip.alliances or trip.exclude_alliances
        ) and "Airlines, Selected" not in labels:
            raise GoogleFlightsMarkupError("Public page did not echo the requested airline filter.")
        provider = getattr(trip, "provider", None)
        if provider is not None:
            _verify_provider_echo(labels, provider)

    def _verify_carrier_filters(
        self, html: str, cards: tuple[RawFlightCard, ...], trip: Trip
    ) -> None:
        # A unioned include (airlines + alliances) can qualify through members
        # we cannot check; a pure airline include must hold on every card.
        if trip.airlines and not trip.alliances:
            for card in cards:
                if not any(_airline_filter_hit(card, token) for token in trip.airlines):
                    raise GoogleFlightsMarkupError(
                        "Public page results do not satisfy the requested airline filter."
                    )
        # The page echoes each selected alliance as an extra row in the airline
        # filter catalog; a missing row means the filter was not registered.
        if trip.alliances:
            try:
                data = extract_ds1_data(html)
            except CompactParseMiss:
                data = None
            catalog = _carrier_catalog_tokens(data)
            tokens = {
                ALLIANCE_TFS_CODE[name] for name in trip.alliances if name in ALLIANCE_TFS_CODE
            }
            if catalog is None or not tokens <= catalog:
                raise GoogleFlightsMarkupError(
                    "Public page did not echo the requested alliance filter."
                )

    def _read_page(
        self, trip: Trip, outbound: RawJourneyLeg | None = None
    ) -> tuple[RawFlightCard, ...]:
        checkpoint()
        url = self._url(trip, outbound)
        try:
            response = self._ensure_client().get(url, timeout=self._timeout)
        except (GoogleFlightsBlocked, SearchDeadline):
            raise
        except Exception as exc:
            raise SweepTransportError(
                f"{type(exc).__name__}: public-page transport failed before a response",
                timeout=isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.casefold(),
            ) from exc
        return self._parse_response(
            response, url, trip, capture_insight=outbound is None, selected=outbound
        )

    @staticmethod
    def _selected_echo(html: str, outbound: RawJourneyLeg) -> bool:
        """Require the visible selected journey, not just return rows with a price."""
        root = page_tree(html)
        if root.body is None:
            return False
        text = " ".join(root.body.text(separator=" ", strip=True).split())
        chosen = text.find("Choose return")
        if chosen < 0:
            return False
        selected_header = text[max(0, chosen - 700) : chosen]
        segment = outbound.segments[0]
        # Google's selected header carries route and outbound local clock.
        clock = outbound.departure or segment.departure
        if not clock:
            return False
        hour, minute = map(int, clock.split(":"))
        english_clock = f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"
        route = f"{segment.origin}–{outbound.segments[-1].destination}"
        return (
            route in selected_header
            and english_clock in selected_header
            and "Choose return" in text
            and "round trip" in text
        )

    def fetch(self, trip: Trip) -> tuple[RawFlightCard, ...]:
        validate_capabilities(trip)
        self.partial_error = None
        self.scope_bound = False
        self._reset_parsed_cards(trip)
        cards = self._read_page_retry(trip)
        matched = tuple(card for card in cards if matches_leg(card, trip.legs[0]))
        if not matched:
            raise GoogleFlightsMarkupError(
                "Public-page rows did not prove the requested route, date and stops."
            )
        if not isinstance(trip, RoundTrip):
            return matched
        client = self._round_trip_batch_client()
        if client is None:
            return self._round_trip_packages(trip, matched, self._read_selected_return)
        slots, _halt, _client = self._return_slots(client, trip, matched)
        return self._round_trip_packages(trip, matched, _cached_return_reader(slots))

    def _read_selected_return(
        self, trip: RoundTrip, outbound: RawFlightCard
    ) -> tuple[RawFlightCard, ...]:
        checkpoint()
        return self._read_page_retry(trip, outbound.legs[0])

    def _round_trip_packages(
        self,
        trip: RoundTrip,
        outbound_cards: Sequence[RawFlightCard],
        read_return: Callable[[RoundTrip, RawFlightCard], Any],
    ) -> tuple[RawFlightCard, ...]:
        """Join each selected outbound with its return page. Outbound amounts are not fares."""
        self.partial_error = None
        self.scope_bound = True  # A bounded outbound board does not cover all packages.
        complete: list[RawFlightCard] = []
        for outbound in _ranked_outbounds(outbound_cards):
            try:
                returns = read_return(trip, outbound)
                for returned in returns:
                    if matches_leg(returned, trip.legs[1]):
                        complete.append(_package_card(outbound, returned))
            except SearchDeadline:
                if not complete:
                    raise
                self.partial_error = SearchDeadline()
                break
            except Exception as exc:
                self.partial_error = exc
                if isinstance(exc, GoogleFlightsBlocked):
                    break
        if not complete:
            if self.partial_error is not None and not isinstance(
                self.partial_error, NoFlightsFound
            ):
                raise self.partial_error
            raise GoogleFlightsMarkupError(
                "No complete round-trip package was proved by the public pages."
            )
        self._query_meta[trip] = (self.partial_error, self.scope_bound)
        return tuple(complete)

    def metadata_for(self, trip: Trip):
        return self._query_meta.get(trip, (None, False))

    def _reset_parsed_cards(self, trip: Trip) -> None:
        self._card_pages.pop(id(trip), None)

    def _note_parsed_cards(self, trip: Trip, url: str, cards: tuple) -> None:
        seen = getattr(cards, "seen", None)
        if not isinstance(seen, int):
            return
        self._card_pages.setdefault(id(trip), {})[url] = (seen, len(cards))

    def card_parse_error(self, trip: Trip) -> SearchError | None:
        """A page_error when this trip's pages offered more itinerary rows than parsed.

        Route matching and local filters are not counted: ``seen`` and ``parsed`` are
        taken when the page is decoded, before either drop. Zero parsed cards stays
        the markup error the decoder already raised.
        """
        pages = self._card_pages.get(id(trip))
        if not pages:
            return None
        seen = sum(row[0] for row in pages.values())
        parsed = sum(row[1] for row in pages.values())
        if parsed == 0 or parsed >= seen:
            return None
        return SearchError(
            code=SearchErrorCode.CARDS_UNPARSED,
            message=f"{parsed} of {seen} itinerary cards parsed.",
            diagnostics={"seen": seen, "parsed": parsed},
        )

    def price_insight_for(self, trip: Trip) -> tuple[PriceInsight | None, str | None]:
        """Insight from the results page. Selected-outbound return pages are not read."""
        return self._price_insights.get(trip, (None, None))

    def _insight_from_page(self, html: str) -> tuple[PriceInsight | None, str | None]:
        try:
            data = extract_ds1_data(html)
        except CompactParseMiss:
            return None, None
        return price_insight_from_page(html, data, currency=self._currency)

    def _warm_browser(self, url: str) -> None:
        """One headless-browser warm-up per source after a sync/blank page.

        Warm-up only: fares still come from the sweep retry. Skipped for an
        injected client (embedders own their session) and never attempted
        on 429/rate-limit — callers only reach here on sync/blank pages.
        Failure is recorded, not raised: the sweep retry still runs, and a
        still-sync result names the unavailable warm-up honestly.
        """
        if self._browser_warmed or not self._warmup_enabled:
            return
        self._browser_warmed = True
        checkpoint()
        try:
            from viajante.google_flights_detail import warm_google_search

            warm_google_search(
                url, currency=self._currency, country=self._country, proxy=self._proxy
            )
        except SearchDeadline:
            raise
        except Exception as exc:  # warm-up is best-effort; retry owns the outcome
            checkpoint()
            self._warmup_error = f"{type(exc).__name__}: {exc}"

    def _note_warmup_failure(self, exc: BaseException) -> None:
        if self._warmup_error and isinstance(exc, GoogleFlightsMarkupError):
            exc.args = (f"{exc} Browser warm-up did not complete ({self._warmup_error}).",)


    def _read_page_retry(
        self, trip: Trip, outbound: RawJourneyLeg | None = None
    ) -> tuple[RawFlightCard, ...]:
        try:
            return self._read_page(trip, outbound)
        except (_SyncPage, _BlankFormPage):
            # Cookie reset alone does not cure /sgsync: its JS must run in a
            # real browser. Clear cookies (SOCS kept), warm up headless
            # Chromium on the same URL, then retry the sweep once.
            self.clear_cookies_keep_consent()
            self._warm_browser(self._url(trip, outbound))
        except SweepTransportError:
            self.reset()
        except GoogleFlightsBlocked as exc:
            if exc.status is None or exc.status < 500:
                raise
        self._sleep(0.05)
        try:
            return self._read_page(trip, outbound)
        except Exception as exc:
            self._note_warmup_failure(exc)
            diagnostics = getattr(exc, "diagnostics", None)
            if isinstance(diagnostics, dict):
                exc.diagnostics = {**diagnostics, "attempts": 2}  # type: ignore[attr-defined]  # checked above
            raise

    def _round_trip_batch_client(self):
        """Sweep client when it can multiplex GETs. Otherwise the serial loop stays."""
        try:
            client = self._ensure_client()
        except GoogleFlightsBlocked:
            return None
        if not callable(getattr(client, "get_many", None)):
            return None
        return client

    def _get_pages(self, client, urls: Sequence[str]):
        """One multiplexed GET, plus the same once-retry ``_read_page_retry`` uses.

        The client is returned because a transport retry may have replaced it.
        """
        if not urls:
            return [], client
        checkpoint()
        getter = client.get_many
        first = list(getter(urls, timeout=self._timeout))
        if len(first) != len(urls):
            raise GoogleFlightsMarkupError(
                "public-page batch returned the wrong number of responses"
            )
        if any(response.deadline or _response_halts(response) for response in first):
            return _batch_block_provenance(first), client
        retry = [index for index, response in enumerate(first) if _response_retriable(response)]
        if not retry:
            return first, client
        sync_slots = [
            index
            for index in retry
            if _is_sync_page(first[index])
            or (first[index].status == 200 and _is_blank_form(first[index].text))
        ]
        if sync_slots:
            self.clear_cookies_keep_consent()
            self._warm_browser(urls[sync_slots[0]])
        if any(first[index].status == SWEEP_TRANSPORT_STATUS for index in retry):
            self.reset()
            client = self._ensure_client()
            getter = getattr(client, "get_many", None)
            if not callable(getter):
                return first, client
        try:
            self._sleep(0.05)
            checkpoint()
            retried = list(getter([urls[index] for index in retry], timeout=self._timeout))
        except SearchDeadline:
            return first, client
        if len(retried) != len(retry):
            raise GoogleFlightsMarkupError(
                "public-page batch returned the wrong number of responses"
            )
        out = list(first)
        for slot, response in zip(retry, retried, strict=True):
            # An unsent sibling's replay is its first send. Only a page that
            # was sent, failed, and was sent again is attempt 2.
            out[slot] = _replay_response(first[slot], response)
        return _batch_block_provenance(out), client

    @staticmethod
    def _not_sent_block(halt: GoogleFlightsBlocked) -> GoogleFlightsBlocked:
        return GoogleFlightsBlocked(
            "Not sent. Remaining search stopped after a provider block.",
            status=halt.status,
            retry_until=halt.retry_until,
            diagnostics={
                "http_status": None,
                "rpc_status": None,
                "request_sent": False,
                "attempts": 0,
                "endpoint": "www.google.com/travel/flights",
                "cooldown_basis": (halt.diagnostics or {}).get("cooldown_basis"),
            },
        )

    @staticmethod
    def _stopped_after_outbound(halt: GoogleFlightsBlocked) -> GoogleFlightsBlocked:
        """The outbound page was sent; its return pages were not."""
        diagnostics = halt.diagnostics or {}
        return GoogleFlightsBlocked(
            "Outbound page arrived. Return pages were not sent after a provider block.",
            status=halt.status,
            retry_until=halt.retry_until,
            diagnostics={
                "http_status": None,
                "rpc_status": None,
                "request_sent": True,
                "attempts": 1,
                "endpoint": "www.google.com/travel/flights",
                "cooldown_basis": diagnostics.get("cooldown_basis"),
            },
        )

    def _fetch_many_round_trips(self, client, trips: Sequence[RoundTrip]):
        results: list = [None] * len(trips)
        try:
            self._fill_round_trip_batch(client, trips, results, None)
        except Exception as exc:
            # Answers already set stand. A trip without one carries the failure: a raise here
            # would make the caller re-run the batch and send the answered trips again.
            for index, item in enumerate(results):
                if item is None:
                    results[index] = exc
        return results

    def fetch_round_trip_window(
        self, trips: Sequence[RoundTrip], on_day, can_change: CanChange | None = None
    ) -> None:
        """Bounded round-trip date window. ``on_day`` runs once a day has a result.

        ``can_change(index, packages, outbound, listed)`` says whether an outbound whose
        packages cost at least ``listed`` could still change what the caller keeps for that
        day. When given, only those return pages are read.

        A deadline raised before a day starts leaves that day and the rest to the caller.
        """
        client = self._round_trip_batch_client()
        if client is None:
            self._serial_round_trip_window(trips, on_day)
            return
        self._fill_round_trip_batch(client, trips, [None] * len(trips), on_day, can_change)

    def _serial_round_trip_window(self, trips: Sequence[RoundTrip], on_day) -> None:
        for index, trip in enumerate(trips):
            checkpoint()
            try:
                result: object = self.fetch(trip)
            except SearchDeadline:
                raise
            except Exception as exc:
                result = exc
            on_day(index, result)

    def _fill_round_trip_batch(
        self,
        client,
        trips: Sequence[RoundTrip],
        results: list,
        on_day,
        can_change: CanChange | None = None,
    ):
        # ponytail: chunks of sweep-concurrency days — one outbound get_many, then
        # one get_many per day for that day's returns (at most 8). A 31-day window
        # at 8 streams is ceil(31/8) + 31 = 35 waves. A short day does not share a
        # return wave, and a 429 keeps only chunks that already finished.
        # Upgrade: pack a short day's returns into a wave that still has room.
        chunk_size = get_sweep_config().concurrency
        for index, trip in enumerate(trips):
            try:
                validate_capabilities(trip)
            except Exception as exc:
                results[index] = exc
        halt: GoogleFlightsBlocked | None = None
        for start in range(0, len(trips), chunk_size):
            chunk = list(range(start, min(len(trips), start + chunk_size)))
            if halt is not None:
                for index in chunk:
                    if results[index] is None:
                        results[index] = self._not_sent_block(halt)
                    if on_day is not None:
                        on_day(index, results[index])
                continue
            boards: dict[int, tuple[RawFlightCard, ...]] = {}
            outbound = [index for index in chunk if results[index] is None]
            urls = [self._url(trips[index]) for index in outbound]
            responses, client = self._get_pages(client, urls)
            selected_block = _sent_batch_block(responses)
            sent_block = next(
                (
                    (url, response)
                    for url, response in zip(urls, responses, strict=True)
                    if selected_block is not None and response is selected_block
                ),
                None,
            )
            for index, url, response in zip(outbound, urls, responses, strict=True):
                if (
                    halt is None
                    and response.stopped
                    and not response.request_sent
                    and sent_block is not None
                ):
                    try:
                        raise_for_sweep_response(sent_block[1], sent_block[0])
                    except GoogleFlightsBlocked as exc:
                        halt = exc
                if halt is not None:
                    if sent_block is not None and response is sent_block[1]:
                        try:
                            raise_for_sweep_response(response, url)
                        except GoogleFlightsBlocked as exc:
                            halt = exc
                    results[index] = (
                        halt
                        if sent_block is not None and response is sent_block[1]
                        else self._stopped_after_outbound(halt)
                        if response.request_sent
                        else self._not_sent_block(halt)
                    )
                    continue
                try:
                    self._reset_parsed_cards(trips[index])
                    cards = self._parse_response(response, url, trips[index], capture_insight=True)
                    matched = tuple(
                        card for card in cards if matches_leg(card, trips[index].legs[0])
                    )
                    if not matched:
                        raise GoogleFlightsMarkupError(
                            "Public-page rows did not prove the requested route, date and stops."
                        )
                    boards[index] = matched
                except SearchDeadline as exc:
                    results[index] = exc
                except Exception as exc:
                    results[index] = exc
                    if isinstance(exc, GoogleFlightsBlocked) and exc.status in {None, 403, 429}:
                        halt = exc
            if halt is not None:
                for index in chunk:
                    if results[index] is None:
                        arrived = index in boards
                        results[index] = (
                            self._stopped_after_outbound(halt)
                            if arrived
                            else self._not_sent_block(halt)
                        )
                    if on_day is not None:
                        on_day(index, results[index])
                continue
            if can_change is not None:
                halt, client = self._read_needed_returns(client, trips, boards, results, can_change)
                for index in chunk:
                    if on_day is not None:
                        on_day(index, results[index])
                continue
            for index in chunk:
                if results[index] is not None:
                    if on_day is not None:
                        on_day(index, results[index])
                    continue
                if halt is not None:
                    results[index] = self._stopped_after_outbound(halt)
                    if on_day is not None:
                        on_day(index, results[index])
                    continue
                matched = boards[index]
                slots, day_halt, client = self._return_slots(client, trips[index], matched)
                try:
                    results[index] = self._round_trip_packages(
                        trips[index], matched, _cached_return_reader(slots)
                    )
                except SearchDeadline as exc:
                    results[index] = exc
                except Exception as exc:
                    results[index] = day_halt if day_halt and day_halt.status == 429 else exc
                else:
                    if day_halt is not None and day_halt.status == 429:
                        self._query_meta[trips[index]] = (day_halt, True)
                if on_day is not None:
                    on_day(index, results[index])
                if day_halt is not None:
                    halt = day_halt

    def _read_needed_returns(
        self,
        client,
        trips: Sequence[RoundTrip],
        boards: Mapping[int, tuple[RawFlightCard, ...]],
        results: list,
        can_change: CanChange,
    ):
        """Read return pages for several days together, cheapest listed fare first.

        Google lists each outbound at its cheapest package total, so an outbound listed above
        what a day already owns cannot lower it. The first wave reads each day's cheapest
        outbounds; the second reads whatever ``can_change`` still wants. Every page read
        checks the listed fare. One package below it turns the skipping off for this source.
        """
        days = {index: _DayReturns(_ranked_outbounds(board)) for index, board in boards.items()}
        halt: GoogleFlightsBlocked | None = None
        stop: Exception | None = None
        for first_wave in (True, False):
            jobs: list[tuple[int, int, str]] = []
            for index, day in days.items():
                if first_wave:
                    wanted = day.first_wave()
                else:
                    packages = day.packages(trips[index])
                    wanted = [
                        slot
                        for slot, card in enumerate(day.outbounds)
                        if day.slots[slot] is None
                        and (
                            not self._listed_fares_hold
                            or can_change(index, packages, card, _listed_fare(card))
                        )
                    ]
                for slot in wanted:
                    try:
                        url = self._url(trips[index], day.outbounds[slot].legs[0])
                    except Exception as exc:
                        day.slots[slot] = exc
                    else:
                        jobs.append((index, slot, url))
            if not jobs:
                continue
            if halt is None and stop is None:
                try:
                    responses, client = self._get_pages(client, [url for *_, url in jobs])
                except Exception as exc:
                    # Pages already read stand. The rest carry the failure.
                    stop = exc
            if halt is not None or stop is not None:
                for index, slot, _url in jobs:
                    days[index].slots[slot] = (
                        self._not_sent_block(halt) if halt is not None else stop
                    )
                continue
            for (index, slot, url), response in zip(jobs, responses, strict=True):
                day = days[index]
                leg = day.outbounds[slot].legs[0]
                day.sent = day.sent or response.request_sent
                try:
                    cards = self._parse_response(response, url, trips[index], selected=leg)
                except Exception as exc:
                    day.slots[slot] = exc
                    if (
                        isinstance(exc, GoogleFlightsBlocked)
                        and exc.status in {None, 403, 429}
                        and (halt is None or (halt.status != 429 and exc.status == 429))
                    ):
                        halt = exc
                    continue
                day.slots[slot] = cards
                fares = [fare for card in cards if (fare := parse_price(card.price))]
                if fares and min(fares) < _listed_fare(day.outbounds[slot]):
                    self._listed_fares_hold = False
        for index, day in days.items():
            if halt is not None and not day.sent:
                results[index] = self._stopped_after_outbound(halt)
                continue
            read = [() if outcome is None else outcome for outcome in day.slots]
            try:
                results[index] = self._round_trip_packages(
                    trips[index], boards[index], _cached_return_reader(read)
                )
            except Exception as exc:
                limited = halt is not None and halt.status == 429
                results[index] = halt if limited and isinstance(exc, GoogleFlightsBlocked) else exc
        return halt, client

    def _return_slots(self, client, trip: RoundTrip, matched: Sequence[RawFlightCard]):
        slots: list = []
        jobs: list[tuple[int, str, RawJourneyLeg]] = []
        for slot_index, card in enumerate(_ranked_outbounds(matched)):
            try:
                url = self._url(trip, card.legs[0])
            except Exception as exc:
                slots.append(exc)
            else:
                slots.append(None)
                jobs.append((slot_index, url, card.legs[0]))
        halt: GoogleFlightsBlocked | None = None
        if not jobs:
            return slots, halt, client
        returned, client = self._get_pages(client, [url for _slot, url, _leg in jobs])
        for (slot_index, url, leg), response in zip(jobs, returned, strict=True):
            try:
                # Check the outbound echo while the return page's DOM is still open.
                # Keep only verified cards in the slots, never the full HTML.
                slots[slot_index] = self._parse_response(response, url, trip, selected=leg)
            except Exception as exc:
                slots[slot_index] = exc
                if (
                    isinstance(exc, GoogleFlightsBlocked)
                    and exc.status in {None, 403, 429}
                    and (halt is None or (halt.status != 429 and exc.status == 429))
                ):
                    halt = exc
        return slots, halt, client

    def fetch_many(self, trips: Sequence[Trip]):
        if not trips:
            return []
        if all(isinstance(trip, RoundTrip) for trip in trips):
            client = self._round_trip_batch_client()
            if client is not None:
                return self._fetch_many_round_trips(client, cast("Sequence[RoundTrip]", trips))
        if any(not isinstance(trip, FlightQuery) for trip in trips):
            results: list[object] = []
            for index, trip in enumerate(trips):
                try:
                    results.append(self.fetch(trip))
                except SearchDeadline as exc:
                    results.extend([exc] * (len(trips) - index))
                    break
                except Exception as exc:
                    results.append(exc)
            return results
        results = [None] * len(trips)
        pending = []
        for index, trip in enumerate(trips):
            try:
                validate_capabilities(trip)
                pending.append(index)
            except Exception as exc:
                results[index] = exc
        if not pending:
            return results
        try:
            client = self._ensure_client()
        except Exception as exc:
            for index in pending:
                results[index] = exc
            return results
        try:
            self._fill_one_way_batch(client, trips, pending, results)
        except Exception as exc:
            # Same rule as the round-trip batch: answers already set stand, and a trip without
            # one carries the failure instead of the batch being re-run from the caller.
            for index in pending:
                if results[index] is None:
                    results[index] = exc
        return results

    def _fill_one_way_batch(
        self, client, trips: Sequence[Trip], pending: list[int], results: list
    ) -> None:
        urls = [self._url(trips[index]) for index in pending]
        getter = getattr(client, "get_many", None)
        responses = (
            getter(urls, timeout=self._timeout)
            if callable(getter)
            else self._serial_gets(client, urls)
        )
        responses = _batch_block_provenance(responses)
        for index, url, response in zip(pending, urls, responses, strict=True):
            try:
                self._reset_parsed_cards(trips[index])
                cards = self._parse_response(response, url, trips[index], capture_insight=True)
                matched = tuple(card for card in cards if matches_leg(card, trips[index].legs[0]))
                if not matched:
                    raise GoogleFlightsMarkupError(
                        "Public-page rows did not prove the requested route, date and stops."
                    )
                results[index] = matched
            except SearchDeadline as exc:
                results[index] = exc
            except Exception as exc:
                results[index] = exc
        if not any(
            isinstance(item, GoogleFlightsBlocked) and (item.status in {None, 403, 429})
            for item in results
        ):
            client, replay = self._plan_replay(client, results)
            if replay:
                retry_urls = [self._url(trips[index]) for index in replay]
                getter = getattr(client, "get_many", None)
                retried = (
                    getter(retry_urls, timeout=self._timeout)
                    if callable(getter)
                    else self._serial_gets(client, retry_urls)
                )
                retried = _batch_block_provenance(retried)
                for index, url, response in zip(replay, retry_urls, retried, strict=True):
                    try:
                        cards = self._parse_response(
                            _replay_response(results[index], response),
                            url,
                            trips[index],
                            capture_insight=True,
                        )
                        matched = tuple(
                            card for card in cards if matches_leg(card, trips[index].legs[0])
                        )
                        if not matched:
                            raise GoogleFlightsMarkupError(
                                "Public-page rows did not prove the requested "
                                "route, date and stops."
                            )
                        results[index] = matched
                    except SearchDeadline as exc:
                        results[index] = exc
                    except Exception as exc:
                        results[index] = exc

    def _serial_gets(self, client, urls):
        responses = []
        stopped = False
        for url in urls:
            checkpoint()
            if stopped:
                responses.append(
                    SweepHttpResponse(
                        0,
                        "Not sent. Remaining batch stopped after a provider block.",
                        url,
                        request_sent=False,
                        attempts=0,
                        stopped=True,
                    )
                )
                continue
            try:
                response = client.get(url, timeout=self._timeout)
            except SearchDeadline:
                raise
            except Exception as exc:
                response = SweepHttpResponse(
                    SWEEP_TRANSPORT_STATUS,
                    f"{type(exc).__name__}: transport failed before a response",
                    url,
                )
            responses.append(response)
            stopped = (
                response.status in {403, 429}
                or response.stopped
                or response.rate_limited
                or raw_rpc_error_status(response.text) == 13
                or response.blocked
            )
        return responses

    def fetch_explore(
        self,
        origin: str,
        departure_date: date,
        *,
        adults: int = 1,
        cabin: FlightCabin = "economy",
        children: int = 0,
        infants_in_seat: int = 0,
        infants_on_lap: int = 0,
    ) -> tuple[CompactExplorePlace, ...]:
        """Catalog via the public Explore page's own browser-issued request.

        The page applies its fixed one-adult economy state; a non-default party
        or cabin cannot be proven applied and is refused before any request.
        """
        occupancy = [adults, children, infants_in_seat, infants_on_lap]
        if occupancy != _EXPLORE_OCCUPANCY or cabin != "economy":
            raise GoogleFlightsUnsupported(
                "Not sent. The public Google Explore catalog prices under the page's "
                "one-adult economy state; requested "
                f"adults={adults}, children={children}, "
                f"infants_in_seat={infants_in_seat}, "
                f"infants_on_lap={infants_on_lap}, cabin={cabin!r} "
                "cannot be proven applied."
            )
        params = {
            "tfs": encode_explore_tfs(origin, departure_date),
            "hl": self._html_lang,
            "curr": self._currency,
        }
        if self._country:
            params["gl"] = self._country
        pairs = self._explore_page(f"{EXPLORE_URL}?{urlencode(params)}")
        checkpoint()
        for _post, body in pairs:
            self._raise_explore_failure(body)
        accepted = frozenset({origin, *same_city_iata(origin)})
        chosen = None
        for post, body in pairs:
            echo = explore_request_echo(explore_request_constraints(post))
            if (
                echo is not None
                and echo.origins
                and echo.origins <= accepted
                and departure_date.isoformat() in echo.dates
            ):
                chosen = (body, echo)
                break
        if chosen is None:
            raise GoogleFlightsMarkupError(
                "Google Explore did not issue a catalog request for the requested "
                "origin and date; the page state was not applied."
            )
        body, echo = chosen
        if echo.cabin != CABIN_SEAT["economy"] or echo.occupancy != _EXPLORE_OCCUPANCY:
            raise GoogleFlightsMarkupError(
                "Google Explore catalog request did not echo the default occupancy."
            )
        try:
            catalog = parse_explore_catalog(body, origins=accepted)
        except CompactParseMiss as exc:
            failure = _catalog_parse_error(body, exc)
            if (
                isinstance(failure, GoogleFlightsMarkupError)
                and self._proxy is None
                and "no wrb.fr" in str(exc)
                and "payload" in str(exc)
            ):
                state = note_repeated_throttle(endpoint=EXPLORE_URL)
                if state is not None:
                    blocked = GoogleFlightsBlocked(
                        rate_limit_advice(state, reason="no wrb.fr payload"),
                        status=429,
                        retry_until=recorded_expiry(state),
                    )
                    self._stopped_error = blocked
                    raise blocked from exc
            raise failure from exc
        if catalog.origin_echo is not None and catalog.origin_echo not in accepted:
            raise GoogleFlightsMarkupError(
                f"Google Explore catalog echoed origin {catalog.origin_echo}, "
                f"not requested {origin}."
            )
        if catalog.currencies and catalog.currencies != {self._currency}:
            raise GoogleFlightsMarkupError(
                f"Google Explore catalog was not priced in the requested currency {self._currency}."
            )
        if catalog.priced and not catalog.places:
            raise GoogleFlightsMarkupError(
                "Google Explore priced rows did not prove the requested origin."
            )
        if catalog.cards and not catalog.priced:
            # Destination cards with no priced slot is a moved slot as likely as an
            # empty answer, so it cannot be told to a traveller as "no destinations".
            raise GoogleFlightsMarkupError(
                "Google Explore catalog listed destination cards but no priced rows."
            )
        return catalog.places

    def _explore_page(self, url: str) -> list[tuple[Optional[str], str]]:
        """Load the Explore page in Chromium; return its catalog request/response pairs."""
        checkpoint()
        self._check_stopped("www.google.com/travel/explore")
        state = rate_limit_status()
        if state is not None:
            raise GoogleFlightsBlocked(
                rate_limit_advice(state, sent=False), status=429, retry_until=state["until"]
            )
        try:
            return capture_catalog(self._explore_browser, url, self._raise_explore_failure)
        except SweepTransportError:
            # One replay, the same rule as a public-page GET. A recorded cooldown
            # is not a transport error and is not replayed.
            if rate_limit_status() is not None:
                raise
        reset = getattr(self._explore_browser, "reset", None)
        if callable(reset):
            reset()
        self._sleep(SWEEP_RETRY_BACKOFF_SECONDS)
        return capture_catalog(self._explore_browser, url, self._raise_explore_failure)

    def _raise_explore_failure(
        self,
        body: str,
        *,
        response: SweepHttpResponse | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        checkpoint()
        response = (
            replace(response, text=body)
            if response is not None
            else SweepHttpResponse(200, body, EXPLORE_URL)
        )
        rpc_status = raw_rpc_error_status(body)
        if response.status == 429 or rpc_status == RPC_THROTTLE_STATUS:
            cause = "HTTP 429" if response.status == 429 else f"RPC status {RPC_THROTTLE_STATUS}"
            reason = f"Google Explore catalog returned {cause}."
            basis = None
            until = None
            if self._proxy is None:
                checkpoint()
                state = (
                    note_rate_limited(retry_after_seconds, endpoint=response.url)
                    if response.status == 429
                    else note_rate_limited(
                        basis="heuristic_rpc_13", cause="rpc_13", endpoint=response.url
                    )
                )
                reason = rate_limit_advice(state, reason=cause)
                basis = state.get("basis", "unknown")
                until = recorded_expiry(state)
            self._stopped_error = GoogleFlightsBlocked(
                reason,
                status=429,
                retry_until=until,
                diagnostics=response_diagnostics(
                    replace(response, cooldown_basis=basis), response.url
                ),
            )
            raise self._stopped_error
        try:
            raise_for_sweep_response(response, response.url)
        except GoogleFlightsBlocked as exc:
            self._stopped_error = exc
            raise
        if "travel.frontend.flights.ErrorResponse" in body:
            raise GoogleFlightsRejected(
                "Google Explore rejected the catalog request without an owned cause."
            )

    def close(self) -> None:
        self._explore_browser.close()
        super().close()
