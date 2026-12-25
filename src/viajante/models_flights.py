"""Flight query and trip types, raw Google Flights parse types, flight
offers, per-query outcomes, and the flight search report."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import (
    AbstractSet,
    Callable,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Sized,
    Tuple,
    Union,
)

from viajante.airports import price_per_km, route_distance_km
from viajante.models_common import (
    MAX_STOPS_CHOICES,
    EmptyReason,
    EvidenceCompleteness,
    EvidenceKnowledge,
    FlightCabin,
    OfferEvidence,
    SearchCoverage,
    SearchError,
    SearchErrorCode,
    VsTypical,
    _deadline_stop,
    _iso_z,
    _normalize_iata,
    _put_present,
    _put_truthy,
    _require_airline_codes,
    _require_alliances,
    _require_bag_count,
    _require_cabin,
    _require_occupancy,
    _require_positive_amount,
    _require_price_cap,
    _require_typical_triple,
    _store_naive_utc,
    _store_nearby_label,
    format_typical_deal,
)


def _require_shop_fields(trip: Trip) -> None:
    _require_occupancy(
        adults=trip.adults,
        children=trip.children,
        infants_in_seat=trip.infants_in_seat,
        infants_on_lap=trip.infants_on_lap,
    )
    _require_cabin(trip.cabin)
    _require_bag_count(trip.bags, role="bags")
    _require_bag_count(trip.carry_on, role="carry_on")
    _require_price_cap(trip.price_cap)
    _require_airline_codes(trip.airlines, role="airlines")
    _require_airline_codes(trip.exclude_airlines, role="exclude_airlines")
    _require_alliances(trip.alliances, role="alliances")
    _require_alliances(trip.exclude_alliances, role="exclude_alliances")


def _shop_fields_json(trip: Trip) -> dict[str, object]:
    """Named occupancy, bags, cap, and carrier lists. Zero, unset, or empty stays omitted."""
    payload: dict[str, object] = {}
    for key in ("children", "infants_in_seat", "infants_on_lap"):
        if getattr(trip, key):
            payload[key] = getattr(trip, key)
    for key in ("bags", "carry_on", "price_cap"):
        if getattr(trip, key) is not None:
            payload[key] = getattr(trip, key)
    for key in ("airlines", "exclude_airlines", "alliances", "exclude_alliances"):
        if getattr(trip, key):
            payload[key] = list(getattr(trip, key))
    return payload


@dataclass(frozen=True)
class FlightLeg:
    origin: str
    destination: str
    departure_date: date
    max_stops: int = 1

    def __post_init__(self) -> None:
        origin = _normalize_iata(self.origin, role="origin")
        destination = _normalize_iata(self.destination, role="destination")
        if origin == destination:
            raise ValueError("origin and destination must differ")
        if self.max_stops not in MAX_STOPS_CHOICES:
            raise ValueError("max_stops must be 0, 1, or 2")
        object.__setattr__(self, "origin", origin)
        object.__setattr__(self, "destination", destination)


_HOUR_FIELDS = (
    "earliest_departure_hour",
    "latest_departure_hour",
    "earliest_arrival_hour",
    "latest_arrival_hour",
)
_MINUTE_FIELDS = ("max_duration_minutes", "max_layover_minutes")


@dataclass(frozen=True)
class ProviderShop:
    """Google-side options encoded into a one-way public search.

    Each option is one the public page echoes back, so a missing echo is a markup
    drift, not an unfiltered result. Every bound is a superset of the caller's exact
    local post-filter (Google filters clocks by whole-hour bucket, durations and
    layovers by its own steps), so the local filter still runs on each row.
    """

    max_price: Optional[int] = None
    earliest_departure_hour: Optional[int] = None
    latest_departure_hour: Optional[int] = None
    earliest_arrival_hour: Optional[int] = None
    latest_arrival_hour: Optional[int] = None
    max_duration_minutes: Optional[int] = None
    max_layover_minutes: Optional[int] = None
    less_emissions: bool = False
    hide_separate_tickets: bool = False

    def __post_init__(self) -> None:
        _require_price_cap(self.max_price)
        for name in _HOUR_FIELDS:
            value = getattr(self, name)
            if value is not None and not 0 <= value <= 23:
                raise ValueError(f"{name} must be between 0 and 23")
        for name in _MINUTE_FIELDS:
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"{name} must not be negative")

    def is_empty(self) -> bool:
        return not self.to_dict()

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {}
        for name in ("max_price", *_HOUR_FIELDS, *_MINUTE_FIELDS):
            value = getattr(self, name)
            if value is not None:
                payload[name] = value
        for name in ("less_emissions", "hide_separate_tickets"):
            if getattr(self, name):
                payload[name] = True
        return payload


@dataclass(frozen=True)
class FlightQuery:
    origin: str
    destination: str
    departure_date: date
    max_stops: int = 1
    adults: int = 1
    children: int = 0
    infants_in_seat: int = 0
    infants_on_lap: int = 0
    cabin: FlightCabin = "economy"
    bags: Optional[int] = None
    carry_on: Optional[int] = None
    price_cap: Optional[int] = None
    airlines: Optional[Tuple[str, ...]] = None
    exclude_airlines: Optional[Tuple[str, ...]] = None
    alliances: Optional[Tuple[str, ...]] = None
    exclude_alliances: Optional[Tuple[str, ...]] = None
    nearby_label: Optional[str] = None
    provider: Optional[ProviderShop] = None

    def __post_init__(self) -> None:
        origin = _normalize_iata(self.origin, role="origin")
        destination = _normalize_iata(self.destination, role="destination")
        if origin == destination:
            raise ValueError("origin and destination must differ")
        if self.max_stops not in MAX_STOPS_CHOICES:
            raise ValueError("max_stops must be 0, 1, or 2")
        _require_shop_fields(self)
        object.__setattr__(self, "origin", origin)
        object.__setattr__(self, "destination", destination)
        _store_nearby_label(self)

    @property
    def legs(self) -> Tuple[FlightLeg, ...]:
        return (
            FlightLeg(
                self.origin,
                self.destination,
                self.departure_date,
                self.max_stops,
            ),
        )

    def to_dict(self) -> Mapping[str, object]:
        payload: dict[str, object] = {
            "trip": "one-way",
            "origin": self.origin,
            "destination": self.destination,
            "departure_date": self.departure_date.isoformat(),
            "max_stops": self.max_stops,
            "adults": self.adults,
            "cabin": self.cabin,
        }
        payload.update(_shop_fields_json(self))
        _put_truthy(payload, "nearby_label", self.nearby_label)
        if self.provider is not None and not self.provider.is_empty():
            payload["google_filters"] = self.provider.to_dict()
        return payload


@dataclass(frozen=True)
class RoundTrip:
    origin: str
    destination: str
    departure_date: date
    return_date: date
    max_stops: int = 1
    adults: int = 1
    children: int = 0
    infants_in_seat: int = 0
    infants_on_lap: int = 0
    cabin: FlightCabin = "economy"
    bags: Optional[int] = None
    carry_on: Optional[int] = None
    price_cap: Optional[int] = None
    airlines: Optional[Tuple[str, ...]] = None
    exclude_airlines: Optional[Tuple[str, ...]] = None
    alliances: Optional[Tuple[str, ...]] = None
    exclude_alliances: Optional[Tuple[str, ...]] = None
    nearby_label: Optional[str] = None

    def __post_init__(self) -> None:
        origin = _normalize_iata(self.origin, role="origin")
        destination = _normalize_iata(self.destination, role="destination")
        if origin == destination:
            raise ValueError("origin and destination must differ")
        if self.return_date <= self.departure_date:
            raise ValueError("return_date must be after departure_date")
        if self.max_stops not in MAX_STOPS_CHOICES:
            raise ValueError("max_stops must be 0, 1, or 2")
        _require_shop_fields(self)
        object.__setattr__(self, "origin", origin)
        object.__setattr__(self, "destination", destination)
        _store_nearby_label(self)

    def to_dict(self) -> Mapping[str, object]:
        payload: dict[str, object] = {
            "trip": "rt",
            "origin": self.origin,
            "destination": self.destination,
            "departure_date": self.departure_date.isoformat(),
            "return_date": self.return_date.isoformat(),
            "max_stops": self.max_stops,
            "adults": self.adults,
            "cabin": self.cabin,
        }
        payload.update(_shop_fields_json(self))
        _put_truthy(payload, "nearby_label", self.nearby_label)
        return payload

    @property
    def legs(self) -> Tuple[FlightLeg, FlightLeg]:
        return (
            FlightLeg(self.origin, self.destination, self.departure_date, self.max_stops),
            FlightLeg(self.destination, self.origin, self.return_date, self.max_stops),
        )


@dataclass(frozen=True)
class MultiCity:
    legs: Tuple[FlightLeg, ...]
    adults: int = 1
    children: int = 0
    infants_in_seat: int = 0
    infants_on_lap: int = 0
    cabin: FlightCabin = "economy"
    bags: Optional[int] = None
    carry_on: Optional[int] = None
    price_cap: Optional[int] = None
    airlines: Optional[Tuple[str, ...]] = None
    exclude_airlines: Optional[Tuple[str, ...]] = None
    alliances: Optional[Tuple[str, ...]] = None
    exclude_alliances: Optional[Tuple[str, ...]] = None

    def __post_init__(self) -> None:
        if len(self.legs) < 2:
            raise ValueError("multi-city needs at least two legs")
        dates = [leg.departure_date for leg in self.legs]
        if dates != sorted(dates):
            raise ValueError("multi-city dates must be non-decreasing")
        _require_shop_fields(self)

    def to_dict(self) -> Mapping[str, object]:
        payload: dict[str, object] = {
            "trip": "multi",
            "origin": self.legs[0].origin,
            "destination": self.legs[-1].destination,
            "departure_date": self.legs[0].departure_date.isoformat(),
            "max_stops": max(leg.max_stops for leg in self.legs),
            "adults": self.adults,
            "cabin": self.cabin,
            "legs": [
                {
                    "origin": leg.origin,
                    "destination": leg.destination,
                    "departure_date": leg.departure_date.isoformat(),
                    "max_stops": leg.max_stops,
                }
                for leg in self.legs
            ],
        }
        payload.update(_shop_fields_json(self))
        return payload


Trip = Union[FlightQuery, RoundTrip, MultiCity]


@dataclass(frozen=True)
class RawSegment:
    origin: Optional[str] = None
    destination: Optional[str] = None
    departure: Optional[str] = None
    arrival: Optional[str] = None
    airline: Optional[str] = None
    flight_number: Optional[str] = None
    departure_date: Optional[date] = None
    carrier: Optional[str] = None
    arrival_date: Optional[date] = None
    departure_timezone: Optional[str] = None
    arrival_timezone: Optional[str] = None
    operated_by: Optional[str] = None
    duration_minutes: Optional[int] = None

    def to_dict(self) -> Mapping[str, object]:
        payload: dict[str, object] = {
            "origin": self.origin,
            "destination": self.destination,
            "departure": self.departure,
            "arrival": self.arrival,
            "airline": self.airline,
            "flight_number": self.flight_number,
        }
        if self.departure_date is not None:
            payload["departure_date"] = self.departure_date.isoformat()
        if self.arrival_date is not None:
            payload["arrival_date"] = self.arrival_date.isoformat()
        _put_present(payload, "departure_timezone", self.departure_timezone)
        _put_present(payload, "arrival_timezone", self.arrival_timezone)
        _put_present(payload, "carrier", self.carrier)
        _put_present(payload, "operated_by", self.operated_by)
        _put_present(payload, "duration_minutes", self.duration_minutes)
        return payload


@dataclass(frozen=True)
class RawLayover:
    city: Optional[str] = None
    hours: Optional[float] = None

    def to_dict(self) -> Mapping[str, object]:
        return {"city": self.city, "hours": self.hours}


@dataclass(frozen=True)
class RawJourneyLeg:
    departure: Optional[str]
    arrival: Optional[str]
    duration: Optional[str] = None
    stops: Optional[str] = None
    segments: Tuple[RawSegment, ...] = ()
    layovers: Tuple[RawLayover, ...] = ()

    def to_dict(self) -> Mapping[str, object]:
        return {
            "departure": self.departure,
            "arrival": self.arrival,
            "duration": self.duration,
            "stops": self.stops,
            "segments": [segment.to_dict() for segment in self.segments],
            "layovers": [layover.to_dict() for layover in self.layovers],
        }


def _located_layover(layover: RawLayover) -> bool:
    return bool(layover.city and layover.city.strip())


def _offer_completeness(
    legs: Sequence[RawJourneyLeg],
    *,
    stops_count: Optional[int],
    checked_bags: Optional[int],
    carry_on: Optional[int],
    expected_journeys: int,
) -> EvidenceCompleteness:
    segments = tuple(segment for leg in legs for segment in leg.segments)
    journeys_complete = len(legs) == expected_journeys
    segments_complete = journeys_complete and all(leg.segments for leg in legs)

    def known(predicate: bool) -> EvidenceKnowledge:
        return "known" if predicate else "unknown"

    if len(legs) > 1:
        layovers_known = journeys_complete and all(
            leg.segments
            and sum(_located_layover(layover) for layover in leg.layovers) >= len(leg.segments) - 1
            for leg in legs
        )
    else:
        located = sum(_located_layover(layover) for leg in legs for layover in leg.layovers)
        layovers_known = journeys_complete and (
            stops_count == 0
            or (stops_count is not None and stops_count > 0 and located >= stops_count)
        )
    return EvidenceCompleteness(
        segment_airports=known(
            segments_complete
            and all(segment.origin and segment.destination for segment in segments)
        ),
        segment_operators=known(segments_complete and all(segment.airline for segment in segments)),
        flight_numbers=known(
            segments_complete and all(segment.flight_number for segment in segments)
        ),
        segment_clocks=known(
            segments_complete and all(segment.departure and segment.arrival for segment in segments)
        ),
        segment_dates=known(
            segments_complete
            and all(segment.departure_date and segment.arrival_date for segment in segments)
        ),
        segment_timezones=known(
            segments_complete
            and all(segment.departure_timezone and segment.arrival_timezone for segment in segments)
        ),
        layovers=known(layovers_known),
        baggage=known(checked_bags is not None or carry_on is not None),
    )


@dataclass(frozen=True)
class FlightOffer:
    airline: Optional[str]
    departure: Optional[str]
    arrival: Optional[str]
    price_text: str
    price: float
    duration: Optional[str]
    duration_hours: Optional[float]
    stops: Optional[str]
    stops_count: Optional[int]
    baggage_buffer: int
    needs_bag_verify: bool
    layover_city: Optional[str] = None
    layover_hours: Optional[float] = None
    flight_numbers: Optional[Tuple[str, ...]] = None
    booking_token: Optional[str] = None
    google_flights_url: Optional[str] = None
    legs: Tuple[RawJourneyLeg, ...] = ()
    typical: Optional[float] = None
    vs_typical: Optional[VsTypical] = None
    vs_typical_pct: Optional[int] = None
    checked_bags: Optional[int] = None
    carry_on: Optional[int] = None
    evidence: Optional[OfferEvidence] = None
    completeness: Optional[EvidenceCompleteness] = None

    def __post_init__(self) -> None:
        _require_positive_amount(self.price, role="price")
        if self.baggage_buffer < 0:
            raise ValueError("baggage_buffer must not be negative")
        if self.baggage_buffer > 0 and not self.needs_bag_verify:
            raise ValueError("a baggage buffer only applies to a carrier flagged for verification")
        _require_typical_triple(self.typical, self.vs_typical, self.vs_typical_pct)
        _require_bag_count(self.checked_bags, role="checked_bags")
        _require_bag_count(self.carry_on, role="carry_on")
        if not self.legs:
            layovers: Tuple[RawLayover, ...] = ()
            if self.layover_city is not None or self.layover_hours is not None:
                layovers = (RawLayover(city=self.layover_city, hours=self.layover_hours),)
            object.__setattr__(
                self,
                "legs",
                (
                    RawJourneyLeg(
                        departure=self.departure,
                        arrival=self.arrival,
                        duration=self.duration,
                        stops=self.stops,
                        layovers=layovers,
                    ),
                ),
            )
        if self.completeness is None:
            expected_journeys = len(self.legs)
            if self.evidence is not None:
                query = self.evidence.query
                if query.get("trip") == "rt":
                    expected_journeys = 2
                elif query.get("trip") == "multi":
                    query_legs = query["legs"]
                    expected_journeys = len(query_legs) if isinstance(query_legs, Sized) else 0
            object.__setattr__(
                self,
                "completeness",
                _offer_completeness(
                    self.legs,
                    stops_count=self.stops_count,
                    checked_bags=self.checked_bags,
                    carry_on=self.carry_on,
                    expected_journeys=expected_journeys,
                ),
            )

    def typical_deal(self, currency: str) -> Optional[str]:
        return format_typical_deal(self.vs_typical, self.typical, self.vs_typical_pct, currency)

    def to_dict(self, currency: str) -> Mapping[str, object]:
        lead = self.legs[0]
        two_stop = self.stops_count is not None and self.stops_count >= 2
        payload: dict[str, object] = {
            "airline": self.airline,
            "departure": lead.departure,
            "arrival": lead.arrival,
            "price_text": self.price_text,
            "price": self.price,
            "typical": self.typical,
            "vs_typical": self.vs_typical,
            "vs_typical_pct": self.vs_typical_pct,
            "typical_deal": self.typical_deal(currency),
            "duration": self.duration,
            "duration_hours": self.duration_hours,
            "stops": self.stops,
            "stops_count": self.stops_count,
            "layover_city": None if two_stop else self.layover_city,
            "layover_hours": None if two_stop else self.layover_hours,
            "flight_numbers": list(self.flight_numbers) if self.flight_numbers else None,
            "booking_token": self.booking_token,
            "baggage_buffer": self.baggage_buffer,
            "needs_bag_verify": self.needs_bag_verify,
            "legs": [leg.to_dict() for leg in self.legs],
            "evidence": self.evidence.to_dict() if self.evidence else None,
            "completeness": self.completeness.to_dict() if self.completeness else None,
        }
        _put_truthy(payload, "google_flights_url", self.google_flights_url)
        _put_present(payload, "checked_bags", self.checked_bags)
        _put_present(payload, "carry_on", self.carry_on)
        return payload


@dataclass(frozen=True)
class StopsCompareSide:
    """Cheapest parsed offer in one stop bucket. Cabin fare only; never invented."""

    price_text: str
    price: float
    duration: Optional[str]
    duration_hours: Optional[float]
    airline: Optional[str]
    stops: Optional[str]
    stops_count: int
    departure: Optional[str] = None
    arrival: Optional[str] = None
    layover_city: Optional[str] = None
    layover_hours: Optional[float] = None

    def __post_init__(self) -> None:
        _require_positive_amount(self.price, role="price")
        if self.stops_count not in (0, 1):
            raise ValueError("stops_count must be 0 or 1")

    def to_dict(self) -> Mapping[str, object]:
        return {
            "airline": self.airline,
            "departure": self.departure,
            "arrival": self.arrival,
            "price_text": self.price_text,
            "price": self.price,
            "duration": self.duration,
            "duration_hours": self.duration_hours,
            "stops": self.stops,
            "stops_count": self.stops_count,
            "layover_city": self.layover_city,
            "layover_hours": self.layover_hours,
        }

    @classmethod
    def from_offer(cls, offer: FlightOffer) -> "StopsCompareSide":
        if offer.stops_count not in (0, 1):
            raise ValueError("stops compare side is only nonstop or 1-stop")
        return cls(
            price_text=offer.price_text,
            price=offer.price,
            duration=offer.duration,
            duration_hours=offer.duration_hours,
            airline=offer.airline,
            stops=offer.stops,
            stops_count=offer.stops_count,
            departure=offer.departure,
            arrival=offer.arrival,
            layover_city=offer.layover_city,
            layover_hours=offer.layover_hours,
        )


@dataclass(frozen=True)
class StopsCompare:
    """Cheapest nonstop vs cheapest 1-stop from one parsed offer set."""

    nonstop: Optional[StopsCompareSide] = None
    one_stop: Optional[StopsCompareSide] = None

    def __post_init__(self) -> None:
        if self.nonstop is None and self.one_stop is None:
            raise ValueError("stops_compare needs a nonstop or 1-stop side")
        if self.nonstop is not None and self.nonstop.stops_count != 0:
            raise ValueError("nonstop side must have stops_count 0")
        if self.one_stop is not None and self.one_stop.stops_count != 1:
            raise ValueError("one_stop side must have stops_count 1")

    def to_dict(self) -> Mapping[str, object]:
        payload: dict[str, object] = {}
        if self.nonstop is not None:
            payload["nonstop"] = self.nonstop.to_dict()
        if self.one_stop is not None:
            payload["one_stop"] = self.one_stop.to_dict()
        return payload


PriceLevel = Literal["low", "typical", "high"]


@dataclass(frozen=True)
class PriceInsight:
    """Google's own price level for one results page. Not a forecast."""

    level: PriceLevel
    lowest: Optional[float]
    typical_range: Optional[Tuple[float, float]]
    currency: str
    page_label: str
    history: Optional[Tuple[Tuple[str, float], ...]] = None
    source: str = "google_flights"

    def __post_init__(self) -> None:
        if self.level not in ("low", "typical", "high"):
            raise ValueError("price insight level must be low, typical, or high")
        if self.source != "google_flights":
            raise ValueError("price insight source is google_flights")
        if not self.currency:
            raise ValueError("price insight currency is required")
        if self.typical_range is not None:
            low, high = self.typical_range
            if low > high:
                raise ValueError("typical range low must be <= high")

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "level": self.level,
            "lowest": self.lowest,
            "typical_range": list(self.typical_range) if self.typical_range is not None else None,
            "currency": self.currency,
            "page_label": self.page_label,
            "history": (
                None
                if self.history is None
                else [{"date": day, "price": price} for day, price in self.history]
            ),
        }


