"""`secstack market` commands backed by Yahoo Finance."""

from __future__ import annotations

import argparse
from datetime import date
from typing import Any

from secstack.core import (
    EXIT_USAGE,
    CliError,
    RunTracker,
    add_output_args,
    normalize_yahoo_symbol,
    output_options_from_args,
    resolve_targets,
)
from secstack.sources import market


def _symbols(args: argparse.Namespace) -> list[str]:
    raw = resolve_targets(args.targets, keys=("ticker", "symbol"))
    symbols = list(dict.fromkeys(normalize_yahoo_symbol(item) for item in raw))
    if not symbols:
        raise CliError("missing_targets", "No ticker symbols given.", exit_code=EXIT_USAGE)
    return symbols


def _parse_date(raw: str | None, flag: str) -> date | None:
    if raw is None:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise CliError(
            "invalid_date", f"{flag} must be YYYY-MM-DD, got {raw!r}.", exit_code=EXIT_USAGE
        ) from exc


def _finish(args: argparse.Namespace, results: list[market.FetchResult]) -> int:
    tracker = RunTracker()
    for target, value in results:
        if isinstance(value, CliError):
            tracker.error(
                value.code,
                value.message,
                target=value.target or target,
                retryable=value.retryable,
                candidates=value.candidates,
            )
        elif isinstance(value, list):
            tracker.extend(value)
        else:
            tracker.add(value)
    return tracker.finish(output_options_from_args(args))


def _quote(args: argparse.Namespace) -> int:
    return _finish(args, market.fetch_quotes(_symbols(args)))


def _bars(args: argparse.Namespace) -> int:
    start = _parse_date(args.from_date, "--from")
    end = _parse_date(args.to_date, "--to")
    if start and args.period:
        raise CliError(
            "conflicting_args", "Use --period or --from, not both.", exit_code=EXIT_USAGE
        )
    if start and end and start > end:
        raise CliError("invalid_date", "--from is after --to.", exit_code=EXIT_USAGE)
    period = None if start else args.period or "1y"
    return _finish(args, market.fetch_bars(_symbols(args), period=period, start=start, end=end))


def _returns(args: argparse.Namespace) -> int:
    end = _parse_date(args.to_date, "--to")
    return _finish(args, market.fetch_returns(_symbols(args), end=end))


def _peers(args: argparse.Namespace) -> int:
    targets = resolve_targets(args.targets, keys=("ticker", "symbol", "industry_key", "sector_key"))
    if not targets:
        raise CliError("missing_targets", "No tickers or keys given.", exit_code=EXIT_USAGE)
    return _finish(args, market.fetch_peers(targets, level=args.level))


def _estimates(args: argparse.Namespace) -> int:
    return _finish(args, market.fetch_estimates(_symbols(args)))


def _calendar(args: argparse.Namespace) -> int:
    return _finish(args, market.fetch_calendars(_symbols(args)))


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the `market` command group."""
    group = subparsers.add_parser("market", help="Yahoo quotes, prices, peers, and estimates.")
    commands = group.add_subparsers(dest="market_command", required=True)

    def leaf(name: str, handler: Any, summary: str, target_help: str) -> argparse.ArgumentParser:
        parser = commands.add_parser(name, help=summary, description=summary)
        parser.add_argument("targets", nargs="+", metavar="target", help=target_help)
        add_output_args(parser)
        parser.set_defaults(func=handler)
        return parser

    symbols = "Ticker symbols, or - to read stdin."
    leaf("quote", _quote, "Quote snapshot with short interest and ownership.", symbols)

    bars = leaf("bars", _bars, "Daily bars for completed sessions.", symbols)
    bars.add_argument("--period", help="Yahoo period such as 1mo, 1y, max (default: 1y).")
    bars.add_argument("--from", dest="from_date", metavar="YYYY-MM-DD", help="First session.")
    bars.add_argument("--to", dest="to_date", metavar="YYYY-MM-DD", help="Last session, inclusive.")

    returns = leaf("returns", _returns, "Trailing returns and 20-session liquidity.", symbols)
    returns.add_argument("--to", dest="to_date", metavar="YYYY-MM-DD", help="As-of date.")

    peers = leaf(
        "peers",
        _peers,
        "Yahoo's top companies in an industry or sector.",
        "Tickers or lowercase Yahoo keys (semiconductors), or - to read stdin.",
    )
    peers.add_argument(
        "--level",
        choices=["industry", "sector"],
        help="Group level (default: industry for tickers, the key's own level for keys).",
    )
    leaf("estimates", _estimates, "EPS and revenue consensus by horizon.", symbols)
    leaf("calendar", _calendar, "Upcoming earnings and dividend dates.", symbols)
