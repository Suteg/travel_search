# Changelog

All notable changes are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Older per-release records were folded into this file; their full text is in git
history up to commit 6ee0fb7.

## [Unreleased]

### Added

- Hotel searches take children by age: `hotels --child-ages 1,7` and MCP
  `search_hotels` `child_ages` (top level or per stay). Google Hotels and
  Booking.com price the named party; Skiplagged rejects children instead of
  dropping them. Occupancy does not guarantee a cot.

## [1.9.0] - 2026-12-23

### Added

- `viajante deals` and MCP `search_deals` look for low fares from your home
  airports. Candidates come from Explore and from public RSS or Atom feeds you
  name with `--rss`. Each one is searched again live before it is reported. A
  feed only suggests a route and a date; its prices are never used.
- `deals` filters by distance, price, price per km, stops, region, percent below
  Google's typical low and percent below the lowest price recorded here.
  `--query-budget` caps the flight queries. Routes left out are listed.
- `deals --since-last` reports a deal once, then again after 7 days or when its
  fare falls at least 10%. `--quiet-when-empty` prints nothing when nothing is
  new, for `cron` or `launchd`.
- `viajante profile` and MCP `manage_profile` save your home airports, currency
  and default deal filters in a local file. Only `deals` reads it.
- Flight, flex and explore JSON carry `distance_km` and `price_per_km`, in the
  quote currency. Flight offers below the low end of Google's typical range also
  carry `below_typical_low_amount` and `below_typical_low_pct`.

## [1.8.2] - 2026-12-21

### Fixed

- The first search from an EU connection works again without Chromium. Google
  now opens with a cookie page that has buttons and no form, and every public
  flight and hotel search stopped there until a browser search had declined it.
  Viajante follows that page's own link for clients without JavaScript, rejects
  the optional cookies and continues. A batch of searches declines it once.
- A Google Hotels search stopped at the cookie page reports `blocked` instead of
  a layout change.

## [1.8.1] - 2026-12-21

### Added

- `hotels --sort distance` and MCP `sort="distance"` rank stays by distance from
  a named `near` point before truncation. Unknown distances come last.
- A round-trip offer with a complete outbound identity links to the return
  search for that outbound. The query keeps the original search link.
- `POSTHOG_PROJECT_TOKEN` sends MCP usage analytics to your own PostHog project.
  Without that variable nothing is sent.

### Changed

- The `hotels` command reads Google Hotels by default. `--compare-cancellation`
  and a `--min-rating` above 5 still use Booking.com, as do `trip` and the
  Python library.
- Google Hotels reads the public search page and checks the echoed stay,
  occupancy, filters and currency before it accepts a price.

- Round-trip date calendars read only the return pages that can change a day's
  row, and read them for several days at once. A live four-day MAD-NRT window
  sent 16 requests instead of 37 and returned the same fares. A window cut by a
  deadline or a provider block now keeps the cheapest package of each day in the
  current group, marked partial. Progress lines for those days arrive together.
- Flight and hotel pages are reduced while they download. A 31-day one-way
  window on real 4.5 MB pages peaks at 88 MB of memory instead of about 600 MB.
- `viajante-mcp` answers the handshake and the tool list without loading the MCP
  SDK. A session that calls no tool is ready in 23 ms instead of 316 ms and holds
  20 MB instead of 77 MB. The first tool call starts the full server. The recorded
  answers are in `mcp-catalog.json.z` in the state directory.
- The npm launcher replaces itself with `uvx` on macOS and Linux when Node supports
  `process.execve`, so no 40 MB Node process stays behind it.

### Fixed

- Booking, Google Flights and Skiplagged pages that show another stay, a blank
  route or another city are rejected instead of being read as results.
- Browser detail searches follow the shared pause and report a blocked or failed
  board as such.
- One MCP error names every invalid `routes` entry, not only the first.

## [1.8.0] - 2026-12-14

### Added

- Two new local MCP tools bring the catalogue to 24. `combine_flights`
  joins two to six previously returned one-way offer pools, checking
  connections in UTC. These are separate, unprotected tickets.
  `get_travel_memory` reads historical quotes saved by an explicit
  `watch_price` run with `remember_hours`. Check the observation and expiry
  times before using a snapshot.
- `get_guide(topic="choose")` lists one task per tool. Pass a tool name as
  `topic` for its argument template, variants, filters and related tools.
  Calling without arguments still returns the complete guide.
- `validate_itinerary` and `recheck_offer` accept a recent flight's
  `evidence_id` as a compact selector. Validation stays local. A recheck
  makes a fresh search when the flight identity is complete. Full inputs
  still work.
- `search_flights` supports `query_budget` and `adaptive_days` for bounded
  public one-way searches. Coverage identifies unsearched routes and dates.
- Flight and hotel searches accept `incremental=true` to return a result ID.
  Repeat the same query with `since_result` for JSON Patch or a full reply.
- `price_history` can select recorded drops against the previous observation
  or prior low in the same currency. Client setup pages now include
  installation checks and troubleshooting.

### Changed

- Input schemas describe units, accepted values and nested arguments.
  Unknown fields can return a `suggested_tool` when they fit one related
  tool. The caller decides whether to make another call.
- MCP replays share immutable search snapshots internally. Validation,
  claim checks, history reads and overlapping flight calendars reuse work.
  Listing saved watches can run during a search. Named runs still fetch
  fresh prices and record successful observations.
- Updated the browser extra to Playwright 1.65.2. If you use browser
  features, install its matching Chromium build in the same environment.

## [1.7.0] - 2026-11-26

### Added

