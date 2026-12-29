"""Config-driven Yahoo equity screens plus the market-cap universe shared by all scanners.

Yahoo's ``lastclose52weeklow`` and ``lastclose52weekhigh`` screener fields are absolute prices,
so 52-week proximity is evaluated locally from quote fields. Ownership and short-interest
screener fields take percentage points.
"""

from __future__ import annotations

import argparse
import difflib
import json
import math
import operator
import re
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from importlib import resources
from pathlib import Path
from typing import Any

from secstack.core import (
    EXIT_USAGE,
    CliError,
    RunTracker,
    canonical_cik,
    emit_diagnostic,
    file_lock,
    normalize_yahoo_symbol,
    read_json_locked,
    suppress_library_noise,
    write_json_atomic,
)

_WORKERS = 8
_AD_HOC = "ad-hoc"
_PAGE_SIZE = 250  # Yahoo's maximum page
_MAX_OFFSET = 10_000
_INFO_BATCH = 25
_MAX_INFO_LOOKUPS = 500  # Per screen, when a local filter needs per-ticker snapshots.
_MCAP_TTL_SECONDS = 24 * 3600
_OPS: dict[str, Callable[[float, Any], bool]] = {
    "eq": operator.eq,
    "gt": operator.gt,
    "gte": operator.ge,
    "lt": operator.lt,
    "lte": operator.le,
    "btwn": lambda value, bounds: bounds[0] <= value <= bounds[1],
}
# Record fields copied from the per-ticker Yahoo snapshot.
_FUNDAMENTALS = {
    "enterprise_value": "enterpriseValue",
    "ev_to_ebitda": "enterpriseToEbitda",
    "ev_to_revenue": "enterpriseToRevenue",
    "gross_margin_fraction": "grossMargins",
    "operating_margin_fraction": "operatingMargins",
    "roe_fraction": "returnOnEquity",
    "roa_fraction": "returnOnAssets",
    "total_cash": "totalCash",
    "total_debt": "totalDebt",
    "free_cashflow": "freeCashflow",
}
# Local-filter fields that never need the per-ticker snapshot.
_QUOTE_FIELDS = frozenset(
    "price_to_low_52w price_to_high_52w price market_cap high_52w low_52w "
    "pct_above_52w_low_fraction pct_below_52w_high_fraction trailing_pe pb "
    "dividend_yield_fraction change_52w_fraction avg_daily_volume_3m".split()
)