def offer_signals(
    price: float, distance_km: Optional[int], insight: Optional[PriceInsight], currency: str
) -> dict[str, object]:
    """Price per km, and the gap below Google's typical low. Only what is proven is present."""
    payload: dict[str, object] = {}
    _put_present(payload, "price_per_km", price_per_km(price, distance_km))
    if insight is not None and insight.typical_range and insight.currency == currency:
        low = insight.typical_range[0]
        if price < low:
            payload["below_typical_low_amount"] = round(low - price, 2)
            payload["below_typical_low_pct"] = round((low - price) / low * 100, 1)
    return payload


RECOMMENDATION_SCHEMA_VERSION = 2

RELAX_ORDER: Tuple[str, ...] = (
    "arrive_before",
    "arrive_after",
    "depart_after",
    "depart_before",
    "depart_window",
    "max_duration",
    "carry_on",
    "bags",
    "max_stops",
)
Status = Literal["met", "unmet", "unknown"]
PriceComparison = Literal["compared", "skipped_mixed_currency", "skipped_unknown_currency"]


@dataclass(frozen=True)
class Requirements:
    """Hard requirements the caller named. ``None`` means not stated."""

    max_stops: Optional[int] = None
    depart_window: Optional[Tuple[int, int]] = None
    depart_after: Optional[int] = None
    arrive_before: Optional[int] = None
    depart_before: Optional[int] = None
    arrive_after: Optional[int] = None
    max_duration: Optional[float] = None
    carry_on: Optional[int] = None
    bags: Optional[int] = None

    def stated(self) -> Tuple[str, ...]:
        return tuple(name for name in RELAX_ORDER if getattr(self, name) is not None)

    def describe(self, name: str) -> object:
        value = getattr(self, name)
        if name == "depart_window":
            return f"{_hhmm(value[0])}-{_hhmm(value[1])}"
        if name in ("depart_after", "arrive_before", "depart_before", "arrive_after"):
            return _hhmm(value)
        return value

    def to_dict(self) -> Mapping[str, object]:
        return {name: self.describe(name) for name in self.stated()}


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


