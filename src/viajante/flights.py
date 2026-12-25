"""One-shot flight search and the Google Flights search loop."""

from __future__ import annotations

import functools
import random
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Literal, Optional, Protocol, Sequence, Tuple

from viajante.adaptive import budget_candidates, run_budgeted
from viajante.control import (
    SearchDeadline,
    checkpoint,
    controlled,
    current_control,
    interruptible_sleep,
)
from viajante.dates import nearby_date_grid, validate_nearby_days
from viajante.flight_evidence import _report_with_evidence, _stamp_google_flights_urls
from viajante.flight_filters import (
    NO_OFFER_FILTERS,
    OfferFilters,
    parse_code_list,
    parse_offer_filters,
)
from viajante.flight_offers import (
    FlightSort,
    _rank_offers,
    _recommend,
    _shop_offers,
    compare_nonstop_vs_one_stop,
    offers_from_cards,
    validate_sort,
)
from viajante.flight_packages import _packaged_eligible, package_shop_filters
from viajante.flight_provider import provider_options
from viajante.flight_routes import (
    _is_route_spec,
    _overlay_carrier_filters,
    _progress_label,
    _reject_same_metro,
    as_trips,
    drop_excluded_airport_trips,
    expand_nearby_trips,
    keep_included_dest_trips,
    overlay_trip_fields,
    parse_flight_plan,
)
from viajante.google_flights import (
    RawFlightCard,
    SweepTransportError,
)
from viajante.google_flights_detail import (
    GoogleFlightsSource,
)
from viajante.google_flights_public import PublicGoogleFlightsHttpSource as GoogleFlightsHttpSource
from viajante.google_flights_public import classify_failure
from viajante.history import recorded_flights
from viajante.models import (
    DatePriceRow,
    FetchBackend,
    FlightCabin,
    FlightQuery,
    MultiCity,
    NearbyDates,
    QueryFailure,
    QueryResult,
    QuerySuccess,
    RoundTrip,
    SearchError,
    SearchErrorCode,
    SearchReport,
    Trip,
    normalize_country,
)
from viajante.models_common import DEFAULT_TOP, empty_reason_for_rows
from viajante.orchestration import (
    inter_query_delay_seconds,
    retry_backoff_seconds,
    run_attempts,
    should_retry,
    sweep_inter_query_delay_seconds,
)
from viajante.quote import resolve_baggage_buffer, resolve_trips_currency
from viajante.ratelimit import NOT_SENT
from viajante.storage import default_state_dir

FetchMode = Literal["auto", "sweep", "detail", "browser"]


EXCLUDE_BASIC_REFUSAL = (
    "exclude_basic_economy is refused: Google's public page shows no echo of the "
    "basic-economy exclusion, so viajante cannot prove it applied, and it has no local "
    "fare-class check to fall back on."
)
ECHO_ONLY_DETAIL_REFUSAL = (
    "less_emissions and hide_separate_tickets run only on the public page "
    "(fetch 'auto' or 'sweep'); fetch 'detail'/'browser' cannot apply them, "
    "and they have no "
    "local check."
)
ECHO_ONLY_TRIP_REFUSAL = (
    "less_emissions and hide_separate_tickets apply only to one-way searches; "
    "round-trip and multi-city searches cannot send them, and they have no local check."
)


def _overlay_provider_options(
    trips: Sequence[Trip],
    filters: OfferFilters,
    *,
    planned: Literal["sweep", "detail", "browser"],
    less_emissions: bool,
    hide_separate_tickets: bool,
) -> tuple[Trip, ...]:
    """Send the named bounds to Google's one-way public page; keep the rest local.

    A detail search and round-trip or multi-city searches keep every bound local.
    less_emissions and hide_separate_tickets have no local check, so they are refused
    anywhere the page cannot echo them.
    """
    echo_only = less_emissions or hide_separate_tickets
    if echo_only and planned in ("detail", "browser"):
        raise ValueError(ECHO_ONLY_DETAIL_REFUSAL)
    if echo_only and not all(isinstance(trip, FlightQuery) for trip in trips):
        raise ValueError(ECHO_ONLY_TRIP_REFUSAL)
    if planned in ("detail", "browser"):
        return tuple(trips)
    return tuple(
        replace(
            trip,
            provider=provider_options(
                trip,
                filters,
                less_emissions=less_emissions,
                hide_separate_tickets=hide_separate_tickets,
            ),
        )
        if isinstance(trip, FlightQuery)
        else trip
        for trip in trips
    )


