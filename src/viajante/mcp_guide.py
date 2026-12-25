"""Server instructions and the long guide for the MCP server. No SDK import."""

from __future__ import annotations

from viajante.mcp_catalog import tool_index

# Sent on every connection, so it carries only the rules a model must not miss.
INSTRUCTIONS = """\
Choose one starting tool. get_guide(topic="choose") lists tasks. Pass a tool name as
topic for an argument template, filters and alternatives. Full rules at viajante://guide.

Known route and dates → search_flights. Calendar → search_dates. Flexible date plus
offers → search_flex. Open destination → search_explore. Flights + hotel → search_trip.
Deals from home → search_deals.
Hotels → search_hotels. With selection_id use get_hotel_details. Direct room rates
by name or hotel_id → search_hotel_rooms. Avoid repeating searches a tool includes.
Also search_split_tickets for opt-in split quotes, combine_flights for existing one-way pools.
Separate tickets are unprotected. With offer.evidence.evidence_id, validate_itinerary
checks constraints offline and recheck_offer refreshes a fare. check_failed proves nothing.
Read price trends from the local observation log. get_travel_memory reads past offers.
watch_price with a name shops and writes. Never loop searches.

Read the envelope first except on lookup_airports. Check status, completeness,
empty_reason and notes.
Only provider_empty means "none found". filtered_out means local filters removed rows.
not_loaded means unknown. Empty is not absent. Recommendation labels are roles.
Before replying, pass the draft to verify_answer. Never invent prices, codes or fees.
Ask for an unproven country, destination or currency. Hotels require currency except
Skiplagged USD. No FX. bags / carry_on are checked (unsupported) / cabin (party total).
max_stops is 0, 1 or 2. Never drop a filter. Honor requested dates, party and cabin.
Pass carrier and airport lists as comma-separated codes. Times are local. Duration and
layover limits use hours. With multi-city use fetch=detail (Chromium).
One search at a time. Busy is not a timeout. deadline_seconds leaves unfinished rows
unknown. For rate_limited true, tell the user to wait and include retry_after (UTC) when known.
Do not retry, switch fetch mode or fan out other searches.
Only on request, search_hidden_city (Skiplagged USD) at most once after search_flights
for a named route, never with named bags, and never mix its rows with Google evidence.
"""

