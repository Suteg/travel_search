---
name: viajante
description: Search flights and hotels with the viajante MCP tools and report only what the provider returned. Use for fares, dates, routes, airports, hotel stays and price checks.
compatibility: Needs the viajante MCP server (uv and Python 3.10 or later on the machine).
---

# viajante

viajante returns provider evidence. You weigh it: price, duration, stops, clocks, rating. It never converts currency and never guesses.

## Which path

- **Tools are listed.** You are connected. Check `get_runtime_info` and the listed inputs. If `get_guide` accepts `topic`, pass `"choose"` for the index or a tool name for a call template. Omit it for the full guide.
- **Nothing installed, you have a shell.** Primary: `npx -y @viajante/mcp` (needs uv and Python 3.10+). No Node: `uvx --from viajante[mcp] viajante-mcp`. If `viajante-mcp` says it needs the mcp extra, you are not in a checkout: use that uvx line, not `uv sync`.
- **CLI only.** `viajante <cmd> --help` and `viajante --version`. Hotels need `--currency`.
- **No shell and no local process.** You cannot search. Loopback HTTP has no auth and is never hosted. `server.json` has no remotes. Do not invent a URL.

## Before a search

- Name the origin and destination as IATA codes, or call `lookup_airports`. Ask when a city has several airports.
- Currency: pass `currency`, or name an origin airport so it is proven. Google and Booking hotels require `currency`. Skiplagged quotes USD. Never assume a currency.
- One search runs at a time. A `search_in_progress` error is not a timeout; wait, do not retry blindly.
- `carry_on` is cabin bags for the whole party and is checked on the page. Checked bags are unsupported. Never substitute a cabin bag. `max_stops` is 0, 1 or 2.

## Read the envelope first

Every tool except `lookup_airports` returns `status`, `completeness`, `empty_reason`, `empty_note`, `completeness_note`, `error_code`.

- Only `empty_reason: provider_empty` means "none found".
- `filtered_out`: viajante's filters removed rows the provider returned.
- `not_loaded`, `blocked`, `markup_drift`: the search did not complete. Availability is unknown; say what was searched.
- `completeness: partial`: read `completeness_note` and each query row. A calendar with failed days is not a clean ok.
- `rate_limited: true`: wait until `retry_after`, tell the user, send nothing else.

## Choose one starting tool

- For fixed dates use `search_flights`. Add `nearby_days` for context while keeping the original offers. For daily prices from start to end use `search_dates`. To shop the lowest priced day within ±N of a date use `search_flex`. Use `search_explore` for an open destination. For low fares from a home airport save it with `manage_profile` and call `search_deals`.
- `search_trip` already searches flights and a hotel. For a stay alone use `search_hotels`. Keep free cancellation unless the traveller explicitly opts out.
- With a hotel `selection_id`, use `get_hotel_details`. For direct rates by name and city or Skiplagged ID use `search_hotel_rooms`.
- Google hotel filters (`amenities`, `star_classes`, `min/max_nightly_price`, `property_types` subtypes, `min_rating`) are Google-only: Booking/Skiplagged stamp them `applied.not_applied`. Subtypes check locally on observed `place_types`; unknown type never passes.
- Only on request, `search_split_tickets` shops separate tickets. With existing one-way pools from `search_flights` (`incremental=true`), use `combine_flights` with their result IDs. Connections are unprotected.
- For a recent flight, copy `offer.evidence.evidence_id`. Pass `{"evidence_id":"<id>"}` as a leg to `validate_itinerary` before calling an assembled route compliant. Unknown never passes. Pass the same selector as the offer to `recheck_offer` for a fresh price. `check_failed` leaves availability unknown.
- Read recorded changes with `price_history` or saved quotes with `get_travel_memory`. A named `watch_price` call runs a fresh search and records prices. Never loop it.
- Treat `error.suggested_tool` as a hint. Check its template and preserve all requested filters.

## Answering

- State only amounts, codes, dates and links a tool returned. Never invent a fare, bag fee, IATA code or exchange rate.
- Pass the draft to `verify_answer` before replying.
- Remind the traveller to verify the total and the cancellation terms on the provider before booking.