@dataclass(frozen=True)
class ShortlistEntry:
    labels: Tuple[str, ...]
    offer: FlightOffer
    score: float
    breakdown: Mapping[str, Optional[float]]
    requirements: Mapping[str, Status]
    highlights: Tuple[str, ...]
    tradeoffs: Tuple[str, ...]
    departure_slot: Optional[str]

    def to_dict(self, listed_ids: AbstractSet[str], currency: str) -> Mapping[str, object]:
        """Reference the offer by ``evidence_id``; embed it when ``offers`` does not list it.

        An offer without evidence cannot be matched, so it is embedded too.
        """
        evidence_id = self.offer.evidence.evidence_id if self.offer.evidence else None
        payload: dict[str, object] = {
            "labels": list(self.labels),
            "evidence_id": evidence_id,
            "google_flights_url": self.offer.google_flights_url,
            "score": self.score,
            "breakdown": dict(self.breakdown),
            "departure_slot": self.departure_slot,
            "requirements": dict(self.requirements),
            "highlights": list(self.highlights),
            "tradeoffs": list(self.tradeoffs),
        }
        if evidence_id is None or evidence_id not in listed_ids:
            payload["offer"] = self.offer.to_dict(currency)
        return payload


@dataclass(frozen=True)
class Recommendation:
    requirements: Requirements
    relaxed_requirements: Tuple[str, ...]
    weights: Mapping[str, float]
    price_comparison: PriceComparison
    compared: int
    duplicates_removed: int
    slow_connections_hidden: int
    entries: Tuple[ShortlistEntry, ...]
    notes: Tuple[str, ...]
    schema_version: int = RECOMMENDATION_SCHEMA_VERSION

    def map_offers(self, fn: Callable[[FlightOffer], FlightOffer]) -> "Recommendation":
        return replace(
            self, entries=tuple(replace(entry, offer=fn(entry.offer)) for entry in self.entries)
        )

    def to_dict(self, listed_ids: AbstractSet[str], currency: str) -> Mapping[str, object]:
        """Compact payload: an offer in the query's ``offers`` is referenced, not embedded.

        ``listed_ids`` holds the ``evidence_id`` of every offer the query serializes; the
        currency formats an embedded offer. Weights are emitted only when price is not
        compared, since that is the only case where they differ from ``SCORE_WEIGHTS``.
        """
        payload: dict[str, object] = {
            "schema_version": self.schema_version,
            "requirements": dict(self.requirements.to_dict()),
            "relaxed_requirements": list(self.relaxed_requirements),
            "price_comparison": self.price_comparison,
            "compared": self.compared,
            "duplicates_removed": self.duplicates_removed,
            "slow_connections_hidden": self.slow_connections_hidden,
            "shortlist": [entry.to_dict(listed_ids, currency) for entry in self.entries],
            "notes": list(self.notes),
        }
        if self.price_comparison != "compared":
            payload["weights"] = dict(self.weights)
        return payload


