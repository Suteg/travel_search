"""Find fares from the home airports, check each one live, and report only new ones.

Candidates come from Explore's priced shortlist and from RSS feeds the caller names.
A deal is a fare a fresh ``search_flights`` returned that meets every named filter; the
fields that make it stand out are arithmetic on returned or recorded prices. Nothing
runs in the background: one call is one bounded search.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from itertools import zip_longest
from typing import Any, Callable, Mapping, Optional, Sequence

from viajante.airports import (
    dest_blocked_by_exclude_regions,
    get_airport,
    metro_members,
    metro_of,
    price_per_km,
    route_distance_km,
)
from viajante.control import SearchDeadline, check_cancelled, controlled
from viajante.dates import MAX_DATE_WINDOW_DAYS, calendar_trip
from viajante.envelope import ENVELOPE_KEYS, stamp_search
from viajante.evidence import record
from viajante.explore import MAX_EXPLORE_TOP, search_explore
from viajante.feeds import (
    MAX_FEEDS,
    FeedError,
    check_feed_url,
    feed_hints,
    feed_label,
    fetch_feed,
)
from viajante.flights import search_flights
from viajante.history import flight_observations, read_observations, short_reason
from viajante.models import ExploreReport, SearchReport
from viajante.models_common import _iso_z
from viajante.profile import check_fields, deal_number, parse_origins, read_profile
from viajante.quote import resolve_trips_currency
from viajante.storage import (
    UnreadableStateError,
    default_state_dir,
    exclusive_lock,
    read_failure_reason,
    read_optional_bytes,
    write_json_atomic,
)

SCHEMA_VERSION = 1
SEEN_FILE = "seen-deals.json"
DEFAULT_SEEN_DAYS = 7
DEFAULT_QUERY_BUDGET = 20
# ponytail: a fixed 10% counts as a meaningful drop below the alerted price. Upgrade: a flag.
REALERT_DROP_PCT = 10.0
# The verification search and the history key it is compared under must use the same options.
_VERIFY_OPTIONS: dict[str, Any] = {"top": 1, "sort": "fare"}
_TIME = "%Y-%m-%dT%H:%M:%SZ"


@dataclass
class _Candidate:
    origin: str
    destination: str
    start: date
    sources: list[str]
    # Explore's one-way fare for the start date, and when it was read.
    explore_price: Optional[float] = None
    explore_url: Optional[str] = None
    explored_at: Optional[str] = None

    @property
    def key(self) -> tuple[str, str, date]:
        return (self.origin, self.destination, self.start)

    @property
    def distance_km(self) -> Optional[int]:
        return route_distance_km((self.origin, self.destination))

    @property
    def explore_fare(self) -> dict[str, Any]:
        price = self.explore_price
        return {"price": price, "price_per_km": price_per_km(price, self.distance_km)}

    def label(self) -> dict[str, object]:
        return {
            "origin": self.origin,
            "destination": self.destination,
            "departure_date": self.start.isoformat(),
            "sources": self.sources,
        }


@dataclass
class _Run:
    """One search's settings, and the ledger of what each provider unit answered."""

    airports: tuple[str, ...]
    homes: list[str]
    currency: str
    start: date
    days: int
    nights: Optional[int]
    verify: bool
    filters: Mapping[str, Any]
    progress: Optional[Callable[[str], None]]
    rows: list[dict[str, Any]] = field(default_factory=list)
    sources: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    removed: dict[str, int] = field(default_factory=dict)
    unsearched: list[dict[str, object]] = field(default_factory=list)
    found: list[tuple[_Candidate, dict[str, Any]]] = field(default_factory=list)
    checked: Mapping[str, Any] = field(default_factory=dict)
    spent: int = 0
    blocked: bool = False

    def say(self, line: str) -> None:
        if self.progress is not None:
            self.progress(line)

    def filtered(self, name: str, row: Mapping[str, Any]) -> None:
        self.removed[name] = self.removed.get(name, 0) + 1
        self.rows.append({**row, "offers": [], "empty_reason": "filtered_out"})

    def skipped(self, candidate: _Candidate, reason: str) -> None:
        self.unsearched.append({**candidate.label(), "reason": reason})
        self.rows.append({"query": candidate.label(), "empty_reason": "not_loaded"})


