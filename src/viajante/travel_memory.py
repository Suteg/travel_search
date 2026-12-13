"""Small, opt-in historical quotes attached to a saved watch."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from viajante.storage import UnreadableStateError

MAX_HOURS = 168
MAX_BYTES = 256 * 1024
_TIME = "%Y-%m-%dT%H:%M:%SZ"
_HOTEL = ("title", "total_price", "rating_score", "cancellation_evidence", "lodging_kind")
_FLIGHT = ("price", "airline", "flight_numbers", "baggage_buffer", "needs_bag_verify")
_SEGMENT = (
    "origin",
    "destination",
    "departure_date",
    "departure",
    "departure_timezone",
    "arrival_date",
    "arrival",
    "arrival_timezone",
    "flight_number",
    "carrier",
)
_PROOF = ("evidence_id", "source", "currency", "retrieved_at", "fetch_backend")


def now() -> datetime:
    return datetime.now(timezone.utc)


def _select(row: Mapping[str, Any], fields: tuple[str, ...]) -> dict:
    return {key: row[key] for key in fields if key in row}


def _quote(offer: dict, kind: str) -> dict:
    if kind == "hotel":
        return _select(offer, _HOTEL)
    value = _select(offer, _FLIGHT)
    if isinstance(offer.get("evidence"), dict):
        value["evidence"] = _select(offer["evidence"], _PROOF)
    value["legs"] = [
        {"segments": [_select(segment, _SEGMENT) for segment in leg.get("segments") or ()]}
        for leg in offer.get("legs") or ()
    ]
    return value


def from_watch(
    kind: str,
    payload: Mapping[str, Any],
    hours: int,
    observations: list[dict],
) -> Optional[dict]:
    """Only keep complete fresh shops whose priced rows actually reached the log."""
    if (
        not observations
        or payload.get("status") != "ok"
        or payload.get("completeness") != "complete"
    ):
        return None
    if payload.get("cached") or not payload.get("observed_at"):
        return None
    quotes = [
        row for row in payload.get("queries", ()) if row.get("status") == "ok" and row.get("offers")
    ]
    if len(quotes) != len(observations):
        return None
    queries = []
    for row, observed in zip(quotes, observations, strict=True):
        query = {key: value for key, value in row["query"].items() if key != "google_flights_url"}
        if query != observed["query"] or observed["currency"] != payload.get("currency"):
            return None
        queries.append(
            {
                **_select(observed, ("query_key", "query", "filters", "id")),
                "offers": [_quote(offer, kind) for offer in row["offers"]],
            }
        )
    started = datetime.strptime(payload["observed_at"], _TIME).replace(tzinfo=timezone.utc)
    snapshot = {
        "kind": kind,
        "provider": observations[0]["provider"],
        "currency": payload["currency"],
        "observed_at": payload["observed_at"],
        "expires_at": (started + timedelta(hours=hours)).strftime(_TIME),
        "historical": True,
        "queries": queries,
    }
    try:
        if expired(snapshot) or len(encode(snapshot)) > MAX_BYTES:
            return None
    except (UnreadableStateError, ValueError):
        return None
    return snapshot


def encode(data: dict) -> bytes:
    """Use the same compact UTF-8 bytes for the per-snapshot limit and the file."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def expired(snapshot: object) -> bool:
    if not isinstance(snapshot, dict) or snapshot.get("historical") is not True:
        raise UnreadableStateError("the saved travel memory is corrupt")
    try:
        until = datetime.strptime(snapshot["expires_at"], _TIME).replace(tzinfo=timezone.utc)
        observed = datetime.strptime(snapshot["observed_at"], _TIME).replace(tzinfo=timezone.utc)
        if not timedelta() < until - observed <= timedelta(hours=MAX_HOURS):
            raise ValueError
        kind = snapshot["kind"]
        if kind not in ("flight", "hotel") or any(
            not isinstance(snapshot[k], str) or not snapshot[k] for k in ("currency", "provider")
        ):
            raise ValueError
        if not isinstance(snapshot["queries"], list) or not snapshot["queries"]:
            raise ValueError
        for row in snapshot["queries"]:
            if not isinstance(row, dict) or not isinstance(row["query"], dict):
                raise ValueError
            if not isinstance(row["filters"], dict) or not all(
                isinstance(row[key], str) and row[key] for key in ("id", "query_key")
            ):
                raise ValueError
            if not isinstance(row["offers"], list) or not row["offers"]:
                raise ValueError
            for offer in row["offers"]:
                price = offer["price" if kind == "flight" else "total_price"]
                if type(price) not in (int, float) or not math.isfinite(price) or price <= 0:
                    raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise UnreadableStateError("the saved travel memory is corrupt") from exc
    return not observed <= now() < until
