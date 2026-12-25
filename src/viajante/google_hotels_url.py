"""Google Hotels navigation context, separate from internal click tracking URLs.

The ts protobuf mirrors the owned AtySUc search parameters: filter-message
fields are the filter_details slots plus one (1 amenities, 2 star class,
4 free cancellation, 5 sort, 7 currency) and the record message mirrors the
filters record (1 filter details, 3 the empty brands slot, 4 nightly price,
5 guest-rating code). Dates and currency were observed in provider links; a
non-default party/room count was checked in Google's returned page and its
AtySUc request echo. Property subtypes and an exact min_rating stricter than
Google's coarse guest-rating threshold are local checks, so the URL does not
reproduce them (see navigation_omits). This reproduces a query, not a
guaranteed fare, room configuration or cancellation policy.
"""

from base64 import urlsafe_b64encode
from datetime import date
from typing import Tuple
from urllib.parse import urlencode

from viajante.models import HotelQuery
from viajante.models_hotels import (
    GOOGLE_HOTEL_AMENITY_IDS,
    child_party_entry,
    guest_rating_filter,
)
from viajante.tfs import _len_delim, _packed_enums, _string, _varint_field


def _date(value: date) -> bytes:
    return (
        _varint_field(1, value.year) + _varint_field(2, value.month) + _varint_field(3, value.day)
    )


def hotel_search_text(query: HotelQuery) -> str:
    # Google resolves the noun in q before reading the property type in ts.
    return f"{query.location} vacation rentals" if query.entire_home else f"{query.location} hotels"


def navigation_omits(query: HotelQuery) -> Tuple[str, ...]:
    """Requested filters the navigation URL cannot reproduce (local checks)."""
    omits: list[str] = []
    if query.property_types:
        omits.append("property_types")
    rating = guest_rating_filter(query.min_rating)
    if query.min_rating is not None and (rating is None or rating[0] != query.min_rating):
        omits.append("min_rating")
    return tuple(omits)


def _price_message(query: HotelQuery) -> bytes:
    bounds = b""
    if query.min_nightly_price is not None:
        bounds += _len_delim(1, _varint_field(2, int(query.min_nightly_price)))
    if query.max_nightly_price is not None:
        bounds += _len_delim(2, _varint_field(2, int(query.max_nightly_price)))
    return bounds + _varint_field(3, 1)


def hotel_navigation_params(
    query: HotelQuery, *, currency: str, html_lang: str, sort: int | None = None
) -> str:
    """Encode the searched stay, party, rooms and server filters."""
    # When omitted Google sometimes echoes two adults and zero rooms. A child
    # mirrors the RPC entry [2, exact age]: field 1 is 2, field 2 the age.
    children = b"".join(
        _len_delim(1, _varint_field(1, kind) + _varint_field(2, age))
        for kind, age in (child_party_entry(age) for age in query.child_ages)
    )
    party = _len_delim(
        2,
        _len_delim(1, _varint_field(1, 3)) * query.adults
        + children
        + _varint_field(2, query.rooms),
    )
    dates = (
        _len_delim(1, _date(query.check_in))
        + _len_delim(2, _date(query.check_out))
        + _varint_field(3, query.nights)
    )
    filters = b""
    if query.amenities:
        filters += _packed_enums(1, [GOOGLE_HOTEL_AMENITY_IDS[name] for name in query.amenities])
    if query.star_classes:
        filters += _packed_enums(2, list(query.star_classes))
    if query.free_cancellation:
        filters += _varint_field(4, 1)
    if sort is not None:
        filters += _varint_field(5, sort)
    filters += _string(7, currency)
    record = _len_delim(1, filters) + _len_delim(3, b"")
    if query.min_nightly_price is not None or query.max_nightly_price is not None:
        record += _len_delim(4, _price_message(query))
    rating = guest_rating_filter(query.min_rating)
    if rating is not None:
        record += _varint_field(5, rating[1])
    context = (
        _varint_field(1, 2 if query.entire_home else 1)
        + party
        + _len_delim(
            3,
            _len_delim(1, _len_delim(3, b""))
            + _len_delim(
                2,
                _len_delim(2, dates) + _len_delim(6, _varint_field(2, len(query.child_ages))),
            ),
        )
        + _len_delim(5, record)
    )
    return urlencode(
        {
            "q": hotel_search_text(query),
            "hl": html_lang,
            "curr": currency,
            "ts": urlsafe_b64encode(context).decode("ascii").rstrip("="),
        }
    )
