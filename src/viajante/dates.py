"""Cheapest-per-day calendar: one owned public-page shop per day in the window."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import replace
from datetime import date, datetime, timezone
from typing import Any, Callable, Optional, Protocol, Sequence, Tuple, TypeVar, cast

from viajante.airports import metro_members
from viajante.control import SearchDeadline, checkpoint, controlled
from viajante.envelope import dates_gap_note
from viajante.flight_evidence import _offer_search_url, _stamp_offer_evidence
from viajante.flight_filters import OfferFilters, owned_clock, parse_code_list, parse_offer_filters
from viajante.flight_offers import (
    FlightSort,
    _cheapest_by_fare,
    _cheapest_by_ranked,
    _rank_offers,
    compare_nonstop_vs_one_stop,
    offers_from_cards,
    validate_sort,
)
from viajante.flight_routes import (
    drop_excluded_airport_trips,
    expand_nearby_trips,
    keep_included_dest_trips,
    normalize_trip_kind,
)
from viajante.google_flights import GoogleFlightsBlocked, RawFlightCard, google_flights_url
from viajante.google_flights_public import PublicGoogleFlightsHttpSource as GoogleFlightsHttpSource
from viajante.google_flights_public import classify_failure
from viajante.models import (
    DateCalendarReport,
    DateCalendarSummary,
    DatePriceRow,
    DateTripKind,
    FlexFetchBackend,
    FlexSearchReport,
    FlightCabin,
    FlightOffer,
    FlightQuery,
    NearbyDatePrice,
    NearbyDates,
    QuerySuccess,
    RoundTrip,
    SearchError,
    SearchErrorCode,
    StopsCompare,
    Trip,
    format_money,
    normalize_country,
)
from viajante.models_common import DEFAULT_TOP, empty_reason_for_rows
from viajante.parsers import clock_minutes as _clock_minutes
from viajante.parsers import parse_stops_count
from viajante.quote import resolve_baggage_buffer, resolve_quote_currency
from viajante.ratelimit import NOT_SENT
from viajante.typical import typical_from_daily_prices, vs_typical, with_typical

MAX_DATE_WINDOW_DAYS = 31
MAX_FLEX_DAYS = 15

_T = TypeVar("_T")

EMPTY_DAY_MARK = "·"
FAILED_DAY_MARK = "!"
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
_SPARK_BLOCKS = "▁▂▃▄▅▆▇█"
_CELL_WIDTH = 5


def _english_day_label(day: date) -> str:
    return f"{day.day} {_MONTHS[day.month - 1]}"


def _week_span_label(start: date, end: date) -> str:
    if start == end:
        return _english_day_label(start)
    if start.month == end.month and start.year == end.year:
        return f"{start.day}-{end.day} {_MONTHS[start.month - 1]}"
    return f"{_english_day_label(start)}-{_english_day_label(end)}"


def _owned_price_text(price: float) -> str:
    """The stored fare, including cents. Whole amounts stay whole."""
    return f"{price:.3f}".rstrip("0").rstrip(".")


def format_week_calendar(days: Sequence[DatePriceRow]) -> tuple[str, ...]:
    """English week lines of owned daily prices. Empty days are ·. Failed days are !."""
    if not days:
        return ()
    by_day = {row.departure_date: row for row in days}
    width = _CELL_WIDTH
    for row in by_day.values():
        price = row.price
        if price is not None and price > 0:
            width = max(width, len(_owned_price_text(price)))
    start = min(by_day)
    end = max(by_day)
    first_monday = date.fromordinal(start.toordinal() - start.weekday())
    header = "  " + " ".join(f"{name:>{width}}" for name in _WEEKDAYS)
    lines = [header]
    cursor = first_monday
    while cursor <= end:
        cells: list[str] = []
        in_window = False
        for offset in range(7):
            day = date.fromordinal(cursor.toordinal() + offset)
            if day < start or day > end:
                cells.append(" " * width)
                continue
            in_window = True
            cell = by_day.get(day)
            price = None if cell is None else cell.price
            if cell is not None and cell.status == "error":
                cells.append(f"{FAILED_DAY_MARK:>{width}}")
            elif price is None or price <= 0:
                cells.append(f"{EMPTY_DAY_MARK:>{width}}")
            else:
                cells.append(f"{_owned_price_text(price):>{width}}")
        if in_window:
            week_end = date.fromordinal(cursor.toordinal() + 6)
            label = _week_span_label(max(cursor, start), min(week_end, end))
            lines.append("  " + " ".join(cells) + f"  {label}")
        cursor = date.fromordinal(cursor.toordinal() + 7)
    return tuple(lines)


def format_sparkline(days: Sequence[DatePriceRow]) -> str:
    """One glyph per owned row. Empty days are ·; never a guessed height."""
    owned = [row.price for row in days if row.price is not None and row.price > 0]
    if not owned:
        return ""
    lo = min(owned)
    hi = max(owned)
    span = hi - lo
    n_levels = len(_SPARK_BLOCKS)
    chars: list[str] = []
    for row in sorted(days, key=lambda item: item.departure_date):
        price = row.price
        if row.status == "error":
            chars.append(FAILED_DAY_MARK)
            continue
        if price is None or price <= 0:
            chars.append(EMPTY_DAY_MARK)
            continue
        if span == 0:
            chars.append(_SPARK_BLOCKS[0])
            continue
        index = int(round((price - lo) / span * (n_levels - 1)))
        chars.append(_SPARK_BLOCKS[max(0, min(n_levels - 1, index))])
    return "".join(chars)


def _rank_date_rows(
    days: Sequence[DatePriceRow],
    sort: Optional[FlightSort],
) -> tuple[DatePriceRow, ...]:
    """Re-order day rows by an owned field. Missing key stays last; never invent."""
    if sort is None:
        return tuple(days)
    validate_sort(sort)

    def sort_key(row: DatePriceRow) -> tuple:
        if sort == "duration":
            missing = row.duration_hours is None
            hours = row.duration_hours if row.duration_hours is not None else 0.0
            return (missing, hours, row.departure_date)
        if sort == "departure":
            minutes = _clock_minutes(row.departure)
            missing = minutes is None
            return (missing, minutes or 0, row.departure_date)
        if sort == "arrival":
            minutes = _clock_minutes(row.arrival)
            missing = minutes is None
            return (missing, minutes or 0, row.departure_date)
        fare = row.price if row.price is not None else 0.0
        if sort == "ranked":
            buffer = row.baggage_buffer or 0
            return (row.price is None, fare + buffer, row.departure_date)
        return (row.price is None, fare, row.departure_date)

    return tuple(sorted(days, key=sort_key))


def calendar_gap_line(days: Sequence[DatePriceRow]) -> Optional[str]:
    """The sentence for a calendar that failed to load some days, else None."""
    failed = [row for row in days if row.status == "error"]
    if not failed:
        return None
    paused = any(
        row.error is not None and (row.error.rate_limited or row.error.code.value == "blocked")
        for row in failed
    )
    now = time.time()
    wait: Optional[int] = None
    for row in failed:
        until = None if row.error is None else row.error.retry_until
        if until is not None and until > now:
            seconds = max(1, math.ceil(until - now))
            wait = seconds if wait is None else max(wait, seconds)
    priced = any(row.price is not None and row.price > 0 for row in days)
    return dates_gap_note(
        failed=len(failed),
        total=len(days),
        paused=paused,
        priced=priced,
        wait_seconds=wait,
    )


def format_summary_line(summary: DateCalendarSummary, currency: str) -> str:
    return (
        f"  min {format_money(summary.min_price, currency)}  "
        f"median {format_money(summary.median_price, currency)}  "
        f"max {format_money(summary.max_price, currency)}  "
        f"cheapest {summary.cheapest_date.isoformat()}  "
        f"({summary.n_priced} priced)"
    )


class DaySource(Protocol):
    def fetch(self, trip: Trip) -> Sequence[RawFlightCard]: ...

    def close(self) -> None: ...


def parse_route_pair(spec: str) -> tuple[str, str]:
    try:
        origin, destination = spec.split("-", 1)
    except ValueError as exc:
        raise ValueError(f"invalid route: {spec!r}. Expected ORIGIN-DEST") from exc
    origin, destination = origin.strip(), destination.strip()
    if not origin or not destination or "-" in destination:
        raise ValueError(f"invalid route: {spec!r}. Expected ORIGIN-DEST")
    return origin, destination


def date_window_days(start: date, end: date) -> int:
    return (end - start).days + 1


def shift_day(day: date, nights: int) -> date:
    return date.fromordinal(day.toordinal() + nights)


def validate_date_window(start: date, end: date, *, today: Optional[date] = None) -> None:
    if end < start:
        raise ValueError(
            f"end date {end.isoformat()} must be on or after the start date {start.isoformat()}"
        )
    span = date_window_days(start, end)
    if span > MAX_DATE_WINDOW_DAYS:
        raise ValueError(f"date window is at most {MAX_DATE_WINDOW_DAYS} days (got {span})")
    check = today or date.today()
    if start < check:
        raise ValueError(f"start date is in the past: {start.isoformat()}")


def resolve_date_trip(
    trip: str = "one-way",
    nights: Optional[int] = None,
) -> tuple[DateTripKind, Optional[int]]:
    """Normalize dates trip kind. --nights implies rt; rt without nights is invalid."""
    kind = normalize_trip_kind(trip)
    if kind == "multi":
        raise ValueError("date search does not support multi-city")
    if nights is not None:
        if nights < 1:
            raise ValueError(f"nights must be at least 1, got {nights}")
        if kind == "one-way":
            kind = "rt"
    if kind == "rt" and nights is None:
        raise ValueError("round-trip date search needs nights")
    return kind, nights


def _occupancy_from_trip(trip: FlightQuery | RoundTrip) -> dict[str, int]:
    return {
        "adults": trip.adults,
        "children": trip.children,
        "infants_in_seat": trip.infants_in_seat,
        "infants_on_lap": trip.infants_on_lap,
    }


def _day_trip(
    seed: FlightQuery | RoundTrip,
    day: date,
    nights: Optional[int],
) -> FlightQuery | RoundTrip:
    trip = calendar_trip(
        seed.origin,
        seed.destination,
        day,
        max_stops=seed.legs[0].max_stops,
        cabin=seed.cabin,
        nights=nights,
        bags=seed.bags,
        carry_on=seed.carry_on,
        price_cap=seed.price_cap,
        airlines=seed.airlines,
        exclude_airlines=seed.exclude_airlines,
        alliances=seed.alliances,
        exclude_alliances=seed.exclude_alliances,
        **_occupancy_from_trip(seed),
    )
    provider = getattr(seed, "provider", None)
    if provider is not None and isinstance(trip, FlightQuery):
        return replace(trip, provider=provider)
    return trip


def _stamp_date_row_url(
    row: DatePriceRow,
    seed: FlightQuery | RoundTrip,
    nights: Optional[int],
    *,
    currency: str,
    country: Optional[str],
) -> DatePriceRow:
    url = google_flights_url(
        _day_trip(seed, row.departure_date, nights),
        currency=currency,
        country=country,
    )
    if not url:
        return row
    return replace(row, google_flights_url=url)


def _stamp_offer_urls(
    trip: Trip,
    offers: Tuple[FlightOffer, ...],
    *,
    currency: str,
    country: Optional[str],
    retrieved_at: datetime,
) -> Tuple[FlightOffer, ...]:
    query_url = google_flights_url(trip, currency=currency, country=country)
    stamped = tuple(
        replace(offer, google_flights_url=_offer_search_url(trip, offer, query_url))
        for offer in offers
    )
    result = _stamp_offer_evidence(
        QuerySuccess(
            query=trip,
            raw_count=len(stamped),
            eligible_count=len(stamped),
            offers=stamped,
            google_flights_url=query_url,
        ),
        retrieved_at=retrieved_at,
        fetch_backend="sweep",
        currency=currency,
    )
    # The stamp keeps the QuerySuccess it was given.
    return cast(QuerySuccess, result).offers


def refuse_calendar_metro(origin: str, destination: str) -> None:
    """A calendar shops one airport pair. A city code names the members and stops."""
    hits = []
    for code in (origin, destination):
        members = metro_members(code)
        if members:
            hits.append(f"{code.strip().upper()} is a city code covering {', '.join(members)}")
    if hits:
        raise ValueError(
            f"{'. '.join(hits)}. Name one airport for a calendar, or use search_flights."
        )


def calendar_trip(
    origin: str,
    destination: str,
    start: date,
    *,
    adults: int = 1,
    children: int = 0,
    infants_in_seat: int = 0,
    infants_on_lap: int = 0,
    cabin: FlightCabin = "economy",
    max_stops: int = 1,
    nights: Optional[int] = None,
    bags: Optional[int] = None,
    carry_on: Optional[int] = None,
    price_cap: Optional[int] = None,
    airlines: Optional[Sequence[str]] = None,
    exclude_airlines: Optional[Sequence[str]] = None,
    alliances: Optional[Sequence[str]] = None,
    exclude_alliances: Optional[Sequence[str]] = None,
) -> FlightQuery | RoundTrip:
    refuse_calendar_metro(origin, destination)
    airline_codes = tuple(airlines) if airlines is not None else None
    exclude_codes = tuple(exclude_airlines) if exclude_airlines is not None else None
    alliance_names = tuple(alliances) if alliances is not None else None
    exclude_alliance_names = tuple(exclude_alliances) if exclude_alliances is not None else None
    occupancy: dict[str, Any] = {
        "adults": adults,
        "children": children,
        "infants_in_seat": infants_in_seat,
        "infants_on_lap": infants_on_lap,
    }
    if nights is None:
        return FlightQuery(
            origin=origin,
            destination=destination,
            departure_date=start,
            max_stops=max_stops,
            cabin=cabin,
            bags=bags,
            carry_on=carry_on,
            price_cap=price_cap,
            airlines=airline_codes,
            exclude_airlines=exclude_codes,
            alliances=alliance_names,
            exclude_alliances=exclude_alliance_names,
            **occupancy,
        )
    return RoundTrip(
        origin=origin,
        destination=destination,
        departure_date=start,
        return_date=shift_day(start, nights),
        max_stops=max_stops,
        cabin=cabin,
        bags=bags,
        carry_on=carry_on,
        price_cap=price_cap,
        airlines=airline_codes,
        exclude_airlines=exclude_codes,
        alliances=alliance_names,
        exclude_alliances=exclude_alliance_names,
        **occupancy,
    )


def _seed_trips(
    seed: FlightQuery | RoundTrip,
    nearby: bool,
    include_airports: Optional[Sequence[str]],
    exclude_airports: Optional[Sequence[str]],
) -> tuple[FlightQuery | RoundTrip, ...]:
    exclude = parse_code_list(exclude_airports, role="exclude-airports")
    include = parse_code_list(include_airports, role="include-airports")
    trips = keep_included_dest_trips(expand_nearby_trips((seed,), nearby=nearby), include)
    # A one-way or round-trip seed expands only into trips of its own kind.
    return cast("tuple[FlightQuery | RoundTrip, ...]", drop_excluded_airport_trips(trips, exclude))


def _empty_dates_report(
    origin: str,
    destination: str,
    start: date,
    end: date,
    *,
    kind: DateTripKind,
    stay: Optional[int],
    currency: str,
) -> DateCalendarReport:
    return DateCalendarReport(
        searched_at=datetime.now(timezone.utc),
        origin=origin,
        destination=destination,
        start_date=start,
        end_date=end,
        days=(),
        trip=kind,
        nights=stay,
        fetch_backend="calendar",
        fetch_ms=0,
        currency=currency,
    )


def _empty_flex_report(
    origin: str,
    destination: str,
    around: date,
    flex_days: int,
    start: date,
    end: date,
    *,
    kind: DateTripKind,
    stay: Optional[int],
    currency: str,
) -> FlexSearchReport:
    return FlexSearchReport(
        searched_at=datetime.now(timezone.utc),
        origin=origin,
        destination=destination,
        around=around,
        flex_days=flex_days,
        start_date=start,
        end_date=end,
        days=(),
        trip=kind,
        nights=stay,
        fetch_backend="calendar",
        fetch_ms=0,
        currency=currency,
    )


def one_or_many(reports: list[_T]) -> _T | tuple[_T, ...]:
    if len(reports) == 1:
        return reports[0]
    return tuple(reports)


def _stay_label(kind: DateTripKind, stay: Optional[int]) -> str:
    if kind != "rt" or stay is None:
        return ""
    return f", rt {stay} {'night' if stay == 1 else 'nights'}"


def _nearby_suffix(seed: FlightQuery | RoundTrip) -> str:
    return f" ({seed.nearby_label})" if seed.nearby_label else ""


def _date_calendar_for_seed(
    client: DaySource,
    seed: FlightQuery | RoundTrip,
    start: date,
    end: date,
    *,
    kind: DateTripKind,
    stay: Optional[int],
    filters: OfferFilters,
    currency: str,
    country: Optional[str],
    baggage_buffer: int,
    sort: Optional[FlightSort],
    report_progress: Callable[[str], None],
) -> DateCalendarReport:
    report_progress(
        f"dates: {seed.origin} -> {seed.destination} "
        f"{start.isoformat()} .. {end.isoformat()} "
        f"(max {MAX_DATE_WINDOW_DAYS} days{_stay_label(kind, stay)}){_nearby_suffix(seed)}"
    )
    started = time.perf_counter()
    try:
        checkpoint()
        days = _sweep_per_day(
            client,
            seed,
            start,
            end,
            stay,
            report_progress,
            filters,
            baggage_buffer,
            by_fare=sort in ("fare", "price"),
        )
    except Exception as exc:
        error = classify_failure(exc)
        days = _error_rows(start, end, error, nights=stay)
    days = tuple(
        _stamp_date_row_url(row, seed, stay, currency=currency, country=country) for row in days
    )
    days = _rank_date_rows(days, sort)
    fetch_ms = max(0, int((time.perf_counter() - started) * 1000))
    return DateCalendarReport(
        searched_at=datetime.now(timezone.utc),
        origin=seed.origin,
        destination=seed.destination,
        start_date=start,
        end_date=end,
        days=days,
        trip=kind,
        nights=stay,
        fetch_backend="calendar",
        fetch_ms=fetch_ms,
        google_flights_url=google_flights_url(seed, currency=currency, country=country),
        nearby_label=seed.nearby_label,
        currency=currency,
    )


@controlled
def search_dates(
    origin: str,
    destination: str,
    start: date,
    end: date,
    *,
    adults: int = 1,
    children: int = 0,
    infants_in_seat: int = 0,
    infants_on_lap: int = 0,
    cabin: FlightCabin = "economy",
    max_stops: int = 1,
    trip: str = "one-way",
    nights: Optional[int] = None,
    bags: Optional[int] = None,
    carry_on: Optional[int] = None,
    price_cap: Optional[int] = None,
    airlines: Optional[Sequence[str]] = None,
    exclude_airlines: Optional[Sequence[str]] = None,
    alliances: Optional[Sequence[str]] = None,
    exclude_alliances: Optional[Sequence[str]] = None,
    via: Optional[Sequence[str]] = None,
    exclude_via: Optional[Sequence[str]] = None,
    no_overnight: Optional[Sequence[str]] = None,
    require_overnight: Optional[Sequence[str]] = None,
    exclude_airports: Optional[Sequence[str]] = None,
    include_airports: Optional[Sequence[str]] = None,
    depart_window: Optional[Tuple[int, int]] = None,
    arrive_before: Optional[int] = None,
    depart_after: Optional[int] = None,
    max_layover_hours: Optional[float] = None,
    min_layover_hours: Optional[float] = None,
    max_duration_hours: Optional[float] = None,
    nearby: bool = False,
    currency: Optional[str] = None,
    country: Optional[str] = None,
    proxy: Optional[str] = None,
    baggage_buffer: Optional[int] = None,
    sort: Optional[FlightSort] = None,
    progress: Optional[Callable[[str], None]] = None,
    source: Optional[DaySource] = None,
    cancel: Optional[threading.Event] = None,
    deadline_seconds: Optional[float] = None,
) -> DateCalendarReport | tuple[DateCalendarReport, ...]:
    validate_date_window(start, end)
    currency = resolve_quote_currency(currency, origin)
    baggage_buffer = resolve_baggage_buffer(baggage_buffer, currency)
    country = normalize_country(country)
    if sort is not None:
        validate_sort(sort)
    filters = parse_offer_filters(
        max_layover_hours=max_layover_hours,
        min_layover_hours=min_layover_hours,
        max_duration_hours=max_duration_hours,
        depart_window=depart_window,
        arrive_before=arrive_before,
        depart_after=depart_after,
        via=via,
        exclude_via=exclude_via,
        no_overnight=no_overnight,
        require_overnight=require_overnight,
    )
    kind, stay = resolve_date_trip(trip, nights)
    seed = calendar_trip(
        origin,
        destination,
        start,
        max_stops=max_stops,
        adults=adults,
        children=children,
        infants_in_seat=infants_in_seat,
        infants_on_lap=infants_on_lap,
        cabin=cabin,
        nights=stay,
        bags=bags,
        carry_on=carry_on,
        price_cap=price_cap,
        airlines=airlines,
        exclude_airlines=exclude_airlines,
        alliances=alliances,
        exclude_alliances=exclude_alliances,
    )
    trips = _seed_trips(seed, nearby, include_airports, exclude_airports)
    if not trips:
        return _empty_dates_report(
            origin,
            destination,
            start,
            end,
            kind=kind,
            stay=stay,
            currency=currency,
        )
    report_progress = progress or (lambda _: None)
    client = source or GoogleFlightsHttpSource(currency=currency, country=country, proxy=proxy)
    reports: list[DateCalendarReport] = []
    try:
        for item in trips:
            reports.append(
                _date_calendar_for_seed(
                    client,
                    item,
                    start,
                    end,
                    kind=kind,
                    stay=stay,
                    filters=filters,
                    currency=currency,
                    country=country,
                    baggage_buffer=baggage_buffer,
                    sort=sort,
                    report_progress=report_progress,
                )
            )
    finally:
        client.close()
    return one_or_many(reports)


def validate_nearby_days(days: int) -> int:
    """0 disables the grid. The cap matches flex so the window stays within 31 days."""
    if isinstance(days, bool) or not isinstance(days, int):
        raise ValueError(f"nearby_days must be an integer, got {days!r}")
    if days < 0:
        raise ValueError(f"nearby_days must be 0 or greater (0 disables the date grid), got {days}")
    if days > MAX_FLEX_DAYS:
        raise ValueError(
            f"nearby_days is at most {MAX_FLEX_DAYS} (window cap {MAX_DATE_WINDOW_DAYS})"
        )
    return days


def flex_window(
    around: date,
    flex_days: int,
    *,
    today: Optional[date] = None,
) -> tuple[date, date]:
    """Inclusive [around-flex, around+flex], clamped to today. Cap is 31 days."""
    if flex_days < 1:
        raise ValueError(f"flex must be at least 1 day, got {flex_days}")
    if flex_days > MAX_FLEX_DAYS:
        raise ValueError(
            f"flex is at most {MAX_FLEX_DAYS} days (window cap {MAX_DATE_WINDOW_DAYS})"
        )
    check = today or date.today()
    if around < check:
        raise ValueError(f"around date is in the past: {around.isoformat()}")
    start = date.fromordinal(around.toordinal() - flex_days)
    end = date.fromordinal(around.toordinal() + flex_days)
    if start < check:
        start = check
    validate_date_window(start, end, today=check)
    return start, end


def cheapest_priced_day(
    rows: Sequence[DatePriceRow],
    around: date,
) -> Optional[DatePriceRow]:
    """Cheapest owned calendar day by fare plus buffer. Ties: closer to around, then earlier."""
    priced = [row for row in rows if row.status == "ok" and row.price is not None and row.price > 0]
    if not priced:
        return None

    def sort_key(row: DatePriceRow) -> tuple[float, int, date]:
        cost = (row.price or 0.0) + (row.baggage_buffer or 0)
        delta = abs((row.departure_date - around).days)
        return (cost, delta, row.departure_date)

    return min(priced, key=sort_key)


def _flex_report_for_seed(
    client: DaySource,
    seed: FlightQuery | RoundTrip,
    around: date,
    flex_days: int,
    start: date,
    end: date,
    *,
    kind: DateTripKind,
    stay: Optional[int],
    filters: OfferFilters,
    top: int,
    baggage_buffer: int,
    sort: FlightSort,
    currency: str,
    country: Optional[str],
    report_progress: Callable[[str], None],
) -> FlexSearchReport:
    report_progress(
        f"flex: {seed.origin} -> {seed.destination} around {around.isoformat()} "
        f"±{flex_days} {start.isoformat()} .. {end.isoformat()}"
        f"{_stay_label(kind, stay)}{_nearby_suffix(seed)}"
    )
    started = time.perf_counter()
    # fetch_backend values are JSON and stay as they are. "calendar_then_sweep" means the chosen
    # day's offers were ranked from cards the window's day GETs already fetched.
    backend: FlexFetchBackend = "calendar"
    days: tuple[DatePriceRow, ...] = ()
    offers: tuple[FlightOffer, ...] = ()
    compare: Optional[StopsCompare] = None
    chosen: Optional[date] = None
    returning: Optional[date] = None
    error: Optional[SearchError] = None
    typical: Optional[float] = None
    day_fare: Optional[float] = None
    shop: FlightQuery | RoundTrip | None = None
    cards_by_day: dict[date, tuple[RawFlightCard, ...]] = {}
    try:
        checkpoint()
        days = _sweep_per_day(
            client,
            seed,
            start,
            end,
            stay,
            report_progress,
            filters,
            baggage_buffer,
            cards_by_day=cards_by_day,
        )
    except Exception as exc:
        error = classify_failure(exc)
        days = _error_rows(start, end, error, nights=stay)
    else:
        row_errors = [row.error for row in days if row.error is not None]
        if row_errors:
            error = next(
                (err for err in row_errors if err.code == SearchErrorCode.BLOCKED),
                row_errors[0],
            )
        typical = typical_from_daily_prices([row.day_fare for row in days])
        winner = cheapest_priced_day(days, around)
        if winner is None:
            report_progress("no priced day in flex window; no fare")
        elif error is not None and error.code == SearchErrorCode.BLOCKED:
            report_progress("provider blocked the date window; no further shop")
        else:
            chosen = winner.departure_date
            returning = winner.return_date
            shop = _day_trip(seed, chosen, stay)
            report_progress(f"chosen {chosen.isoformat()}; pricing that day")
            backend = "calendar_then_sweep"
            cards = cards_by_day.get(chosen, ())
            eligible = offers_from_cards(cards, shop, filters, baggage_buffer=baggage_buffer)
            ranked = _rank_offers(eligible, top=top, sort=sort)
            if typical is not None:
                offers = tuple(with_typical(offer, typical) for offer in ranked)
            else:
                offers = ranked
            compare = compare_nonstop_vs_one_stop(eligible)
            day_fare = min((offer.price for offer in eligible), default=None)
    label = vs_typical(day_fare, typical) if day_fare is not None else None
    url_trip = shop or _day_trip(seed, chosen or around, stay)
    searched_at = datetime.now(timezone.utc)
    if offers:
        offers = _stamp_offer_urls(
            url_trip,
            offers,
            currency=currency,
            country=country,
            retrieved_at=searched_at,
        )
    fetch_ms = max(0, int((time.perf_counter() - started) * 1000))
    return FlexSearchReport(
        searched_at=searched_at,
        origin=seed.origin,
        destination=seed.destination,
        around=around,
        flex_days=flex_days,
        start_date=start,
        end_date=end,
        days=days,
        chosen_date=chosen,
        return_date=returning,
        offers=offers,
        stops_compare=compare,
        typical=typical,
        vs_typical=label,
        trip=kind,
        nights=stay,
        fetch_backend=backend,
        fetch_ms=fetch_ms,
        google_flights_url=google_flights_url(url_trip, currency=currency, country=country),
        error=error,
        nearby_label=seed.nearby_label,
        currency=currency,
    )


@controlled
def search_flex(
    origin: str,
    destination: str,
    around: date,
    flex_days: int,
    *,
    adults: int = 1,
    children: int = 0,
    infants_in_seat: int = 0,
    infants_on_lap: int = 0,
    cabin: FlightCabin = "economy",
    max_stops: int = 1,
    trip: str = "one-way",
    nights: Optional[int] = None,
    top: int = DEFAULT_TOP,
    baggage_buffer: Optional[int] = None,
    sort: FlightSort = "ranked",
    bags: Optional[int] = None,
    carry_on: Optional[int] = None,
    price_cap: Optional[int] = None,
    airlines: Optional[Sequence[str]] = None,
    exclude_airlines: Optional[Sequence[str]] = None,
    alliances: Optional[Sequence[str]] = None,
    exclude_alliances: Optional[Sequence[str]] = None,
    via: Optional[Sequence[str]] = None,
    exclude_via: Optional[Sequence[str]] = None,
    no_overnight: Optional[Sequence[str]] = None,
    require_overnight: Optional[Sequence[str]] = None,
    exclude_airports: Optional[Sequence[str]] = None,
    include_airports: Optional[Sequence[str]] = None,
    depart_window: Optional[Tuple[int, int]] = None,
    arrive_before: Optional[int] = None,
    depart_after: Optional[int] = None,
    max_layover_hours: Optional[float] = None,
    min_layover_hours: Optional[float] = None,
    max_duration_hours: Optional[float] = None,
    nearby: bool = False,
    currency: Optional[str] = None,
    country: Optional[str] = None,
    proxy: Optional[str] = None,
    progress: Optional[Callable[[str], None]] = None,
    source: Optional[DaySource] = None,
    cancel: Optional[threading.Event] = None,
    deadline_seconds: Optional[float] = None,
) -> FlexSearchReport | tuple[FlexSearchReport, ...]:
    """Price each day of the window, then at most one shop on the cheapest legal day.

    A window with no priced day is empty: no shop is sent and no fare is invented.
    """
    currency = resolve_quote_currency(currency, origin)
    baggage_buffer = resolve_baggage_buffer(baggage_buffer, currency)
    country = normalize_country(country)
    if top <= 0:
        raise ValueError("top must be a positive integer")
    validate_sort(sort)
    filters = parse_offer_filters(
        max_layover_hours=max_layover_hours,
        min_layover_hours=min_layover_hours,
        max_duration_hours=max_duration_hours,
        depart_window=depart_window,
        arrive_before=arrive_before,
        depart_after=depart_after,
        via=via,
        exclude_via=exclude_via,
        no_overnight=no_overnight,
        require_overnight=require_overnight,
    )
    start, end = flex_window(around, flex_days)
    kind, stay = resolve_date_trip(trip, nights)
    seed = calendar_trip(
        origin,
        destination,
        start,
        max_stops=max_stops,
        adults=adults,
        children=children,
        infants_in_seat=infants_in_seat,
        infants_on_lap=infants_on_lap,
        cabin=cabin,
        nights=stay,
        bags=bags,
        carry_on=carry_on,
        price_cap=price_cap,
        airlines=airlines,
        exclude_airlines=exclude_airlines,
        alliances=alliances,
        exclude_alliances=exclude_alliances,
    )
    trips = _seed_trips(seed, nearby, include_airports, exclude_airports)
    if not trips:
        return _empty_flex_report(
            origin,
            destination,
            around,
            flex_days,
            start,
            end,
            kind=kind,
            stay=stay,
            currency=currency,
        )
    report_progress = progress or (lambda _: None)
    client = source or GoogleFlightsHttpSource(currency=currency, country=country, proxy=proxy)
    reports: list[FlexSearchReport] = []
    try:
        for item in trips:
            reports.append(
                _flex_report_for_seed(
                    client,
                    item,
                    around,
                    flex_days,
                    start,
                    end,
                    kind=kind,
                    stay=stay,
                    filters=filters,
                    top=top,
                    baggage_buffer=baggage_buffer,
                    sort=sort,
                    currency=currency,
                    country=country,
                    report_progress=report_progress,
                )
            )
    finally:
        client.close()
    return one_or_many(reports)


def _priced_day(row: DatePriceRow) -> bool:
    return row.status == "ok" and row.price is not None and row.price > 0


def nearby_date_grid(
    source: DaySource,
    trip: FlightQuery | RoundTrip,
    days: int,
    *,
    filters: OfferFilters,
    baggage_buffer: int,
    progress: Callable[[str], None],
    observed: Optional[dict[FlightQuery | RoundTrip, DatePriceRow]] = None,
) -> Optional[NearbyDates]:
    """Cheapest fare per day for ±days around `trip`, via the date-calendar sweep.

    Round trips shift outbound and return together (`nights` stays fixed). A past
    requested date returns None: the flight result is kept and no day is fetched.
    """
    around = trip.departure_date
    nights = None
    if isinstance(trip, RoundTrip):
        nights = (trip.return_date - trip.departure_date).days
    try:
        start, end = flex_window(around, days)
    except ValueError as exc:
        progress(f"nearby dates skipped: {exc}")
        return None
    progress(
        f"nearby dates: {trip.origin} -> {trip.destination} "
        f"±{days} {start.isoformat()} .. {end.isoformat()}"
    )
    try:
        rows = _sweep_per_day(
            source,
            trip,
            start,
            end,
            nights,
            progress,
            filters,
            baggage_buffer,
            by_fare=True,
            observed=observed,
        )
    except Exception as exc:
        rows = _error_rows(start, end, classify_failure(exc), nights=nights)
    requested = next((row for row in rows if row.departure_date == around), None)
    base = requested.price if requested is not None and _priced_day(requested) else None
    priced = [row for row in rows if _priced_day(row)]
    winner = (
        min(
            priced,
            key=lambda row: (
                row.price or 0.0,
                abs((row.departure_date - around).days),
                row.departure_date,
            ),
        )
        if priced
        else None
    )
    cells: list[NearbyDatePrice] = []
    for row in rows:
        owned = _priced_day(row)
        delta = None
        if owned and base is not None and row.price is not None:
            delta = row.price - base
        cells.append(
            NearbyDatePrice(
                departure_date=row.departure_date,
                offset_days=(row.departure_date - around).days,
                price=row.price if owned else None,
                delta=delta,
                return_date=row.return_date,
                cheapest=winner is not None and row.departure_date == winner.departure_date,
                status=row.status,
                empty_reason=row.empty_reason,
                error=row.error,
            )
        )
    return NearbyDates(
        days=days,
        requested_date=around,
        prices=tuple(cells),
        cheapest_date=None if winner is None else winner.departure_date,
        nights=nights,
    )


def _return_for(day: date, nights: Optional[int]) -> Optional[date]:
    if nights is None:
        return None
    return shift_day(day, nights)


def _row_from_day_cards(
    cursor: date,
    query: FlightQuery | RoundTrip,
    cards: Sequence[RawFlightCard],
    returning: Optional[date],
    filters: OfferFilters,
    baggage_buffer: int,
    *,
    by_fare: bool = False,
) -> DatePriceRow:
    offers = offers_from_cards(cards, query, filters, baggage_buffer=baggage_buffer)
    best = _cheapest_by_fare(offers) if by_fare else _cheapest_by_ranked(offers)
    if best is None:
        return DatePriceRow(
            departure_date=cursor,
            return_date=returning,
            status="empty",
            empty_reason=empty_reason_for_rows(len(cards)),
        )
    return DatePriceRow(
        departure_date=cursor,
        price=best.price,
        airline=best.airline,
        stops_count=best.stops_count,
        return_date=returning,
        status="ok",
        stops_compare=compare_nonstop_vs_one_stop(offers),
        baggage_buffer=best.baggage_buffer,
        duration_hours=best.duration_hours,
        departure=owned_clock(best.departure),
        arrival=owned_clock(best.arrival),
        day_fare=min(offer.price for offer in offers),
    )


def _outbound_can_change_row(
    query: FlightQuery | RoundTrip,
    offers: Sequence[FlightOffer],
    best: Optional[FlightOffer],
    outbound: RawFlightCard,
    listed: float,
) -> bool:
    """Whether packages costing at least ``listed`` could change any field of the day's row.

    The row keeps the winner, the lowest fare and the cheapest offer per stop bucket
    (``stops_compare``). A tie can still win on duration, so only a higher fare is ruled out.
    A connecting outbound cannot make a nonstop package.
    """
    if best is None or listed <= best.price + (best.baggage_buffer or 0):
        return True
    compared = compare_nonstop_vs_one_stop(offers)
    stops = parse_stops_count(outbound.legs[0].stops)
    nonstop = compared.nonstop if compared is not None else None
    if stops in (None, 0) and (nonstop is None or listed <= nonstop.price):
        return True
    one_stop = compared.one_stop if compared is not None else None
    return (
        query.max_stops > 0
        and stops in (None, 0, 1)
        and (one_stop is None or listed <= one_stop.price)
    )


def _row_from_day_error(
    cursor: date,
    exc: BaseException,
    returning: Optional[date],
) -> DatePriceRow:
    error = classify_failure(exc)
    if error.code == SearchErrorCode.NO_RESULTS:
        return DatePriceRow(
            departure_date=cursor,
            return_date=returning,
            status="empty",
            empty_reason="provider_empty",
        )
    return DatePriceRow(
        departure_date=cursor,
        return_date=returning,
        status="error",
        error=error,
    )


def _sweep_per_day(
    source: DaySource,
    seed: FlightQuery | RoundTrip,
    start: date,
    end: date,
    nights: Optional[int],
    progress: Callable[[str], None],
    filters: OfferFilters,
    baggage_buffer: int,
    cards_by_day: Optional[dict[date, tuple[RawFlightCard, ...]]] = None,
    *,
    by_fare: bool = False,
    observed: Optional[dict[FlightQuery | RoundTrip, DatePriceRow]] = None,
) -> tuple[DatePriceRow, ...]:
    day_queries: list[tuple[date, FlightQuery | RoundTrip]] = []
    cursor = start
    while cursor <= end:
        day_queries.append((cursor, _day_trip(seed, cursor, nights)))
        cursor = shift_day(cursor, 1)
    # A nearby grid only needs fares. Reuse priced, fully parsed days from this
    # search, never an empty, failed or partial load. The complete day query
    # includes every provider option and the return date. Local filters, currency,
    # market and source are fixed for the lifetime of this dictionary.
    missing = day_queries
    if observed is not None:
        missing = [(day, query) for day, query in day_queries if query not in observed]
        if not missing:
            return tuple(observed[query] for _, query in day_queries)
    try:
        rows = _sweep_queries(
            source, seed, missing, nights, progress, filters, baggage_buffer, cards_by_day, by_fare
        )
    except Exception as exc:
        if observed is None:
            raise
        rows = tuple(_row_from_day_error(day, exc, _return_for(day, nights)) for day, _ in missing)
    if observed is None:
        return rows
    fetched = {query: row for (_, query), row in zip(missing, rows, strict=True)}
    for query, row in fetched.items():
        if _priced_day(row) and not row.page_errors:
            observed[query] = row
    return tuple(
        observed[query] if query in observed else fetched[query] for _, query in day_queries
    )


def _sweep_queries(
    source: DaySource,
    seed: FlightQuery | RoundTrip,
    day_queries: list[tuple[date, FlightQuery | RoundTrip]],
    nights: Optional[int],
    progress: Callable[[str], None],
    filters: OfferFilters,
    baggage_buffer: int,
    cards_by_day: Optional[dict[date, tuple[RawFlightCard, ...]]],
    by_fare: bool,
) -> tuple[DatePriceRow, ...]:
    span = len(day_queries)

    def row_for(day: date, day_query: FlightQuery | RoundTrip, result: Any) -> DatePriceRow:
        returning = _return_for(day, nights)
        if isinstance(result, BaseException):
            return _row_from_day_error(day, result, returning)
        if cards_by_day is not None:
            cards_by_day[day] = tuple(result)
        row = _row_from_day_cards(
            day, day_query, result, returning, filters, baggage_buffer, by_fare=by_fare
        )
        if getattr(source, "transport", None) == "public_page":
            page_error, scope_bound = source.metadata_for(day_query)  # type: ignore[attr-defined]  # public_page sources carry it
            page_errors = (classify_failure(page_error),) if page_error is not None else ()
            card_error = getattr(source, "card_parse_error", None)
            if callable(card_error):
                extra = card_error(day_query)
                if extra is not None:
                    page_errors = (*page_errors, extra)
            row = replace(
                row,
                scope_bound=scope_bound,
                page_errors=page_errors,
            )
        return row

    def note(index: int, day: date) -> None:
        progress(f"[{index}/{span}] {seed.origin} -> {seed.destination} {day.isoformat()}")

    # ponytail: one-way days stay one multiplexed fetch_many, so their progress
    # lines land together after that batch. A per-response callback on the HTTP
    # client is the upgrade if a client needs a tick per one-way day.
    fetch_many = getattr(source, "fetch_many", None)
    one_way_batch = callable(fetch_many) and all(
        isinstance(day_query, FlightQuery) for _day, day_query in day_queries
    )
    rows: list[DatePriceRow] = []
    if one_way_batch:
        try:
            checkpoint()
            results = fetch_many(
                [
                    day_query  # type: ignore[misc]  # one_way_batch proves it callable
                    for _day, day_query in day_queries
                ]
            )
        except SearchDeadline as exc:
            return tuple(row_for(day, day_query, exc) for day, day_query in day_queries)
        for index, ((day, day_query), result) in enumerate(
            zip(day_queries, results, strict=True), start=1
        ):
            rows.append(row_for(day, day_query, result))
            if not isinstance(result, SearchDeadline):
                note(index, day)
        return tuple(rows)

    window = getattr(source, "fetch_round_trip_window", None)
    if callable(window) and all(isinstance(query, RoundTrip) for _day, query in day_queries):

        def on_day(index: int, result: object) -> None:
            day, day_query = day_queries[index]
            rows.append(row_for(day, day_query, result))
            if not isinstance(result, SearchDeadline):
                note(index + 1, day)

        def can_change(
            index: int, packages: Sequence[RawFlightCard], outbound: RawFlightCard, listed: float
        ) -> bool:
            query = day_queries[index][1]
            offers = offers_from_cards(packages, query, filters, baggage_buffer=baggage_buffer)
            best = _cheapest_by_fare(offers) if by_fare else _cheapest_by_ranked(offers)
            return _outbound_can_change_row(query, offers, best, outbound, listed)

        try:
            checkpoint()
            trips = [query for _day, query in day_queries]
            # A flex search also shops the chosen day, so it needs every candidate.
            window(trips, on_day, can_change if cards_by_day is None else None)
        except Exception as exc:
            rows.extend(row_for(day, query, exc) for day, query in day_queries[len(rows) :])
        return tuple(rows)

    # A provider block ends the window's sends here, whatever the source does on its own.
    # Each later day is a not-sent row, so no request reaches the provider after a block.
    blocked: Optional[SearchError] = None
    for index, (day, day_query) in enumerate(day_queries, start=1):
        if blocked is not None:
            rows.append(row_for(day, day_query, _not_sent_after_block(blocked)))
            continue
        try:
            checkpoint()
        except SearchDeadline as exc:
            rows.extend(
                row_for(rest_day, rest_query, exc)
                for rest_day, rest_query in day_queries[index - 1 :]
            )
            return tuple(rows)
        result = _fetch_or_exception(source, day_query)
        rows.append(row_for(day, day_query, result))
        if isinstance(result, SearchDeadline):
            rows.extend(
                row_for(rest_day, rest_query, result)
                for rest_day, rest_query in day_queries[index:]
            )
            return tuple(rows)
        if isinstance(result, BaseException):
            failure = classify_failure(result)
            if failure.code == SearchErrorCode.BLOCKED:
                blocked = failure
        note(index, day)
    return tuple(rows)


def _not_sent_after_block(blocked: SearchError) -> GoogleFlightsBlocked:
    """The error for a day not sent because an earlier day in the window was blocked."""
    return GoogleFlightsBlocked(
        NOT_SENT + "Remaining days stopped after a provider block.",
        status=429 if blocked.rate_limited else None,
        retry_until=blocked.retry_until,
    )


def _fetch_or_exception(
    source: DaySource, trip: FlightQuery | RoundTrip
) -> Sequence[RawFlightCard] | Exception:
    try:
        checkpoint()
        return source.fetch(trip)
    except Exception as exc:
        return exc


def _error_rows(
    start: date,
    end: date,
    error: SearchError,
    *,
    nights: Optional[int] = None,
) -> tuple[DatePriceRow, ...]:
    rows: list[DatePriceRow] = []
    cursor = start
    while cursor <= end:
        rows.append(
            DatePriceRow(
                departure_date=cursor,
                return_date=_return_for(cursor, nights),
                status="error",
                error=error,
            )
        )
        cursor = shift_day(cursor, 1)
    return tuple(rows)