# Google prices child/infant parties client-side, so the public page inlines
# fewer itineraries for them than for adults alone — sometimes none, even on
# routes with flights. Below this many raw cards the board is thin enough
# that the absence of a fare proves nothing.
THIN_CHILD_PARTY_RAW_LIMIT = 10

CHILD_PARTY_THIN_WARNING = (
    "child_party_thin_results: Google prices parties with children or infants "
    "client-side and the page inlines fewer itineraries for them, sometimes "
    "none. An empty or thin result here does not mean there are no flights; "
    "an adults-only search shows the schedule."
)


def _child_party_warnings(query: Trip, raw_count: int | None) -> Tuple[str, ...]:
    if not (query.children or query.infants_in_seat or query.infants_on_lap):
        return ()
    if raw_count is not None and raw_count >= THIN_CHILD_PARTY_RAW_LIMIT:
        return ()
    return (CHILD_PARTY_THIN_WARNING,)


@dataclass(frozen=True)
class QuerySuccess:
    query: Trip
    raw_count: int
    eligible_count: int
    offers: Tuple[FlightOffer, ...]
    google_flights_url: Optional[str] = None
    stops_compare: Optional[StopsCompare] = None
    empty_reason: Optional[EmptyReason] = None
    recommendation: Optional[Recommendation] = None
    page_errors: Tuple[SearchError, ...] = ()
    scope_bound: bool = False
    nearby_dates: Optional[NearbyDates] = None
    price_insight: Optional[PriceInsight] = None
    price_insight_error: Optional[Literal["markup_drift"]] = None
    warnings: Tuple[str, ...] = ()
    status: Literal["ok"] = field(init=False, default="ok")

    def __post_init__(self) -> None:
        if self.raw_count < self.eligible_count:
            raise ValueError("raw_count must be >= eligible_count")
        if self.eligible_count < len(self.offers):
            raise ValueError("eligible_count must be >= number of offers")
        if self.empty_reason is not None and self.offers:
            raise ValueError("empty_reason applies only to a query with no offers")
        if self.price_insight_error not in (None, "markup_drift"):
            raise ValueError("price_insight_error must be markup_drift")
        if self.price_insight is not None and self.price_insight_error is not None:
            raise ValueError("price_insight_error applies only when price_insight is absent")
        if not self.warnings:
            object.__setattr__(
                self, "warnings", _child_party_warnings(self.query, self.raw_count)
            )

    def to_dict(self, currency: str) -> Mapping[str, object]:
        query = dict(self.query.to_dict())
        if self.google_flights_url:
            query["google_flights_url"] = self.google_flights_url
        distance = route_distance_km(*((leg.origin, leg.destination) for leg in self.query.legs))
        payload: dict[str, object] = {
            "status": self.status,
            "query": query,
            "raw_count": self.raw_count,
            "eligible_count": self.eligible_count,
            "offers": [
                {
                    **offer.to_dict(currency),
                    **offer_signals(offer.price, distance, self.price_insight, currency),
                }
                for offer in self.offers
            ],
        }
        _put_present(payload, "distance_km", distance)
        if self.page_errors:
            payload["page_errors"] = [error.to_dict() for error in self.page_errors]
        if self.scope_bound:
            payload["scope_bound"] = True
        if self.stops_compare is not None:
            payload["stops_compare"] = self.stops_compare.to_dict()
        if self.recommendation is not None:
            listed = {offer.evidence.evidence_id for offer in self.offers if offer.evidence}
            payload["recommendation"] = self.recommendation.to_dict(listed, currency)
        payload["price_insight"] = (
            self.price_insight.to_dict() if self.price_insight is not None else None
        )
        _put_present(payload, "price_insight_error", self.price_insight_error)
        _put_present(payload, "empty_reason", self.empty_reason)
        if self.warnings:
            payload["warnings"] = list(self.warnings)
        if self.nearby_dates is not None:
            payload["nearby_dates"] = self.nearby_dates.to_dict()
        return payload


