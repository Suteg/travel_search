"""MCP tool handlers. Import the public API only; do not import the MCP SDK."""

from __future__ import annotations

import functools
import hashlib
import threading
import time
from contextvars import ContextVar
from datetime import date
from typing import Any, Mapping, Optional, Sequence

from viajante.adaptive import budget_candidates
from viajante.airports import lookup_airports, metro_members, parse_exclude_regions
from viajante.carriers import parse_airline_codes, parse_alliances
from viajante.combinations import combine
from viajante.control import (
    SearchControl,
    active,
    check_cancelled,
    current_control,
    validate_deadline_seconds,
)
from viajante.dates import (
    flex_window,
    parse_route_pair,
    resolve_date_trip,
    search_dates,
    search_flex,
    validate_date_window,
)
from viajante.deals import DEFAULT_QUERY_BUDGET, DEFAULT_SEEN_DAYS, search_deals
from viajante.details import get_hotel_details
from viajante.envelope import stamp_local, stamp_recheck, stamp_search, stamp_split
from viajante.evidence import (
    Snapshot,
    failure_codes,
    find_offer,
    owns_amounts,
    record,
    record_snapshot,
    referenced_flight,
    search_snapshot,
    selected_reference,
    selection_records,
)
from viajante.evidence import verify_answer as verify_answer_evidence
from viajante.explore import (
    DEFAULT_EXPLORE_TOP,
    month_window,
    search_explore,
    validate_explore_window,
)
from viajante.flight_filters import (
    parse_depart_window,
    parse_named_clock,
    parse_offer_filters,
    parse_overnight_airports,
    parse_via_airports,
)
from viajante.flight_offers import FlightSort
from viajante.flight_routes import (
    _overlay_carrier_filters,
    as_trips,
    expand_nearby_trips,
    metro_fanout_warning,
    parse_flight_plan,
)
from viajante.flights import (
    DEFAULT_TOP,
    prepare_flight_search,
    search_flights,
    validate_flight_search_args,
)
from viajante.hotels import (
    HotelSort,
    HotelSourceName,
    resolve_hotel_currency,
    search_hotels,
    validate_hotel_search_args,
    validate_hotel_sort,
    validate_max_distance,
    validate_near,
)
from viajante.incremental import incremental_result
from viajante.mcp_errors import SEARCH_IN_PROGRESS_MESSAGE, SearchInProgress
from viajante.models import FlightCabin, HotelQuery
from viajante.points import (
    award_offer_from_mapping,
    compare_award,
    parse_balances,
    transfer_paths,
)
from viajante.quote import (
    resolve_baggage_buffer,
    resolve_quote_and_buffer,
    resolve_trips_currency,
)
from viajante.recheck import recheck_offer
from viajante.skiplagged import search_hidden_city
from viajante.skiplagged_hotels import search_hotel_rooms
from viajante.split import (
    DEFAULT_MIN_CONNECTION_HOURS,
    search_split_tickets,
    validate_split_request,
)
from viajante.split_filters import SplitFilters
from viajante.stays import plan_stay_blocks, split_stay_costs
from viajante.storage import UnreadableStateError, reports_payload
from viajante.trip import search_trip, stay_window_from_trips
from viajante.validate import validate_itinerary

_SEARCH_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
CACHE_SECONDS = 300.0
_CACHE: dict[tuple[str, str], tuple[float, Snapshot]] = {}
# Only cacheable searches hand their snapshot to the wrapper. Watches bypass it.
_PENDING: ContextVar[Optional[list[Snapshot]]] = ContextVar("pending_snapshot", default=None)


_SPLIT_NOT_OFFER_KEYS = frozenset({"via", "exclude_airports", "include_airports"})


def _shop_filters(
    *,
    depart_window: Optional[str] = None,
    arrive_before: Optional[str] = None,
    depart_after: Optional[str] = None,
    max_duration: Optional[float] = None,
    min_layover: Optional[float] = None,
    max_layover: Optional[float] = None,
    via: Optional[str] = None,
    exclude_via: Optional[str] = None,
    no_overnight: Optional[str] = None,
    require_overnight: Optional[str] = None,
    exclude_airports: Optional[str] = None,
    include_airports: Optional[str] = None,
) -> dict[str, Any]:
    """Parse the raw shop filter strings the flight-shaped tools share, under one set of names."""
    return dict(
        depart_window=parse_depart_window(depart_window),
        arrive_before=parse_named_clock(arrive_before, role="arrive-before"),
        depart_after=parse_named_clock(depart_after, role="depart-after"),
        max_duration_hours=max_duration,
        min_layover_hours=min_layover,
        max_layover_hours=max_layover,
        via=parse_via_airports(via),
        exclude_via=parse_via_airports(exclude_via, role="exclude-via"),
        no_overnight=parse_overnight_airports(no_overnight, role="no-overnight"),
        require_overnight=parse_overnight_airports(require_overnight, role="require-overnight"),
        exclude_airports=parse_via_airports(exclude_airports, role="exclude-airports"),
        include_airports=parse_via_airports(include_airports, role="include-airports"),
    )


def _reject_past(dates: Sequence[date], *, label: str = "departure") -> None:
    today = date.today()
    for value in dates:
        if value < today:
            raise ValueError(f"{label} date is in the past: {value.isoformat()}")


def check_search_params(tool, params: Mapping[str, object]) -> None:
    """Prepare a saved search without running it or accessing the replay cache."""
    validate_deadline_seconds(params.get("deadline_seconds"))
    tool.prepare(**params)


def _prepared_search(prepare):
    """Expose one preparation boundary to both execution and saved watches."""

    @functools.wraps(prepare)
    def run(*args, **kwargs):
        return _with_search_lock(prepare(*args, **kwargs))

    run.prepare = prepare
    return run


def _with_search_lock(fn):
    if not _SEARCH_LOCK.acquire(blocking=False):
        raise SearchInProgress(SEARCH_IN_PROGRESS_MESSAGE)
    try:
        return fn()
    finally:
        _SEARCH_LOCK.release()


