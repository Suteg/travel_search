"""Evidence for a selected hotel finalist. Room quotes stay a separate provider answer."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone
from typing import Mapping, Optional

from viajante.airports import (
    airport_geo,
    canonical_city_name,
    city_name_forms,
    great_circle_km,
    lookup_airports,
    metro_of,
)
from viajante.envelope import ENVELOPE_KEYS, stamp_local, stamp_search
from viajante.skiplagged_hotels import (
    _SUBDIVISION,
    _country_for_city,
    _matched_regions,
    _normalized_name,
    search_hotel_rooms,
)

# ponytail: airports within 100 km (the metro table's radius) are one place.
# Homonyms farther apart stay separate. Upgrade: subdivision codes.
_PLACE_KM = 100.0
# Same property, not merely the same city. Coordinate rounding stays inside this.
_PROPERTY_KM = 2.0
_UNAMBIGUOUS_CITY = (
    "room rates require an unambiguous city; "
    "use City, an ISO country (Paris, FR), or an English name (Paris, France)"
)


def _payload(report):
    return dict(report.to_dict()) if hasattr(report, "to_dict") else deepcopy(dict(report))


def _selected(report, query_index, offer_index):
    payload = _payload(report)
    for index in (query_index, offer_index):
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise ValueError("query and offer indices must be non-negative integers")
    try:
        result = payload["queries"][query_index]
        offer = result["offers"][offer_index]
    except (IndexError, KeyError, TypeError) as exc:
        raise ValueError("selected query or offer is missing") from exc
    return payload, result, offer


def _quote(payload, result, offer):
    provider = payload.get("provider")
    quote = {
        "provider": provider if isinstance(provider, str) and provider.strip() else None,
        "currency": payload.get("currency"),
        "searched_at": payload.get("searched_at"),
        "query": result["query"],
        "offer": offer,
        **{
            key: payload[key]
            for key in ("price_basis", "fetch_backend", "viajante_version")
            if key in payload
        },
        **{
            key: result[key]
            for key in ("applied", "resolved_place", "place_bounds")
            if key in result
        },
    }
    return deepcopy(quote)


def _age(payload, now):
    value = payload.get("searched_at")
    if not isinstance(value, str):
        return None
    try:
        then = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    current = now or datetime.now(timezone.utc)
    return max(0, int((_as_utc(current) - _as_utc(then)).total_seconds()))


def _as_utc(value: datetime) -> datetime:
    """A naive time is UTC, as the search reports are stamped."""
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


def _point(value) -> Optional[tuple[float, float]]:
    if not isinstance(value, dict):
        return None
    lat, lng = value.get("latitude"), value.get("longitude")
    if isinstance(lat, bool) or isinstance(lng, bool):
        return None
    if not isinstance(lat, (int, float)) or not isinstance(lng, (int, float)):
        return None
    return float(lat), float(lng)


def _places(hits) -> list[list[int]]:
    parent = list(range(len(hits)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    geos = []
    metros = []
    for airport in hits:
        geo = airport_geo(airport.iata)
        geos.append((geo[1], geo[2]) if geo else None)
        metros.append(metro_of(airport.iata))
    for left in range(len(hits)):
        for right in range(left + 1, len(hits)):
            same_metro = metros[left] and metros[left] == metros[right]
            close = False
            left_geo, right_geo = geos[left], geos[right]
            if left_geo and right_geo:
                close = great_circle_km(left_geo, right_geo) <= _PLACE_KM
            if same_metro or close:
                parent[find(left)] = find(right)
    groups: dict[int, list[int]] = {}
    for index in range(len(hits)):
        groups.setdefault(find(index), []).append(index)
    return list(groups.values())


def _near_places(hits, groups, point: tuple[float, float]) -> list[list[int]]:
    chosen = []
    for group in groups:
        close = False
        for index in group:
            geo = airport_geo(hits[index].iata)
            if geo and great_circle_km(point, geo[1:]) <= _PLACE_KM:
                close = True
                break
        if close:
            chosen.append(group)
    return chosen


def _city_label(value: str) -> str:
    parts = value.split(",", 1)
    city = _normalized_name(canonical_city_name(parts[0]))
    return city if len(parts) == 1 else f"{city}, {parts[1].strip().casefold()}"


def _catalogue_hits(city: str) -> list:
    accepted = set(city_name_forms(city))
    seen = set()
    hits = []
    for airport in lookup_airports(city, limit=100):
        if airport.iata in seen:
            continue
        if canonical_city_name(airport.city) not in accepted:
            continue
        seen.add(airport.iata)
        hits.append(airport)
    return hits


def _named_subdivision(suffix: str) -> bool:
    return any(phrase in _SUBDIVISION for phrase, _codes in _matched_regions(suffix))


def _city_decision(result, offer):
    """One catalogue place, or the offer's own coordinates. Otherwise inconclusive."""
    location = result["query"]["location"].strip()
    parts = [part.strip() for part in location.split(",")]
    if len(parts) > 2 or not parts[0]:
        return None, _UNAMBIGUOUS_CITY
    city = parts[0]
    hits = _catalogue_hits(city)
    country = (
        _country_for_city(parts[1], {airport.country for airport in hits})
        if len(parts) == 2
        else None
    )
    if len(parts) == 2 and country is None:
        return None, _UNAMBIGUOUS_CITY
    if country is not None:
        hits = [airport for airport in hits if airport.country == country]
    if not hits:
        return None, _UNAMBIGUOUS_CITY
    groups = _places(hits)
    point = _point(offer)
    if len(groups) == 1:
        resolved = result.get("resolved_place")
        if resolved and _city_label(resolved) not in (_city_label(city), _city_label(location)):
            return None, "resolved place differs from the named city; room-rate city is unproven"
        return f"{hits[0].city}, {country}" if country else hits[0].city, point
    if point and len(_near_places(hits, groups, point)) == 1:
        return location, point
    if len(parts) == 2 and _named_subdivision(parts[1]):
        return location, point
    names = ", ".join(sorted({hits[group[0]].iata for group in groups}))
    return None, (
        f"{city} matches more than one place ({names}); "
        "room rates need one place, or the original hotel's coordinates or id"
    )


