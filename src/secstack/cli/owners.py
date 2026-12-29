"""`secstack owners`: insiders, 13D/G blocks, and 13F institutional holdings."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

from secstack.core import (
    EXIT_USAGE,
    CliError,
    RunTracker,
    add_output_args,
    bootstrap_runtime,
    emit_diagnostic,
    output_options_from_args,
    resolve_targets,
)
from secstack.sources import owners as src

Fetch = Callable[[str], list[dict[str, Any]]]


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {raw!r}")
    return value


def _usage(code: str, message: str) -> CliError:
    return CliError(code, message, exit_code=EXIT_USAGE)


def _progress(args: argparse.Namespace) -> src.Progress:
    def log(message: str) -> None:
        if args.verbose:
            emit_diagnostic("info", "progress", message)

    return log


def _handler(
    run: Callable[[argparse.Namespace, RunTracker], None],
) -> Callable[[argparse.Namespace], int]:
    """Wrap a subcommand with runtime setup, usage-error reporting, and output."""

    def handle(args: argparse.Namespace) -> int:
        bootstrap_runtime()
        tracker = RunTracker()
        try:
            run(args, tracker)
        except CliError as exc:
            _report(tracker, exc, None)
            if exc.exit_code == EXIT_USAGE:
                return EXIT_USAGE
        return tracker.finish(output_options_from_args(args))

    return handle


def _report(tracker: RunTracker, exc: CliError, target: str | None) -> None:
    tracker.error(
        exc.code,
        exc.message,
        target=exc.target or target,
        retryable=exc.retryable,
        candidates=exc.candidates,
    )


def _each(targets: list[str], tracker: RunTracker, fetch: Fetch) -> None:
    """Collect records per target so one failure does not discard the others."""
    if not targets:
        raise _usage("no_targets", "No targets supplied.")
    for target in targets:
        try:
            tracker.extend(fetch(target))
        except CliError as exc:
            if exc.exit_code == EXIT_USAGE and len(targets) == 1:
                raise
            _report(tracker, exc, target)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            tracker.error(
                "upstream_parse_error",
                f"Unexpected upstream data ({type(exc).__name__}): {exc}",
                target=target,
            )


def _single(raw: str, keys: tuple[str, ...]) -> str:
    values = resolve_targets([raw], keys=keys)
    if len(values) != 1:
        raise _usage("expected_one_target", f"Expected exactly one value, got {len(values)}.")
    return values[0]


def _date_range(args: argparse.Namespace) -> tuple[date | None, date | None]:
    start = src.parse_iso_date(args.date_from) if args.date_from else None
    end = src.parse_iso_date(args.date_to) if args.date_to else None
    if start and end and start > end:
        raise _usage("invalid_date_range", "--from cannot be later than --to.")
    return start, end


def _period(args: argparse.Namespace) -> tuple[int, int] | None:
    if (args.year is None) != (args.quarter is None):
        raise _usage("incomplete_period", "--year and --quarter must be used together.")
    return (args.year, args.quarter) if args.year is not None else None


def _run_insiders(args: argparse.Namespace, tracker: RunTracker) -> None:
    start, end = _date_range(args)
    end = end or date.today()
    start = start or end - timedelta(days=args.days)
    if start > end:
        raise _usage("invalid_date_range", "--from cannot be later than --to.")
    codes = {c.strip().upper() for c in args.code.split(",") if c.strip()} if args.code else None
    _each(
        resolve_targets(args.targets, keys=("ticker", "symbol", "cik")),
        tracker,
        lambda target: src.fetch_insiders(
            target, start=start, end=end, codes=codes, tracker=tracker, progress=_progress(args)
        ),
    )


def _run_blocks(args: argparse.Namespace, tracker: RunTracker) -> None:
    start, end = _date_range(args)
    _each(
        resolve_targets(args.targets, keys=("ticker", "symbol", "cik")),
        tracker,
        lambda target: src.fetch_blocks(
            target,
            start=start,
            end=end,
            form=args.form,
            limit=args.limit,
            tracker=tracker,
            progress=_progress(args),
        ),
    )


def _run_resolve(args: argparse.Namespace, tracker: RunTracker) -> None:
    keys = ("query", "ticker", "symbol", "cusip", "manager_name", "name")
    _each(resolve_targets(args.queries, keys=keys), tracker, src.resolve_candidates)


def _run_holders(args: argparse.Namespace, tracker: RunTracker) -> None:
    period = _period(args)
    targets = resolve_targets(args.targets, keys=("cusip", "ticker", "symbol"))
    if args.cusip:
        if len(targets) > 1:
            raise _usage("cusip_needs_one_target", "--cusip applies to a single target.")
        if not src.looks_like_cusip(args.cusip):
            raise _usage("invalid_cusip", f"Not a 9-character CUSIP: {args.cusip!r}.")
        targets = [args.cusip]
    _each(
        targets,
        tracker,
        lambda target: src.fetch_holders(
            target,
            period=period,
            top=args.top,
            include_options=args.include_options,
            tracker=tracker,
            progress=_progress(args),
        ),
    )


def _run_manager(args: argparse.Namespace, tracker: RunTracker) -> None:
    period = _period(args)
    manager = _single(args.manager, ("manager_cik", "cik", "manager_name"))
    progress = _progress(args)

    def fetch(target: str) -> list[dict[str, Any]]:
        if args.source == "sec":
            return src.fetch_manager_sec_lines(
                target, period=period, top=args.top, progress=progress
            )
        return src.fetch_manager_aggregate(
            target, period=period, top=args.top, tracker=tracker, progress=progress
        )

    _each([manager], tracker, fetch)


def _run_position(args: argparse.Namespace, tracker: RunTracker) -> None:
    manager = _single(args.manager, ("manager_cik", "cik", "manager_name"))
    _each(
        [manager],
        tracker,
        lambda target: src.fetch_position(target, args.ticker, quarters=args.quarters),
    )


def _add_dates(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--from", dest="date_from", metavar="YYYY-MM-DD", help="Filed on or after.")
    parser.add_argument("--to", dest="date_to", metavar="YYYY-MM-DD", help="Filed on or before.")


def _add_period(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--year", type=int, help="Reporting year (with --quarter).")
    parser.add_argument("--quarter", type=int, choices=[1, 2, 3, 4], help="Reporting quarter.")


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the `owners` command group."""
    group = subparsers.add_parser("owners", help="Insider, 5%%+ block, and 13F ownership.")
    commands = group.add_subparsers(dest="owners_command", required=True)

    def leaf(
        name: str, summary: str, run: Callable[[argparse.Namespace, RunTracker], None]
    ) -> argparse.ArgumentParser:
        parser = commands.add_parser(name, help=summary, description=summary)
        parser.set_defaults(func=_handler(run))
        return parser

    p = leaf(
        "insiders",
        "Form 4 transactions, one record per reported line. Excludes 4/A amendments.",
        _run_insiders,
    )
    p.add_argument("targets", nargs="+", help="Issuer tickers or CIKs; '-' reads stdin.")
    _add_dates(p)
    p.add_argument(
        "--days", type=_positive_int, default=180, help="Lookback without --from (default: 180)."
    )
    p.add_argument("--code", help="Comma-separated transaction codes, e.g. P,S.")
    add_output_args(p)

    p = leaf(
        "blocks",
        "Schedule 13D/G filings on an issuer, newest first. Share data starts December 2024; "
        "older filings give identities only.",
        _run_blocks,
    )
    p.add_argument("targets", nargs="+", help="Issuer tickers or CIKs; '-' reads stdin.")
    _add_dates(p)
    p.add_argument("--form", choices=["13D", "13G", "all"], default="all", help="Default: all.")
    p.add_argument(
        "--limit", type=_positive_int, default=20, help="Filings per issuer (default: 20)."
    )
    add_output_args(p)

    p = leaf("resolve-13f", "List 13F securities and managers matching a query.", _run_resolve)
    p.add_argument("queries", nargs="+", help="Tickers, CUSIPs, or names; '-' reads stdin.")
    add_output_args(p)

    p = leaf(
        "holders",
        "Top 13F holders of a stock by shares. QoQ changes are not split-adjusted; "
        "null prior_shares means no prior-quarter row.",
        _run_holders,
    )
    p.add_argument("targets", nargs="*", help="Tickers or CUSIPs; '-' reads stdin.")
    p.add_argument("--cusip", help="Use this CUSIP instead of resolving the ticker.")
    _add_period(p)
    p.add_argument("--top", type=_positive_int, default=25, help="Holders to show (default: 25).")
    p.add_argument(
        "--include-options", action="store_true", help="Also rank put and call positions."
    )
    add_output_args(p)

    p = leaf(
        "manager",
        "A manager's 13F holdings, largest first. QoQ changes are not split-adjusted.",
        _run_manager,
    )
    p.add_argument("manager", help="Manager name or CIK.")
    _add_period(p)
    p.add_argument("--top", type=_positive_int, default=50, help="Holdings to show (default: 50).")
    p.add_argument(
        "--source",
        choices=["13f.info", "sec"],
        default="13f.info",
        help="'sec' gives raw filing lines with discretion and voting, without QoQ changes.",
    )
    add_output_args(p)

    p = leaf(
        "position",
        "One manager's reported shares in one stock by quarter. Not split-adjusted.",
        _run_position,
    )
    p.add_argument("manager", help="Manager name or CIK.")
    p.add_argument("ticker", help="Ticker or CUSIP.")
    p.add_argument(
        "--quarters", type=_positive_int, default=8, help="Quarters to show (default: 8)."
    )
    add_output_args(p)