def to_number(value: Any) -> float | None:
    """Return a finite float, or None for missing and non-numeric values."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def ratio(numerator: Any, denominator: Any) -> float | None:
    """Divide two values, returning None unless the denominator is positive."""
    top, bottom = to_number(numerator), to_number(denominator)
    if top is None or bottom is None or bottom <= 0:
        return None
    return top / bottom


def parse_day(value: str, flag: str) -> date:
    """Parse YYYY-MM-DD, ``today``, or ``yesterday`` in SEC (US Eastern) time."""
    text = value.strip().lower()
    if text in ("today", "yesterday"):
        try:
            from zoneinfo import ZoneInfo

            today = datetime.now(ZoneInfo("America/New_York")).date()
        except Exception:
            today = (datetime.now(UTC) - timedelta(hours=5)).date()
        return today - timedelta(days=int(text == "yesterday"))
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError as exc:
        raise CliError(
            "invalid_date", f"{flag} must be YYYY-MM-DD, got {value!r}.", exit_code=EXIT_USAGE
        ) from exc


def sec_source(cik: str | None, accession: str, form: str | None) -> dict[str, Any]:
    """Build the provenance object for an SEC filing."""
    url = None
    if cik and accession:
        compact = accession.replace("-", "")
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{compact}/{accession}-index.html"
    return {"provider": "sec_edgar", "accession": accession, "form": form, "url": url}


def ticker_for_cik(cik: str | None) -> str | None:
    """Map a CIK to its primary SEC-listed ticker in Yahoo form, or None."""
    if not cik:
        return None
    with suppress_library_noise():
        from edgar.reference.tickers import find_ticker

        ticker = find_ticker(cik)
    return normalize_yahoo_symbol(str(ticker)) if ticker else None


@dataclass(frozen=True, slots=True)
class Universe:
    """Inclusive market-cap bounds; a None bound is open."""

    min_mcap: float | None = None
    max_mcap: float | None = None

    @property
    def active(self) -> bool:
        """Whether any market-cap bound applies."""
        return self.min_mcap is not None or self.max_mcap is not None

    def contains(self, market_cap: float) -> bool:
        """Return whether a market cap lies within the bounds."""
        return (self.min_mcap is None or market_cap >= self.min_mcap) and (
            self.max_mcap is None or market_cap <= self.max_mcap
        )


def load_screens(path: str | None = None) -> dict[str, Any]:
    """Load packaged screen definitions or an alternate JSON file."""
    try:
        if path:
            text = Path(path).expanduser().read_text(encoding="utf-8")
        else:
            text = (
                resources.files("secstack")
                .joinpath("data", "screens.json")
                .read_text(encoding="utf-8")
            )
        config = json.loads(text)
        for screen in config["screens"]:
            if not isinstance(screen["id"], str):
                raise TypeError("screen id must be a string")
            for rule in [*screen.get("filters", []), *(screen.get("local_filter") or [])]:
                _ = rule["field"], rule["op"], rule["value"]
            for rule in screen.get("local_filter") or []:
                if rule["op"] not in _OPS:
                    raise ValueError(f"unsupported local_filter op {rule['op']!r}")
                bounds = rule["value"] if rule["op"] == "btwn" else [rule["value"]]
                if not isinstance(bounds, list) or any(to_number(b) is None for b in bounds):
                    raise ValueError(f"local_filter value must be numeric: {rule['value']!r}")
                if rule["op"] == "btwn" and len(bounds) != 2:
                    raise ValueError("local_filter btwn takes [low, high]")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CliError(
            "invalid_screens_file",
            f"Cannot load screens: {exc!r}",
            target=path,
            exit_code=EXIT_USAGE,
        ) from exc
    return config


def resolve_universe(
    args: argparse.Namespace,
    config: dict[str, Any] | None = None,
    screen: dict[str, Any] | None = None,
) -> Universe:
    """Combine explicit CLI bounds with the defaults in `config`, if given.

    Explicit bounds survive ``--no-mcap-filter``.
    """
    low, high = args.min_mcap, args.max_mcap
    for flag, value in (("--min-mcap", low), ("--max-mcap", high)):
        if value is not None and (not math.isfinite(value) or value < 0):
            raise CliError(
                "invalid_market_cap", f"{flag} must be a non-negative number.", exit_code=EXIT_USAGE
            )
    if config is not None and not args.no_mcap_filter:
        defaults = config.get("universe", {})
        if low is None:
            floors = [defaults.get("market_cap_min"), (screen or {}).get("market_cap_min")]
            low = max((f for f in floors if f is not None), default=None)
            # A default floor must not empty an explicit lower ceiling.
            if low is not None and args.max_mcap is not None and low >= args.max_mcap:
                low = None
        if high is None:
            high = defaults.get("market_cap_max")
            if high is not None and args.min_mcap is not None and high <= args.min_mcap:
                high = None
    if low is not None and high is not None and low > high:
        raise CliError(
            "invalid_market_cap", "--min-mcap must not exceed --max-mcap.", exit_code=EXIT_USAGE
        )
    return Universe(low, high)


class MarketDataCache:
    """24-hour Yahoo market-cap cache, merged under a file lock when saved."""

    def __init__(self, root: Path) -> None:
        """Load cached entries from ``<root>/mcap_cache.json``."""
        self.path = root / "mcap_cache.json"
        data = read_json_locked(self.path, default={})
        self._data: dict[str, dict[str, Any]] = data if isinstance(data, dict) else {}
        self._new: dict[str, dict[str, Any]] = {}

    def _fresh(self, ticker: str) -> dict[str, Any] | None:
        entry = self._data.get(ticker)
        if isinstance(entry, dict) and (
            (to_number(entry.get("ts")) or 0) > time.time() - _MCAP_TTL_SECONDS
        ):
            return entry
        return None

    def prefetch(self, tickers: Iterable[str]) -> None:
        """Fetch and persist entries for tickers that are not freshly cached."""
        missing = sorted({t for t in tickers if self._fresh(t) is None})
        if not missing:
            return
        with suppress_library_noise():
            import yfinance as yf

            def fetch(ticker: str) -> tuple[str, dict[str, Any] | None]:
                try:
                    info = yf.Ticker(ticker).info or {}
                except Exception:
                    return ticker, None
                mcap = to_number(info.get("marketCap"))
                if mcap is None:
                    return ticker, None
                return ticker, {
                    "mcap": mcap,
                    "sector": info.get("sector"),
                    "shares_out": to_number(info.get("sharesOutstanding")),
                    "ts": time.time(),
                }

            with ThreadPoolExecutor(_WORKERS) as pool:
                for ticker, entry in pool.map(fetch, missing):
                    if entry is not None:
                        self._data[ticker] = self._new[ticker] = entry
        self.save()

    def save(self) -> None:
        """Merge newly fetched entries into the shared cache file."""
        if not self._new:
            return
        with file_lock(self.path.with_suffix(".lock")):
            current = read_json_locked(self.path, default={})
            merged = current if isinstance(current, dict) else {}
            merged.update(self._new)
            write_json_atomic(self.path, merged)
        self._new = {}

    def market_cap(self, ticker: str | None) -> float | None:
        """Return the fresh cached market cap, or None when unresolved."""
        entry = self._fresh(ticker) if ticker else None
        return to_number(entry.get("mcap")) if entry else None

    def shares_outstanding(self, ticker: str | None) -> float | None:
        """Return the fresh cached shares outstanding, or None."""
        entry = self._fresh(ticker) if ticker else None
        return to_number(entry.get("shares_out")) if entry else None


def filter_by_market_cap(
    rows: list[dict[str, Any]],
    universe: Universe,
    market: MarketDataCache,
    tracker: RunTracker,
    *,
    verbose: bool = False,
) -> list[dict[str, Any]]:
    """Set ``market_cap`` on rows and keep those in the universe, disclosing unresolved caps.

    An unbounded universe makes no Yahoo calls, so caps are null unless freshly cached.
    """
    if universe.active:
        market.prefetch(row["ticker"] for row in rows if row.get("ticker"))
    kept = []
    unresolved: set[str] = set()
    unlisted = 0
    for row in rows:
        mcap = row["market_cap"] = market.market_cap(row.get("ticker"))
        if not universe.active:
            kept.append(row)
        elif not row.get("ticker"):
            unlisted += 1
        elif mcap is None:
            unresolved.add(row["ticker"])
        elif universe.contains(mcap):
            kept.append(row)
    if unresolved:
        tracker.warn(
            "market_cap_unresolved",
            f"Omitted {len(unresolved)} ticker(s) without a Yahoo market cap; "
            "drop --min-mcap/--max-mcap to include them.",
            extra={"tickers": sorted(unresolved)},
        )
    if verbose and unlisted:
        emit_diagnostic(
            "info", "issuer_unlisted", f"Excluded {unlisted} row(s) whose issuer has no ticker."
        )
    return kept


def screen_definitions(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Return ``screen_def`` records for every configured screen."""
    return [
        {
            "kind": "screen_def",
            "id": screen["id"],
            "name": screen.get("name"),
            "description": screen.get("description"),
            "sort_field": screen.get("sort", {}).get("field"),
            "sort_asc": screen.get("sort", {}).get("asc", True),
            "local_filter": screen.get("local_filter"),
        }
        for screen in config["screens"]
    ]


