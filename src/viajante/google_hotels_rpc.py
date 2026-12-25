"""Owned Google Hotels AtySUc encode and compact parse."""

from __future__ import annotations

import json
import re
from typing import Any, Optional
from urllib.parse import quote, urlencode

from viajante.google_flights_page import callback_data, page_tree
from viajante.google_flights_rpc import first_wrb_data
from viajante.google_hotels_url import hotel_search_text
from viajante.models import FETCH_LANGUAGE, HotelPage, HotelQuery, RawHotelCard
from viajante.models_hotels import (
    GOOGLE_HOTEL_AMENITY_IDS,
    child_party_entry,
    guest_rating_filter,
)

HOTELS_RPC_URL = "https://www.google.com/_/TravelFrontendUi/data/batchexecute"
HOTELS_RPC_ID = "AtySUc"
HOTELS_SEARCH_URL = "https://www.google.com/travel/search"
_PROPERTY_HOTELS = 1
_PROPERTY_VACATION_RENTALS = 2
SORT_LOWEST_PRICE = 3
SORT_RELEVANCE = None
# Google drops brands/amenities/free-cancellation when this tail is missing.
_REQUEST_META = (1, None, None, None, None, None, 13, None, 0)
_HOTEL_ENTRY_KEY = "397419284"
PHOTO_HOST = "https://lh3.googleusercontent.com"
MAX_PHOTOS = 1
NON_PROPERTY_TITLES = frozenset(
    {
        "closed",
        "open",
        "sold out",
        "unavailable",
        "no rooms",
        "fully booked",
    }
)


class HotelsParseMiss(ValueError):
    """Compact hotel body was not a readable stay-total payload."""


class EmptyHotelResults(Exception):
    """Hotel RPC returned a search echo with no priced stays."""


class HotelsRejected(Exception):
    """Hotel RPC rejected the query."""


class HotelsBlocked(Exception):
    """Hotel RPC was blocked or challenged."""

    def __init__(
        self, message: str = "", *, rate_limited: bool = False, retry_until: Optional[float] = None
    ) -> None:
        super().__init__(message)
        self.rate_limited = rate_limited
        self.retry_until = retry_until


def _nightly_price_slot(query: HotelQuery) -> list[Any]:
    low = [None, int(query.min_nightly_price)] if query.min_nightly_price is not None else None
    high = [None, int(query.max_nightly_price)] if query.max_nightly_price is not None else None
    return [low, high, 1]


def build_hotels_inner(
    query: HotelQuery,
    *,
    currency: str,
    sort: Optional[int] = SORT_LOWEST_PRICE,
) -> list[Any]:
    dates_slot = [
        None,
        [
            [query.check_in.year, query.check_in.month, query.check_in.day],
            [query.check_out.year, query.check_out.month, query.check_out.day],
            query.nights,
        ],
        None,
        None,
        None,
        # Echoed as [child_count] when children travel; the childless [None, 0]
        # is the long-standing request shape and stays byte-identical.
        [len(query.child_ages)] if query.child_ages else [None, 0],
    ]
    extras = _occupancy_extras(query)
    # Slot 2 stays empty: no owned subtype encoding is proven, so property
    # subtypes filter locally on observed place_types instead of guessing.
    filter_details = [
        [GOOGLE_HOTEL_AMENITY_IDS[name] for name in query.amenities] or None,
        list(query.star_classes) or None,
        None,
        1 if query.free_cancellation else None,
        sort,
        None,
        currency,
        None,
    ]
    filters_record: list[Any] = [filter_details, None, [], _nightly_price_slot(query)]
    rating = guest_rating_filter(query.min_rating)
    if rating is not None:
        filters_record.append(rating[1])
    search_params = [
        _PROPERTY_VACATION_RENTALS if query.entire_home else _PROPERTY_HOTELS,
        extras,
        [None, dates_slot],
        None,
        filters_record,
    ]
    return [f"{query.location} hotels", search_params, list(_REQUEST_META)]


def party_entries(query: HotelQuery) -> list[list[int]]:
    """Occupancy entries: [3] per adult, then [2, exact age] per child."""
    return [[3]] * query.adults + [list(child_party_entry(age)) for age in query.child_ages]


def _occupancy_extras(query: HotelQuery) -> Any:
    # Google default occupancy is 2 adults / 1 room / no children. Anything else
    # must be sent, including children alongside the default adults and room.
    if query.adults == 2 and query.rooms == 1 and not query.child_ages:
        return None
    return [party_entries(query), query.rooms]


def _rpc_params(html_lang: str, currency: str) -> dict[str, str]:
    return {
        "hl": html_lang,
        "curr": currency,
        "soc-app": "162",
        "soc-platform": "1",
        "soc-device": "1",
        "rt": "c",
    }