def resolve_fetch_mode(fetch: FetchMode) -> Literal["sweep", "detail", "browser"]:
    if fetch in ("detail", "browser"):
        return fetch
    if fetch in ("auto", "sweep"):
        return "sweep"
    raise ValueError("fetch must be 'auto', 'sweep', 'detail', or 'browser'")


@dataclass(frozen=True)
class PreparedFlightSearch:
    trips: tuple[Trip, ...]
    currency: str
    baggage_buffer: int
    country: Optional[str]
    backend: Literal["sweep", "detail", "browser"]


def prepare_flight_search(
    queries: Sequence[Trip],
    *,
    filters: OfferFilters,
    exclude_airports: Optional[Sequence[str]],
    include_airports: Optional[Sequence[str]],
    currency: Optional[str],
    baggage_buffer: Optional[int],
    country: Optional[str],
    airlines: Optional[Sequence[str]],
    exclude_airlines: Optional[Sequence[str]],
    alliances: Optional[Sequence[str]],
    exclude_alliances: Optional[Sequence[str]],
    fetch: FetchMode,
    less_emissions: bool,
    hide_separate_tickets: bool,
) -> PreparedFlightSearch:
    """Prepare the same provider request for execution and offline validation."""
    if not queries:
        raise ValueError("at least one query is required")
    for trip in queries:
        origin = getattr(trip, "origin", None)
        destination = getattr(trip, "destination", None)
        if isinstance(origin, str) and isinstance(destination, str):
            _reject_same_metro(origin, destination)
    currency = resolve_trips_currency(currency, queries)
    baggage_buffer = resolve_baggage_buffer(baggage_buffer, currency)
    country = normalize_country(country)
    kept = keep_included_dest_trips(queries, include_airports)
    kept = drop_excluded_airport_trips(kept, exclude_airports)
    planned = resolve_fetch_mode(fetch)
    if kept:
        kept = _overlay_carrier_filters(
            kept,
            airlines=airlines,
            exclude_airlines=exclude_airlines,
            alliances=alliances,
            exclude_alliances=exclude_alliances,
        )
        kept = _overlay_provider_options(
            kept,
            filters,
            planned=planned,
            less_emissions=less_emissions,
            hide_separate_tickets=hide_separate_tickets,
        )
    return PreparedFlightSearch(tuple(kept), currency, baggage_buffer, country, planned)


class _SourceConfig(Protocol):
    @property
    def html_lang(self) -> str: ...

    @property
    def currency(self) -> str: ...


class _FlightSource(Protocol):
    @property
    def config(self) -> _SourceConfig: ...

    def fetch(self, trip: Trip) -> Sequence[RawFlightCard]: ...

    def reset(self) -> None: ...

    def close(self) -> None: ...


def _empty_excluded_flight_report(
    trips: Sequence[Trip],
    *,
    currency: str,
) -> SearchReport:
    """Named origin/dest excluded and nearby did not keep an owned alt."""
    seeds = tuple(trip for trip in trips if not getattr(trip, "nearby_label", None))
    if not seeds:
        seeds = tuple(trips[:1])
    return SearchReport(
        searched_at=datetime.now(timezone.utc),
        queries=tuple(
            QuerySuccess(
                query=trip, raw_count=0, eligible_count=0, offers=(), empty_reason="filtered_out"
            )
            for trip in seeds
        ),
        currency=currency,
        fetch_ms=0,
    )


_NearbyRows = dict[FlightQuery | RoundTrip, DatePriceRow]


