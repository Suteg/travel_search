"""MCP entry (stdio, or opt-in local Streamable HTTP). Importable only with the mcp extra."""

from __future__ import annotations

import argparse
import asyncio
import collections.abc as abc
import inspect
import ipaddress
import json
import math
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from functools import partial
from typing import (
    Annotated,
    Any,
    Callable,
    Literal,
    Mapping,
    NoReturn,
    Optional,
    Sequence,
    TypeVar,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

from viajante.control import SearchControl, active
from viajante.envelope import (
    COMPLETENESS,
    OBSERVED_BASES,
    STATUSES,
    EnvelopeShapeError,
    stamp_local,
)
from viajante.mcp_errors import (
    SEARCH_IN_PROGRESS_MESSAGE,
    SearchInProgress,
    error_body,
    structured_error,
    unknown_arguments_body,
    validation_body,
)
from viajante.mcp_guide import GUIDE, INSTRUCTIONS
from viajante.mcp_handlers import (
    combine_flights_tool,
    compare_awards_tool,
    get_hotel_details_tool,
    lookup_airports_tool,
    lookup_transfers_tool,
    plan_stay_blocks_tool,
    recheck_offer_tool,
    search_dates_tool,
    search_explore_tool,
    search_flex_tool,
    search_flights_tool,
    search_hidden_city_tool,
    search_hotel_rooms_tool,
    search_hotels_tool,
    search_split_tickets_tool,
    search_trip_tool,
    split_stay_costs_tool,
    validate_itinerary_tool,
    verify_answer_tool,
)
from viajante.models import EmptyReason
from viajante.orchestration import classify_failure as classify_provider_failure
from viajante.runtime import get_runtime_info as runtime_info
from viajante.runtime import package_version
from viajante.watch import get_travel_memory_tool, price_history_tool, watch_price_tool

_T = TypeVar("_T")
_SEARCH_BUSY = threading.Lock()
_SEARCH_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="viajante-mcp")
_CANCEL_GRACE_SECONDS = 1.0
_PROGRESS_INTERVAL_SECONDS = 0.25
_INDEXED_PROGRESS = re.compile(r"^\s*\[(\d+)/(\d+)\]")
DEADLINE_ENV = "VIAJANTE_MCP_DEADLINE_SECONDS"
_DEADLINE_DOC = """
        deadline_seconds stops starting queries after that many seconds; unfinished
        queries are error code deadline (not loaded, not empty). See get_guide."""

_HELP = INSTRUCTIONS
# The catalog and the guide are fixed for a running server, and no result depends on who
# asks, so a client may keep them an hour and share them. Tool results are not cacheable
# in the protocol and get no hint.
_STATIC_TTL_MS = 3_600_000
_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 8000
_TOOL_ERROR_PREFIX = "Error executing tool {name}: "
_USAGE = f"""\
viajante-mcp is the MCP server for local flight and hotel search (stdio by default).

usage: viajante-mcp [--transport {{stdio,streamable-http}}] [--host HOST] [--port PORT]

  --transport   stdio (default) or streamable-http (local, opt-in, no authentication)
  --host        streamable-http bind address (default {_DEFAULT_HOST})
  --port        streamable-http port (default {_DEFAULT_PORT}); the endpoint is /mcp

Install:  npx -y @viajante/mcp   (no Node: uvx --from 'viajante[mcp]' viajante-mcp)
Checkout: uv sync --extra mcp && uv run viajante-mcp

Tools: search_flights, get_hotel_details, search_dates, search_flex, search_explore,
search_hotels, search_hotel_rooms, search_trip, search_split_tickets, lookup_airports,
search_hidden_city, compare_awards, lookup_transfers, validate_itinerary, recheck_offer,
plan_stay_blocks, split_stay_costs, verify_answer, price_history, watch_price,
get_runtime_info, combine_flights, get_travel_memory, get_guide.

Server instructions (the full guide is the viajante://guide resource):

"""


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


# The SDK's Context for the tool call in flight (set in ViajanteServer.call_tool). Progress
# relays read it; a call outside a request sees None.
_CURRENT_CONTEXT: ContextVar[Any] = ContextVar("viajante_mcp_context", default=None)
_CURRENT: list = []
_ENV_DEADLINE: Optional[float] = None
_PROGRESS_WARNED = False
# Replaced in build_server by a strict number type (pydantic ships with the mcp extra).
_DeadlineSeconds: Any = Optional[float]


def env_deadline_seconds() -> Optional[float]:
    text = os.environ.get(DEADLINE_ENV, "").strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{DEADLINE_ENV} must be a positive number of seconds, got {text!r}")
    return value


