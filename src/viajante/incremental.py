"""Lossless deltas for a caller that already holds an exact MCP search result."""

from __future__ import annotations

import json
from typing import Any, Iterator, Optional

from viajante.control import check_cancelled
from viajante.envelope import ENVELOPE_KEYS
from viajante.evidence import Snapshot


def _changes(old: object, new: object, path: str = "") -> Iterator[dict]:
    """JSON Patch over JSON values. Replace arrays when their length changes."""
    if old is new:
        return
    if isinstance(old, dict) and isinstance(new, dict):
        for key in old:
            if key not in new:
                yield {"op": "remove", "path": path + "/" + _escape(key)}
        for key, value in new.items():
            field = path + "/" + _escape(key)
            if key not in old:
                yield {"op": "add", "path": field, "value": value}
            else:
                yield from _changes(old[key], value, field)
    elif isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        for i, (left, right) in enumerate(zip(old, new, strict=True)):
            yield from _changes(left, right, f"{path}/{i}")
    elif type(old) is not type(new) or old != new:
        yield {"op": "replace", "path": path, "value": new}


def _escape(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def _encode(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def incremental_result(
    current: Snapshot, previous: Optional[Snapshot], *, cached: bool, fresh: Optional[dict] = None
) -> dict[str, Any]:
    """Transport metadata lives outside the patch. Never leak mutable ledger containers."""
    meta = {"result_id": current.result_id, "cached": cached}
    if previous is not None:
        delta = {
            **{key: current.get(key) for key in ENVELOPE_KEYS},
            **meta,
            "base_result_id": previous.result_id,
            "patch": [],
        }
        if previous is current:
            return delta
        operations: list[dict] = []
        for op in _changes(previous, current):
            if len(operations) >= 512:
                break
            operations.append(op)
        else:
            delta["patch"] = operations
            encoded = _encode(delta)
            check_cancelled()
            if len(encoded) < len(_encode(current)):
                return json.loads(encoded)
    return {**(fresh if fresh is not None else current.replay()), **meta}
