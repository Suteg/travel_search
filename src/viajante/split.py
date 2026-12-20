"""Opt-in split-ticket itineraries built only from separately fetched one-way quotes.

Two kinds, never mixed with packaged fares:

* ``hub``: origin->hub on one ticket plus hub->destination on another (a self-transfer).
* ``mixed_one_ways``: the cheapest outbound one-way plus the cheapest return one-way,
  compared with the packaged round-trip as a whole.

Every part is a real quote from its own search. A leg price is never derived from a
packaged price, never estimated, and never converted: totals are summed only when every
part carries the same owned currency, otherwise the parts stay and the total is unknown.
The search budget is capped, a recorded Google cooldown stops further searches, and
searches run sequentially in the calling process.
"""

from __future__ import annotations

import math
import threading
from collections import Counter
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Literal, Mapping, Optional, Sequence

from viajante.airports import airport_geo
from viajante.control import controlled
from viajante.flight_filters import parse_code_list
from viajante.flights import DEFAULT_TOP, search_flights
from viajante.models import (
    FlightOffer,
    FlightQuery,
    QueryFailure,
    QuerySuccess,
    RoundTrip,
    SearchCoverage,
    SearchError,
    SearchErrorCode,
    SearchReport,
)
from viajante.models_common import MAX_STOPS_CHOICES
from viajante.models_split import (
    MAX_OTHER_CURRENCY_ROWS,
    PackagedQuote,
    SplitItinerary,
    SplitKind,
    SplitPart,
    SplitReport,
)
from viajante.parsers import normalize_clock
from viajante.quote import first_origin_iata, resolve_quote_currency
from viajante.ratelimit import NOT_SENT, rate_limit_advice, rate_limit_status
from viajante.split_filters import SplitFilters, search_bounds
from viajante.split_filters import passes as split_passes
from viajante.temporal import local_instant

# A planning default for a self-transfer, not provider evidence. Border control, bag
# re-check, or a terminal change can need longer: it is a parameter on purpose.
SearchFn = Callable[..., SearchReport]
DEFAULT_MIN_CONNECTION_HOURS = 3.0
DEFAULT_SPLIT_HUBS = 3
# Hard ceiling: each hub costs 2 searches (3 with overnight), so at most 15 extra searches.
MAX_SPLIT_HUBS = 5
MAX_VIA = 5
SPLIT_LEG_TOP = 10


def _offer_currency(offer: FlightOffer, report: SearchReport) -> str:
    return offer.evidence.currency if offer.evidence is not None else report.currency


def _instant(
    day: Optional[date],
    clock: Optional[str],
    code: Optional[str],
    zone: Optional[str] = None,
) -> Optional[datetime]:
    """UTC instant of a local civil time.

    The segment's IANA zone wins. The airport catalogue is only the fallback when
    that zone is absent. None when the day, clock, or zone is missing, or the civil
    time is nonexistent or ambiguous (a DST change).
    """
    owned = normalize_clock(clock)
    if day is None or owned is None:
        return None
    if not zone:
        geo = airport_geo(code) if code else None
        zone = geo[0] if geo else None
    hour, minute = owned.split(":", 1)
    civil = datetime(day.year, day.month, day.day, int(hour), int(minute))
    return local_instant(civil, zone)


def _departure_point(
    offer: FlightOffer, query: FlightQuery
) -> tuple[Optional[date], Optional[datetime]]:
    """Local departure day and UTC instant (the queried date unless the segment says so)."""
    journey = offer.legs[0]
    first = journey.segments[0] if journey.segments else None
    day = (first.departure_date if first else None) or query.departure_date
    clock = first.departure if first and first.departure else journey.departure
    code = (first.origin if first else None) or query.origin
    zone = first.departure_timezone if first else None
    return day, _instant(day, clock, code, zone)


def _arrival_point(
    offer: FlightOffer, query: FlightQuery
) -> tuple[Optional[date], Optional[datetime]]:
    """Local arrival day and UTC instant, only from an owned arrival date."""
    last = offer.legs[0].segments[-1] if offer.legs[0].segments else None
    if last is None:
        return None, None
    return last.arrival_date, _instant(
        last.arrival_date,
        last.arrival,
        last.destination or query.destination,
        last.arrival_timezone,
    )