class ProgressRelay:
    """Worker-thread progress strings to MCP notifications/progress on the server loop.

    ``[i/n]`` becomes progress i of total n; any other line is message-only and moves the
    value by a small step, so the value only ever increases and never passes the total
    (a line that cannot advance within the total is dropped). A per-day sweep sends
    ``[i/n]`` after that day finishes, not for a day the deadline cut. A round-trip date
    window reads groups of at most the sweep concurrency (that group's outbound boards,
    then those days' return pages) and still sends ``[i/n]`` only after that day finishes;
    other searches send it as the query starts. At most
    one notification per interval; the newest held line is flushed when the interval ends
    and when the search finishes. A notification that cannot be sent never breaks the search.
    """

    def __init__(self, ctx: Any, loop: asyncio.AbstractEventLoop, interval: float) -> None:
        self._ctx = ctx
        self._loop = loop
        self._interval = interval
        self._lock = threading.Lock()
        self._futures: list = []
        self._value: Optional[float] = None
        self._total: Optional[float] = None
        self._sent_at = -math.inf
        self._pending: Optional[tuple[float, Optional[float], str]] = None
        self._timer: Optional[threading.Timer] = None
        self._closed = False

    def __call__(self, text: str) -> None:
        message = " ".join(str(text).split())
        if not message:
            return
        with self._lock:
            if self._closed:
                return
            indexed = _INDEXED_PROGRESS.match(message)
            floor = 0.0 if self._value is None else self._value
            total = self._total
            if indexed:
                value = max(float(indexed.group(1)), floor + 0.001)
                new_total = float(indexed.group(2))
                if self._total is None or new_total != self._total:
                    total = new_total if value <= new_total else None
                else:
                    total = new_total
            elif self._value is None:
                value = 0.0
            else:
                value = floor + 0.001
            if total is not None and value > total:
                return
            self._value = value
            self._total = total
            self._pending = (value, total, message)
            wait = self._sent_at + self._interval - time.monotonic()
            if wait <= 0:
                self._send_locked()
            elif self._timer is None:
                self._timer = threading.Timer(wait, self._flush)
                self._timer.daemon = True
                self._timer.start()

    def _flush(self) -> None:
        with self._lock:
            self._timer = None
            if not self._closed:
                self._send_locked()

    def _send_locked(self) -> None:
        if self._pending is None:
            return
        value, total, message = self._pending
        self._pending = None
        self._sent_at = time.monotonic()
        try:
            self._futures.append(
                asyncio.run_coroutine_threadsafe(self._report(value, total, message), self._loop)
            )
        except RuntimeError:
            self._closed = True

    async def _report(self, value: float, total: Optional[float], message: str) -> None:
        try:
            await self._ctx.report_progress(value, total, message)
        except Exception as exc:
            global _PROGRESS_WARNED
            if not _PROGRESS_WARNED:
                _PROGRESS_WARNED = True
                print(f"viajante: progress notification failed: {exc}", file=sys.stderr)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._pending = None
            if self._timer is not None:
                self._timer.cancel()

    async def drain(self) -> None:
        with self._lock:
            if not self._closed:
                self._send_locked()
        self.close()
        await asyncio.gather(
            *(asyncio.wrap_future(f) for f in self._futures), return_exceptions=True
        )


def _progress_relay(loop: asyncio.AbstractEventLoop) -> Optional[ProgressRelay]:
    """A relay only when this request carries a progressToken; otherwise nothing is sent."""
    ctx = _CURRENT_CONTEXT.get()
    if ctx is None:
        return None
    try:
        meta = ctx.request_context.meta
    except (LookupError, ValueError, AttributeError):
        return None
    if _progress_token(meta) is None:
        return None
    return ProgressRelay(ctx, loop, _PROGRESS_INTERVAL_SECONDS)


def _progress_token(meta: Any) -> Any:
    """The request's progress token. MCP 2 carries `_meta` as a TypedDict (a plain dict)."""
    if meta is None:
        return None
    if isinstance(meta, dict):
        return meta.get("progress_token", meta.get("progressToken"))
    return getattr(meta, "progress_token", None) or getattr(meta, "progressToken", None)


def _reraise(exc: ValueError, params: dict[str, object]) -> NoReturn:
    converted = structured_error(exc, params)
    if converted is exc:
        raise exc
    raise converted from exc


