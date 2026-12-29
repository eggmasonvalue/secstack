"""`secstack company`: resolve issuers and summarize their filing activity."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, timedelta
from typing import Any

from secstack.core import (
    RunTracker,
    add_output_args,
    output_options_from_args,
    resolve_targets,
    suppress_library_noise,
)
from secstack.sources.edgar import (
    ISSUER_KEYS,
    Issuer,
    for_each_target,
    list_filings,
    positive_int,
    resolve_issuer,
)


def _identity(issuer: Issuer) -> dict[str, Any]:
    company = issuer.company
    with suppress_library_noise():
        return {
            "ticker": issuer.ticker,
            "tickers": issuer.tickers,
            "cik": issuer.cik,
            "name": company.name,
            "sic": str(company.sic) if company.sic else None,
            "sic_description": company.industry or None,
            "fiscal_year_end": company.fiscal_year_end or None,
            "exchanges": [e for e in (company.get_exchanges() or []) if e],
            "category": getattr(company.data, "category", None) or None,
        }


def _resolve(args: argparse.Namespace) -> int:
    tracker = RunTracker()

    def run(target: str) -> list[dict[str, Any]]:
        identity = _identity(resolve_issuer(target))
        return [{"kind": "company", **identity, "source": {"provider": "sec"}}]

    for_each_target(tracker, resolve_targets(args.targets, keys=ISSUER_KEYS), run)
    return tracker.finish(output_options_from_args(args))


def _show(args: argparse.Namespace) -> int:
    tracker = RunTracker()
    since = (date.today() - timedelta(days=round(365.25 * args.years))).isoformat()

    def run(target: str) -> list[dict[str, Any]]:
        issuer = resolve_issuer(target)
        filings = list_filings(issuer, start=since)
        counts = Counter(str(f.form) for f in filings)
        return [
            {
                "kind": "company_profile",
                **_identity(issuer),
                "since": since,
                "filing_count": len(filings),
                "form_counts": dict(counts.most_common()),
                "recent_filings": [
                    {
                        "accession": f.accession_no,
                        "form": f.form,
                        "filed": f.filing_date,
                        "period_end": f.report_date or None,
                    }
                    for f in filings[: args.recent]
                ],
                "source": {"provider": "sec"},
            }
        ]

    for_each_target(tracker, resolve_targets(args.targets, keys=ISSUER_KEYS), run)
    return tracker.finish(output_options_from_args(args))


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the `company` command group."""
    group = subparsers.add_parser("company", help="Resolve and summarize SEC issuers.")
    commands = group.add_subparsers(dest="company_command", required=True)

    p = commands.add_parser("resolve", help="Resolve tickers or CIKs to SEC issuer identity.")
    p.add_argument("targets", nargs="+", help="Tickers or CIKs; '-' reads stdin.")
    add_output_args(p)
    p.set_defaults(func=_resolve)

    p = commands.add_parser("show", help="Issuer identity, form counts, and recent filings.")
    p.add_argument("targets", nargs="+", help="Tickers or CIKs; '-' reads stdin.")
    p.add_argument("--years", type=positive_int, default=3, help="Lookback window (default: 3).")
    p.add_argument(
        "--recent", type=positive_int, default=10, help="Recent filings to list (default: 10)."
    )
    add_output_args(p)
    p.set_defaults(func=_show)
