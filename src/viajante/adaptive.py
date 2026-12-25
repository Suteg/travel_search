"""Allocate a finite one-way query budget without estimating any unpriced day."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Callable, Optional, Sequence

from viajante.control import current_control
from viajante.dates import MAX_DATE_WINDOW_DAYS, MAX_FLEX_DAYS, flex_window
from viajante.models import (
    FlightQuery,
    QueryFailure,
    QuerySuccess,
    SearchErrorCode,
    SearchReport,
    Trip,
)

MAX_CANDIDATES = 1024


def budget_candidates(
    trips: Sequence[Trip], budget: Optional[int], days: int, fetch: str, nearby_days: int
) -> tuple[FlightQuery, ...]:
    if type(days) is not int or not 0 <= days <= MAX_FLEX_DAYS:
        raise ValueError(f"adaptive_days must be an integer from 0 to {MAX_FLEX_DAYS}")
    if budget is None:
        if days:
            raise ValueError("adaptive_days requires query_budget")
        return ()
    if type(budget) is not int or not 1 <= budget <= MAX_DATE_WINDOW_DAYS:
        raise ValueError(f"query_budget must be an integer from 1 to {MAX_DATE_WINDOW_DAYS}")
    if fetch in ("detail", "browser") or nearby_days:
        raise ValueError("query_budget requires public flights and nearby_days=0")
    unique: dict[FlightQuery, FlightQuery] = {}
    for trip in trips:
        if not isinstance(trip, FlightQuery):
            raise ValueError("query_budget requires one-way routes")
        center = trip.departure_date.toordinal()
        if days:
            start, end = flex_window(trip.departure_date, days)
            ordinals = sorted(
                range(start.toordinal(), end.toordinal() + 1), key=lambda d: abs(d - center)
            )
        else:
            ordinals = [center]
        for ordinal in ordinals:
            item = replace(trip, departure_date=date.fromordinal(ordinal))
            unique.setdefault(replace(item, nearby_label=None), item)
            if len(unique) > MAX_CANDIDATES:
                raise ValueError(f"query_budget accepts at most {MAX_CANDIDATES} candidate queries")
    return tuple(unique.values())


def _seeds(candidates: Sequence[FlightQuery]) -> list[FlightQuery]:
    """Visit a new destination before a second origin for a destination already sampled."""
    pairs: dict[tuple[str, str], FlightQuery] = {}
    for trip in candidates:
        pairs.setdefault((trip.origin, trip.destination), trip)
    seen: set[str] = set()
    first: list[FlightQuery] = []
    rest: list[FlightQuery] = []
    for query in pairs.values():
        (rest if query.destination in seen else first).append(query)
        seen.add(query.destination)
    return first + rest


def _followups(
    remaining: Sequence[FlightQuery],
    report: SearchReport,
) -> list[FlightQuery]:
    # Only returned eligible offers determine the order. The closest date on
    # each route comes first, then a second pass in the same fare order.
    prices: dict[tuple[str, str], tuple[float, date]] = {}
    for row in report.queries:
        if isinstance(row, QuerySuccess) and row.offers and not row.page_errors:
            query = row.query
            if isinstance(query, FlightQuery):
                prices[query.origin, query.destination] = (
                    min(offer.price for offer in row.offers),
                    query.departure_date,
                )
    groups: dict[tuple[str, str], list[FlightQuery]] = {}
    for item in remaining:
        groups.setdefault((item.origin, item.destination), []).append(item)
    ordered: list[tuple[int, float, int, FlightQuery]] = []
    for index, (pair, group) in enumerate(groups.items()):
        if pair in prices:
            price, day = prices[pair]
            group.sort(key=lambda query: abs((query.departure_date - day).days))
        else:
            price = float("inf")
        ordered.extend((rank, price, index, query) for rank, query in enumerate(group))
    return [item[-1] for item in sorted(ordered, key=lambda item: item[:3])]


def run_budgeted(
    candidates: Sequence[FlightQuery],
    budget: int,
    run: Callable[[Sequence[Trip]], SearchReport],
) -> SearchReport:
    """At most two waves on the same client, lock, deadline and cooldown."""
    limit = min(budget, len(candidates))
    initial = _seeds(candidates)[:limit]
    if limit == len(candidates):
        initial = list(candidates)
    first = run(initial)
    done = set(initial)
    rest = [item for item in candidates if item not in done]
    report = first
    control = current_control()

    def stopped(result: SearchReport) -> Optional[str]:
        if (control and control.cut) or (
            result.coverage and result.coverage.stopping_reason == "deadline"
        ):
            return "deadline"
        if any(
            isinstance(row, QueryFailure) and row.error.code == SearchErrorCode.BLOCKED
            for row in result.queries
        ):
            return "blocked"
        return None

    if len(done) < limit and not stopped(first):
        following = _followups(rest, first)[: limit - len(done)]
        second = run(following)
        done.update(following)
        report = replace(second, queries=first.queries + second.queries, coverage=None)
    coverage = report.coverage
    assert coverage is not None
    missing = [trip for trip in candidates if trip not in done]
    reason = stopped(report) or ("query_budget" if missing else coverage.stopping_reason)
    scope = {
        "kind": "adaptive_one_way",
        "size": len(candidates),
        "query_budget": budget,
        "used": len(done),
        "initial_queries": len(initial),
        "unsearched_queries": [
            {
                "origin": item.origin,
                "destination": item.destination,
                "departure_date": item.departure_date.isoformat(),
                "empty_reason": "not_loaded",
            }
            for item in missing
        ],
    }
    return replace(
        report,
        coverage=replace(
            coverage,
            scope=scope,
            strategy="heuristic" if missing else "finite",
            stopping_reason=reason,
            complete=coverage.complete and not missing and reason == "completed_scope",
            unsearched=f"{len(missing)} candidate queries not attempted"
            if missing
            else coverage.unsearched,
        ),
    )
