"""Offline workloads above the parser. Run with uv run python scripts/bench-workloads.py.

Use the same script and fixtures on both revisions. PYTHONPATH may point at
another checkout's src. Timings are descriptive, never the viajante bench gate.
"""

import asyncio
import gc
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
        for offset in range(-3, 23):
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
        for name, request in (
            ("search_flights", args),
            ("verify_answer", {"answer": "JFK LHR USD 428"}),
        ):
            samples = []
            for _ in range(10):
                start = time.perf_counter_ns()
                result = await session.call_tool(name, request)
                samples.append(time.perf_counter_ns() - start)
                assert not result.is_error and result.structured_content["status"] == "ok"
                assert result.structured_content["cached" if name == "search_flights" else "ok"]
            print(f"stdio {name} wall us: {statistics.median(samples[1:]) / 1000:.2f}")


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
    history_io()
    asyncio.run(stdio(route))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as state, patch.dict(os.environ, VIAJANTE_STATE_DIR=state):
        main()