- `search_flights` and `search_hotels` show their results in an MCP Apps view
  (`ui://viajante/results.html`) in clients that support it, such as Claude. Flights
  are boarding-pass cards with one trajectory per leg, the first three offers and a
  "Show N more" button, and the host's light or dark theme. Hotels are one list with a
  Google photo, name, class, rating and total price. The view shows what the provider
  returned, with no recommendation labels. Clients without MCP Apps get the same text
  and JSON as before.
- Google Hotels stays carry a `photos` key with the property's Google photo
  (`lh3.googleusercontent.com` only).
- `search_flights` asks Claude to load it up front (`anthropic/alwaysLoad`), so its
  view renders when many tools are connected.
- A public Google Flights page that fails the passenger occupancy check is kept in
  the local state dir (`google-last-markup-failure.html` and a note) so the markup
  change can be read. It never goes in the checkout and never changes the result.

### Changed

- Google Flights offer links use `/travel/flights/search?tfs=`, which opens the
  query's results. The old links opened the Flights home page. `booking_token` stays
  in the offer data but is no longer a link.
- An unknown argument names the closest declared parameter and, on tools that take
  routes, the route and round-trip grammar. The round-trip comma-date error names the
  `OUT:BACK` form.

### Fixed

- A throttled Explore no longer reports "no wrb.fr payload" when Google's
  status-13 body arrives after the first read. It shows the normal Google-block
  message.

## [1.6.0] - 2026-11-18

### Added

- `python -m viajante` runs the same CLI, for a sandbox or cloud agent where the
  `viajante` console script is not on PATH.
