"""Yahoo Finance market data adapter: quotes, bars, returns, peers, estimates, calendars.

Yahoo mixes percentage points and fractions, and reports listing-currency prices next to
reporting-currency financials. This module normalizes every rate to a decimal fraction and never
substitutes one currency label for the other.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from secstack.core import CliError, clean_value, suppress_library_noise

SOURCE = {"provider": "yfinance"}
OTC_EXCHANGES = frozenset({"OID", "OQB", "OQX", "PNK", "OEM"})
STALE_SHORT_DAYS = 90
RETURN_WINDOWS = {"1m": 30, "3m": 91, "6m": 182, "1y": 365, "3y": 1095, "5y": 1825}
HORIZONS = ("0q", "+1q", "0y", "+1y")
_ADV_SESSIONS = 20
_MAX_WORKERS = 8
_NEW_YORK = ZoneInfo("America/New_York")
_SESSION_FINAL_TIME = time(16, 15)
_SYMBOL_RE = re.compile(r"^[A-Za-z0-9.^=-]{1,15}$")

FetchResult = tuple[str, Any]


@contextlib.contextmanager
def _strict_yfinance() -> Iterator[None]:
    """Silence yfinance while making it raise HTTP failures instead of returning empty data."""
    import yfinance as yf

    previous = yf.config.debug.hide_exceptions
    with suppress_library_noise():
        yf.config.debug.hide_exceptions = False
        try:
            yield
        finally:
            yf.config.debug.hide_exceptions = previous


def _translate_error(exc: Exception, target: str) -> CliError:
    if isinstance(exc, CliError):
        return exc
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status == 404:
        return CliError("not_found", f"Yahoo has no such data for {target}.", target=target)
    if status == 429 or type(exc).__name__ == "YFRateLimitError":
        return CliError("rate_limited", "Yahoo rate limit hit.", target=target, retryable=True)
    return CliError(
        "yahoo_error", f"{type(exc).__name__}: {exc}", target=target, retryable=status is None
    )


def _fan_out(items: Sequence[str], fetch: Callable[[str], Any]) -> list[FetchResult]:
    """Run fetch per item in threads; each result is the value or a CliError."""

    def guarded(item: str) -> FetchResult:
        try:
            return item, fetch(item)
        except Exception as exc:
            return item, _translate_error(exc, item)

    if not items:
        return []
    # Noise suppression swaps global streams, so it must wrap the pool rather than each thread.
    with _strict_yfinance(), ThreadPoolExecutor(min(_MAX_WORKERS, len(items))) as pool:
        return list(pool.map(guarded, items))


def _number(value: Any) -> int | float | None:
    cleaned = clean_value(value)
    if isinstance(cleaned, bool) or not isinstance(cleaned, (int, float)):
        return None
    return cleaned


def _epoch(value: Any) -> datetime | None:
    seconds = _number(value)
    return None if seconds is None else datetime.fromtimestamp(seconds, tz=UTC)


def _is_otc(exchange: str | None, full_exchange: str | None) -> bool | None:
    if not exchange and not full_exchange:
        return None
    code = (exchange or "").upper()
    full = (full_exchange or "").upper()
    return (
        code in OTC_EXCHANGES
        or code.startswith("OTC")
        or full.startswith("OTC")
        or "GREY" in f"{code} {full}"
    )


def _verified_info(symbol: str) -> dict[str, Any]:
    import yfinance as yf

    info = yf.Ticker(symbol).info or {}
    returned = info.get("symbol")
    if not returned:
        raise CliError("not_found", f"Yahoo returned no quote for {symbol}.", target=symbol)
    if str(returned).upper() != symbol:
        raise CliError(
            "symbol_mismatch",
            f"Requested {symbol} but Yahoo returned {returned}.",
            target=symbol,
            candidates=[returned],
        )
    return info


def _build_quote(symbol: str, info: dict[str, Any]) -> dict[str, Any]:
    warnings: list[dict[str, str]] = []
    exchange = info.get("exchange")
    full_exchange = info.get("fullExchangeName")
    quote_currency = info.get("currency")
    financial_currency = info.get("financialCurrency")

    price = _number(info.get("currentPrice"))
    if price is None:
        price = _number(info.get("regularMarketPrice"))
    yield_points = _number(info.get("dividendYield"))

    short_at = _epoch(info.get("dateShortInterest"))
    if short_at is not None:
        age = (datetime.now(UTC) - short_at).days
        if age > STALE_SHORT_DAYS:
            warnings.append(
                {
                    "code": "stale_short_interest",
                    "message": f"Short interest is dated {short_at.date()} ({age} days old).",
                }
            )
    if quote_currency and financial_currency and quote_currency != financial_currency:
        warnings.append(
            {
                "code": "mixed_currency",
                "message": (
                    f"Quoted in {quote_currency} but reports in {financial_currency}; vendor_ev "
                    "and trailing_dividend_yield_fraction may mix currencies."
                ),
            }
        )

    return {
        "kind": "quote",
        "ticker": symbol,
        "name": info.get("longName") or info.get("shortName"),
        "exchange": exchange,
        "full_exchange": full_exchange,
        "quote_type": info.get("quoteType"),
        "is_otc": _is_otc(exchange, full_exchange),
        "quote_currency": quote_currency,
        "financial_currency": financial_currency,
        "price": price,
        "quote_at": _epoch(info.get("regularMarketTime")),
        "market_cap": _number(info.get("marketCap")),
        "vendor_ev": _number(info.get("enterpriseValue")),
        "shares_outstanding": _number(info.get("sharesOutstanding")),
        "implied_shares": _number(info.get("impliedSharesOutstanding")),
        "float_shares": _number(info.get("floatShares")),
        "high_52w": _number(info.get("fiftyTwoWeekHigh")),
        "low_52w": _number(info.get("fiftyTwoWeekLow")),
        "beta": _number(info.get("beta")),
        # Yahoo gives dividendYield in percentage points but the trailing yield as a fraction.
        "dividend_yield_fraction": None if yield_points is None else yield_points / 100,
        "trailing_dividend_yield_fraction": _number(info.get("trailingAnnualDividendYield")),
        "short": {
            "as_of": short_at.date() if short_at else None,
            "shares": _number(info.get("sharesShort")),
            "prior_shares": _number(info.get("sharesShortPriorMonth")),
            "float_fraction": _number(info.get("shortPercentOfFloat")),
            "outstanding_fraction": _number(info.get("sharesPercentSharesOut")),
            "days_to_cover": _number(info.get("shortRatio")),
        },
        "ownership": {
            "insider_fraction": _number(info.get("heldPercentInsiders")),
            "institutional_fraction": _number(info.get("heldPercentInstitutions")),
        },
        "sector_key": info.get("sectorKey"),
        "industry_key": info.get("industryKey"),
        "warnings": warnings,
        "source": dict(SOURCE),
    }


def fetch_quotes(symbols: Sequence[str]) -> list[FetchResult]:
    """Fetch one identity-verified quote record (or CliError) per symbol."""
    return _fan_out(symbols, lambda s: _build_quote(s, _verified_info(s)))


def _fetch_frames(
    symbols: Sequence[str],
    *,
    period: str | None = None,
    start: date | None = None,
    end: date | None = None,
) -> list[FetchResult]:
    """Download daily frames, keeping only completed sessions; end is inclusive."""
    if not symbols:
        return []
    import yfinance as yf

    window: dict[str, Any] = {}
    if start is not None:
        window["start"] = start.isoformat()
    elif period is not None:
        window["period"] = period
    if end is not None:
        window["end"] = (end + timedelta(days=1)).isoformat()  # Yahoo's end is exclusive
    try:
        with suppress_library_noise():
            data = yf.download(
                list(symbols),
                auto_adjust=False,
                actions=True,
                group_by="ticker",
                progress=False,
                **window,
            )
    except Exception as exc:
        return [(s, _translate_error(exc, s)) for s in symbols]

    now = datetime.now(_NEW_YORK)
    results: list[FetchResult] = []
    available = set() if data is None else set(data.columns.get_level_values(0))
    for symbol in symbols:
        frame = None
        if symbol in available:
            frame = data[symbol]
            frame = frame[frame["Close"].notna()].sort_index()
            if now.time() < _SESSION_FINAL_TIME:
                frame = frame[[ts.date() < now.date() for ts in frame.index]]
        if frame is None or frame.empty:
            results.append(
                (
                    symbol,
                    CliError(
                        "no_price_data",
                        f"Yahoo returned no completed daily bars for {symbol} in this window.",
                        target=symbol,
                    ),
                )
            )
        else:
            results.append((symbol, frame))
    return results


def fetch_bars(
    symbols: Sequence[str],
    *,
    period: str | None = None,
    start: date | None = None,
    end: date | None = None,
) -> list[FetchResult]:
    """Fetch completed daily bars as a record list (or CliError) per symbol."""
    results: list[FetchResult] = []
    for symbol, frame in _fetch_frames(symbols, period=period, start=start, end=end):
        if isinstance(frame, CliError):
            results.append((symbol, frame))
            continue
        bars = []
        for ts, row in frame.iterrows():
            volume = _number(row.get("Volume"))
            bars.append(
                {
                    "kind": "bar",
                    "ticker": symbol,
                    "session_date": ts.date(),
                    "open": _number(row.get("Open")),
                    "high": _number(row.get("High")),
                    "low": _number(row.get("Low")),
                    "close": _number(row.get("Close")),
                    "adj_close": _number(row.get("Adj Close")),
                    "volume": None if volume is None else int(volume),
                    "cash_dividend": _number(row.get("Dividends")) or 0.0,
                    "split_ratio": _number(row.get("Stock Splits")) or None,
                    "source": dict(SOURCE),
                }
            )
        results.append((symbol, bars))
    return results


def _change(end_value: Any, start_value: Any) -> float | None:
    last, first = _number(end_value), _number(start_value)
    return None if last is None or not first else last / first - 1


def _build_returns(symbol: str, frame: Any) -> dict[str, Any]:
    sessions = [ts.date() for ts in frame.index]
    last = frame.iloc[-1]
    windows: dict[str, Any] = {}
    for label, days in RETURN_WINDOWS.items():
        target = sessions[-1] - timedelta(days=days)
        position = sum(1 for session in sessions if session <= target) - 1
        if position < 0:  # Listed after the window opened
            windows[label] = {
                "start_session": None,
                "price_return_fraction": None,
                "total_return_proxy_fraction": None,
            }
            continue
        first = frame.iloc[position]
        windows[label] = {
            "start_session": sessions[position],
            "price_return_fraction": _change(last["Close"], first["Close"]),
            "total_return_proxy_fraction": _change(last["Adj Close"], first["Adj Close"]),
        }
    recent = frame[frame["Volume"].notna()].tail(_ADV_SESSIONS)
    return {
        "kind": "market_returns",
        "ticker": symbol,
        "end_session": sessions[-1],
        "last_close": _number(last["Close"]),
        "adv20_shares": _number(recent["Volume"].mean()),
        "adv20_notional": _number((recent["Close"] * recent["Volume"]).mean()),
        "adv20_observations": len(recent),
        "returns": windows,
        "source": dict(SOURCE),
    }


def fetch_returns(symbols: Sequence[str], *, end: date | None = None) -> list[FetchResult]:
    """Compute trailing returns and 20-session liquidity (or CliError) per symbol."""
    # Six years guarantees a session on or before the 5Y boundary.
    start = (end or datetime.now(_NEW_YORK).date()) - timedelta(days=6 * 366)
    return [
        (s, f if isinstance(f, CliError) else _build_returns(s, f))
        for s, f in _fetch_frames(symbols, start=start, end=end)
    ]


def _taxonomy() -> dict[str, list[str]]:
    from yfinance.const import SECTOR_INDUSTY_MAPPING_LC

    return SECTOR_INDUSTY_MAPPING_LC


def _resolve_group(target: str, level: str | None) -> tuple[str, str, str | None]:
    """Resolve a ticker or lowercase Yahoo key to (level, key, ticker)."""
    from secstack.core import normalize_yahoo_symbol

    taxonomy = _taxonomy()
    # Keys match case-sensitively, so `gold` is the industry and `GOLD` the ticker.
    if target in taxonomy:
        if level == "industry":
            raise CliError(
                "level_mismatch",
                f"{target} is a sector key; pass an industry key or --level sector.",
                target=target,
                candidates=taxonomy[target],
            )
        return "sector", target, None
    for sector, industries in taxonomy.items():
        if target in industries:
            return ("sector", sector, None) if level == "sector" else ("industry", target, None)
    if not _SYMBOL_RE.match(target):
        raise CliError("unknown_key", f"Unknown Yahoo sector/industry: {target}", target=target)
    symbol = normalize_yahoo_symbol(target)
    chosen = level or "industry"
    key = _verified_info(symbol).get(f"{chosen}Key")
    if not key:
        raise CliError("no_taxonomy", f"Yahoo has no {chosen} for {symbol}.", target=target)
    return chosen, key, symbol


def _fetch_group(target: str, level: str | None) -> list[dict[str, Any]]:
    import yfinance as yf

    chosen, key, symbol = _resolve_group(target, level)
    group = yf.Sector(key) if chosen == "sector" else yf.Industry(key)
    companies = group.top_companies
    if companies is None or companies.empty:
        raise CliError("no_peers", f"Yahoo returned no companies for {key}.", target=target)
    overview = group.overview or {}
    shared = {
        "level": chosen,
        "group_key": key,
        "group_name": group.name,
        "group_symbol": group.symbol,
        "sector_key": key if chosen == "sector" else group.sector_key,
        "sector_name": group.name if chosen == "sector" else group.sector_name,
        "group_market_cap": _number(overview.get("market_cap")),
        "group_companies_count": _number(overview.get("companies_count")),
    }
    return [
        {
            "kind": "peer",
            "target": target,
            "ticker": str(peer),
            "name": clean_value(row.get("name")),
            "is_target": str(peer) == symbol,
            "rating": clean_value(row.get("rating")),
            "market_weight_fraction": _number(row.get("market weight")),
            **shared,
            "source": dict(SOURCE),
        }
        for peer, row in companies.iterrows()
    ]


def fetch_peers(targets: Sequence[str], *, level: str | None = None) -> list[FetchResult]:
    """Fetch Yahoo's top companies for each ticker's or key's industry or sector."""
    return _fan_out(targets, lambda t: _fetch_group(t, level))