GUIDE = (
    r"""# viajante MCP guide

## Overview

viajante-mcp is the stdio MCP server for local flight and hotel search.
You are connected to it. Call a tool, then read the envelope before the rows.
This guide is the long reference, also the `viajante://guide` resource and the `get_guide` tool.

## Choose one starting tool

Call get_guide(topic="choose") for this index or use an exact tool name as topic
for an argument template, filters and alternatives. Avoid running two tools for one question.

"""
    + tool_index()
    + r"""

## Install

```
Install:  npx -y @viajante/mcp
No Node:  uvx --from 'viajante[mcp]' viajante-mcp
Checkout: uv sync --extra mcp && uv run viajante-mcp
Browser:  uvx --from 'viajante[mcp,browser]==<version>' playwright install chromium
          (only for --fetch detail, Booking.com and search_explore; extras must match the MCP env)
```

`<version>` is the running package from `get_runtime_info` or `viajante --version`.
`uv sync` does not put `viajante-mcp` on PATH. If the process exits saying it needs
the mcp extra and you are not in this checkout, use the uvx line, not `uv sync`.
An npm MCP and a separate uv tool can differ; unpinned `uvx` can reuse an old install.

A hosted chat with no shell and no local process cannot search. Stdio is the default
transport. `viajante-mcp --transport streamable-http` serves the same tools on a local
endpoint (default `http://127.0.0.1:8000/mcp`). It has no authentication, binds
loopback, and is never hosted. `server.json` has no remotes. Do not invent an endpoint.
Every search leaves from this machine's IP and the machine-wide provider cooldown
applies to every client.

## Tools and the one-search rule

Tools: search_flights, search_dates, search_flex, search_explore,
search_hotels, search_hotel_rooms, search_trip, lookup_airports, search_hidden_city,
compare_awards, lookup_transfers, validate_itinerary, plan_stay_blocks,
split_stay_costs, verify_answer, get_runtime_info.
Also combine_flights and get_travel_memory, both local reads that may run during a search.
Also search_split_tickets (see Split tickets), a search that takes the one-search lock.
Also recheck_offer, a search that takes the one-search lock (see Re-checking an offer).
Also get_guide, which returns this guide (the same text as the viajante://guide resource).
Also get_hotel_details, which reads a hotel offer this process returned.
room_rates false is a local read and may run during a search; room_rates true
asks the provider and takes the one-search lock.
Also price_history (local read of recorded observations; may run during a search) and
watch_price (listing is local, named runs take the search lock, see Price history and watches).
Also search_deals, a search that takes the one-search lock, and manage_profile, a local
read or write (see Deals from home).
No auth. One search at a time in this process. A second search while one is
running raises "a viajante search is already running in this process" immediately.
That busy error is not MCP timeout -32001; do not treat timeouts as lock-busy
or retry them 8×60s. lookup_airports, compare_awards, lookup_transfers,
validate_itinerary, plan_stay_blocks, split_stay_costs, verify_answer, and get_runtime_info may run
during a search. get_guide may also run during a search. get_hotel_details with
room_rates false may also run during a search.

Progress, cancel, deadline: a search tool sends notifications/progress only when the
client sends a progressToken; they are informational and the result is still the reply.
Cancelling the request stops the search at its next checkpoint and frees the lock; a
cancelled search is not cached, recorded as evidence, or counted toward a cooldown.
deadline_seconds is an argument of search_flights, search_dates, search_flex,
search_explore, search_deals, search_hotels, search_trip and search_split_tickets. Passing it to
search_hidden_city, search_hotel_rooms, recheck_offer, get_hotel_details or
watch_price is invalid_parameter. VIAJANTE_MCP_DEADLINE_SECONDS bounds those five
when set, and fills an omitted deadline_seconds on the tools that take the
argument. A deadline stops starting new queries after that many seconds and
returns what finished:
coverage.complete is false, coverage.stopping_reason is deadline, status is ok while
any row has evidence (otherwise timeout), completeness is partial, and each unfinished
query carries error code deadline with empty_reason not_loaded. That is availability
unknown, never "no results". The error carries no retry_after. A partial result is not
cached; ask again with a larger deadline_seconds or none.
In search_explore, `not_loaded` under a deadline means the prices weren't loaded,
even if destinations are listed.
Long round-trip date sweeps (search_dates or search_flex with a stay) read the
window in groups of at most the sweep concurrency: that group's outbound
boards, then those days' return pages (at most eight per day), then the next
group. A day is reported only after it finishes; a day the deadline cut is not.
Pass deadline_seconds on those calls so finished
days come back early
instead of waiting out the whole window. Unfinished days carry error code deadline
and empty_reason not_loaded; finished days keep the prices that arrived.

## Bounded searches, changes and local combinations

search_flights query_budget (1-31) allocates public one-way route/date queries after airport
expansion. adaptive_days (0-15 on either side) requires that budget. No nearby_days, detail or
packages. The first wave covers destinations then airport pairs. Follow-ups visit nearby dates
in order of observed seed fares. Retries can add requests. Up to 1024 candidates are allowed.
Read coverage.scope.unsearched_queries as not_loaded. An incomplete sample proves no optimum.

For search_flights and search_hotels, incremental=true adds result_id on cacheable success.
Repeat the same search with since_result set to that ID. A cached empty patch means the same
snapshot, with no fresh shop. If patch is present, match base_result_id to the stored document,
apply JSON Patch in order and replace cached and result_id from the reply. Otherwise use the
full reply. IDs require the same process and one of the last 20 evidence slots. After expiry
or restart, request another full baseline. Never apply a patch to a different result.

combine_flights reads 2-6 ordered legs locally. Each leg is {result_id, query_index} from
search_flights. Use a zero-based query_index when multiple queries were returned. Only priced
one-ways with matching airport, party and currency and proven UTC times qualify. Up to 100 offers
per leg. min_connection_minutes defaults to 180, max_connection_minutes is optional. top (1-50)
defaults to 5. Match parts by offer_index and evidence_id. Paths are limited to these offers.
Separate tickets are unprotected. Recheck each fare and run validate_itinerary on original
offers before claiming compliance.

## The result envelope

Read the envelope first. Every tool except lookup_airports (a bare list) puts
these top-level fields beside its payload: status (ok, no_results, rate_limited,
blocked, timeout, failed), completeness (complete, partial, blocked), empty_reason
(provider_empty, filtered_out, not_loaded; null when rows came back), empty_note
(that sentence, including what to do next), completeness_note when completeness is partial
or blocked,
error_code, retry_after / retry_after_seconds (a known cooldown), and observed_at
with observed_at_basis (fetch: when viajante asked; provider is reserved). Only
provider_empty may be told to a traveller as "no flights/hotels found". filtered_out
means viajante's own filters removed the provider's rows; not_loaded means the
search did not complete and availability is unknown. A calendar with failed days is
not a clean ok. partial means some queries
failed, part of the window is missing, or a loaded public page kept some itinerary
cards and skipped others: read the per-query rows. error_code cards_unparsed means
the page offered more itinerary cards than were parsed. The parsed rows stay; that
query's page_errors carry seen and parsed. Those rows are not a complete answer.
A page where every card failed is markup_drift. Filters (filtered_out) and route
or date matching are not unparsed cards. Offline tools
report status ok and are complete unless they say otherwise (unknown checks,
unallocated nights). get_guide carries the envelope too, beside its guide key.

## Evidence and replying

Results are raw owned evidence, not a recommendation. You choose: read the
payload, weigh price against duration, stops, clocks, and rating, and say why.
Before replying, pass the draft to verify_answer; it flags amounts,
currencies, codes, dates, and links no search in this process returned.
verify_answer checks provenance, not link reachability, availability or room fit.
Check get_runtime_info before searching; an npm MCP and a separate installed
uv tool may execute different package versions. Do not assume uvx updates either.

## Rate limits and cooldowns

If an error has rate_limited true, tell the user to wait. When it names a UTC
time, include it.
Do not retry, switch fetch mode, or fan out other searches. A recorded cooldown
pauses Google searches locally. An identical successful search within 5 minutes
comes back cached (cached: true) without a new request. The replay cache holds
at most 20 entries; a new successful search drops the oldest.

A rate-limited result or error that has a recorded cooldown also carries `retry_after` (ISO 8601
UTC) and `retry_after_seconds`. When they are absent no cooldown was recorded (for example a
proxied 429); do not invent a wait.

## Flight recommendation

A successful search_flights (and the flights half of search_trip) query may carry a
`recommendation` block beside its offers. It is additive evidence, not a verdict: `offers`
and their order do not change, and nothing in the block tells you what to book. It holds:

- `requirements`: each constraint you named (`max_stops`, `depart_window`, `depart_after`,
  `depart_before`, `arrive_before`, `arrive_after`, `max_duration`, `bags`, `carry_on`), with
  a per-offer status of `met`,
  `unmet` or `unknown`. `max_stops` appears even when it is only the default, so its presence
  does not mean you named a stop limit.
- `relaxed_requirements`: the requirements that were dropped so an entry could exist.
  An entry that relaxed one is not an exact match on that requirement; read this list first.
  An unknown field does not prove a requirement, so selecting it names that relaxation.
  When the query row has empty_reason filtered_out (envelope status no_results when every
  query is filtered_out) and a recommendation, offers is empty because your named filters
  removed every row, and the recommendation is a relaxed pick, not an exact match. Say which
  requirements were relaxed.
- `shortlist`: up to three offers with a role label, each with its score breakdown under the
  published `SCORE_WEIGHTS`, its `highlights` and `tradeoffs`. Role labels are `top_score`
  (highest weighted score), `lowest_price`, `shortest`, and `alternative`. When the
  lowest-price or shortest offer shares its stop count and departure slot with another
  pick, the separate entry is `lowest_price_distinct` or `shortest_distinct`. An offer can
  hold more than one label. A label is a role, not "buy this".
- `highlights` and `tradeoffs` come only from returned fields (price text, duration, stops,
  layover, clocks, carrier, bag counts). A missing field is reported as unknown, never filled.

Offers whose currency differs or is unproven are never price-compared or price-scored.
Provider-empty queries carry no recommendation. Round-trip and multi-city packages are never
relaxed. Fare rules (refund, change) are never in the rows, so the block makes no claim about them.

## Google price level

A successful flights query carries `price_insight`, null when the page has none.
`price_insight.level` is Google's comparison with its typical range, not a
forecast. Quote it as Google's label. Never turn it into a promise that the price will drop.
`level` is `low`, `typical`, or `high`. `typical_range` and `lowest` are the figures on
that page, in the quote currency. `history` stays null unless `include_price_history`
is true; those dates and prices are the page's own series. If the page data and the
heading disagree, `price_insight` is null and `price_insight_error` is `markup_drift`.
The search still succeeds. A flight `watch_price` result includes that run's
`price_insight`. The local `price_history` log does not.

## Public-page transport

Flights auto uses sweep public HTML bootstrap data, not unsigned shopping RPC.
Round trips pin up to eight owned outbound journeys and read the provider package
price from each return page; the result is scope-bound/partial and never a sum of
two one-way prices. Automatic typical-price calendar fanout is disabled. Dates and
flex request each named day (at most 31); flex then fetches the selected day freshly.
VIAJANTE_SWEEP_MODE=conservative caps HTTP/2 dispatch at two requests instead of
the standard eight. get_runtime_info reports the active mode and concurrency.
A Google pause (the provider's error code 13, kept in diagnostics, not in the lead
sentence) does not by itself prove an IP block. The first response says Google paused
the request, that availability is unknown, to wait 15-30 minutes, not to add airports,
and that it works better on your own computer: the ChatGPT or Claude desktop app with
npx -y @viajante/mcp, or pip install viajante. Those hits are saved beside the cooldown
file, so separate CLI runs add up. A data-less response of that kind records the shared
cooldown immediately. Three public-page pauses, or Explore catalog bodies with no wrb.fr
payload, inside 2 minutes record that same cooldown without a Retry-After header, and a
partial calendar carries retry_after plus completeness_note. A 429, a data-less pause, or
that burst stops unsent work and is not replayed or switched to detail. Later searches
fail immediately while the cooldown runs. The cooldown message says Google Flights is
likely blocking this shared IP because viajante is running in a cloud-hosted agent or
sandbox, names how long to wait, and says it works much better on your own computer.
A round-trip date or flex window reads its pages in bounded batches at that same
sweep concurrency, in groups of at most that many days: the group's outbound
boards, then those days' selected return pages (still at most eight), then the
next group. A day is reported only after it finishes. A 429 stops the unsent
pages and does not start another group's batch.
Error diagnostics distinguish real HTTP status from RPC status and unsent requests;
cooldown_basis distinguishes provider Retry-After from a heuristic pause.

## Choosing a search tool

search_dates returns daily fares between start and end inclusive, up to 31 days.
search_flex shops the lowest priced day within ±N days of the target date (around).
It includes the calendar.
Keep the requested day's offers with search_flights and nearby_days instead.
search_trip already shops flights and a hotel. search_split_tickets includes its
packaged baseline. Use combine_flights only for pools already returned.
Do not brute-force a date matrix. search_flights nearby_days (default 0, off)
adds nearby_dates to that search: the cheapest owned fare per day for ±N around
the requested date, delta against that date, and cheapest true on the lowest
priced day. Round trips shift outbound and return together and keep the trip
length. The grid is one batched public date-calendar window per one-way or
round-trip query. Multi-city queries omit it. It does not change offers. An
unpriced cell carries empty_reason or an error; it is not "no flights".
search_explore is dest triage from an origin.
search_dates uses bounded per-day public-page GETs and has no fetch parameter. A long
round-trip window should pass deadline_seconds so finished days return early and the
rest are deadline, not empty. If it returns blocked, stop that request: a separate
browser's consent or prices are not MCP evidence. If any day failed because Google
paused the request, stop too: do not follow with search_flex or search_flights. A city
code (LON and the rest of the metro table) is refused on dates and flex: the error
names the airports and says to pick one, or use search_flights. fetch=detail needs the browser
extra plus Chromium in the MCP environment. Omit fetch for dates and flex.
max_stops is 0, 1, or 2; the
product cannot require 3+ stops.
A metro code (LON, NYC, PAR, TYO, MIL, and the rest of the owned table) named on a
search_flights or search_trip route expands to its member airports. The payload
warnings and the CLI name those airports and how many Google requests that is, and
suggest naming one or two instead, because a wide fan-out often gets paused. One call
sends at most 18 provider queries (LON has six members, NYC three). A plan
that would send more is rejected before anything is fetched. A route
whose origin and destination resolve to the same metro, including an
airport that belongs to the other side's metro, is rejected. lookup_airports
with the code lists its members. A metro code is never inferred from an airport
or a city. search_explore accepts the same table as an origin: one catalog per
member airport, sequential, stopped when a search is rate_limited. Destinations
are merged; the cheapest fare is kept and origin_airport is the airport it came
from. top above 30 is clamped to 30 and named in warnings. A month window still
shops one date; an empty shop that day is not_loaded for that shopped_date,
not no_results and not provider_empty for the month.
search_hidden_city is Skiplagged, not Google. After a named-route
search_flights on a hub or leisure trunk, the caller may run it once
sequentially. Do not mix evidence. Skip when bags were named.
Skiplagged cards are USD; omit currency or pass USD. Do not copy a
Google/origin quote keep (GBP, JPY, …). A keep that matches no owned card is
currency_mismatch (owned quote stamped), not no_results. No FX. Never run it for explore, dates,
flex, multi-city or an unproven destination. Hidden-city tickets can violate airline contracts:
lead with hidden_city true rows and confirm on booking_url; Viajante does not book.

## Split tickets

search_split_tickets is opt-in and costs extra searches (capped, sequential, stopped at the
first recorded cooldown). It builds separately ticketed itineraries only from real one-way
quotes it fetched: a one-way via a connection airport (`via`, up to 5 IATA codes, or layover
airports seen in the packaged results) or a round trip as two one-ways. Every itinerary says
split_ticket true, self_transfer true and connection_protected false. Tell the traveller: if
the first ticket is late, the second ticket does not protect the connection; bags may need to be
collected and checked in again; each ticket is confirmed on its own link.
Totals are summed only when every ticket is in one currency, else total is null and the
parts stay separate. vs_packaged compares only within a currency and carries savings (split
cheaper) or extra_cost (split dearer), both non-negative. Itineraries rank within one
currency; other currencies are capped at a few rows. Connection time is measured in UTC with
each airport's timezone; a missing timezone or a clock time that is ambiguous or does not
exist (a DST change) leaves timing unproven (timing_proven false, timing_note): say so.
Arriving at one airport and leaving from another is rejected as airport_mismatch.
Envelope: any itinerary is ok (partial if a fetch failed). With none, a failed fetch or
cooldown wins (rate_limited, blocked, timeout, failed; not_loaded; honour retry_after);
rows that were all rejected are no_results with filtered_out; only provider-empty legs are
provider_empty (every leg empty, whatever the packaged fare was). coverage is heuristic:
it never proves other hubs or dates have no fare.
observed_at is the search time, null when every fetch was a recorded cooldown.
Hubs: max_hubs defaults to 3 (at most 5); 2 queries per hub, 3 with allow_overnight, and mixed
one-ways use 2. A mixed one-way pair takes the cheapest outbound and the cheapest return that
departs after the outbound lands; otherwise timing_proven is false. A pair without an owned
arrival date is timing_proven false and is used only when no proven pair exists in its currency.
Ticket queries carry occupancy, cabin, bags and carrier filters; clock, layover, via and overnight
filters do not apply per ticket. min_connection_hours (default 3) is a planning default, not
evidence.

## Reuse a returned selection

- For one flight, copy offer.evidence.evidence_id. Pass {"evidence_id": "<id>"} as
  recheck_offer.offer or as each entry of validate_itinerary.legs. Recheck shops
  once. Validation stays local. A combined itinerary exposes the same ID on each part.
  Do not attach query, price or status to a reference. Full validation rows still need
  status "ok", query and offer. A stale ID sends no request.
- For a pool of flights, use result_id from search_flights with incremental=true.
  combine_flights needs query_index for a batch. since_result means the same search.
- For a hotel selection_id, use get_hotel_details. Ask for room_rates=true only when
  needed. Use search_hotel_rooms for direct name and city or Skiplagged provider_id
  as hotel_id. Do not fetch the same rates twice.
- A watch name identifies saved parameters. Use get_travel_memory for retained
  offers and price_history for recorded changes. watch_price with no arguments
  lists watches locally. Only a named run asks a provider.

## Local tools

compare_awards is local points math from a named offer; it does not invent seats.
lookup_transfers is a local partner table, not live award inventory.
plan_stay_blocks and split_stay_costs are local arithmetic over a per-night roster
the caller supplies; they never search, never convert money, never pick a stay.
validate_itinerary is local and offline. It returns pass, fail, or unknown from
owned v2 offer evidence; unknown evidence never becomes pass. It never fills
missing segment, baggage, or fare facts. Pass legs in travel order.
arrival_deadline and chronological read that order: arrival_deadline compares
the final arrival with a named instant (an explicit offset is UTC, a naive time
is local at the arrival airport) and chronological checks owned segment instants.
min_stay_days and max_stay_days use owned dates between journeys; fewer than two
journeys is unknown. Missing, ambiguous, and nonexistent civil times stay unknown.

## Re-checking an offer

recheck_offer is a search: it runs one fresh Google Flights query (never the 5-minute replay
cache), under the one-search lock and the machine-wide cooldown, and matches an earlier offer by
flight numbers and scheduled departure times. Re-check finalists before presenting them as
current. Outcomes: same_price, price_changed, not_found, multiple_matches, incomplete_identity,
check_failed, and substituted only with allow_substitute. multiple_matches picks no offer and
gives no price verdict. incomplete_identity sent nothing: the offer lacks flight numbers,
airports or clocks (`missing` names them); allow_loose_match opts in to carrier plus times and
labels the result loose_match. check_failed (check_completed false: blocked, rate limited,
incomplete offers, any provider error) means the check did not run to an answer, not that the
offer is gone; do not retry a rate limit. A closest_candidate on a not_found is a different
itinerary, for information only. Pass the offer's own currency; a different one is refused.
The envelope reads: a found itinerary is ok; not_found is no_results only for provider_empty or
filtered_out (an answered not_among_offers stays ok); check_failed carries the failure status and
not_loaded; incomplete_identity is failed and blocked. Caller-typed values are not recorded as
owned evidence. It is not a booking guarantee; the price is confirmed only on the provider's own
page.

recheck_offer's query defaults to the offer's evidence query and is replayed. Its price_cap is not
sent: a break is listed in filter_violations, which also checks max_stops, airlines and
exclude_airlines. filters_replayed lists what rode the request. A hand-built offer also needs query
adults, cabin, max_stops and currency.

## Hotel finalist details

get_hotel_details reads a hotel offer this process returned. selection_id is
attached only to those hotel offers. The read does not enter the evidence ledger
and does not evict a stored search. room_rates must be a boolean. False returns
the stored quote (status ok, completeness complete) and does not search. True
fetches a separate Skiplagged USD room quote. The envelope on that quote is
stamp_search of the room quote: ok when rates came back, no_results with
provider_empty when the provider returned none, or rate_limited, blocked,
timeout, or failed with the same retry_after fields as the error. A city that
matches more than one place sends nothing: status ok, completeness partial,
error_code ambiguous_city. Occupancy, dates, or coordinates that do not match
are no_results, empty_reason filtered_out, and error_code occupancy_mismatch,
dates_mismatch, or property_mismatch; room_quotes stays empty. When both
occupancy and dates differ, error_code is occupancy_mismatch and both flags
stay. An echo of nothing is echo unknown and is not a confident match.
When room_rates is true and the provider does not echo adults, rooms, and dates,
a returned quote is partial (never ok and complete together). An inconclusive
read never shows ok/complete.

## Price history and watches

price_history reads this machine's own recorded observations and reports, for one exact query in
one currency, first_seen, last_seen, lowest, highest and the change since the previous
observation. One observation means no trend. It never predicts and never compares or converts
currencies: each currency is its own series. Recording is opt-in: the server environment needs
VIAJANTE_PRICE_HISTORY=1 (unset it to stop; `viajante history --clear` deletes the log). Only a
real search that returned a priced offer is recorded; a cached replay, an empty result and a
rate-limited or blocked search record nothing. recheck_offer goes through the same search, so with
history on it also records one observation: a real observed price, nothing more.

If the log exists but cannot be read, price_history returns read_error and series null (unknown,
not empty), with status failed, completeness blocked and error_code history_unreadable. Do not
report that as "no history".

watch_price re-runs a saved search_flights or search_hotels argument set on demand and reports the
change since the last observation of the same query and currency. A flight run also carries
that search's `price_insight` (see Google price level). The stored observation log does not.
It saves the watch and records its observation (even when the global opt-in is off), so it is
not read-only. Each run bypasses the replay cache for a fresh search, under the one-search
lock and provider cooldown. Its envelope is the inner search's, with completeness partial
when history could not be read (change is then null). It
sends no notification and schedules nothing: do not call it in a loop, because Google rate-limits.
Saving under an existing name replaces that watch, and kind is flight or hotel as in price_history.
If the saved watches file cannot be read, the list is watches null with status failed, completeness
blocked and error_code watches_unreadable (never an empty list), and saving or removing refuses.

price_history min_drop_percent (0-100) selects actual decreases. drop_basis previous compares
the newest observation to its predecessor. prior_low compares to the lowest earlier observation.
The comparison uses the full retained series before limit. Zero requires a strict drop.

watch_price remember_hours (1-168) opts this run into a single historical snapshot per watch
after a complete fresh search and successful recording. Check remembered. get_travel_memory()
lists unexpired snapshots and get_travel_memory(name) reads one locally. Check observed_at
and expires_at even after a failed refresh. These quotes never prove current availability.
Expiry hides quotes immediately. A later watch-file write prunes them. Removing or replacing
the watch deletes its snapshot. Clearing price history affects the separate log only.

## Deals from home

manage_profile saves home_airports, currency and default filters on this machine. Only
search_deals reads it; an argument named on the call wins. search_deals takes candidates
from Explore and from rss feeds the user names. A feed only suggests a route and a date:
its text is untrusted and its prices are ignored. Each candidate is then shopped once with
a fresh one-adult economy search. verify=false keeps Explore's own fares (verified false).
new_deals passed every named filter; an unknown value never passes one. price_per_km is the
fare over the great-circle km of every leg. below_typical_low_* compares with the low end of
Google's own typical_range. drop_from_prior_low_pct needs an earlier observation in the local
price log. A null means no owned basis, not "normal price". Never call a fare an error fare.
since_last moves deals reported within seen_days (default 7) to skipped_seen, unless the fare
fell at least 10% below the reported one, and records the new ones. dry_run records nothing.
coverage lists failed sources, filtered_out counts and unsearched routes (not_loaded).
Do not call it in a loop. A schedule belongs to the user's own cron, launchd or routine.

## Hotels and stays

Every MCP call is synchronous: never say you are still searching or will
report back; call the tool now or name the next step. Hotel location is one
named place; ask rather than substitute a nearby town. Hotel total_price is a
total-stay quote, not per person. Only claim the requested party total when
priced_adults agrees; unknown is unverified. General property descriptions do
not prove a private room. Check finalists' room rates and actual sleeping layout.
sort="distance" requires near and puts unknown distances last.
near names a reference point; max_distance_km requires it and excludes unknown
coordinates before ranking. Distances are straight lines, not walking routes.
Read resolved_place and report an unexpected place. Do not infer a city center.
link_context and applied.url_context distinguish stay, property, location and
none. A stay link preserves dates/adults/rooms/child ages, not guaranteed price or availability.
Never present an internal /travel/clk/hi tracker as a usable property link.
For changing groups use the latest confirmed nightly roster, group identical
people with plan_stay_blocks, and report unallocated_nights from split_stay_costs.
Do not extend a departing person's last night. Quote replacements before
recommending cancellation. A dorm room may lose exclusivity if beds are removed.
Use the exact cancellation deadline and property-local time from the reservation;
do not assume altered bookings retain prices, rooms or policy. Separate arithmetic
estimates from fresh quotes. Flight timing needs a verified transfer and airport
arrival margin; a latest check-out time alone does not prove a flight is reachable.
Keep warnings in the final response. Browser access denial is not a broken URL
or provider throttling: name the actual limitation and use available permitted
read-only evidence; never ask for permission the user already granted.

Hotel search fields. The hotel request carries adults, rooms and child_ages (the age of each
child, 0-17; Google and Booking only, Skiplagged rejects children), so never state a room
split. Child occupancy never guarantees a cot or an extra bed. priced_adults is the adults
Google priced; it says nothing about the children. resolved_place and place_bounds say where Google
searched; neighbors outside place_bounds are not the named place. place_types and class_label say
what a property is (a hotel search also returns hostels). photos (Google only, at most one) is
an image Google shows for the property, sometimes its surroundings; it never shows or proves the
priced room. entire_home=true asks for a house or
villa; those offers carry sleeps, bedrooms and beds, and hotels do not. lodging_evidence_conflict
marks explicit room labels that contradict an entire-unit label; lodging_kind and
property_type_evidence then stay unknown. stays batches up to 8 location/check_in/check_out
objects; adults, rooms and child_ages default to the top-level values, and each stay is one query.
property_matrix lists each property's total per stay, sorted by name and never by price; a null
cell means that property was not among that stay's returned offers, which is not proof it is
unavailable. Skiplagged room rates
(search_hotel_rooms) carry occupancy_limit, refundable, free_cancellation and taxes_and_fees as
listed; a hotel name must match exactly, and no match is no_results, never a guess. search_trip's
stay dates default to the flights' window. Google hotel filters: amenities, star_classes and
min/max_nightly_price (whole currency units, Google's nightly basis) go to Google and the page
must echo them or the read fails as markup_drift; a card silent on amenities or class is not
per-card proof. min_rating sends Google's coarse guest-rating threshold (3.5/4.0/4.5) when it
reaches one and keeps the exact check locally. property_types subtypes (hotel catalog, or the
rental catalog with entire_home) check locally on observed place_types, so an unknown type
never passes and other in the list means tags naming no catalog subtype. Booking and
Skiplagged stamp these Google filters not_applied instead of dropping them. applied chips name
what ran (property_types_local, guest_rating, min_rating_local, url_omits); a url_omits chip
means the search URL does not reproduce that local check.

## Currency, bags and locale

Currency is currency or inferred from a named origin's owned country.
If unknown, ask. Hotels require currency (no origin airport). Viajante
does not convert. The calling agent may convert for the user. If country,
destination, or currency is not proven (a city with several airports,
Europe, unnamed origin, two possible currencies), do not pick: ask or
error. Unknown cannot prove include. Do not invent IATA, gl, or ISO 4217
from vibe. Optional country is Google gl (origin market); omit when unset;
do not pass a destination ISO. Unnamed baggage_buffer is 0. The
public-page transport sends a positive carry_on (a party total, not per
passenger; CLI `--carry-on` means 1 and `--carry-on N` means N) and airline,
exclude-airline and alliance filters, and every page
must echo each one or the read fails. The page applied an airline
exclusion in a live check, but not for every card, so viajante also drops excluded or
carrier-unknown cards itself. Owned carrier codes match exactly (returned codeshares count); name
aliases are a fallback only when codes are absent. It refuses named checked
bags, carry_on 0, exclude_alliance,
and multi-city (use fetch=detail) before network work. search_explore needs the
browser extra and accepts only one adult in economy. Detail
refuses every bag and carrier filter because it reads no page echo. Offer bag
allowances stay unknown. Do not remove a requested filter without an
explicitly separate scenario. One-way public searches also send depart_before, depart_after,
depart_window, arrive_before, arrive_after, max_duration, max_layover, price_cap,
less_emissions and hide_separate_tickets to the page. Each sent option must be echoed; a
missing or tighter echo fails the read as markup_drift, except that the time, emissions and
separate-ticket echoes are checked for presence only. The exact local filter still runs
on each row. min_layover, via and overnight stay local. exclude_basic_economy is refused (the
page echoes no basic-economy filter); less_emissions and hide_separate_tickets are refused on
detail, round-trip and multi-city.
Do not invent a bag fee. Fetch locale is English. User prompts may be any language.
Compute ISO dates from today; do not send a past start.
"""
)