- `docs/clients.md`: how ChatGPT on the web reaches a local viajante through OpenAI's
  Secure MCP Tunnel (the landing page's ChatGPT message says the same), and a "No MCP:
  scripts" section for agents that only run Python. ChatGPT's own Python tool has no
  outbound network, so it cannot search.
- A 1024 px icon for the Claude Code plugin (`integrations/claude-code/.claude-plugin/icon.png`).

## [1.5.7] - 2026-11-16

### Fixed

- Failures and partial results say what happened and what to do next. A calendar
  with days that did not load is no longer a plain `ok`: it carries
  `completeness_note`, and the CLI marks those days `!` and prints the sentence
  above the summary. `empty_note` includes a next step, and the CLI prints that
  sentence instead of the raw code.
- The first Google pause says to wait 15-30 minutes and not to add airports.
  The provider code stays in diagnostics. The burst counter is saved beside the
  cooldown file, so separate CLI runs add up. The shared cooldown is still
  recorded on the third pause, as before.
- A city code such as LON on `search_flights` or `search_trip` names the airports
  and how many Google requests that is. On `search_dates` and `search_flex` it
  names the airports and asks for one. Currency inferred from a city code uses
  that city's country.
- Checked bags are refused in plain language. `--carry-on N` sets the cabin-bag
  total; bare `--carry-on` still means 1.
- Timeouts, rejected queries, and unreadable pages say what to do next.
  Unexpected MCP errors use the `{"error": {"code", "message"}}` body. The CLI
  prints one line for an unexpected error, and a traceback only with `--debug`
  or `VIAJANTE_DEBUG=1`.
- A burst of public-page status-13 error frames, or Explore catalog bodies with no
  `wrb.fr` payload, records the shared Google cooldown after 3 such signals inside
  2 minutes. The cooldown is the same 2-minute guess as a bare 429 (`heuristic_rpc_13`),
  with no `Retry-After` header. The call stops unsent calendar cells, expanded-airport
  queries and later date-window work, and the result carries `retry_after`, including
  a partial calendar. Later searches fail fast on that cooldown instead of calling
  Google again. The message says Google Flights is likely blocking this shared IP
  because viajante is running in a cloud-hosted agent or sandbox, names how long to
  wait, and says it works much better on your own computer: the ChatGPT or Claude
  desktop app with the viajante MCP (`npx -y @viajante/mcp`), or `pip install viajante`.
  One error frame stays a blocked cell with an unknown cause. A data-less
  RPC status 13 still records the cooldown on the first response and uses the same message.
- `search_trip` keeps `trip_total` when one airport of a nearby or metro group is
  unpriced but a sibling is priced. `recheck_offer` uppercases IATA codes, so
  `jfk` is no longer reported as a missing offer.
- A layover city label no longer proves a different airport ("London" proved LHR
  when the segments were LGW). A round-trip duration cap applies per leg, not to
  the summed duration. Rank dedupe keeps itineraries that differ by layover city
  or flight numbers.
- `validate_itinerary`: a round trip ends at its origin, a missing arrival time
  no longer hides a later overlap, NaN and infinity fail numeric bounds,
  `depart_after` and `arrive_before` apply to the trip's first and last segment,
  and an empty selection is unknown rather than a pass.
- A search with origins in different currencies and no `currency` is an input
  error instead of being shopped in the first origin's currency. Flight results
  with no rows carry `empty_reason` (`provider_empty` or `filtered_out`).
- Airport lookup ignores accents (Krakow finds Kraków). "Saint Louis" returns
  both Missouri and Senegal and proves neither.
- Skiplagged hotels: an English country name matches its ISO code, a homonym
  slug (`paris-texas`) is not accepted for `Paris, FR`, accented and aliased
  city names resolve, and a named state separates same-country homonyms. A
  hidden-city leg with no attributes stays unknown.
- The CLI prints `empty_reason`, `scope_bound`, `page_errors` and
  `price_insight_error`, so a bounded or partial result no longer looks complete.
  Duration, departure and arrival sorts no longer print a summed `Best pair`.
- `nearby_dates` failures and empty days reach the envelope. `verify_answer`
  no longer accepts `$` and `¥` amounts in any currency.
- A deadline during a detail probe or an Explore navigation is `deadline`, not
  `markup_drift` or `fetch_failed`. A rate limit on the first split-ticket leg
  stops the second search; split legs keep `less_emissions` and
  `hide_separate_tickets`.
- A round-trip package no longer shows one leg's flight numbers as the whole
  package. Shopping card flight numbers cover every journey segment.
- The Windows npm `viajante` bin runs the CLI, not the MCP server.
- A deadline that lands inside a batched one-way fetch is final: every query is
  `deadline` and nothing is resent. It used to fall into the per-query loop.
- `search_split_tickets` takes `deadline_seconds`, like the other long searches.
- The price-history reader treats only a missing log as empty. An unreadable log
  is an error everywhere, not just in append and `--clear`. `history --limit`
  below 1 is an input error instead of printing the whole series, and a failed
  `--clear` no longer prints a filesystem path.
- When every matched Skiplagged hotel is priced in a currency other than USD, the
  result is `currency_mismatch`, not `markup_drift`.
- A cancel that lands after a result reached the evidence ledger removes it again.
- An HTTP-date `Retry-After` sets the cooldown instead of being ignored. A price
  insight that fails to decode is `markup_drift`, not "no insight".

### Changed

- The landing page asks Web or Desktop app before copying the Claude or ChatGPT
  install message.

### MCP clients

- Claude Desktop extension: `mcpb/` is a uv bundle that installs the pinned PyPI release,
  built after PyPI by the publish workflow and attached to the GitHub release as
  `viajante.mcpb`. CI validates and packs it with the official MCPB CLI.
- Claude Code plugin and marketplace (`/plugin marketplace add felipebasurto/viajante`):
  the MCP server and the skill in one install. Validated with `claude plugin validate`.
- `docs/clients.md`: install snippets for Codex, Gemini CLI, VS Code, Zed, Goose and
  OpenCode, each checked against the client's own docs, and the landing picker gets a
  "terminal or editor" choice with the same commands.
- `Dockerfile` for container-based clients and the Docker MCP Catalog. CI builds it and
  runs the stdio smoke against the image.
- `docs/composition.md`: recipes for pairing with calendar, spreadsheet and currency servers.
  Nothing new is built into viajante for them.
- `scripts/check-release.py` also pins the extension and the plugin to the tag.

### Errors

- A public Google page that fails as `markup_drift`, `rejected` or `no_results` now
  carries `diagnostics` (endpoint host and path, HTTP status, `request_sent`,
  `attempts`), and its message names the route and dates it was for. The endpoint
  never includes query parameters.
- Input errors repeat the value they refused: depart windows and clocks, airline and
  alliance lists (with an example), date windows (both dates), `--near`, `--flex`,
  `--days`, `nights`, `nearby_days`, `deadline_seconds`, and returns before departure.
- `selection_id` errors say whether the id is unknown (never returned or pushed out of
  the last 20 searches) or belongs to another kind of result, and what to run again.
- Booking page failures name the page (host and path, no query string) and how many
  cards were seen, and say availability is unknown.

### Tooling

- The offline suite freezes `date.today()` at 2026-11-01 (`tests/_isolate.py`), so
  fixtures with fixed dates stop rotting as the calendar moves.
- Publishing is gated: `scripts/check-release.py` checks that the tag matches
  `pyproject.toml`, `uv.lock`, the npm package, `server.json` and the hermes pins,
  and the `verify` job must pass before `build`, PyPI, npm and the MCP registry.
- GitHub Actions are pinned by commit SHA, `mcp-publisher` is pinned and checked
  against a sha256, and Dependabot keeps both current.
- `mypy` runs in CI over the whole package (the package ships `py.typed`).
- Removed the stray `MAD-BCN.json` from the repo root.

## [1.5.6] - 2026-11-08

### Fixed

- `watch_price` bypasses the MCP replay cache for a fresh observation on every run,
  including repeated calls in the same server process. Search preparation, the one-search
  lock, cancellation and provider cooldowns still apply.
- Booking keeps successfully parsed property cards when other attempted cards fail,
  with `cards_unparsed`, `seen` and `parsed` diagnostics and a partial result envelope.
  A page where every attempted card fails remains a parsing failure.
- Busy MCP searches are classified by a typed `search_in_progress` error instead of
  matching an exception message.
- A flight or round-trip batch that fails after its requests went out no longer sends every
  query again one by one. Each trip keeps the answer it already received; a trip without one
  carries the batch's failure.
- A date window stops sending requests after a provider block. The remaining days are
  `Not sent.` rows, not new requests.
- `search_flex` reports a provider block anywhere in its window as the error, instead of the
  error of whichever day failed first.
- A named `Retry-After` replaces a running Google cooldown only when it ends later. A guessed
  429 that arrives during a cooldown no longer extends or shortens it.
- A failed Chromium start no longer leaves its Playwright driver running.
- The shared Chrome sweep client cannot be returned as `None` when a reset races with it.
- The replay cache is guarded by a lock, so MCP worker threads do not read or evict entries
  unsafely.

### Changed

- A named layover or duration filter drops an offer whose layover or duration is unknown. An
  unknown value cannot prove a match. Round-trip package filters check each leg's own
  evidence for clock windows, duration, stops and overnight stays.
- The source distribution includes the changelog, agent reference, usage and architecture
  docs. PyPI metadata links to the changelog.
- The CLI and MCP server defer stdlib imports until the paths that use them.
- Search preparation is shared by execution and saved-watch validation. Retry handling is
  shared across flights, hotels and room rates. Recommendation and split-ticket output
  types live with their domain models; the public JSON keys are unchanged.
- `FetchBackend` no longer lists the unused `sweep_then_detail` literal.
- The MCP guide and server instructions say to wait when `rate_limited` is true, and to
  include `retry_after` when it is known.
- The usage doc says `--proxy` applies to browser detail, as well as flights, dates, flex and
  explore.

## [1.5.5] - 2026-11-05

### Fixed

- Public-page passenger counts are read from the occupancy control's `aria-valuenow`.
  Google's control now puts a phrase in the aria-live region; the labelled element's
  `aria-valuenow` is the count. Older pages that only have the bare number in aria-live
  still match.

### Changed

- The weekly canary runs two searches (a JFK-LHR one-way and a Google hotels search), not
  three. From the CI runner's IP Google answered the round trip's return pages with error
  status 13 on both dispatched runs, so that case could only be red, and a canary that is
  always red gets ignored. A round-trip layout change is therefore not covered by it.
- The canary opens its `markup-drift` issue only for a failure that is not a block. A
  `blocked` case (a shared runner IP) still fails the run, so it notifies, but it proves
  nothing about the layout.

## [1.5.4] - 2026-11-04

### Added

- Flight segments from the public page carry `operated_by` (the operating carrier's own
  text, such as "Republic Airways as American Eagle", present only when it differs from the
  marketing carrier) and `duration_minutes` (the segment alone). Both were returned by
  Google and unread; checked against live JFK-BOS and MAD-BCN pages. Detail cards carry
  neither, and a missing fact stays absent.
- A weekly live canary (`.github/workflows/canary.yml`, `scripts/canary.py`) runs three real
  searches (JFK-LHR one-way and round trip, a Google hotels search), uploads the reports,
  and opens or updates one `markup-drift` issue when any is not a priced success. It is
  separate from `test.yml`, never retries, and cannot fail a pull request.

### Fixed

- A public results frame with null itinerary slots is `provider_empty` only when it carries
  the route's price bounds. Without them the page did not load its results (`AGP-JNB` on
  2027-02-12: the sweep said `provider_empty` while `--fetch detail` listed eight
  itineraries), so it is `markup_drift` with "availability is not disproved" and the
  caller re-runs with explicit `--fetch detail`. A query the filters emptied still carries
  the bounds and stays `provider_empty`.