def _require_bool(room_rates) -> None:
    if not isinstance(room_rates, bool):
        raise ValueError("room_rates must be a boolean")


def _lift(detail: dict, stamped: dict) -> dict:
    for key in ENVELOPE_KEYS:
        detail[key] = stamped[key]
    return detail


def _echo(rooms) -> str:
    """A confident match needs every party and date field the provider echoed."""
    missing = (
        rooms.answered_adults is None
        or rooms.answered_rooms is None
        or rooms.answered_check_in is None
        or rooms.answered_check_out is None
    )
    return "unknown" if missing else "matched"


def _accept_quotes(detail: dict, quotes: dict, rooms) -> dict:
    echo = _echo(rooms)
    detail["room_quotes"] = quotes
    detail["echo"] = echo
    _lift(detail, stamp_search(dict(quotes)))
    if echo == "unknown" and detail["status"] == "ok" and detail["completeness"] == "complete":
        detail["completeness"] = "partial"
    return detail


def _filtered(detail: dict, code: str) -> dict:
    return stamp_local(detail, status="no_results", error_code=code, empty_reason="filtered_out")


def _party_flags(query, rooms) -> dict[str, object]:
    flags: dict[str, object] = {}
    answered = {
        "adults": rooms.answered_adults,
        "rooms": rooms.answered_rooms,
        "check_in": rooms.answered_check_in.isoformat() if rooms.answered_check_in else None,
        "check_out": rooms.answered_check_out.isoformat() if rooms.answered_check_out else None,
    }
    occupancy = (
        rooms.answered_adults is not None and rooms.answered_adults != query["adults"]
    ) or (rooms.answered_rooms is not None and rooms.answered_rooms != query["rooms"])
    dates = (
        rooms.answered_check_in is not None
        and rooms.answered_check_in.isoformat() != query["check_in"]
    ) or (
        rooms.answered_check_out is not None
        and rooms.answered_check_out.isoformat() != query["check_out"]
    )
    if occupancy:
        flags["occupancy_mismatch"] = True
    if dates:
        flags["dates_mismatch"] = True
    if flags:
        flags["provider_answer"] = {
            key: value for key, value in answered.items() if value is not None
        }
    return flags