@dataclass(frozen=True)
class QueryFailure:
    query: Trip
    error: SearchError
    google_flights_url: Optional[str] = None
    nearby_dates: Optional[NearbyDates] = None
    warnings: Tuple[str, ...] = ()
    status: Literal["error"] = field(init=False, default="error")

    def __post_init__(self) -> None:
        # A provider-empty answer for a child party is the thin-board case:
        # it must not be read as "no flights on this route".
        if not self.warnings and self.error.code == SearchErrorCode.NO_RESULTS:
            object.__setattr__(self, "warnings", _child_party_warnings(self.query, None))

    def to_dict(self) -> Mapping[str, object]:
        query = dict(self.query.to_dict())
        if self.google_flights_url:
            query["google_flights_url"] = self.google_flights_url
        payload: dict[str, object] = {
            "status": self.status,
            "query": query,
            "error": self.error.to_dict(),
        }
        if self.warnings:
            payload["warnings"] = list(self.warnings)
        if self.nearby_dates is not None:
            payload["nearby_dates"] = self.nearby_dates.to_dict()
        return payload


@dataclass(frozen=True)
class NearbyDatePrice:
    """One day in a flight search's nearby-date grid. Price is the day's cheapest owned fare."""

    departure_date: date
    offset_days: int
    price: Optional[float] = None
    delta: Optional[float] = None
    return_date: Optional[date] = None
    cheapest: bool = False
    status: Literal["ok", "empty", "error"] = "ok"
    empty_reason: Optional[EmptyReason] = None
    error: Optional[SearchError] = None

    def to_dict(self) -> Mapping[str, object]:
        payload: dict[str, object] = {
            "date": self.departure_date.isoformat(),
            "offset_days": self.offset_days,
            "price": self.price,
            "delta": self.delta,
            "status": self.status,
            "cheapest": self.cheapest,
        }
        if self.return_date is not None:
            payload["return_date"] = self.return_date.isoformat()
        _put_present(payload, "empty_reason", self.empty_reason)
        if self.error is not None:
            payload["error"] = self.error.to_dict()
        return payload