async def run_mcp_tool(fn: Callable[..., _T], /, *args: object, **kwargs: object) -> _T:
    """Run a search on the one-worker pool. Fail immediately if a search is in flight.

    Cancelling the request sets the search's cancel event, so the worker stops at its next
    checkpoint and releases the lock; a cancelled search returns, caches, and records nothing.
    """
    if "deadline_seconds" in kwargs and kwargs["deadline_seconds"] is None:
        kwargs["deadline_seconds"] = _ENV_DEADLINE
    # Tools that take deadline_seconds pass it through; the env must not cap that value.
    inherited = None if "deadline_seconds" in kwargs else _ENV_DEADLINE
    loop = asyncio.get_running_loop()
    relay = _progress_relay(loop)
    control = SearchControl(progress=relay, deadline_seconds=inherited)
    finished = threading.Event()
    if not _SEARCH_BUSY.acquire(blocking=False):
        holder = _CURRENT[0] if _CURRENT else None
        if holder is None or not holder[0].cancel.is_set():
            _reraise(SearchInProgress(SEARCH_IN_PROGRESS_MESSAGE), kwargs)
        # A cancelled search is unwinding: give it a moment instead of a spurious busy error.
        await loop.run_in_executor(None, holder[1].wait, _CANCEL_GRACE_SECONDS)
        if not _SEARCH_BUSY.acquire(blocking=False):
            _reraise(SearchInProgress(SEARCH_IN_PROGRESS_MESSAGE), kwargs)
    _CURRENT[:] = [(control, finished)]

    def run() -> _T:
        try:
            with active(control):
                return fn(*args, **kwargs)
        finally:
            _CURRENT.clear()
            _SEARCH_BUSY.release()
            finished.set()

    try:
        future = loop.run_in_executor(_SEARCH_EXECUTOR, run)
    except BaseException:
        _CURRENT.clear()
        _SEARCH_BUSY.release()
        raise
    try:
        result = await asyncio.shield(future)
    except asyncio.CancelledError:
        control.cancel.set()
        if relay is not None:
            relay.close()
        future.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        raise
    except ValueError as exc:
        if relay is not None:
            relay.close()
        _reraise(exc, kwargs)
    except BaseException:
        if relay is not None:
            relay.close()
        raise
    if relay is not None:
        await relay.drain()
    return result


async def run_lookup_tool(fn: Callable[..., _T], /, *args: object, **kwargs: object) -> _T:
    """Airport lookup stays off the search worker so it can run during a search."""
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(None, partial(fn, *args, **kwargs))
    except ValueError as exc:
        _reraise(exc, kwargs)


def _compact_json(text: str) -> str:
    try:
        return json.dumps(json.loads(text), separators=(",", ":"), ensure_ascii=False)
    except ValueError:
        return text


def _unlabelled(node: Any) -> Any:
    """Drop the titles pydantic generates for every field; they only repeat the field name."""
    if isinstance(node, list):
        return [_unlabelled(item) for item in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key == "title" and isinstance(value, str):
            continue
        if key == "properties" and isinstance(value, dict):
            out[key] = {name: _unlabelled(prop) for name, prop in value.items()}
        else:
            out[key] = _unlabelled(value)
    return out


def _tool_error_text(name: str, exc: Exception) -> str:
    """The text a failed tool call returns: a JSON error body, never a raw exception."""
    cause = exc.__cause__ or exc
    prefix = _TOOL_ERROR_PREFIX.format(name=name)
    if isinstance(cause, ValueError) and callable(getattr(cause, "errors", None)):
        return prefix + validation_body(
            cause.errors(  # type: ignore[attr-defined]  # pydantic's ValidationError
                include_url=False, include_context=False, include_input=False
            )
        )
    text = str(cause)
    if text.startswith(prefix) or text.startswith('{"error"'):
        return text if text.startswith(prefix) else prefix + text
    if isinstance(cause, EnvelopeShapeError):
        return prefix + json.dumps(error_body("internal", text))
    if isinstance(cause, ValueError):
        return prefix + json.dumps(error_body("invalid_parameter", text))
    failure = classify_provider_failure(cause)
    message = failure.message
    if message.startswith(type(cause).__name__):
        message = (
            "This search failed before a result came back. Wait a minute and retry this one search."
        )
    return prefix + json.dumps(error_body("internal", message))


def _error_result(text: str) -> Any:
    from mcp.types import CallToolResult, TextContent

    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


def _compact_blocks(result: Any) -> Any:
    """Re-serialize JSON text blocks without indentation. Keys and values are untouched."""
    if hasattr(result, "structured_content") and hasattr(result, "content"):
        # Envelope tools build the text block and structuredContent together.
        if result.structured_content is not None:
            return result
        return result.model_copy(update={"content": _compact_blocks(list(result.content))})
    if isinstance(result, list):
        return [
            block.model_copy(update={"text": _compact_json(block.text)})
            if getattr(block, "type", None) == "text"
            else block
            for block in result
        ]
    return result


def _wire_type(hint: Any) -> Any:
    """The client-visible type of a handler annotation (what tools/list shows).

    Literal choices are plain strings; Sequence and Mapping are JSON arrays and objects.
    """
    origin = get_origin(hint)
    args = get_args(hint)
    if origin is Literal:
        return str
    if origin is Union:
        return Union[tuple(_wire_type(arg) for arg in args)]
    if origin in (abc.Sequence, list):
        return list[_wire_type(args[0])]  # type: ignore[misc]  # built at runtime from a hint
    if origin in (abc.Mapping, dict):
        return dict[_wire_type(args[0]), _wire_type(args[1])]  # type: ignore[misc]
    return hint


def _room_rates_flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("room_rates must be a boolean")
    return value


def _loopback_security(host: str):
    """Reject a foreign Host or Origin. The SDK only does this by itself from 1.23."""
    from mcp.server.transport_security import TransportSecuritySettings

    names = ["127.0.0.1", "localhost", "[::1]"]
    own = f"[{host.strip('[]')}]" if ":" in host else host
    if own not in names:
        names.append(own)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"{name}:*" for name in names],
        allowed_origins=[f"http://{name}:*" for name in names],
    )


