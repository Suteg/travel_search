"""Owned evidence for MCP replies: what searches returned, and what a draft reply claims.

The ledger holds this process's recent search payloads. ``verify_answer`` flags
amounts, currencies, airport codes, ISO dates, and links in a draft that no
recorded payload owns. Reading the payload and choosing is the caller's job.
"""

from __future__ import annotations

import re
import threading
from collections import deque
from collections.abc import Mapping
from copy import deepcopy
from functools import cached_property
from typing import Any, Callable, Iterable, Optional
from uuid import uuid4

from viajante.airports import is_known_iata
from viajante.quote import KNOWN_CASH_CURRENCIES

LEDGER_SIZE = 20
_MONEY_KEYS = frozenset(
    {
        "price",
        "typical",
        "cheapest",
        "price_change",
        "price_change_abs",
        "total_price",
        "total",
        "savings",
        "extra_cost",
        "flight_fare",
        "hotel_stay",
        "baggage_buffer",
        "fee",
        "rate_per_person_night",
        "price_per_km",
        "below_typical_low_amount",
        "prior_low",
    }
)
# Recommendation score maps reuse "price" as a key for a 0-1 score, not an amount.
_SCORE_KEYS = frozenset({"breakdown", "weights"})
# ponytail: `$` is USD and `¥` is JPY. C$/A$/NT$ share the glyph and are flagged
# unless the ISO code is written out. Upgrade: a prefix map ahead of the glyph.
_GLYPH_CURRENCY = {
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "¥": "JPY",
    "₹": "INR",
    "₩": "KRW",
}
_URL = re.compile(r"https?://[^\s)\]>\"'`]+")
_ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_CODE = re.compile(r"\b[A-Z]{3}\b")
_NUM = r"\d[\d,]*(?:\.\d+)?"
_MONEY = re.compile(
    rf"(?P<pre>[A-Z]{{3}}|[$€£¥₹₩])\s?(?P<a>{_NUM})|(?P<b>{_NUM})\s?(?P<post>[A-Z]{{3}}\b|[€£¥₹₩])"
)

_lock = threading.Lock()
_ledger: deque[Snapshot] = deque(maxlen=LEDGER_SIZE)
_selections: dict[str, Any] = {}


def selection_records(payload: Mapping[str, object], report=None) -> dict[str, object]:
    """Attach opaque references to hotel offers this process can open again.

    Flight selections use the snapshot's evidence index instead. Hidden-city
    ``evidence`` is a string and must not be treated as a mapping.
    """
    records = {}

    def add_hotels(result, query_index, typed):
        offers = result.get("offers")
        if not isinstance(offers, list):
            return
        for offer_index, offer in enumerate(offers):
            if not isinstance(offer, dict) or "total_price" not in offer:
                continue
            selection_id = offer.setdefault("selection_id", "sel_" + uuid4().hex)
            records[selection_id] = ("hotel", typed, query_index, offer_index)

    def walk(node, typed=None):
        if not isinstance(node, dict):
            return
        queries = node.get("queries")
        if isinstance(queries, list):
            owner = typed if hasattr(typed, "queries") else None
            if owner is None and typed is None:
                owner = node
            if owner is not None:
                for query_index, result in enumerate(queries):
                    if isinstance(result, dict):
                        add_hotels(result, query_index, owner)
        for key in ("flights", "hotels"):
            child = node.get(key)
            if isinstance(child, dict):
                walk(child, getattr(typed, key, None) if typed is not None else None)

    walk(payload, typed=report)
    return records


def _copy_value(value: object) -> object:
    """Detach JSON containers, sharing only immutable scalars."""
    if type(value) is dict:
        return {key: _copy_value(child) for key, child in value.items()}
    if type(value) is list:
        return [_copy_value(child) for child in value]
    if value is None or type(value) in (str, int, float, bool):
        return value
    return deepcopy(value)


class Snapshot(dict[str, object]):
    """Private, detached search evidence shared by the replay cache and ledger.

    Only copies leave the module. Derived indexes belong to the same snapshot,
    so evicting a ledger slot also removes its claims from verification.
    """

    def __init__(self, payload: Mapping[str, object], selections=None) -> None:
        super().__init__((key, _copy_value(value)) for key, value in payload.items())
        self.selections = dict(selections or {})
        self.search_key: Optional[tuple[str, bytes]] = None

    @cached_property
    def result_id(self) -> str:
        return "result_" + uuid4().hex

    def replay(self) -> dict[str, object]:
        result = {key: _copy_value(value) for key, value in self.items()}
        result["cached"] = True
        return result

    @cached_property
    def owned(self) -> _Owned:
        return _Owned((self,))

    @cached_property
    def offers(self) -> dict[str, list[Mapping[str, object]]]:
        index: dict[str, list[Mapping[str, object]]] = {}

        def visit(node: object) -> None:
            if node is None or isinstance(node, (str, int, float)):
                return
            if isinstance(node, Mapping):
                proof = node.get("evidence")
                if isinstance(proof, Mapping):
                    key = proof.get("evidence_id")
                    if isinstance(key, str):
                        index.setdefault(key, []).append(node)
                for child in node.values():
                    visit(child)
            elif isinstance(node, (list, tuple)):
                for child in node:
                    visit(child)

        visit(self)
        return index


