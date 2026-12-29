"""CLI commands for US equity discovery scans."""

from __future__ import annotations

import argparse

from secstack.core import (
    RunTracker,
    add_output_args,
    output_options_from_args,
    resolve_targets,
)


def _add_universe_args(
    parser: argparse.ArgumentParser, default: str = "default: unbounded"
) -> None:
    parser.add_argument("--min-mcap", type=float, help=f"Minimum market cap in USD ({default}).")
    parser.add_argument("--max-mcap", type=float, help=f"Maximum market cap in USD ({default}).")


def _add_sec_args(parser: argparse.ArgumentParser) -> None:
    # SUPPRESS keeps a value parsed by a parent parser from being reset here.
    parser.add_argument(
        "--identity",
        default=argparse.SUPPRESS,
        help='SEC identity "Name email@example.com" (default: $EDGAR_IDENTITY).',
    )
    parser.add_argument(
        "--cache-dir",
        default=argparse.SUPPRESS,
        help="Cache root (default: $SECSTACK_CACHE_DIR or ./sec-cache).",
    )


def _insiders(args: argparse.Namespace) -> int:
    from secstack.scan.insiders import scan_insiders

    tracker = RunTracker()
    scan_insiders(args, tracker)
    return tracker.finish(output_options_from_args(args))


def _screen(args: argparse.Namespace) -> int:
    from secstack.scan.screen import load_screens, run_screens, screen_definitions

    tracker = RunTracker()
    if args.list:
        tracker.extend(screen_definitions(load_screens(args.screens_file)))
    else:
        run_screens(args, resolve_targets(args.targets, keys=("screen", "id")), tracker)
    return tracker.finish(output_options_from_args(args))


def _theme(args: argparse.Namespace) -> int:
    from secstack.scan.theme import scan_theme

    tracker = RunTracker()
    scan_theme(args, tracker)
    return tracker.finish(output_options_from_args(args))


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``scan`` command group."""
    group = subparsers.add_parser("scan", help="Discover US equities from SEC and Yahoo data.")
    commands = group.add_subparsers(dest="scan_command", required=True)

    p = commands.add_parser("insiders", help="Form 4 purchases, clusters, and Schedule 13Ds.")
    p.add_argument("--end", default="yesterday", help="Last filing date (default: yesterday).")
    p.add_argument("--days", type=int, default=5, help="Weekdays to scan (default: 5).")
    p.add_argument("--zscore", type=float, default=1.5, help="Dip/rip threshold (default: 1.5).")
    _add_universe_args(p)
    _add_sec_args(p)
    add_output_args(p)
    p.set_defaults(func=_insiders)

    p = commands.add_parser("screen", help="Run preset or ad-hoc Yahoo equity screens.")
    p.add_argument("targets", nargs="*", metavar="screen-id", help="Screen ids, or - for stdin.")
    p.add_argument("--list", action="store_true", help="List available screens.")
    p.add_argument("--all", action="store_true", help="Run every screen.")
    p.add_argument("--size", type=int, default=25, help="Hits per screen (default: 25).")
    p.add_argument(
        "--filter",
        action="append",
        metavar="FIELD:OP:VALUE",
        help="Yahoo EquityQuery condition, e.g. pctheldinsider:gte:15 or beta:btwn:0.5,1.2; "
        "ops eq, gt, gte, lt, lte, btwn. Repeatable. Without a screen id it runs an ad-hoc "
        "screen; with one it narrows that screen.",
    )
    p.add_argument(
        "--sort",
        metavar="FIELD[:asc|desc]",
        help="Yahoo field to rank by (default direction: desc); overrides a preset's sort. "
        "Ad-hoc screens default to intradaymarketcap.",
    )
    p.add_argument("--screens-file", help="Alternate screens.json path.")
    _add_universe_args(p, "presets default to the screens file's bounds; ad-hoc is unbounded")
    p.add_argument(
        "--no-mcap-filter",
        action="store_true",
        help="Drop the presets' default bounds; explicit --min/--max-mcap still apply.",
    )
    add_output_args(p)
    p.set_defaults(func=_screen)

    p = commands.add_parser("theme", help="Find issuers by SEC full-text keyword.")
    p.add_argument("keyword", help="Search term; wrap in double quotes for an exact phrase.")
    p.add_argument("--since", required=True, help="First filing date (YYYY-MM-DD).")
    p.add_argument("--until", help="Last filing date (default: today).")
    p.add_argument(
        "--forms",
        default="10-K,10-Q,8-K",
        help="Comma-separated forms, or 'all' (default: 10-K,10-Q,8-K).",
    )
    p.add_argument(
        "--limit", type=int, default=200, help="Matching documents to fetch (default: 200)."
    )
    _add_universe_args(p)
    _add_sec_args(p)
    add_output_args(p)
    p.set_defaults(func=_theme)
