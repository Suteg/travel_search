"""On-demand re-run of a saved flight or hotel query, compared with its last observation.

User-triggered only: no scheduler, no notification, no background loop. A watch is
a named set of ``search_flights`` / ``search_hotels`` tool arguments. Running it
bypasses the replay cache, respects the cooldown and one-search lock, and
records what that search really returned.
"""

from __future__ import annotations

import inspect
import json
import re
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional

from viajante import travel_memory
from viajante.control import (
    SearchControl,
    active,
    check_cancelled,
    current_control,
    validate_deadline_seconds,
)
from viajante.envelope import ENVELOPE_KEYS, stamp_local
from viajante.evidence import record
from viajante.history import (
    DEFAULT_OBSERVATION_LIMIT,
    SCHEMA_VERSION,
    change_between,
    forced_recording,
    price_history,
    read_observations,
    short_reason,
)
from viajante.mcp_handlers import check_search_params, search_flights_tool, search_hotels_tool
from viajante.storage import (
    UnreadableStateError,
    default_state_dir,
    exclusive_lock,
    read_failure_reason,
    read_optional_bytes,
    write_bytes_atomic,
)

WATCHES_FILE = "price-watches.json"
MAX_WATCHES = 50
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# Same kind words as price_history and the stored observations.
_TOOLS: dict[str, Callable[..., Mapping[str, object]]] = {
    "flight": search_flights_tool,
    "hotel": search_hotels_tool,
}
_TOOL_NAMES = {"flight": "search_flights", "hotel": "search_hotels"}


def _path():
    return default_state_dir() / WATCHES_FILE


def _load() -> dict[str, dict]:
    """Saved watches. A missing file is empty; any other read or parse failure raises."""
    try:
        raw = read_optional_bytes(_path())
    except OSError as exc:
        raise UnreadableStateError(read_failure_reason(exc, "saved watches")) from exc
    if raw is None:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        data = None
    watches = data.get("watches") if isinstance(data, dict) else None
    if not isinstance(watches, dict) or not all(
        isinstance(spec, dict)
        and isinstance(spec.get("kind"), str)
        and spec["kind"] in _TOOLS
        and isinstance(spec.get("params"), dict)
        for spec in watches.values()
    ):
        raise UnreadableStateError("the saved watches file is corrupt")
    return watches


def _store(watches: Mapping[str, dict]) -> None:
    # Reads never write. Physical expiry happens on the next watch-file update.
    for spec in watches.values():
        if "memory" in spec and travel_memory.expired(spec["memory"]):
            del spec["memory"]
    data = {"schema_version": SCHEMA_VERSION, "watches": dict(watches)}
    write_bytes_atomic(travel_memory.encode(data), _path())


def list_watches() -> list[dict]:
    return [
        {"name": name, **{k: v for k, v in spec.items() if k != "memory"}}
        for name, spec in sorted(_load().items())
    ]


def get_travel_memory_tool(name: Optional[str] = None) -> dict:
    """A local read. Historical snapshots never enter the current search ledger."""
    try:
        watches = _load()
        if name is None:
            rows = [
                {
                    "name": key,
                    **{
                        field: spec["memory"][field]
                        for field in ("observed_at", "expires_at", "kind", "currency")
                    },
                }
                for key, spec in sorted(watches.items())
                if "memory" in spec and not travel_memory.expired(spec["memory"])
            ]
            return stamp_local({"memories": rows})
        if not _NAME.fullmatch(name):
            raise ValueError("name must be a watch name")
        spec = watches.get(name, {})
        item = spec.get("memory")
        state = "missing"
        if "memory" in spec:
            state = "expired" if travel_memory.expired(item) else "stored"
        return stamp_local(
            {"name": name, "state": state, "memory": item if state == "stored" else None}
        )
    except UnreadableStateError as exc:
        return stamp_local(
            {"read_error": exc.reason, "memories" if name is None else "memory": None},
            status="failed",
            completeness="blocked",
            error_code="watches_unreadable",
        )