def record_snapshot(entry: Snapshot, *, cancelled: Optional[Callable[[], None]] = None) -> None:
    with _lock:
        evicted = _ledger[0] if len(_ledger) == LEDGER_SIZE else None
        _ledger.append(entry)
        try:
            if cancelled is not None:
                cancelled()
        except BaseException:
            # A replay can occupy several slots. Undo exactly this append.
            _ledger.pop()
            if evicted is not None:
                _ledger.appendleft(evicted)
            raise
        if evicted is not None and evicted.selections:
            _selections.clear()
            for item in _ledger:
                _selections.update(item.selections)
        else:
            _selections.update(entry.selections)


def record(
    payload: Mapping[str, object],
    *,
    selections=None,
    cancelled: Optional[Callable[[], None]] = None,
) -> Mapping[str, object]:
    """Record a private copy and return the original result to its caller."""
    record_snapshot(Snapshot(payload, selections), cancelled=cancelled)
    return payload


def search_snapshot(result_id: str, tool: str, digest: Optional[bytes] = None) -> Snapshot:
    """Internal read-only borrow. Only a recent search of this exact kind qualifies."""
    with _lock:
        for entry in reversed(_ledger):
            if entry.search_key is None or entry.result_id != result_id:
                continue
            if entry.search_key[0] != tool:
                break
            if digest is not None and digest != entry.search_key[1]:
                break
            return entry
    field = "since_result" if digest is not None else "legs"
    raise ValueError(f"{field} references an unknown, expired or mismatched result_id")


def selected_reference(selection_id: str, kind: str):
    with _lock:
        selected = _selections.get(selection_id)
    if selected is None:
        raise ValueError(
            f"selection_id {selection_id!r} is not known to this process: no search here returned "
            f"it, or it fell out of the last {LEDGER_SIZE} searches. "
            f"Run the {kind} search again and use the new selection_id."
        )
    if selected[0] != kind:
        raise ValueError(
            f"selection_id {selection_id!r} belongs to a {selected[0]} result; "
            f"this tool needs a {kind} selection_id."
        )
    return selected[1:]


def _matching_offers(evidence_id: str) -> Iterable[Mapping[str, object]]:
    """Check recent snapshots first. Build the lazy indexes outside the ledger lock."""
    with _lock:
        entries = tuple(_ledger)
    for entry in reversed(entries):
        yield from entry.offers.get(evidence_id, ())


def referenced_flight(ref: Mapping[str, object], *, field: str) -> dict[str, Any]:
    """Resolve a compact selection from live ledger evidence, never a caller's overrides."""
    key = ref.get("evidence_id")
    if set(ref) != {"evidence_id"} or not isinstance(key, str) or not key:
        raise ValueError(
            f"{field} must contain only the flight's evidence_id when using a reference"
        )
    for offer in _matching_offers(key):
        proof = offer.get("evidence")
        if (
            isinstance(proof, Mapping)
            and proof.get("source") == "google_flights"
            and isinstance(proof.get("query"), Mapping)
            and "price" in offer
            and "legs" in offer
        ):
            return deepcopy(dict(offer))
    raise ValueError(
        f"{field} needs a recent flight evidence_id from this process. "
        "Use offer.evidence.evidence_id or pass the full selection."
    )


def find_offer(evidence_id: str, price: float, currency: str) -> Optional[Mapping[str, object]]:
    """The recorded offer with this id, price and currency, or None."""

    for offer in _matching_offers(evidence_id):
        proof = offer["evidence"]
        if (
            isinstance(proof, Mapping)
            and offer.get("price") == price
            and str(offer.get("currency") or proof.get("currency")).upper() == currency
        ):
            return deepcopy(dict(offer))
    return None


def clear() -> None:
    with _lock:
        _ledger.clear()
        _selections.clear()


