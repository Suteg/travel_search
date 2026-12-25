"""Hotel query, card, offer, outcome, search report, and room rate types."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Iterable, Literal, Mapping, Optional, Sequence, Tuple, Union

from viajante.models_common import (
    FETCH_LANGUAGE,
    SearchCoverage,
    SearchError,
    SearchErrorCode,
    _deadline_stop,
    _iso_z,
    _put_present,
    _require_positive_amount,
    _store_naive_utc,
)


class CancellationEvidence(str, Enum):
    FREE = "free"
    NON_REFUNDABLE = "non_refundable"
    UNKNOWN = "unknown"


class PropertyTypeEvidence(str, Enum):
    ENTIRE_HOME = "entire_home"
    NOT_ENTIRE_HOME = "not_entire_home"
    UNKNOWN = "unknown"


class LodgingKind(str, Enum):
    ENTIRE_HOME = "entire_home"
    PRIVATE_ROOM = "private_room"
    HOTEL = "hotel"
    UNKNOWN = "unknown"


def child_party_entry(age: int) -> Tuple[int, int]:
    """Google Hotels party entry for a child: [2, exact age], beside [3] per adult.

    Live echo checks (Haapsalu, 2026-12-25) confirmed [2, age] for ages 0, 1, 7
    and 15, and that [0, 1] / [13, 17] bucket-shaped entries are dropped by
    Google instead of echoed. The [2, 12] in captured stays requests is a
    12-year-old, not an age bucket.
    """
    if isinstance(age, bool) or not isinstance(age, int) or not 0 <= age <= 17:
        raise ValueError("child ages must be integers from 0 to 17")
    return (2, age)


class ProviderSessionState(str, Enum):
    """What the results page itself showed about the provider account session.

    ``unknown`` is not evidence of being signed in: conflicting or absent
    indicators leave the state unknown.
    """

    SIGNED_IN = "signed_in"
    SIGNED_OUT = "signed_out"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ProviderSessionEvidence:
    """Observed provider-session evidence for one fetched page.

    ``seeded_state_present`` records whether a seeded browser state file
    existed before launch; it is not proof the session was accepted.
    ``evidence`` names the indicator kinds seen, never account details.
    """

    state: ProviderSessionState
    seeded_state_present: bool
    genius_observed: bool = False
    evidence: Tuple[str, ...] = ()

    def to_dict(self) -> Mapping[str, object]:
        return {
            "state": self.state.value,
            "seeded_state_present": self.seeded_state_present,
            "genius_observed": self.genius_observed,
            "evidence": list(self.evidence),
        }

# Google Hotels filter catalogs. Property subtypes split by the property-type
# mode (hotels vs vacation rentals); amenity values are Google's filter IDs.
HOTEL_PROPERTY_TYPES: Tuple[str, ...] = (
    "hotel",
    "resort",
    "hostel",
    "motel",
    "bed_and_breakfast",
    "inn",
    "aparthotel",
    "spa_hotel",
    "beach_hotel",
    "boutique_hotel",
    "ryokan",
    "other",
)
RENTAL_PROPERTY_TYPES: Tuple[str, ...] = (
    "apartment",
    "house",
    "villa",
    "cabin",
    "chalet",
    "cottage",
    "bungalow",
    "holiday_village",
    "houseboat",
    "other",
)
GOOGLE_HOTEL_AMENITY_IDS: Mapping[str, int] = {
    "parking": 1,
    "indoor_pool": 4,
    "outdoor_pool": 5,
    "pool": 6,
    "gym": 7,
    "restaurant": 8,
    "breakfast": 9,
    "spa": 10,
    "beach": 11,
    "kid_friendly": 12,
    "bar": 15,
    "pet_friendly": 19,
    "room_service": 22,
    "wifi": 35,
    "air_conditioned": 40,
    "all_inclusive": 52,
    "wheelchair": 53,
    "ev_charger": 61,
}


# Google's guest-rating filter is a coarse threshold, never the exact
# min_rating: the loosest threshold at or below the request is sent and the
# exact check stays local, so the page cannot drop a row the request keeps.
GOOGLE_GUEST_RATING_THRESHOLDS: Tuple[Tuple[float, int], ...] = (
    (4.5, 9),
    (4.0, 8),
    (3.5, 7),
)


def guest_rating_filter(min_rating: Optional[float]) -> Optional[Tuple[float, int]]:
    """(threshold, Google server code) sent for a min_rating, or None below 3.5."""
    if min_rating is None:
        return None
    for threshold, code in GOOGLE_GUEST_RATING_THRESHOLDS:
        if min_rating >= threshold:
            return threshold, code
    return None


def _filter_name(value: object, *, role: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{role} entries must be strings")
    return "_".join(value.strip().casefold().replace("-", " ").split())


def _ordered_names(
    values: Iterable[object], catalog: Sequence[str], *, role: str
) -> Tuple[str, ...]:
    named = {_filter_name(value, role=role) for value in values}
    unknown = named - set(catalog)
    if unknown:
        raise ValueError(f"unknown {role} {sorted(unknown)}; choose from {', '.join(catalog)}")
    return tuple(name for name in catalog if name in named)


@dataclass(frozen=True)
class HotelQuery:
    location: str
    check_in: date
    check_out: date
    adults: int = 2
    rooms: int = 1
    child_ages: Tuple[int, ...] = ()
    min_rating: Optional[float] = None
    entire_home: bool = False
    free_cancellation: bool = True
    # Google Hotels filters. Subtypes must match the entire_home mode's
    # catalog; sources without these filters stamp them not_applied.
    property_types: Tuple[str, ...] = ()
    star_classes: Tuple[int, ...] = ()
    amenities: Tuple[str, ...] = ()
    min_nightly_price: Optional[float] = None
    max_nightly_price: Optional[float] = None

    def __post_init__(self) -> None:
        location = " ".join(self.location.split())
        if not location:
            raise ValueError("location must not be blank")
        if self.check_out <= self.check_in:
            raise ValueError("check_out must be after check_in")
        if self.adults <= 0:
            raise ValueError("adults must be positive")
        if self.rooms <= 0:
            raise ValueError("rooms must be positive")
        if isinstance(self.child_ages, (str, bytes)) or not isinstance(
            self.child_ages, (tuple, list)
        ):
            raise ValueError("child_ages must be a sequence of ages from 0 to 17")
        child_ages = tuple(self.child_ages)
        for age in child_ages:
            child_party_entry(age)  # validates type and range
        object.__setattr__(self, "child_ages", child_ages)
        if self.min_rating is not None and not 0.0 <= self.min_rating <= 10.0:
            raise ValueError("min_rating must be between 0.0 and 10.0")
        object.__setattr__(self, "location", location)
        for role in ("property_types", "star_classes", "amenities"):
            if isinstance(getattr(self, role), (str, bytes)):
                raise ValueError(f"{role} must be a list of values, not one string")
        catalog = RENTAL_PROPERTY_TYPES if self.entire_home else HOTEL_PROPERTY_TYPES
        try:
            property_types = _ordered_names(self.property_types, catalog, role="property_types")
        except ValueError:
            mode = "vacation rentals (entire_home)" if self.entire_home else "hotels"
            raise ValueError(
                f"property_types must come from the {mode} catalog "
                f"({', '.join(catalog)}); got {list(self.property_types)}"
            ) from None
        object.__setattr__(self, "property_types", property_types)
        stars = set()
        for value in self.star_classes:
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 5:
                raise ValueError("star_classes entries must be integers from 1 to 5")
            stars.add(value)
        object.__setattr__(self, "star_classes", tuple(sorted(stars)))
        object.__setattr__(
            self,
            "amenities",
            _ordered_names(self.amenities, tuple(GOOGLE_HOTEL_AMENITY_IDS), role="amenities"),
        )
        for role in ("min_nightly_price", "max_nightly_price"):
            value = getattr(self, role)
            if value is None:
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
                or int(value) != value
            ):
                raise ValueError(f"{role} must be a positive whole number of currency units")
            object.__setattr__(self, role, float(value))
        if (
            self.min_nightly_price is not None
            and self.max_nightly_price is not None
            and self.min_nightly_price > self.max_nightly_price
        ):
            raise ValueError("min_nightly_price must not exceed max_nightly_price")

    @property
    def nights(self) -> int:
        return (self.check_out - self.check_in).days

    def to_dict(self) -> Mapping[str, object]:
        return {
            "location": self.location,
            "check_in": self.check_in.isoformat(),
            "check_out": self.check_out.isoformat(),
            "adults": self.adults,
            "rooms": self.rooms,
            "child_ages": list(self.child_ages),
            "min_rating": self.min_rating,
            "entire_home": self.entire_home,
            "free_cancellation": self.free_cancellation,
            "property_types": list(self.property_types),
            "star_classes": list(self.star_classes),
            "amenities": list(self.amenities),
            "min_nightly_price": self.min_nightly_price,
            "max_nightly_price": self.max_nightly_price,
            "nights": self.nights,
        }

    def google_only_filters(self) -> Tuple[str, ...]:
        """Requested Google filters another source must stamp not_applied."""
        names: list[str] = []
        if self.property_types:
            names.append("property_types")
        if self.star_classes:
            names.append("star_classes")
        if self.amenities:
            names.append("amenities")
        if self.min_nightly_price is not None:
            names.append("min_nightly_price")
        if self.max_nightly_price is not None:
            names.append("max_nightly_price")
        return tuple(names)


@dataclass(frozen=True)
class RawHotelCard:
    title: str
    address: Optional[str]
    total_price: str
    rating: Optional[str]
    details: str
    link: Optional[str]
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    review_count: Optional[int] = None
    place_types: Tuple[str, ...] = ()
    class_label: Optional[str] = None
    priced_adults: Optional[int] = None
    provider_id: Optional[str] = None
    # None preserves legacy card evidence; an empty string explicitly means no
    # unit evidence. Google property descriptions are never unit evidence.
    unit_details: Optional[str] = None
    link_context: Literal["stay", "property", "location", "none"] = "none"
    photos: Tuple[str, ...] = ()


@dataclass(frozen=True)
class HotelPage:
    cards: Tuple[RawHotelCard, ...]
    resolved_place: Optional[str] = None
    place_bounds: Optional[Tuple[float, float, float, float]] = None
    search_url: Optional[str] = None
    page_errors: Tuple[SearchError, ...] = ()
    # Observed account-session evidence (Booking only); None means the
    # source does not report it, not that the session was signed out.
    provider_session: Optional[ProviderSessionEvidence] = None


HotelProvider = Literal["booking.com", "google-hotels", "skiplagged"]


@dataclass(frozen=True)
class AppliedHotelFilters:
    chips: Tuple[str, ...]
    url: str
    # Requested filters this source cannot apply or check (it returns no evidence for them).
    not_applied: Tuple[str, ...] = ()
    url_context: Literal["stay", "property", "location", "none"] = "none"

    def to_dict(self) -> Mapping[str, object]:
        return {
            "chips": list(self.chips),
            "url": self.url,
            "not_applied": list(self.not_applied),
            "url_context": self.url_context,
        }


@dataclass(frozen=True)
class HotelOffer:
    title: str
    address: Optional[str]
    total_price_text: str
    total_price: float
    rating: Optional[str]
    rating_score: Optional[float]
    details: str
    cancellation_evidence: CancellationEvidence
    property_type_evidence: PropertyTypeEvidence
    lodging_kind: LodgingKind
    bedrooms: Optional[int]
    bathrooms: Optional[int]
    beds: Optional[int]
    link: Optional[str]
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    review_count: Optional[int] = None
    sleeps: Optional[int] = None
    place_types: Tuple[str, ...] = ()
    class_label: Optional[str] = None
    priced_adults: Optional[int] = None
    # Child ages the provider was asked to price (echo/params verified by the
    # source); empty when no children were in the priced party.
    priced_child_ages: Tuple[int, ...] = ()
    provider_id: Optional[str] = None
    distance_km: Optional[float] = None
    link_context: Literal["stay", "property", "location", "none"] = "none"
    lodging_evidence_conflict: bool = False
    # Photos the provider shows for the property (it may include the surroundings);
    # never evidence about the priced room.
    photos: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        title = self.title.strip()
        if not title:
            raise ValueError("title must not be blank")
        _require_positive_amount(self.total_price, role="total_price")
        if self.rating_score is not None and not 0.0 <= self.rating_score <= 10.0:
            raise ValueError("rating_score must be between 0.0 and 10.0")
        object.__setattr__(self, "title", title)

    def to_dict(self) -> Mapping[str, object]:
        return {
            "title": self.title,
            "address": self.address,
            "total_price_text": self.total_price_text,
            "total_price": self.total_price,
            "rating": self.rating,
            "rating_score": self.rating_score,
            "details": self.details,
            "cancellation_evidence": self.cancellation_evidence.value,
            "property_type_evidence": self.property_type_evidence.value,
            "lodging_kind": self.lodging_kind.value,
            "lodging_evidence_conflict": self.lodging_evidence_conflict,
            "bedrooms": self.bedrooms,
            "bathrooms": self.bathrooms,
            "beds": self.beds,
            "link": self.link,
            "link_context": self.link_context,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "review_count": self.review_count,
            "sleeps": self.sleeps,
            "place_types": list(self.place_types),
            "class_label": self.class_label,
            "priced_adults": self.priced_adults,
            "priced_child_ages": list(self.priced_child_ages),
            "provider_id": self.provider_id,
            "distance_km": self.distance_km,
            "photos": list(self.photos),
        }


@dataclass(frozen=True)
class HotelQuerySuccess:
    query: HotelQuery
    applied: AppliedHotelFilters
    raw_count: int
    eligible_count: int
    offers: Tuple[HotelOffer, ...]
    page_errors: Tuple[SearchError, ...] = field(default=(), kw_only=True)
    resolved_place: Optional[str] = None
    place_bounds: Optional[Tuple[float, float, float, float]] = None
    provider_session: Optional[ProviderSessionEvidence] = None
    status: Literal["ok"] = field(init=False, default="ok")

    def __post_init__(self) -> None:
        if self.raw_count < self.eligible_count:
            raise ValueError("raw_count must be >= eligible_count")
        if self.eligible_count < len(self.offers):
            raise ValueError("eligible_count must be >= number of offers")

    def to_dict(self) -> Mapping[str, object]:
        payload = {
            "status": self.status,
            "query": self.query.to_dict(),
            "applied": self.applied.to_dict(),
            "raw_count": self.raw_count,
            "eligible_count": self.eligible_count,
            "resolved_place": self.resolved_place,
            "place_bounds": list(self.place_bounds) if self.place_bounds else None,
            "offers": [offer.to_dict() for offer in self.offers],
        }
        if self.page_errors:
            payload["page_errors"] = [error.to_dict() for error in self.page_errors]
        if self.provider_session is not None:
            payload["provider_session"] = self.provider_session.to_dict()
        return payload


@dataclass(frozen=True)
class HotelQueryFailure:
    query: HotelQuery
    applied: AppliedHotelFilters
    error: SearchError
    provider_session: Optional[ProviderSessionEvidence] = None
    status: Literal["error"] = field(init=False, default="error")

    def to_dict(self) -> Mapping[str, object]:
        payload: dict[str, object] = {
            "status": self.status,
            "query": self.query.to_dict(),
            "applied": self.applied.to_dict(),
            "error": self.error.to_dict(),
        }
        if self.provider_session is not None:
            payload["provider_session"] = self.provider_session.to_dict()
        return payload


HotelQueryResult = Union[HotelQuerySuccess, HotelQueryFailure]

HotelFetchBackend = Literal["booking", "google", "skiplagged"]


@dataclass(frozen=True)
class HotelSearchReport:
    searched_at: datetime
    queries: Tuple[HotelQueryResult, ...]
    currency: str = field(kw_only=True)
    locale: str = FETCH_LANGUAGE
    schema_version: int = field(init=False, default=2)
    provider: HotelProvider = "booking.com"
    price_basis: Literal["total_stay"] = field(init=False, default="total_stay")
    fetch_backend: Optional[HotelFetchBackend] = None
    fetch_ms: Optional[int] = None
    # A point the caller named; offers carry their straight-line distance to it.
    near: Optional[Tuple[float, float]] = None
    max_distance_km: Optional[float] = None
    # A deadline cut a step that left no failed row (for example a second results page).
    deadline_cut: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        _store_naive_utc(self)

    def to_dict(self) -> Mapping[str, object]:
        from viajante.runtime import package_version

        payload: dict[str, object] = {
            "schema_version": self.schema_version,
            "viajante_version": package_version(),
            "provider": self.provider,
            "searched_at": _iso_z(self.searched_at),
            "currency": self.currency,
            "locale": self.locale,
            "price_basis": self.price_basis,
            "fetch_backend": self.fetch_backend,
            "fetch_ms": self.fetch_ms,
            "near": {"lat": self.near[0], "lng": self.near[1]} if self.near else None,
            "max_distance_km": self.max_distance_km,
            "property_matrix": _property_matrix(self.queries),
            "queries": [result.to_dict() for result in self.queries],
        }
        cut = _deadline_stop(
            [r.error.code if isinstance(r, HotelQueryFailure) else None for r in self.queries]
        )
        if cut is None and self.deadline_cut:
            cut = "deadline_seconds cut part of this search: that evidence was not loaded"
        page_failed = any(isinstance(r, HotelQuerySuccess) and r.page_errors for r in self.queries)
        if cut is not None or page_failed:
            payload["coverage"] = SearchCoverage(
                scope={"kind": "submitted_queries", "size": len(self.queries)},
                attempted=len(self.queries),
                succeeded=sum(isinstance(r, HotelQuerySuccess) for r in self.queries),
                empty=sum(
                    isinstance(r, HotelQueryFailure) and r.error.code == SearchErrorCode.NO_RESULTS
                    for r in self.queries
                ),
                failed=sum(
                    isinstance(r, HotelQueryFailure) and r.error.code != SearchErrorCode.NO_RESULTS
                    for r in self.queries
                ),
                complete=False,
                stopping_reason="deadline" if cut else "additional_page_failed",
                unsearched=(
                    f"{cut}; stays outside the submitted finite scope"
                    if cut
                    else "Additional results page(s) failed; their hotel evidence was not loaded"
                ),
            ).to_dict()
        return payload


def _property_key(offer: "HotelOffer") -> Tuple[str, str]:
    return (
        " ".join(offer.title.split()).casefold(),
        " ".join((offer.address or "").split()).casefold(),
    )


def _property_matrix(
    queries: Tuple["HotelQueryResult", ...],
) -> Optional[list[Mapping[str, object]]]:
    """Each property seen in a multi-stay search with its total per stay, or null where absent.

    Built only from the offers each stay returned (its ``top``), so a null means "not among
    them", not "unavailable". Rows are sorted by name so the order carries no price signal.
    Nothing is ranked or chosen.
    """
    if len(queries) < 2:
        return None
    rows: dict[Tuple[str, str], dict] = {}
    for index, result in enumerate(queries):
        if not isinstance(result, HotelQuerySuccess):
            continue
        for offer in result.offers:
            row = rows.setdefault(
                _property_key(offer),
                {
                    "title": offer.title,
                    "address": offer.address,
                    "latitude": offer.latitude,
                    "longitude": offer.longitude,
                    "distance_km": offer.distance_km,
                    "prices": [None] * len(queries),
                },
            )
            if row["prices"][index] is None or offer.total_price < row["prices"][index]:
                row["prices"][index] = offer.total_price
    return [rows[key] for key in sorted(rows)]


@dataclass(frozen=True)
class HotelRoomRate:
    """One bookable room rate as the provider listed it. Never ranked or merged."""

    title: str
    total_price: float
    price_per_night: Optional[float]
    taxes_and_fees: Optional[float]
    occupancy_limit: Optional[int]
    refundable: Optional[bool]
    free_cancellation: Optional[bool]
    bed_types: Tuple[str, ...]
    booking_link: Optional[str]

    def to_dict(self) -> Mapping[str, object]:
        return {
            "title": self.title,
            "total_price": self.total_price,
            "price_per_night": self.price_per_night,
            "taxes_and_fees": self.taxes_and_fees,
            "occupancy_limit": self.occupancy_limit,
            "refundable": self.refundable,
            "free_cancellation": self.free_cancellation,
            "bed_types": list(self.bed_types),
            "booking_link": self.booking_link,
        }


@dataclass(frozen=True)
class HotelRoomsReport:
    searched_at: datetime
    hotel_id: Optional[str]
    check_in: date
    check_out: date
    adults: int
    rooms: int
    currency: str = field(kw_only=True)
    provider: Literal["skiplagged"] = "skiplagged"
    price_basis: Literal["total_stay"] = field(init=False, default="total_stay")
    schema_version: int = field(init=False, default=2)
    requested_name: Optional[str] = None
    name: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    star_rating: Optional[float] = None
    review_rating: Optional[float] = None
    review_count: Optional[int] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    link: Optional[str] = None
    rates: Tuple[HotelRoomRate, ...] = ()
    error: Optional[SearchError] = None
    fetch_ms: Optional[int] = None
    # What the provider echoed, when it did. Absent means the answer did not say.
    answered_adults: Optional[int] = None
    answered_rooms: Optional[int] = None
    answered_check_in: Optional[date] = None
    answered_check_out: Optional[date] = None

    def __post_init__(self) -> None:
        _store_naive_utc(self)

    def to_dict(self) -> Mapping[str, object]:
        payload: dict[str, object] = {
            "schema_version": self.schema_version,
            "provider": self.provider,
            "searched_at": _iso_z(self.searched_at),
            "currency": self.currency,
            "price_basis": self.price_basis,
            "hotel_id": self.hotel_id,
            "requested_name": self.requested_name,
            "name": self.name,
            "address": self.address,
            "city": self.city,
            "star_rating": self.star_rating,
            "review_rating": self.review_rating,
            "review_count": self.review_count,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "link": self.link,
            "check_in": self.check_in.isoformat(),
            "check_out": self.check_out.isoformat(),
            "adults": self.adults,
            "rooms": self.rooms,
            "rates": [rate.to_dict() for rate in self.rates],
            "error": self.error.to_dict() if self.error else None,
            "fetch_ms": self.fetch_ms,
        }
        _put_present(payload, "answered_adults", self.answered_adults)
        _put_present(payload, "answered_rooms", self.answered_rooms)
        if self.answered_check_in is not None:
            payload["answered_check_in"] = self.answered_check_in.isoformat()
        if self.answered_check_out is not None:
            payload["answered_check_out"] = self.answered_check_out.isoformat()
        return payload