def _run_search(
    trips: Sequence[Trip],
    *,
    top: int,
    source: _FlightSource,
    sleep: Callable[[float], None],
    random_gen: random.Random,
    now: Callable[[], datetime],
    baggage_buffer: int = 0,
    progress: Optional[Callable[[str], None]] = None,
    locale: str = "en",
    currency: str,
    fetch_backend: Optional[FetchBackend] = None,
    sort: FlightSort = "ranked",
    inter_query_delay: Callable[[random.Random], float] = inter_query_delay_seconds,
    filters: OfferFilters = NO_OFFER_FILTERS,
    retry_backoff: Callable[[int, random.Random], float] = retry_backoff_seconds,
    include_price_history: bool = False,
    nearby_rows: Optional[_NearbyRows] = None,
    progress_offset: int = 0,
    progress_total: Optional[int] = None,
) -> SearchReport:
    report_progress = progress or (lambda _: None)
    results: list[QueryResult] = []

    def announce(index: int, trip: Trip) -> None:
        total = progress_total or len(trips)
        report_progress(f"[{progress_offset + index + 1}/{total}] {_progress_label(trip)}")

    def _success_from_cards(trip: Trip, cards: Sequence[RawFlightCard]) -> QuerySuccess:
        packaged = len(trip.legs) > 1
        shop_filters = package_shop_filters(filters, packaged)
        pool, eligible = _shop_offers(cards, trip, shop_filters, baggage_buffer=baggage_buffer)
        if packaged:
            pool = eligible = _packaged_eligible(eligible, trip, filters, top=top, sort=sort)
        ranked = _rank_offers(eligible, top=top, sort=sort)
        recommendation = _recommend(trip, pool, filters, currency=currency, packaged=packaged)
        metadata_for = getattr(source, "metadata_for", None)
        page_error, scope_bound = metadata_for(trip) if callable(metadata_for) else (None, False)
        page_errors: tuple[SearchError, ...] = (
            (classify_failure(page_error),) if page_error is not None else ()
        )
        card_error = getattr(source, "card_parse_error", None)
        if callable(card_error):
            extra = card_error(trip)
            if extra is not None:
                page_errors = (*page_errors, extra)
        if (
            nearby_rows is not None
            and not page_errors
            and isinstance(trip, (FlightQuery, RoundTrip))
        ):
            # Use the calendar's fare pool. A display shortlist can hide the cheapest
            # fare, and package ranking may stop after only the first passing chunk.
            daily = (
                eligible
                if isinstance(trip, FlightQuery)
                else offers_from_cards(cards, trip, filters, baggage_buffer=baggage_buffer)
            )
            if daily:
                day_query = replace(trip, nearby_label=None) if trip.nearby_label else trip
                nearby_rows[day_query] = DatePriceRow(
                    departure_date=trip.departure_date,
                    return_date=trip.return_date if isinstance(trip, RoundTrip) else None,
                    price=min(offer.price for offer in daily),
                    scope_bound=scope_bound,
                )
        insight_for = getattr(source, "price_insight_for", None)
        insight, insight_error = insight_for(trip) if callable(insight_for) else (None, None)
        if insight is not None and not include_price_history and insight.history is not None:
            insight = replace(insight, history=None)
        return QuerySuccess(
            query=trip,
            raw_count=len(cards),
            eligible_count=len(eligible),
            offers=ranked,
            stops_compare=compare_nonstop_vs_one_stop(eligible),
            recommendation=recommendation,
            page_errors=page_errors,
            scope_bound=scope_bound,
            price_insight=insight,
            price_insight_error=insight_error,
            empty_reason=None if ranked else empty_reason_for_rows(len(cards)),
        )

    def _stamp(result: QueryResult) -> QueryResult:
        return _stamp_google_flights_urls(
            result,
            html_lang=getattr(source.config, "html_lang", "en"),
            currency=currency,
            country=getattr(source.config, "country", None),
        )

    def _maybe_reset(failure: SearchError) -> None:
        if should_retry(failure) or failure.code == SearchErrorCode.BLOCKED:
            source.reset()

    def _search_one(trip: Trip, *, start_attempt: int = 0) -> QueryResult:
        def _attempt() -> QueryResult:
            checkpoint()
            return _success_from_cards(trip, source.fetch(trip))

        outcome, failure = run_attempts(
            _attempt,
            classify=classify_failure,
            on_failure=_maybe_reset,
            give_up=lambda exc, failure: (
                not should_retry(failure, transport=isinstance(exc, SweepTransportError))
            ),
            backoff=lambda attempt: retry_backoff(attempt, random_gen),
            sleep=sleep,
            start_attempt=start_attempt,
        )
        if outcome is None:
            outcome = QueryFailure(
                query=trip,
                error=failure
                or SearchError(
                    code=SearchErrorCode.FETCH_FAILED,
                    message="Google Flights search failed.",
                ),
            )
            report_progress(f"  {outcome.error.code.value}: {outcome.error.message}")
        return _stamp(outcome)

    fetch_batch = getattr(source, "fetch_many", None)
    if (
        callable(fetch_batch)
        and len(trips) > 1
        and all(isinstance(trip, (FlightQuery, RoundTrip)) for trip in trips)
    ):
        for index, trip in enumerate(trips):
            announce(index, trip)
        # fetch_many settles every failure after its first send per trip, so this fallback only
        # sees a batch that raised before any request went out. A resend here cannot repeat one.
        try:
            checkpoint()
            batch_rows = fetch_batch(list(trips))
        except SearchDeadline as exc:
            # The deadline is final: no resend, every query is `deadline`, not `no_results`.
            failure = classify_failure(exc)
            for trip in trips:
                results.append(_stamp(QueryFailure(query=trip, error=failure)))
            return _report_with_evidence(
                results,
                searched_at=now(),
                locale=locale,
                currency=currency,
                fetch_backend=fetch_backend,
                fetch_ms=None,
            )
        except Exception:
            batch_rows = None
        if batch_rows is not None:
            for trip, cards_or_exc in zip(trips, batch_rows, strict=True):
                if not isinstance(cards_or_exc, BaseException):
                    try:
                        results.append(_stamp(_success_from_cards(trip, cards_or_exc)))
                    except SearchDeadline as exc:
                        results.append(
                            _stamp(QueryFailure(query=trip, error=classify_failure(exc)))
                        )
                    continue
                failure = classify_failure(cards_or_exc)
                transport = isinstance(cards_or_exc, SweepTransportError)
                if not should_retry(failure, transport=transport):
                    _maybe_reset(failure)
                    outcome = QueryFailure(query=trip, error=failure)
                    report_progress(f"  {outcome.error.code.value}: {outcome.error.message}")
                    results.append(_stamp(outcome))
                    continue
                results.append(_search_one(trip, start_attempt=1))
            searched_at = now()
            return _report_with_evidence(
                results,
                searched_at=searched_at,
                locale=locale,
                currency=currency,
                fetch_backend=fetch_backend,
                fetch_ms=None,
            )

    blocked: Optional[SearchError] = None
    for index, trip in enumerate(trips):
        if blocked is not None:
            results.append(
                _stamp(
                    QueryFailure(
                        query=trip, error=replace(blocked, message=NOT_SENT + blocked.message)
                    )
                )
            )
            continue
        announce(index, trip)
        result = _search_one(trip)
        results.append(result)
        if isinstance(result, QueryFailure) and result.error.code == SearchErrorCode.BLOCKED:
            blocked = result.error
        if index + 1 < len(trips) and blocked is None:
            sleep(inter_query_delay(random_gen))
    searched_at = now()
    return _report_with_evidence(
        results,
        searched_at=searched_at,
        locale=locale,
        currency=currency,
        fetch_backend=fetch_backend,
        fetch_ms=None,
    )