def _remember(name: str, spec: dict, snapshot: dict) -> bool:
    with exclusive_lock(_path()):
        watches = _load()
        if watches.get(name) != spec:
            return False
        check_cancelled()
        watches[name]["memory"] = snapshot
        _store(watches)
        return "memory" in watches[name]


def remove_watch(name: str) -> bool:
    with exclusive_lock(_path()):
        watches = _load()
        if watches.pop(name, None) is None:
            return False
        _store(watches)
    return True


def save_watch(name: str, kind: str, params: Mapping[str, Any]) -> dict:
    """Validate and save a watch. Saving under an existing name replaces that watch."""
    if not _NAME.match(name):
        raise ValueError("watch name must be 1-64 letters, digits, '.', '_' or '-'")
    if kind not in _TOOLS:
        raise ValueError("kind must be flight or hotel")
    if "since_result" in params or "incremental" in params:
        raise ValueError("watch params cannot include since_result or incremental")
    if "proxy" in params:
        raise ValueError("params.proxy is not stored in a watch; it may carry credentials")
    try:
        inspect.signature(_TOOLS[kind]).bind(**params)
    except TypeError as exc:
        raise ValueError(f"params do not match {_TOOL_NAMES[kind]}: {exc}") from exc
    check_search_params(_TOOLS[kind], params)
    spec = {
        "kind": kind,
        "params": dict(params),
        "saved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    with exclusive_lock(_path()):
        watches = _load()
        if name not in watches and len(watches) >= MAX_WATCHES:
            raise ValueError(f"at most {MAX_WATCHES} watches; remove one first")
        watches[name] = spec
        _store(watches)
    return spec


def _query_identity(query: object) -> tuple:
    if not isinstance(query, Mapping):
        return ()
    return tuple(
        query.get(key) for key in ("trip", "origin", "destination", "departure_date", "return_date")
    )


def _flight_insights(payload: Mapping[str, Any]) -> dict[tuple, tuple[object, object]]:
    found: dict[tuple, tuple[object, object]] = {}
    for row in payload.get("queries") or ():
        if not isinstance(row, Mapping) or row.get("status") != "ok":
            continue
        found[_query_identity(row.get("query"))] = (
            row.get("price_insight"),
            row.get("price_insight_error"),
        )
    return found


def _errors(payload: Mapping[str, Any]) -> list[dict]:
    rows = payload.get("queries") or ()
    return [
        {key: row["error"].get(key) for key in ("code", "message", "rate_limited")}
        for row in rows
        if isinstance(row, Mapping) and row.get("status") == "error"
    ]


def watch_price_tool(
    name: Optional[str] = None,
    *,
    kind: Optional[str] = None,
    params: Optional[Mapping[str, Any]] = None,
    remember_hours: Optional[int] = None,
) -> dict:
    """List watches (no name), save one (kind + params), or re-run one and report change.

    ``kind`` is ``flight`` or ``hotel``, as in price_history.
    """
    if remember_hours is not None:
        if (
            name is None
            or type(remember_hours) is not int
            or not 1 <= remember_hours <= travel_memory.MAX_HOURS
        ):
            raise ValueError(
                "remember_hours requires a named watch and an integer "
                f"from 1 to {travel_memory.MAX_HOURS}"
            )
    if name is None:
        if kind is not None or params is not None:
            raise ValueError("name is required to save a watch")
        try:
            return stamp_local({"watches": list_watches()})
        except UnreadableStateError as exc:
            return stamp_local(
                {"watches": None, "read_error": exc.reason},
                status="failed",
                completeness="blocked",
                error_code="watches_unreadable",
            )
    if (kind is None) != (params is None):
        raise ValueError("pass kind and params together to save a watch")
    if kind is not None and params is not None:
        save_watch(name, kind, params)
    spec = _load().get(name)
    if spec is None:
        raise ValueError(f"no watch named {name!r}; save one with kind and params")
    validate_deadline_seconds(spec["params"].get("deadline_seconds"))
    with active(current_control() or SearchControl()), forced_recording() as written:
        # Remove only the replay wrapper; preparation and the search lock still run.
        payload = _TOOLS[spec["kind"]].__wrapped__(**spec["params"])  # type: ignore[attr-defined]
    read_error: Optional[str] = None
    try:
        stored = read_observations()
    except UnreadableStateError as exc:
        stored, read_error = [], short_reason(exc)
    insights = _flight_insights(payload) if spec["kind"] == "flight" else {}
    results = []
    position = {row["id"]: index for index, row in enumerate(stored)}
    stored_ids = {row["id"] for row in written.entries}
    for entry in [*written.entries, *written.unsaved]:
        before = stored[: position.get(entry["id"], len(stored))]
        earlier = [
            row
            for row in before
            if row["query_key"] == entry["query_key"] and row["currency"] == entry["currency"]
        ]
        result: dict[str, Any] = {
            "kind": entry["kind"],
            "query_key": entry["query_key"],
            "query": entry["query"],
            "currency": entry["currency"],
            "current": {"observed_at": entry["observed_at"], "cheapest": entry["cheapest"]},
            "change": change_between(earlier[-1], entry) if earlier else None,
            "recorded": entry["id"] in stored_ids,
        }
        if spec["kind"] == "flight":
            insight, insight_error = insights.get(_query_identity(entry["query"]), (None, None))
            result["price_insight"] = insight
            if insight_error is not None:
                result["price_insight_error"] = insight_error
        if read_error is not None:
            result["note"] = "history could not be read; no comparison"
        elif not earlier:
            result["note"] = "First observation of this query in this currency; nothing to compare."
            if any(
                row["query_key"] == entry["query_key"] and row["currency"] != entry["currency"]
                for row in stored
            ):
                result["note"] += " Observations in other currencies are never compared."
        results.append(result)
    out: dict[str, Any] = {
        "name": name,
        "kind": spec["kind"],
        "cached": False,
        "recorded": len(written.entries),
        "results": results,
        "errors": _errors(payload),
    }
    out.update({key: payload.get(key) for key in ENVELOPE_KEYS})
    if read_error is not None:
        out["read_error"] = read_error
        if out["status"] == "ok":
            out["completeness"] = "partial"
    if not results and not out["errors"]:
        out["note"] = "The search returned no priced offer, so nothing was recorded."
    if written.errors:
        out["recording_error"] = written.errors[0]
        out["note"] = (
            f"recording failed: {written.errors[0]}. The observed price is shown but not stored."
        )
    if remember_hours is not None:
        out["remembered"] = False
        if not read_error and not written.errors:
            snapshot = travel_memory.from_watch(
                spec["kind"], payload, remember_hours, written.entries
            )
            if snapshot is not None:
                try:
                    if _remember(name, spec, snapshot):
                        out.update(remembered=True, expires_at=snapshot["expires_at"])
                    else:
                        out["memory_error"] = "watch_changed"
                except OSError:
                    out["memory_error"] = "memory_write_failed"
            elif written.entries:
                out["memory_error"] = "snapshot_ineligible"
            if "memory_error" in out and out["status"] == "ok":
                out["completeness"] = "partial"
    return record(out, cancelled=check_cancelled)  # type: ignore[return-value]


def price_history_tool(
    *,
    kind: Optional[str] = None,
    query_key: Optional[str] = None,
    route: Optional[str] = None,
    date: Optional[str] = None,
    location: Optional[str] = None,
    currency: Optional[str] = None,
    limit: int = DEFAULT_OBSERVATION_LIMIT,
    min_drop_percent: Optional[float] = None,
    drop_basis: str = "previous",
) -> dict:
    payload = price_history(
        kind=kind,
        query_key=query_key,
        route=route,
        date=date,
        location=location,
        currency=currency,
        limit=limit,
        min_drop_percent=min_drop_percent,
        drop_basis=drop_basis,
    )
    if payload.get("read_error") is None:
        stamp_local(payload)
    else:
        stamp_local(
            payload, status="failed", completeness="blocked", error_code="history_unreadable"
        )
    return record(payload)  # type: ignore[return-value]
