"""The saved home airports, currency and deal filters that ``deals`` falls back to.

One local file, written only when the user asks. No other command reads it, so an
explicit origin elsewhere never changes meaning.
"""

from __future__ import annotations

import json
import math
from typing import Any, Mapping, Optional, Sequence

from viajante.airports import is_known_iata, metro_members, parse_exclude_regions
from viajante.envelope import stamp_local
from viajante.models_common import MAX_STOPS_CHOICES, normalize_currency
from viajante.storage import (
    UnreadableStateError,
    default_state_dir,
    exclusive_lock,
    read_failure_reason,
    read_optional_bytes,
    write_json_atomic,
)

PROFILE_FILE = "profile.json"
SCHEMA_VERSION = 1
PROFILE_FIELDS = (
    "home_airports",
    "currency",
    "max_stops",
    "min_distance_km",
    "exclude_regions",
    "max_price_per_km",
    "min_below_typical_pct",
)


def _path():
    return default_state_dir() / PROFILE_FILE


def parse_origins(value: str | Sequence[str]) -> list[str]:
    """Known airport or metro codes, in order, from a list or a comma-separated string."""
    parts = value.split(",") if isinstance(value, str) else list(value)
    codes = list(dict.fromkeys(str(part).strip().upper() for part in parts if str(part).strip()))
    if not codes:
        raise ValueError("home airports must name at least one IATA or metro code")
    for code in codes:
        if not metro_members(code) and not is_known_iata(code):
            raise ValueError(f"unknown origin IATA code: {code!r}")
    return codes


def deal_number(name: str, value: object, *, ceiling: float = math.inf, zero: bool = True) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not (0 <= value if zero else 0 < value)
        or value > ceiling
    ):
        bound = "" if ceiling == math.inf else f" and at most {ceiling:g}"
        raise ValueError(f"{name} must be a number {'of at least' if zero else 'above'} 0{bound}")
    return value


def check_fields(values: Mapping[str, Any]) -> dict[str, Any]:
    """Normalized copy of the named profile fields. Raises on the first invalid one."""
    checked: dict[str, Any] = {}
    for name, value in values.items():
        if name == "home_airports":
            checked[name] = parse_origins(value)
        elif name == "currency":
            checked[name] = normalize_currency(value)
        elif name == "max_stops":
            if isinstance(value, bool) or value not in MAX_STOPS_CHOICES:
                raise ValueError("max_stops must be 0, 1, or 2")
            checked[name] = value
        elif name == "exclude_regions":
            text = value if isinstance(value, str) else ",".join(value)
            checked[name] = list(parse_exclude_regions(text) or ())
        elif name == "min_distance_km":
            checked[name] = deal_number(name, value)
        elif name == "max_price_per_km":
            checked[name] = deal_number(name, value, zero=False)
        elif name == "min_below_typical_pct":
            checked[name] = deal_number(name, value, ceiling=100)
        else:
            raise ValueError(f"unknown profile field: {name!r}")
    return checked


def read_profile() -> dict[str, Any]:
    """The saved fields. A missing file is empty; any other read or parse failure raises."""
    try:
        raw = read_optional_bytes(_path())
    except OSError as exc:
        raise UnreadableStateError(read_failure_reason(exc, "the saved profile")) from exc
    if raw is None:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
        return check_fields({k: v for k, v in data.items() if k != "schema_version"})
    except (ValueError, TypeError, AttributeError) as exc:
        raise UnreadableStateError("the saved profile file is corrupt") from exc


def update_profile(changes: Mapping[str, Any], *, clear: Sequence[str] = ()) -> dict[str, Any]:
    """Save the named fields and drop the cleared ones. Everything else is kept."""
    unknown = [name for name in clear if name not in (*PROFILE_FIELDS, "all")]
    if unknown:
        raise ValueError(f"clear must name profile fields or all, got {unknown[0]!r}")
    checked = check_fields(changes)
    with exclusive_lock(_path()):
        # Clearing everything never reads, so it also recovers a corrupt file.
        saved = {} if "all" in clear else read_profile()
        for name in clear:
            saved.pop(name, None)
        cap_currency = saved.get("currency")
        saved.update(checked)
        if "max_price_per_km" in saved:
            if "currency" not in saved:
                raise ValueError("max_price_per_km is an amount; save currency with it")
            if "max_price_per_km" not in checked and saved["currency"] != cap_currency:
                raise ValueError(
                    f"max_price_per_km was saved in {cap_currency}; "
                    "pass it again in the new currency or clear it"
                )
        write_json_atomic({"schema_version": SCHEMA_VERSION, **saved}, _path())
    return saved


def manage_profile_tool(
    home_airports: Optional[Sequence[str]] = None,
    *,
    currency: Optional[str] = None,
    max_stops: Optional[int] = None,
    min_distance_km: Optional[float] = None,
    exclude_regions: Optional[str] = None,
    max_price_per_km: Optional[float] = None,
    min_below_typical_pct: Optional[float] = None,
    clear: Optional[Sequence[str]] = None,
) -> dict:
    """Read the saved profile (no arguments), or save and clear the named fields."""
    named = {
        "home_airports": home_airports,
        "currency": currency,
        "max_stops": max_stops,
        "min_distance_km": min_distance_km,
        "exclude_regions": exclude_regions,
        "max_price_per_km": max_price_per_km,
        "min_below_typical_pct": min_below_typical_pct,
    }
    changes = {name: value for name, value in named.items() if value is not None}
    try:
        saved = update_profile(changes, clear=clear or ()) if changes or clear else read_profile()
    except UnreadableStateError as exc:
        return stamp_local(
            {"profile": None, "read_error": exc.reason},
            status="failed",
            completeness="blocked",
            error_code="profile_unreadable",
        )
    return stamp_local({"profile": saved})