def get_flights(
    query: str | Sequence[str] | Trip | Sequence[Trip],
    *,
    trip: str = "one-way",
    max_stops: Optional[int] = None,
    adults: Optional[int] = None,
    cabin: Optional[FlightCabin] = None,
    bags: Optional[int] = None,
    carry_on: Optional[int] = None,
    price_cap: Optional[int] = None,
    children: Optional[int] = None,
    infants_in_seat: Optional[int] = None,
    infants_on_lap: Optional[int] = None,
    nearby: bool = False,
    top: int = DEFAULT_TOP,
    baggage_buffer: Optional[int] = None,
    progress: Optional[Callable[[str], None]] = None,
    sort: FlightSort = "ranked",
    fetch: FetchMode = "auto",
    max_layover_hours: Optional[float] = None,
    min_layover_hours: Optional[float] = None,
    max_duration_hours: Optional[float] = None,
    airlines: Optional[Sequence[str]] = None,
    exclude_airlines: Optional[Sequence[str]] = None,
    alliances: Optional[Sequence[str]] = None,
    exclude_alliances: Optional[Sequence[str]] = None,
    depart_window: Optional[Tuple[int, int]] = None,
    arrive_before: Optional[int] = None,
    depart_after: Optional[int] = None,
    depart_before: Optional[int] = None,
    arrive_after: Optional[int] = None,
    less_emissions: bool = False,
    hide_separate_tickets: bool = False,
    exclude_basic_economy: bool = False,
    via: Optional[Sequence[str]] = None,
    exclude_via: Optional[Sequence[str]] = None,
    no_overnight: Optional[Sequence[str]] = None,
    require_overnight: Optional[Sequence[str]] = None,
    exclude_airports: Optional[Sequence[str]] = None,
    include_airports: Optional[Sequence[str]] = None,
    currency: Optional[str] = None,
    country: Optional[str] = None,
    proxy: Optional[str] = None,
    cancel: Optional[threading.Event] = None,
    deadline_seconds: Optional[float] = None,
    nearby_days: int = 0,
    include_price_history: bool = False,
    query_budget: Optional[int] = None,
    adaptive_days: int = 0,
) -> SearchReport:
    """One-shot flight search from a route spec or trips.

    A string like ``ORIGIN-DEST:DATE`` (or a sequence of those) is parsed like
    the CLI. Any other string raises ``ValueError``.
    """
    search_kw: dict[str, Any] = {
        "top": top,
        "baggage_buffer": baggage_buffer,
        "progress": progress,
        "sort": sort,
        "fetch": fetch,
        "max_layover_hours": max_layover_hours,
        "min_layover_hours": min_layover_hours,
        "max_duration_hours": max_duration_hours,
        "airlines": airlines,
        "exclude_airlines": exclude_airlines,
        "alliances": alliances,
        "exclude_alliances": exclude_alliances,
        "depart_window": depart_window,
        "arrive_before": arrive_before,
        "depart_after": depart_after,
        "depart_before": depart_before,
        "arrive_after": arrive_after,
        "less_emissions": less_emissions,
        "hide_separate_tickets": hide_separate_tickets,
        "exclude_basic_economy": exclude_basic_economy,
        "via": via,
        "exclude_via": exclude_via,
        "no_overnight": no_overnight,
        "require_overnight": require_overnight,
        "exclude_airports": exclude_airports,
        "include_airports": include_airports,
        "currency": currency,
        "country": country,
        "proxy": proxy,
        "cancel": cancel,
        "deadline_seconds": deadline_seconds,
        "nearby_days": nearby_days,
        "include_price_history": include_price_history,
        "query_budget": query_budget,
        "adaptive_days": adaptive_days,
    }

    def _search(trips: Sequence[Trip]) -> SearchReport:
        return search_flights(
            overlay_trip_fields(
                trips,
                adults=adults,
                children=children,
                infants_in_seat=infants_in_seat,
                infants_on_lap=infants_on_lap,
                cabin=cabin,
                max_stops=max_stops,
                bags=bags,
                carry_on=carry_on,
                price_cap=price_cap,
            ),
            **search_kw,
        )

    if isinstance(query, str) and not _is_route_spec(query):
        raise ValueError(
            "get_flights takes a route spec like JFK-LHR:YYYY-MM-DD or Trip objects; "
            "turning a natural-language prompt into a route is the caller's job"
        )
    if isinstance(query, str):
        specs: Sequence[str] = (query.strip(),)
    elif isinstance(query, (FlightQuery, RoundTrip, MultiCity)):
        trips = expand_nearby_trips((query,), nearby=nearby)
        return _search(trips)
    else:
        items = tuple(query)
        if items and isinstance(items[0], str):
            specs = items  # type: ignore[assignment]
        else:
            trips = expand_nearby_trips(as_trips(items), nearby=nearby)  # type: ignore[arg-type]
            return _search(trips)
    parsed_plan = parse_flight_plan(
        specs,
        trip=trip,
        max_stops=max_stops if max_stops is not None else 1,
        adults=adults if adults is not None else 1,
        cabin=cabin if cabin is not None else "economy",
        bags=bags,
        carry_on=carry_on,
        price_cap=price_cap,
        children=children if children is not None else 0,
        infants_in_seat=infants_in_seat if infants_in_seat is not None else 0,
        infants_on_lap=infants_on_lap if infants_on_lap is not None else 0,
    )
    trips = expand_nearby_trips(as_trips(parsed_plan), nearby=nearby)
    return _search(trips)