- `deadline_seconds` bounds the browser waits of `--fetch detail`. A multi-city detail
  search with `deadline_seconds=30` returned after 62.7 s because each Playwright wait kept
  its fixed 60 s or 20 s timeout; it now returns the `deadline` partial at 30.1 s. The same
  search, uncut, takes about 77 s, so an MCP client timeout below that needs a lower
  `deadline_seconds`.

## [1.5.3] - 2026-11-04

### Added

- `search_explore` accepts a metro origin (MIL, NYC, and the rest of the owned
  table). It runs one explore per member airport, sequentially, keeps the
  cheapest fare per destination, records `origin_airport`, and stops when a
  search is rate-limited. `--nearby` with a metro code is an error.
- A public flight page that parses some itinerary cards and skips others keeps the
  parsed rows and marks that query `partial` with `cards_unparsed` (`seen` and
  `parsed` in its `page_errors`). A page where every card fails stays
  `markup_drift`. Route matching and local filters are not unparsed cards.

### Changed

- `top` above 30 on `search_explore` is clamped to 30 and named in `warnings`. It
  is no longer rejected.
- A `month` explore still shops only the start date. An empty shop that day
  is `not_loaded` with `shopped_date`, not `no_results`. The envelope does
  not say `provider_empty` for the month. A one-day shop that returns no
  cards stays `provider_empty`.

### Fixed

- A public results page whose ds:1 data is the provider's error frame
  (`[status, null, [[...ErrorResponse...]]]`, seen under burst day shops) is now
  classified as a provider block with the frame status in diagnostics, not as
  `markup_drift`. The frame neither proves nor disproves availability, and the
  batch no longer spends its one replay on it. Once a provider block is seen in a
  batch, the whole-batch replay is suppressed: no new requests are issued for
  that batch (requests already in flight may still finish). Batches whose only
  failures are transport errors still replay once. Dates, flex, explore pricing and
  split legs surface these days as `blocked` with the "cause is unknown;
  availability is not disproved" message, matching the RPC transport's
  status-13 handling.
- `search_explore` treats `net::ERR_CONNECTION_CLOSED` and other Chromium
  `net::ERR_*` failures as a transport error. The Explore page load is retried
  once, the same rule as a public-page GET, and the envelope is `failed` /
  `fetch_failed`. A consent, sorry, or other block page is still `blocked`.
- An Explore catalog response with no `wrb.fr` payload is `markup_drift` unless that
  page is a block. `wrb.fr` rows are read even when they are not the first row
  of a chunk, and a payload that is already a list is read as the same catalog.
- An Explore catalog that lists destination cards but no priced rows is
  `markup_drift`, not `provider_empty`. A catalog with no cards stays empty.
- Price history keeps flight searches apart when they differ in `depart_before`,
  `arrive_after`, `less_emissions`, or `hide_separate_tickets`. Searches that
  leave them unset keep their existing query key. Rows recorded before this
  release cannot be split after the fact.
- `compare_awards` no longer says "award evidence is required" when `evidence`
  was supplied with a non-string type; the message now names the four valid
  string values.
- `validate_itinerary`'s evidence failure names the offending legs and their
  statuses instead of a bare "an error or missing result was selected".

### Known limits

