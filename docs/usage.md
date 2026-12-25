# Usage guide

[Back to the README](../README.md)

This guide assumes Viajante is installed. See the
[quick start](../README.md#quick-start) for installation and
[browser support](../README.md#optional-browser-support) for Booking.com.
Examples use April 2027; replace them if they are not in the future.

Release history is in the [changelog](../CHANGELOG.md).

- [Flights](#flights)
- [Dates and flexible travel](#dates-and-flexible-travel)
- [Explore destinations](#explore-destinations)
- [Deals from home](#deals-from-home)
- [Hotels](#hotels)
- [Flights and hotels together](#flights-and-hotels-together)
- [Saving results and handling errors](#saving-results-and-handling-errors)
- [Python library](#python-library)
- [MCP tool calls](#mcp-tool-calls)

## Flights

Use airport codes and ISO dates: `ORIGIN-DEST:YYYY-MM-DD`.

```bash
viajante flights JFK-LHR:2027-04-12 --fetch sweep
```

To search a round trip as one itinerary, add a return date and `--trip rt`:

```bash
viajante flights JFK-LHR:2027-04-12:2027-04-19 --trip rt --fetch sweep
```

Without `--trip rt`, a route with outbound and return dates produces two
separate one-way searches. The public-page flight transport currently refuses
`--trip multi` before making a request; it does not approximate a multi-city
route with separate searches.

### Filters and ranking

The default search is for one adult in economy, with at most one stop. Flights
are ranked by fare plus any baggage buffer you specify, with up to eight
offers shown. The buffer defaults to zero.

```bash
viajante flights JFK-LHR:2027-04-12 --fetch sweep \
  --max-stops 0 --adults 2 --top 5 --sort fare
```

Common options are listed below. Run `viajante flights --help` for the full
list and accepted values.

| Option | Meaning |
| --- | --- |
| `--currency GBP` | Request prices in a specific currency. No currency conversion is performed. |
| `--cabin business` | Select a cabin: `economy`, `premium-economy`, `business`, or `first`. |
| `--max-stops 0` | Set the maximum number of stops to `0`, `1`, or `2`. |
| `--airlines BA,AA` / `--exclude-airlines BA,AA` | Include or exclude airline codes. Public page only (`--fetch auto` or `sweep`); see the limits below. |
| `--alliance oneworld` | Include `oneworld`, `skyteam`, or `star`. Public page only (`--fetch auto` or `sweep`). `--exclude-alliance` is refused: no page evidence can prove it. |
| `--carry-on` / `--carry-on N` | Cabin bags for the whole party (bare `--carry-on` means 1). Public page only (`--fetch auto` or `sweep`). Checked `--bags` is refused. |
| `--bags N` | Checked bags. Refused: no transport can verify them. |
| `--depart-window 06:00-12:00` | Keep flights departing within a local time window. |
| `--depart-after 08:00` / `--arrive-before 20:00` | Filter on reported local departure or arrival times. |
| `--depart-before 18:30` / `--arrive-after 08:00` | Keep departures at or before, and arrivals at or after, a named time. One-way public search sends the whole hour bucket to the page and checks the exact clock locally. |
| `--less-emissions` / `--hide-separate-tickets` | Ask the page for less-emissions flights, or hide separate and self-transfer tickets. One-way public search only (`--fetch auto` or `sweep`). Each must be echoed. |
| `--exclude-basic-economy` | Refused. The public page echoes no basic-economy filter, so viajante cannot prove it applied. |
| `--via IST` / `--exclude-via DXB` | Filter on reported connecting airports. |
| `--no-overnight any` / `--require-overnight IST` | Filter overnight connections at all airports or named airport codes. |
| `--min-layover 1` / `--max-layover 8` | Filter reported layover durations for one-stop offers, in hours. |
| `--max-duration 16` | Limit the reported itinerary duration, in hours. One-way public search also sends the limit to the page, which must echo it. |
| `--price-cap 500` | Remove returned fares above this amount in the quote currency. One-way public search also sends the cap to the page, which must echo it. |
| `--nearby` | Include known airports in the same city as the named origin or destination. |
| `--nearby-days N` | Cheapest fare ±N days around each requested date (default 0, off). Round trips shift both dates and keep the trip length. |
| `--include-airports LHR,LGW` / `--exclude-airports STN` | Restrict destinations or exclude origins and destinations; exclusions take priority. |
| `--sort duration` | Order by `ranked`, `fare`/`price`, `duration`, `departure`, or `arrival`. |
| `--baggage-buffer 30` | Add a ranking allowance for recognized low-cost carriers, in the quote currency. |

The default `auto` and explicit `sweep` modes use Google's public results page.
A carry-on, airline include, airline exclusion, or alliance include rides the
page request, and every page read must echo it (the `Bags` or `Airlines`
filter chip, and for alliances the airline catalog) or the read fails as
`markup_drift`. The page applied an airline exclusion in a live check, but it does not
prove that for every card, so Viajante also drops cards that show an excluded airline
or no carrier at all.
Owned airline codes, including returned codeshare marketing codes, match
exactly. When codes are absent, standalone code tokens and known name aliases
are the fallback; fragments of another airline's name never establish a match.
Excluded airlines' codeshare rows disappear from the page, and operating-carrier
evidence on a card is limited, so an exclusion is not proof about who operates
each segment. Checked bags, a zero carry-on, alliance exclusion, and
`--exclude-basic-economy` are refused before any request because no page evidence can
prove them. Browser detail reads no filter echo and refuses all bag and carrier filters.
A carry-on filter does not prove an offer's bag allowance; verify it on Google Flights.
`dates` and `flex` stay on the public-page transport. A baggage buffer is only
a local ranking allowance and never proves a bag is included.

For a one-way search, `auto` and `sweep` also send the departure and arrival clock
bounds, `--max-duration`, `--max-layover`, `--price-cap`, `--less-emissions`, and
`--hide-separate-tickets` to the page. Each bound is rounded outward: a clock bound to
its whole hour, a duration or layover up to the minute. The page therefore keeps every
row the exact local filter keeps, and the local filter still runs on every row before
`--top`. Each option must come back as a selected chip at least as loose as asked; a
missing or tighter echo is `markup_drift`. For the clock bounds viajante checks that the
time filter is selected, not its range. Round trips, multi-city, and `--fetch detail`
keep the clock, duration, and layover bounds local. `--less-emissions` and
`--hide-separate-tickets` are refused there, because nothing local can check them.
`--min-layover`, `--via`, overnight, and airport filters are always local.

For `--trip rt`, the page's displayed outbound amounts are selection references,
not standalone fares. Viajante checks at most eight outbound candidates on
selected return pages; only the provider's returned package total is reported.
The report is scope-bound because additional outbound choices were not checked.
Date calendars skip a return page when its listed fare is already above what the
day's row keeps.

Named `--max-stops 0` with a named positive `--min-layover` (or a `--via` that needs a layover) keeps both
constraints and prints one note that they cannot both be met; neither is dropped and no one-stop is invented.
Overnight constraints combine: `--require-overnight` and `--via` both apply, and a contradiction keeps both
overnight constraints. `--alliance` has no member list; the page's own alliance row is the only evidence.
A non-zero `--baggage-buffer` marks offers `needs_bag_verify` while bag counts are unknown.

`--nearby-days` (MCP `nearby_days`) adds `nearby_dates` on each one-way or round-trip
query: the cheapest owned fare for each day from N days before the requested date
through N days after, `delta` against the requested date's fare, and `cheapest: true`
on the lowest priced day. A round trip moves the outbound and return dates by the
same number of days, so the trip stays the same length. The prices come from the
same public date calendar as `dates` and `flex`. Within one public search, overlapping
grids share fully parsed, priced days for identical queries. Each grid batches only
the missing days. The requested day's price uses the eligible fares before `--top`.
Multi-city queries omit the grid. A day with no price is not "no flights"; read
`empty_reason` or `error`. The grid does not change `offers`. `0` turns it off.

Exclusions: a named origin or destination in an exclude list returns nothing, unless `--nearby` already owned a
non-excluded airport in the same city. An unnamed side stays unset. Do not rewrite a route to a substitute airport.

### Metro city codes

Name a metro code instead of an airport to search every airport in that city
group:

```bash
viajante flights NYC-LON:2027-04-12 --currency USD
```

`NYC` searches `JFK`, `EWR` and `LGA`; `LON` searches `LHR`, `LGW`, `STN`,
`LTN`, `LCY` and `SEN`. Run `viajante airports NYC` to list a metro's
airports. Each expanded query carries `nearby_label` `metro NYC`, and
`--exclude-airports` still removes members. Only a code you name expands: `JFK`
searches `JFK` alone. Metro codes work on one-way and `--trip rt` routes in
`flights` and `trip`, and as a `explore` origin, not on open-jaw or multi-city
routes, and not in `dates` or `flex`. Combining `--nearby` with a metro code
is an error, because expanding only the other side would drop part of the
request. Name metros or airports on both sides instead (`NYC-LON`).
A route whose two ends are the same metro is rejected: `LON-LON`, `JFK-NYC`,
and `LHR-LGW` do not expand. The error names the origin, the destination, and
the metro.

Time, layover, duration, and price-cap filters operate on returned flight
details. Unknown details can remain in results for some filters, so inspect
the returned fields when a constraint is essential. These filters do not turn
a date-calendar cell or Explore catalog entry into a detailed flight offer.

An airport exclusion needs owned locations for every connection; unknown
connections are excluded from that filtered shortlist. Packaged round-trip and
multi-city offers apply local filters to all returned journeys before selecting
`--top`. Missing packaged journeys cannot prove named local filters or complete
itinerary validation.

With the default `ranked` sort, a connection more than three times as long as the
fastest nonstop (or the fastest offer when none is nonstop) is left out of `offers`.
A recommendation's comparison always leaves those connections out, whatever the sort,
and `recommendation.slow_connections_hidden` counts them when a recommendation is
built. Other sorts keep every connection in `offers`.

`--carry-on` asks Google Flights to price one cabin bag for the whole party;
`--carry-on N` asks for N. `--bags N` is refused before any request: pass
`--carry-on` for cabin bags, then confirm bag rules on the airline or Google
Flights page. A baggage
buffer is your own ranking allowance, not a provider fee. The list of low-cost
carriers is partial, so absence from the list does not mean bags are included.
Check baggage terms before booking.

### Recommendation and shortlist

A successful flights query (CLI, `search_flights`, and the flights half of
`search_trip`) may carry a `recommendation` block, and carries none when the
provider returned nothing. It adds to `offers`; it never replaces them, and
`--sort` keeps its meaning.

```json
{
  "relaxed_requirements": [],
  "price_comparison": "compared",
  "scoring": {"weights": {"price": 0.5, "duration": 0.35, "stops": 0.15}},
  "shortlist": [
    {"labels": ["recommended", "fastest"], "score": 66.0,
     "requirements": {"max_stops": "met"},
     "highlights": ["Nonstop", "Duration 7 hr 0 min", "Fare $620"],
     "tradeoffs": ["Checked bag fee unknown", "Fare rules (refund, change) not shown"],
     "offer": {"airline": "Delta", "price": 620.0}}
  ]
}
```

(abridged; each `offer` is the full offer object, with `evidence`.)

**Requirements.** `--max-stops`, `--depart-window`, `--depart-after`,
`--depart-before`, `--arrive-before`, `--arrive-after`, `--max-duration`, `--bags`, and
`--carry-on` are hard. The pick meets all that you named. If no offer does, the fewest
are relaxed, and `relaxed_requirements` names exactly which. Ties relax the earlier name
first in this order: `arrive_before`, `arrive_after`, `depart_after`, `depart_before`,
`depart_window`, `max_duration`, `carry_on`, `bags`, `max_stops`. Each shortlist entry
shows `met`, `unmet`, or `unknown` per requirement. Unknown clocks, stop counts,
bag counts, and durations cannot prove a requirement; they stay `unknown` and are
called out in `tradeoffs`. Any unproven requirement is named when relaxed. Other filters
(`--price-cap`, airlines, `--via`, overnight, layover bounds) are never relaxed,
and round-trip and multi-city packages are not relaxed at all. A relaxed pick
may fail a filter that emptied `offers`, so read `relaxed_requirements` before
presenting it as a match. Over MCP, a query with `empty_reason` `filtered_out`
(envelope status `no_results` when every query is `filtered_out`) that still has
a `recommendation` means the pick is a relaxed one, not an exact match.

**Shortlist.** Up to three entries with different stop counts or departure
slots (`night` 00:00-05:59, `morning` 06:00-11:59, `afternoon` 12:00-17:59,
`evening` 18:00-23:59). `top_score` is the best score; `lowest_price` and
`shortest` are the lowest ranking cost (fare plus any named baggage buffer) and
the shortest known duration. When the lowest-price or shortest offer shares its stop
count and slot with another pick, the entry is the best by that measure among
different ones, labelled `lowest_price_distinct` / `shortest_distinct`, and a note
says what was not listed. A free third slot is an `alternative`. Each entry carries the offer's
`evidence_id` and `google_flights_url`; the full `offer` is embedded only when the
query's `offers` list does not include it (for example a relaxed pick). Offers with the
same carrier, clocks, and stop count are one flight; the cheaper fare is kept.
Connections longer than three times the fastest nonstop (or the shortest known
offer when no nonstop exists) are left out of the comparison and the `ranked`
shortlist. `--sort price` retains those connections in the fare-ordered offers.

**Score.** `100 * (1 - weighted penalty)`, higher is better. The price and
duration penalties are how much worse an offer is than the best in the compared
pool, as a fraction capped at 1 (a 5-minute gap or a few percent barely
register). The stops penalty is stops divided by 2. An unknown duration or stop
count takes the worst penalty, 1. The weights are price 0.5, duration 0.35,
stops 0.15. Ties break by ranking cost, duration, departure, carrier.

**Currency.** Offers whose currencies differ, or whose currency is unproven, are
not compared on price: `price_comparison` says `skipped_mixed_currency` or
`skipped_unknown_currency`, the price weight is 0, and there is no `lowest_price`.
The other weights are rescaled (duration 0.7, stops 0.3), as `weights`
shows (emitted only in that case). Viajante does not convert.

The labels name a pick's role in the shortlist. They describe the offer, not a decision: read the
fields in `highlights` and `tradeoffs`, and make the choice yourself.

**Wording.** `highlights` and `tradeoffs` restate returned fields only: fare
text, duration, stops, layover city and length, clocks, carrier, bag counts. A
missing fact reads as unknown ("Checked bag fee unknown", "Carry-on not shown").
Fare rules are never in the provider rows, so each entry says "Fare rules
(refund, change) not shown"; refundable or flexible fares cannot be required.
There are no savings claims and no reference prices.

### Google price level

A flights query may include `price_insight` from the same public results page.
`level` is Google's word (`low`, `typical`, or `high`) for the current lowest
price against the typical range on that page. Quote that label. Viajante does
not say whether the price will drop. The text report adds one line when the
page confirms it:

```
Google price level: typical · typical 170 USD–465 USD · lowest 293 USD
```

`--price-history` (MCP `search_flights` `include_price_history`, default off)
adds `history` from that page and a min/max/last line. No extra request. A
missing insight is null. When the heading and the page data disagree,
`price_insight` is null and `price_insight_error` is `markup_drift`; the offers
still come back. History dates are the UTC date of each timestamp on the page.

### Distance, price per km and the typical low

A flight query carries `distance_km`, the great-circle distance of its legs; a
round trip counts both. Each offer then carries `price_per_km`: the quoted
total for the party over that distance, in the quote currency. When the page
states a typical range and the fare is below its low end, the offer also has
`below_typical_low_amount` and `below_typical_low_pct`. A field is absent when
an airport has no coordinates or the page has no range. Explore destinations
and flex offers carry the same distance fields.

### Choosing a fetch mode

| Mode | Behavior |
| --- | --- |
| `--fetch sweep` | Fetch the public Google Flights results page over Chrome-TLS HTTP/2; no browser or unsigned shopping RPC is used. |
| `--fetch browser` | Launch headless Chromium first (persistent `pw_state_google.json`), read the board's `ds:1` JSON payload, DOM cards only as fallback/click targets. Round trips click a bounded set of outbound rows (at most eight), then read return options; the return board's package total is the price, never the outbound-only amount. Requires the browser extra and Chromium. |
| `--fetch detail` | Use Playwright and Chromium, parsing DOM cards. Requires the browser extra and a Chromium installation. |
| `--fetch auto` | Use the public-page sweep for every flight search, regardless of query count or browser availability. |

A public sweep never falls back to detail results after an empty result, parse
failure, or provider block. One narrow exception: when Google serves its
intermediate sync page (`/sgsync`) or a blank-airports form, the sweep opens
the same URL once in headless Chromium (browser extra) so the verification
script can run, persists that browser state (`pw_state_google.json`, mode
0600), and retries the sweep once; fares still come from the sweep. This
never happens on HTTP 429/rate-limit, and if the browser extra or Chromium
is unavailable the final error names that. A missing or malformed `ds:1` bootstrap payload is a parse
failure; only a recognized provider-empty shape means no results. Round-trip
searches check at most eight outbound candidates through selected return pages.
The public page bootstraps no multi-city results, so `auto` and `sweep` refuse
`--trip multi` before any request. Use an explicit `--fetch detail` or `--fetch browser` for
multi-city; it drives the browser through each leg. It was checked live once, on 2026-10-08, with a two-leg route (MAD-LHR, LHR-AMS); Google's board markup can drift, so a `markup_drift` or timeout result is possible. Detail and browser refuse bag and carrier filters.

Flights (including detail), dates, flex, and explore accept `--proxy URL` (`proxy` in MCP).
`VIAJANTE_SWEEP_MODE=standard` allows at most 8 concurrent GETs; `conservative`
allows 2. Any other value fails before provider access. This is a local
concurrency setting, not a provider quota guarantee.

On an EU/EEA IP, Google's consent interstitial can serve no results at all.
Viajante declines it and reuses the reject SOCS cookie for 30 days. To skip
the interstitial on the very first run, supply your own SOCS value:
`VIAJANTE_SOCS_COOKIE=<value>`. It is sent as-is and never stored; its consent
semantics are whatever state the value encodes, so only seed a value you
obtained yourself. A malformed value fails before provider access.

Stronger opt-in: `VIAJANTE_GOOGLE_COOKIES_FILE=<path>` points at a JSON file
of Google cookies exported from a browser profile you consented in by hand.
Sweep loads every `.google.com` cookie before the first request and writes
refreshed values back atomically (0600) after each exchange, so Google sees
a returning browser — including identifier cookies such as
`__Secure-ENID` — instead of a stranger that draws sync pages and 429s.
Unset, nothing changes: only the reject SOCS is ever stored. Accepted
formats: a Playwright `storage_state` object (`{"cookies": [...]}`) or a
bare list of `{name, value, domain, path, expires}` objects. A set-but-bad
file fails before provider access; cookie values are never logged. The
file is session material: keep it 0600 and out of backups.

Export recipe: launch Chrome with a dedicated profile and a debugging
port, open a Google Flights search, give the consents by hand, then dump
the storage state over CDP:

```bash
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  --remote-debugging-port=9222 --user-data-dir=/tmp/chrome-viajante \
  "https://www.google.com/travel/flights"
python3 - <<'PY'
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    browser = p.chromium.connect_over_cdp("http://localhost:9222")
    browser.contexts[0].storage_state(path="google-cookies.json")
PY
chmod 600 google-cookies.json
VIAJANTE_GOOGLE_COOKIES_FILE=$PWD/google-cookies.json viajante flights ...
```

Browser fetch (`--fetch browser`, `detail`, and the sweep warm-up) runs in a
persistent Chromium profile: `--browser-profile-dir DIR`, else
`VIAJANTE_BROWSER_PROFILE_DIR`, else `browser-profile/` in the state dir
(0700). A profile you consented in by hand is recognized by Google;
an ephemeral profile draws sync pages and 429s. Seed it once headed, then
reuse it headless:

```bash
VIAJANTE_BROWSER_HEADED=1 viajante flights TLL-HEL:2027-02-12 --fetch browser --currency EUR
# give Google's consents by hand in the window, let results load, close it
viajante flights TLL-HEL:2027-02-12:2027-02-14 --trip rt --fetch browser --currency EUR
```

On a headless server, seed under Xvfb/VNC over an SSH tunnel the same way.
An existing Chrome profile directory can be pointed at directly
(`--browser-profile-dir /tmp/chrome-viajante`), but that Chrome must be
closed first: a profile in use fails loudly instead of corrupting it.
A fresh profile is seeded once from the legacy `pw_state_google.json`
storage state when present; afterwards the profile owns the cookies.
Booking keeps its own storage-state file and is unaffected. For MCP, set
the env vars on the server process; no per-call profile path is needed.

Automation fingerprint: browser launches drop `--enable-automation`, pass
`--disable-blink-features=AutomationControlled` (hides
`navigator.webdriver` at the source), and strip the `HeadlessChrome` UA
token. The bundled headless shell lacks `window.chrome`, so a guarded init
script defines the same shape (`loadTimes`, `csi`, `app`) before page
scripts run. A second guarded init script fills `navigator.plugins`,
`navigator.mimeTypes` and `pdfViewerEnabled` when plugins are empty, with
the five PDF plugins and two MIME types Chrome reports on macOS. Real
Chrome skips both shims. Installed Google Chrome is still preferred when
available — it carries the genuine objects and brands:

```bash
VIAJANTE_BROWSER_CHANNEL=chrome viajante flights ... --fetch browser
# or VIAJANTE_BROWSER_EXECUTABLE=/path/to/chrome
```

Timezone defaults to Europe/Tallinn (`VIAJANTE_BROWSER_TIMEZONE` to
change); keep it consistent with the egress IP. No permissions are
granted, so notifications/geolocation stay at profile defaults. Outbound
clicks scroll, move the mouse and pause briefly. Honest limits: a VPS
without GPU still renders WebGL via SwiftShader, and behavioral
detection (click/fill patterns) is reduced, not eliminated. Check the
local fingerprint without contacting Google, and compare against a real
Chrome over CDP:

```bash
viajante browser-check
VIAJANTE_BROWSER_CHANNEL=chrome viajante browser-check
viajante browser-check --cdp-url http://localhost:9222
```

When Google answers with its intermediate sync (bot-check) page or a search
form with both airports blank, the sweep clears the session's cookies —
keeping SOCS — and retries once. Rate limits are never retried this way.

Parties with children or infants get a `child_party_thin_results` warning
when the board is empty or thin (under 10 raw cards): Google prices such
parties client-side and inlines fewer itineraries, sometimes none, so an
empty result does not prove there are no flights. An adults-only search
shows the schedule. Browser detail requests have built-in pacing and run sequentially: 4.5 s plus up to 1.5 s of jitter between
queries, and 3 attempts with 8 s exponential backoff and jitter, with a browser reset after each failed attempt.
No flag shortens that or parallelizes it. Progress goes to stderr. Detail uses the launched browser's own user agent (HeadlessChrome token
stripped); do not spoof a stale browser UA. Flight pages block images, media, and fonts; Booking.com blocks images and media.

### Split tickets (opt-in)

The named filters apply to split itineraries too, on evidence each itinerary owns.
A hub split (one way, through a hub) is one journey: `--depart-window`,
`--depart-after` and `--arrive-before` read its first departure and last arrival;
`--max-duration` reads each ticket; `--min-layover`, `--max-layover`, `--via`,
`--exclude-via`, `--no-overnight` and `--require-overnight` read the hub connection
(`--via` and `--exclude-via` name hubs, as `--split-via` does); `--exclude-airports`
checks origin, hub and destination; `--include-airports` checks the destination.
A mixed pair (a round trip sold as two tickets) has no connection, so each ticket is
its own journey for the clock and duration filters, and a connection filter drops
every mixed pair. An unknown clock cannot prove a named bound, as in the one-way
search. Dropped pairs are counted under `rejected.filter`. `--split-via` and
`--split-min-connection` remain the split connection controls. `--baggage-buffer`
is added to each pair's ranking, never to its total. `--top` also caps split
pairings in the requested currency.

`--split-tickets` adds separately ticketed alternatives built only from real
one-way quotes. It costs extra searches, so it is off by default and capped. Hub splits use two
searches per hub (three with `--split-overnight`); mixed one-ways use two searches in total.

```bash
# One-way: origin to hub on one ticket, hub to destination on another
viajante flights JFK-NRT:2027-04-07 --fetch sweep --split-tickets --split-via HKG,ICN
# Round trip: cheapest outbound one-way plus cheapest return one-way vs the package
viajante flights --trip rt JFK-NRT:2027-04-07:2027-04-21 --split-tickets
```

| Option | Meaning |
| --- | --- |
| `--split-via CODES` | Up to 5 connection airports to try (every one named is searched). Unnamed, hubs are the layover airports in the packaged results shown. An unknown code or more than 5 is an error naming `via`. |
| `--split-max-hubs N` | Hubs to try (default 3, or every `--split-via` airport; at most 5). Each hub is 2 searches, or 3 with `--split-overnight`. |
| `--split-min-connection HOURS` | Minimum gap between tickets at the hub (default 3). A planning default, not provider evidence. |
| `--split-overnight` | Also search the second ticket on the next day. |
| `--split-leg-stops N` | Maximum stops on each hub ticket (default 0). |

Each result is labelled `split_ticket: true` and `connection_protected: false`
(`self_transfer: true` for a hub) and lists both tickets with their own offer
and Google Flights link. A missed connection between separate tickets is not
rebooked by either airline, and bags may need to be collected and checked in
again. Confirm each ticket on its own link.

The total is summed only when every ticket has the same currency; otherwise it
is `null` and the tickets stay listed (nothing converts). Totals are rounded to
the currency's minor unit. `vs_packaged` compares with the cheapest returned
packaged offer quoted in the same currency, and carries a non-negative `savings`
(`direction: "cheaper"`) or `extra_cost` (`direction: "costlier"`). Results are
ordered within one currency at a time (the requested currency first, unknown
totals last), and `--top` applies to the requested currency (other groups are
capped, below).

A hub connection needs ticket 1 to land at the hub airport and ticket 2 to leave
from it (owned segment airports), plus an owned arrival and departure time at the
hub. The gap is measured in UTC, each time converted with the hub's catalogue
timezone, so date-line and after-midnight arrivals stay correct. A missing
timezone, or a local time that does not exist or happens twice around a DST
change, leaves the timing unproven: the pair is never given a number. Rejected
hub pairs are counted in `rejected` (`airport_mismatch`, `airport_unproven`,
`timing_unproven`, `connection_too_short`), not shown.

Mixed one-ways pair the cheapest outbound and return where the return departs
after the outbound lands, compared the same way in UTC (`return_before_arrival`
is rejected), one pair per currency. When the timing cannot be proven, a pair is
kept only if no proven pair exists in its currency; it says `timing_proven: false`
with a `timing_note` (the return may leave before the outbound lands; not
verified), and is counted in `rejected.timing_unproven` (dropped) and
`coverage.scope.timing_unproven_kept` (kept). Unknown timing never sorts above
proven timing. Rows in other currencies and rows with an unknown total are capped
at 3 per group (`other_currency_row_cap`); `omitted_other_currency` counts the
rest and the CLI says so.

A recorded Google cooldown stops the extra searches and the command exits
non-zero. `--save` adds the report under `split_tickets`. The MCP tool is
`search_split_tickets`; one-way routes use `via` / hubs, `trip="rt"` uses mixed
one-ways. Over MCP it carries the result envelope: `ok` with any itinerary (`partial`
if a fetch failed), the failure's status with `not_loaded` when none was found
and a fetch failed or a cooldown ran, `no_results` / `filtered_out` when every
pairing was rejected, and `provider_empty` only when every leg came back empty.

## Planning across searches (MCP)

### Search a finite set on a budget

For example, pass this to `search_flights` to sample two routes over three
days each. Use future dates.

```json
{"routes":["JFK-LHR:2027-03-01","JFK-CDG:2027-03-01"],"currency":"USD","query_budget":3,"adaptive_days":1,"incremental":true}
```

`query_budget` allocates 1–31 distinct public one-way route/date queries.
Each slot can involve a retry under normal provider rules. After metro,
nearby-airport and exclusion rules, `adaptive_days` expands each date by
0–15 days either side, skipping past dates. Overlaps count once. Up to 1,024
candidates are accepted. Omit both options to keep the ordinary search.
Round trips, multi-city, detail and `nearby_days` cannot use this budget.

When the budget is tight, the first wave covers distinct destinations,
then remaining airport pairs. The second wave orders pairs by the lowest
returned fare from each complete seed page. It tries a nearby date per
pair before a second date on any pair. An unpriced or partially parsed
seed supplies no price signal. Look at `coverage.scope.used` for allocated
slots and `coverage.scope.unsearched_queries` for every candidate outside
those slots. Read failures on the allocated rows as usual. A provider block
or deadline stops further waves. An incomplete sample cannot establish the
lowest price over the window.

### Receive only changes

On `search_flights` or `search_hotels`, pass `incremental: true` to get a
full result with a process-local `result_id` on a cacheable success. Store it
along with the body. Repeat the same arguments with `since_result` set to
that ID. The normal five-minute replay policy still applies. An empty
`patch` with `cached: true` means the same snapshot was reused. No provider
refresh occurred.

1. If `patch` is absent, use the whole response. A large change can be
   cheaper to send in full. An error supplies no new baseline.
2. Otherwise require `base_result_id` to match the local copy. Apply the
   JSON Patch operations in order to that copy, then set `cached` and
   `result_id` from the reply. Keep the reconstructed document for the next call.
3. An unknown ID, a different search or a server restart requires a new
   full baseline. Only the last 20 evidence slots in this process qualify.

### Combine one-way quotes locally

Call `search_flights` with `incremental: true` for each one-way leg or
a batch of them. For a batch containing JFK–LHR followed by LHR–MAD,
replace both placeholders with the returned ID and call `combine_flights`.

```json
{"legs":[{"result_id":"<id>","query_index":0},{"result_id":"<id>","query_index":1}],"min_connection_minutes":180,"max_connection_minutes":480,"top":5}
```

Pass 2–6 legs in travel order. `query_index` is zero-based and optional
for a single-query result. Each query may contain up to 100 offers. The
party, currency and connecting airport must match. Every flown segment
needs a provable UTC interval. The connection bounds are inclusive, default
to a 180-minute minimum and have no default maximum. The returned `top`
(1–50, default 5) orders paths by the sum of the quoted fares. The counts
cover only the returned offers, after evidence and duplicate checks.
`eligible_combinations` precedes connection filtering and
`feasible_combinations` counts paths that meet the timing bounds.

Map each part's zero-based `offer_index` back to the corresponding query
and check its `evidence_id`. These are unprotected separate tickets. The
total excludes ranking buffers. Check the original offers with
`validate_itinerary`, recheck each fare and confirm transfer requirements.

## Dates and flexible travel

Use `dates` to compare departure dates across an inclusive window of up to
31 days. Without `--nights`, it searches one-way fares. With `--nights`, each
departure is priced as a round trip of that length.

```bash
viajante dates BOS-LHR --from 2027-04-01 --to 2027-04-30 --nights 7
```

Use `flex` when you have a target departure date and can move a few days either
side of it:

```bash
viajante flex BOS-LHR --around 2027-04-12 --flex 3 --nights 7
```

This checks April 9–15 with one public-page GET per day (up to 31), selects
the cheapest returned date, and ranks that date's offers from the page it already
fetched, unless a provider block stopped the search. Day failures
remain attached to their rows; an unpriced or failed day is never treated as a
fare. `dates` and `flex` always use public-page GETs and never launch Playwright. For `flex`, `typical` is stamped at report level from the same window.

`dates` uses the same explicit per-day GET fanout across its requested window,
up to 31 days. Successful dates stay visible when other dates fail. An ordinary
`flights` query does not add an automatic 31-day typical-price lookup; dates and
flex use only the windows the caller explicitly named.

Each day's row picks its winner by fare plus any baggage buffer. Date grids stay in date order unless you request another sort. Sorting a grid
does not cut it down to a top-N list. When there are at least three priced days,
`typical` describes the same-route median of the explicitly searched days. It is
omitted when fewer than three days are priced or the query is multi-city.

## Explore destinations

`explore` needs the browser extra and Chromium. It opens Google's public
Explore page once and reads the catalog request the page itself issues; it
never sends that request directly. The request must echo the named origin (or
a same-city airport) and date, and each priced catalog row must prove its
origin and destination, otherwise the read fails or the row is dropped. Only
the page's default one-adult economy state can be proven, so a non-default
party or cabin is refused before networking. A metro origin (NYC, MIL, and the
rest of the owned table) runs that catalog once per member airport, in order,
and merges destinations: the cheapest fare is kept and `origin_airport` names
the airport. A rate limit stops the airports that have not run. `--nearby`
with a metro code is an error. `--top` above 30 is clamped to 30 and named in
`warnings`. Owned destinations are then
shopped over the public page as ordinary one-way searches on the start date
only, even when `--month` names the rest of the month. An empty shop on
that date is `not_loaded` with `shopped_date`. It is not `no_results` and not
`provider_empty` for the month. A one-day shop that returns no cards stays
`provider_empty`.
`--exclude-regions` is explore-only and excludes
destinations by owned IANA time-zone prefix. Unnamed sort is by price. A raw RPC status 13
on the catalog stops the search and records the shared Google cooldown. Three catalog
bodies with no `wrb.fr` payload inside 2 minutes do the same. A raw status 13 on the catalog request can stop the read, so an empty or blocked
explore proves nothing about destinations; name routes and use `flights`,
`dates`, or `flex` instead.

## Deals from home

Save where you live, then ask for fares from there:

```bash
viajante profile --home JFK,EWR --currency USD --min-distance-km 3000
viajante deals
viajante deals --nights 7 --max-price-per-km 0.05
viajante deals --origin LHR --min-below-typical-pct 20
```

The profile is one local file, `profile.json` in the state directory. Only
`deals` reads it, and a flag named on the command wins. `viajante profile`
prints it and `--clear FIELD` (or `--clear all`) removes fields.
`max_price_per_km` belongs to the saved currency.

**Where candidates come from.** Explore is on by default and needs the
[browser extra](../README.md#optional-browser-support). `--rss URL` adds a
public RSS or Atom feed (up to 5). A feed only suggests a route and a date: its
prices are never read as fares, and a feed that fails is listed in
`coverage.sources` while the rest goes on. `--no-explore --rss URL` uses feeds
alone. An item that does not read like "New York to Tokyo" or "JFK-NRT" is
skipped.

**The live check.** Each candidate is searched again before it is reported, for
one adult in economy. `new_deals` holds the fares from that search that meet
every filter, with the Google Flights link and `observed_at`. `--no-verify`
keeps Explore's own one-way fares and marks them `verified: false`; feed routes
are always checked.

**Dates.** Without `--start`, the search uses the first day of the second month
ahead. It stays the same all month, so later runs compare like with like.
`--days N` checks N departure days per route and keeps the cheapest that
qualifies. `--nights N` searches round trips.

**What marks a fare.** `price_per_km`, `below_typical_low_pct` (against the low
end of Google's own range) and `drop_from_prior_low_pct` (against the lowest
price this machine recorded for the same search). The last one needs
`VIAJANTE_PRICE_HISTORY=1`. A null means there is nothing to compare with, and
a filter on that field drops the fare. Viajante never calls a fare an error
fare.

**Budget.** `--query-budget` (1 to 31, default 20) caps the flight queries:
Explore's pricing plus the live checks. Each home airport adds one Explore
catalog read, and a round-trip query reads up to eight return pages. Routes
that did not fit are in `coverage.unsearched`; they were not searched.

### Only what is new

`--since-last` leaves out deals already reported and lists them in
`skipped_seen`. A deal comes back after 7 days (`--seen-days`), or sooner when
its fare falls at least 10% below the reported one. The list is
`seen-deals.json` in the state directory. `--dry-run`, failed checks and
unverified fares never change it.

```bash
viajante deals --since-last --quiet-when-empty --json
```

With `--quiet-when-empty` there is no output when nothing is new, and the exit
code is 0. If Google blocked any of it, or the search failed, one line goes to
stderr, so a broken schedule does not look like a quiet one.

### Run it on a schedule

Viajante has no scheduler and sends no notifications. Your own computer starts
it, and whatever reads its output tells you. Run it at home: Google limits
requests per IP address, and cloud servers and hosted agents share addresses
that are often already blocked. Two or three runs a day are enough.

Linux, with `crontab -e` (use the path from `which viajante`):

```
0 8,19 * * * $HOME/.local/bin/viajante deals --since-last --quiet-when-empty --json >> $HOME/deals.jsonl 2>> $HOME/deals.log
```

macOS, as `~/Library/LaunchAgents/viajante.deals.plist`, loaded with
`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/viajante.deals.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>viajante.deals</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/you/.local/bin/viajante</string>
    <string>deals</string>
    <string>--since-last</string>
    <string>--quiet-when-empty</string>
    <string>--json</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>8</integer><key>Minute</key><integer>0</integer></dict>
  <key>StandardOutPath</key><string>/Users/you/deals.jsonl</string>
  <key>StandardErrorPath</key><string>/Users/you/deals.log</string>
</dict>
</plist>
```

Each run with something new appends one JSON line. A deal counts as reported
once it is printed, so keep the file even if your notifier fails.

An assistant with scheduled routines on the same computer can do both parts:
"Every morning call `search_deals` with `since_last` true and message me only
if `new_deals` is not empty."

## Hotels

Standalone hotel searches require `--currency`. Prices cover the entire stay.
The defaults are two adults, one room, and free cancellation required.
Children travel by age: `--child-ages 1,7` (CLI) or `child_ages: [1, 7]` (MCP
`search_hotels`, top level or per stay) names each child aged 0-17. Google
Hotels and Booking.com price that party; Skiplagged rejects children rather
than dropping them. Occupancy never guarantees a cot or an extra bed, and
`priced_adults` counts adults only; `priced_child_ages` carries the child
ages the provider was asked to price, and the CLI priced-party line names
both.

For Google Hotels, which uses HTTP:

```bash
viajante hotels Tokyo 2027-04-09 2027-04-13 \
  --currency JPY --source google --min-rating 4
```

For Booking.com, which requires Chromium:

```bash
viajante hotels Tokyo 2027-04-09 2027-04-13 \
  --currency JPY --source booking --min-rating 8.5 --entire-home
```

The `hotels` command and MCP default to Google Hotels. Without an explicit source,
`hotels --compare-cancellation` and `hotels --min-rating` above 5 use Booking.com.
`trip` and the Python library keep their Booking.com default. Google ratings
use a 0–5 scale; Booking.com ratings use 0–10, so choose the threshold for your
source. Google Hotels HTTP retries with the same 3 attempts and 8 s backoff as Booking. Booking waits up to 25 seconds for cards or a known empty state after navigation and overlays.
A card timeout ends the search attempt without retry, and a Booking challenge is not retried in a loop.
Each Booking query row reports the observed account session as `provider_session`
(`state` `signed_in`, `signed_out`, or `unknown`; `seeded_state_present`;
`genius_observed`; and the indicator kinds seen, never account details).
`unknown` does not prove a signed-in session. Anonymous runs persist browser
state as `pw_state_booking_public.json` in the state directory. Placing a
signed-in Playwright storage state at `pw_state_booking.json` in that
directory seeds a member session: viajante loads it, and if the results page
then proves signed out, the query fails with `session_expired` instead of
returning public prices as member prices, and the seeded file is left
untouched. Re-seed it, or delete it to search public prices. A
`pw_state_booking.json` left by an older anonymous run counts as seeded, so
delete it once if no member session was intended. Viajante never signs in or
handles credentials.
Non-property titles such as `closed`
and cards tagged only as restaurants are dropped. Google returns a shortlist. A named point, a rating threshold, more than two adults,
multiple rooms, children or `--top` above 18 adds a relevance page alongside the price page.
The two pages can overlap. Use `--near LAT,LNG --sort distance` (MCP `near` and
`sort="distance"`) to rank before truncation, with unknown distances last.
The default order remains price. A distance cap excludes unknown coordinates.

`--allow-non-refundable` removes the default free-cancellation requirement.
On Booking.com, `--compare-cancellation` runs two sequential searches, with
and without that requirement. It skips the price comparison if either search
fails.

Google Hotels filters (MCP `search_hotels`/`search_trip` take the same names
without the dashes):

```bash
viajante hotels Haapsalu 2027-01-03 2027-01-05 --currency EUR --source google \
  --amenities pool,spa --star-classes 4 --min-rating 4 \
  --property-types hotel,spa_hotel --max-nightly-price 250
```

`--amenities` (parking, indoor_pool, outdoor_pool, pool, gym, restaurant,
breakfast, spa, beach, kid_friendly, bar, pet_friendly, room_service, wifi,
air_conditioned, all_inclusive, wheelchair, ev_charger), `--star-classes`
(1–5) and `--min-nightly-price`/`--max-nightly-price` (whole currency units,
on Google's nightly basis, so a stay total can still differ by taxes and
fees) are sent to Google, and the returned page must echo each one or the
search fails as `markup_drift` instead of returning unfiltered rows. A card
silent on amenities or star class is `filter applied; card silent`, not
per-card proof. `--min-rating` on Google also sends Google's coarse
guest-rating threshold (3.5, 4.0 or 4.5, the loosest one at or below the
request) and keeps the exact threshold as a local check, so an unknown
rating never passes. `--property-types` subtypes check locally against the
observed `place_types` tags because no server encoding for them is proven:
the hotel catalog is hotel, resort, hostel, motel, bed_and_breakfast, inn,
aparthotel, spa_hotel, beach_hotel, boutique_hotel, ryokan, other; with
`--entire-home` it is apartment, house, villa, cabin, chalet, cottage,
bungalow, holiday_village, houseboat, other. An unknown type never passes a
subtype filter, and `other` means the observed tags name no catalog subtype.
Cards that carry no type tags are therefore excluded, so on a page without
them a subtype filter can empty the list; that is `filtered_out`, not proof
that no such property exists.
Booking.com and Skiplagged have no mapping for these Google filters yet, so
they stamp each requested one in `applied.not_applied` and return rows
unfiltered by it rather than dropping it silently. Applied chips name what
actually ran (`amenities=…`, `star_class=…`, `guest_rating>=…`,
`min_rating_local=…`, `property_types_local=…`, `nightly_price=…`); a
`url_omits=…` chip means the search URL does not reproduce that local check.

Requested filters, applied filters, and property details are reported
separately. If a free-cancellation filter was applied but the property card
does not state cancellation terms, the output says `filter applied; card
silent`. It does not mark the property's terms as confirmed free cancellation.
Property type, room counts, and cancellation terms can remain unknown.
A card title containing `apartment` may infer an entire unit when the card is silent. A card whose room label
contradicts an entire-unit chip is `lodging_evidence_conflict`: lodging kind and property type then stay unknown,
and the title and raw evidence are kept instead of choosing one label.

Use `--near LAT,LNG` for a named reference point and `--max-distance-km N`
to enforce a radius before price ranking. N must be finite and positive and
requires `--near`; offers without coordinates cannot prove the radius and are
excluded. `distance_km` is a straight line, not a walking route. Without a
radius, `--near` only annotates distance. No city center is assumed.

Google descriptions can mention private rooms without pricing one. Parsed
room/capacity fields require unit evidence. Known priced-party mismatches and
insufficient single-unit capacity are excluded; unknown occupancy remains
unverified. Check finalist room rates, sleeping layout, total and cancellation.

Google entity and search URLs reproduce dates, adults, rooms, child ages,
currency and the server-side filters above, except any local check named by a
`url_omits` chip.
`link_context` and `applied.url_context` state whether a link identifies a
stay, property, location or none. A stay context does not guarantee the quoted
price or availability. `verify_answer` checks provenance, not link reachability.

### Skiplagged hotels and room rates (opt-in)

`--source skiplagged` searches Skiplagged. Its quotes are USD: omit `--currency` or name USD. Another currency is
`currency_mismatch`, and nothing converts. It takes at most 10 adults and 9 rooms per search (hidden-city flights:
at most 9 adults). The stay total and review score come from the reply's table: the structured `price` is a nightly
rate and is never shown as a total. It has no
`--entire-home` and takes no children (`--child-ages` is rejected), and its search cards carry no cancellation terms, so the output says so. It matches the city
loosely. An unmatched city or a conflicting city heading or slug returns `rejected`.
On success, `resolved_place` names the provider search area. This does not establish that each
property is inside it. Its rows are never mixed with Google or Booking rows.

For one to three finalists, fetch room rates (at most five rooms per request, in provider order, USD):

```bash
viajante hotel-rooms 2027-04-09 2027-04-13 --hotel-id ID
viajante hotel-rooms 2027-04-09 2027-04-13 --name "Hotel Name" --city Lisbon
```

A name matches only after normalization; no match or several matches is `no_results`, never a guessed id.
`occupancy_limit` is per room type and does not prove that a party fits across rooms. Room terms never apply to
the original price. Hotel ids belong to the process that issued them.

## Flights and hotels together

Use `trip` to search flights and accommodation in sequence:

```bash
viajante trip JFK-LHR:2027-04-12:2027-04-19 --trip rt \
  --hotel London --adults 2 --currency GBP --fetch sweep --source google
```

Hotel dates are derived from the itinerary unless you specify them. A
`trip_total` is included only when flight and hotel results contain usable
prices, their dates overlap, and their currencies match. It is the sum of
the flight fare and hotel stay, not a reservation or a quote for every trip
expense. Trip searches support adult occupancy only.

Each requested dated flight journey contributes its cheapest owned fare.
Only nearby or metro airport alternatives for the same dated journey share a
minimum;
separate dates and different multi-city legs are not collapsed.

## Re-checking an offer

Fares move and flights are retimed. Before presenting a finalist as current,
re-check it. `viajante recheck-offer` takes an offer from an earlier result (or
a `{query, offer}` row) and runs one fresh Google Flights search; it never
replays a cache.

```bash
viajante flights JFK-LHR:2027-04-12 --fetch sweep --save /tmp/flights.json
# put one offer (or {"query": ..., "offer": ...}) from that file into offer.json
viajante recheck-offer --offer offer.json --save /tmp/recheck.json
```

The offer is matched by itinerary identity: flight numbers plus scheduled
departure time for every segment. It needs a full segment identity (flight
number, origin, destination, departure clock); otherwise the result is
`incomplete_identity`, no search is sent, and `missing` lists what to add.
`--allow-loose-match` (MCP `allow_loose_match`) opts in to matching by carrier
plus departure times; the result says `loose_match: true`. The result is
exactly one outcome (`previous.source` is `search_evidence` only when the MCP
ledger holds an offer with that `evidence_id`, price, currency and the same
segments, and previous leg times then come from that offer; otherwise
`caller_supplied`, and the old amount, itinerary and `differences[].previous`
are returned but not recorded as owned evidence):

| Outcome | Meaning |
| --- | --- |
| `same_price` | The identical itinerary was found at the same amount and currency. |
| `price_changed` | The identical itinerary was found at another amount. `previous` and `current` carry each amount with its own currency. A `currency` that differs from the offer's own is refused (exit 1): viajante does not convert. |
| `multiple_matches` | More than one fresh offer matches the identity. None is picked and no price verdict is given; `candidates` lists each price, currency and journey times. Exit 0. |
| `incomplete_identity` | The offer lacks flight numbers, airports or clocks. `check_completed` is false, `missing` names the fields, and no search was sent (`checked_at` is null). Exit 2. |
| `not_found` | A completed check found nothing. `reason` is `provider_empty`, `filtered` (Google returned offers but none passed the query's own constraints), or `not_among_offers`. A close alternative (a different flight number at similar times) is listed as `closest_candidate` with its `differences`, for information only. |
| `substituted` | Only with `--allow-substitute` (MCP `allow_substitute`): no identical itinerary, but a close alternative between the same end airports (a shared flight number, or on every journey a first departure within 90 minutes of the original on the same marketing carrier). `differences` lists what provably differs; `null` is unknown. |
| `check_failed` | The check did not run to an answer; this says nothing about whether the offer still exists. `check_completed` is false, with `reason` and `error`. `reason` is `blocked`, `rate_limited`, `markup_drift`, `rejected`, `fetch_failed`, `browser_unavailable`, `currency_mismatch`, or `incomplete_offers` (fresh round-trip or multi-city offers came back without every journey, because the follow-up search for the next journey failed or was ambiguous, and nothing matched). Do not retry a rate limit. |

Over MCP the result also carries the shared envelope (read it first). Found outcomes
(`same_price`, `price_changed`, `substituted`, `multiple_matches`) are `ok` / `complete`.
`not_found` is `no_results` / `complete` with `empty_reason` `provider_empty` or
`filtered_out`; `not_among_offers` stays `ok` because the provider did return flights
(`partial` when the result notes that only the N cheapest of M offers were compared).
`check_failed` is the failure's status (`rate_limited`, `blocked`, `timeout`, `failed`),
`blocked` completeness (`partial` for `incomplete_offers`), `empty_reason` `not_loaded`
and the error's code, with `retry_after` when a cooldown is recorded. `incomplete_identity`
is `failed` / `blocked` with `error_code` `incomplete_identity`. `observed_at` is
`checked_at`, null when nothing was sent. A completed check is recorded in the evidence
ledger (caller-typed values stripped); `check_failed` and `incomplete_identity` are not.

The query (the offer's evidence query, or `--query FILE`) is replayed: cabin,
stops, bags, carry-on and airline or alliance filters ride the search request.
A `price_cap` in it is not sent; instead a matched fresh offer that breaks it is
reported in `filter_violations` (`price_cap`, and for locally provable cases
`max_stops`, `airlines`, `exclude_airlines`). `filters_replayed` lists what rode the
request and `filters_checked` what was only checked locally (`price_cap` is never
sent). `max_stops` and `exclude_airlines` breaches are defensive, because the search
already applies them; an `airlines` allow list passes when any carrier on the offer
is allowed, as in the search. Cabin, carry-on and alliance filters are proven by the
fresh page's echo, not on the offer. With `--allow-loose-match`, a connecting leg without segments is still
`incomplete_identity` (its stops cannot be compared); origin and destination are
compared in every match. `incomplete_identity`, `check_failed` and input errors are
never recorded in the MCP evidence ledger.

Every result has `checked_at` except `incomplete_identity` and a check the machine-wide cooldown refused (nothing was sent), where it is null. A hand-built
identity needs `price`, `legs[].segments[]` (flight number, origin,
destination and departure clock), a `query` with `adults`, `cabin`, and
`max_stops`, and a currency; none of them is guessed. The CLI exits 0 when the
check ran to an answer (any outcome but `check_failed` and
`incomplete_identity`), 1 for bad input, and 2 otherwise. Round trips carry a
note: each fresh outbound carries the one return that is unique at its cheapest
package price, so a still-buyable original return can read as a different
itinerary. A re-check is not a booking guarantee: the price and terms are
confirmed only on the provider's own page. The fresh search compares up to the
100 cheapest one-way offers (20 for packaged trips); the result notes any
truncation.

## Price history and watches

Viajante can remember the prices it observed, locally, so you can see how a
query moved between your own checks. It is off by default. Opt in for the CLI
and the MCP server with an environment variable:

```bash
export VIAJANTE_PRICE_HISTORY=1     # record; unset it (or set 0) to stop
```

For an MCP client, put the variable in the server's `env` block. Each real
search result with at least one priced offer appends one line to
`price-history.jsonl` in the state directory: route or stay identity, the query
and filters that change price (dates, passengers, cabin, stops, bags, airline
and layover filters, `top`, `sort`, and so on), the cheapest returned amount and
its currency, the number of offers, provider, backend, and `observed_at`.
Failures, empty results, rate-limited searches, and replayed MCP cache hits are
never recorded. A `recheck-offer` is a real search and is recorded too when the opt-in is on. Entries are never edited; the file keeps the newest 2000.
Currencies are never converted. A recording failure never loses the search result; a `watch` run reports
`recording_error` instead of claiming there was no offer. A log that exists but cannot be read stops an append
or `--clear` and is reported as unreadable, never treated as empty.

```bash
viajante history --route JFK-LHR --date 2027-03-01
viajante history --kind hotel --location Lisbon
viajante history --clear            # delete the whole log
```

`viajante history` and the MCP `price_history` tool return one series per
exact query and currency, with first seen, last seen, lowest, highest, and the
change since the previous observation. Queries that differ in any recorded
parameter, and observations in different currencies, are separate series and
are never compared. One observation is reported as such. There is no
prediction. If the log exists but cannot be read, `price_history` returns
`read_error` with `series` null (unknown, not empty) and a failed, blocked
result (`error_code` `history_unreadable`).

A watch is a saved `search_flights` or `search_hotels` argument set that you
re-run on demand:

```bash
viajante watch jfk-lhr --kind flight \
  --params '{"routes": ["JFK-LHR:2027-03-01"], "currency": "USD"}'
viajante watch jfk-lhr              # run again later: reports the change
viajante watch --list
viajante watch jfk-lhr --remove
```

A watch run records its own observation even when the global opt-in is off. It
bypasses the MCP replay cache for a fresh search each time, respecting the
Google cooldown and the single search lock. A failed, empty or rate-limited run
records nothing. A proxy is never stored in a watch. Saving builds the watch's
queries first, so a bad route, date or filter is rejected and not persisted.
Saving under an existing name replaces that watch. `--kind` is `flight` or
`hotel`, the same words `history --kind` and the MCP tools use.

The log and the watches file are updated under an exclusive lock (a `.lock`
file beside each in the state directory), so a scheduled `viajante watch`
running next to the MCP server cannot drop each other's entries. If the watches
file exists but cannot be read (corrupt or unreadable), listing reports it as
unreadable (`watches: null`) rather than an empty list, and saving or removing
refuses and leaves the file as it was.

Viajante sends no notifications and runs no scheduler. To check periodically,
call `viajante watch NAME` from your own cron job or agent, at a low frequency
(a few times a day at most, never in a tight loop): Google rate-limits, and
after a limit viajante pauses Google searches on the machine for minutes.

### Price drops and historical quotes (MCP)

`price_history` with `{"min_drop_percent":10,"drop_basis":"prior_low"}`
returns series where the newest recorded price fell at least 10% below
the earlier low. The default basis `previous` uses the immediately preceding
observation. A threshold of 0 requires a strict decrease. The upper bound
is 100. The calculation uses the full retained series before `limit`,
requires two observations and compares only one query key in one currency.
Read `drop.reference` and `drop.current` for the two observations, including
their times and sources.

To keep the current run's quotes across server restarts, pass
`{"name":"jfk-lhr","remember_hours":6}` to `watch_price` for a saved watch.
Use `get_travel_memory` without arguments to list active snapshots or with
`{"name":"jfk-lhr"}` to read one. Each run needs its own opt-in (1–168
hours from observation). A complete, freshly recorded run can save one
snapshot per watch, up to 256 KiB. Check `remembered` and `expires_at`.
A failed refresh can leave an earlier snapshot intact. Always check
`observed_at`. Historical quotes never establish current availability.

Snapshots live in the local watches file. Reads hide expired quotes
immediately. The next write to that file prunes them. Replacing or removing
a watch removes its snapshot. `viajante history --clear` clears the separate
observation log. To delete both, also run `viajante watch NAME --remove`.
Booking tokens, links, proxy credentials and process-local IDs stay out of
the snapshot.

## Hidden-city (opt-in, Skiplagged)

`viajante hidden-city JFK-LHR:2027-04-12` (add `--return DATE` for a round trip) searches Skiplagged only and is
never mixed with Google evidence. Its cards are USD: omit `--currency` or pass `USD`. Another keep that matches
no owned card is `currency_mismatch`, with the owned quote stamped, not a silent empty result. A hidden-city fare
is not a legal fare until you confirm it on the `booking_url`; viajante does not scrape Skiplagged.

## Awards, points, and stay arithmetic (local)

These run locally and never call a provider. They may run during a search.

- `viajante awards --offer award.json --cash 1200 --currency USD` compares a named award offer with cash, using the
  local transfer table. There are no live seats.
- `viajante points --program aeroplan --points 70000` reads the local card-to-program transfer table for an award.
- MCP `plan_stay_blocks` groups consecutive nights with identical people, not just identical headcounts.
- MCP `split_stay_costs` divides each chosen stay among its occupants by nights, with exact cents. Uncovered roster
  nights are `unallocated_nights`. Both need a confirmed roster and a named currency. Neither fetches prices or
  converts currency.

## Checking a draft answer (verify_answer)

Pass a draft reply to MCP `verify_answer` before sending it. It checks that amounts, currencies, codes, dates, and
links in the draft come from searches recorded in this process. It checks provenance only: it does not open links,
confirm availability, or judge travel feasibility. A failed verdict lists claims no search owns (`unowned_claims`,
or `no_search_recorded` when nothing was searched).

## Saving results and handling errors

Search commands print tables. Add `--save FILE` to write JSON as well:

```bash
viajante flights JFK-LHR:2027-04-12 --fetch sweep --save /tmp/viajante-flights.json
```

Reports include query status, quote currency, and returned offers or error
details. A round-trip offer with a complete outbound segment identity links to
the return search for that outbound. The return is still unselected. The query
keeps the original search link. Both links have evidence kind `query`.
Optional information, such as booking links and same-route medians,
appears only when it can be determined. Offers retain source text alongside
parsed fields. The report types and JSON fields are defined in
[`models.py`](../src/viajante/models.py).

| Error code | Meaning |
| --- | --- |
| `no_results` | The search returned no results. On a public page the message names the route and dates asked for. |
| `currency_mismatch` | Owned rows existed, but none matched the requested currency keep. Skiplagged cards are USD; viajante does not convert. |
| `rejected` | Google Flights rejected this query. Check the route and dates, or try one airport. On a public page the message names them. |
| `blocked` | Google paused the request or blocked access. The message says how long to wait. Do not add airports or start a new search until then. The batch is not replayed. |
| `markup_drift` | The page could not be read. Wait and retry this one search once. If it persists, run viajante on your own computer. A catalog that lists destination cards but no priced rows is the same code. |
| `cards_unparsed` | A public Flights or Booking page loaded, but some attempted cards did not parse. Parsed rows are kept; the query is partial (`seen` and `parsed` on its `page_errors`). Every card failing stays `markup_drift`. |
| `fetch_failed` | The request failed for another reason. |
| `browser_unavailable` | A required browser dependency or installation is missing. |
| `session_expired` | A seeded Booking member session state existed before launch, but the results page proved signed out. No prices are returned; re-seed the session state or delete it to search public prices. |

Clocks are 24-hour `HH:MM`. Booking fetch failures dump `booking-last-failure.html` and `.txt` into the state
directory; do not commit them.

Do not treat a failed search as a price or availability result. If a site
blocks a request, avoid repeated retries. Report persistent parsing problems
with the command, version, and error, after removing personal information.

Browser state and failure diagnostics live outside the checkout, under
`VIAJANTE_STATE_DIR`, `$XDG_STATE_HOME/viajante`, or
`~/.local/state/viajante`, in that order of preference. JSON is saved only
when requested, using a temporary file followed by a rename. The opt-in price
history (`price-history.jsonl`) and saved watches (`price-watches.json`) live
there too, as do the `deals` files (`profile.json` and `seen-deals.json`).

## Sending feedback

`viajante feedback` opens a new GitHub issue in your browser. It fills in the
Viajante version, Python version, and platform, and it adds a hidden reminder to
remove private travel details. Text after the command becomes the title (first
line, up to 80 characters) and the start of the body. The message can be up to
1000 characters.

```bash
viajante feedback "The Booking total differs from the card"
viajante feedback --no-browser
```

`--no-browser` prints the link only. Viajante sends nothing itself. The issue
exists only after you submit it on GitHub.

## Python library

Use `get_flights` for a route string, or construct queries explicitly:

```python
from datetime import date

from viajante import FlightQuery, HotelQuery, search_flights, search_hotels

flights = search_flights(
    [FlightQuery(origin="JFK", destination="LHR", departure_date=date(2027, 4, 12))],
    currency="GBP",
    fetch="sweep",
    top=5,
)

hotels = search_hotels(
    [HotelQuery(location="London", check_in=date(2027, 4, 12), check_out=date(2027, 4, 19))],
    currency="GBP",
    source="google",
    top=5,
)

for result in hotels.queries:
    if result.status == "ok":
        for stay in result.offers:
            print(stay.total_price, hotels.currency, stay.title)
    else:
        print(result.error)
```

`get_flights` takes a route spec or trip objects, not prose. Turning a request
into a route is the calling agent's job. For other search types, use
`search_dates`, `search_flex`, `search_explore`, or `search_trip`.

`search_hotels` defaults to `source="booking"`, which needs the browser extra.
The call above passes `source="google"` (HTTP, no Chromium), which is also the
MCP default. Hotels have no origin airport, so `currency` is required.
`get_hotel_details(report, query_index, offer_index)` reads a report already
in hand. The MCP tool of the same name takes `selection_id` instead.
Airline filters on `get_flights` and `search_flights` are `alliances` and
`exclude_alliances`. MCP and the CLI call those `alliance` and `exclude_alliance`.

See the exported names in [`viajante.__init__`](../src/viajante/__init__.py).

## MCP tool calls

Check `get_runtime_info()` and the running server's `tools/list` before using new
parameters. If `get_guide` accepts `topic`, start with `get_guide(topic="choose")`
when the task is unclear. For the exact arguments, call
`get_guide(topic="search_flights")` or pass any other tool name. Replace the
`<...>` slots in `argument_template` or a variant with known inputs. Use JSON
numbers for amounts, points and numeric IDs. `get_guide()` returns the full guide.

| What the traveller needs | Start here |
| --- | --- |
| Offers on specific dates | `search_flights`. Add `nearby_days` to see a calendar while keeping those offers. |
| Daily fares between two dates | `search_dates`. Use `search_flex` to shop the lowest priced day around a target date. |
| Low fares from home, checked live | `search_deals`, with the airports saved by `manage_profile`. |
| Destinations from an origin | `search_explore`. For an ambiguous place name, resolve airports with `lookup_airports` first. |
| A combined flight and stay total | `search_trip` already runs both searches. |
| Separate tickets, explicitly requested | `search_split_tickets` shops new quotes. `combine_flights` uses existing one-way pools locally. |
| A hotel or a specific room | `search_hotels` finds properties. With `selection_id`, use `get_hotel_details`. For direct rates by name and city or Skiplagged ID, use `search_hotel_rooms`. |
| Stored prices | `price_history` reads changes. `get_travel_memory(name=...)` reads a historical quote. Only use `watch_price(name=...)` for a fresh search and recording. |

When an input error includes `error.suggested_tool`, check its template against
the request. The server has neither run the suggested tool nor removed any filters.

Each tool result starts with a shared envelope: `status`, `completeness`,
`empty_reason`, `retry_after`, `observed_at` (`lookup_airports` returns a plain
list). Only `empty_reason: provider_empty` means the provider found nothing;
`filtered_out` means filters removed results the provider returned, and
`not_loaded` means the search did not complete.

A public sweep says `provider_empty` only when the results page carries the route's price
bounds and the query's filters emptied the list. A page with neither itineraries nor price
bounds did not load its results (the browser page fetches them separately), so it is
`markup_drift` with "availability is not disproved". Re-run that query with an explicit
`--fetch detail`.

After configuring the [MCP server](../README.md#connect-an-ai-assistant), your
assistant sends structured arguments to the tools. For example, a request
to compare seven-night trips across April maps to:

```text
search_dates(route="BOS-LHR", start="2027-04-01", end="2027-04-30", nights=7)
```

For a departure that can move three days either side of April 12:

```text
search_flex(route="JFK-LHR", around="2027-04-12", flex=3, nights=7)
```

For flights and a hotel stay in one request:

```text
search_trip(routes=["JFK-LHR:2027-04-12:2027-04-19"], location="London", trip="rt")
```

For one returned flight, copy `offer.evidence.evidence_id` into the selector below.
Use the first call for a local constraint check and the second for a fresh price.

```text
validate_itinerary(legs=[{"evidence_id":"<id>"}], constraints={"max_stops":1})
recheck_offer(offer={"evidence_id":"<id>"})
```

A selector stands alone. The server resolves the complete offer and query in its
recent evidence ledger. A restart or eviction expires the reference. If you have
the original data, you can still pass a full `{status, query, offer}` row for each
validation leg or the full offer for a recheck. A `result_id` refers to a whole
search, while a hotel `selection_id` refers to one returned hotel. For direct
Skiplagged room rates, pass the property's `provider_id` as `hotel_id`.

These are tool-call examples, not Python library calls. The MCP server uses
stdio by default (local Streamable HTTP is opt-in, see below) and runs one
search at a time. Parameters and defaults are in
[`mcp_handlers.py`](../src/viajante/mcp_handlers.py); `mcp_server.py` copies
those signatures into the client schema.

### Progress, cancellation, and deadlines

- **Progress.** If the client sends a `progressToken`, the server emits
  `notifications/progress` while a search runs: `[i/n]` lines become
  `progress=i`, `total=n`; other lines carry a message and a still-increasing
  value. Per-day date sweeps emit `[i/n]` after that day finishes, and a
  deadline-cut day emits nothing. A round-trip window reads groups of at most the
  sweep concurrency (that group's outbound boards, then those days' return pages)
  and emits `[i/n]` for its days together once the group finishes; other searches
  emit it as the query starts. At most about one
  notification per 250 ms; the newest held line is flushed when the search
  finishes, and progress never passes the total. A notification that cannot be
  sent never breaks the search (logged once to stderr).
  No token, no notifications.
- **Cancellation.** A client `notifications/cancelled` stops the search between
  queries, retries, and sleeps and frees the search lock, so the next call does
  not hit `a viajante search is already running`. A query already in flight at
  the provider is not interrupted; the search stops as soon as it returns. A
  cancelled search is not cached, not recorded for `verify_answer`, and writes
  no rate-limit cooldown.
- **Deadline.** `deadline_seconds` (positive, finite) on `search_flights`,
  `search_dates`, `search_flex`, `search_explore`, `search_deals`, `search_hotels`, and
  `search_trip` bounds a call and must be a number (a string or boolean is
  rejected). `VIAJANTE_MCP_DEADLINE_SECONDS` sets a default for the MCP process,
  is validated at startup (the server exits with a clear error if it is not a
  positive number), and an explicit argument wins. On expiry the payload is
  partial: queries that finished keep their rows, the rest are errors with
  `error.code` `deadline`, `coverage.complete` is `false`, and
  `coverage.stopping_reason` is `"deadline"`. An unfinished query is not proof of
  no availability. Deadline results are not cached, and neither is any search a
  deadline cut in any way (the search control records the cut). A cut that leaves
  no failed row, such as an optional package expansion that did not finish, keeps
  the fare that already arrived with `typical` null (unknown, not cached as "no typical") and marks the
  coverage `complete: false`, `stopping_reason: "deadline"`. A deadline inside a follow-up call (for example the
  return leg of a round trip) makes that query a `deadline` row; it is never
  reported as a complete result with fewer legs. Hotel payloads carry a
  `coverage` object only when a deadline cut them. When several routes share one
  multiplexed request, responses that had already arrived are kept and only the
  rest are `deadline`; a response still in flight is not interrupted until it
  returns or the deadline cuts the wait. In the result envelope a deadline is a
  timeout: when every query was cut, `status` is `timeout`, `completeness`
  `partial`, `empty_reason` `not_loaded`, and `error_code` `deadline`; with at
  least one row of evidence the result stays `ok` / `partial`. A deadline error
  carries no `retry_after`.
- **Output.** MCP text is compact JSON (no indentation); keys are unchanged.


### MCP client compatibility

- **Annotations and titles.** All 26 tools carry a title and annotations
  (`readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`),
  except the three that write a local file: `watch_price` (the watch and its
  observation), `search_deals` (deals already reported, with `since_last`) and
  `manage_profile`. Those have `readOnlyHint: false`, `idempotentHint: false`,
  `destructiveHint: false`. `openWorldHint` is `true` for the tools that ask a
  provider (`search_flights`, `search_dates`, `search_flex`, `search_explore`,
  `search_deals`, `search_hotels`, `search_hotel_rooms`, `search_trip`, `search_split_tickets`,
  `search_hidden_city`, `recheck_offer`, `watch_price`, `get_hotel_details`)
  and `false` for the local ones. `get_hotel_details` with `room_rates` false
  does not take the search worker. This needs `mcp>=2.3.0`.
- **Guide.** The server instructions hold only the load-bearing rules. The full
  operational guide is the `viajante://guide` resource (markdown) and the
  `get_guide` tool for clients without resource support.
- **Invalid input.** Still an `isError` result. The text is the SDK's exact
  `Error executing tool <name>: ` prefix followed by JSON:
  `{"error": {"code": "invalid_parameter", "field": "origin", "message": "..."}}`.
  Strip that prefix and parse the remainder only if it starts with `{`; any other
  error text is not from this contract. This covers handler checks and missing or
  mistyped arguments, and a top-level argument the tool does not declare (a
  misspelled filter is rejected, never ignored). `message` lists every failure as
  `name: reason`. `field` is set only when every failure is on one top-level
  parameter; otherwise it is `null`, as it is when a handler message does not name
  exactly one parameter. A concurrent search is `code: "search_in_progress"`.
  The `message` of a handler check is the same sentence earlier versions raised.
  A viajante-side failure (a decode error, or a result shape the envelope cannot read)
  is not `invalid_parameter`: its text is not JSON.
- **Rate limits.** A rate-limited search error keeps `rate_limited: true` and its
  message, and adds `retry_after` (ISO 8601 UTC) and `retry_after_seconds` (integer)
  from the recorded cooldown. Both are omitted when no cooldown was recorded, for
  example a proxied 429. The envelope's top-level `retry_after` fields repeat the
  latest of these per-error values exactly, so they are null whenever the errors carry none.
  Sweep provider failures, including `markup_drift`, `rejected` and `no_results` from a
  public page, may also include `diagnostics`: endpoint host and path,
  `http_status`, raw `rpc_status`, `request_sent`, `attempts`, and
  `cooldown_basis`. A locally active cooldown has `request_sent: false`,
  `attempts: 0`, and null HTTP/RPC status. HTTP 429 or raw RPC status 13 stops
  pending sweep work without a replay or browser fallback. Status 13 is a
  provider response; by itself it does not identify the cause or prove an IP
  block. Three public-page status-13 error frames, or Explore responses with no
  `wrb.fr` payload, inside 2 minutes record that same cooldown without a
  `Retry-After` header. A partial calendar from the burst still carries
  `retry_after`. Later searches fail immediately while it runs. The message says
  Google Flights is likely blocking this shared IP because viajante is running in
  a cloud-hosted agent or sandbox, names how long to wait, and says it works much
  better on your own computer: the ChatGPT or Claude desktop app with the viajante
  MCP (`npx -y @viajante/mcp`), or `pip install viajante`.
- **Local HTTP transport.** `viajante-mcp --transport streamable-http [--host 127.0.0.1]
  [--port 8000]` serves `http://127.0.0.1:8000/mcp`. It has no authentication and is
  not meant to be hosted. A non-loopback `--host` prints a warning: every client
  searches from this machine's IP and the machine-wide provider cooldown applies to
  all of them. Loopback binds reject a foreign `Host` (421) or `Origin` (refused) header,
  which stops DNS-rebinding from a web page. Client entry: `{"mcpServers": {"viajante": {"url": "http://127.0.0.1:8000/mcp"}}}`;
  Claude Code: `claude mcp add --transport http viajante http://127.0.0.1:8000/mcp`.
  To keep one server running across sessions (a systemd user unit or a launchd agent
  that runs the command above), the cold start is paid once, not per session. The
  server runs one search at a time, so a second session that searches while one is
  running gets `search_in_progress`, and the lookup tools still answer.

To diagnose installation drift, run `viajante --version` or call MCP
`get_runtime_info`. Hotel JSON includes the executing
`viajante_version`. An npm MCP and a separately installed uv CLI can differ.
Unpinned `uvx` may reuse an old installed tool. Use `uv tool upgrade viajante`
for that installation, or refresh an explicitly published version:
`uvx --refresh --from 'viajante==VERSION' viajante --version`. Reload MCP after
upgrading; confirm the executing version before using new parameters.

## Owned segment times

Flight segments may include `arrival_date`, `departure_timezone` and
`arrival_timezone`. Google's page also returns, per segment, `operated_by` (the
operating carrier's own text, such as "Republic Airways as American Eagle", present only
when it differs from the marketing carrier) and `duration_minutes` (the segment alone,
layovers excluded). Detail cards carry neither. Missing facts remain absent; completeness reports
`segment_dates` and `segment_timezones` as known or unknown. To validate
selected rows locally:

```python
from viajante import get_flights, validate_itinerary

report = get_flights("JFK-LHR:2027-04-12", fetch="sweep")
result = report.to_dict()["queries"][0]
selected = [{"status": "ok", "query": result["query"], "offer": result["offers"][0]}]
validation = validate_itinerary(selected, {
    "arrival_deadline": "2027-04-13T12:00Z",
    "chronological": True,
})
```

Pass the selected legs in travel order. `arrival_deadline` and `chronological`
read that order. An `arrival_deadline` with an explicit offset is compared in UTC, even when
that offset differs from the arrival airport's zone. A deadline without an
offset is local civil time at the arrival airport. Missing dates or zones,
and ambiguous or nonexistent DST times, stay unknown. `chronological` checks
segment and selected-journey UTC order, including overlap. Optional
`min_stay_days` and `max_stay_days` count local date differences between a
journey arrival and the next journey departure from that same airport, including
packaged journeys. Fewer than two journeys is unknown. They do not infer a stay after the final flight.
`travel_start`/`travel_end` still bound query departure dates; `arrive_before`
and `depart_after` still test the existing local-clock bounds. Chronology
alone does not prove connection protection, immigration requirements or
sufficient time to change airports. Unknown never means compliant.

## Hotel finalist details

A hotel search stamps `selection_id` on each returned stay. Flight, calendar,
explore, and hidden-city rows do not. The id belongs to this process. A read
does not search and does not push the search out of `verify_answer`. Unknown
ids fail before any provider call.

MCP `get_hotel_details(selection_id)` returns the stored quote. The library
call is `get_hotel_details(report, query_index, offer_index)`, shown below.
`room_rates` must be a boolean. `room_rates` false is `ok` / `complete` and may run during a
search. `room_rates=true` asks Skiplagged for a separate USD room quote
in `room_quotes`; `original_quote` keeps the price that was searched. The
envelope on that quote follows the room quote: `ok`, `no_results` /
`provider_empty`, or the provider failure status with that error's
`retry_after` fields. The city must be one place (`Prague`, or `London, GB`).
Springfield, Portland, and Columbus match more than one place: nothing is
sent, `error_code` is `ambiguous_city`, completeness is `partial`, and
`room_rates_status` is `inconclusive`, unless the original offer's coordinates
identify one place and the returned quote is that property. A coordinate miss
is `property_mismatch` (`no_results` / `filtered_out`). Skiplagged finalists
use their own provider ids. If the provider echoes different adults, rooms, or
dates, the result is `occupancy_mismatch` or `dates_mismatch`
(`no_results` / `filtered_out`) and `room_quotes` stays empty. A missing echo
is `echo: unknown`. When `room_rates` is true and the provider does not echo
adults, rooms, and dates, a returned quote is `partial` and is not `ok` / `complete`.
Rates remain in provider order and USD. Their cancellation and occupancy
evidence does not attach to the original fare or prove combined capacity.

```python
from viajante import get_hotel_details

hotel_snapshot = get_hotel_details(hotels, 0, 0)
room_quotes = get_hotel_details(hotels, 0, 0, room_rates=True)
```

There is no details CLI command. Verify the final total and the room terms on
the provider before booking.