def _parse_number(text: str, spec: str) -> float:
    number = to_number(text)
    if number is None:
        raise CliError(
            "invalid_filter", f"Expected a number in {spec!r}, got {text!r}.", exit_code=EXIT_USAGE
        )
    return number


def parse_filter(spec: str) -> dict[str, Any]:
    """Parse ``FIELD:OP:VALUE`` into a screen rule; ``btwn`` takes ``LOW,HIGH``."""
    parts = [part.strip() for part in spec.split(":", 2)]
    if len(parts) != 3 or not all(parts) or parts[1].lower() not in _OPS:
        raise CliError(
            "invalid_filter",
            f"Expected FIELD:OP:VALUE with op {'|'.join(_OPS)}, got {spec!r}.",
            exit_code=EXIT_USAGE,
        )
    name, op, text = parts[0], parts[1].lower(), parts[2]
    if op == "btwn":
        value: Any = [_parse_number(part, spec) for part in text.split(",")]
        if len(value) != 2:
            raise CliError(
                "invalid_filter", f"btwn takes LOW,HIGH, got {spec!r}.", exit_code=EXIT_USAGE
            )
    elif op == "eq":
        number = to_number(text)
        value = text if number is None else number
    else:
        value = _parse_number(text, spec)
    return {"field": name, "op": op, "value": value}