- A public results page can answer with a frame that has no itinerary slots for a
  route and date whose results the browser page loads separately (`AGP-JNB` on
  2027-02-12: sweep `provider_empty`, `--fetch detail` lists eight itineraries). The
  frame is identical to one for a query with no flights, so the sweep cannot tell
  them apart. Re-run an empty result that matters with explicit `--fetch detail`.

## [1.5.2] - 2026-10-19

### Added

- Hermes Agent: `integrations/hermes/` is a Portable Agent Plugins v1 package (stdio MCP server pinned to this release, plus a short skill). The landing page and the MCP skill carry the `hermes mcp add` line.
- `flights` and MCP `search_flights` include a nearby-date price grid.
  `--nearby-days` / `nearby_days` is opt-in (default `0`, off). Each one-way
  or round-trip query gains `nearby_dates`: the cheapest owned fare per day for
  ±N around the requested date, `delta` against that date, and `cheapest: true`
  on the lowest priced day. Round trips shift the outbound and return together
  and keep the trip length. The grid reuses the public date calendar (one batched
  window per query). Multi-city queries omit it. An unpriced day is not "no
  flights". The grid does not change `offers`.
- Flight results include `price_insight` from the public Google Flights page
  already fetched (`level`, `lowest`, `typical_range`, `page_label`). `level`
  is Google's label (`low`, `typical`, or `high`) for the current price against
  its typical range. Viajante quotes that label and does not say the price will
  drop. A missing insight is null. When the heading and the page data disagree,
  `price_insight` is null and `price_insight_error` is `markup_drift`; the
  search still succeeds. `--price-history` (MCP `include_price_history`, default
  off) adds the page's price history. `watch_price` includes the current run's
  `price_insight`.

## [1.5.1] - 2026-10-19

### Added

- `viajante feedback` opens a prefilled GitHub issue with the Viajante version,
  Python version, and platform. Viajante sends nothing itself; `--no-browser`
  prints the link only.
- One-way `flights` takes `--depart-before HH:MM`, `--arrive-after HH:MM`,
  `--less-emissions`, and `--hide-separate-tickets` (MCP `search_flights`:
  `depart_before`, `arrive_after`, `less_emissions`, `hide_separate_tickets`).
  Fetch `auto` and `sweep` send the clock bounds, `max_duration`, `max_layover`,
  the price cap, and the two options to Google's page. The page must echo each
  one; a missing or tighter echo is `markup_drift`. The local filter still runs on
  every row. Each query's JSON carries `google_filters` with the bounds sent. A
  price cap below Google's cheapest fare ends as `no_results` for the query as
  sent, because Google then lists the flights unpriced.
- `--exclude-basic-economy` is refused on every path: the public page echoes no
  basic-economy filter, so viajante cannot prove it applied.

### Changed

- Detail searches click Reject only on Google's consent banner. The Accept
  selectors are gone.
- A results page that finishes loading with no results grid and no empty state is
  `markup_drift` after a 20 s probe, not a 60 s timeout retried three times.
- The Google cooldown after a 429 is a fixed 2 minutes, or the named `Retry-After`
  up to 30 minutes. It no longer doubles on each repeat limit.
- Public Google Flights results pages are parsed into one HTML tree per fetch,
  not two or three, and the ds:1 data is decoded once. On a real 5.3 MB results
  page, 31 parses took 1.5 s of CPU before and 0.6 s now (median of 5 runs, the
  same 113 cards). A live search spends most of its time on the network, so the end-to-end
  gain is much smaller. The block check runs once per response, not once per caller.

### Fixed

- `verify_answer` no longer passes an invented amount near zero. A zero money field
  (an unnamed baggage buffer) owned any claim up to 1, and recommendation score maps
  (`breakdown`, `weights`) were read as amounts in the quote currency.
- `--help` examples use future dates and no longer show `--bags`, which the
  public page refuses.
- The README, usage guide, and `llms.txt` no longer say `--bags` asks Google to
  price checked bags. Only `--carry-on` rides the request.
- Four CLI tests used a departure date that is now in the past.
- The MCP `initialize` response reports the viajante version; it was blank.

## [1.5.0] - 2026-10-08

### Changed

- **Breaking (flight `recommendation`, schema 2):** shortlist entries point to
  their offer by `evidence_id` and `google_flights_url`; the full `offer` is
  embedded only when it is not in `offers` (a relaxed pick). `relaxation_order`
  and `scoring` are gone, and `weights` appears only when prices could not be
  compared. Labels are role names: `top_score`, `lowest_price`, `shortest`
  (plus `_distinct` forms), `alternative`. Highlights restate returned fields
  and no longer compare ("Lowest fare among N compared" is removed). A one-way
  result with eight offers is about 23% smaller.
- **Round-trip packages:** `stops_count`, `stops`, `duration` and
  `duration_hours` now describe the whole trip (worst leg's stops, summed leg
  time), `null` when a leg is unknown. They used to describe the outbound only.
  `layover_city` and `layover_hours` are `null`; per-journey layovers are in
  `legs[].layovers`.
- **Speed:** packaged round trips read their return pages in one concurrent
  batch (about twice as fast); public-page `ds:1` extraction is about 6x faster
  on a large page; MCP `tools/list` is about 29% smaller.
- **Consent:** a declined Google consent is kept between CLI calls (only the
  `SOCS` cookie, 30 days, never an accepted consent), so a new process skips
  the consent round trip (3 requests to 1 in one live check on 2026-10-08).
- **MCP SDK 2.x:** the server runs on `MCPServer` and needs `mcp>=2.3.0`.
  Transport settings go to `run()`. A failed tool is a result with `is_error`.
