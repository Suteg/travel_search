"""Opt-in Skiplagged hotels over its public MCP. No Google or Booking mix-in.

Skiplagged cards are USD. Search lists stays (total and rating only live in the
tool's markdown table); details lists room rates with occupancy and refund flags.
Viajante never converts and never merges these rows with another provider.
"""

from __future__ import annotations

import difflib
import random
import re
import threading
import time
import unicodedata
from dataclasses import replace
from datetime import date, datetime, timezone
from typing import Any, Callable, Mapping, Optional

from viajante.airports import canonical_city_name, lookup_airports
from viajante.control import SearchDeadline, checkpoint, controlled, interruptible_sleep
from viajante.models import (
    FETCH_LANGUAGE,
    AppliedHotelFilters,
    HotelPage,
    HotelQuery,
    HotelRoomRate,
    HotelRoomsReport,
    RawHotelCard,
    SearchError,
    SearchErrorCode,
)
from viajante.orchestration import (
    classify_failure,
    retry_backoff_seconds,
    run_attempts,
    should_retry,
)
from viajante.skiplagged import (
    SKIPLAGGED_MCP_URL,
    RpcPost,
    SkiplaggedRateLimited,
    _call_mcp,
    _rpc_post,
)

SKIPLAGGED_HOTELS_TOOL = "sk_hotels_search"
SKIPLAGGED_HOTEL_DETAILS_TOOL = "sk_hotel_details"
SKIPLAGGED_HOTEL_CURRENCY = "USD"
SKIPLAGGED_HOTELS_URL = "https://skiplagged.com/hotels"
MAX_SEARCH_ADULTS = 10
MAX_SEARCH_ROOMS = 9
MAX_DETAIL_ROOMS = 5
PAGE_LIMIT = 100

