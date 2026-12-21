# MCP workload measurements

## Reproduce the comparison

Use the same interpreter, workload script, fixtures and installed dependencies
on both runs. The script prints the loaded source path first. It uses temporary
state, a frozen date and an in-memory HTTP fixture. It never needs a provider,
a personal itinerary or Chromium.

```sh
uv sync --locked
base=$(mktemp -d)
git archive 72137eb src | tar -xf - -C "$base"
PYTHONPATH="$base/src" uv run --locked python scripts/bench-workloads.py
PYTHONPATH="$PWD/src" uv run --locked python scripts/bench-workloads.py
uv run --locked viajante bench
```

The measurements below compare 1.7.0 (`72137eb`, A) with the optimized source
(B) on Apple Silicon, Python 3.13.7 and MCP 2.3.0. Each number is the median
of four process medians, in order A B B A A B B A. Each process warms up
once and takes nine samples. Short operations use batches. The cold cases
clear the corresponding indexes before each sample. Process CPU time uses
`process_time_ns`. A separate call measures peak Python allocations with
`tracemalloc`. Native allocations, process RSS and provider latency are
outside these measurements. Ratios use unrounded times.

## Real pages and idle sessions

The fixtures in the script are 3 KB pages. Google's are 2 to 4.5 MB, so three costs did
not show in the tables below. These numbers compare `aff51e0` with the filtered pages,
bounded calendars and stdio front, on an Apple M4 with Python 3.13.7. Captured pages were
replayed from a loopback server to both versions as separate processes, and both wrote
the same report, byte for byte apart from timestamps. The pages are not in the repository.

| Replay of real pages | Before | After |
| --- | ---: | ---: |
| 8-day round-trip calendar, requests | 72 | 32 |
| 8-day round-trip calendar, decoded MB | 142.7 | 63.9 |
| 8-day round-trip calendar, CPU ms | 602 | 218 |
| 8-day round-trip calendar, peak RSS MB | 208 | 76 |
| 8-day round-trip calendar, 900 ms per response, s | 8.9 | 3.8 |
| 31-day one-way calendar, CPU ms | 978 | 727 |
| 31-day one-way calendar, peak RSS MB | 598 | 88 |
| One search, peak RSS MB | 104 | 57 |

One live run of each version, 20 seconds apart, on MAD-NRT over four days with 12 nights
returned the same fares, carriers and stops. It took 16 requests, 4.03 MB on the wire and
3.6 s, against 37, 9.46 MB and 6.1 s. How many return pages a day needs depends on its
fares. A route where every candidate could still hold the cheapest one-stop reads all eight.

| MCP session that calls no tool | Before | After |
| --- | ---: | ---: |
| Ready after `tools/list`, ms | 316 | 23 |
| CPU, ms | 373 | 25 |
| RSS, MB | 77.2 | 19.6 |
| macOS memory footprint, MB | 61.0 | 10.0 |

Start to first tool result is unchanged (328 and 316 ms), because the first call starts
the full server. A warm call costs about 15 µs more for the extra pipe.

A results page takes about 256 KB on the wire and Google spends about 0.9 s preparing it.
Its data is in the last 4%, so ending the download early saves nothing. Those two are the
floor for one search.

## What a client waits for

The stdio workload launches the real server, replacing only the public flight
client with a fixture. It initializes a session, lists tools and runs a search
before timing calls. The client receives the full result through the pipes.
The in-process MCP rows time `server.call_tool` including validation and
serialization. They use a separate ledger filled by replays.

| Warm operation | Before, ms | After, ms | Speedup |
| --- | ---: | ---: | ---: |
| stdio, verify a supported claim | 5.160 | 0.736 | 7.01× |
| stdio, replay eight offers | 2.263 | 1.220 | 1.86× |
| MCP, verify a supported claim | 8.782 | 0.100 | 87.43× |
| MCP, replay eight offers | 1.411 | 0.237 | 5.95× |
| MCP, look up a city | 1.272 | 0.143 | 8.87× |
| MCP, runtime information | 0.960 | 0.183 | 5.25× |