def validate_flight_search_args(
    *,
    top: int,
    sort: str,
    fetch: str,
    max_layover_hours: Optional[float] = None,
    min_layover_hours: Optional[float] = None,
    max_duration_hours: Optional[float] = None,
    depart_window: Optional[Tuple[int, int]] = None,
    arrive_before: Optional[int] = None,
    depart_after: Optional[int] = None,
    depart_before: Optional[int] = None,
    arrive_after: Optional[int] = None,
    exclude_basic_economy: bool = False,
    via: Optional[Sequence[str]] = None,
    exclude_via: Optional[Sequence[str]] = None,
    no_overnight: Optional[Sequence[str]] = None,
    require_overnight: Optional[Sequence[str]] = None,
    exclude_airports: Optional[Sequence[str]] = None,
    include_airports: Optional[Sequence[str]] = None,
    nearby_days: int = 0,
) -> Tuple[OfferFilters, Optional[Tuple[str, ...]], Optional[Tuple[str, ...]]]:
    """Every check on search arguments alone, before any lock, fetch or state write.

    Shared by `search_flights`, the MCP tool and saved watches so they reject the same input.
    """
    if top <= 0:
        raise ValueError("top must be positive")
    if exclude_basic_economy:
        raise ValueError(EXCLUDE_BASIC_REFUSAL)
    filters = parse_offer_filters(
        max_layover_hours=max_layover_hours,
        min_layover_hours=min_layover_hours,
        max_duration_hours=max_duration_hours,
        depart_window=depart_window,
        arrive_before=arrive_before,
        depart_after=depart_after,
        depart_before=depart_before,
        arrive_after=arrive_after,
        via=via,
        exclude_via=exclude_via,
        no_overnight=no_overnight,
        require_overnight=require_overnight,
    )
    parsed_exclude = parse_code_list(exclude_airports, role="exclude-airports")
    parsed_include = parse_code_list(include_airports, role="include-airports")
    validate_sort(sort)
    if fetch not in ("auto", "sweep", "detail", "browser"):
        raise ValueError("fetch must be 'auto', 'sweep', 'detail', or 'browser'")
    validate_nearby_days(nearby_days)
    return filters, parsed_exclude, parsed_include