- **Split tickets** take the same clock, duration, layover, via, overnight, and
  airport filters as one-way search, judged per ticket and hub connection.
- **Skiplagged:** the parser reads the shape the provider actually returns,
  checked against captured responses in `tests/fixtures/skiplagged/`.
  `hidden_city` is `null` when Skiplagged sends no `attributes`.
- Cooldown records name the viajante version and endpoint that wrote them.
- MCP responses carry one-hour freshness hints (`ttl_ms`) on the catalog,
  resources, and `server/discover`. Progress is reported when the request has a
  `progressToken`.
- Locked dependencies upgraded (`mcp` 2.3.0, `playwright` 1.63.0, `pydantic`
  2.14.0, `curl-cffi` 0.16.3, and others).
- `flights.py` and `models.py` are split into smaller modules; `viajante.models`
  still exports every name and JSON is unchanged. MCP parameters are declared
  once in `mcp_handlers.py`.

### Fixed

- **Empty vs failed:** a nonstop search that returns a results page with no
  itineraries is `no_results` / `provider_empty`, not `markup_drift`. A search
  deadline is never retried as a fetch failure.
- **Hotels:** Booking's free-cancellation filter sends `fc=2` (it sent `oos=1`).
  A failed widening page is recorded in `page_errors`. A price in another ISO
  code is not relabelled; when every card does so the query is
  `currency_mismatch`. `get_hotel_details` answers inconclusively when a room
  city cannot be proven. A negated free-cancellation phrase after the words
  ("free cancellation not available") is unknown; 1.4.7 read it as free.
- **Filters:** `min_layover` checks every connection. `no_overnight` /
  `require_overnight` `any` applies to hub splits. Mixed round-trip splits
  filter before choosing the cheapest pair. Round-trip packages keep both legs'
  carriers, so an excluded return carrier drops the package.
- **Prices and parsing:** `parse_price` reads a trailing ISO code (KWD and BHD
  were 1000x too high). Non-finite stay totals and award inputs are rejected.
  Award cents-per-point refuses taxes above the cash price. Curaçao, Sint
  Maarten, and Panama origins no longer infer a currency.
- **Dates and flex:** `search_dates` and flex `typical`, `vs_typical`, and the
  summary use every day's cheapest eligible fare before any buffer.
  `sort="price"` shows each day's cheapest fare. `explore --month` for the
  current month starts today.
- **Providers:** `Retry-After` is finite and capped at 30 minutes. Google's
  consent page is dismissed every time it appears. A timed-out batch keeps the
  pages that arrived. The detail path stops after a block. Skiplagged errors
  are rejected once, not retried; hidden-city refuses more than 9 adults.
- **MCP:** handler argument errors carry the `Error executing tool <name>:`
  prefix. `watch_price` validation no longer replays a cached search. Progress
  into a phase with a smaller total is no longer dropped.

### Removed

- The unreachable unsigned RPC transport, the legacy RPC calendar and automatic
  typical lookup, unused carrier helpers, and the never-set offer
  `cheapest_date` / `cheapest` fields.
- The sweep-to-detail fallback for empty or failed flight queries.

## [1.4.7] - 2026-10-08

### Changed

- Round-trip date sweeps (`search_dates`, and `search_flex` with a stay) are much
  faster: days run in groups of the sweep concurrency (8, or 2 with
  `VIAJANTE_SWEEP_MODE=conservative`). A 31-day window takes about 35 request
  rounds instead of 279.
- A transport error or HTTP 5xx during a date sweep is retried once instead of
  stopping the window. A 429 still stops the rest and applies the cooldown.
- MCP progress for date sweeps reports a day only after it finished.
- `@viajante/mcp` starts the server with the browser extra so `search_explore`
  works. Install Chromium once with
  `uvx --from 'viajante[mcp,browser]==<version>' playwright install chromium`.

### Added

- The MCP guide tells assistants to pass `deadline_seconds` on long sweeps.
- The missing-Chromium hint names the exact install command.

## [1.4.6] - 2026-10-07

### Changed

- `auto` and `sweep` read Google's public results page. Browser detail is
  explicit and never a fallback.
- Packaged round trips inspect at most eight outbound candidates and keep the
  provider's package total. Ordinary searches do no hidden 31-day lookup.

### Added

- `VIAJANTE_SWEEP_MODE=standard|conservative` sets sweep concurrency (8 or 2).
- Provider-block diagnostics: endpoint host and path, HTTP or RPC status, sent
  state, attempts, cooldown basis. A raw status 13 does not identify a cause.
- Public-page sweep sends `--carry-on`, `--airlines`, `--exclude-airlines`, and
  `--alliance`, and fails the read unless the page echoes each filter. Airline
  exclusion is also enforced locally.
- `--trip multi --fetch detail` for multi-city in the browser (not yet verified
  live).
- `explore` reads the catalog request Google's public Explore page makes in
  Chromium, checking its origin and date echo.

### Fixed

- Explore keeps HTTP 429 and `Retry-After`, detects status 13 in every row, stops
  pending searches after a block, and honours cancellation and deadlines.
- Airline filters match owned codes exactly (including codeshares); name aliases
  are a fallback only when codes are absent.
- Multi-city reselection rejects ambiguous or incomplete identities. Empty pages
  still require the alliance catalog echo.

### Known limitations

- The public sweep refuses checked bags, a zero carry-on, alliance exclusion, and
  multi-city before any request. Detail refuses every bag and carrier filter.
- Explore needs Chromium, one adult, economy, and often returned status 13.
- Round-trip results cover at most eight outbound candidates.