def _packaged_quote(packaged: Optional[SearchReport], currency: str) -> Optional[PackagedQuote]:
    """Cheapest packaged offer quoted in ``currency``; other currencies never compete."""
    if packaged is None:
        return None
    best: Optional[tuple[FlightOffer, str, Optional[str]]] = None
    for result in packaged.queries:
        if not isinstance(result, QuerySuccess):
            continue
        for offer in result.offers:
            if _offer_currency(offer, packaged) != currency:
                continue
            if best is None or offer.price < best[0].price:
                best = (offer, currency, result.google_flights_url)
    if best is None:
        return None
    offer, currency, query_url = best
    return PackagedQuote(offer.price, currency, offer.google_flights_url or query_url)


def layover_hubs(report: SearchReport, origin: str, destination: str) -> tuple[str, ...]:
    """Transfer airports seen in a packaged report's owned segments, most frequent first."""
    seen: Counter[str] = Counter()
    for result in report.queries:
        if not isinstance(result, QuerySuccess):
            continue
        for offer in result.offers:
            airports = {
                segment.destination
                for journey in offer.legs
                for segment in journey.segments[:-1]
                if segment.destination
            }
            seen.update(airports - {origin, destination})
    return tuple(code for code, _count in sorted(seen.items(), key=lambda row: (-row[1], row[0])))


def _hub_airport_problem(early: FlightOffer, late: FlightOffer, hub: str) -> Optional[str]:
    """Why two tickets do not meet at the hub airport (None when both segments name it)."""
    arrives = early.legs[0].segments[-1].destination if early.legs[0].segments else None
    departs = late.legs[0].segments[0].origin if late.legs[0].segments else None
    if not arrives or not departs:
        return "airport_unproven"
    if arrives.upper() != hub or departs.upper() != hub:
        return "airport_mismatch"
    return None


