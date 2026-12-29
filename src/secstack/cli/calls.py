"""`secstack calls` commands: list, download, and search earnings-call transcripts."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from secstack.core import (
    EXIT_USAGE,
    CliError,
    RunTracker,
    add_output_args,
    cache_root,
    emit_diagnostic,
    normalize_yahoo_symbol,
    output_options_from_args,
    resolve_targets,
)
from secstack.sources import calls


def _symbols(raw: list[str]) -> list[str]:
    items = resolve_targets(raw, keys=("ticker", "symbol"))
    return list(dict.fromkeys(normalize_yahoo_symbol(item) for item in items))


def _required_symbols(args: argparse.Namespace) -> list[str]:
    symbols = _symbols(args.targets)
    if not symbols:
        raise CliError("missing_targets", "No ticker symbols given.", exit_code=EXIT_USAGE)
    return symbols


def _check_positive(value: int | None, flag: str) -> None:
    if value is not None and value < 1:
        raise CliError("invalid_argument", f"{flag} must be at least 1.", exit_code=EXIT_USAGE)


def _finish(args: argparse.Namespace, tracker: RunTracker, failures: list[CliError]) -> int:
    """Report failures, keeping exit 2 when a missing browser prevented all output."""
    missing = [f for f in failures if f.code == "missing_agent_browser"]
    if missing and not tracker.records:
        raise missing[0]
    for failure in failures:
        tracker.error(
            failure.code,
            failure.message,
            target=failure.target,
            retryable=failure.retryable,
            candidates=failure.candidates,
        )
    return tracker.finish(output_options_from_args(args))


def _not_cached(symbol: str) -> CliError:
    return CliError("not_cached", f"No cached transcripts for {symbol}.", target=symbol)


def _list(args: argparse.Namespace) -> int:
    root = cache_root(args.cache_dir)
    tracker = RunTracker()
    failures: list[CliError] = []
    with calls.BrowserSession() as browser:
        for symbol in _required_symbols(args):
            try:
                if args.cached_only:
                    refs = calls.cached_calls(root, symbol)
                    if not refs:
                        raise _not_cached(symbol)
                else:
                    refs = calls.fetch_listing(browser, symbol)
            except CliError as exc:
                failures.append(exc)
                continue
            for ref in refs:
                try:
                    tracker.add(calls.call_record(root, ref))
                except CliError as exc:
                    failures.append(exc)
    return _finish(args, tracker, failures)


def _select(
    args: argparse.Namespace, browser: calls.BrowserSession, root: Path, symbol: str
) -> list[calls.CallRef]:
    if args.year and args.quarter:
        exact = calls.CallRef(symbol, args.year, args.quarter)
        if not args.force and calls.is_cached(root, exact):
            return [exact]
    listed = calls.fetch_listing(browser, symbol)
    refs = [
        ref
        for ref in listed
        if (not args.year or ref.fiscal_year == args.year)
        and (not args.quarter or ref.quarter == args.quarter)
    ]
    if not refs:
        raise CliError(
            "no_matching_call",
            f"Yahoo lists no {symbol} call for the requested period.",
            target=symbol,
            candidates=[ref.period for ref in listed],
        )
    latest = args.latest
    if latest is None and not args.year and not args.quarter:
        latest = 1
    return refs[:latest]


def _get(args: argparse.Namespace) -> int:
    _check_positive(args.latest, "--latest")
    root = cache_root(args.cache_dir)
    tracker = RunTracker()
    failures: list[CliError] = []
    with calls.BrowserSession() as browser:
        for symbol in _required_symbols(args):
            try:
                refs = _select(args, browser, root, symbol)
            except CliError as exc:
                failures.append(exc)
                continue
            for ref in refs:
                try:
                    cached = not args.force and calls.is_cached(root, ref)
                    if not cached:
                        if args.verbose:
                            emit_diagnostic("info", "downloading", ref.period, target=symbol)
                        calls.download_call(browser, root, ref)
                    tracker.add(calls.call_artifact(root, ref, cached=cached))
                except CliError as exc:
                    failures.append(exc)
    return _finish(args, tracker, failures)


def _search(args: argparse.Namespace) -> int:
    _check_positive(args.last, "--last")
    if not args.query.strip():
        raise CliError("invalid_query", "Search query is empty.", exit_code=EXIT_USAGE)
    try:
        pattern = re.compile(args.query if args.regex else re.escape(args.query), re.IGNORECASE)
    except re.error as exc:
        raise CliError("invalid_regex", f"Invalid regex: {exc}", exit_code=EXIT_USAGE) from exc

    root = cache_root(args.cache_dir)
    # Empty stdin must not silently widen the search to every cached ticker.
    symbols = _required_symbols(args) if args.targets else calls.cached_tickers(root)
    tracker = RunTracker()
    failures: list[CliError] = []
    if not symbols:
        failures.append(CliError("not_cached", f"No cached transcripts under {root}."))
    for symbol in symbols:
        refs = calls.cached_calls(root, symbol)
        if not refs:
            failures.append(_not_cached(symbol))
        for ref in refs[: args.last]:
            try:
                tracker.extend(
                    calls.search_call(
                        root, ref, pattern, speaker=args.speaker, section=args.section
                    )
                )
            except CliError as exc:
                failures.append(exc)
    return _finish(args, tracker, failures)


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the `calls` command group."""
    group = subparsers.add_parser("calls", help="Earnings-call transcripts.")
    commands = group.add_subparsers(dest="calls_command", required=True)
    symbols = "Ticker symbols, or - to read stdin."

    listing = commands.add_parser("list", help="List available or cached transcripts.")
    listing.add_argument("targets", nargs="+", metavar="symbol", help=symbols)
    listing.add_argument("--cached-only", action="store_true", help="List the local cache offline.")
    listing.set_defaults(func=_list)

    get = commands.add_parser("get", help="Download transcripts as Markdown and turn JSONL.")
    get.add_argument("targets", nargs="+", metavar="symbol", help=symbols)
    get.add_argument(
        "--latest",
        type=int,
        metavar="N",
        help="Keep the N newest matches (default: 1 without --year/--quarter, else all).",
    )
    get.add_argument("--year", type=int, metavar="YYYY", help="Fiscal year.")
    get.add_argument(
        "--quarter", type=str.upper, choices=["Q1", "Q2", "Q3", "Q4"], help="Fiscal quarter."
    )
    get.add_argument("--force", action="store_true", help="Download again even when cached.")
    get.set_defaults(func=_get)

    search = commands.add_parser("search", help="Search cached transcripts offline.")
    search.add_argument("query", help="Case-insensitive text to find.")
    search.add_argument("targets", nargs="*", metavar="symbol", help=f"{symbols} Default: all.")
    search.add_argument("--last", type=int, metavar="N", help="Only the N newest cached calls.")
    search.add_argument("--speaker", metavar="NAME", help="Speaker name substring.")
    search.add_argument("--section", choices=["prepared", "qa"], help="Call section.")
    search.add_argument("--regex", action="store_true", help="Treat the query as a regex.")
    search.set_defaults(func=_search)

    for parser in (listing, get, search):
        parser.add_argument("--cache-dir", metavar="PATH", help="Cache root directory.")
        add_output_args(parser)