The stdio verification medians ranged from 4.70 to 5.59 ms on A and
0.67 to 1.13 ms on B. The replay's text block remained 16,885 bytes,
with identical content to its structured result after JSON decoding.
Results still include both representations. Initialization and tool
discovery are outside the timed interval.

## Work avoided

Seven consecutive departures with `nearby_days=3` produce seven grids
of seven cells. The fixture has eight offers per day. Sharing fully parsed
priced days inside the search reduced 56 GETs to 13, the number of unique
days. Decoded HTML fell from 172,592 to 40,066 bytes. Actual compressed
network bytes depend on the provider. Partial pages, unpriced days and
failed requests are ineligible for reuse.

A separate round-trip fixture sent one outbound and eight return requests.
Checking the selected outbound while each page tree is open reduced HTML
parses from 17 to 9 for both serial and batched reads. The deliberately
incorrect echo still raised a partial-page error and the fare stayed the same.

The local verification and offer lookup rows use 20 distinct searches.
The negative claim adds an unowned amount and currency. The offer lookup
asks for an absent evidence ID. A single query plus 20 replays retained
569,321 vs 38,135 traced bytes after collection, a 93.3% reduction. The
first verification and first offer lookup allocate more memory to build
their indexes. Subsequent calls reuse the indexes while their evidence
remains in the ledger.

| In-process workload | Wall time, µs before → after | CPU, µs before → after | Peak Python bytes before → after |
| --- | ---: | ---: | ---: |
| Seven overlapping grids | 29,966 → 8,472 | 29,932 → 8,471 | 1,696,777 → 1,574,077 |
| Verify unsupported claim, cold | 8,702 → 4,189 | 8,695 → 4,183 | 42,956 → 65,874 |
| Verify unsupported claim, warm | 12,440 → 6.29 | 11,934 → 6.3 | 42,844 → 4,303 |
| Verify supported claim, warm | 12,859 → 3.48 | 12,553 → 3.5 | 42,790 → 4,294 |
| Look up missing offer, cold | 5,970 → 959 | 5,923 → 959 | 6,312 → 26,520 |
| Look up missing offer, warm | 5,915 → 0.89 | 5,837 → 0.9 | 6,312 → 360 |
| Append at the history cap | 8,062 → 1,269 | 7,867 → 1,101 | 3,459,155 → 2,022,111 |
| Read history, cold | 8,567 → 7,988 | 8,547 → 7,952 | 6,931,150 → 6,761,764 |
| Change history filter | 8,400 → 4,361 | 8,389 → 4,361 | 6,931,150 → 4,455,518 |
| Repeat history filter | 8,683 → 402 | 8,684 → 401 | 6,931,150 → 1,025,712 |

The history fixture is one series of 2,000 observations. Its new JSONL
file took 1,006,000 bytes instead of 1,096,000. Existing lines keep their
encoding. Reads still check the file on every call. Only a byte match
against a previously validated log permits decoding in groups or reusing
a small result. A changed or unreadable file takes the ordinary validation
or error path. Writes still lock and replace the file atomically.

## One live parser check

A separate opt-in control used the built-in live sweep once. Its HTTP 200
page had 2,462,930 decoded UTF-8 bytes and 15 parsed cards. Both revisions
received the same body in memory and produced matching card digests.
Across 13 iterations including a fresh text copy, median process CPU fell
from 11.85 to 6.69 ms. Peak traced allocations fell from 39,371,850 to
17,557,996 bytes. The live sweep took 1.254 seconds. One request cannot
establish an end-to-end network speedup. The page was discarded.

## Opt-in planning workloads