def build_hotels_request(
    query: HotelQuery,
    *,
    html_lang: str = FETCH_LANGUAGE,
    currency: str,
    sort: Optional[int] = SORT_LOWEST_PRICE,
) -> tuple[str, str]:
    inner = json.dumps(
        build_hotels_inner(query, currency=currency, sort=sort), separators=(",", ":")
    )
    envelope = [[[HOTELS_RPC_ID, inner, None, "1"]]]
    body = "f.req=" + quote(json.dumps(envelope, separators=(",", ":")), safe="")
    url = f"{HOTELS_RPC_URL}?{urlencode(_rpc_params(html_lang, currency))}"
    return url, body


HOTELS_POST_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
    "X-Same-Domain": "1",
    "Origin": "https://www.google.com",
    "Referer": HOTELS_SEARCH_URL,
}


def _search_words(value: str) -> list[str]:
    # The page echoes Saint-Lary-Soulan as Saint Lary Soulan.
    return re.findall(r"\w+", value.casefold())


def _slot(value: Any, index: int) -> Any:
    if isinstance(value, list) and index < len(value):
        return value[index]
    return None


def _echo_ids(value: Any) -> Optional[list[int]]:
    """Sorted filter IDs from an echo slot; None when the shape is unreadable."""
    if value is None:
        return []
    if isinstance(value, list) and all(
        isinstance(item, int) and not isinstance(item, bool) for item in value
    ):
        return sorted(value)
    return None


def _echo_price_bound(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, list):
        value = _slot(value, 1)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return object()  # unreadable: never equals a sent bound


def _filters_echoed(record: Any, expected: list[Any]) -> bool:
    """Every sent filter echoed as sent; a missing or different echo is drift.

    Unsent filters must echo empty/default too: a page that applied a filter
    nobody asked for did not run the requested search.
    """
    if not isinstance(record, list):
        return False
    filters, expected_filters = _slot(record, 0), expected[0]
    if not isinstance(filters, list):
        return False
    if _echo_ids(_slot(filters, 0)) != _echo_ids(expected_filters[0]):
        return False
    if _echo_ids(_slot(filters, 1)) != _echo_ids(expected_filters[1]):
        return False
    if _slot(filters, 3) != expected_filters[3]:
        return False
    if _slot(filters, 6) != expected_filters[6]:
        return False
    price, expected_price = _slot(record, 3), expected[3]
    if expected_price[0] is not None or expected_price[1] is not None:
        if not isinstance(price, list):
            return False
        # Only sent bounds are checked: an unsent bound may echo Google's
        # default slider range, which is not a filter anyone applied.
        for index in (0, 1):
            if expected_price[index] is not None and _echo_price_bound(
                _slot(price, index)
            ) != _echo_price_bound(expected_price[index]):
                return False
    return _slot(record, 4) == _slot(expected, 4)


def parse_public_stay(html: str, query: HotelQuery, currency: str) -> HotelPage:
    """Read the public search page only when it echoes the requested stay."""
    for script in page_tree(html).css("script"):
        text = script.text()
        if "ds:0" not in text:
            continue
        data = callback_data(text, "ds:0")
        if data is not None:
            break
    else:
        raise HotelsParseMiss("Google Hotels returned no search data.")
    expected = build_hotels_inner(query, currency=currency)[1]
    dates = expected[2][1][1]
    try:
        params, name = data[1][:2]
        if not (
            isinstance(name, str)
            and _search_words(name) == _search_words(hotel_search_text(query))
            and params[0] == expected[0]
            and params[1] == [party_entries(query), query.rooms]
            and params[2][1][1] == dates
            and (not query.child_ages or params[2][1][5] == [len(query.child_ages)])
            and _filters_echoed(params[4], expected[4])
        ):
            raise HotelsParseMiss("Google Hotels changed the requested stay or filters.")
    except (TypeError, IndexError, KeyError, ValueError) as exc:
        raise HotelsParseMiss("Google Hotels did not confirm the requested stay.") from exc

    records = _collect_hotel_records(data[0])
    cards = []
    for record in records:
        card = _record_to_card(record)
        if card is None:
            continue
        try:
            quote = record[6][2]
            verified = quote[8][:3] == dates and quote[15] == currency
        except (TypeError, IndexError, KeyError):
            verified = False
        if not verified:
            raise HotelsParseMiss("A hotel quote did not confirm dates and currency.")
        cards.append(card)
    if not cards:
        # A search echo alone does not prove that the page loaded its inventory.
        raise HotelsParseMiss("Google Hotels returned no verifiable stay totals.")
    return HotelPage(
        cards=tuple(cards),
        resolved_place=_resolved_place(records[0]),
        place_bounds=_place_bounds(records[0]),
    )