def parse_sort(spec: str) -> dict[str, Any]:
    """Parse ``FIELD[:asc|desc]`` into a screen sort, descending by default."""
    name, _, direction = (part.strip() for part in spec.partition(":"))
    if not name or direction.lower() not in ("", "asc", "desc"):
        raise CliError(
            "invalid_sort", f"Expected FIELD[:asc|desc], got {spec!r}.", exit_code=EXIT_USAGE
        )
    return {"field": name, "asc": direction.lower() == "asc"}


def _build_query(screen: dict[str, Any], universe: Universe, region: str) -> Any:
    """Build the Yahoo query, rejecting unknown fields and values before any request."""
    import yfinance as yf

    probe = yf.EquityQuery("eq", ["region", region])
    known = {name for group in probe.valid_fields.values() for name in group}
    rules = screen.get("filters", [])
    names = [rule["field"] for rule in rules]
    sort_field = screen.get("sort", {}).get("field")
    for name in [*names, *([sort_field] if sort_field else [])]:
        if name not in known:
            close = difflib.get_close_matches(name, known, n=8, cutoff=0.5)
            raise CliError(
                "unknown_screen_field",
                f"Yahoo has no equity screener field {name!r}.",
                target=screen["id"],
                candidates=sorted({*close, *(k for k in known if name.lower() in k)}),
                exit_code=EXIT_USAGE,
            )
    # An explicit region rule replaces the default region.
    conditions = [] if "region" in names else [probe]
    if universe.min_mcap is not None:
        conditions.append(yf.EquityQuery("gte", ["intradaymarketcap", universe.min_mcap]))
    if universe.max_mcap is not None:
        conditions.append(yf.EquityQuery("lte", ["intradaymarketcap", universe.max_mcap]))
    for rule in rules:
        value = rule["value"]
        operands = value if isinstance(value, list) else [value]
        try:
            if isinstance(value, str) and rule["field"] not in probe.valid_values:
                raise ValueError(f"{rule['field']} takes a number, got {value!r}")
            conditions.append(yf.EquityQuery(rule["op"], [rule["field"], *operands]))
        except (TypeError, ValueError) as exc:
            raise CliError(
                "invalid_filter", str(exc), target=screen["id"], exit_code=EXIT_USAGE
            ) from exc
    return yf.EquityQuery("and", conditions) if len(conditions) > 1 else conditions[0]


def local_filter_value(field: str, quote: dict[str, Any], info: dict[str, Any]) -> float | None:
    """Resolve a local-filter field to a number.

    Fields are the 52-week price ratios, any ``screen_hit`` field (metrics by bare name), or any
    raw key of the Yahoo quote or per-ticker snapshot.
    """
    if field in ("price_to_low_52w", "price_to_high_52w"):
        extreme = "fiftyTwoWeekLow" if field == "price_to_low_52w" else "fiftyTwoWeekHigh"
        return ratio(quote.get("regularMarketPrice"), quote.get(extreme)) or None
    hit = _hit("", 0, quote, info)
    return to_number({**info, **quote, **hit["metrics"], **hit}.get(field))