_SEARCH_SLUG = re.compile(r"/hotels/\d+/(.+?)-hotels/")
_HOTEL_ID_IN_URL = re.compile(r"/hotel/(\d+)/")
_RATING = re.compile(r"(\d+(?:\.\d+)?)\s*/\s*10")
_MONEY = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)")
_LINK = re.compile(r"\]\(([^)]+)\)")
_HOTELS_HEADING = re.compile(r"^\s*#\s*Hotels\s+in\s+(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


class SkiplaggedNoHotels(Exception):
    """The city did not match, or the city has no stays for these dates."""


class SkiplaggedRejected(Exception):
    """Skiplagged answered this request with a tool error. Asking again cannot change it."""


class SkiplaggedAmbiguousName(Exception):
    """More than one Skiplagged hotel carries the requested name."""


class SkiplaggedParseMiss(ValueError):
    """The tool answered but its table no longer matches the structured rows."""


class SkiplaggedCurrencyMismatch(ValueError):
    """Every matched hotel was priced in a currency other than USD."""


def build_applied_filters(
    query: HotelQuery,
    *,
    html_lang: str = FETCH_LANGUAGE,
    currency: str,
) -> AppliedHotelFilters:
    # Skiplagged takes no cancellation or type filter, and its search rows carry no
    # cancellation evidence, so the free-cancellation request cannot drop or confirm anything.
    del html_lang, currency
    not_applied = ["free_cancellation"] if query.free_cancellation else []
    if query.child_ages:
        not_applied.append("child_ages")
    return AppliedHotelFilters(
        chips=(),
        url=SKIPLAGGED_HOTELS_URL,
        not_applied=tuple(not_applied) + query.google_only_filters(),
    )


def validate_search_party(adults: int, rooms: int) -> None:
    if adults > MAX_SEARCH_ADULTS:
        raise ValueError(
            f"source skiplagged takes at most {MAX_SEARCH_ADULTS} adults per search; "
            "split the party into separate stays"
        )
    if rooms > MAX_SEARCH_ROOMS:
        raise ValueError(f"source skiplagged takes at most {MAX_SEARCH_ROOMS} rooms per search")


def _text(result: Any) -> str:
    if not isinstance(result, dict):
        return ""
    content = result.get("content")
    if not isinstance(content, list):
        return ""
    return "\n".join(
        item["text"]
        for item in content
        if isinstance(item, dict) and isinstance(item.get("text"), str)
    )


def _check_error(result: Any) -> None:
    if isinstance(result, dict) and result.get("isError"):
        message = _text(result).strip() or "Skiplagged hotel tool error"
        raise SkiplaggedRejected(message)


def _table_rows(text: str) -> dict[str, dict[str, Any]]:
    """Per-hotel total and review score from the tool's markdown table, keyed by hotel id."""
    rows: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        if not line.startswith("| **"):
            continue
        cells = line.strip().removeprefix("| ").removesuffix(" |").split(" | ")
        if len(cells) != 6:
            continue
        link = _LINK.search(cells[5])
        hotel = _HOTEL_ID_IN_URL.search(link.group(1)) if link else None
        total = _MONEY.search(cells[3])
        if hotel is None or total is None:
            continue
        rating = _RATING.search(cells[1])
        rows[hotel.group(1)] = {
            "total": f"${total.group(1)}",
            "rating": rating.group(1) if rating else None,
        }
    return rows


def _priced_in_usd(card: Mapping[str, Any]) -> bool:
    """False when the structured price names a currency other than USD.

    The structured ``price`` is a nightly rate; the stay total comes from the table.
    """
    price = card.get("price")
    currency = price.get("currency") if isinstance(price, dict) else None
    return not isinstance(currency, str) or currency.strip().upper() == SKIPLAGGED_HOTEL_CURRENCY


def _display_address(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None

    # Some provider addresses are title-cased after UTF-8 was read as Latin-1.
    # Limit repair to complete, reversible two-byte sequences.
    def decode(match: re.Match[str]) -> str:
        pair = match.group()
        return (pair[0].upper() + pair[1]).encode("latin-1").decode("utf-8")

    return re.sub(r"[ÃãÂâ][\xa0-\xbf]", decode, value)


def parse_search_page(result: Any) -> HotelPage:
    _check_error(result)
    structured = result.get("structuredContent") if isinstance(result, dict) else None
    cards = structured.get("results") if isinstance(structured, dict) else None
    if not isinstance(cards, list) or not cards:
        raise SkiplaggedNoHotels("Skiplagged returned no hotels for this city and dates.")
    table = _table_rows(_text(result))
    if not table:
        raise SkiplaggedParseMiss("hotel table did not match the structured results")
    parsed: list[RawHotelCard] = []
    not_usd = 0
    for card in cards:
        if not isinstance(card, dict):
            continue
        hotel_id = str(card.get("id", "")).removeprefix("hotel_")
        row = table.get(hotel_id)
        name = card.get("name")
        if row is None or not isinstance(name, str) or not name.strip():
            continue
        if not _priced_in_usd(card):
            not_usd += 1  # The table's "$" total is only owned when the card says USD.
            continue
        amenities = card.get("amenities")
        stars = card.get("rating")
        parsed.append(
            RawHotelCard(
                title=name,
                address=_display_address(card.get("location")),
                total_price=row["total"],
                rating=row["rating"],
                details=", ".join(a for a in amenities if isinstance(a, str))
                if isinstance(amenities, list)
                else "",
                link=card.get("deepLink") if isinstance(card.get("deepLink"), str) else None,
                class_label=stars.get("text") if isinstance(stars, dict) else None,
                provider_id=hotel_id or None,
            )
        )
    if not parsed and not_usd:
        raise SkiplaggedCurrencyMismatch(
            f"Skiplagged priced all {not_usd} matched hotels in a currency other than USD; "
            "viajante does not convert."
        )
    if not parsed:
        raise SkiplaggedParseMiss("no structured hotel matched a priced table row")
    url = structured.get("searchUrl") if isinstance(structured, dict) else None
    slug = _SEARCH_SLUG.search(url) if isinstance(url, str) else None
    return HotelPage(
        cards=tuple(parsed),
        resolved_place=slug.group(1) if slug else None,
        search_url=url if isinstance(url, str) else None,
    )


class SkiplaggedHotelsSource:
    """Hotel loop source over `sk_hotels_search`. USD only."""

    def __init__(self, *, rpc: RpcPost = _rpc_post, url: str = SKIPLAGGED_MCP_URL) -> None:
        self._rpc = rpc
        self._url = url

    def fetch(self, query: HotelQuery, applied: AppliedHotelFilters, limit: int) -> HotelPage:
        del applied
        if query.child_ages:
            raise ValueError(
                "child_ages is not supported with source skiplagged; "
                "use source google or booking for a party with children"
            )
        validate_search_party(query.adults, query.rooms)
        result = _call_mcp(
            {
                "city": query.location,
                "checkin": query.check_in.isoformat(),
                "checkout": query.check_out.isoformat(),
                "numAdults": query.adults,
                "numRooms": query.rooms,
                "limit": max(1, min(limit, PAGE_LIMIT)),
                "sort": "price",
            },
            rpc=self._rpc,
            url=self._url,
            tool=SKIPLAGGED_HOTELS_TOOL,
        )
        page = parse_search_page(result)
        try:
            _validate_place(query.location, page, _text(result))
        except SkiplaggedNoHotels as exc:
            # A different destination says nothing about availability here.
            raise SkiplaggedRejected(str(exc)) from exc
        return page

    def reset(self) -> None:
        return None

    def close(self) -> None:
        return None


def _echo_int(detail: Mapping[str, Any], *keys: str) -> Optional[int]:
    for key in keys:
        value = detail.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
    return None


def _echo_date(detail: Mapping[str, Any], *keys: str) -> Optional[date]:
    for key in keys:
        value = detail.get(key)
        if not isinstance(value, str):
            continue
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            continue
    return None


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _flag(value: Any) -> Optional[bool]:
    return value if isinstance(value, bool) else None


def _rate(row: Any) -> Optional[HotelRoomRate]:
    if not isinstance(row, dict):
        return None
    total = _number(row.get("totalPriceInDollars"))
    title = row.get("title")
    if total is None or total <= 0 or not isinstance(title, str) or not title.strip():
        return None
    limit = row.get("occupancyLimit")
    beds = row.get("bedTypes")
    link = row.get("bookingLink")
    return HotelRoomRate(
        title=title.strip(),
        total_price=total,
        price_per_night=_number(row.get("pricePerNightInDollars")),
        taxes_and_fees=_number(row.get("taxesAndFeesInDollars")),
        occupancy_limit=limit if isinstance(limit, int) and not isinstance(limit, bool) else None,
        refundable=_flag(row.get("refundable")),
        free_cancellation=_flag(row.get("freeCancellation")),
        bed_types=tuple(b for b in beds if isinstance(b, str)) if isinstance(beds, list) else (),
        booking_link=link if isinstance(link, str) else None,
    )


def parse_rooms_report(
    result: Any,
    *,
    hotel_id: str,
    check_in: date,
    check_out: date,
    adults: int,
    rooms: int,
    searched_at: datetime,
) -> HotelRoomsReport:
    _check_error(result)
    detail = result.get("structuredContent") if isinstance(result, dict) else None
    if not isinstance(detail, dict):
        raise SkiplaggedParseMiss("hotel details had no structured content")
    rows = detail.get("rooms") or []
    if not isinstance(rows, list):
        raise SkiplaggedParseMiss("hotel details rooms were not a list")
    rates = tuple(rate for row in rows if (rate := _rate(row)) is not None)
    if not rates:
        raise SkiplaggedNoHotels("Skiplagged listed no bookable room rates for these dates.")
    location = detail.get("location")
    place: dict[str, Any] = location if isinstance(location, dict) else {}
    count = detail.get("reviewCount")
    return HotelRoomsReport(
        searched_at=searched_at,
        hotel_id=hotel_id,
        check_in=check_in,
        check_out=check_out,
        adults=adults,
        rooms=rooms,
        currency=SKIPLAGGED_HOTEL_CURRENCY,
        name=detail.get("hotelName") if isinstance(detail.get("hotelName"), str) else None,
        address=detail.get("address") if isinstance(detail.get("address"), str) else None,
        city=detail.get("cityName") if isinstance(detail.get("cityName"), str) else None,
        star_rating=_number(detail.get("starRating")),
        review_rating=_number(detail.get("reviewRating")),
        review_count=count if isinstance(count, int) and not isinstance(count, bool) else None,
        latitude=_number(place.get("lat")),
        longitude=_number(place.get("lng")),
        link=detail.get("bookingLink") if isinstance(detail.get("bookingLink"), str) else None,
        rates=rates,
        answered_adults=_echo_int(detail, "numAdults", "adults"),
        answered_rooms=_echo_int(detail, "numRooms", "rooms"),
        answered_check_in=_echo_date(detail, "checkin", "checkIn", "check_in"),
        answered_check_out=_echo_date(detail, "checkout", "checkOut", "check_out"),
    )


def skiplagged_failure(exc: BaseException) -> SearchError:
    if isinstance(exc, SearchDeadline):
        return classify_failure(exc)
    if isinstance(exc, SkiplaggedRateLimited):
        return SearchError(
            code=SearchErrorCode.BLOCKED,
            message=str(exc),
            rate_limited=True,
            retry_until=exc.retry_until,
        )
    if isinstance(exc, (SkiplaggedNoHotels, SkiplaggedAmbiguousName)):
        return SearchError(code=SearchErrorCode.NO_RESULTS, message=str(exc))
    if isinstance(exc, SkiplaggedRejected):
        return SearchError(code=SearchErrorCode.REJECTED, message=str(exc))
    if isinstance(exc, SkiplaggedCurrencyMismatch):
        return SearchError(code=SearchErrorCode.CURRENCY_MISMATCH, message=str(exc))
    if isinstance(exc, SkiplaggedParseMiss):
        return SearchError(
            code=SearchErrorCode.MARKUP_DRIFT, message="Skiplagged hotel parse missed."
        )
    return SearchError(code=SearchErrorCode.FETCH_FAILED, message=str(exc) or type(exc).__name__)


def _normalized_name(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).casefold()
    # Ignore Latin accents as before; other scripts' marks can change identity.
    text = "".join(
        unicodedata.normalize("NFD", char)[0]
        if unicodedata.name(char, "").startswith("LATIN")
        else char
        for char in text
    )
    return " ".join(
        "".join(
            char if char.isalnum() or unicodedata.category(char).startswith("M") else " "
            for char in text
        ).split()
    )


# ponytail: English names only. An unknown suffix is not a country. Upgrade: ISO name list.
_ISO_ALIAS = {"uk": "GB"}
_SUBDIVISION_GROUPS = (
    (
        "US",
        (
            "alabama",
            "alaska",
            "arizona",
            "arkansas",
            "california",
            "colorado",
            "connecticut",
            "delaware",
            "florida",
            "hawaii",
            "idaho",
            "illinois",
            "indiana",
            "iowa",
            "kansas",
            "kentucky",
            "louisiana",
            "maine",
            "maryland",
            "massachusetts",
            "michigan",
            "minnesota",
            "mississippi",
            "missouri",
            "montana",
            "nebraska",
            "nevada",
            "new hampshire",
            "new jersey",
            "new mexico",
            "new york",
            "north carolina",
            "north dakota",
            "ohio",
            "oklahoma",
            "oregon",
            "pennsylvania",
            "rhode island",
            "south carolina",
            "south dakota",
            "tennessee",
            "texas",
            "utah",
            "vermont",
            "virginia",
            "washington",
            "west virginia",
            "wisconsin",
            "wyoming",
            "district of columbia",
            "puerto rico",
        ),
    ),
    (
        "CA",
        (
            "alberta",
            "british columbia",
            "manitoba",
            "new brunswick",
            "newfoundland and labrador",
            "newfoundland",
            "nova scotia",
            "ontario",
            "prince edward island",
            "quebec",
            "saskatchewan",
        ),
    ),
    (
        "AU",
        (
            "australian capital territory",
            "new south wales",
            "northern territory",
            "queensland",
            "south australia",
            "tasmania",
            "victoria",
            "western australia",
        ),
    ),
)
_COUNTRY_GROUPS = (
    (
        "AR",
        ("argentina",),
    ),
    ("AT", ("austria",)),
    ("BE", ("belgium",)),
    ("AU", ("australia",)),
    ("BR", ("brazil",)),
    ("CA", ("canada",)),
    ("CH", ("switzerland",)),
    ("CL", ("chile",)),
    ("CN", ("china",)),
    ("CO", ("colombia",)),
    ("CR", ("costa rica",)),
    ("CU", ("cuba",)),
    ("CZ", ("czech republic", "czechia")),
    ("DE", ("germany",)),
    ("DK", ("denmark",)),
    ("EG", ("egypt",)),
    ("ES", ("spain",)),
    ("FI", ("finland",)),
    ("FR", ("france",)),
    (
        "GB",
        ("england", "great britain", "northern ireland", "scotland", "united kingdom", "wales"),
    ),
    ("GR", ("greece",)),
    ("HK", ("hong kong",)),
    ("HR", ("croatia",)),
    ("HU", ("hungary",)),
    ("ID", ("indonesia",)),
    ("IE", ("ireland",)),
    ("IL", ("israel",)),
    ("IN", ("india",)),
    ("IS", ("iceland",)),
    ("IT", ("italy",)),
    ("JM", ("jamaica",)),
    ("JP", ("japan",)),
    ("KR", ("korea", "south korea")),
    ("LU", ("luxembourg",)),
    ("MA", ("morocco",)),
    ("MX", ("mexico",)),
    ("MY", ("malaysia",)),
    ("NL", ("holland", "netherlands")),
    ("NO", ("norway",)),
    ("NZ", ("new zealand",)),
    ("PA", ("panama",)),
    ("PE", ("peru",)),
    ("PH", ("philippines",)),
    ("PL", ("poland",)),
    ("PT", ("portugal",)),
    ("QA", ("qatar",)),
    ("RO", ("romania",)),
    ("RU", ("russia",)),
    ("SA", ("saudi arabia",)),
    ("SE", ("sweden",)),
    ("SG", ("singapore",)),
    ("TH", ("thailand",)),
    ("TR", ("turkey",)),
    ("TW", ("taiwan",)),
    ("UA", ("ukraine",)),
    ("AE", ("united arab emirates",)),
    ("US", ("u s", "u s a", "united states", "united states of america", "usa")),
    ("VN", ("vietnam",)),
    ("ZA", ("south africa",)),
)
_REGION_GROUPS = _SUBDIVISION_GROUPS + _COUNTRY_GROUPS
_REGION_COUNTRY: dict[str, frozenset[str]] = {
    name: frozenset({code}) for code, names in _REGION_GROUPS for name in names
}
# The US state and the country share this English name.
_REGION_COUNTRY["georgia"] = frozenset({"US", "GE"})
_SUBDIVISION = frozenset(name for _code, names in _SUBDIVISION_GROUPS for name in names) | {
    "georgia"
}


def _matched_regions(text: str) -> list[tuple[str, frozenset[str]]]:
    words = _normalized_name(text).split()
    found: list[tuple[str, frozenset[str]]] = []
    index = 0
    while index < len(words):
        hit: Optional[tuple[str, frozenset[str]]] = None
        for size in range(min(7, len(words) - index), 0, -1):
            phrase = " ".join(words[index : index + size])
            codes = _REGION_COUNTRY.get(phrase)
            if codes:
                hit = (phrase, codes)
                break
        if hit is None:
            index += 1
            continue
        found.append(hit)
        index += len(hit[0].split())
    return found


def _country_for_city(suffix: str, countries: set[str]) -> Optional[str]:
    """ISO country for a ``City, suffix`` qualifier, or None when it is unknown.

    ``countries`` are the catalogue countries of that city. Georgia is the US
    state when the city has a US airport, and the country when it does not.
    """
    text = _normalized_name(suffix)
    if not text:
        return None
    if re.fullmatch(r"[a-z]{2}", text):
        return _ISO_ALIAS.get(text, text.upper())
    options: Optional[set[str]] = None
    for _phrase, codes in _matched_regions(text):
        options = set(codes) if options is None else options & set(codes)
    if not options:
        return None
    if len(options) == 1:
        return next(iter(options))
    present = options & countries
    if len(present) == 1:
        return next(iter(present))
    if "US" in present:
        return "US"
    return None


def _slug_regions(place: str, catalog_city: str) -> list[tuple[str, frozenset[str]]]:
    tokens = _normalized_name(place.replace("-", " ")).split()
    city_tokens = _normalized_name(catalog_city).split()
    if tokens[: len(city_tokens)] != city_tokens:
        return []
    return _matched_regions(" ".join(tokens[len(city_tokens) :]))


def _provider_city_heading(text: str) -> Optional[tuple[str, Optional[str]]]:
    match = _HOTELS_HEADING.search(text)
    if match is None:
        return None
    # Some provider headings include a country after a comma. Preserve an
    # explicit ISO code so it can be compared without inventing country names.
    parts = [part.strip() for part in match.group(1).split(",", 1)]
    country = (
        parts[1].upper() if len(parts) == 2 and re.fullmatch(r"[A-Za-z]{2}", parts[1]) else None
    )
    return parts[0], country


def _longest_catalogue_city(place: str) -> tuple[Optional[str], tuple]:
    """Find an airport-catalogue city at the start of a provider URL slug.

    Slugs such as ``prague-czech-republic`` add a country after the city, so
    test successively shorter token prefixes. A longer owned city such as
    ``san-jose-del-cabo-mexico`` remains distinct from ``San Jose``.
    """
    tokens = _normalized_name(place.replace("-", " ")).split()
    for end in range(len(tokens), 0, -1):
        candidate = " ".join(tokens[:end])
        hits = tuple(
            airport
            for airport in lookup_airports(candidate, limit=100)
            if canonical_city_name(airport.city) == canonical_city_name(candidate)
        )
        if hits:
            return canonical_city_name(candidate), hits
    return None, ()


def _validate_place(city: str, page: HotelPage, text: str) -> None:
    requested_city = city.split(",", 1)[0].strip()
    requested_canonical = canonical_city_name(requested_city)
    suffix = city.split(",", 1)[1].strip() if "," in city else ""
    heading = _provider_city_heading(text)
    if heading and _normalized_name(canonical_city_name(heading[0])) != _normalized_name(
        requested_canonical
    ):
        raise SkiplaggedNoHotels(
            f"Skiplagged resolved {city!r} to {heading[0]!r}; "
            "the requested city was not searched. Nothing was guessed."
        )
    catalog_city = None
    city_hits: tuple = ()
    if page.resolved_place:
        resolved_city = _normalized_name(page.resolved_place.replace("-", " "))
        requested_forms = {
            _normalized_name(requested_city),
            _normalized_name(requested_canonical),
        }
        if not any(
            resolved_city == form or resolved_city.startswith(form + " ")
            for form in requested_forms
            if form
        ):
            raise SkiplaggedNoHotels(
                f"Skiplagged resolved {city!r} to {page.resolved_place!r}; "
                "the requested city was not searched. Nothing was guessed."
            )
        catalog_city, city_hits = _longest_catalogue_city(page.resolved_place)
        if catalog_city is not None and _normalized_name(catalog_city) != _normalized_name(
            requested_canonical
        ):
            raise SkiplaggedNoHotels(
                f"Skiplagged resolved {city!r} to a different city ({catalog_city}); "
                "the requested city was not searched. Nothing was guessed."
            )
    requested_country = (
        _country_for_city(suffix, {airport.country for airport in city_hits}) if suffix else None
    )
    if suffix and requested_country is None:
        raise SkiplaggedNoHotels(
            f"{suffix!r} is not a known country or region. "
            "Use an ISO code (Paris, FR) or an English name (Paris, France or Paris, Texas). "
            "Nothing was guessed."
        )
    heading_country = heading[1] if heading else None
    if requested_country and heading_country and requested_country != heading_country:
        raise SkiplaggedNoHotels(
            f"Skiplagged resolved {city!r} to a different country; "
            "the requested city was not searched. Nothing was guessed."
        )
    if requested_country and catalog_city and page.resolved_place:
        matched = _slug_regions(page.resolved_place, catalog_city)
        options: Optional[set[str]] = None
        for _phrase, codes in matched:
            options = set(codes) if options is None else options & set(codes)
        hit_countries = {airport.country for airport in city_hits}
        if (
            options
            and hit_countries
            and not options & hit_countries
            and requested_country in options
        ):
            city_hits = ()
        if options is not None and requested_country not in options:
            raise SkiplaggedNoHotels(
                f"Skiplagged resolved {city!r} to a different country; "
                "the requested city was not searched. Nothing was guessed."
            )
        slug_phrases = {phrase for phrase, _codes in matched}
        named_region = {phrase for phrase, _codes in _matched_regions(suffix)} & _SUBDIVISION
        if named_region and slug_phrases and not named_region & slug_phrases:
            raise SkiplaggedNoHotels(
                f"Skiplagged resolved {city!r} to a different region; "
                "the requested city was not searched. Nothing was guessed."
            )
    if (
        requested_country
        and city_hits
        and not any(airport.country == requested_country for airport in city_hits)
    ):
        raise SkiplaggedNoHotels(
            f"Skiplagged resolved {city!r} to a different country; "
            "the requested city was not searched. Nothing was guessed."
        )


def resolve_hotel_id(
    name: str,
    city: str,
    check_in: date,
    check_out: date,
    *,
    adults: int,
    rooms: int = 1,
    rpc: RpcPost = _rpc_post,
) -> tuple[int, str]:
    """Skiplagged id of the one hotel in ``city`` whose name matches ``name`` exactly.

    The match is on the normalized name only (case, accents and punctuation ignored). Zero or
    several matches are typed errors that list what Skiplagged returned; nothing is guessed.
    ``city`` is ``City`` or ``City, qualifier``. A qualifier is an ISO country (``UK`` is
    ``GB``) or an English country or region name (``France``, ``Texas``).
    """
    result = _call_mcp(
        {
            "city": city,
            "checkin": check_in.isoformat(),
            "checkout": check_out.isoformat(),
            "numAdults": adults,
            "numRooms": rooms,
            "limit": PAGE_LIMIT,
            "sort": "price",
        },
        rpc=rpc,
        tool=SKIPLAGGED_HOTELS_TOOL,
    )
    page = parse_search_page(result)
    _validate_place(city, page, _text(result))
    wanted = _normalized_name(name)
    hits = [card for card in page.cards if wanted and _normalized_name(card.title) == wanted]
    if len(hits) == 1 and hits[0].provider_id:
        return int(hits[0].provider_id), hits[0].title
    place = page.resolved_place or city
    if hits:
        listed = "; ".join(f"{card.provider_id} ({card.address or 'no address'})" for card in hits)
        raise SkiplaggedAmbiguousName(
            f"{len(hits)} Skiplagged hotels are named {name!r} in {place}: {listed}. "
            "Pass the hotel id."
        )
    by_name = {_normalized_name(card.title): card.title for card in page.cards}
    close = [by_name[key] for key in difflib.get_close_matches(wanted, by_name, n=5, cutoff=0.5)]
    hint = f" Closest returned: {', '.join(close)}." if close else ""
    raise SkiplaggedNoHotels(
        f"No Skiplagged hotel named {name!r} among the {len(page.cards)} it returned for {place} "
        f"on these dates (a hotel with no availability is not listed).{hint} Nothing was guessed."
    )


@controlled
def search_hotel_rooms(
    hotel_id: Optional[int],
    check_in: date,
    check_out: date,
    *,
    hotel_name: Optional[str] = None,
    city: Optional[str] = None,
    adults: int = 2,
    rooms: int = 1,
    rpc: RpcPost = _rpc_post,
    sleep: Callable[[float], None] = interruptible_sleep,
    random_gen: Any = None,
    cancel: Optional[threading.Event] = None,
) -> HotelRoomsReport:
    """Room rates for one Skiplagged hotel, by id or by exact name in a city.

    ``city`` is ``City`` or ``City, qualifier``. A qualifier is an ISO country
    (``UK`` is ``GB``) or an English country or region name (``France``, ``Texas``).
    Failures come back as a typed error in the report.
    """
    if hotel_id is None:
        if not (hotel_name and hotel_name.strip() and city and city.strip()):
            raise ValueError("pass hotel_id, or hotel_name together with city")
    elif hotel_name or city:
        raise ValueError("pass hotel_id or hotel_name with city, not both")
    elif hotel_id <= 0:
        raise ValueError("hotel_id must be positive")
    if check_out <= check_in:
        raise ValueError("check_out must be after check_in")
    if check_in < date.today():
        raise ValueError(f"check-in date is in the past: {check_in.isoformat()}")
    if adults <= 0 or adults > MAX_SEARCH_ADULTS:
        raise ValueError(f"adults must be 1 to {MAX_SEARCH_ADULTS} with source skiplagged")
    if rooms <= 0 or rooms > MAX_DETAIL_ROOMS:
        raise ValueError(f"rooms must be 1 to {MAX_DETAIL_ROOMS} for hotel room rates")
    random_gen = random_gen or random.Random()
    started = time.perf_counter()
    resolved_id = hotel_id

    def _attempt() -> HotelRoomsReport:
        nonlocal resolved_id
        checkpoint()
        if resolved_id is None:
            resolved_id, _matched = resolve_hotel_id(
                hotel_name or "",
                city or "",
                check_in,
                check_out,
                adults=adults,
                rooms=rooms,
                rpc=rpc,
            )
        result = _call_mcp(
            {
                "hotelId": resolved_id,
                "checkin": check_in.isoformat(),
                "checkout": check_out.isoformat(),
                "numAdults": adults,
                "numRooms": rooms,
            },
            rpc=rpc,
            tool=SKIPLAGGED_HOTEL_DETAILS_TOOL,
        )
        parsed = parse_rooms_report(
            result,
            hotel_id=str(resolved_id),
            check_in=check_in,
            check_out=check_out,
            adults=adults,
            rooms=rooms,
            searched_at=datetime.now(timezone.utc),
        )
        return replace(parsed, requested_name=hotel_name)

    report, error = run_attempts(
        _attempt,
        classify=skiplagged_failure,
        give_up=lambda _exc, failure: not should_retry(failure),
        backoff=lambda attempt: retry_backoff_seconds(attempt, random_gen),
        sleep=sleep,
    )
    fetch_ms = max(0, int((time.perf_counter() - started) * 1000))
    if report is None:
        report = HotelRoomsReport(
            searched_at=datetime.now(timezone.utc),
            hotel_id=str(resolved_id) if resolved_id is not None else None,
            check_in=check_in,
            check_out=check_out,
            adults=adults,
            rooms=rooms,
            currency=SKIPLAGGED_HOTEL_CURRENCY,
            requested_name=hotel_name,
            error=error,
        )
    return replace(report, fetch_ms=fetch_ms)