The same script also compares full replay with `since_result` on a build
supporting both. This section reports one additional run on Python 3.13.7
and MCP 2.3.0. Each day has eight fixture offers. A warm replay sends zero
provider requests in both modes. The size is the UTF-8 encoded SDK
`CallToolResult`, including text and structured content. JSON-RPC framing
and network compression are outside this measurement.

| Window | Full bytes | Unchanged bytes | One fare and all timestamps changed, bytes |
| --- | ---: | ---: | ---: |
| 7 days, 56 offers | 242,928 | 882 | 14,758 |
| 31 days, 248 offers | 1,070,934 | 882 | 55,414 |

The changed case expires the cache, advances the fixture clock by six
minutes and changes one fare from 428 to 419. It repeats every provider
request through the public-page parser. The script applies the patch to
the initial response and checks the result against the complete new
document. Encoded sizes can vary slightly with the fetch timing field.

| Warm MCP replay including serialization | Full | Incremental |
| --- | ---: | ---: |
| 7 days, median wall µs | 3,979 | 529 |
| 7 days, median process CPU µs | 3,402 | 474 |
| 7 days, peak traced bytes | 786,393 | 26,609 |
| 31 days, median wall µs | 12,213 | 710 |
| 31 days, median process CPU µs | 11,367 | 542 |
| 31 days, peak traced bytes | 3,444,424 | 27,157 |

A separate stdio client saw a median of 14.0 ms for seven full days and
3.94 ms for the unchanged reply. Measurements include local process and
pipe overhead. The reductions depend on payload size and cache hits.

A three-query budget over seven candidate days fetched three pages
(9,246 decoded bytes) and marked the other four unsearched. The full
search fetched seven (21,574 bytes). This trades coverage for fewer
requests. The seven-day watch with 56 historical offers occupied 33,061
bytes in the watches file, down from 93,645 in the initial indented
prototype with repeated query data. The separate observation log still
records one observation per priced query.

A synthetic six-leg case with 100 eligible tickets per leg has exactly
10¹² time-compatible paths. The local solver counted them and returned
five in 1.97 ms median wall time with 434,144 peak traced bytes. This
measures the path algorithm alone. Tests compare it to exhaustive
enumeration on smaller pools with time limits, ties and empty results.

## MCP tool selection

The catalogue test uses the real SDK's `tools/list` response and the 24 primary
templates and 17 variants returned by `get_guide`. It fills placeholders with
test inputs from `tests/test_mcp_tool_choice.py`. Three calls take no arguments.
Each of the remaining 38 examples is checked against its own schema and the
other 23 schemas, giving 874 checks against other tools.

| JSON Schema check | d95df00 | Updated catalogue |
| --- | ---: | ---: |
| Examples matching the intended schema | 38 | 38 |
| Examples also matching another schema | 38 | 2 |
| Matches across all 874 other-tool checks | 230 | 2 |
| Compact UTF-8 bytes for the tool list | 64,417 | 64,124 |

The same examples were used on both versions. The old schemas allowed extra
keys that the server would reject at runtime. The two remaining matches are the
two directions of the same pair. A watch name can select a local quote with
`get_travel_memory` or run and record a fresh search with `watch_price`.
These counts measure schema ambiguity. They say nothing about a particular
model's accuracy or how many provider calls would have been made.

For the byte counts, serialize the SDK tool objects with aliases, omitting
nulls, compact JSON separators and no ASCII escaping. The task index itself
takes 1,888 UTF-8 bytes, compared with 35,789 for the full guide, excluding
the result envelope. Run the tests without a live provider or Chromium.

```sh
PYTHONPATH=tests uv run --locked python -m unittest test_mcp_tool_choice test_stdio_finalists
uv run --locked python scripts/mcp-smoke.py
```

## Regression checks

The offline suite checks request counts, separation by occupancy and trip
length, partial loads, cancellation at ledger capacity, caller mutation,
provider blocks, selected outbound evidence, schema validation and same-size
history edits. The workload numbers are descriptive. The existing
`viajante bench` gate and its baseline are unchanged.