def _run_options(*, http: bool, host: str, port: int) -> dict[str, object]:
    """Transport settings for run(). MCP 2 takes host, port and the security rules there."""
    if not http:
        return {}
    options: dict[str, object] = {"host": host, "port": port}
    if _is_loopback(host):
        options["transport_security"] = _loopback_security(host)
    return options


# MCP Apps view for search_flights and search_hotels. The tool result stays the same text and
# JSON envelope; a host that renders Apps shows this page, and every other client ignores it.
APP_URI = "ui://viajante/results.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"
# The view's only external loads: Google Flights' airline logos (by IATA carrier code) and
# the hotel photos Google Hotels returned.
APP_IMAGE_ORIGINS = ["https://www.gstatic.com", "https://lh3.googleusercontent.com"]


def _app_html() -> str:
    from importlib.resources import files

    return files("viajante").joinpath("app.html").read_text(encoding="utf-8")


def build_server():
    global _ROOM_RATES, _ENV_DEADLINE, _DeadlineSeconds
    from mcp.server.mcpserver import MCPServer
    from mcp.types import CallToolResult, TextContent, ToolAnnotations
    from pydantic import BaseModel, BeforeValidator, ConfigDict, StrictBool, StrictFloat, StrictInt
    from pydantic_core import to_json

    _ENV_DEADLINE = env_deadline_seconds()
    _DeadlineSeconds = Optional[Union[StrictInt, StrictFloat]]
    _ROOM_RATES = Annotated[bool, BeforeValidator(_room_rates_flag)]

    class ToolEnvelope(BaseModel):
        model_config = ConfigDict(extra="allow")

        status: Literal[STATUSES]
        completeness: Literal[COMPLETENESS]
        empty_reason: Optional[EmptyReason]
        empty_note: Optional[str]
        completeness_note: Optional[str]
        error_code: Optional[str]
        retry_after: Optional[str]
        retry_after_seconds: Optional[int]
        observed_at: Optional[str]
        observed_at_basis: Optional[Literal[OBSERVED_BASES]]

    class GuideEnvelope(ToolEnvelope):
        guide: str

    declared_fields: dict[str, frozenset[str]] = {}

    def _compact_result(data: dict):
        # The SDK still validates structuredContent against the declared
        # output model. Skip its pretty-print/parse/compact round trip.
        return CallToolResult(
            content=[TextContent(type="text", text=to_json(data).decode())],
            structured_content=data,
        )

    class ViajanteServer(MCPServer):
        async def list_tools(self):
            return [
                tool.model_copy(
                    update={
                        "input_schema": _unlabelled(tool.input_schema),
                        "output_schema": _unlabelled(tool.output_schema),
                    }
                )
                for tool in await super().list_tools()
            ]

        async def call_tool(self, name, arguments, context=None):
            # A failed tool is a result with is_error, as FastMCP made it, so its text reaches
            # the caller unchanged. MCP 2 would raise instead.
            token = _CURRENT_CONTEXT.set(context)
            try:
                return _compact_blocks(await self._checked_call(name, arguments, context))
            except Exception as exc:
                return _error_result(_tool_error_text(name, exc))
            finally:
                _CURRENT_CONTEXT.reset(token)

        async def _checked_call(self, name, arguments, context):
            # The SDK rejects missing or mistyped arguments before any handler runs, with
            # pydantic text. Give those the same JSON body as a handler's ValueError.
            # An argument the tool does not declare is a misspelled filter, never ignored.
            declared = declared_fields.get(name)
            unknown = sorted(set(arguments or {}) - declared) if declared is not None else []
            if unknown:
                raise ValueError(
                    _TOOL_ERROR_PREFIX.format(name=name) + unknown_arguments_body(unknown, declared)
                )
            return await super().call_tool(name, arguments, context)

    from mcp.server.caching import CacheHint

    static = CacheHint(ttl_ms=_STATIC_TTL_MS, scope="public")
    cache_hints = {
        method: static
        for method in (
            "server/discover",
            "tools/list",
            "resources/list",
            "resources/read",
            "resources/templates/list",
        )
    }
    server = ViajanteServer(
        "viajante", instructions=_HELP, cache_hints=cache_hints, version=package_version()
    )

    # Client-visible types that differ from the handler's annotation. tools/list pins these:
    # the deadline and room_rates validators are strict, and the balances list has no item type.
    overrides: dict[str, object] = {
        "deadline_seconds": _DeadlineSeconds,
        "room_rates": _ROOM_RATES,
        "balances": Optional[list],
        "incremental": StrictBool,
        "query_budget": Optional[StrictInt],
        "adaptive_days": StrictInt,
        "remember_hours": Optional[StrictInt],
        "min_drop_percent": Optional[StrictFloat],
        "min_connection_minutes": StrictInt,
        "max_connection_minutes": Optional[StrictInt],
    }

    def tool(
        title: str,
        handler: Optional[Callable[..., Any]] = None,
        *,
        network: bool,
        envelope: bool = True,
        writes: bool = False,
        returns: type = ToolEnvelope,
        search: Optional[Callable[[Mapping[str, object]], bool]] = None,
        ui_resource: Optional[str] = None,
    ):
        # Tools only read unless `writes`; openWorldHint is True only when the tool asks a
        # provider. A writing tool is neither read-only nor idempotent (it appends), but
        # it never deletes: destructiveHint stays False.
        register = server.tool(
            title=title,
            annotations=ToolAnnotations(  # type: ignore[call-arg]  # the wire names are aliases
                readOnlyHint=not writes,
                destructiveHint=False,
                idempotentHint=not writes,
                openWorldHint=network,
            ),
            # A tool Claude loads later through tool search shows raw JSON, never its view.
            meta={"ui": {"resourceUri": ui_resource}, "anthropic/alwaysLoad": True}
            if ui_resource
            else None,
        )

        def decorate(stub):
            if handler is None:
                fn = stub
            else:
                # The handler owns the parameters (names, defaults, requiredness, types);
                # the stub owns only the client's description (its docstring).
                hints = get_type_hints(handler)
                client = inspect.Signature(
                    [
                        p.replace(
                            annotation=overrides[p.name]
                            if p.name in overrides
                            else _wire_type(hints[p.name])
                        )
                        for p in inspect.signature(handler).parameters.values()
                    ],
                    return_annotation=returns if envelope else inspect.Signature.empty,
                )

                async def fn(**kwargs):
                    bound = client.bind(**kwargs)
                    bound.apply_defaults()
                    kwargs = bound.arguments
                    # Resolve at call time so tests can patch the module names. `search`
                    # decides, per call, whether a network tool reaches a provider.
                    if network and (search is None or search(kwargs)):
                        result = await run_mcp_tool(handler, **kwargs)
                    else:
                        result = await run_lookup_tool(handler, **kwargs)
                    if not envelope:
                        return result
                    return _compact_result(dict(result))

                fn.__name__ = stub.__name__
                fn.__doc__ = stub.__doc__
                fn.__signature__ = client
                if "deadline_seconds" in client.parameters:
                    fn.__doc__ = (fn.__doc__ or "").rstrip() + "\n" + _DEADLINE_DOC + "\n        "
            if envelope:
                # `from __future__ import annotations` makes the return a string that cannot
                # see the class above; FastMCP only builds an outputSchema from a real annotation.
                fn.__annotations__["return"] = returns
            # Share the signature used by the SDK. No catalogue rebuild per tool call.
            declared_fields[fn.__name__] = frozenset(inspect.signature(fn).parameters)
            return register(fn)

        return decorate

    @server.resource(
        APP_URI,
        name="results-app",
        title="viajante results",
        description="Read-only view of a search_flights or search_hotels result: envelope, "
        "query rows and offers.",
        mime_type=APP_MIME_TYPE,
        meta={"ui": {"csp": {"resourceDomains": APP_IMAGE_ORIGINS}, "prefersBorder": False}},
    )
    def app_resource() -> str:
        return _app_html()

    @server.resource(
        "viajante://guide",
        name="guide",
        title="viajante operational guide",
        description="Long operational rules for the viajante tools: evidence, currency, "
        "rate limits, hotels and stays.",
        mime_type="text/markdown",
    )
    def guide_resource() -> str:
        return GUIDE

    @tool("Runtime info", network=False)
    def get_runtime_info() -> dict:
        """Offline executing package, Python and hotel schema versions.

        Check before searches; an npm MCP does not upgrade a separate uv tool
        installation. May run during a search. No network or personal paths.
        """
        return _compact_result(stamp_local(dict(runtime_info())))

    @tool("Search flights", search_flights_tool, network=True, ui_resource=APP_URI)
    def search_flights():
        """Google Flights search for named routes and dates. Each routes entry is
        ORIGIN-DEST:YYYY-MM-DD. A round trip is trip rt with one ORIGIN-DEST:OUT:BACK entry
        (without trip rt that entry is two one-ways). Use search_dates for the cheapest week
        and search_flex for +/-N days. fetch=detail needs the browser extra and Chromium.
        Currency is currency, or inferred from a named origin's owned country; if unproven,
        ask. Viajante does not convert. Do not invent a bag fee. Cabin bags are carry_on (a
        total for the whole party); checked bags is refused. max_stops is 0, 1 or 2.
        Metro codes (LON, NYC) expand on one-way and rt routes and the result names how many
        Google requests that is. One-way searches send clock bounds, max_duration,
        max_layover, price_cap, less_emissions and hide_separate_tickets to the page, and check
        each one locally. exclude_basic_economy is refused. nearby_days (default 0, off)
        adds a ±N cheapest-fare grid on that search; round trips shift both dates and
        keep the trip length. The grid reuses the date calendar and does not change offers.
        query_budget (1-31) samples public one-way routes, with adaptive_days (0-15)
        on either side. Each distinct route and date costs one unit regardless of retries.
        Read coverage.scope.unsearched_queries. Cannot combine with nearby_days.
        incremental=true adds a result_id for combine_flights or a later since_result.
        Same arguments plus since_result return a patch or a full result. See get_guide.
        A successful query carries
        price_insight when the page states a level (low, typical, or high) that matches
        its heading. That level is Google's label for the current price against its
        typical range, not a forecast. include_price_history adds the page's own price
        history and is off by default. A successful query may carry
        recommendation:
        evidence, not a verdict. Check relaxed_requirements before calling it a match. After a
        named hub or leisure trunk, search_hidden_city may run once with the same route and
        date, never when bags were named. Rules and wording: get_guide.
        """

    @tool(
        "Hotel finalist details",
        get_hotel_details_tool,
        network=True,
        search=lambda kwargs: kwargs["room_rates"],
    )
    def get_hotel_details():
        """Read a hotel offer this process returned. room_rates must be a boolean.

        False returns the stored quote, does not search, and may run during another
        search. True asks Skiplagged for a separate USD room quote and takes the
        one-search lock. That quote is not the original stay when the city matches
        more than one place, the returned coordinates do not match the hotel, or
        the provider echoes different adults, rooms, or dates (occupancy_mismatch,
        dates_mismatch, property_mismatch). A missing echo is echo unknown.
        When the provider does not echo adults, rooms, and dates, a returned
        quote is partial. A read does not evict stored searches. Unknown or
        evicted ids send nothing.
        """

    @tool("Cheapest-dates calendar", search_dates_tool, network=True)
    def search_dates():
        """Cheapest-per-day calendar for one named route, up to 31 days. route is ORIGIN-DEST;
        start and end are ISO dates. Use search_flex for +/-N around one date. This calendar
        is HTTP only and has no fetch mode. If status is blocked, or any day failed because
        Google paused the request, stop: do not switch to a browser or follow with search_flex
        or search_flights. A city code such as LON is not a calendar origin; name one airport.
        Cabin bags are carry_on, not bags. Currency and country as in search_flights.
        Viajante does not convert.
        """

    @tool("Flexible-date flight search", search_flex_tool, network=True)
    def search_flex():
        """Flex window of +/-N days around one date, then one shopping search on the cheapest
        day. route is ORIGIN-DEST; around is an ISO date. Use search_dates for a cheapest-week
        calendar; do not brute-force a date matrix. Currency and country as in search_flights.
        A markup_drift day is not no_results: do not invent a cheapest week.
        If a day is blocked or Google paused the request, stop; do not follow with more searches.
        A named-date search_flights is allowed. Cabin bags are carry_on, not bags.
        """

    @tool("Explore destinations", search_explore_tool, network=True)
    def search_explore():
        """Destinations from one origin, then a priced shortlist. Give start (ISO date) or month,
        not both. Needs the browser extra; one adult in economy only. Currency and country as
        in search_flights. Viajante does not convert. A metro origin (MIL, NYC, and the
        rest of the owned table) runs one explore per member airport, sequentially, and
        merges destinations: the cheapest fare is kept and origin_airport names which
        airport it came from. A rate limit stops the remaining airports. top above 30 is
        clamped to 30 and named in warnings. A destination without a price is not_loaded,
        not a usable row. A month window still shops one date; an empty shop that day
        is not_loaded for that shopped_date, not no_results and not provider_empty
        for the month.
        """

    @tool("Search hotels", search_hotels_tool, network=True, ui_resource=APP_URI)
    def search_hotels():
        """Hotel search. Quotes are total-stay prices, not per person. Currency is required (no
        origin airport), except source skiplagged, whose quotes are USD. Quotes come back in
        the requested currency as the provider returned them. Viajante does not convert and
        never invents ISO 4217. location is one named place: ask when it is a typo, a region,
        or several candidate towns. The request carries adults and rooms only; do not state a
        room split. Google offers are in price order, not advice: weigh location, latitude and
        longitude, and review_count yourself. stays batches up to 8
        location/check_in/check_out objects in one call. property_matrix lists each property's
        total per stay, null where it was not returned (not proof of unavailability), sorted
        by name. near is a point you name, {lat, lng}; max_distance_km needs it.
        entire_home=true asks for a house or villa; those offers carry sleeps, bedrooms and
        beds. lodging_evidence_conflict marks contradictory room or unit labels.
        incremental=true adds a result_id. Same arguments plus since_result return a
        patch or a full result. See get_guide.
        """

    @tool("Hotel room rates", search_hotel_rooms_tool, network=True)
    def search_hotel_rooms():
        """Room rates for one Skiplagged hotel, for 1-3 finalists. Name it by hotel_id (the
        provider_id of a skiplagged search_hotels offer) or by hotel_name plus city. A name
        must match exactly (case, accents and punctuation ignored); no match or several
        matches is no_results, never a guess. city is City or City, qualifier: an ISO
        country (UK is GB) or an English country or region (Paris, FR; Paris, France;
        Paris, Texas). Use the name form for a Google finalist: a
        Google hostel price can be a dorm bed, and these rates say what the room is. Rates are
        USD, not converted, in provider order. total_price is the whole stay for the party and
        rooms searched. occupancy_limit is per room type and is not proof that a party fits
        across rooms. Skiplagged only: do not mix these rows with Google or Booking prices.
        """

    @tool("Search flights and hotel", search_trip_tool, network=True)
    def search_trip():
        """Flights then one hotel stay, under one lock. Currency follows the flight origin or an
        explicit code; if unproven, ask. Viajante does not convert. The same currency goes to
        the hotel. Stay dates default to the flights' window. Unnamed baggage_buffer is 0. A
        positive carry_on is verified on the page; named bags are refused. Flight queries
        carry the same recommendation block as search_flights. trip_total is omitted if either
        side missed.
        """

    @tool("Split-ticket itineraries", search_split_tickets_tool, network=True)
    def search_split_tickets():
        """Opt-in separately ticketed itineraries built from real one-way quotes. route is
        ORIGIN-DEST:DATE (one-way: self-transfer via a hub) or, with trip="rt",
        ORIGIN-DEST:OUT:BACK (cheapest outbound plus cheapest return one-way). It runs the
        packaged search first (packaged_report), then up to max_hubs hubs (default 3, at most
        5): 2 queries per hub, 3 with allow_overnight. via lists up to 5 connection airports;
        unnamed, hubs are the packaged layover airports. It stops at a recorded rate limit: do
        not retry. Currency as in search_flights. Every itinerary says split_ticket true and
        connection_protected false. A missed connection between tickets is not rebooked, and
        bags may need re-checking. Each ticket is confirmed on its own google_flights_url.
        Clock, duration, layover, via, overnight, and airport filters apply to the itinerary:
        via and exclude_via name hubs. min_connection_hours (default 3) is a planning default,
        not provider evidence. total is null unless every part shares one currency. Not for
        multi-city. Full rules: get_guide.
        """

    @tool("Look up airports", lookup_airports_tool, network=False, envelope=False)
    def lookup_airports():
        """Offline. query is a city name or an IATA code (JFK, LHR, NRT, GRU, SIN).
        A three-letter code returns that airport, or every airport in a metro code.
        limit caps the rows (default 20). The result is a list, not the search envelope.
        It may run while a search is in progress.
        """

    @tool("Search hidden-city fares", search_hidden_city_tool, network=True)
    def search_hidden_city():
        """Skiplagged search for a named route. Opt-in; never mixed with Google Flights. Run it
        once after search_flights on a named common route and date. Skip it for named bags,
        explore, dates, flex, multi-city and unproven destinations. Hidden-city tickets can
        violate airline contracts. Lead with hidden_city true rows and confirm on booking_url;
        Viajante does not book. currency is an optional keep of the card currency: Skiplagged
        cards are USD, so omit it or pass USD. A keep that matches no card is
        currency_mismatch. Nothing is converted.
        """

    @tool("Compare award to cash", compare_awards_tool, network=False)
    def compare_awards():
        """Compare a named award offer to cash locally. Does not invent seats.

        offer must include origin, destination, departure_date, program, points,
        and evidence. confirmed evidence needs a named source. Unnamed cash_price
        omits cpp_cents. Do not treat estimated or user_supplied as live inventory.
        """

    @tool("Look up point transfers", lookup_transfers_tool, network=False)
    def lookup_transfers():
        """Local card-to-program transfer table. Not live award availability."""

    @tool("Combine one-way flights", combine_flights_tool, network=False)
    def combine_flights():
        """Local. Pass legs as 2-6 ordered {result_id, query_index} objects from
        search_flights with incremental=true. query_index is zero-based and required for
        multi-query results. Finds up to top separate-ticket paths by total fare, within
        the listed offers. Requires matching airports, party, currency and proven UTC
        timing. min_connection_minutes defaults to 180, max_connection_minutes is optional.
        Connections are unprotected. Recheck each fare and run validate_itinerary
        before claiming compliance.
        """

    @tool("Validate itinerary", validate_itinerary_tool, network=False)
    def validate_itinerary():
        """Validate selected v2 flight offers locally, without fetching. Pass legs in travel
        order, each with its exact query and one selected offer. The result is tri-state:
        unknown evidence never becomes pass. arrival_deadline is an ISO date and time: an
        explicit offset is compared in UTC, a naive time is local at the arrival airport.
        chronological checks owned segment instants. min_stay_days and max_stay_days use owned
        journey dates.
        """

    @tool("Re-check offer", recheck_offer_tool, network=True)
    def recheck_offer():
        """Re-check an earlier flight offer with one fresh Google Flights search (never the
        replay cache). offer is a prior search_flights offer, or a {query, offer} row, or
        enough of one: price plus every segment's flight_number, origin, destination and
        departure clock. query defaults to the offer's evidence query and is replayed (cabin,
        stops, bags, airline filters). A price_cap is not sent; a break is reported in
        filter_violations. Read the outcome: check_failed means the check did not run, never
        that the offer is gone. Confirm the price on the provider's page; this is not a
        booking guarantee. Full rules: get_guide.
        """

    @tool("Plan stay blocks", plan_stay_blocks_tool, network=False)
    def plan_stay_blocks():
        """Local: group consecutive nights with the same people into blocks.

        roster maps each night (YYYY-MM-DD, the night that starts that day) to the
        names sleeping. Nights must be consecutive. Each block gives check_in,
        check_out, nights, headcount and people, so one search_hotels stay per block
        can use headcount as adults. Never decides where anyone sleeps.
        """

    @tool("Split stay costs", split_stay_costs_tool, network=False)
    def split_stay_costs():
        """Local: split each stay's total among the people who sleep there.

        stays are {name, check_in, check_out, total}; roster is as for
        plan_stay_blocks. A stay's rate is its total over the person-nights the
        roster puts inside it, so someone who never sleeps there pays nothing toward
        it. currency is named by the caller and never converted. fee_per_person_night
        is a per-night charge the caller names (a city tax) added per person. Cents
        are allocated so each stay sums exactly. Nights no stay covers come back as
        unallocated_nights. Arithmetic only: it does not price or recommend a stay.
        """

    @tool("Verify draft answer", verify_answer_tool, network=False)
    def verify_answer():
        """Check a draft reply against this process's recent search payloads.

        Call before sending a reply that quotes fares, stays, dates, airport
        codes, or links. Lists each amount, currency, IATA code, ISO date, and
        URL in the draft that no recorded search returned. Drop or re-search
        every unowned row; do not quote it as found. Sums you computed are
        unowned unless a payload carries them (e.g. trip_total). Local; may run
        during a search.
        """

    @tool("Price history", price_history_tool, network=False)
    def price_history():
        """Local read of prices this machine observed (opt-in: VIAJANTE_PRICE_HISTORY=1 in the
        server environment). One exact query in one currency is a series: first_seen,
        last_seen, lowest, highest, and the change since the previous observation. One
        observation reports no trend. Currencies are never merged or converted, and nothing is
        forecast. route is ORIGIN-DEST; date matches a departure, return, check-in or
        check-out; location names a hotel stay. An unreadable log gives read_error and series
        null: unknown, not empty. min_drop_percent filters to series whose last
        recorded price fell at least that percentage against drop_basis, either previous
        or prior_low. Zero requires a strict drop. May run during a search.
        """

    @tool("Watch a price", watch_price_tool, network=True, writes=True)
    def watch_price():
        """Re-run a saved flight or hotel search and report the change. With no arguments, list
        saved watches (watches null and status failed when the file cannot be read). With
        name, kind (flight or hotel) and params (the search_flights or search_hotels
        arguments): validate, save, then run. Saving under an existing name replaces that
        watch. With only name, run the saved search. The run records an observation even when
        the history opt-in is off. Each run bypasses the replay cache for a fresh search,
        under the one-search lock and provider cooldown. A rate-limited, failed or empty run
        records nothing. Pass remember_hours (1-168) on a named run to store
        a historical quote snapshot for get_travel_memory. No scheduler
        and no notification: do not call it in a loop.
        """

    @tool("Read travel memory", get_travel_memory_tool, network=False)
    def get_travel_memory():
        """Local. List unexpired watch snapshots or read one by name. Historical quotes
        carry observed_at, expires_at and provider. Never treat them as current
        availability. Re-run the watch for fresh prices.
        """

    @tool("Operational guide", network=False, returns=GuideEnvelope)
    def get_guide() -> dict:
        """The long operational guide (markdown); the same text as the viajante://guide resource.

        For clients that do not read MCP resources. Returns {"guide": markdown}. Local;
        may run during a search.
        """
        return _compact_result(stamp_local({"guide": GUIDE}))

    return server


