"""Offline workloads above the parser. Run with uv run python scripts/bench-workloads.py.

Use the same script and fixtures on both revisions. PYTHONPATH may point at
another checkout's src. Timings are descriptive, never the viajante bench gate.
"""

import asyncio
import gc
import inspect
import json
import os
import statistics
import sys
import tempfile
import time
import tracemalloc
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

import _isolate  # noqa: E402, F401

from test_google_flights_public import OUT, _itinerary_row, _results_page  # noqa: E402
from test_history import T0, _flight_report  # noqa: E402
from viajante import airports, evidence, history, mcp_handlers, mcp_server  # noqa: E402
from viajante.google_flights import SweepHttpResponse  # noqa: E402
from viajante.google_flights_public import PublicGoogleFlightsHttpSource  # noqa: E402
from viajante.models import FlightQuery  # noqa: E402


def measure(label, fn, *, repeat=9, batch=1, prepare=lambda: None):
    prepare()
    fn()
    samples = []
    for _ in range(repeat):
        prepare()
        start, cpu = time.perf_counter_ns(), time.process_time_ns()
        for _ in range(batch):
            fn()
        samples.append((time.perf_counter_ns() - start, time.process_time_ns() - cpu))
    prepare()
    gc.collect()
    tracemalloc.start()
    fn()
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    wall, cpu = (statistics.median(column) / batch / 1000 for column in zip(*samples, strict=True))
    print(f"{label:24} {wall:11.2f} {cpu:11.2f} {peak:12d}", flush=True)


class Pages:
    """Vary the day of the public-page fixture. Count decoded bodies, not TLS bytes."""

    def __init__(self):
        self.bodies = {}
        probe = PublicGoogleFlightsHttpSource(currency="USD", client=object())
        template = _results_page([_itinerary_row("JFK", "LHR", h, 420 + h) for h in range(8, 16)])
        for offset in range(-3, 31):
            day = OUT + timedelta(days=offset)
            url = probe._url(FlightQuery("JFK", "LHR", day))
            self.bodies[url] = template.replace(
                str([OUT.year, OUT.month, OUT.day]), str([day.year, day.month, day.day])
            )
        self.sent = []

    def get(self, url, *, timeout):
        self.sent.append(url)
        return SweepHttpResponse(200, self.bodies[url], url)

    def get_many(self, urls, *, timeout):
        return [self.get(url, timeout=timeout) for url in urls]


def searches(pages):
    routes = [f"JFK-LHR:{OUT + timedelta(days=i)}" for i in range(20)]

    def fresh():
        mcp_handlers._CACHE.clear()
        evidence.clear()
        pages.sent.clear()
        result = mcp_handlers.search_flights_tool(routes[:7], currency="USD", nearby_days=3)
        assert result["status"] == "ok" and len(result["queries"]) == 7
        for query in result["queries"]:
            assert len(query["offers"]) == 8
            grid = query["nearby_dates"]["prices"]
            assert len(grid) == 7 and all(cell["price"] == 428 for cell in grid)
        return result

    measure("7 overlapping windows", fresh)
    print(
        "GETs, decoded bytes:",
        len(pages.sent),
        sum(len(pages.bodies[u].encode()) for u in pages.sent),
    )
    mcp_handlers._CACHE.clear()
    evidence.clear()
    reports = []
    for route in routes:
        payload = mcp_handlers.search_flights_tool([route], currency="USD")
        assert payload["status"] == "ok" and len(payload["queries"][0]["offers"]) == 8
        reports.append(payload)

    def refill():
        evidence.clear()
        for result in reports:
            evidence.record(result)

    claim = f"JFK LHR {OUT} USD 428"
    negative = claim + " EUR 5000"
    assert evidence.verify_answer(claim)["ok"]
    assert not evidence.verify_answer(negative)["ok"]
    measure("verify cold (negative)", lambda: evidence.verify_answer(negative), prepare=refill)
    measure("verify warm (negative)", lambda: evidence.verify_answer(negative), batch=5)
    measure("verify warm (owned)", lambda: evidence.verify_answer(claim), batch=5)
    measure("offer miss cold", lambda: evidence.find_offer("absent", 428, "USD"), prepare=refill)
    measure("offer miss warm", lambda: evidence.find_offer("absent", 428, "USD"), batch=10)
    measure("replay", lambda: mcp_handlers.search_flights_tool([routes[0]], currency="USD"))
    # Include the initial cache entry and preallocate the HTTP pages before tracing.
    evidence.clear()
    mcp_handlers._CACHE.clear()
    gc.collect()
    tracemalloc.start()
    first = mcp_handlers.search_flights_tool([routes[0]], currency="USD")
    assert not first.get("cached")
    del first
    for _ in range(20):
        replay = mcp_handlers.search_flights_tool([routes[0]], currency="USD")
        assert replay["cached"]
        del replay
    gc.collect()
    print("first search + 20 replays retained bytes:", tracemalloc.get_traced_memory()[0])
    tracemalloc.stop()
    return routes[0]


