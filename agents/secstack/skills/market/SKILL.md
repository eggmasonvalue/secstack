---
name: market
description: >-
  Retrieve live Yahoo Finance market data and earnings-call transcripts for US-listed
  (exchange and OTC) equities: quotes, daily OHLCV bars, trailing returns and ADV liquidity,
  industry/sector peer tables, consensus estimates, event calendars, and cached transcripts
  with offline speaker-turn search.
---

# Market

Pull live market context via `secstack market` and earnings-call transcripts via `secstack calls`. Every command emits flat homogeneous JSONL on stdout (`--format jsonl|json|csv|table`, `--fields`, `--output-limit`, `--out`), accepts multiple positional tickers or `-` on stdin, and normalizes all rates to decimal `*_fraction` fields.

## Market Data (`secstack market`)

```bash
# Live quote snapshot (price, market cap, shares, short interest, ownership, OTC flag)
secstack market quote NVR AAPL --format table

# Completed daily OHLCV bars with dividends and split ratios
secstack market bars NVR --period 2y
secstack market bars NVR --from 2025-01-01 --to 2025-12-31

# Trailing price & total-return proxies (1m/3m/6m/1y/3y/5y) + 20-session ADV
secstack market returns NVR --to 2026-06-15

# Yahoo industry or sector peer table (accepts tickers or lowercase Yahoo keys)
secstack market peers NVR
secstack market peers semiconductors --level industry

# Consensus EPS and revenue estimates (0q, +1q, 0y, +1y) and upcoming dates
secstack market estimates NVR --format table
secstack market calendar NVR
```

### Important Data Semantics

- **Venue-derived `is_otc`:** `market quote` derives `is_otc` from Yahoo's exchange codes (`OID`, `OQB`, `OQX`, `PNK`, `OEM`, `OTC*`, or `GREY`), returning `null` if Yahoo omits exchange metadata. Thinly traded OTC tickers may have sparse bars, missing estimates, or absent Yahoo snapshots.
- **Currency separation:** `quote_currency` (listing currency) and `financial_currency` (reporting currency) are kept strictly distinct. When they differ (common on US-listed ADRs/FPIs), `warnings` includes `mixed_currency` because `vendor_ev` and `trailing_dividend_yield_fraction` may mix currencies.
- **`vendor_ev` and share counts:** `vendor_ev` is Yahoo's raw `enterpriseValue` and frequently lags debt issuances, multi-class share counts, preferred claims, or ADR ratios. `shares_outstanding`, `implied_shares`, and `float_shares` can diverge on dual-class issuers — treat Yahoo shares and `vendor_ev` as orientation only, and build the enterprise-to-equity bridge from primary SEC filings (`edgar`).
- **Stale short interest:** Check `short.as_of`. If Yahoo's short-interest date is older than 90 days, `warnings` emits `stale_short_interest`.
- **Completed sessions only:** `market bars` and `market returns` exclude today's in-progress US session before 16:15 America/New_York so trailing returns and 20-session ADV (`adv20_shares`, `adv20_notional`) are reproducible.

## Earnings-Call Transcripts (`secstack calls`)

Transcripts are fetched from Yahoo Finance (Quartr) via `agent-browser` and cached atomically under `./sec-cache/calls/<TICKER>/<Q>-FY<YYYY>.md` alongside structured speaker-turn JSONL (`<Q>-FY<YYYY>.turns.jsonl`).

```bash
# List available periods on Yahoo, or list local cache offline
secstack calls list NVR
secstack calls list NVR --cached-only

# Download latest N calls or a specific fiscal period (emits artifact pointers)
secstack calls get NVR --latest 4
secstack calls get NVR --year 2025 --quarter Q3

# Search cached speaker turns offline (omit tickers to search all cached issuers)
secstack calls search "lot options" NVR --section qa
secstack calls search "margin|inventory" NVR LEN --last 4 --speaker "CEO" --regex
```

- Each Yahoo speaker block is stored as one turn record, so long prepared remarks span consecutive records.
- Quartr transcripts are third-party transcriptions and occasionally mis-transcribe numbers or proper nouns; cross-check load-bearing figures against the issuer's 8-K release or 10-Q/10-K.

## Composing Pipelines

```bash
# Pull peer tickers, then quote and rank by 20-session dollar liquidity
secstack market peers NVR --fields ticker \
  | secstack market returns - --fields ticker,last_close,adv20_notional,returns.1y.price_return_fraction --format table

# Download the latest 2 calls for a peer cohort and grep offline for a theme
secstack market peers NVR --fields ticker --output-limit 5 \
  | secstack calls get - --latest 2
secstack calls search "incentives" --section qa --format table
```

## Direct `yfinance` Escape Hatch

For option chains, custom bar intervals, holder tables, or other Yahoo fields outside the bundled commands, drop into the locked environment directly:

```bash
secstack python -c '
import yfinance as yf
t = yf.Ticker("NVR")
print("EXPIRATIONS:", t.options[:5])
print("INFO KEYS:", sorted((t.info or {}).keys()))
'
```