def _owned(payload: dict, report=None) -> dict:
    check_cancelled()
    selections = selection_records(payload, report)
    pending = _PENDING.get()
    if pending is None:
        record(payload, selections=selections, cancelled=check_cancelled)
    else:
        pending.append(Snapshot(payload, selections))
    return payload


def _searched(payload: dict, report=None) -> dict:
    return _owned(stamp_search(payload), report)


def _cached(fn):
    """Replay an identical successful search for CACHE_SECONDS instead of asking Google again."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        validate_deadline_seconds(kwargs.get("deadline_seconds"))
        incremental = since = None
        if fn.__name__ in ("search_flights_tool", "search_hotels_tool"):
            incremental = kwargs.pop("incremental", False)
            since = kwargs.pop("since_result", None)
            if type(incremental) is not bool:
                raise ValueError("incremental must be a boolean")
            if since is not None and (not isinstance(since, str) or not since):
                raise ValueError("since_result must be a result_id")
        keyed = sorted((k, v) for k, v in kwargs.items() if k != "deadline_seconds")
        key = (fn.__name__, repr((args, keyed)))
        previous = None
        digest = None
        if incremental or since is not None:
            digest = hashlib.sha256(key[1].encode()).digest()
            if since is not None:
                previous = search_snapshot(since, fn.__name__, digest)
        now = time.monotonic()
        with _CACHE_LOCK:
            hit = _CACHE.get(key)
        if hit is not None and now - hit[0] < CACHE_SECONDS:
            check_cancelled()
            if digest is not None and hit[1].get("status") == "ok":
                hit[1].search_key = (fn.__name__, digest)
                result = incremental_result(hit[1], previous, cached=True)
            else:
                result = hit[1].replay()
            record_snapshot(hit[1], cancelled=check_cancelled)
            return result
        pending: list[Snapshot] = []
        token = _PENDING.set(pending)
        control = current_control() or SearchControl()
        try:
            with active(control):
                result = fn(*args, **kwargs)
                cacheable = not control.cut and not failure_codes(result)
                if digest is not None and cacheable and pending and result.get("status") == "ok":
                    pending[-1].search_key = (fn.__name__, digest)
                    result = incremental_result(pending[-1], previous, cached=False, fresh=result)
                check_cancelled()
                for entry in pending:
                    record_snapshot(entry, cancelled=check_cancelled)
        finally:
            _PENDING.reset(token)
        if cacheable:
            stored = pending[-1] if pending else Snapshot(result)
            with _CACHE_LOCK:
                for stale in [k for k, (at, _) in _CACHE.items() if now - at >= CACHE_SECONDS]:
                    del _CACHE[stale]
                if len(_CACHE) >= 20:
                    del _CACHE[next(iter(_CACHE))]
                _CACHE[key] = (now, stored)
        return result

    return wrapper


def lookup_airports_tool(query: str, *, limit: int = 20) -> list[Mapping[str, str]]:
    return [row.to_dict() for row in lookup_airports(query, limit=limit)]


@_cached
@_prepared_search
def search_flights_tool(
    routes: Sequence[str],
    *,
    trip: str = "one-way",
    max_stops: int = 1,
    adults: int = 1,
    cabin: FlightCabin = "economy",
    top: int = DEFAULT_TOP,
    fetch: str = "auto",
    airlines: Optional[str] = None,
    exclude_airlines: Optional[str] = None,
    alliance: Optional[str] = None,
    exclude_alliance: Optional[str] = None,
    depart_window: Optional[str] = None,
    arrive_before: Optional[str] = None,
    depart_after: Optional[str] = None,
    depart_before: Optional[str] = None,
    arrive_after: Optional[str] = None,
    less_emissions: bool = False,
    hide_separate_tickets: bool = False,
    exclude_basic_economy: bool = False,
    max_duration: Optional[float] = None,
    min_layover: Optional[float] = None,
    max_layover: Optional[float] = None,
    via: Optional[str] = None,
    exclude_via: Optional[str] = None,
    no_overnight: Optional[str] = None,
    require_overnight: Optional[str] = None,
    exclude_airports: Optional[str] = None,
    include_airports: Optional[str] = None,
    baggage_buffer: Optional[int] = None,
    sort: FlightSort = "ranked",
    bags: Optional[int] = None,
    carry_on: Optional[int] = None,
    price_cap: Optional[int] = None,
    children: int = 0,
    infants_in_seat: int = 0,
    infants_on_lap: int = 0,
    currency: Optional[str] = None,
    country: Optional[str] = None,
    nearby: bool = False,
    nearby_days: int = 0,
    proxy: Optional[str] = None,
    deadline_seconds: Optional[float] = None,
    include_price_history: bool = False,
    query_budget: Optional[int] = None,
    adaptive_days: int = 0,
    incremental: bool = False,
    since_result: Optional[str] = None,
) -> Mapping[str, object]:
    plan = parse_flight_plan(
        routes,
        trip=trip,
        max_stops=max_stops,
        adults=adults,
        children=children,
        infants_in_seat=infants_in_seat,
        infants_on_lap=infants_on_lap,
        cabin=cabin,
        bags=bags,
        carry_on=carry_on,
        price_cap=price_cap,
    )
    trips = expand_nearby_trips(as_trips(plan), nearby=nearby)
    _reject_past([leg.departure_date for item in trips for leg in item.legs])
    currency = resolve_trips_currency(currency, trips)
    baggage_buffer = resolve_baggage_buffer(baggage_buffer, currency)
    carriers = dict(
        airlines=parse_airline_codes(airlines),
        exclude_airlines=parse_airline_codes(exclude_airlines),
        alliances=parse_alliances(alliance),
        exclude_alliances=parse_alliances(exclude_alliance),
    )
    search = _shop_filters(
        depart_window=depart_window,
        arrive_before=arrive_before,
        depart_after=depart_after,
        max_duration=max_duration,
        min_layover=min_layover,
        max_layover=max_layover,
        via=via,
        exclude_via=exclude_via,
        no_overnight=no_overnight,
        require_overnight=require_overnight,
        exclude_airports=exclude_airports,
        include_airports=include_airports,
    )
    search["depart_before"] = parse_named_clock(depart_before, role="depart-before")
    search["arrive_after"] = parse_named_clock(arrive_after, role="arrive-after")
    filters, excluded, included = validate_flight_search_args(
        top=top,
        sort=sort,
        fetch=fetch,
        exclude_basic_economy=exclude_basic_economy,
        nearby_days=nearby_days,
        **search,
    )
    prepared = prepare_flight_search(
        trips,
        filters=filters,
        exclude_airports=excluded,
        include_airports=included,
        currency=currency,
        baggage_buffer=baggage_buffer,
        country=country,
        fetch=fetch,  # type: ignore[arg-type]
        less_emissions=less_emissions,
        hide_separate_tickets=hide_separate_tickets,
        **carriers,
    )
    budget_candidates(prepared.trips or trips, query_budget, adaptive_days, fetch, nearby_days)
    warning = (
        metro_fanout_warning(trips, exclude_airports=excluded) if query_budget is None else None
    )

    def execute():
        report = search_flights(
            trips,
            top=top,
            fetch=fetch,
            baggage_buffer=baggage_buffer,
            sort=sort,
            currency=currency,
            country=country,
            proxy=proxy,
            deadline_seconds=deadline_seconds,
            include_price_history=include_price_history,
            query_budget=query_budget,
            adaptive_days=adaptive_days,
            less_emissions=less_emissions,
            hide_separate_tickets=hide_separate_tickets,
            exclude_basic_economy=exclude_basic_economy,
            nearby_days=nearby_days,
            **carriers,
            **search,
        )
        payload = reports_payload(report)
        if warning:
            payload["warnings"] = [warning]
        return _searched(payload, report)

    return execute  # type: ignore[return-value]  # _prepared_search runs it under the lock


@_cached
def search_split_tickets_tool(
    route: str,
    *,
    trip: str = "one-way",
    max_stops: int = 1,
    adults: int = 1,
    children: int = 0,
    infants_in_seat: int = 0,
    infants_on_lap: int = 0,
    cabin: FlightCabin = "economy",
    top: int = DEFAULT_TOP,
    fetch: str = "sweep",
    airlines: Optional[str] = None,
    exclude_airlines: Optional[str] = None,
    alliance: Optional[str] = None,
    exclude_alliance: Optional[str] = None,
    bags: Optional[int] = None,
    carry_on: Optional[int] = None,
    price_cap: Optional[int] = None,
    via: Optional[str] = None,
    max_hubs: Optional[int] = None,
    min_connection_hours: float = DEFAULT_MIN_CONNECTION_HOURS,
    allow_overnight: bool = False,
    leg_max_stops: int = 0,
    currency: Optional[str] = None,
    country: Optional[str] = None,
    proxy: Optional[str] = None,
    depart_window: Optional[str] = None,
    arrive_before: Optional[str] = None,
    depart_after: Optional[str] = None,
    max_duration: Optional[float] = None,
    min_layover: Optional[float] = None,
    max_layover: Optional[float] = None,
    exclude_via: Optional[str] = None,
    no_overnight: Optional[str] = None,
    require_overnight: Optional[str] = None,
    exclude_airports: Optional[str] = None,
    include_airports: Optional[str] = None,
    baggage_buffer: Optional[int] = None,
    deadline_seconds: Optional[float] = None,
) -> Mapping[str, object]:
    plan = parse_flight_plan(
        [route],
        trip=trip,
        max_stops=max_stops,
        adults=adults,
        children=children,
        infants_in_seat=infants_in_seat,
        infants_on_lap=infants_on_lap,
        cabin=cabin,
        bags=bags,
        carry_on=carry_on,
        price_cap=price_cap,
    )
    trips = as_trips(plan)
    _reject_past([leg.departure_date for item in trips for leg in item.legs])
    if len(trips) != 1:
        raise ValueError("split tickets take one one-way route or one round-trip (trip='rt')")
    (split_query,) = _overlay_carrier_filters(
        (trips[0],),
        airlines=parse_airline_codes(airlines),
        exclude_airlines=parse_airline_codes(exclude_airlines),
        alliances=parse_alliances(alliance),
        exclude_alliances=parse_alliances(exclude_alliance),
    )
    via_codes = parse_via_airports(via, role="via")
    validate_split_request(
        split_query,
        via=via_codes,
        max_hubs=max_hubs,
        min_connection_hours=min_connection_hours,
        leg_max_stops=leg_max_stops,
        top=top,
    )
    shop = _shop_filters(
        depart_window=depart_window,
        arrive_before=arrive_before,
        depart_after=depart_after,
        max_duration=max_duration,
        min_layover=min_layover,
        max_layover=max_layover,
        exclude_via=exclude_via,
        no_overnight=no_overnight,
        require_overnight=require_overnight,
        exclude_airports=exclude_airports,
        include_airports=include_airports,
    )
    split_filters = SplitFilters(
        offer=parse_offer_filters(
            **{k: v for k, v in shop.items() if k not in _SPLIT_NOT_OFFER_KEYS}
        ),
        exclude_airports=shop["exclude_airports"] or (),
        include_airports=shop["include_airports"] or (),
    )
    report = _with_search_lock(
        lambda: search_split_tickets(
            split_query,
            filters=split_filters,
            baggage_buffer=baggage_buffer or 0,
            via=via_codes,
            max_hubs=max_hubs,
            min_connection_hours=min_connection_hours,
            allow_overnight=allow_overnight,
            leg_max_stops=leg_max_stops,
            top=top,
            fetch=fetch,
            currency=currency,
            country=country,
            proxy=proxy,
            deadline_seconds=deadline_seconds,
        )
    )
    return _owned(stamp_split(dict(report.to_dict())))


@_cached
def search_dates_tool(
    route: str,
    start: str,
    end: str,
    *,
    max_stops: int = 1,
    adults: int = 1,
    children: int = 0,
    infants_in_seat: int = 0,
    infants_on_lap: int = 0,
    cabin: FlightCabin = "economy",
    trip: str = "one-way",
    nights: Optional[int] = None,
    airlines: Optional[str] = None,
    exclude_airlines: Optional[str] = None,
    alliance: Optional[str] = None,
    exclude_alliance: Optional[str] = None,
    via: Optional[str] = None,
    exclude_via: Optional[str] = None,
    no_overnight: Optional[str] = None,
    require_overnight: Optional[str] = None,
    exclude_airports: Optional[str] = None,
    include_airports: Optional[str] = None,
    bags: Optional[int] = None,
    carry_on: Optional[int] = None,
    price_cap: Optional[int] = None,
    nearby: bool = False,
    depart_window: Optional[str] = None,
    arrive_before: Optional[str] = None,
    depart_after: Optional[str] = None,
    max_duration: Optional[float] = None,
    min_layover: Optional[float] = None,
    max_layover: Optional[float] = None,
    currency: Optional[str] = None,
    country: Optional[str] = None,
    baggage_buffer: Optional[int] = None,
    sort: Optional[FlightSort] = None,
    proxy: Optional[str] = None,
    deadline_seconds: Optional[float] = None,
) -> Mapping[str, object]:
    origin, destination = parse_route_pair(route)
    start_date = date.fromisoformat(start)
    end_date = date.fromisoformat(end)
    validate_date_window(start_date, end_date)
    kind, stay = resolve_date_trip(trip, nights)
    currency, baggage_buffer = resolve_quote_and_buffer(currency, origin, baggage_buffer)
    report = _with_search_lock(
        lambda: search_dates(
            origin,
            destination,
            start_date,
            end_date,
            max_stops=max_stops,
            adults=adults,
            children=children,
            infants_in_seat=infants_in_seat,
            infants_on_lap=infants_on_lap,
            cabin=cabin,
            trip=kind,
            nights=stay,
            airlines=parse_airline_codes(airlines),
            exclude_airlines=parse_airline_codes(exclude_airlines),
            alliances=parse_alliances(alliance),
            exclude_alliances=parse_alliances(exclude_alliance),
            via=parse_via_airports(via),
            exclude_via=parse_via_airports(exclude_via, role="exclude-via"),
            no_overnight=parse_overnight_airports(no_overnight, role="no-overnight"),
            require_overnight=parse_overnight_airports(require_overnight, role="require-overnight"),
            exclude_airports=parse_via_airports(exclude_airports, role="exclude-airports"),
            include_airports=parse_via_airports(include_airports, role="include-airports"),
            bags=bags,
            carry_on=carry_on,
            price_cap=price_cap,
            nearby=nearby,
            depart_window=parse_depart_window(depart_window),
            arrive_before=parse_named_clock(arrive_before, role="arrive-before"),
            depart_after=parse_named_clock(depart_after, role="depart-after"),
            max_duration_hours=max_duration,
            min_layover_hours=min_layover,
            max_layover_hours=max_layover,
            currency=currency,
            country=country,
            baggage_buffer=baggage_buffer,
            sort=sort,
            proxy=proxy,
            deadline_seconds=deadline_seconds,
        )
    )
    return _searched(reports_payload(report), report)


@_cached
def search_flex_tool(
    route: str,
    around: str,
    flex: int,
    *,
    max_stops: int = 1,
    adults: int = 1,
    children: int = 0,
    infants_in_seat: int = 0,
    infants_on_lap: int = 0,
    cabin: FlightCabin = "economy",
    trip: str = "one-way",
    nights: Optional[int] = None,
    top: int = DEFAULT_TOP,
    baggage_buffer: Optional[int] = None,
    sort: FlightSort = "ranked",
    airlines: Optional[str] = None,
    exclude_airlines: Optional[str] = None,
    alliance: Optional[str] = None,
    exclude_alliance: Optional[str] = None,
    via: Optional[str] = None,
    exclude_via: Optional[str] = None,
    no_overnight: Optional[str] = None,
    require_overnight: Optional[str] = None,
    exclude_airports: Optional[str] = None,
    include_airports: Optional[str] = None,
    bags: Optional[int] = None,
    carry_on: Optional[int] = None,
    price_cap: Optional[int] = None,
    nearby: bool = False,
    depart_window: Optional[str] = None,
    arrive_before: Optional[str] = None,
    depart_after: Optional[str] = None,
    max_duration: Optional[float] = None,
    min_layover: Optional[float] = None,
    max_layover: Optional[float] = None,
    currency: Optional[str] = None,
    country: Optional[str] = None,
    proxy: Optional[str] = None,
    deadline_seconds: Optional[float] = None,
) -> Mapping[str, object]:
    origin, destination = parse_route_pair(route)
    around_date = date.fromisoformat(around)
    flex_window(around_date, flex)
    kind, stay = resolve_date_trip(trip, nights)
    currency, baggage_buffer = resolve_quote_and_buffer(currency, origin, baggage_buffer)
    report = _with_search_lock(
        lambda: search_flex(
            origin,
            destination,
            around_date,
            flex,
            max_stops=max_stops,
            adults=adults,
            children=children,
            infants_in_seat=infants_in_seat,
            infants_on_lap=infants_on_lap,
            cabin=cabin,
            trip=kind,
            nights=stay,
            top=top,
            baggage_buffer=baggage_buffer,
            sort=sort,
            airlines=parse_airline_codes(airlines),
            exclude_airlines=parse_airline_codes(exclude_airlines),
            alliances=parse_alliances(alliance),
            exclude_alliances=parse_alliances(exclude_alliance),
            via=parse_via_airports(via),
            exclude_via=parse_via_airports(exclude_via, role="exclude-via"),
            no_overnight=parse_overnight_airports(no_overnight, role="no-overnight"),
            require_overnight=parse_overnight_airports(require_overnight, role="require-overnight"),
            exclude_airports=parse_via_airports(exclude_airports, role="exclude-airports"),
            include_airports=parse_via_airports(include_airports, role="include-airports"),
            bags=bags,
            carry_on=carry_on,
            price_cap=price_cap,
            nearby=nearby,
            depart_window=parse_depart_window(depart_window),
            arrive_before=parse_named_clock(arrive_before, role="arrive-before"),
            depart_after=parse_named_clock(depart_after, role="depart-after"),
            max_duration_hours=max_duration,
            min_layover_hours=min_layover,
            max_layover_hours=max_layover,
            currency=currency,
            country=country,
            proxy=proxy,
            deadline_seconds=deadline_seconds,
        )
    )
    return _searched(reports_payload(report), report)


def search_deals_tool(
    origins: Optional[Sequence[str]] = None,
    start: Optional[str] = None,
    *,
    days: int = 1,
    nights: Optional[int] = None,
    explore: bool = True,
    rss: Optional[Sequence[str]] = None,
    verify: bool = True,
    currency: Optional[str] = None,
    max_stops: Optional[int] = None,
    min_distance_km: Optional[float] = None,
    exclude_regions: Optional[str] = None,
    max_price: Optional[float] = None,
    max_price_per_km: Optional[float] = None,
    min_below_typical_pct: Optional[float] = None,
    min_drop_pct: Optional[float] = None,
    query_budget: int = DEFAULT_QUERY_BUDGET,
    since_last: bool = False,
    seen_days: int = DEFAULT_SEEN_DAYS,
    dry_run: bool = False,
    deadline_seconds: Optional[float] = None,
) -> Mapping[str, object]:
    try:
        return _with_search_lock(
            lambda: search_deals(
                origins,
                start=date.fromisoformat(start) if start else None,
                days=days,
                nights=nights,
                explore=explore,
                rss=rss or (),
                verify=verify,
                currency=currency,
                max_stops=max_stops,
                min_distance_km=min_distance_km,
                exclude_regions=exclude_regions,
                max_price=max_price,
                max_price_per_km=max_price_per_km,
                min_below_typical_pct=min_below_typical_pct,
                min_drop_pct=min_drop_pct,
                query_budget=query_budget,
                since_last=since_last,
                seen_days=seen_days,
                dry_run=dry_run,
                deadline_seconds=deadline_seconds,
            )
        )
    except UnreadableStateError as exc:
        return stamp_local(
            {"new_deals": None, "read_error": exc.reason},
            status="failed",
            completeness="blocked",
            error_code="state_unreadable",
        )


@_cached
def search_explore_tool(
    origin: str,
    start: Optional[str] = None,
    *,
    days: int = 7,
    top: int = DEFAULT_EXPLORE_TOP,
    month: Optional[str] = None,
    adults: int = 1,
    children: int = 0,
    infants_in_seat: int = 0,
    infants_on_lap: int = 0,
    cabin: FlightCabin = "economy",
    max_stops: int = 1,
    airlines: Optional[str] = None,
    exclude_airlines: Optional[str] = None,
    alliance: Optional[str] = None,
    exclude_alliance: Optional[str] = None,
    via: Optional[str] = None,
    exclude_via: Optional[str] = None,
    no_overnight: Optional[str] = None,
    require_overnight: Optional[str] = None,
    exclude_airports: Optional[str] = None,
    include_airports: Optional[str] = None,
    exclude_regions: Optional[str] = None,
    bags: Optional[int] = None,
    carry_on: Optional[int] = None,
    price_cap: Optional[int] = None,
    nearby: bool = False,
    depart_window: Optional[str] = None,
    arrive_before: Optional[str] = None,
    depart_after: Optional[str] = None,
    max_duration: Optional[float] = None,
    min_layover: Optional[float] = None,
    max_layover: Optional[float] = None,
    currency: Optional[str] = None,
    country: Optional[str] = None,
    sort: FlightSort = "price",
    baggage_buffer: Optional[int] = None,
    proxy: Optional[str] = None,
    deadline_seconds: Optional[float] = None,
) -> Mapping[str, object]:
    if month and start:
        raise ValueError("use either month or start, not both")
    if month:
        start_date, days = month_window(month)
    else:
        if not start:
            raise ValueError("start or month is required")
        start_date = date.fromisoformat(start)
    validate_explore_window(start_date, days)
    members = metro_members(origin)
    currency, baggage_buffer = resolve_quote_and_buffer(
        currency, members[0] if members else origin, baggage_buffer
    )
    report = _with_search_lock(
        lambda: search_explore(
            origin,
            start_date,
            days=days,
            top=top,
            adults=adults,
            children=children,
            infants_in_seat=infants_in_seat,
            infants_on_lap=infants_on_lap,
            cabin=cabin,
            max_stops=max_stops,
            airlines=parse_airline_codes(airlines),
            exclude_airlines=parse_airline_codes(exclude_airlines),
            alliances=parse_alliances(alliance),
            exclude_alliances=parse_alliances(exclude_alliance),
            via=parse_via_airports(via),
            exclude_via=parse_via_airports(exclude_via, role="exclude-via"),
            no_overnight=parse_overnight_airports(no_overnight, role="no-overnight"),
            require_overnight=parse_overnight_airports(require_overnight, role="require-overnight"),
            exclude_airports=parse_via_airports(exclude_airports, role="exclude-airports"),
            include_airports=parse_via_airports(include_airports, role="include-airports"),
            exclude_regions=parse_exclude_regions(exclude_regions),
            bags=bags,
            carry_on=carry_on,
            price_cap=price_cap,
            nearby=nearby,
            depart_window=parse_depart_window(depart_window),
            arrive_before=parse_named_clock(arrive_before, role="arrive-before"),
            depart_after=parse_named_clock(depart_after, role="depart-after"),
            max_duration_hours=max_duration,
            min_layover_hours=min_layover,
            max_layover_hours=max_layover,
            currency=currency,
            country=country,
            sort=sort,
            baggage_buffer=baggage_buffer,
            proxy=proxy,
            deadline_seconds=deadline_seconds,
        )
    )
    return _searched(reports_payload(report), report)


MAX_HOTEL_STAYS = 8


def _hotel_queries(
    location: Optional[str],
    check_in: Optional[str],
    check_out: Optional[str],
    stays: Optional[Sequence[Mapping[str, object]]],
    *,
    adults: int,
    rooms: int,
    child_ages: Optional[Sequence[int]] = None,
    min_rating: Optional[float],
    entire_home: bool,
    free_cancellation: bool,
    property_types: Optional[Sequence[str]] = None,
    star_classes: Optional[Sequence[int]] = None,
    amenities: Optional[Sequence[str]] = None,
    min_nightly_price: Optional[float] = None,
    max_nightly_price: Optional[float] = None,
) -> tuple[HotelQuery, ...]:
    if stays is None:
        specs: Sequence[Mapping[str, object]] = (
            {"location": location, "check_in": check_in, "check_out": check_out},
        )
    else:
        if location is not None or check_in is not None or check_out is not None:
            raise ValueError("pass either location/check_in/check_out or stays, not both")
        if not stays:
            raise ValueError("stays must not be empty")
        if len(stays) > MAX_HOTEL_STAYS:
            raise ValueError(f"stays is limited to {MAX_HOTEL_STAYS} per call")
        specs = stays
    queries = []
    for index, spec in enumerate(specs):
        unknown = set(spec) - {"location", "check_in", "check_out", "adults", "rooms", "child_ages"}
        if unknown:
            raise ValueError(f"stay {index + 1}: unknown keys {sorted(unknown)}")
        place, start, end = spec.get("location"), spec.get("check_in"), spec.get("check_out")
        if not (isinstance(place, str) and isinstance(start, str) and isinstance(end, str)):
            raise ValueError(f"stay {index + 1}: location, check_in and check_out are required")
        check_in_date = date.fromisoformat(start)
        _reject_past((check_in_date,), label="check-in")
        party = {}
        for name, default in (("adults", adults), ("rooms", rooms)):
            value = spec.get(name, default)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"stay {index + 1}: {name} must be an integer")
            party[name] = value
        ages = spec.get("child_ages", child_ages)
        if ages is None:
            ages = ()
        if isinstance(ages, (str, bytes)) or not isinstance(ages, Sequence):
            raise ValueError(f"stay {index + 1}: child_ages must be a list of ages from 0 to 17")
        queries.append(
            HotelQuery(
                place,
                check_in_date,
                date.fromisoformat(end),
                adults=party["adults"],
                rooms=party["rooms"],
                child_ages=tuple(ages),
                min_rating=min_rating,
                entire_home=entire_home,
                free_cancellation=free_cancellation,
                property_types=tuple(property_types or ()),
                star_classes=tuple(star_classes or ()),
                amenities=tuple(amenities or ()),
                min_nightly_price=min_nightly_price,
                max_nightly_price=max_nightly_price,
            )
        )
    return tuple(queries)


def _near_point(near: Optional[Mapping[str, float]]) -> Optional[tuple[float, float]]:
    if near is None:
        return None
    if not isinstance(near, Mapping) or set(near) != {"lat", "lng"}:
        raise ValueError("near must be {lat, lng}")
    return (near["lat"], near["lng"])


@_cached
@_prepared_search
def search_hotels_tool(
    location: Optional[str] = None,
    check_in: Optional[str] = None,
    check_out: Optional[str] = None,
    *,
    adults: int = 2,
    rooms: int = 1,
    child_ages: Optional[Sequence[int]] = None,
    top: int = DEFAULT_TOP,
    min_rating: Optional[float] = None,
    entire_home: bool = False,
    free_cancellation: bool = True,
    property_types: Optional[Sequence[str]] = None,
    star_classes: Optional[Sequence[int]] = None,
    amenities: Optional[Sequence[str]] = None,
    min_nightly_price: Optional[float] = None,
    max_nightly_price: Optional[float] = None,
    source: HotelSourceName = "google",
    currency: Optional[str] = None,
    stays: Optional[Sequence[Mapping[str, object]]] = None,
    sort: HotelSort = "price",
    near: Optional[Mapping[str, float]] = None,
    max_distance_km: Optional[float] = None,
    deadline_seconds: Optional[float] = None,
    incremental: bool = False,
    since_result: Optional[str] = None,
) -> Mapping[str, object]:
    if source == "google" and min_rating is not None and min_rating > 5:
        raise ValueError("min_rating must be at most 5 with source google")
    currency = resolve_hotel_currency(source, currency)
    queries = _hotel_queries(
        location,
        check_in,
        check_out,
        stays,
        adults=adults,
        rooms=rooms,
        child_ages=child_ages,
        min_rating=min_rating,
        entire_home=entire_home,
        free_cancellation=free_cancellation,
        property_types=property_types,
        star_classes=star_classes,
        amenities=amenities,
        min_nightly_price=min_nightly_price,
        max_nightly_price=max_nightly_price,
    )
    near_point = validate_near(_near_point(near))
    validate_hotel_sort(sort, near_point)
    max_distance_km = validate_max_distance(max_distance_km, near_point)
    validate_hotel_search_args(queries, top=top, source=source)

    def execute():
        report = search_hotels(
            queries,
            top=top,
            source=source,
            currency=currency,
            near=near_point,
            sort=sort,
            max_distance_km=max_distance_km,
            deadline_seconds=deadline_seconds,
        )
        return _searched(reports_payload(report), report)

    return execute  # type: ignore[return-value]  # _prepared_search runs it under the lock


@_cached
def search_hotel_rooms_tool(
    check_in: str,
    check_out: str,
    hotel_id: Optional[int] = None,
    *,
    hotel_name: Optional[str] = None,
    city: Optional[str] = None,
    adults: int = 2,
    rooms: int = 1,
) -> Mapping[str, object]:
    """city is City or City, qualifier: an ISO country (UK is GB) or an English
    country or region (Paris, FR; Paris, France; Paris, Texas)."""
    check_in_date = date.fromisoformat(check_in)
    check_out_date = date.fromisoformat(check_out)
    _reject_past((check_in_date,), label="check-in")
    report = _with_search_lock(
        lambda: search_hotel_rooms(
            hotel_id,
            check_in_date,
            check_out_date,
            hotel_name=hotel_name,
            city=city,
            adults=adults,
            rooms=rooms,
        )
    )
    return _searched(dict(report.to_dict()))


@_cached
def search_trip_tool(
    routes: Sequence[str],
    location: str,
    *,
    check_in: Optional[str] = None,
    check_out: Optional[str] = None,
    trip: str = "one-way",
    max_stops: int = 1,
    adults: int = 1,
    rooms: int = 1,
    cabin: FlightCabin = "economy",
    top: int = DEFAULT_TOP,
    fetch: str = "auto",
    baggage_buffer: Optional[int] = None,
    sort: FlightSort = "ranked",
    bags: Optional[int] = None,
    carry_on: Optional[int] = None,
    airlines: Optional[str] = None,
    exclude_airlines: Optional[str] = None,
    alliance: Optional[str] = None,
    exclude_alliance: Optional[str] = None,
    via: Optional[str] = None,
    exclude_via: Optional[str] = None,
    no_overnight: Optional[str] = None,
    require_overnight: Optional[str] = None,
    exclude_airports: Optional[str] = None,
    include_airports: Optional[str] = None,
    arrive_before: Optional[str] = None,
    depart_after: Optional[str] = None,
    price_cap: Optional[int] = None,
    children: int = 0,
    infants_in_seat: int = 0,
    infants_on_lap: int = 0,
    currency: Optional[str] = None,
    country: Optional[str] = None,
    min_rating: Optional[float] = None,
    entire_home: bool = False,
    free_cancellation: bool = True,
    property_types: Optional[Sequence[str]] = None,
    star_classes: Optional[Sequence[int]] = None,
    amenities: Optional[Sequence[str]] = None,
    min_nightly_price: Optional[float] = None,
    max_nightly_price: Optional[float] = None,
    source: HotelSourceName = "google",
    nearby: bool = False,
    deadline_seconds: Optional[float] = None,
) -> Mapping[str, object]:
    """Flights then hotel, one lock. trip_total omitted if either side missed."""
    if source == "google" and min_rating is not None and min_rating > 5:
        raise ValueError("min_rating must be at most 5 with source google")
    plan = parse_flight_plan(
        routes,
        trip=trip,
        max_stops=max_stops,
        adults=adults,
        children=children,
        infants_in_seat=infants_in_seat,
        infants_on_lap=infants_on_lap,
        cabin=cabin,
        bags=bags,
        carry_on=carry_on,
        price_cap=price_cap,
    )
    trips = expand_nearby_trips(as_trips(plan), nearby=nearby)
    _reject_past([leg.departure_date for item in trips for leg in item.legs])
    currency = resolve_trips_currency(currency, trips)
    baggage_buffer = resolve_baggage_buffer(baggage_buffer, currency)
    window = stay_window_from_trips(trips)
    if check_in:
        check_in_date = date.fromisoformat(check_in)
    elif window is not None:
        check_in_date = window[0]
    else:
        raise ValueError("hotel stay needs check_in (or a two-date flight route)")
    if check_out:
        check_out_date = date.fromisoformat(check_out)
    elif window is not None:
        check_out_date = window[1]
    else:
        raise ValueError("hotel stay needs check_out (or a two-date flight route)")
    _reject_past((check_in_date,), label="check-in")
    query = HotelQuery(
        location,
        check_in_date,
        check_out_date,
        adults=adults,
        rooms=rooms,
        min_rating=min_rating,
        entire_home=entire_home,
        free_cancellation=free_cancellation,
        property_types=tuple(property_types or ()),
        star_classes=tuple(star_classes or ()),
        amenities=tuple(amenities or ()),
        min_nightly_price=min_nightly_price,
        max_nightly_price=max_nightly_price,
    )
    report = _with_search_lock(
        lambda: search_trip(
            trips,
            query,
            top=top,
            baggage_buffer=baggage_buffer,
            sort=sort,
            fetch=fetch,
            airlines=parse_airline_codes(airlines),
            exclude_airlines=parse_airline_codes(exclude_airlines),
            alliances=parse_alliances(alliance),
            exclude_alliances=parse_alliances(exclude_alliance),
            via=parse_via_airports(via),
            exclude_via=parse_via_airports(exclude_via, role="exclude-via"),
            no_overnight=parse_overnight_airports(no_overnight, role="no-overnight"),
            require_overnight=parse_overnight_airports(require_overnight, role="require-overnight"),
            exclude_airports=parse_via_airports(exclude_airports, role="exclude-airports"),
            include_airports=parse_via_airports(include_airports, role="include-airports"),
            arrive_before=parse_named_clock(arrive_before, role="arrive-before"),
            depart_after=parse_named_clock(depart_after, role="depart-after"),
            bags=bags,
            carry_on=carry_on,
            price_cap=price_cap,
            currency=currency,
            country=country,
            hotel_source=source,
            deadline_seconds=deadline_seconds,
        )
    )
    payload = reports_payload(report)
    warning = metro_fanout_warning(
        trips,
        exclude_airports=parse_via_airports(exclude_airports, role="exclude-airports"),
    )
    if warning:
        payload["warnings"] = [warning]
    return _searched(payload, report)


@_cached
def search_hidden_city_tool(
    route: str,
    departure: str,
    *,
    return_date: Optional[str] = None,
    adults: int = 1,
    top: int = DEFAULT_TOP,
    currency: Optional[str] = None,
) -> Mapping[str, object]:
    """Skiplagged MCP search. Opt-in. Does not mix Google Flights results.

    Named currency is a keep. Skiplagged cards are USD; omit or pass USD.
    """
    origin, destination = parse_route_pair(route)
    departure_date = date.fromisoformat(departure)
    back = date.fromisoformat(return_date) if return_date else None
    _reject_past((departure_date,))
    report = _with_search_lock(
        lambda: search_hidden_city(
            origin,
            destination,
            departure_date,
            return_date=back,
            adults=adults,
            top=top,
            currency=currency,
        )
    )
    return _searched(reports_payload(report), report)


def compare_awards_tool(
    offer: Mapping[str, object],
    *,
    cash_price: Optional[float] = None,
    currency: Optional[str] = None,
    balances: Optional[Sequence[Mapping[str, object]]] = None,
) -> Mapping[str, object]:
    """Local award vs cash math. Does not search live award inventory."""
    award = award_offer_from_mapping(offer)
    parsed_balances = parse_balances(balances or ())
    report = compare_award(
        award,
        cash_price=cash_price,
        currency=currency,
        balances=parsed_balances,
    )
    return stamp_local(dict(report.to_dict()))


def lookup_transfers_tool(
    program: str,
    points: int,
    *,
    balances: Optional[Sequence[Mapping[str, object]]] = None,
) -> Mapping[str, object]:
    parsed = parse_balances(balances or ())
    paths = transfer_paths(program, points, parsed)
    return stamp_local(
        {
            "program": program.strip().casefold(),
            "points": points,
            "transfer_paths": [path.to_dict() for path in paths],
        }
    )


def plan_stay_blocks_tool(roster: Mapping[str, Sequence[str]]) -> Mapping[str, object]:
    """Local: consecutive nights with the same people, as check-in/check-out blocks."""
    return stamp_local(dict(plan_stay_blocks(roster).to_dict()))


def split_stay_costs_tool(
    stays: Sequence[Mapping[str, object]],
    roster: Mapping[str, Sequence[str]],
    currency: str,
    *,
    fee_per_person_night: Optional[float] = None,
) -> Mapping[str, object]:
    """Local: split each stay's total among the people who sleep there, by nights."""
    report = split_stay_costs(
        stays, roster, currency=currency, fee_per_person_night=fee_per_person_night
    )
    payload = stamp_local(dict(report.to_dict()), partial=bool(report.unallocated_nights))
    inputs = [stay.total for stay in report.stays]
    if report.fee_per_person_night is not None:
        inputs.append(report.fee_per_person_night)
    return (
        record(payload, cancelled=check_cancelled)
        if owns_amounts(inputs, report.currency)
        else payload
    )