def real_size_page():
    """A page padded to the 4.5 MB a rendered one-way search returns: CSS, scripts, cards."""
    from viajante.google_flights import SweepHttpResponse

    try:
        from viajante.page_filter import PageFilter
    except ImportError:
        PageFilter = None
    trip = FlightQuery("JFK", "LHR", OUT)
    rows = [_itinerary_row("JFK", "LHR", h, 420 + h) for h in range(8, 16)]
    markup = '<div class="a b" jsdata="x;_;1"><span>7:25 PM</span><span>8 hr</span></div>'
    body = (
        "<style>" + ".a{color:red}" * 108_000 + "</style>"
        "<script>" + "window.x=1;" * 28_000 + "</script>"
        "<ul>" + f"<li>{markup * 180}</li>" * 170 + "</ul>" + _results_page(rows)
    ).encode()
    source = PublicGoogleFlightsHttpSource(currency="USD", client=object())
    url = source._url(trip)

    def read():
        if PageFilter is None:
            text = body.decode()
        else:
            page = PageFilter()
            for start in range(0, len(body), 11_000):
                page.feed(body[start : start + 11_000])
            text = page.result().decode()
        assert len(source._parse_response(SweepHttpResponse(200, text, url), url, trip)) == 8

    measure("real-size page", read)
    print("real-size page bytes:", len(body))


def idle_session():
    """Start the installed entry, list the tools, call nothing: most sessions end there."""
    import subprocess
    from importlib.util import find_spec

    module = "viajante.mcp_front" if find_spec("viajante.mcp_front") else "viajante.mcp_server"
    hello = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "bench", "version": "1"},
    }
    messages = [
        {"id": 0, "method": "initialize", "params": hello},
        {"method": "notifications/initialized"},
        {"id": 1, "method": "tools/list", "params": {}},
    ]
    env = {**os.environ, "PYTHONPATH": str(Path(evidence.__file__).resolve().parents[1])}
    samples = []
    for _ in range(6):
        start = time.perf_counter()
        server = subprocess.Popen(
            [sys.executable, "-m", module],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
        )
        for message in messages:
            server.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
            server.stdin.flush()
            if "id" in message:
                assert "result" in json.loads(server.stdout.readline())
        ready = (time.perf_counter() - start) * 1000
        rss = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(server.pid)], capture_output=True, text=True, check=True
        )
        samples.append((ready, int(rss.stdout) / 1024))
        server.communicate()
    # The first start records the answers.
    ready, rss = (statistics.median(column) for column in zip(*samples[1:], strict=True))
    print(f"idle MCP session ({module}): ready ms {ready:.1f}, RSS MB {rss:.1f}")