def _nearby_progress(progress: Callable[[str], None]) -> Callable[[str], None]:
    def report(line: str) -> None:
        # The date sweep's "[i/n]" lines would reset the flight-search progress total.
        if line.lstrip().startswith("["):
            line = "nearby " + line.lstrip()
        progress(line)

    return report


def _query_blocked(result: QueryResult) -> bool:
    return isinstance(result, QueryFailure) and result.error.code == SearchErrorCode.BLOCKED


def _grid_blocked(grid: NearbyDates) -> bool:
    return any(
        cell.error is not None and cell.error.code == SearchErrorCode.BLOCKED
        for cell in grid.prices
    )


def _wants_nearby_grid(report: SearchReport, days: int) -> bool:
    control = current_control()
    if days <= 0 or (control is not None and control.cut):
        return False
    if any(_query_blocked(result) for result in report.queries):
        return False
    return any(isinstance(result.query, (FlightQuery, RoundTrip)) for result in report.queries)


def _attach_nearby_dates(
    report: SearchReport,
    *,
    source: _FlightSource,
    days: int,
    nearby_rows: Optional[_NearbyRows],
    filters: OfferFilters,
    baggage_buffer: int,
    progress: Callable[[str], None],
) -> SearchReport:
    if not _wants_nearby_grid(report, days):
        return report
    if any(isinstance(result.query, MultiCity) for result in report.queries):
        progress("nearby dates: multi-city queries are omitted")
    note = _nearby_progress(progress)
    updated: list[QueryResult] = []
    stopped = False
    for result in report.queries:
        if stopped or not isinstance(result.query, (FlightQuery, RoundTrip)):
            updated.append(result)
            continue
        grid = nearby_date_grid(
            source,
            result.query,
            days,
            filters=filters,
            baggage_buffer=baggage_buffer,
            progress=note,
            observed=nearby_rows,
        )
        if grid is None:
            updated.append(result)
            continue
        updated.append(replace(result, nearby_dates=grid))
        if _grid_blocked(grid):
            stopped = True
            progress("nearby dates stopped after a provider block")
    return replace(report, queries=tuple(updated))