def passes_local_filter(
    quote: dict[str, Any],
    rules: list[dict[str, Any]] | None,
    info: dict[str, Any] | None = None,
) -> bool:
    """Apply numeric rules to a quote and its snapshot; a missing value fails its rule."""
    for rule in rules or []:
        value = local_filter_value(rule["field"], quote, info or {})
        if value is None or not _OPS[rule["op"]](value, rule["value"]):
            return False
    return True


def _percent_to_fraction(value: Any) -> float | None:
    number = to_number(value)
    return None if number is None else number / 100.0


def _hit(screen_id: str, rank: int, quote: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    price = to_number(quote.get("regularMarketPrice"))
    low_ratio = ratio(price, quote.get("fiftyTwoWeekLow"))
    high_ratio = ratio(price, quote.get("fiftyTwoWeekHigh"))
    short_ratio = ratio(info.get("sharesShort"), info.get("sharesShortPriorMonth"))
    return {
        "kind": "screen_hit",
        "screen": screen_id,
        "rank": rank,
        "ticker": quote.get("symbol"),
        "name": quote.get("longName") or quote.get("shortName"),
        "exchange": quote.get("fullExchangeName") or quote.get("exchange"),
        "price": price,
        "market_cap": to_number(quote.get("marketCap")),
        "high_52w": to_number(quote.get("fiftyTwoWeekHigh")),
        "low_52w": to_number(quote.get("fiftyTwoWeekLow")),
        "pct_above_52w_low_fraction": None if low_ratio is None else low_ratio - 1.0,
        "trailing_pe": to_number(quote.get("trailingPE")),
        "pb": to_number(quote.get("priceToBook")),
        "ps": to_number(info.get("priceToSalesTrailing12Months")),
        # Yahoo's quote dividendYield is in percentage points.
        "dividend_yield_fraction": _percent_to_fraction(quote.get("dividendYield")),
        **{name: to_number(info.get(key)) for name, key in _FUNDAMENTALS.items()},
        "metrics": {
            "pct_below_52w_high_fraction": None if high_ratio is None else 1.0 - high_ratio,
            "change_52w_fraction": _percent_to_fraction(quote.get("fiftyTwoWeekChangePercent")),
            "avg_daily_volume_3m": to_number(quote.get("averageDailyVolume3Month")),
            "short_float_fraction": to_number(info.get("shortPercentOfFloat")),
            "short_interest_change_fraction": None if short_ratio is None else short_ratio - 1.0,
            "insider_held_fraction": to_number(info.get("heldPercentInsiders")),
            "institution_held_fraction": to_number(info.get("heldPercentInstitutions")),
            "sector": info.get("sector"),
            "currency": quote.get("currency"),
            # Denominates total_cash, total_debt, and free_cashflow; can differ for ADRs.
            "financial_currency": info.get("financialCurrency"),
        },
        "source": {"provider": "yfinance"},
    }


class _LocalFilter:
    """Applies a screen's local rules, fetching per-ticker snapshots only when a rule needs them."""

    def __init__(self, screen: dict[str, Any], info: dict[str, dict[str, Any]]) -> None:
        """Split the rules by data source; `info` is a snapshot cache shared across screens."""
        rules = screen.get("local_filter") or []
        self.quote_rules = [r for r in rules if r["field"] in _QUOTE_FIELDS]
        self.info_rules = [r for r in rules if r["field"] not in _QUOTE_FIELDS]
        self.info = info
        self.lookups = 0
        self.failed: set[str] = set()
        self.unresolved = {r["field"] for r in self.info_rules}

    @property
    def exhausted(self) -> bool:
        """Whether the snapshot budget is spent."""
        return self.lookups >= _MAX_INFO_LOOKUPS

    def select(self, quotes: list[dict[str, Any]], needed: int) -> list[dict[str, Any]]:
        """Return up to `needed` passing quotes, stopping early once the budget is spent."""
        quotes = [q for q in quotes if passes_local_filter(q, self.quote_rules)]
        if not self.info_rules:
            return quotes[:needed]
        kept: list[dict[str, Any]] = []
        for start in range(0, len(quotes), _INFO_BATCH):
            if len(kept) >= needed or self.exhausted:
                break
            batch = quotes[start : start + _INFO_BATCH]
            missing = [q["symbol"] for q in batch if q["symbol"] not in self.info]
            self.lookups += len(missing)
            self.info.update(_fetch_info(missing) if missing else {})
            self.failed.update(symbol for symbol in missing if symbol not in self.info)
            for quote in batch:
                info = self.info.get(quote["symbol"], {})
                self.unresolved -= {
                    f for f in self.unresolved if local_filter_value(f, quote, info) is not None
                }
                if passes_local_filter(quote, self.info_rules, info):
                    kept.append(quote)
        return kept[:needed]

    def report(self, screen_id: str, tracker: RunTracker) -> None:
        """Warn about candidates and rules that could not be evaluated."""
        if self.failed:
            tracker.warn(
                "enrichment_incomplete",
                f"Excluded {len(self.failed)} ticker(s) without a Yahoo snapshot to filter on.",
                target=screen_id,
                extra={"tickers": sorted(self.failed)},
            )
        if self.unresolved and self.lookups > len(self.failed):
            tracker.warn(
                "local_filter_unresolved",
                f"No candidate had a numeric value for {sorted(self.unresolved)}.",
                target=screen_id,
            )


def _fetch_quotes(
    screen: dict[str, Any],
    query: Any,
    size: int,
    info: dict[str, dict[str, Any]],
    tracker: RunTracker,
) -> list[dict[str, Any]]:
    """Page through Yahoo until ``size`` quotes pass the local filter."""
    local = _LocalFilter(screen, info)
    sort = screen.get("sort", {})
    quotes: list[dict[str, Any]] = []
    seen: set[str] = set()
    offset = 0
    while len(quotes) < size:
        if offset >= _MAX_OFFSET or local.exhausted:
            tracker.warn(
                "results_truncated",
                f"Stopped after {offset} Yahoo candidates and {local.lookups} snapshots.",
                target=screen["id"],
            )
            break
        page_size = (
            _PAGE_SIZE if screen.get("local_filter") else min(_PAGE_SIZE, size - len(quotes))
        )
        kwargs: dict[str, Any] = {"size": page_size, "offset": offset}
        if sort.get("field"):
            kwargs.update(sortField=sort["field"], sortAsc=sort.get("asc", True))
        try:
            with suppress_library_noise():
                import yfinance as yf

                result = yf.screen(query, **kwargs) or {}
        except Exception as exc:
            tracker.error(
                "screen_failed",
                f"Yahoo screen failed at offset {offset}: {exc}",
                target=screen["id"],
                retryable=not isinstance(exc, (ValueError, TypeError)),
            )
            break
        page = result.get("quotes") or []
        fresh = {q["symbol"]: q for q in page if q.get("symbol") and q["symbol"] not in seen}
        seen.update(fresh)
        quotes.extend(local.select(list(fresh.values()), size - len(quotes)))
        offset += len(page)
        if not page or (offset >= (result.get("total") or 0) and not local.exhausted):
            break
    local.report(screen["id"], tracker)
    return quotes


def _fetch_info(symbols: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Fetch per-ticker snapshots concurrently, omitting failures."""
    with suppress_library_noise():
        import yfinance as yf

        def fetch(symbol: str) -> tuple[str, dict[str, Any]]:
            try:
                return symbol, yf.Ticker(symbol).info or {}
            except Exception:
                return symbol, {}

        with ThreadPoolExecutor(_WORKERS) as pool:
            return {symbol: info for symbol, info in pool.map(fetch, symbols) if info}


def _select_screens(
    args: argparse.Namespace, config: dict[str, Any], screen_ids: list[str]
) -> dict[str, tuple[dict[str, Any], Universe]]:
    """Resolve presets, narrowed by any ``--filter``/``--sort``, or build one ad-hoc screen."""
    by_id = {screen["id"]: screen for screen in config["screens"]}
    filters = [parse_filter(spec) for spec in args.filter or []]
    sort = parse_sort(args.sort) if args.sort else None
    selected = list(by_id) if args.all else screen_ids
    if not selected:
        if not filters and sort is None:
            raise CliError(
                "missing_screen",
                "Pass at least one screen id, --filter, --sort, --all, or --list.",
                candidates=list(by_id),
                exit_code=EXIT_USAGE,
            )
        sort = sort or {"field": "intradaymarketcap", "asc": False}
        return {
            _AD_HOC: ({"id": _AD_HOC, "filters": filters, "sort": sort}, resolve_universe(args))
        }
    for screen_id in selected:
        if screen_id not in by_id:
            raise CliError(
                "unknown_screen",
                f"Unknown screen {screen_id!r}.",
                target=screen_id,
                candidates=list(by_id),
                exit_code=EXIT_USAGE,
            )
    return {
        sid: (
            {
                **by_id[sid],
                "filters": [*by_id[sid].get("filters", []), *filters],
                "sort": sort or by_id[sid].get("sort", {}),
            },
            resolve_universe(args, config, by_id[sid]),
        )
        for sid in selected
    }


def run_screens(args: argparse.Namespace, screen_ids: list[str], tracker: RunTracker) -> None:
    """Run the selected screens and add ``screen_hit`` records to the tracker."""
    if args.size < 1:
        raise CliError("invalid_size", "--size must be at least 1.", exit_code=EXIT_USAGE)
    config = load_screens(args.screens_file)
    region = config.get("universe", {}).get("region", "us")
    screens = _select_screens(args, config, screen_ids)
    queries = {
        sid: _build_query(screen, bounds, region) for sid, (screen, bounds) in screens.items()
    }
    info: dict[str, dict[str, Any]] = {}
    results = {
        sid: _fetch_quotes(screen, queries[sid], args.size, info, tracker)
        for sid, (screen, _) in screens.items()
    }
    symbols = sorted({quote["symbol"] for quotes in results.values() for quote in quotes})
    pending = [symbol for symbol in symbols if symbol not in info]
    info.update(_fetch_info(pending) if pending else {})
    missing = [symbol for symbol in symbols if symbol not in info]
    if missing:
        tracker.warn(
            "enrichment_incomplete",
            f"Yahoo snapshots were unavailable for {len(missing)} ticker(s).",
            extra={"tickers": missing},
        )
    for screen_id, quotes in results.items():
        for rank, quote in enumerate(quotes, 1):
            tracker.add(_hit(screen_id, rank, quote, info.get(quote["symbol"], {})))


_TICKER_RE = re.compile(r"[A-Z][A-Z0-9-]{0,9}")


def clean_issuer_ticker(raw: Any, cik: str | None) -> str | None:
    """Clean a filer-typed ticker (``NYSE: BRK.B, BRK.A``), falling back to the SEC CIK map."""
    text = str(raw or "").strip().upper()
    if text not in ("", "NONE", "N/A", "NA", "NULL", "-"):
        text = re.sub(r"^\(?[A-Z ]+:\s*", "", text)
        first = re.split(r"[,;/\s()]+", text.strip("() "))[0].replace(".", "-")
        if _TICKER_RE.fullmatch(first) and first != "NONE":
            return normalize_yahoo_symbol(first)
    return ticker_for_cik(cik)


def optional_cik(value: Any) -> str | None:
    """Return a canonical CIK, or None when absent or malformed."""
    try:
        return canonical_cik(value) if value and int(value) else None
    except (CliError, ValueError):
        return None
