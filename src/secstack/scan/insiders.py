"""Scan Form 4 code-P purchases, reporting-owner clusters, and Schedule 13D filings.

Price context is measured as of each transaction date. Joint filings expose every reporting
owner, so a cluster drawn from one accession is marked ``same_accession``.
"""

from __future__ import annotations

import argparse
import re
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from typing import Any

from secstack.core import (
    EXIT_USAGE,
    CliError,
    RunTracker,
    cache_root,
    configure_edgar_identity,
    emit_diagnostic,
    sec_rate_limit,
    suppress_library_noise,
)
from secstack.scan.screen import (
    MarketDataCache,
    clean_issuer_ticker,
    filter_by_market_cap,
    optional_cik,
    parse_day,
    ratio,
    resolve_universe,
    sec_source,
    ticker_for_cik,
    to_number,
)

_WORKERS = 8
_RETURN_DAYS = 22
_BASELINE_DAYS = 252
_MIN_BASELINE = 40
_MAX_STALE_DAYS = 7
_FORMS_13D = ["SCHEDULE 13D", "SCHEDULE 13D/A", "SC 13D", "SC 13D/A"]


def weekdays_ending(end: date, count: int) -> list[date]:
    """Return ``count`` weekdays ending on or before ``end``, oldest first."""
    days: list[date] = []
    current = end
    while len(days) < count:
        if current.weekday() < 5:
            days.append(current)
        current -= timedelta(days=1)
    return days[::-1]


def _iso_date(value: Any) -> str | None:
    import pandas as pd

    parsed = pd.to_datetime(value, errors="coerce")
    return None if pd.isna(parsed) else parsed.date().isoformat()


