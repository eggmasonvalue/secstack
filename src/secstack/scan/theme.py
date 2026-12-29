"""Discover issuers through SEC EFTS full-text search."""

from __future__ import annotations

import argparse
from typing import Any

from secstack.core import (
    EXIT_USAGE,
    CliError,
    RunTracker,
    cache_root,
    configure_edgar_identity,
)
from secstack.scan.screen import (
    MarketDataCache,
    filter_by_market_cap,
    optional_cik,
    parse_day,
    resolve_universe,
    sec_source,
    ticker_for_cik,
)
from secstack.sources.edgar import EFTS_MAX_RESULTS, efts_collect, report_efts


def dedupe_issuers(keyword: str, hits: list[Any]) -> list[dict[str, Any]]:
    """Collapse document hits to one record per issuer, keeping the latest filing."""
    issuers: dict[str, dict[str, Any]] = {}
    accessions: dict[str, set[str]] = {}
    for hit in hits:
        cik = optional_cik(hit.cik)
        if cik is None:
            continue
        record = issuers.setdefault(
            cik,
            {
                "kind": "theme_hit",
                "keyword": keyword,
                "ticker": None,
                "cik": cik,
                "company": hit.company,
                "market_cap": None,
                "matching_documents": 0,
                "matching_filings": 0,
                "form": None,
                "filed": "",
                "accession": "",
                "source": None,
            },
        )
        record["matching_documents"] += 1
        accessions.setdefault(cik, set()).add(hit.accession_number)
        record["matching_filings"] = len(accessions[cik])
        if (hit.filed, hit.accession_number) > (record["filed"], record["accession"]):
            record.update(
                filed=hit.filed,
                form=hit.form,
                accession=hit.accession_number,
                source=sec_source(cik, hit.accession_number, hit.form),
            )
    return sorted(issuers.values(), key=lambda r: (r["filed"], r["cik"]), reverse=True)


def scan_theme(args: argparse.Namespace, tracker: RunTracker) -> None:
    """Run a keyword scan and add ``theme_hit`` records to the tracker."""
    if not args.keyword.strip():
        raise CliError("invalid_keyword", "Keyword must not be empty.", exit_code=EXIT_USAGE)
    if not 1 <= args.limit <= EFTS_MAX_RESULTS:
        raise CliError(
            "invalid_limit", f"--limit must be 1 to {EFTS_MAX_RESULTS}.", exit_code=EXIT_USAGE
        )
    since = parse_day(args.since, "--since")
    until = parse_day(args.until or "today", "--until")
    if since > until:
        raise CliError(
            "invalid_date_range", "--since must not be after --until.", exit_code=EXIT_USAGE
        )
    forms = [form.strip().upper() for form in args.forms.split(",") if form.strip()]
    universe = resolve_universe(args)
    configure_edgar_identity(getattr(args, "identity", None))
    market = MarketDataCache(cache_root(getattr(args, "cache_dir", None)))

    result = efts_collect(
        args.keyword,
        forms=None if forms == ["ALL"] else forms,
        start=since.isoformat(),
        end=until.isoformat(),
        limit=args.limit,
    )
    report_efts(tracker, result, args.keyword)

    records = dedupe_issuers(args.keyword, result.hits)
    for record in records:
        record["ticker"] = ticker_for_cik(record["cik"])
    tracker.extend(filter_by_market_cap(records, universe, market, tracker, verbose=args.verbose))