def pair_hub_quotes(
    first: SearchReport,
    hub: str,
    min_connection_minutes: int,
    packaged: Optional[PackagedQuote] = None,
) -> tuple[list[SplitItinerary], Counter[str]]:
    """Pair origin->hub quotes (first query) with hub->destination quotes (the rest).

    Ticket 1 must land at the hub airport and ticket 2 must leave from it (owned segment
    airports), then the gap between the two instants, each converted to UTC with the
    segment timezone (the airport catalogue only when the segment has none), must be at
    least the minimum connection. A missing timezone or a
    nonexistent or ambiguous local time (a DST change) leaves the gap unproven: the pair
    is rejected, never guessed.
    """
    rejected: Counter[str] = Counter()
    found: list[SplitItinerary] = []
    leg_one, *leg_two = first.queries
    if not isinstance(leg_one, QuerySuccess):
        return found, rejected
    for second in leg_two:
        if not isinstance(second, QuerySuccess):
            continue
        for early in leg_one.offers:
            arrival_day, arrives = _arrival_point(early, leg_one.query)  # type: ignore[arg-type]
            for late in second.offers:
                problem = _hub_airport_problem(early, late, hub)
                if problem is not None:
                    rejected[problem] += 1
                    continue
                departure_day, departs = _departure_point(late, second.query)  # type: ignore[arg-type]
                if arrives is None or departs is None:
                    rejected["timing_unproven"] += 1
                    continue
                gap = int((departs - arrives).total_seconds() // 60)
                if gap < min_connection_minutes:
                    rejected["connection_too_short"] += 1
                    continue
                found.append(
                    SplitItinerary(
                        kind="hub",
                        parts=(
                            SplitPart(
                                "first_leg",
                                leg_one.query,  # type: ignore[arg-type]
                                early,
                                _offer_currency(early, first),
                                leg_one.google_flights_url,
                            ),
                            SplitPart(
                                "second_leg",
                                second.query,  # type: ignore[arg-type]
                                late,
                                _offer_currency(late, first),
                                second.google_flights_url,
                            ),
                        ),
                        hub=hub,
                        connection_minutes=gap,
                        overnight_at_hub=departure_day != arrival_day,
                        packaged=packaged,
                    )
                )
    return found, rejected


def pair_mixed_one_ways(
    report: SearchReport,
    packaged: Optional[PackagedQuote] = None,
    keep: Optional[Callable[[SplitItinerary], bool]] = None,
) -> tuple[list[SplitItinerary], Counter[str]]:
    """Cheapest feasible outbound one-way plus return one-way (two queries in the report).

    A pair is feasible when the return departs after the outbound lands, compared in UTC
    through each segment timezone, or the airport catalogue when the segment has none.
    A missing zone or a DST-ambiguous or nonexistent local time leaves the timing
    unproven. A pair
    that provably overlaps is rejected. A pair without an owned arrival date stays eligible
    only when nothing proven exists in its currency, and is flagged ``timing_proven: false``
    with a ``timing_note``. One pair per currency (the cheapest total within it); prices in
    different currencies never compete. When no currency has both tickets the total is
    unknown and each ticket is the cheapest of its own search. ``keep`` drops a candidate
    pair before that choice, so a named filter cannot remove the only pair it had left.
    """
    rejected: Counter[str] = Counter()
    out, back = report.queries
    if not isinstance(out, QuerySuccess) or not isinstance(back, QuerySuccess):
        return [], rejected
    proven: list[SplitItinerary] = []
    unproven: list[SplitItinerary] = []
    for early in out.offers:
        _, arrives = _arrival_point(early, out.query)  # type: ignore[arg-type]
        for late in back.offers:
            _, departs = _departure_point(late, back.query)  # type: ignore[arg-type]
            known = arrives is not None and departs is not None
            if known and departs <= arrives:  # type: ignore[operator]
                rejected["return_before_arrival"] += 1
                continue
            row = SplitItinerary(
                kind="mixed_one_ways",
                parts=(
                    SplitPart(
                        "outbound",
                        out.query,  # type: ignore[arg-type]
                        early,
                        _offer_currency(early, report),
                        out.google_flights_url,
                    ),
                    SplitPart(
                        "return",
                        back.query,  # type: ignore[arg-type]
                        late,
                        _offer_currency(late, report),
                        back.google_flights_url,
                    ),
                ),
                packaged=packaged,
                timing_proven=known,
            )
            if keep is not None and not keep(row):
                rejected["filter"] += 1
                continue
            (proven if known else unproven).append(row)
    chosen: list[SplitItinerary] = []
    for code in dict.fromkeys(row.currency for row in (*proven, *unproven)):
        if code is None:
            continue
        pool = [row for row in proven if row.currency == code] or [
            row for row in unproven if row.currency == code
        ]
        chosen.append(min(pool, key=lambda row: row.total))  # type: ignore[arg-type,return-value]
    if not chosen:
        pool = proven or unproven
        if pool:
            chosen.append(
                min(pool, key=lambda row: (row.parts[0].offer.price, row.parts[1].offer.price))
            )
    dropped = len(unproven) - sum(row.timing_proven is False for row in chosen)
    if dropped:
        rejected["timing_unproven"] = dropped
    return chosen, rejected


def _rank(
    rows: Sequence[SplitItinerary], currency: str, top: int
) -> tuple[list[SplitItinerary], int]:
    """Order and cut within one currency at a time; raw sums of different currencies never compare.

    The requested currency comes first with ``top`` rows. Other currencies follow in
    first-seen order, then rows whose total is unknown (parts in different currencies);
    each of those groups is cut to at most ``MAX_OTHER_CURRENCY_ROWS``. Returns the rows
    and how many other-currency rows were left out.
    """
    groups: dict[Optional[str], list[SplitItinerary]] = {}
    for row in rows:
        groups.setdefault(row.currency, []).append(row)
    order = sorted(groups, key=lambda code: (code is None, code != currency))
    ranked: list[SplitItinerary] = []
    omitted = 0
    for code in order:
        group = sorted(
            groups[code],
            key=lambda row: (
                row.timing_proven is False,
                (row.total or 0.0) + row.baggage_buffer_total,
                row.connection_minutes or 0,
            ),
        )
        limit = top if code == currency else min(top, MAX_OTHER_CURRENCY_ROWS)
        ranked.extend(group[:limit])
        if code != currency:
            omitted += max(len(group) - limit, 0)
    return ranked, omitted


def _leg_rows(report: SearchReport, hub: Optional[str] = None) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for result in report.queries:
        row: dict[str, object] = {
            "origin": result.query.legs[0].origin,
            "destination": result.query.legs[0].destination,
            "departure_date": result.query.legs[0].departure_date.isoformat(),
            "status": result.status,
        }
        if hub is not None:
            row["hub"] = hub
        if isinstance(result, QuerySuccess):
            row["offers"] = len(result.offers)
            row["raw_count"] = result.raw_count
        elif isinstance(result, QueryFailure):
            row["error"] = dict(result.error.to_dict())
        rows.append(row)
    return rows


def _rate_limited(reports: Sequence[SearchReport]) -> Optional[SearchError]:
    for report in reports:
        for result in report.queries:
            if isinstance(result, QueryFailure) and result.error.rate_limited:
                return result.error
    state = rate_limit_status()
    if state is not None:
        return SearchError(
            SearchErrorCode.BLOCKED,
            rate_limit_advice(state, sent=False),
            rate_limited=True,
            retry_until=state["until"],
        )
    return None


def _one_way(source: FlightQuery | RoundTrip, origin: str, destination: str, day: date, stops: int):
    return FlightQuery(
        origin,
        destination,
        day,
        max_stops=stops,
        adults=source.adults,
        children=source.children,
        infants_in_seat=source.infants_in_seat,
        infants_on_lap=source.infants_on_lap,
        cabin=source.cabin,
        bags=source.bags,
        carry_on=source.carry_on,
        airlines=source.airlines,
        exclude_airlines=source.exclude_airlines,
        alliances=source.alliances,
        exclude_alliances=source.exclude_alliances,
    )


def validate_split_request(
    query: object,
    *,
    via: Optional[Sequence[str]] = None,
    max_hubs: Optional[int] = None,
    min_connection_hours: float = DEFAULT_MIN_CONNECTION_HOURS,
    leg_max_stops: int = 0,
    top: int = DEFAULT_TOP,
) -> tuple[SplitKind, Optional[tuple[str, ...]]]:
    """Reject a bad split request before any search runs. Returns the kind and named via."""
    if isinstance(query, FlightQuery):
        kind: SplitKind = "hub"
    elif isinstance(query, RoundTrip):
        kind = "mixed_one_ways"
    else:
        raise ValueError(
            "split tickets take one one-way query (via a hub) or one round-trip "
            "(mixed one-ways); multi-city is not supported"
        )
    if kind == "mixed_one_ways" and via:
        raise ValueError("via applies only to a one-way query")
    if max_hubs is not None and not 1 <= max_hubs <= MAX_SPLIT_HUBS:
        raise ValueError(f"max_hubs must be between 1 and {MAX_SPLIT_HUBS}")
    if not math.isfinite(min_connection_hours) or min_connection_hours < 0:
        raise ValueError("min_connection_hours must be a non-negative number")
    if leg_max_stops not in MAX_STOPS_CHOICES:
        raise ValueError("leg_max_stops must be 0, 1, or 2")
    if top <= 0:
        raise ValueError("top must be positive")
    named = parse_code_list(via, role="via")
    if named is not None and len(named) > MAX_VIA:
        raise ValueError(f"via accepts at most {MAX_VIA} airports (got {len(named)})")
    return kind, named


@controlled
def search_split_tickets(
    query: FlightQuery | RoundTrip,
    *,
    packaged: Optional[SearchReport] = None,
    via: Optional[Sequence[str]] = None,
    max_hubs: Optional[int] = None,
    min_connection_hours: float = DEFAULT_MIN_CONNECTION_HOURS,
    allow_overnight: bool = False,
    leg_max_stops: int = 0,
    top: int = DEFAULT_TOP,
    fetch: str = "sweep",
    currency: Optional[str] = None,
    country: Optional[str] = None,
    proxy: Optional[str] = None,
    progress: Optional[Callable[[str], None]] = None,
    search: SearchFn = search_flights,
    filters: Optional[SplitFilters] = None,
    baggage_buffer: int = 0,
    less_emissions: bool = False,
    hide_separate_tickets: bool = False,
    cancel: Optional[threading.Event] = None,
    deadline_seconds: Optional[float] = None,
) -> SplitReport:
    """Search split tickets for one one-way (via hubs) or one round-trip (mixed one-ways).

    ``packaged`` is the caller's own packaged report for the same query: it is the savings
    baseline and, for a one-way without named ``via``, the source of hub candidates. When
    omitted it is searched once first. ``via`` names up to ``MAX_VIA`` connection airports
    to try (all of them unless ``max_hubs`` says fewer); unnamed, hubs are discovered from
    the packaged layovers. Extra searches are capped (``max_hubs`` hubs of 2
    queries, or 3 with ``allow_overnight``; mixed one-ways use 2) and stop at the first
    recorded rate limit.
    """
    kind, named_via = validate_split_request(
        query,
        via=via,
        max_hubs=max_hubs,
        min_connection_hours=min_connection_hours,
        leg_max_stops=leg_max_stops,
        top=top,
    )
    currency = resolve_quote_currency(currency, first_origin_iata(query))
    report_progress = progress or (lambda _: None)
    if baggage_buffer < 0:
        raise ValueError("baggage_buffer must not be negative")
    shop = dict(
        fetch=fetch,
        currency=currency,
        country=country,
        proxy=proxy,
        progress=progress,
        baggage_buffer=baggage_buffer,
        less_emissions=less_emissions,
        hide_separate_tickets=hide_separate_tickets,
    )

    packaged_searched = packaged is None
    if packaged is None:
        packaged = search([query], top=top, **shop)
    baseline = _packaged_quote(packaged, currency)
    legs: list[Mapping[str, object]] = []
    itineraries: list[SplitItinerary] = []
    rejected: Counter[str] = Counter()
    reports: list[SearchReport] = [packaged]
    skipped: list[Mapping[str, str]] = []
    tried: list[str] = []
    extra = 0
    error: Optional[SearchError] = _rate_limited(reports)
    stopping = "rate_limited" if error else "completed_scope"
    hubs_source: Optional[Literal["user", "packaged_layovers"]] = None
    max_hubs = max_hubs or (len(named_via) if named_via else DEFAULT_SPLIT_HUBS)
    max_extra = 2 if kind == "mixed_one_ways" else max_hubs * (3 if allow_overnight else 2)

    named_filters = filters if filters is not None and filters.named else None
    keep = None if named_filters is None else (lambda row: split_passes(row, named_filters))
    if kind == "mixed_one_ways":
        if error is None:
            assert isinstance(query, RoundTrip)
            trips = [
                _one_way(
                    query, query.origin, query.destination, query.departure_date, query.max_stops
                ),
                _one_way(
                    query, query.destination, query.origin, query.return_date, query.max_stops
                ),
            ]
            report_progress("split: outbound and return as separate one-way tickets")
            report = search(
                trips,
                top=SPLIT_LEG_TOP,
                sort="fare",
                **shop,
                **search_bounds(filters, end="journey"),
            )
            extra += len(trips)
            reports.append(report)
            legs.extend(_leg_rows(report))
            error = _rate_limited([report])
            stopping = "rate_limited" if error else stopping
            found, short = pair_mixed_one_ways(report, baseline, keep=keep)
            itineraries.extend(found)
            rejected.update(short)
    else:
        assert isinstance(query, FlightQuery)
        if named_via is not None:
            hubs_source, candidates = "user", named_via
        else:
            hubs_source, candidates = (
                "packaged_layovers",
                layover_hubs(packaged, query.origin, query.destination),
            )
        candidates = tuple(
            code for code in candidates if code not in (query.origin, query.destination)
        )
        if named_via is not None:
            max_extra = min(max_hubs, len(candidates)) * (3 if allow_overnight else 2)
        if not candidates and error is None:
            stopping = "no_hub_candidates"
        minutes = round(min_connection_hours * 60)
        for index, hub in enumerate(candidates):
            if index >= max_hubs:
                skipped.append({"hub": hub, "reason": "hub_cap"})
                stopping = "hub_cap" if stopping == "completed_scope" else stopping
                continue
            if error is not None:
                skipped.append({"hub": hub, "reason": "rate_limited"})
                continue
            trips = [_one_way(query, query.origin, hub, query.departure_date, leg_max_stops)]
            days = [query.departure_date]
            if allow_overnight:
                days.append(query.departure_date + timedelta(days=1))
            trips += [_one_way(query, hub, query.destination, day, leg_max_stops) for day in days]
            report_progress(f"split: {query.origin}-{hub}-{query.destination} as two tickets")
            head_bounds = search_bounds(filters, end="first")
            tail_bounds = search_bounds(filters, end="last")
            if head_bounds == tail_bounds:
                report = search(trips, top=SPLIT_LEG_TOP, sort="fare", **shop, **head_bounds)
                extra += len(trips)
            else:
                # ponytail: with named clock bounds a hub costs two sequential sweeps instead of
                # one. Upgrade: merge them once the provider takes per-query clock filters.
                head = search(trips[:1], top=SPLIT_LEG_TOP, sort="fare", **shop, **head_bounds)
                blocked = _rate_limited([head])
                if blocked is None:
                    tail = search(trips[1:], top=SPLIT_LEG_TOP, sort="fare", **shop, **tail_bounds)
                    report = replace(head, queries=(*head.queries, *tail.queries), coverage=None)
                    extra += len(trips)
                else:
                    pending = tuple(
                        QueryFailure(
                            query=trip,
                            error=SearchError(
                                SearchErrorCode.BLOCKED,
                                NOT_SENT + "Remaining split searches stopped after a rate limit.",
                                rate_limited=True,
                                retry_until=blocked.retry_until,
                            ),
                        )
                        for trip in trips[1:]
                    )
                    report = replace(head, queries=(*head.queries, *pending), coverage=None)
                    extra += 1
            tried.append(hub)
            reports.append(report)
            legs.extend(_leg_rows(report, hub))
            found, short = pair_hub_quotes(report, hub, minutes, baseline)
            itineraries.extend(found)
            rejected.update(short)
            error = _rate_limited([report])
            stopping = "rate_limited" if error else stopping

    if query.price_cap is not None:
        # The cap is in the quote currency; a total in another currency or unknown cannot prove it.
        itineraries = [
            row
            for row in itineraries
            if row.currency == currency and row.total is not None and row.total <= query.price_cap
        ]
    if filters is not None and filters.named:
        kept = [row for row in itineraries if split_passes(row, filters)]
        rejected["filter"] += len(itineraries) - len(kept)
        itineraries = kept
    ranked, omitted = _rank(itineraries, currency, top)
    leg_total = len(legs)
    ok = sum(row["status"] == "ok" for row in legs)
    empty = sum(
        row["status"] == "error" and row["error"]["code"] == "no_results"  # type: ignore[index]
        for row in legs
    )
    if stopping == "completed_scope" and leg_total > ok + empty:
        stopping = "partial_results"
    coverage = SearchCoverage(
        scope={
            "kind": "split_tickets",
            "mode": kind,
            "hubs": tried,
            "timing_unproven_kept": sum(row.timing_proven is False for row in ranked),
        },
        attempted=leg_total,
        succeeded=ok,
        empty=empty,
        failed=leg_total - ok - empty,
        complete=False,
        strategy="heuristic",
        stopping_reason=stopping,
        unsearched="hubs, dates, and ticket pairings outside the searched scope",
    )
    return SplitReport(
        searched_at=datetime.now(timezone.utc),
        kind=kind,
        query=query,
        currency=currency,
        itineraries=tuple(ranked),
        legs=tuple(legs),
        coverage=coverage,
        min_connection_minutes=round(min_connection_hours * 60) if kind == "hub" else None,
        allow_overnight=allow_overnight and kind == "hub",
        leg_max_stops=leg_max_stops if kind == "hub" else None,
        hubs=tuple(tried),
        hubs_source=hubs_source,
        skipped_hubs=tuple(skipped),
        max_hubs=max_hubs if kind == "hub" else None,
        extra_searches=extra,
        max_extra_searches=max_extra,
        packaged_searched=packaged_searched,
        packaged=baseline,
        packaged_report=packaged if packaged_searched else None,
        rejected=dict(rejected),
        error=error,
        omitted_other_currency=omitted,
    )