def default_start(today: date) -> date:
    """First day of the second month ahead: the same date all month, so runs stay comparable."""
    month = today.year * 12 + today.month - 1 + 2
    return date(month // 12, month % 12 + 1, 1)


def _seen_path():
    return default_state_dir() / SEEN_FILE


def _load_seen() -> dict[str, dict]:
    """Deals already reported. A missing file is empty; any other failure raises."""
    try:
        raw = read_optional_bytes(_seen_path())
    except OSError as exc:
        raise UnreadableStateError(read_failure_reason(exc, "the seen deals")) from exc
    if raw is None:
        return {}
    try:
        seen = json.loads(raw.decode("utf-8"))["deals"]
        for row in seen.values():
            datetime.strptime(row["expires_at"], _TIME)
            deal_number("price", row["price"])
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise UnreadableStateError("the seen deals file is corrupt") from exc
    return seen


def _live(seen: Mapping[str, dict], now: str) -> dict[str, dict]:
    return {key: row for key, row in seen.items() if row["expires_at"] > now}


def _seen_key(run: _Run, candidate: _Candidate) -> str:
    route = f"{candidate.origin}-{candidate.destination}"
    return f"{route}:{candidate.start.isoformat()}:{run.nights or 0}:{run.currency}"


def _remember(alerted: Mapping[str, Mapping[str, Any]], now: datetime, seen_days: int) -> None:
    with exclusive_lock(_seen_path()):
        seen = _live(_load_seen(), now.strftime(_TIME))
        check_cancelled()
        for key, deal in alerted.items():
            seen[key] = {
                "price": deal["price"],
                "alerted_at": now.strftime(_TIME),
                "expires_at": (now + timedelta(days=seen_days)).strftime(_TIME),
            }
        write_json_atomic({"schema_version": SCHEMA_VERSION, "deals": seen}, _seen_path())


def _failed_filter(deal: Mapping[str, Any], filters: Mapping[str, Any]) -> Optional[str]:
    """The first named filter a fare does not prove it meets. Unknown never passes."""
    ceilings = {"max_price": "price", "max_price_per_km": "price_per_km"}
    floors = {
        "min_below_typical_pct": "below_typical_low_pct",
        "min_drop_pct": "drop_from_prior_low_pct",
    }
    for name, key in ceilings.items():
        if name in filters and (deal.get(key) is None or deal[key] > filters[name]):
            return name
    for name, key in floors.items():
        if filters.get(name) and (deal.get(key) is None or deal[key] < filters[name]):
            return name
    return None


def _rank(row: Mapping[str, Any]) -> tuple:
    return (row.get("price_per_km") is None, row.get("price_per_km") or 0.0, row["price"])


def _place(iata: str) -> dict[str, object]:
    airport = get_airport(iata)
    return {} if airport is None else {"city": airport.city, "country": airport.country}


def _prior_lows(report: SearchReport, stored: Sequence[Mapping[str, Any]]) -> list[Optional[float]]:
    """Per priced query, the lowest earlier observation of that exact query and currency."""
    lows = []
    for entry in flight_observations(report, _VERIFY_OPTIONS):
        earlier = [
            row["cheapest"]
            for row in stored
            if row["query_key"] == entry["query_key"] and row["currency"] == entry["currency"]
        ]
        lows.append(min(earlier, default=None))
    return lows


def _deal(
    row: Mapping[str, Any], candidate: _Candidate, report: SearchReport, low: Optional[float]
) -> dict[str, Any]:
    """One verified fare, from the search row that returned it."""
    offer, query = row["offers"][0], row["query"]
    insight = row.get("price_insight") or {}
    deal: dict[str, Any] = {
        "origin": candidate.origin,
        "destination": candidate.destination,
        **_place(candidate.destination),
        "trip": query["trip"],
        "departure_date": query["departure_date"],
        "return_date": query.get("return_date"),
        "price": offer["price"],
        "currency": report.currency,
        "stops_count": offer["stops_count"],
        "airline": offer["airline"],
        "duration_hours": offer["duration_hours"],
        "needs_bag_verify": offer["needs_bag_verify"],
        "distance_km": row.get("distance_km"),
        "price_per_km": offer.get("price_per_km"),
        "typical_range": insight.get("typical_range"),
        "below_typical_low_amount": offer.get("below_typical_low_amount"),
        "below_typical_low_pct": offer.get("below_typical_low_pct"),
        "prior_low": low,
        "drop_from_prior_low_pct": (
            round((low - offer["price"]) / low * 100, 1) if low and offer["price"] < low else None
        ),
        "google_flights_url": offer.get("google_flights_url") or query.get("google_flights_url"),
        "observed_at": _iso_z(report.searched_at),
        "evidence_id": (offer.get("evidence") or {}).get("evidence_id"),
        "verified": True,
        "sources": candidate.sources,
    }
    return deal


def _unverified(candidate: _Candidate, currency: str) -> dict[str, Any]:
    """Explore's own fare for the start date, when the caller turned the second check off."""
    return {
        "origin": candidate.origin,
        "destination": candidate.destination,
        **_place(candidate.destination),
        "trip": "one-way",
        "departure_date": candidate.start.isoformat(),
        "return_date": None,
        **candidate.explore_fare,
        "currency": currency,
        "distance_km": candidate.distance_km,
        "google_flights_url": candidate.explore_url,
        "observed_at": candidate.explored_at,
        "verified": False,
        "sources": candidate.sources,
    }


def _from_feeds(run: _Run, urls: Sequence[str], room: int) -> dict[tuple, _Candidate]:
    """Routes the feeds name from a home airport. A feed that fails is reported, not fatal."""
    pairs: list[list[_Candidate]] = []
    for url in urls:
        source: dict[str, Any] = {"source": "rss", "feed": feed_label(url)}
        run.sources.append(source)
        run.say(f"deals: reading {source['feed']}")
        try:
            items, hints = feed_hints(fetch_feed(url), run.airports)
        except (FeedError, SearchDeadline) as exc:
            error: dict[str, Any] = {"code": "fetch_failed", "message": str(exc)}
            if isinstance(exc, SearchDeadline):
                error.update(code="deadline", timeout=True)
            source.update(status="error", error=error)
            run.rows.append({"query": {"feed": source["feed"]}, "error": error})
            continue
        source.update(status="ok", items=items, matched=len(hints))
        for hint in hints:
            start = hint.dates[0] if hint.dates else run.start
            pairs.append(
                [_Candidate(o, d, start, ["rss"]) for d in hint.destinations for o in hint.origins]
            )
    regions = run.filters.get("exclude_regions") or ()
    floor = run.filters.get("min_distance_km") or 0
    kept: dict[tuple, _Candidate] = {}
    seen: set[tuple] = set()
    # One airport pair of every item before a second pair of any item.
    for candidate in (c for wave in zip_longest(*pairs) for c in wave if c is not None):
        if candidate.key in seen:
            continue
        seen.add(candidate.key)
        if dest_blocked_by_exclude_regions(candidate.destination, regions):
            run.filtered("exclude_regions", {"query": candidate.label()})
        elif floor and (candidate.distance_km or 0) < floor:
            run.filtered("min_distance_km", {"query": candidate.label()})
        elif len(kept) < room:
            kept[candidate.key] = candidate
        else:
            run.skipped(candidate, "query_budget")
    return kept


def _from_explore(run: _Run, candidates: dict[tuple, _Candidate], top: int) -> None:
    """Add each home's priced Explore shortlist. A block stops the homes not asked yet."""
    for home in run.homes:
        source: dict[str, Any] = {"source": "explore", "origin": home}
        run.sources.append(source)
        if run.blocked:
            source.update(status="not_sent", reason="rate_limited")
            continue
        report = search_explore(
            home,
            run.start,
            days=1,
            top=top,
            max_stops=run.filters["max_stops"],
            exclude_regions=run.filters.get("exclude_regions"),
            min_distance_km=run.filters.get("min_distance_km"),
            currency=run.currency,
            progress=run.progress,
        )
        assert isinstance(report, ExploreReport)
        failures = [
            {"query": dict(row.query.to_dict()), "error": dict(row.error.to_dict())}
            for row in report.pricing_errors
        ]
        if report.error is not None:
            failures.append({"query": {"origin": home}, "error": dict(report.error.to_dict())})
        run.blocked = any(row["error"].get("rate_limited") for row in failures)
        run.rows += failures
        run.spent += report.coverage.attempted if report.coverage else 0
        source.update(
            status="error" if report.error is not None else "ok",
            destinations=len(report.destinations),
        )
        if failures:
            source["errors"] = failures
        elif not report.destinations:
            run.rows.append({"query": {"origin": home}, "empty_reason": report.empty_reason})
        failed = {row["query"].get("destination") for row in failures}
        for dest in report.destinations:
            candidate = _Candidate(
                dest.origin_airport or home,
                dest.iata,
                run.start,
                ["explore"],
                explore_price=dest.price,
                explore_url=dest.google_flights_url,
                explored_at=_iso_z(report.searched_at),
            )
            metro = metro_of(candidate.origin)
            if metro is not None and metro == metro_of(dest.iata):
                continue
            if candidate.key in candidates:
                candidates[candidate.key].sources.append("explore")
            elif dest.price is not None:
                candidates[candidate.key] = candidate
            elif dest.iata not in failed:
                run.rows.append({"query": candidate.label(), "empty_reason": "not_loaded"})


def _check_live(run: _Run, candidates: Sequence[_Candidate], stored: Sequence[Mapping]) -> None:
    """Shop every candidate day afresh and keep each route's cheapest fare that qualifies."""
    trips = [
        (
            candidate,
            calendar_trip(
                candidate.origin,
                candidate.destination,
                candidate.start + timedelta(days=offset),
                nights=run.nights,
                max_stops=run.filters["max_stops"],
            ),
        )
        for candidate in candidates
        for offset in range(run.days)
    ]
    if not trips:
        return
    run.say(f"deals: checking {len(trips)} fares live")
    run.spent += len(trips)
    report = search_flights(
        [trip for _candidate, trip in trips],
        currency=run.currency,
        progress=run.progress,
        **_VERIFY_OPTIONS,
    )
    run.checked = report.to_dict()
    lows = iter(_prior_lows(report, stored))
    best: dict[tuple, tuple[_Candidate, dict[str, Any]]] = {}
    for (candidate, _trip), row in zip(trips, run.checked["queries"], strict=True):
        if not row.get("offers"):
            run.rows.append(dict(row))
            if "error" in row and row["error"]["code"] != "no_results":
                run.errors.append({"query": row["query"], "error": row["error"]})
            continue
        deal = _deal(row, candidate, report, next(lows))
        if name := _failed_filter(deal, run.filters):
            run.filtered(name, row)
            continue
        run.rows.append(dict(row))
        held = best.get(candidate.key)
        if held is None or deal["price"] < held[1]["price"]:
            best[candidate.key] = (candidate, deal)
    run.found += best.values()


def _validated(
    *,
    explore: bool,
    rss: Sequence[str],
    verify: bool,
    days: int,
    nights: Optional[int],
    query_budget: int,
    seen_days: int,
    filters: Mapping[str, Any],
) -> list[str]:
    for name, value, top in (
        ("query_budget", query_budget, MAX_DATE_WINDOW_DAYS),
        ("days", days, MAX_DATE_WINDOW_DAYS),
        ("nights", 1 if nights is None else nights, 365),
        ("seen_days", seen_days, 365),
    ):
        if type(value) is not int or not 1 <= value <= top:
            raise ValueError(f"{name} must be a whole number from 1 to {top}")
    urls = list(dict.fromkeys(check_feed_url(url) for url in rss))
    if len(urls) > MAX_FEEDS:
        raise ValueError(f"at most {MAX_FEEDS} rss feeds per search")
    if not explore and not urls:
        raise ValueError("name at least one rss feed when explore is off")
    if not verify:
        if not explore:
            raise ValueError("rss candidates are always verified; verify=false needs explore")
        if (
            nights
            or days > 1
            or filters.get("min_below_typical_pct")
            or filters.get("min_drop_pct")
        ):
            raise ValueError(
                "verify=false keeps Explore's one-way fare for the start date only; it cannot "
                "be used with nights, days, min_below_typical_pct or min_drop_pct"
            )
    return urls


@controlled
def search_deals(
    origins: Optional[Sequence[str]] = None,
    *,
    start: Optional[date] = None,
    days: int = 1,
    nights: Optional[int] = None,
    explore: bool = True,
    rss: Sequence[str] = (),
    verify: bool = True,
    currency: Optional[str] = None,
    max_stops: Optional[int] = None,
    min_distance_km: Optional[float] = None,
    exclude_regions: Optional[str | Sequence[str]] = None,
    max_price: Optional[float] = None,
    max_price_per_km: Optional[float] = None,
    min_below_typical_pct: Optional[float] = None,
    min_drop_pct: Optional[float] = None,
    query_budget: int = DEFAULT_QUERY_BUDGET,
    since_last: bool = False,
    seen_days: int = DEFAULT_SEEN_DAYS,
    dry_run: bool = False,
    progress: Optional[Callable[[str], None]] = None,
    deadline_seconds: Optional[float] = None,
) -> dict[str, Any]:
    """Fares from the home airports that meet every named filter, for one adult.

    A named argument wins over the saved profile. ``query_budget`` counts the flight
    queries: Explore's pricing plus the live checks. A route that did not fit is listed
    in ``coverage.unsearched``.
    """
    profile = read_profile()
    values = {
        "max_stops": max_stops,
        "min_distance_km": min_distance_km,
        "exclude_regions": exclude_regions,
        "max_price_per_km": max_price_per_km,
        "min_below_typical_pct": min_below_typical_pct,
    }
    named = check_fields({name: value for name, value in values.items() if value is not None})
    if max_price is not None:
        named["max_price"] = deal_number("max_price", max_price, zero=False)
    if min_drop_pct is not None:
        named["min_drop_pct"] = deal_number("min_drop_pct", min_drop_pct, ceiling=100)
    saved = {k: v for k, v in profile.items() if k not in ("home_airports", "currency")}
    filters = {"max_stops": 1, **saved, **named}
    urls = _validated(
        explore=explore,
        rss=rss,
        verify=verify,
        days=days,
        nights=nights,
        query_budget=query_budget,
        seen_days=seen_days,
        filters=filters,
    )
    homes = parse_origins(origins) if origins else profile.get("home_airports", [])
    if not homes:
        raise ValueError(
            "no origin named and no home airport saved; pass an origin or save one with "
            "viajante profile --home JFK"
        )
    # NYC and JFK together would explore JFK twice.
    homes = [code for code in homes if metro_of(code) not in homes]
    airports = tuple(dict.fromkeys(m for home in homes for m in metro_members(home) or (home,)))
    first = start or default_start(date.today())
    if first < date.today():
        raise ValueError(f"start date is in the past: {first.isoformat()}")
    currency = resolve_trips_currency(
        currency or profile.get("currency"), [_Candidate(code, "", first, []) for code in airports]
    )
    if "max_price_per_km" in saved and "max_price_per_km" not in named:
        if profile["currency"] != currency:
            raise ValueError(
                f"the saved max_price_per_km is in {profile['currency']}, not {currency}; "
                "pass max_price_per_km for this search"
            )
    feed_room = (query_budget // 2 if explore else query_budget) // days if urls else 0
    per_place = len(airports) * (1 + (days if verify else 0))
    if explore and query_budget - feed_room * days < per_place:
        raise ValueError(
            f"query_budget {query_budget} cannot cover {len(airports)} airports over {days} days; "
            f"use at least {per_place * (2 if urls else 1)}, or name fewer airports or days"
        )
    # Unreadable state fails here, before a request is spent.
    seen = _load_seen() if since_last else {}
    history_error = None
    stored: list[dict] = []
    try:
        stored = read_observations()
    except UnreadableStateError as exc:
        if filters.get("min_drop_pct"):
            raise
        history_error = short_reason(exc)

    searched_at = datetime.now(timezone.utc)
    run = _Run(airports, homes, currency, first, days, nights, verify, filters, progress)
    candidates = _from_feeds(run, urls, feed_room)
    if explore:
        left = query_budget - len(candidates) * days
        _from_explore(run, candidates, min(left // per_place, MAX_EXPLORE_TOP))
    to_check = []
    ceilings = {k: v for k, v in filters.items() if k in ("max_price", "max_price_per_km")}
    for candidate in candidates.values():
        explored_only = candidate.sources == ["explore"]
        # Explore priced this exact query, so a fare over a named ceiling needs no second look.
        over = explored_only and days == 1 and not nights
        if over and (name := _failed_filter(candidate.explore_fare, ceilings)):
            run.filtered(name, {"query": candidate.label()})
        elif explored_only and not verify:
            deal = _unverified(candidate, currency)
            run.found.append((candidate, deal))
            run.rows.append({"query": candidate.label(), "offers": [deal]})
        elif run.blocked:
            run.skipped(candidate, "rate_limited")
        else:
            to_check.append(candidate)
    _check_live(run, to_check, stored)

    now = datetime.now(timezone.utc)
    seen = _live(seen, now.strftime(_TIME))
    fresh: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    alerted: dict[str, dict[str, Any]] = {}
    for candidate, deal in sorted(run.found, key=lambda pair: _rank(pair[1])):
        key = _seen_key(run, candidate)
        earlier = seen.get(key)
        if earlier and deal["price"] > earlier["price"] * (1 - REALERT_DROP_PCT / 100):
            before = {"alerted_at": earlier["alerted_at"], "alerted_price": earlier["price"]}
            skipped.append({**deal, **before})
            continue
        fresh.append(deal)
        if deal["verified"]:
            alerted[key] = deal
    seen_state: dict[str, object] = {"since_last": since_last, "written": False}
    if since_last and alerted and not dry_run:
        try:
            _remember(alerted, now, seen_days)
            seen_state["written"] = True
        except OSError as exc:
            seen_state["error"] = short_reason(exc)

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "searched_at": _iso_z(searched_at),
        "currency": currency,
        "origins": homes,
        "start": first.isoformat(),
        "days": days,
        "nights": nights,
        "filters": filters,
        "new_deals": fresh,
        "skipped_seen": skipped,
        "verification_errors": run.errors,
        "coverage": {
            "query_budget": query_budget,
            "queries_used": run.spent,
            "sources": run.sources,
            "filtered_out": run.removed,
            "unsearched": run.unsearched,
        },
        "seen_state": seen_state,
    }
    if history_error is not None:
        payload["history_error"] = history_error
    stamped = stamp_search({"searched_at": payload["searched_at"], "queries": run.rows})
    payload.update({key: stamped[key] for key in ENVELOPE_KEYS})
    # The checked rows go to the ledger too, so recheck_offer accepts a deal's evidence_id.
    record({**payload, "verification": run.checked}, cancelled=check_cancelled)
    return payload