def combine_flights_tool(
    legs: Sequence[Mapping[str, object]],
    *,
    min_connection_minutes: int = 180,
    max_connection_minutes: Optional[int] = None,
    top: int = 5,
) -> Mapping[str, object]:
    payload, partial = combine(legs, min_connection_minutes, max_connection_minutes, top)
    stamp_local(payload, partial=partial)
    if payload["itineraries"]:
        record(payload, cancelled=check_cancelled)
    return payload


def validate_itinerary_tool(
    legs: Sequence[Mapping[str, object]],
    constraints: Mapping[str, object],
    *,
    currency: Optional[str] = None,
) -> Mapping[str, object]:
    selected: list[Mapping[str, object]] = []
    for index, leg in enumerate(legs):
        if "evidence_id" in leg:
            offer = referenced_flight(leg, field=f"legs[{index}]")
            selected.append({"status": "ok", "query": offer["evidence"]["query"], "offer": offer})
        else:
            selected.append(leg)
    payload = dict(validate_itinerary(selected, constraints, currency=currency).to_dict())
    # Echo the supplied selectors, not a second copy of every resolved flight.
    payload["legs"] = [dict(leg) for leg in legs]
    return stamp_local(payload, partial=payload.get("feasible") is None)


def _without_previous(rows: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    return [{key: value for key, value in row.items() if key != "previous"} for row in rows]


def recheck_offer_tool(
    offer: Mapping[str, object],
    *,
    query: Optional[Mapping[str, object]] = None,
    currency: Optional[str] = None,
    country: Optional[str] = None,
    fetch: Optional[str] = None,
    proxy: Optional[str] = None,
    allow_loose_match: bool = False,
    allow_substitute: bool = False,
) -> Mapping[str, object]:
    """One fresh search, never the replay cache, under the one-search process lock."""
    if "evidence_id" in offer:
        if query is not None:
            raise ValueError("omit query when using an evidence_id reference")
        offer = referenced_flight(offer, field="offer")
    result = _with_search_lock(
        lambda: recheck_offer(
            offer,
            query=query,
            currency=currency,
            country=country,
            fetch=fetch,
            proxy=proxy,
            allow_loose_match=allow_loose_match,
            allow_substitute=allow_substitute,
            ledger_offer=find_offer,
        )
    )
    stamp_recheck(result)
    owned = dict(result)
    if result["previous"]["source"] != "search_evidence":
        del owned["previous"]
        if "differences" in owned:
            owned["differences"] = _without_previous(owned["differences"])
        if "closest_candidate" in owned:
            closest = dict(owned["closest_candidate"])
            closest["differences"] = _without_previous(closest["differences"])
            owned["closest_candidate"] = closest
    if result["check_completed"]:
        record(owned, cancelled=check_cancelled)
    return result


def verify_answer_tool(answer: str) -> Mapping[str, object]:
    payload = dict(verify_answer_evidence(answer))
    if payload["ok"]:
        return stamp_local(payload)
    nothing = not payload["searches"]
    return stamp_local(
        payload,
        status="failed",
        completeness="blocked" if nothing else "complete",
        error_code="no_search_recorded" if nothing else "unowned_claims",
    )


def get_hotel_details_tool(selection_id: str, *, room_rates: bool = False) -> Mapping[str, object]:
    if not isinstance(room_rates, bool):
        raise ValueError("room_rates must be a boolean")
    report, query_index, offer_index = selected_reference(selection_id, "hotel")

    def action():
        return get_hotel_details(report, query_index, offer_index, room_rates=room_rates)

    # room_rates false stays off the search lock; the server runs it on the lookup worker.
    detail = _with_search_lock(action) if room_rates else action()
    detail["original_quote"]["offer"]["selection_id"] = selection_id
    quotes = detail.get("room_quotes")
    if room_rates and quotes and quotes.get("rates") and not failure_codes(quotes):
        record(quotes, cancelled=check_cancelled)
    return detail