def history_io():
    entries = [
        history.flight_observations(_flight_report(420 + i % 10, at=T0 + timedelta(hours=i)), {})[0]
        for i in range(2000)
    ]
    history.append_observations(entries)
    size = history._path().stat().st_size
    print("2000 observations on disk:", size)
    measure("history append at cap", lambda: history.append_observations(entries[:1]))

    def forget_history():
        for name in ("_clean_log", "_last_series"):
            if hasattr(history, name):
                setattr(history, name, None)

    measure(
        "history read cold", lambda: history.price_history(route="JFK-LHR"), prepare=forget_history
    )
    measure(
        "history new filter",
        lambda: history.price_history(route="JFK-LHR"),
        prepare=lambda: history.price_history(limit=1),
    )
    measure("history read warm", lambda: history.price_history(route="JFK-LHR"))
    assert history.price_history()["stored_entries"] == 2000


def planning(pages, call):
    """Same MCP response and pages, first full, then opt-in deltas and bounded scope."""
    from random import Random

    from test_combinations import _pool
    from test_incremental_adaptive import apply_delta
    from viajante import watch
    from viajante.combinations import _paths

    args = {"routes": [f"JFK-LHR:{OUT + timedelta(days=i)}" for i in range(7)], "currency": "USD"}

    def replay_window(days):
        request = {
            "routes": [f"JFK-LHR:{OUT + timedelta(days=i)}" for i in range(days)],
            "currency": "USD",
        }
        pages.sent.clear()
        with patch("viajante.flights.datetime") as clock:
            clock.now.return_value = T0
            initial = call("search_flights", dict(request, incremental=True)).structured_content
        assert len(pages.sent) == days and all(len(q["offers"]) == 8 for q in initial["queries"])
        first = pages.sent[0]
        pages.sent.clear()

        def replay(incremental):
            query = dict(request, since_result=initial["result_id"]) if incremental else request
            response = call("search_flights", query)
            assert response.structured_content["cached"] and not pages.sent
            if incremental:
                assert response.structured_content["patch"] == []
            return len(response.model_dump_json(by_alias=True, exclude_none=True).encode())

        sizes = []
        for incremental in (False, True):
            sizes.append(replay(incremental))
            label = f"{days} days, " + ("delta" if incremental else "full")
            measure(label, lambda incremental=incremental: replay(incremental))
            print(label, "MCP CallToolResult bytes:", sizes[-1])
        assert sizes[1] < sizes[0] / 100

        # Simulate cache expiry. All retrieval times change and one fare moves.
        with (
            patch.dict(pages.bodies, {first: pages.bodies[first].replace("428", "419")}),
            patch("viajante.flights.datetime") as clock,
        ):
            clock.now.return_value = T0 + timedelta(minutes=6)
            with patch.object(mcp_handlers, "CACHE_SECONDS", 0):
                changed = call("search_flights", dict(request, since_result=initial["result_id"]))
            full = call("search_flights", dict(request, incremental=True)).structured_content
            assert len(pages.sent) == days and full["queries"][0]["offers"][0]["price"] == 419
            assert full["observed_at"] != initial["observed_at"]
            assert apply_delta(initial, changed.structured_content) == dict(full, cached=False)
            print(
                days,
                "days, changed MCP CallToolResult bytes:",
                len(changed.model_dump_json(by_alias=True, exclude_none=True).encode()),
            )

    replay_window(7)
    replay_window(31)

    def fresh(budget):
        mcp_handlers._CACHE.clear()
        evidence.clear()
        pages.sent.clear()
        request = dict(args, query_budget=budget) if budget else args
        response = call("search_flights", request).structured_content
        assert len(pages.sent) == len(response["queries"]) == (budget or 7)
        assert all(len(q["offers"]) == 8 for q in response["queries"])
        if budget:
            assert response["completeness"] == "partial"
            assert len(response["coverage"]["scope"]["unsearched_queries"]) == 7 - budget

    for budget in (None, 3):
        measure("7 days, budget " + str(budget or 7), lambda budget=budget: fresh(budget))
        print(
            "GETs, decoded bytes:",
            len(pages.sent),
            sum(len(pages.bodies[u].encode()) for u in pages.sent),
        )

    saved = watch.watch_price_tool("fixture", kind="flight", params=args, remember_hours=1)
    assert saved["remembered"] and saved["recorded"] == 7
    snapshot = watch.get_travel_memory_tool("fixture")["memory"]
    assert sum(len(row["offers"]) for row in snapshot["queries"]) == 56
    print("7 days, watches file bytes:", watch._path().stat().st_size)

    rng = Random(1)
    pools = [_pool(i * 2, 100, rng) for i in range(6)]

    def paths():
        count, best = _paths(pools, 180, None, 5)
        assert count == 10**12 and len(best) == 5 and best[0][0] == 6

    measure("6 x 100 synthetic paths", paths)