class _Owned:
    def __init__(self, payloads: Iterable[Mapping[str, object]]) -> None:
        self.amounts: dict[Optional[str], set[float]] = {}
        self.currencies: set[str] = set()
        self.texts: set[str] = set()
        self.codes: set[str] = set()
        self.dates: set[str] = set()
        for payload in payloads:
            self._walk(payload, None, None)

    def _walk(self, node: object, key: Optional[str], currency: Optional[str]) -> None:
        if isinstance(node, bool) or node is None:
            return
        elif isinstance(node, (int, float)):
            if key in _MONEY_KEYS:
                self.amounts.setdefault(currency, set()).add(float(node))
        elif isinstance(node, str):
            if node.startswith(("http://", "https://")):
                self.texts.add(node)
            self.dates.update(_ISO_DATE.findall(node))
            if key == "currency":
                self.currencies.add(node.upper())
            if not node.startswith("http"):
                self.codes.update(_CODE.findall(node.upper()))
        elif isinstance(node, Mapping):
            if "currency" in node:
                value = node["currency"]
                currency = value.upper() if isinstance(value, str) else None
            for child_key, value in node.items():
                if child_key not in _SCORE_KEYS:
                    self._walk(value, str(child_key), currency)
        elif isinstance(node, (list, tuple)):
            for value in node:
                self._walk(value, key, currency)

    def owns_amount(self, value: float, currency: Optional[str]) -> bool:
        # ponytail: rounding tolerance is max(1, 0.5%); a caller rounding a JPY fare to
        # the nearest thousand is flagged. Upgrade: per-currency minor-unit tolerance.
        if currency is None:
            groups: Iterable[set[float]] = self.amounts.values()
        else:
            amounts = self.amounts.get(currency)
            if not amounts:
                return False
            groups = (amounts,)
        return any(abs(value - owned) <= _tolerance(owned) for group in groups for owned in group)


def _tolerance(owned: float) -> float:
    if owned >= 1:
        return max(1.0, owned * 0.005)
    # A sub-unit amount is a price per km; one whole unit of slack would own any small number.
    return 0.005 if owned else 0.0


def owns_amounts(amounts: Iterable[float], currency: str) -> bool:
    """True when a recorded search payload owns every amount in this currency."""
    with _lock:
        payloads = list(_ledger)
    return bool(payloads) and all(
        any(entry.owned.owns_amount(value, currency) for entry in payloads) for value in amounts
    )


def verify_answer(answer: str) -> dict[str, object]:
    """Flag claims in a draft reply that no recorded search payload owns."""
    with _lock:
        payloads = list(_ledger)
    if not payloads:
        return {
            "ok": False,
            "searches": 0,
            "unowned": [],
            "note": "no search ran in this process yet; nothing in the draft is owned",
        }
    unowned: list[dict[str, str]] = []

    def flag(kind: str, text: str) -> None:
        row = {"kind": kind, "text": text}
        if row not in unowned:
            unowned.append(row)

    checked = 0
    rest = answer
    for url in _URL.findall(answer):
        checked += 1
        url = url.rstrip(".,;:!?")
        if not any(url in entry.owned.texts for entry in payloads):
            flag("url", url)
        rest = rest.replace(url, " ")
    for day in _ISO_DATE.findall(rest):
        checked += 1
        if not any(day in entry.owned.dates for entry in payloads):
            flag("date", day)
    rest = _ISO_DATE.sub(" ", rest)
    money_codes: set[str] = set()
    for match in _MONEY.finditer(rest):
        mark = match.group("pre") or match.group("post")
        code = _GLYPH_CURRENCY.get(mark, mark if mark in KNOWN_CASH_CURRENCIES else None)
        if len(mark) == 3 and code is None:
            continue
        checked += 1
        text = match.group(0).strip()
        value = float((match.group("a") or match.group("b")).replace(",", ""))
        if not any(entry.owned.owns_amount(value, code) for entry in payloads):
            flag("amount", text)
        if code is not None:
            money_codes.add(code)
            if not any(code in entry.owned.currencies for entry in payloads):
                flag("currency", text)
    for code in _CODE.findall(rest):
        if code in money_codes or code in KNOWN_CASH_CURRENCIES or not is_known_iata(code):
            continue
        checked += 1
        if not any(code in entry.owned.codes for entry in payloads):
            flag("airport", code)
    return {
        "ok": not unowned,
        "searches": len(payloads),
        "checked": checked,
        "unowned": unowned,
        "note": (
            "every checked claim appears in a recorded search payload"
            if not unowned
            else "drop or re-search these; do not quote them as found"
        ),
    }


def failure_codes(node: object) -> list[str]:
    if isinstance(node, (list, tuple)):
        return [code for value in node for code in failure_codes(value)]
    if node is None or isinstance(node, (str, int, float)) or not isinstance(node, Mapping):
        return []
    found = []
    error = node.get("error")
    if isinstance(error, Mapping) and isinstance(error.get("code"), str):
        found.append(error["code"])
    found.extend(
        error["code"]
        for error in node.get("page_errors", ())
        if isinstance(error, Mapping) and isinstance(error.get("code"), str)
    )
    return found + [code for value in node.values() for code in failure_codes(value)]