def get_hotel_details(
    report,
    query_index: int,
    offer_index: int,
    *,
    room_rates: bool = False,
    now: Optional[datetime] = None,
) -> dict[str, object]:
    """Read a hotel finalist. Optional Skiplagged room rates are a separate USD answer."""
    _require_bool(room_rates)
    payload, result, offer = _selected(report, query_index, offer_index)
    detail: dict[str, object] = {
        "original_quote": _quote(payload, result, offer),
        "age_seconds": _age(payload, now),
        "room_quotes": None,
        "limits": [
            "original terms apply only to the original quote",
            "unknown occupancy does not prove a party total",
            "unit conflicts remain unresolved",
            "missing cancellation deadlines remain unknown",
            "room rates do not prove combined capacity across rooms",
        ],
    }
    if not room_rates:
        return stamp_local(detail)
    query = result["query"]
    if query.get("child_ages"):
        detail["room_rates_status"] = "inconclusive"
        detail["reason"] = (
            "Skiplagged room rates price adults only; they cannot quote this party's children"
        )
        return stamp_local(detail, partial=True, error_code="child_ages_unsupported")
    if date.fromisoformat(query["check_in"]) < date.today():
        raise ValueError(f"check-in date is in the past: {query['check_in']}")
    owned_id = offer.get("provider_id") if payload.get("fetch_backend") == "skiplagged" else None
    anchor = None
    expected_city = None
    expected_country = None
    if owned_id is not None:
        try:
            hotel_id = int(owned_id)
        except (TypeError, ValueError):
            detail["room_rates_status"] = "inconclusive"
            detail["reason"] = "Skiplagged finalist has no usable provider id"
            return stamp_local(detail, partial=True, error_code="no_provider_id")
        named: Mapping[str, str] = {}
    else:
        hotel_id = None
        location, anchor = _city_decision(result, offer)
        if location is None:
            detail["room_rates_status"] = "inconclusive"
            detail["reason"] = anchor
            return stamp_local(detail, partial=True, error_code="ambiguous_city")
        named = {"hotel_name": offer["title"], "city": location}
        location_parts = location.split(",", 1)
        expected_city = location_parts[0].strip()
        if len(location_parts) == 2 and len(location_parts[1].strip()) == 2:
            expected_country = location_parts[1].strip().upper()
    rooms = search_hotel_rooms(
        hotel_id,
        date.fromisoformat(query["check_in"]),
        date.fromisoformat(query["check_out"]),
        adults=query["adults"],
        rooms=query["rooms"],
        **named,
    )
    quotes = dict(rooms.to_dict())
    if rooms.error is not None:
        detail["room_quotes"] = quotes
        return _lift(detail, stamp_search(dict(quotes)))
    flags = _party_flags(query, rooms)
    if flags:
        detail.update(flags)
        code = "occupancy_mismatch" if flags.get("occupancy_mismatch") else "dates_mismatch"
        return _filtered(detail, code)
    if rooms.name is not None and (
        not _normalized_name(offer["title"])
        or _normalized_name(rooms.name) != _normalized_name(offer["title"])
    ):
        detail["room_rates_status"] = "inconclusive"
        detail["reason"] = "room quote name differs from the selected hotel"
        return _filtered(detail, "property_mismatch")
    if expected_city is not None:
        if rooms.city is not None:
            city_parts = rooms.city.split(",", 1)
            quoted_city = city_parts[0].strip()
            quoted_country = (
                city_parts[1].strip().upper()
                if len(city_parts) == 2 and len(city_parts[1].strip()) == 2
                else None
            )
            city_mismatch = _normalized_name(canonical_city_name(quoted_city)) != _normalized_name(
                canonical_city_name(expected_city)
            )
            country_mismatch = bool(
                expected_country and quoted_country and expected_country != quoted_country
            )
            if city_mismatch or country_mismatch:
                detail["room_rates_status"] = "inconclusive"
                detail["reason"] = "room quote city differs from the selected hotel's searched city"
                return _filtered(detail, "property_mismatch")
    if anchor is not None:
        quoted = _point(quotes)
        if quoted is None or great_circle_km(anchor, quoted) > _PROPERTY_KM:
            detail["room_rates_status"] = "inconclusive"
            detail["reason"] = (
                "room quote coordinates do not match the original hotel; not a quote for that stay"
            )
            return _filtered(detail, "property_mismatch")
    return _accept_quotes(detail, quotes, rooms)