def parse_hotels_page(text: str) -> HotelPage:
    if _looks_blocked(text):
        raise HotelsBlocked("Google Hotels blocked the sweep")
    payload = first_wrb_data(text, _wrb_data)
    if payload is None:
        raise HotelsParseMiss("no wrb.fr hotel payload")
    records = _collect_hotel_records(payload)
    cards = tuple(card for record in records if (card := _record_to_card(record)) is not None)
    if cards:
        return HotelPage(
            cards=cards,
            resolved_place=_resolved_place(records[0]),
            place_bounds=_place_bounds(records[0]),
        )
    if records:
        raise HotelsParseMiss("hotel records had no stay-total price")
    if _has_search_echo(payload):
        raise EmptyHotelResults()
    raise HotelsParseMiss("no hotel entries in compact payload")


def _looks_blocked(text: str) -> bool:
    lowered = text.casefold()
    return "/sorry/" in lowered or "unusual traffic" in lowered


def _wrb_data(obj: object) -> Optional[Any]:
    if (
        isinstance(obj, list)
        and obj
        and isinstance(obj[0], list)
        and obj[0]
        and obj[0][0] == "wrb.fr"
    ):
        obj = obj[0]
    if not (isinstance(obj, list) and len(obj) >= 3 and obj[0] == "wrb.fr"):
        return None
    if obj[2] is None:
        raise HotelsRejected("Google Hotels rejected this search.")
    if not isinstance(obj[2], str):
        return None
    try:
        return json.loads(obj[2])
    except json.JSONDecodeError as exc:
        raise HotelsParseMiss("wrb.fr data is not JSON") from exc


def _collect_hotel_records(payload: object) -> list[list[Any]]:
    found: list[list[Any]] = []
    _walk_records(payload, found)
    return found


def _walk_records(obj: object, found: list[list[Any]]) -> None:
    record = _as_hotel_record(obj)
    if record is not None:
        found.append(record)
        return
    if isinstance(obj, list):
        for item in obj:
            _walk_records(item, found)
    elif isinstance(obj, dict):
        keyed = obj.get(_HOTEL_ENTRY_KEY)
        if isinstance(keyed, list) and keyed and isinstance(keyed[0], list):
            found.append(keyed[0])
            return
        for value in obj.values():
            _walk_records(value, found)


def _as_hotel_record(obj: object) -> Optional[list[Any]]:
    if not (isinstance(obj, list) and len(obj) >= 8 and isinstance(obj[1], str) and obj[1]):
        return None
    if _stay_total(obj) is not None or _nightly_pair(obj) is not None:
        return obj
    return None


def _stay_total(record: list[Any]) -> Optional[str]:
    try:
        pair = record[6][2][9]
    except (IndexError, KeyError, TypeError):
        return None
    if not isinstance(pair, list) or not pair:
        return None
    # Slot 9 is usually a [?, stay-total] pair, or a bare single-element
    # ["JP¥12,321"] list in live compact bodies. The first element
    # is only valid for an exactly one-element list: in a pair slot it
    # is a nightly-ish figure that must never stand in for the total.
    candidates: list[Any] = []
    if len(pair) == 1:
        candidates.append(pair[0])
    elif len(pair) >= 2:
        candidates.append(pair[1])
    for candidate in candidates:
        if not (isinstance(candidate, str) and candidate):
            continue
        if not any(ch.isdigit() for ch in candidate):
            continue
        return candidate
    return None


def _nightly_pair(record: list[Any]) -> Optional[list[Any]]:
    try:
        pair = record[6][2][1]
    except (IndexError, KeyError, TypeError):
        return None
    if (
        isinstance(pair, list)
        and pair
        and isinstance(pair[0], str)
        and any(ch.isdigit() for ch in pair[0])
    ):
        return pair
    return None


def _has_search_echo(payload: object) -> bool:
    if not isinstance(payload, list) or len(payload) < 2:
        return False
    echo = payload[1]
    if not isinstance(echo, list):
        return False
    return any(isinstance(item, str) and item.endswith(" hotels") for item in echo)


def _record_to_card(record: list[Any]) -> Optional[RawHotelCard]:
    total = _stay_total(record)
    if total is None:
        return None
    title = record[1]
    if not isinstance(title, str) or not title.strip():
        return None
    if title.strip().casefold() in NON_PROPERTY_TITLES:
        return None
    link = _link(record)
    return RawHotelCard(
        title=title,
        address=_address(record),
        total_price=total,
        rating=_rating(record),
        details=_details(record),
        link=link,
        link_context="property" if link else "none",
        unit_details=_unit_details(record),
        **_coordinates(record),
        review_count=_review_count(record),
        place_types=_place_types(record),
        class_label=_class_label(record),
        priced_adults=_priced_adults(record),
        photos=_photos(record),
    )