def _parse_args(args: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="viajante-mcp", add_help=False)
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parsed = parser.parse_args(args)
    if parsed.transport == "stdio" and (parsed.host is not None or parsed.port is not None):
        parser.error("--host and --port apply only to --transport streamable-http")
    if parsed.port is not None and not 1 <= parsed.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    return parsed


def main(argv: Optional[Sequence[str]] = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if any(arg in {"-h", "--help"} for arg in args):
        # Help must work without the mcp extra.
        print(_USAGE + _HELP.strip())
        return
    parsed = _parse_args(args)
    http = parsed.transport == "streamable-http"
    host = parsed.host or _DEFAULT_HOST
    port = parsed.port or _DEFAULT_PORT
    if http and not _is_loopback(host):
        print(
            f"warning: binding to {host}, not loopback. viajante-mcp has no authentication; "
            "every client that can reach this port searches from this machine's IP, and the "
            "machine-wide provider cooldown applies to all of them.",
            file=sys.stderr,
        )
    try:
        server = build_server()
    except ValueError as exc:
        raise SystemExit(f"viajante-mcp: {exc}") from exc
    except ImportError as exc:
        raise SystemExit(
            "viajante-mcp requires the mcp extra. "
            "Install with: uv sync --extra mcp. "
            "Or, with no checkout: uvx --from 'viajante[mcp]' viajante-mcp"
        ) from exc
    server.run(transport=parsed.transport, **_run_options(http=http, host=host, port=port))


if __name__ == "__main__":
    main()
