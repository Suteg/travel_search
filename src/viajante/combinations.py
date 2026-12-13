"""Exact top-k separate-ticket paths over ordered pools of observed one-way offers."""

from __future__ import annotations

import heapq
import math
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import islice
from typing import Mapping, Optional, Sequence

from viajante.airports import airport_geo
from viajante.evidence import search_snapshot
from viajante.temporal import segment_instant

MAX_LEGS = 6
MAX_OFFERS = 100
MAX_TOP = 50


@dataclass(frozen=True)
class _Ticket:
    index: int
    evidence_id: str
    price: Decimal
    departure: datetime
    arrival: datetime
    retrieved_at: str
    needs_bag_verify: bool


def _instant(segment: dict, end: str, airport: str) -> Optional[datetime]:
    field = end + "_timezone"
    if not segment.get(field):
        geo = airport_geo(airport)
        if geo is None:
            return None
        segment = {**segment, field: geo[0]}
    return segment_instant(segment, end)


def _ticket(index: int, query: dict, offer: dict, currency: str) -> Optional[_Ticket]:
    price = offer.get("price")
    if isinstance(price, bool) or not isinstance(price, (int, float)):
        return None
    if not math.isfinite(price) or price <= 0:
        return None
    proof = offer.get("evidence")
    if not isinstance(proof, dict) or proof.get("source") != "google_flights":
        return None
    if proof.get("currency") != currency or proof.get("query") != query:
        return None
    if not proof.get("evidence_id") or not proof.get("retrieved_at"):
        return None
    legs = offer.get("legs")
    if not isinstance(legs, list) or len(legs) != 1 or not legs[0].get("segments"):
        return None
    segments = legs[0]["segments"]
    if segments[0].get("departure_date") != query["departure_date"]:
        return None
    airport = query["origin"]
    first = previous = None
    for segment in segments:
        destination = segment.get("destination")
        if not destination or segment.get("origin") != airport:
            return None
        dep = _instant(segment, "departure", airport)
        arr = _instant(segment, "arrival", destination)
        if dep is None or arr is None or dep >= arr or (previous and dep < previous):
            return None
        first = first or dep
        airport, previous = destination, arr
    if not first or not previous or airport != query["destination"]:
        return None
    return _Ticket(
        index,
        proof["evidence_id"],
        Decimal(str(price)),
        first,
        previous,
        proof["retrieved_at"],
        offer["needs_bag_verify"],
    )


def _pool(ref: Mapping[str, object]) -> tuple[dict, str, dict, list, bool]:
    if not isinstance(ref, Mapping) or set(ref) - {"result_id", "query_index"}:
        raise ValueError("each leg accepts only result_id and query_index")
    token = ref.get("result_id")
    if not isinstance(token, str) or not token:
        raise ValueError("each leg requires a search_flights result_id")
    result = search_snapshot(token, "search_flights_tool")
    rows = result.get("queries")
    if not isinstance(rows, list) or not rows:
        raise ValueError("result_id has no flight queries")
    index = ref.get("query_index", 0 if len(rows) == 1 else None)
    if type(index) is not int or not 0 <= index < len(rows):
        raise ValueError("query_index must select one zero-based query in result_id")
    row = rows[index]
    query = {key: value for key, value in row["query"].items() if key != "google_flights_url"}
    if query.get("trip") != "one-way" or row.get("status") != "ok" or not row.get("offers"):
        raise ValueError("each leg must select a priced one-way search_flights query")
    if len(row["offers"]) > MAX_OFFERS:
        raise ValueError(f"each leg accepts at most {MAX_OFFERS} returned offers")
    currency = result.get("currency")
    if not isinstance(currency, str) or not currency:
        raise ValueError("each leg requires a proven currency")
    reference = {"result_id": token, "query_index": index}
    return reference, currency, query, row["offers"], result.get("completeness") != "complete"


# A suffix can only see the last ticket's arrival. Keeping the cheapest k
# prefixes per last ticket is exact, even when the full product is enormous.
_Path = tuple[Decimal, tuple[int, ...]]