## [1.4.5] - 2026-10-07

### Added

- **MCP control:** `notifications/progress` with a client `progressToken`; real
  cancellation that stops between queries, retries, and sleeps, frees the search
  lock, and is never cached, recorded, or written as a cooldown; optional
  `deadline_seconds` (and `VIAJANTE_MCP_DEADLINE_SECONDS`) that returns a
  partial result with unfinished queries marked `deadline`, never empty.
- **Result envelope:** every MCP tool except `lookup_airports` returns one typed
  envelope (`status`, `completeness`, `empty_reason`, `error_code`,
  `retry_after`, `observed_at`), published as `outputSchema`. Only
  `provider_empty` means "none found". Rate-limit errors carry `retry_after`.
- **Split tickets (opt-in):** `viajante flights --split-tickets` and
  `search_split_tickets` build separately ticketed itineraries from real one-way
  quotes, through hubs (`--split-via`, up to 5) or as mixed one-ways for a round
  trip. Every itinerary says `split_ticket: true` and
  `connection_protected: false`. Totals are summed only in one shared currency,
  and hub timing is proven in UTC or left unproven. Searches are capped,
  sequential, and stop at a cooldown.
- **Recommendation:** flight results gain an additive `recommendation` per
  successful query: one pick plus up to three genuinely different options with
  highlights and trade-offs written only from returned fields. It respects named
  requirements, reports any it relaxes in `relaxed_requirements`, scores
  deterministically, and never price-compares across currencies.
- **Re-check:** `viajante recheck-offer` and `recheck_offer` run one fresh search
  (never the replay cache) and match by flight numbers and departure times.
  Outcomes: `same_price`, `price_changed`, `multiple_matches`,
  `incomplete_identity`, `not_found`, `substituted`, `check_failed`. A failed
  check never means the offer is gone.
- **Hotels:** `get_hotel_details` reads an offer this process returned, with an
  optional separate Skiplagged room quote.
- **Time:** segments carry `arrival_date` and IANA zones; `validate_itinerary`
  checks `arrival_deadline`, `chronological`, and stay length.
- **Metro codes** (`LON`, `NYC`, `PAR`, `TYO`, ...) on one-way and round-trip
  routes, capped at 18 queries per call.
- **Price history (opt-in):** `VIAJANTE_PRICE_HISTORY=1` logs real priced
  results; `viajante history` and `price_history` read one query in one
  currency, with no forecast or conversion. `viajante watch` and `watch_price`
  re-run a saved search on demand. Files are written under a lock and read
  strictly; an unreadable log is never treated as empty.
- **Transport and docs:** opt-in loopback Streamable HTTP
  (`--transport streamable-http`), the `viajante://guide` resource and
  `get_guide`, tool titles and annotations, a stable `invalid_parameter` error
  body, and a stdio MCP smoke test in CI.

### Changed

- MCP text results are compact JSON (a 3-route result shrinks by about a third).
- A deadline is a `timeout` in the envelope. The server instructions are shorter
  and point to the guide.
- A missing or unpriced calendar day is `not_loaded`, never `provider_empty`.
- A transport failure is `fetch_failed` (or `timeout`), no longer a 429.

### Fixed

- Re-check queries must match the original route and dates before any request.
- Cancelled responses cannot write cooldowns or enter history, evidence, or cache.
- Hotel room lookup rejects a different provider city or property; names keep
  non-Latin text and resolve aliases such as Lisboa and Ciudad de México.
- Google Hotels keeps its primary cards when an additional page fails and
  reports it in `page_errors` as partial.
- Offline tests are deterministic.

## [1.4.1] - 2026-10-05

### Added

- Hotel schema 2 adds `lodging_evidence_conflict` for explicit room vs entire-unit
  contradictions; the CLI prints the conflicting labels.

### Fixed

- A conflicting room title no longer proves an entire home; kind and property type
  stay unknown. Entire-house chips are recognized.
- Itinerary validation covers return and multi-city dates and leaves missing
  evidence unknown. Packaged filters run after the next journey is attached.
- Trip totals keep separate dated journeys; answer verification binds each amount
  to its currency.
- New detail searches respect Google's machine-wide cooldown. Skiplagged 429s
  record cooldowns.
- MCP cancellation keeps the process busy until its worker finishes.
- PyJWT is updated to 2.15.1 for the dependency audit.

### Changed

- The 15 async MCP adapters only forward parameters; signatures and results are
  unchanged. Unused parser helpers and the internal urllib opener path are
  removed.

## [1.4.0] - 2026-10-05

### Added

- Hotel `max_distance_km` / `--max-distance-km` (needs a named `near` point).
- CLI `--version` and MCP `get_runtime_info` report the executing version. Hotel
  schema 2 adds `viajante_version`, `link_context`, and `applied.url_context`.

### Fixed

- Google Hotels links use owned entity IDs and keep dates, adults, rooms, and
  currency.
- Property descriptions no longer prove the quoted unit's kind, capacity, or
  cancellation. Known party mismatches are excluded; unknown occupancy stays
  unverified.

## [1.3.1] - 2026-10-02

### Fixed

- The npm package includes `mcpName`, needed to register with the MCP Registry.
- Release publishing can resume npm and the MCP Registry from an existing tag
  without republishing PyPI.

## [1.3.0] - 2026-10-02

### Added