@controlled
@recorded_flights
def search_flights(
    queries: Sequence[Trip],
    *,
    top: int = DEFAULT_TOP,
    baggage_buffer: Optional[int] = None,
    progress: Optional[Callable[[str], None]] = None,
    sort: FlightSort = "ranked",
    fetch: FetchMode = "auto",
    max_layover_hours: Optional[float] = None,
    min_layover_hours: Optional[float] = None,
    max_duration_hours: Optional[float] = None,
    airlines: Optional[Sequence[str]] = None,
    exclude_airlines: Optional[Sequence[str]] = None,
    alliances: Optional[Sequence[str]] = None,
    exclude_alliances: Optional[Sequence[str]] = None,
    depart_window: Optional[Tuple[int, int]] = None,
    arrive_before: Optional[int] = None,
    depart_after: Optional[int] = None,
    depart_before: Optional[int] = None,
    arrive_after: Optional[int] = None,
    less_emissions: bool = False,
    hide_separate_tickets: bool = False,
    exclude_basic_economy: bool = False,
    via: Optional[Sequence[str]] = None,
    exclude_via: Optional[Sequence[str]] = None,
    no_overnight: Optional[Sequence[str]] = None,
    require_overnight: Optional[Sequence[str]] = None,
    exclude_airports: Optional[Sequence[str]] = None,
    include_airports: Optional[Sequence[str]] = None,
    currency: Optional[str] = None,
    country: Optional[str] = None,
    proxy: Optional[str] = None,
    cancel: Optional[threading.Event] = None,
    deadline_seconds: Optional[float] = None,
    nearby_days: int = 0,
    include_price_history: bool = False,
    query_budget: Optional[int] = None,
    adaptive_days: int = 0,
) -> SearchReport:
    if not queries:
        raise ValueError("at least one query is required")
    filters, parsed_exclude_airports, parsed_include_airports = validate_flight_search_args(
        top=top,
        sort=sort,
        fetch=fetch,
        max_layover_hours=max_layover_hours,
        min_layover_hours=min_layover_hours,
        max_duration_hours=max_duration_hours,
        depart_window=depart_window,
        arrive_before=arrive_before,
        depart_after=depart_after,
        depart_before=depart_before,
        arrive_after=arrive_after,
        exclude_basic_economy=exclude_basic_economy,
        via=via,
        exclude_via=exclude_via,
        no_overnight=no_overnight,
        require_overnight=require_overnight,
        exclude_airports=exclude_airports,
        include_airports=include_airports,
        nearby_days=nearby_days,
    )
    original = tuple(queries)
    prepared = prepare_flight_search(
        original,
        filters=filters,
        exclude_airports=parsed_exclude_airports,
        include_airports=parsed_include_airports,
        currency=currency,
        baggage_buffer=baggage_buffer,
        country=country,
        airlines=airlines,
        exclude_airlines=exclude_airlines,
        alliances=alliances,
        exclude_alliances=exclude_alliances,
        fetch=fetch,
        less_emissions=less_emissions,
        hide_separate_tickets=hide_separate_tickets,
    )
    currency, baggage_buffer, country = prepared.currency, prepared.baggage_buffer, prepared.country
    trips, planned = prepared.trips, prepared.backend
    candidates = budget_candidates(
        trips or original, query_budget, adaptive_days, planned, nearby_days
    )
    if not trips:
        return _empty_excluded_flight_report(original, currency=currency)
    report_progress = progress or (lambda _: None)
    started = time.perf_counter()

    def _zero_backoff(_attempt: int, _rng: Any) -> float:
        return 0.0

    backoff: Callable[[int, Any], float]
    if planned == "sweep":
        source: _FlightSource = GoogleFlightsHttpSource(
            currency=currency, country=country, proxy=proxy
        )
        delay = sweep_inter_query_delay_seconds
        backoff = _zero_backoff
    else:
        source = GoogleFlightsSource(
            default_state_dir(),
            currency=currency,
            country=country,
            proxy=proxy,
            browser_json=planned == "browser",
        )
        delay = inter_query_delay_seconds
        backoff = retry_backoff_seconds

    def execute(
        trips_to_search: Sequence[Trip],
        *,
        source: _FlightSource,
        inter_query_delay: Callable[[random.Random], float],
        fetch_backend: FetchBackend,
        retry_backoff: Callable[[int, random.Random], float] = retry_backoff_seconds,
    ) -> SearchReport:
        grid_client: Optional[GoogleFlightsHttpSource] = None
        nearby_rows: Optional[_NearbyRows] = (
            {} if nearby_days and getattr(source, "transport", None) == "public_page" else None
        )
        try:
            run = functools.partial(
                _run_search,
                top=top,
                source=source,
                sleep=interruptible_sleep,
                random_gen=random.Random(),
                now=lambda: datetime.now(timezone.utc),
                baggage_buffer=baggage_buffer,
                progress=progress,
                locale=source.config.html_lang,
                currency=source.config.currency,
                fetch_backend=fetch_backend,
                sort=sort,
                inter_query_delay=inter_query_delay,
                filters=filters,
                retry_backoff=retry_backoff,
                include_price_history=include_price_history,
                nearby_rows=nearby_rows,
            )
            if query_budget is not None:
                offset = 0

                def wave(batch: Sequence[Trip]) -> SearchReport:
                    nonlocal offset
                    result = run(batch, progress_offset=offset, progress_total=count)
                    offset += len(batch)
                    return result

                return run_budgeted(candidates, query_budget, wave)
            report = run(trips_to_search)
            client: _FlightSource = source
            if (
                nearby_days
                and fetch_backend in ("detail", "browser")
                and _wants_nearby_grid(report, nearby_days)
            ):
                grid_client = GoogleFlightsHttpSource(
                    currency=currency, country=country, proxy=proxy
                )
                client = grid_client
            return _attach_nearby_dates(
                report,
                source=client,
                days=nearby_days,
                nearby_rows=nearby_rows,
                filters=filters,
                baggage_buffer=baggage_buffer,
                progress=report_progress,
            )
        finally:
            if grid_client is not None:
                grid_client.close()
            source.close()

    count = len(trips) if query_budget is None else min(len(candidates), query_budget)
    noun = "query" if count == 1 else "queries"
    report_progress(f"fetch: {planned} ({count} {noun})")
    report = execute(
        trips,
        source=source,
        inter_query_delay=delay,
        fetch_backend=planned,
        retry_backoff=backoff,
    )
    backend: FetchBackend = planned
    fetch_ms = max(0, int((time.perf_counter() - started) * 1000))
    return replace(report, fetch_backend=backend, fetch_ms=fetch_ms)
