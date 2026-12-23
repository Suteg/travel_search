"""CLI for the saved home-airport profile and the deal search (parsers and runners)."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any, Mapping

from viajante.deals import DEFAULT_QUERY_BUDGET, DEFAULT_SEEN_DAYS, search_deals
from viajante.history import ENV_RECORD
from viajante.models_common import MAX_STOPS_CHOICES
from viajante.profile import PROFILE_FIELDS, read_profile, update_profile
from viajante.storage import write_json_atomic

PROFILE_EXAMPLES = """\
Examples:
  viajante profile --home JFK,EWR --currency USD
  viajante profile --home LHR --currency GBP --min-distance-km 3000 --max-price-per-km 0.05
  viajante profile
  viajante profile --clear max_price_per_km
  viajante profile --clear all

Only `viajante deals` reads the profile. Every other command still needs its origin.
"""

DEALS_EXAMPLES = f"""\
Examples:
  viajante deals --origin JFK --min-distance-km 3000
  viajante deals --nights 7 --max-price-per-km 0.05
  viajante deals --no-explore --rss https://example.com/deals.xml
  viajante deals --since-last --quiet-when-empty --json

Without --start it searches the first day of the second month ahead. Explore needs the
browser extra. --min-drop-pct needs earlier observations: export {ENV_RECORD}=1.
viajante has no scheduler and sends no notifications. Run this from your own cron or
launchd, no more than a few times a day.
"""


def _list(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _add_saved_filters(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--currency", default=None, help="ISO 4217 quote currency")
    parser.add_argument("--max-stops", type=int, choices=MAX_STOPS_CHOICES, default=None)
    parser.add_argument(
        "--min-distance-km", type=float, default=None, help="One-way great-circle distance"
    )
    parser.add_argument(
        "--exclude-regions", type=_list, default=None, help="Comma-separated regions"
    )
    parser.add_argument(
        "--max-price-per-km", type=float, default=None, help="Fare over the km of every leg"
    )
    parser.add_argument(
        "--min-below-typical-pct",
        type=float,
        default=None,
        help="Percent below the low end of Google's typical range",
    )


def add_parsers(sub: Any) -> None:
    profile = sub.add_parser(
        "profile",
        help="Save the home airports and filters that `deals` uses (local)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=PROFILE_EXAMPLES,
    )
    profile.add_argument(
        "--home", type=_list, default=None, metavar="IATA[,IATA...]", help="Airport or metro codes"
    )
    _add_saved_filters(profile)
    profile.add_argument(
        "--clear", action="append", default=[], choices=(*PROFILE_FIELDS, "all"), metavar="FIELD"
    )
    profile.add_argument("--json", action="store_true", help="Print the saved profile as JSON")

    deals = sub.add_parser(
        "deals",
        help="Find fares from home, check each one live, and report only new ones",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=DEALS_EXAMPLES,
    )
    deals.add_argument(
        "--origin",
        type=_list,
        default=None,
        metavar="IATA[,IATA...]",
        help="Default: the saved home airports",
    )
    deals.add_argument("--start", type=date.fromisoformat, default=None, metavar="YYYY-MM-DD")
    deals.add_argument("--days", type=int, default=1, help="Departure days checked per route")
    deals.add_argument("--nights", type=int, default=None, help="Round trips of this stay length")
    deals.add_argument("--explore", action=argparse.BooleanOptionalAction, default=True)
    deals.add_argument(
        "--rss", action="append", default=[], metavar="URL", help="Public RSS or Atom feed"
    )
    deals.add_argument(
        "--verify",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Check Explore fares again; feed routes are always checked",
    )
    _add_saved_filters(deals)
    deals.add_argument("--max-price", type=float, default=None)
    deals.add_argument(
        "--min-drop-pct", type=float, default=None, help="Percent below the recorded prior low"
    )
    deals.add_argument(
        "--query-budget",
        type=int,
        default=DEFAULT_QUERY_BUDGET,
        help=f"Flight queries, 1 to 31 (default {DEFAULT_QUERY_BUDGET})",
    )
    deals.add_argument("--since-last", action="store_true", help="Leave out deals already reported")
    deals.add_argument(
        "--seen-days",
        type=int,
        default=DEFAULT_SEEN_DAYS,
        help=f"Days a reported deal stays out (default {DEFAULT_SEEN_DAYS})",
    )
    deals.add_argument("--dry-run", action="store_true", help="Do not record deals as reported")
    deals.add_argument("--json", action="store_true", help="Print the result as JSON")
    deals.add_argument(
        "--quiet-when-empty", action="store_true", help="Print nothing when there is no new deal"
    )
    deals.add_argument("--save", default=None, metavar="FILE", help="Write the JSON atomically")


def _saved_filters(args: argparse.Namespace) -> dict[str, Any]:
    return {name: getattr(args, name) for name in PROFILE_FIELDS if name != "home_airports"}


def run_profile(args: argparse.Namespace) -> int:
    named = {"home_airports": args.home, **_saved_filters(args)}
    changes = {name: value for name, value in named.items() if value is not None}
    try:
        saved = (
            update_profile(changes, clear=args.clear) if changes or args.clear else read_profile()
        )
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(saved))
        return 0
    for name, value in saved.items():
        print(f"{name}: {', '.join(value) if isinstance(value, list) else value}")
    if not saved:
        print("No saved profile.")
    return 0


def _print_deal(deal: Mapping[str, Any]) -> None:
    dates = deal["departure_date"] + (f" / {deal['return_date']}" if deal["return_date"] else "")
    facts = [f"{deal['price']:g} {deal['currency']}"]
    if deal["price_per_km"] is not None:
        facts.append(f"{deal['price_per_km']:g}/km over {deal['distance_km']} km")
    if deal.get("below_typical_low_pct") is not None:
        facts.append(f"{deal['below_typical_low_pct']:g}% below typical low")
    if deal.get("drop_from_prior_low_pct") is not None:
        facts.append(f"{deal['drop_from_prior_low_pct']:g}% below recorded low")
    if deal.get("stops_count") is not None:
        facts.append(f"{deal['stops_count']} stops")
    if not deal["verified"]:
        facts.append("not checked live")
    print(f"{deal['origin']}-{deal['destination']}  {dates}  {'  '.join(facts)}")
    print(f"  {deal['google_flights_url']}")


def run_deals(args: argparse.Namespace) -> int:
    quiet = args.quiet_when_empty
    try:
        result = search_deals(
            args.origin,
            start=args.start,
            days=args.days,
            nights=args.nights,
            explore=args.explore,
            rss=args.rss,
            verify=args.verify,
            max_price=args.max_price,
            min_drop_pct=args.min_drop_pct,
            query_budget=args.query_budget,
            since_last=args.since_last,
            seen_days=args.seen_days,
            dry_run=args.dry_run,
            progress=None if quiet else lambda line: print(line, file=sys.stderr),
            **_saved_filters(args),
        )
        if args.save:
            write_json_atomic(result, Path(args.save))
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    # A scheduled run that could not look must not pass for one that found nothing.
    if result["status"] not in {"ok", "no_results"} or result["error_code"] == "blocked":
        note = result["empty_note"] or result["completeness_note"]
        print(f"{result['status']}: {note}", file=sys.stderr)
    if "error" in result["seen_state"]:
        print(f"error: {result['seen_state']['error']}", file=sys.stderr)
    if quiet and not result["new_deals"]:
        return 0
    if args.json:
        print(json.dumps(result))
        return 0
    for deal in result["new_deals"]:
        _print_deal(deal)
    coverage = result["coverage"]
    removed = ", ".join(f"{count} {name}" for name, count in coverage["filtered_out"].items())
    print(
        f"{len(result['new_deals'])} new, {len(result['skipped_seen'])} already reported, "
        f"{len(result['verification_errors'])} failed checks, "
        f"{len(coverage['unsearched'])} not searched"
        + (f", removed by filters: {removed}" if removed else "")
    )
    return 0