- `search_hotels` takes up to 8 `stays` and returns a `property_matrix` (never
  ranked; null means absent from that stay's offers, not unavailable).
- Hotel `near` (`--near LAT,LNG`) adds straight-line `distance_km`.
- Google Hotels evidence: `sleeps`, `place_types`, `class_label`, `priced_adults`,
  `resolved_place`, `place_bounds`, coordinates, and `review_count`.
- Opt-in hotel source `skiplagged` (USD only, never mixed with other sources) and
  `search_hotel_rooms` / `viajante hotel-rooms` for room rates.
- Offline `plan_stay_blocks` and `split_stay_costs`; `verify_answer`.
- Google rate-limit cooldown (2 minutes doubling to 30, or `Retry-After`) with
  `rate_limited: true`; identical MCP searches replay for 5 minutes.
- `docs/architecture.md`.

### Changed

- `--fetch auto` uses sweep for round-trip and multi-city. Explore prices every
  shortlisted destination in one round trip.
- `viajante points` is the transfer lookup only; cents-per-point is `awards`.
- Internal signatures no longer default `currency` to EUR.

### Removed

- The natural-language planner and the graded prompt battery (`bench --prompts`,
  `--holdout`, `--timeit-sweep`, `tests/prompts/`, LLM judge). `get_flights`
  rejects prose with `ValueError`.
- The looping-agent docs (`program.md`, `bench-history.md`, `docs/archive/`).

### Fixed

- A data-less status 13 is `blocked` and records the same cooldown as a 429 for
  direct sessions. Skiplagged 429 is `blocked` without retries and has its own
  cooldown file.
- Detail fetch fails fast on `google.com/sorry`.
- `search_dates` round trips use owned outbound and return pairs.
- A hidden-city `currency` that matches no card is `currency_mismatch`.
- `validate_itinerary` never reports `feasible=true` without owned provenance.

### Known limitations

- Skiplagged quotes are USD and never converted; its `occupancy_limit` does not
  prove a group fits across rooms, and it cannot filter free cancellation.
- A Google hostel price may be a dormitory bed.
- A data-less status 13 may have another cause; the guessed cooldown can pause
  Google searches for 2 minutes.

## [1.2.1] - 2026-09-11

### Added

- npm package `@viajante/mcp`: `npx -y @viajante/mcp` runs `uvx` against the
  matching PyPI version.

## [1.2.0] - 2026-09-11

### Added

- `viajante hidden-city` and `search_hidden_city` (Skiplagged, never mixed with
  Google).
- `viajante awards`, `viajante points`, `compare_awards`, `lookup_transfers`:
  local award vs cash math and a transfer table, with no live seats.

### Fixed

- Hidden-city `--top` keeps the cheapest owned fares. The Skiplagged MCP handshake
  reuses its session.

### Changed

- After a named-route `search_flights`, an agent may run `search_hidden_city`
  once, sequentially, and never when bags were named.

## [1.1.2] - 2026-09-10

### Fixed

- A second MCP search in the same process fails at once instead of queueing
  until a client timeout.
- `search_flex` parse misses are `markup_drift`; very short unknown HTML is
  `blocked`.
- `lookup_airports` maps Lisboa (LIS), Ciudad de México (MEX), and adds CTS.
- The EU consent interstitial is completed so EU IPs are not treated as blocked.

## [1.0.0] - 2026-09-09

First public release.

[Unreleased]: https://github.com/felipebasurto/viajante/compare/v1.9.0...main
[1.9.0]: https://github.com/felipebasurto/viajante/compare/v1.8.2...v1.9.0
[1.8.2]: https://github.com/felipebasurto/viajante/compare/v1.8.1...v1.8.2
[1.8.1]: https://github.com/felipebasurto/viajante/compare/v1.8.0...v1.8.1
[1.8.0]: https://github.com/felipebasurto/viajante/compare/v1.7.0...v1.8.0
[1.7.0]: https://github.com/felipebasurto/viajante/compare/v1.6.0...v1.7.0
[1.6.0]: https://github.com/felipebasurto/viajante/compare/v1.5.7...v1.6.0
[1.5.7]: https://github.com/felipebasurto/viajante/compare/v1.5.6...v1.5.7
[1.5.6]: https://github.com/felipebasurto/viajante/compare/v1.5.5...v1.5.6
[1.5.5]: https://github.com/felipebasurto/viajante/compare/v1.5.4...v1.5.5
[1.5.4]: https://github.com/felipebasurto/viajante/compare/v1.5.3...v1.5.4
[1.5.3]: https://github.com/felipebasurto/viajante/compare/v1.5.2...v1.5.3
[1.5.2]: https://github.com/felipebasurto/viajante/compare/v1.5.1...v1.5.2
[1.5.1]: https://github.com/felipebasurto/viajante/compare/v1.5.0...v1.5.1
[1.5.0]: https://github.com/felipebasurto/viajante/compare/v1.4.7...v1.5.0
[1.4.7]: https://github.com/felipebasurto/viajante/compare/v1.4.6...v1.4.7
[1.4.6]: https://github.com/felipebasurto/viajante/compare/v1.4.5...v1.4.6
[1.4.5]: https://github.com/felipebasurto/viajante/compare/v1.4.1...v1.4.5
[1.4.1]: https://github.com/felipebasurto/viajante/compare/v1.4.0...v1.4.1
[1.4.0]: https://github.com/felipebasurto/viajante/releases/tag/v1.4.0
[1.3.1]: https://github.com/felipebasurto/viajante/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/felipebasurto/viajante/compare/v1.2.1...v1.3.0
[1.2.1]: https://github.com/felipebasurto/viajante/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/felipebasurto/viajante/compare/v1.1.2...v1.2.0
[1.1.2]: https://github.com/felipebasurto/viajante/compare/v1.0.0...v1.1.2
[1.0.0]: https://github.com/felipebasurto/viajante/releases/tag/v1.0.0
