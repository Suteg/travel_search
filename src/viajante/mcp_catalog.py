"""One primary intent per public tool, shared by discovery and focused help."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Use:
    intent: str
    template: dict
    alternatives: tuple[str, ...] = ()


# Templates show the argument shapes. Dates, identifiers and prices must come
# from the caller or evidence, never from a previous user's search.
_PAIR = "<origin>-<destination>"
_DAY = _PAIR + ":<date>"
_STAY = {"location": "<place>", "check_in": "<date>", "check_out": "<later_date>"}
_ROSTER = {"<date>": ["<person>"]}
_PICK = {"evidence_id": "<offer.evidence.evidence_id>"}

USES = {
    "lookup_airports": Use("Resolve a city or IATA code to airports.", {"query": "<city>"}),
    "search_explore": Use(
        "Discover destinations when only the origin is known.",
        {"origin": "<origin>", "start": "<date>"},
        ("lookup_airports", "search_flights", "search_deals"),
    ),
    "search_deals": Use(
        "Find low fares from the home airports, check each live and report new ones.",
        {"origins": ["<origin>"], "min_distance_km": "<km>"},
        ("search_explore", "manage_profile", "watch_price"),
    ),
    "manage_profile": Use(
        "Read or save the home airports and deal filters.",
        {"home_airports": ["<origin>"], "currency": "<currency>"},
        ("search_deals",),
    ),
    "search_dates": Use(
        "Get a fare calendar for a fixed route and explicit date range.",
        {"route": _PAIR, "start": "<date>", "end": "<last_date>"},
        ("search_flex", "search_flights"),
    ),
    "search_flex": Use(
        "Shop the lowest priced day within ±N days of a target date.",
        {"route": _PAIR, "around": "<date>", "flex": 2},
        ("search_dates", "search_flights"),
    ),
    "search_flights": Use(
        "Get flight offers for named routes and travel dates.",
        {"routes": [_DAY]},
        ("search_dates", "search_flex", "search_explore", "search_trip"),
    ),
    "search_trip": Use(
        "Shop flights and one hotel together for a trip total.",
        {"routes": [_PAIR + ":<date>:<later_date>"], "trip": "rt", "location": "<place>"},
        ("search_flights", "search_hotels"),
    ),
    "search_split_tickets": Use(
        "Shop new separate tickets and compare the packaged route.",
        {"route": _DAY},
        ("combine_flights", "search_flights"),
    ),
    "combine_flights": Use(
        "Join existing one-way offer pools locally into unprotected tickets.",
        {"legs": [{"result_id": "<first_result_id>"}, {"result_id": "<second_result_id>"}]},
        ("search_split_tickets", "validate_itinerary"),
    ),
    "search_hidden_city": Use(
        "Check hidden-city fares only on explicit request.",
        {"route": _PAIR, "departure": "<date>"},
        ("search_flights",),
    ),
    "validate_itinerary": Use(
        "Check selected flights against itinerary constraints offline.",
        {"legs": [_PICK], "constraints": {"chronological": True}},
        ("recheck_offer", "verify_answer", "combine_flights"),
    ),
    "recheck_offer": Use(
        "Refresh one previous flight offer with a fresh provider search.",
        {"offer": _PICK},
        ("validate_itinerary", "search_flights", "watch_price"),
    ),
    "search_hotels": Use(
        "Find properties and total stay prices for one or more stays.",
        {**_STAY, "currency": "<currency>"},
        ("get_hotel_details", "search_hotel_rooms", "search_trip"),
    ),
    "get_hotel_details": Use(
        "Inspect a returned hotel by selection_id and optionally check room rates.",
        {"selection_id": "<offer.selection_id>"},
        ("search_hotel_rooms", "search_hotels"),
    ),
    "search_hotel_rooms": Use(
        "Fetch room rates directly by hotel name and city or Skiplagged ID.",
        {
            "hotel_name": "<property>",
            "city": "<place>",
            "check_in": "<date>",
            "check_out": "<later_date>",
        },
        ("get_hotel_details", "search_hotels"),
    ),
    "plan_stay_blocks": Use(
        "Group consecutive nights by who sleeps there.",
        {"roster": _ROSTER},
        ("split_stay_costs", "search_hotels"),
    ),
    "split_stay_costs": Use(
        "Allocate known stay totals among occupants.",
        {
            "stays": [
                {
                    "name": "<property>",
                    "check_in": "<date>",
                    "check_out": "<later_date>",
                    "total": "<amount>",
                }
            ],
            "roster": _ROSTER,
            "currency": "<currency>",
        },
        ("plan_stay_blocks",),
    ),
    "lookup_transfers": Use(
        "Find card transfer paths for a program and points target.",
        {"program": "<program>", "points": "<points>"},
        ("compare_awards",),
    ),
    "compare_awards": Use(
        "Compare an existing award quote with a cash fare.",
        {
            "offer": {
                "origin": "<origin>",
                "destination": "<destination>",
                "departure_date": "<date>",
                "program": "<program>",
                "points": "<points>",
                "currency": "<currency>",
                "taxes": "<taxes>",
            },
            "cash_price": "<amount>",
            "currency": "<currency>",
        },
        ("lookup_transfers",),
    ),
    "price_history": Use(
        "Read recorded price trends or drops across observations.",
        {"route": _PAIR},
        ("get_travel_memory", "watch_price"),
    ),
    "get_travel_memory": Use(
        "Read a historical watch snapshot without refreshing prices.",
        {"name": "<watch_name>"},
        ("price_history", "watch_price"),
    ),
    "watch_price": Use(
        "Save or rerun a named search and record fresh prices.",
        {"name": "<watch_name>", "kind": "flight", "params": {"routes": [_DAY]}},
        ("price_history", "get_travel_memory", "recheck_offer"),
    ),
    "verify_answer": Use(
        "Check the claims in a draft reply against this process's evidence.",
        {"answer": "<draft>"},
        ("validate_itinerary",),
    ),
    "get_runtime_info": Use("Identify the running package, Python and hotel schema versions.", {}),
    "get_guide": Use("Choose a tool or look up a call template.", {"topic": "choose"}),
}


# Other valid forms stay off the always-loaded tool list.
_VARIANTS = {
    "search_flights": {
        "round_trip": {"routes": [_PAIR + ":<date>:<later_date>"], "trip": "rt"},
        "keep_date_with_calendar": {"routes": [_DAY], "nearby_days": 2},
        "bounded_sample": {"routes": [_DAY], "query_budget": 3, "adaptive_days": 3},
        "start_replay": {"routes": [_DAY], "incremental": True},
        "changes": {"routes": [_DAY], "since_result": "<result_id>"},
    },
    "search_dates": {"round_trip": {**USES["search_dates"].template, "nights": 3}},
    "search_explore": {"month": {"origin": "<origin>", "month": "<month>"}},
    "search_deals": {
        "new_since_last_run": {"since_last": True},
        "round_trips_below_typical": {"nights": 7, "min_below_typical_pct": 10},
        "feed_only": {"explore": False, "rss": ["<feed_url>"]},
    },
    "manage_profile": {"read": {}, "clear": {"clear": ["max_price_per_km"]}},
    "search_split_tickets": {"mixed_one_ways": {"route": _DAY + ":<later_date>", "trip": "rt"}},
    "combine_flights": {
        "batch": {"legs": [{"result_id": "<result_id>", "query_index": i} for i in range(2)]}
    },
    "search_hotels": {"batch": {"stays": [_STAY], "currency": "<currency>"}},
    "get_hotel_details": {
        "check_rates": {**USES["get_hotel_details"].template, "room_rates": True}
    },
    "search_hotel_rooms": {
        "by_id": {"hotel_id": "<provider_id>", "check_in": "<date>", "check_out": "<later_date>"}
    },
    "price_history": {"drops": {"min_drop_percent": 0, "drop_basis": "prior_low"}},
    "watch_price": {
        "list": {},
        "run": {"name": "<watch_name>"},
        "run_and_remember": {"name": "<watch_name>", "remember_hours": 6},
    },
    "get_travel_memory": {"list": {}},
}


def tool_index() -> str:
    return "\n".join(f"- {name} — {use.intent}" for name, use in USES.items())


def focused_help(topic: Optional[str], full: str, descriptions: dict[str, str]) -> dict:
    if topic is None:
        return {"guide": full}
    if topic == "choose":
        return {"guide": tool_index()}
    use = USES.get(topic)
    if use is None:
        raise ValueError("topic must be 'choose' or an exact tool name from tools/list")
    guide = descriptions[topic]
    if use.template:
        guide += (
            "\nReplace <...> with known inputs. Use ISO dates, IATA airports and numbers for "
            "amounts, points and hotel_id. Ask for missing facts."
        )
    return {
        "guide": guide,
        "tool": topic,
        "argument_template": deepcopy(use.template),
        **({"variants": deepcopy(_VARIANTS[topic])} if topic in _VARIANTS else {}),
        "alternatives": {other: USES[other].intent for other in use.alternatives},
    }


def matching_alternative(
    name: str, keys: set[str], declared: dict[str, frozenset[str]]
) -> Optional[str]:
    """Hint only for one unambiguous neighbouring call. Never run or drop anything."""
    matches = [
        candidate
        for candidate in USES[name].alternatives
        if candidate
        not in {
            "watch_price",
            "search_hidden_city",
            "search_split_tickets",
            "search_deals",
            "manage_profile",
        }
        and keys <= declared[candidate]
        and _distinct_shape(candidate, keys)
    ]
    return matches[0] if len(matches) == 1 else None


# A date or a name alone is ambiguous. Only distinctive sets of argument
# names qualify, and each set must still fit the target handler's signature.
_DISTINCT_INPUTS = {
    "search_dates": ({"route", "start", "end"},),
    "search_flex": ({"route", "around", "flex"},),
    "search_explore": ({"origin", "start"}, {"origin", "month"}),
    "search_flights": ({"routes"},),
    "search_trip": ({"routes", "location"},),
    "search_hotels": ({"location", "check_in", "check_out"}, {"stays"}),
    "get_hotel_details": ({"selection_id"},),
    "search_hotel_rooms": (
        {"hotel_id", "check_in", "check_out"},
        {"hotel_name", "city", "check_in", "check_out"},
    ),
    "combine_flights": ({"legs", "min_connection_minutes"}, {"legs", "max_connection_minutes"}),
    "validate_itinerary": ({"legs", "constraints"},),
    "verify_answer": ({"answer"},),
    "lookup_airports": ({"query"},),
    "lookup_transfers": ({"program", "points"},),
    "compare_awards": ({"offer", "cash_price"},),
    "split_stay_costs": ({"roster", "stays", "currency"},),
    "price_history": ({"query_key"}, {"min_drop_percent"}),
}


def _distinct_shape(candidate: str, keys: set[str]) -> bool:
    # Ignore shared options but reject mixed modes, even if one is complete
    # (e.g. hotel_id with a city, or stays with a single check_in).
    shapes = _DISTINCT_INPUTS.get(candidate, ())
    if candidate in {"search_hotels", "search_explore", "search_hotel_rooms"}:
        return (keys & set().union(*shapes)) in shapes
    return any(shape <= keys for shape in shapes)