def _fetch_estimates(symbol: str) -> list[dict[str, Any]]:
    import yfinance as yf

    ticker = yf.Ticker(symbol)
    trend = ticker.eps_trend
    records = []
    for metric, table, year_ago in (
        ("eps", ticker.earnings_estimate, "yearAgoEps"),
        ("revenue", ticker.revenue_estimate, "yearAgoRevenue"),
    ):
        if table is None or table.empty:
            continue
        for horizon in HORIZONS:
            if horizon not in table.index:
                continue
            row = table.loc[horizon]
            prior: Any = {}
            if metric == "eps" and trend is not None and horizon in trend.index:
                prior = trend.loc[horizon]
            records.append(
                {
                    "kind": "estimate",
                    "ticker": symbol,
                    "metric": metric,
                    "horizon": horizon,
                    "currency": clean_value(row.get("currency")),
                    "methodology": clean_value(row.get("methodology")),
                    "avg": _number(row.get("avg")),
                    "low": _number(row.get("low")),
                    "high": _number(row.get("high")),
                    "analysts": _number(row.get("numberOfAnalysts")),
                    "year_ago": _number(row.get(year_ago)),
                    "growth_fraction": _number(row.get("growth")),
                    # Consensus as it stood N days ago; Yahoo publishes this for EPS only.
                    "revisions": {
                        f"{days}d": _number(prior.get(f"{days}daysAgo")) for days in (7, 30, 60, 90)
                    },
                    "source": dict(SOURCE),
                }
            )
    if not records:
        raise CliError("no_estimates", f"Yahoo has no estimates for {symbol}.", target=symbol)
    return records


def fetch_estimates(symbols: Sequence[str]) -> list[FetchResult]:
    """Fetch EPS and revenue consensus records (or CliError) per symbol."""
    return _fan_out(symbols, _fetch_estimates)


def _fetch_calendar(symbol: str) -> dict[str, Any]:
    import yfinance as yf

    calendar = yf.Ticker(symbol).calendar
    if not calendar:
        raise CliError("no_calendar", f"Yahoo has no calendar for {symbol}.", target=symbol)
    return {
        "kind": "calendar",
        "ticker": symbol,
        "earnings_dates": list(calendar.get("Earnings Date") or []),
        "is_earnings_date_estimate": calendar.get("Is Earnings Date Estimate"),
        "ex_dividend_date": calendar.get("Ex-Dividend Date"),
        "dividend_date": calendar.get("Dividend Date"),
        "source": dict(SOURCE),
    }


def fetch_calendars(symbols: Sequence[str]) -> list[FetchResult]:
    """Fetch the earnings and dividend calendar (or CliError) per symbol."""
    return _fan_out(symbols, _fetch_calendar)