async def stdio(route):
    """Client, pipes, server, schema validation and back. Exclude initialization."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=[str(Path(__file__).resolve()), "--fixture-server"],
        env={**os.environ, "PYTHONPATH": str(Path(evidence.__file__).resolve().parents[1])},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        await session.list_tools()
        args = {"routes": [route], "currency": "USD"}
        initial = await session.call_tool("search_flights", args)
        assert not initial.is_error and initial.structured_content["status"] == "ok"
        workloads = [
            ("search_flights", "search_flights", args),
            ("verify_answer", "verify_answer", {"answer": "JFK LHR USD 428"}),
        ]
        if "incremental" in inspect.signature(mcp_handlers.search_flights_tool).parameters:
            batch = {
                "routes": [f"JFK-LHR:{OUT + timedelta(days=i)}" for i in range(7)],
                "currency": "USD",
            }
            base = await session.call_tool("search_flights", dict(batch, incremental=True))
            delta = dict(batch, since_result=base.structured_content["result_id"])
            workloads.extend(
                [("7 full", "search_flights", batch), ("7 delta", "search_flights", delta)]
            )
        for label, name, request in workloads:
            samples = []
            for _ in range(10):
                start = time.perf_counter_ns()
                result = await session.call_tool(name, request)
                samples.append(time.perf_counter_ns() - start)
                assert not result.is_error and result.structured_content["status"] == "ok"
                assert result.structured_content["cached" if name == "search_flights" else "ok"]
                if "since_result" in request:
                    assert result.structured_content["patch"] == []
            print(f"stdio {label} wall us: {statistics.median(samples[1:]) / 1000:.2f}")


def main():
    pages = Pages()

    def source(**kwargs):
        return PublicGoogleFlightsHttpSource(**kwargs, client=pages)

    if sys.argv[1:] == ["--fixture-server"]:
        with patch("viajante.flights.GoogleFlightsHttpSource", source):
            mcp_server.build_server().run(transport="stdio")
        return
    print(sys.version.split()[0], evidence.__file__)
    print(f"{'workload':24} {'wall us':>11} {'CPU us':>11} {'peak Python B':>12}")
    with (
        patch("viajante.flights.GoogleFlightsHttpSource", source),
        closing(asyncio.new_event_loop()) as loop,
    ):
        route = searches(pages)
        server = mcp_server.build_server()

        def call(name, args):
            result = loop.run_until_complete(server.call_tool(name, args))
            assert not result.is_error, result.content
            return result

        measure("lookup city warm", lambda: airports.lookup_airports("London"), batch=50)
        measure("MCP runtime info", lambda: call("get_runtime_info", {}))
        measure("MCP airport", lambda: call("lookup_airports", {"query": "London"}))
        args = {"routes": [route], "currency": "USD"}
        measure("MCP replay", lambda: call("search_flights", args))
        replay = call("search_flights", args)
        assert replay.structured_content["cached"]
        assert json.loads(replay.content[0].text) == replay.structured_content
        print("MCP replay text bytes:", len(replay.content[0].text.encode()))
        measure("MCP verify", lambda: call("verify_answer", {"answer": "JFK LHR USD 428"}))
        if "incremental" in inspect.signature(mcp_handlers.search_flights_tool).parameters:
            planning(pages, call)
    real_size_page()
    history_io()
    asyncio.run(stdio(route))
    if os.name == "posix":
        idle_session()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as state, patch.dict(os.environ, VIAJANTE_STATE_DIR=state):
        main()