@dataclass(frozen=True)
class NearbyDates:
    """±N cheapest fares around the requested departure. Deltas use that day's owned fare."""

    days: int
    requested_date: date
    prices: Tuple[NearbyDatePrice, ...]
    cheapest_date: Optional[date] = None
    nights: Optional[int] = None

    def __post_init__(self) -> None:
        if self.days < 1:
            raise ValueError("nearby_dates.days must be at least 1")
        if not self.prices:
            raise ValueError("nearby_dates needs at least one day")

    def to_dict(self) -> Mapping[str, object]:
        payload: dict[str, object] = {
            "days": self.days,
            "requested_date": self.requested_date.isoformat(),
            "cheapest_date": None if self.cheapest_date is None else self.cheapest_date.isoformat(),
            "prices": [row.to_dict() for row in self.prices],
        }
        _put_present(payload, "nights", self.nights)
        return payload


QueryResult = Union[QuerySuccess, QueryFailure]

FetchBackend = Literal["sweep", "detail", "browser"]


def _query_coverage(results: Sequence[QueryResult]) -> SearchCoverage:
    cut = _deadline_stop(
        [result.error.code if isinstance(result, QueryFailure) else None for result in results]
    )
    scope_bound = any(isinstance(result, QuerySuccess) and result.scope_bound for result in results)
    multi_bound = next(
        (
            result.query
            for result in results
            if isinstance(result, QuerySuccess)
            and result.scope_bound
            and isinstance(result.query, MultiCity)
        ),
        None,
    )
    page_cut = any(
        isinstance(result, QuerySuccess)
        and any(error.code == SearchErrorCode.DEADLINE for error in result.page_errors)
        for result in results
    )
    if page_cut and cut is None:
        cut = "optional package expansion did not finish before deadline_seconds"
    succeeded = sum(isinstance(result, QuerySuccess) for result in results)
    empty = sum(
        isinstance(result, QueryFailure) and result.error.code == SearchErrorCode.NO_RESULTS
        for result in results
    )
    failed = len(results) - succeeded - empty
    partial = failed > 0 or any(
        isinstance(result, QuerySuccess) and result.page_errors for result in results
    )
    return SearchCoverage(
        scope={
            "kind": "submitted_queries",
            "size": len(results),
            # Same ~8-selection budget as the transport's click cap.
            **(
                {"multi_city_leader_limit": max(2, 8 // (len(multi_bound.legs) - 1))}
                if multi_bound is not None
                else {"public_page_outbound_limit": 8}
                if scope_bound
                else {}
            ),
        },
        attempted=len(results),
        succeeded=succeeded,
        empty=empty,
        failed=failed,
        complete=cut is None and not scope_bound and not partial,
        strategy="heuristic" if scope_bound else "finite",
        stopping_reason="deadline"
        if cut is not None
        else "bounded_multi_city_leaders"
        if multi_bound is not None
        else "bounded_outbound_board"
        if scope_bound
        else "partial_results"
        if partial
        else "completed_scope",
        unsearched=(
            "queries outside the submitted finite scope"
            if cut is None
            else f"{cut}; queries outside the submitted finite scope"
        ),
    )


@dataclass(frozen=True)
class SearchReport:
    searched_at: datetime
    queries: Tuple[QueryResult, ...]
    currency: str = field(kw_only=True)
    locale: str = "en"
    fetch_backend: Optional[FetchBackend] = None
    fetch_ms: Optional[int] = None
    coverage: Optional[SearchCoverage] = None
    schema_version: int = field(init=False, default=2)

    def __post_init__(self) -> None:
        _store_naive_utc(self)
        if self.coverage is None:
            object.__setattr__(self, "coverage", _query_coverage(self.queries))

    def to_dict(self) -> Mapping[str, object]:
        return {
            "schema_version": self.schema_version,
            "searched_at": _iso_z(self.searched_at),
            "currency": self.currency,
            "locale": self.locale,
            "fetch_backend": self.fetch_backend,
            "fetch_ms": self.fetch_ms,
            "coverage": self.coverage.to_dict() if self.coverage else None,
            "queries": [
                result.to_dict(currency=self.currency)
                if isinstance(result, QuerySuccess)
                else result.to_dict()
                for result in self.queries
            ],
        }