def _paths(
    pools: list[list[_Ticket]],
    minimum: int,
    maximum: Optional[int],
    top: int,
) -> tuple[int, list[_Path]]:
    if not all(pools):
        return 0, []
    counts = [1] * len(pools[0])
    best: list[list[_Path]] = [[(ticket.price, (i,))] for i, ticket in enumerate(pools[0])]
    unit = timedelta(microseconds=1)
    for early, late in zip(pools, pools[1:], strict=False):
        # A connection window is a contiguous slice of sorted arrivals. Equal
        # slices have identical counts and cheapest prefixes for every departure.
        origin = early[0].arrival
        order = sorted(range(len(early)), key=lambda i: early[i].arrival)
        arrivals = [(early[i].arrival - origin) // unit for i in order]
        windows: dict[tuple[int, int], tuple[int, list[_Path]]] = {}
        next_counts = []
        next_best = []
        for j, ticket in enumerate(late):
            departure = (ticket.departure - origin) // unit
            left = 0 if maximum is None else bisect_left(arrivals, departure - maximum * 60_000_000)
            right = bisect_right(arrivals, departure - minimum * 60_000_000)
            if (left, right) not in windows:
                valid = order[left:right]
                cheapest = heapq.merge(*(best[i] for i in valid if counts[i]))
                windows[left, right] = sum(counts[i] for i in valid), list(islice(cheapest, top))
            count, prefixes = windows[left, right]
            next_counts.append(count)
            next_best.append([(cost + ticket.price, path + (j,)) for cost, path in prefixes])
        counts, best = next_counts, next_best
    return sum(counts), list(islice(heapq.merge(*best), top))


def combine(
    legs: Sequence[Mapping[str, object]], minimum: int, maximum: Optional[int], top: int
) -> tuple[dict, bool]:
    if not 2 <= len(legs) <= MAX_LEGS:
        raise ValueError(f"legs must contain 2 to {MAX_LEGS} ordered references")
    if type(minimum) is not int or minimum < 0:
        raise ValueError("min_connection_minutes must be a non-negative integer")
    if maximum is not None and (type(maximum) is not int or maximum < minimum):
        raise ValueError(
            "max_connection_minutes must be an integer at least min_connection_minutes"
        )
    if type(top) is not int or not 1 <= top <= MAX_TOP:
        raise ValueError(f"top must be an integer from 1 to {MAX_TOP}")
    pools = []
    inputs = []
    rejected: Counter[str] = Counter()
    party = currency = previous = None
    partial = False
    for leg in legs:
        reference, code, query, offers, incomplete = _pool(leg)
        occupancy = tuple(
            query.get(k, 0) for k in ("adults", "children", "infants_in_seat", "infants_on_lap")
        )
        if currency is not None and code != currency:
            raise ValueError("all legs must have the same currency")
        if party is not None and party != occupancy:
            raise ValueError("all legs must have the same passenger counts")
        if previous is not None and previous != query["origin"]:
            raise ValueError("successive legs must meet at the same airport")
        party, currency, previous = occupancy, code, query["destination"]
        partial |= incomplete
        pool = []
        seen = set()
        for index, offer in enumerate(offers):
            ticket = _ticket(index, query, offer, code)
            if ticket is None:
                rejected["evidence_unproven"] += 1
                partial = True
            elif ticket.evidence_id in seen:
                rejected["duplicate"] += 1
            else:
                seen.add(ticket.evidence_id)
                pool.append(ticket)
        inputs.append(
            {
                **reference,
                "origin": query["origin"],
                "destination": query["destination"],
                "departure_date": query["departure_date"],
                "offers": len(offers),
                "eligible": len(pool),
            }
        )
        pools.append(pool)
    count, paths = _paths(pools, minimum, maximum, top)
    itineraries = []
    for total, path in paths:
        tickets = [pool[i] for pool, i in zip(pools, path, strict=True)]
        itineraries.append(
            {
                "split_ticket": True,
                "connection_protected": False,
                "currency": currency,
                "total": float(total),
                "connection_minutes": [
                    int((b.departure - a.arrival).total_seconds() // 60)
                    for a, b in zip(tickets, tickets[1:], strict=False)
                ],
                "parts": [
                    {
                        "offer_index": t.index,
                        "evidence_id": t.evidence_id,
                        "price": float(t.price),
                        "retrieved_at": t.retrieved_at,
                        "needs_bag_verify": t.needs_bag_verify,
                    }
                    for t in tickets
                ],
            }
        )
    return {
        "legs": inputs,
        "currency": currency,
        "min_connection_minutes": minimum,
        "max_connection_minutes": maximum,
        "rejected_offers": dict(rejected),
        "eligible_combinations": math.prod(map(len, pools)),
        "feasible_combinations": count,
        "itineraries": itineraries,
    }, partial