def _load_filings(
    days: list[date], forms: str | list[str], label: str, tracker: RunTracker, **kwargs: Any
) -> list[Any]:
    """Load accession-unique index entries, one request range per calendar quarter."""
    quarters: dict[tuple[int, int], list[date]] = defaultdict(list)
    for day in days:
        quarters[(day.year, (day.month - 1) // 3 + 1)].append(day)
    unique: dict[str, Any] = {}
    for (year, quarter), group in quarters.items():
        window = f"{group[0].isoformat()}:{group[-1].isoformat()}"
        try:
            sec_rate_limit()
            with suppress_library_noise():
                import edgar

                filings = edgar.get_filings(
                    year=year, quarter=quarter, form=forms, filing_date=window, **kwargs
                )
                for filing in filings if filings is not None else []:
                    unique.setdefault(str(filing.accession_no), filing)
        except Exception as exc:
            tracker.error(
                "sec_index_failed",
                f"{label} index retrieval failed: {exc}",
                target=window,
                retryable=True,
            )
    return list(unique.values())


def _warn_index_gaps(days: list[date], filings: list[Any], tracker: RunTracker) -> None:
    """Flag business days with no indexed Form 4s, which usually means an unpublished index."""
    from pandas.tseries.holiday import USFederalHolidayCalendar

    if tracker.errors:
        return
    holidays = {d.date() for d in USFederalHolidayCalendar().holidays(days[0], days[-1])}
    seen = {str(filing.filing_date) for filing in filings}
    gaps = [d.isoformat() for d in days if d not in holidays and d.isoformat() not in seen]
    if gaps:
        tracker.warn(
            "sec_index_empty",
            "No Form 4 filings indexed for these weekdays; the index may not be published yet.",
            extra={"dates": gaps},
        )


def parse_form4(filing: Any) -> list[dict[str, Any]]:
    """Parse one Form 4 into purchase rows (transaction code P only)."""
    ownership = filing.obj()
    if ownership is None:
        raise ValueError("filing has no parseable ownership document")
    trades = ownership.market_trades
    if trades is None or trades.empty:
        return []
    trades = trades[(trades["Code"] == "P") & (trades["AcquiredDisposed"] != "D")]
    if trades.empty:
        return []

    issuer = ownership.issuer
    cik = optional_cik(issuer.cik)
    accession = str(filing.accession_no)
    owners = [
        {"name": str(o.name), "cik": optional_cik(o.cik), "role": o.position or None}
        for o in ownership.reporting_owners.owners
    ]
    rows = []
    for _, trade in trades.iterrows():
        shares = to_number(trade.get("Shares"))
        if shares is None or shares <= 0:
            continue
        price = to_number(trade.get("Price"))
        remaining = to_number(trade.get("Remaining"))
        rows.append(
            {
                "kind": "insider_purchase",
                "ticker": None,
                "issuer_ticker_raw": issuer.ticker,
                "cik": cik,
                "company": str(issuer.name),
                "insider": " / ".join(o["name"] for o in owners) or None,
                "insider_cik": owners[0]["cik"] if owners else None,
                "role": owners[0]["role"] if owners else None,
                "reporting_owners": owners,
                "security": str(trade.get("Security") or "") or None,
                "ownership_type": trade.get("DirectIndirect") or None,
                "trade_date": _iso_date(trade.get("Date")),
                "filed": str(filing.filing_date),
                "shares": shares,
                "price": price,
                "value": None if price is None else shares * price,
                "shares_after": remaining,
                "holding_fraction": ratio(shares, remaining),
                "accession": accession,
                "source": sec_source(cik, accession, str(filing.form)),
            }
        )
    return rows


def parse_13d(filing: Any) -> dict[str, Any]:
    """Parse one Schedule 13D or 13D/A into a record without presuming activism."""
    schedule = filing.obj()
    cik = optional_cik(schedule.issuer_info.cik)
    if cik is None:
        raise ValueError("schedule has no issuer CIK")
    accession = str(filing.accession_no)
    form = str(filing.form)
    percent = to_number(schedule.total_percent)
    return {
        "kind": "schedule_13d",
        "ticker": None,
        "cik": cik,
        "company": str(schedule.issuer_info.name),
        "market_cap": None,
        "form": form,
        "is_amendment": form.endswith("/A"),
        "reporting_persons": [
            {
                "name": str(p.name),
                "cik": optional_cik(p.cik),
                "shares": to_number(p.aggregate_amount),
                "class_fraction": (
                    None
                    if to_number(p.percent_of_class) is None
                    else to_number(p.percent_of_class) / 100.0
                ),
            }
            for p in schedule.reporting_persons or []
        ],
        "total_shares": to_number(schedule.total_shares),
        "class_fraction": None if percent is None else percent / 100.0,
        "event_date": _iso_date(schedule.date_of_event),
        "filed": str(filing.filing_date),
        "accession": accession,
        "source": sec_source(cik, accession, form),
    }


def _parse_all(
    filings: list[Any], parser: Callable[[Any], Any], code: str, tracker: RunTracker
) -> list[Any]:
    """Download and parse filings concurrently, reporting failures as one coverage error."""

    def work(filing: Any) -> tuple[Any, str | None]:
        try:
            sec_rate_limit()
            return parser(filing), None
        except Exception as exc:
            return None, f"{filing.accession_no}: {type(exc).__name__}: {exc}"

    with suppress_library_noise(), ThreadPoolExecutor(_WORKERS) as pool:
        outcomes = list(pool.map(work, filings))
    failures = [message for _, message in outcomes if message]
    if failures:
        tracker.error(
            code,
            f"{len(failures)} of {len(filings)} filing(s) could not be parsed; "
            f"first: {'; '.join(failures[:5])}",
            retryable=True,
        )
    return [result for result, message in outcomes if message is None]


def move_context(close: Any, as_of: str) -> dict[str, Any] | None:
    """Return the 22-day return and its z-score using closes on or before ``as_of``.

    Args:
        close: Series of adjusted closes with a sorted, timezone-naive DatetimeIndex.
        as_of: Transaction date in ISO-8601 form.
    """
    import pandas as pd

    cutoff = pd.Timestamp(as_of)
    series = close[close.index <= cutoff]
    if series.empty or (cutoff - series.index[-1]).days > _MAX_STALE_DAYS:
        return None
    returns = series.pct_change(_RETURN_DAYS).dropna()
    baseline = returns.iloc[:-1].tail(_BASELINE_DAYS)
    if len(baseline) < _MIN_BASELINE:
        return None
    std = to_number(baseline.std())
    current = to_number(returns.iloc[-1])
    if not std or current is None:
        return None
    return {
        "return_22d_fraction": current,
        "zscore": (current - float(baseline.mean())) / std,
        "baseline_observations": len(baseline),
    }


def classify_signal(zscore: float | None, threshold: float) -> str | None:
    """Label a z-score; None means price context was unavailable."""
    if zscore is None:
        return None
    if zscore >= threshold:
        return "rip"
    return "dip" if zscore <= -threshold else "normal"


def tag_move_context(rows: list[dict[str, Any]], threshold: float, tracker: RunTracker) -> None:
    """Attach event-date price context to purchase rows."""
    dates: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        if row["ticker"] and row["trade_date"]:
            dates[row["ticker"]].add(row["trade_date"])

    def work(item: tuple[str, set[str]]) -> tuple[str, dict[str, Any] | None]:
        import pandas as pd
        import yfinance as yf

        ticker, days = item
        try:
            start = date.fromisoformat(min(days)) - timedelta(days=460)
            end = date.fromisoformat(max(days)) + timedelta(days=1)
            history = yf.Ticker(ticker).history(
                start=start.isoformat(), end=end.isoformat(), auto_adjust=True
            )
            close = history["Close"].dropna()
            close.index = pd.DatetimeIndex(close.index).tz_localize(None).normalize()
            return ticker, {day: move_context(close, day) for day in days}
        except Exception:
            return ticker, None

    with suppress_library_noise(), ThreadPoolExecutor(_WORKERS) as pool:
        contexts = dict(pool.map(work, dates.items()))
    failed = sorted(ticker for ticker, context in contexts.items() if context is None)
    if failed:
        tracker.warn(
            "price_history_unavailable",
            f"No price context for {len(failed)} ticker(s); signal is null.",
            extra={"tickers": failed},
        )
    for row in rows:
        context = (contexts.get(row["ticker"]) or {}).get(row["trade_date"]) or {}
        for key in ("return_22d_fraction", "zscore", "baseline_observations"):
            row[key] = context.get(key)
        row["signal"] = classify_signal(row["zscore"], threshold)


def _owner_key(owner: dict[str, Any]) -> str:
    return owner["cik"] or "name:" + re.sub(r"[^A-Z0-9]", "", owner["name"].upper())


def detect_clusters(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group purchases by issuer where at least two distinct reporting owners bought."""
    issuers: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        issuers[row["cik"] or row["ticker"] or row["company"]].append(row)

    clusters = []
    for purchases in issuers.values():
        owners: dict[str, dict[str, Any]] = {}
        for row in purchases:
            for owner in row["reporting_owners"]:
                owners.setdefault(_owner_key(owner), owner)
        if len(owners) < 2:
            continue
        accessions = {r["accession"] for r in purchases}
        latest = max(purchases, key=lambda r: (r["filed"], r["accession"]))
        trade_dates = [r["trade_date"] for r in purchases if r["trade_date"]]
        values = [r["value"] for r in purchases if r["value"] is not None]
        clusters.append(
            {
                "kind": "insider_cluster",
                "ticker": latest["ticker"],
                "cik": latest["cik"],
                "company": latest["company"],
                "market_cap": latest["market_cap"],
                "num_owners": len(owners),
                "owners": list(owners.values()),
                "same_accession": len(accessions) == 1,
                "num_filings": len(accessions),
                "num_transactions": len(purchases),
                "total_shares": sum(r["shares"] for r in purchases),
                "total_value": sum(values) if values else None,
                "unpriced_transactions": len(purchases) - len(values),
                "first_trade_date": min(trade_dates, default=None),
                "last_trade_date": max(trade_dates, default=None),
                "first_filed": min(r["filed"] for r in purchases),
                "filed": latest["filed"],
                "signals": sorted({r["signal"] for r in purchases if r["signal"]}),
                "transactions": [
                    {
                        key: r[key]
                        for key in (
                            "insider",
                            "role",
                            "shares",
                            "price",
                            "trade_date",
                            "filed",
                            "accession",
                        )
                    }
                    for r in purchases
                ],
                "accession": latest["accession"],
                "source": latest["source"],
            }
        )
    clusters.sort(key=lambda c: (-c["num_owners"], c["ticker"] or ""))
    return clusters


def scan_insiders(args: argparse.Namespace, tracker: RunTracker) -> None:
    """Run the insider scan and add purchase, cluster, and Schedule 13D records."""
    if args.days < 1:
        raise CliError("invalid_days", "--days must be at least 1.", exit_code=EXIT_USAGE)
    if not args.zscore > 0:
        raise CliError("invalid_zscore", "--zscore must be positive.", exit_code=EXIT_USAGE)
    days = weekdays_ending(parse_day(args.end, "--end"), args.days)
    universe = resolve_universe(args)
    configure_edgar_identity(getattr(args, "identity", None))
    market = MarketDataCache(cache_root(getattr(args, "cache_dir", None)))

    def progress(message: str) -> None:
        if args.verbose:
            emit_diagnostic("info", "progress", message)

    form4s = _load_filings(days, "4", "Form 4", tracker, amendments=False)
    _warn_index_gaps(days, form4s, tracker)
    schedules = _load_filings(days, _FORMS_13D, "Schedule 13D", tracker)
    progress(f"Parsing {len(form4s)} Form 4 and {len(schedules)} Schedule 13D filings.")

    parsed = _parse_all(form4s, parse_form4, "form4_parse_failed", tracker)
    purchases = [row for rows in parsed for row in rows]
    for row in purchases:
        row["ticker"] = clean_issuer_ticker(row.pop("issuer_ticker_raw"), row["cik"])
    blocks = _parse_all(schedules, parse_13d, "schedule_13d_parse_failed", tracker)
    for row in blocks:
        row["ticker"] = ticker_for_cik(row["cik"])

    kept = filter_by_market_cap(purchases + blocks, universe, market, tracker, verbose=args.verbose)
    purchases = [row for row in kept if row["kind"] == "insider_purchase"]
    for row in purchases:
        row["outstanding_fraction"] = ratio(row["shares"], market.shares_outstanding(row["ticker"]))
    progress(f"Computing price context for {len(purchases)} purchases.")
    tag_move_context(purchases, args.zscore, tracker)

    tracker.extend(purchases)
    tracker.extend(detect_clusters(purchases))
    tracker.extend(row for row in kept if row["kind"] == "schedule_13d")