def _resolved_place(record: list[Any]) -> Optional[str]:
    # The place Google resolved the query text to, not the property's own town.
    try:
        name = record[6][1][18][1]
    except (IndexError, KeyError, TypeError):
        return None
    return name.strip() if isinstance(name, str) and name.strip() else None


def _place_bounds(record: list[Any]) -> Optional[tuple[float, float, float, float]]:
    try:
        (south, west), (north, east) = record[6][1][16]
    except (IndexError, KeyError, TypeError, ValueError):
        return None
    values = (south, west, north, east)
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
        return None
    return (float(south), float(west), float(north), float(east))


def _place_types(record: list[Any]) -> tuple[str, ...]:
    # Google's own type tags (hotel, hostel, villa, ...); only the flagged ones.
    try:
        tags = record[2][31][0]
    except (IndexError, KeyError, TypeError):
        return ()
    if not isinstance(tags, list):
        return ()
    found = [
        tag[0].removeprefix("gcid:")
        for tag in tags
        if isinstance(tag, list) and len(tag) >= 2 and isinstance(tag[0], str) and tag[1] is True
    ]
    return tuple(found)


def _class_label(record: list[Any]) -> Optional[str]:
    try:
        label = record[3][0]
    except (IndexError, KeyError, TypeError):
        return None
    return label.strip() if isinstance(label, str) and label.strip() else None


def _photos(record: list[Any]) -> tuple[str, ...]:
    # record[5][1] lists the property's photos as [_, [url, ...], ...]. Only Google's own
    # image host is kept: the results view loads these, and its CSP names that one origin.
    try:
        entries = record[5][1]
    except (IndexError, KeyError, TypeError):
        return ()
    urls: list[str] = []
    for entry in entries if isinstance(entries, list) else ():
        try:
            url = entry[1][0]
        except (IndexError, KeyError, TypeError):
            continue
        if isinstance(url, str) and url.startswith(PHOTO_HOST + "/") and url not in urls:
            urls.append(url)
        if len(urls) == MAX_PHOTOS:
            break
    return tuple(urls)


def _priced_adults(record: list[Any]) -> Optional[int]:
    try:
        adults = record[6][1][13][0]
    except (IndexError, KeyError, TypeError):
        return None
    if isinstance(adults, int) and not isinstance(adults, bool) and adults > 0:
        return adults
    return None


def _coordinates(record: list[Any]) -> dict[str, Any]:
    try:
        lat, lng = record[2][0]
    except (IndexError, KeyError, TypeError, ValueError):
        return {"latitude": None, "longitude": None}
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (lat, lng)):
        return {"latitude": None, "longitude": None}
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return {"latitude": None, "longitude": None}
    return {"latitude": float(lat), "longitude": float(lng)}


def _review_count(record: list[Any]) -> Optional[int]:
    try:
        count = record[7][0][1]
    except (IndexError, KeyError, TypeError):
        return None
    if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
        return count
    return None


def _address(record: list[Any]) -> Optional[str]:
    try:
        node: Any = record[2][1]
    except (IndexError, KeyError, TypeError):
        return None
    while isinstance(node, list) and node:
        node = node[0]
    if isinstance(node, str) and node.strip():
        return node.strip()
    return None


def _rating(record: list[Any]) -> Optional[str]:
    try:
        score = record[7][0][0]
    except (IndexError, KeyError, TypeError):
        return None
    if isinstance(score, (int, float)) and 0 <= float(score) <= 5:
        return f"{float(score):g}"
    return None


def _details(record: list[Any]) -> str:
    parts: list[str] = []
    try:
        text = record[11][0]
    except (IndexError, KeyError, TypeError):
        text = None
    if isinstance(text, str) and text.strip():
        parts.append(text.strip())
    unit_details = _unit_details(record)
    if unit_details:
        parts.append(unit_details)
    return ". ".join(parts)


def _unit_details(record: list[Any]) -> str:
    # Vacation rentals carry explicit unit chips. Hotel descriptions enumerate
    # what a property sells, not the room type associated with its quoted price.
    parts: list[str] = []
    try:
        chips = record[10][3][1]
    except (IndexError, KeyError, TypeError):
        chips = None
    if isinstance(chips, list):
        for chip in chips:
            label = chip[0] if isinstance(chip, list) and chip else None
            if isinstance(label, str) and label.strip():
                parts.append(label.strip())
    return ". ".join(parts)


def _link(record: list[Any]) -> Optional[str]:
    try:
        entity = record[20]
    except (IndexError, KeyError, TypeError):
        return None
    if (
        isinstance(entity, str)
        and entity.startswith(("Ch", "Cg", "Ci"))
        and all(char.isascii() and (char.isalnum() or char in "-_") for char in entity)
    ):
        return "https://www.google.com/travel/hotels/entity/" + entity
    return None
