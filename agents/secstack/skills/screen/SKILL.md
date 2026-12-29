---
name: screen
description: >-
  Discover US-listed (exchange and OTC) equity candidates via Form 4 purchase clusters,
  Schedule 13D filings, preset and ad-hoc Yahoo Finance market screens, and EDGAR full-text
  theme searches. Use for idea discovery and candidate shortlists; use edgar, market, and
  diligence when researching a known ticker.
---

# Screen

Surface US exchange and OTC equity candidates through `secstack scan` (`insiders`, `screen`, `theme`). Every route emits flat JSONL on stdout (`--format jsonl|json|csv|table`, `--fields`, `--output-limit`, `--out`) and keeps stderr silent on exit `0` (`-v` for progress). For arbitrary 8-K events, exhibits, or document-level full-text discovery without issuer deduplication, use `secstack filings search` (see `edgar/SKILL.md`).

## Universe and OTC / Microcap Coverage

- **`scan insiders` and `scan theme` are unfiltered by default.** They make no Yahoo market-cap calls and return the full US exchange + OTC universe (including pink-sheet and sub-`$50M` issuers) unless you opt in with `--min-mcap` and/or `--max-mcap` (USD).
- **`scan screen` presets apply `screens.json` default bounds (`$50M`–`$10B`, or higher screen-level `market_cap_min`).** Override per call with `--min-mcap` / `--max-mcap` (passing `--max-mcap 50000000` drops the default `$50M` floor automatically), or pass `--no-mcap-filter` to drop preset defaults. Ad-hoc `--filter`/`--sort` screens (without a preset ID) are unbounded unless `--min-mcap` / `--max-mcap` are passed.

## Routes

### Form 4 Purchase Clusters and Schedule 13Ds

```bash
secstack scan insiders --end yesterday --days 5
secstack scan insiders --days 10 --min-mcap 50000000 --max-mcap 10000000000 --zscore 2.0
```

Counts only Form 4 open-market purchases (code `P`) and emits three record kinds:

- `insider_purchase`: individual Form 4 code-`P` lines with `filed`, `trade_date`, `zscore`, and `signal` (`dip`/`rip`/`normal` from trailing 22-trading-day return measured **as of `trade_date`**, normalized against the stock's prior 252 rolling 22-day returns; default threshold `±1.5σ`).
- `insider_cluster`: issuers with code-`P` purchases by at least two distinct reporting owners in the scan window; reports exact `same_accession` (`true` when every purchase came from one jointly signed Form 4 filing) and verbatim `owners[]` (`name`, `cik`, `role`).
- `schedule_13d`: Schedule 13D and 13D/A filings in the window (inspect Item 4 via `secstack filings get` for actual purpose).

Pipe directly to Discord alerts when configured:

```bash
secstack scan insiders --days 5 | secstack notify discord - --only-new --dry-run
```

### Yahoo Finance Market Screens

Run named `screens.json` presets, build ad-hoc queries with repeatable `--filter FIELD:OP:VALUE` (`eq`, `gt`, `gte`, `lt`, `lte`, `btwn` with `LOW,HIGH`) and `--sort FIELD[:asc|desc]`, or append `--filter`/`--sort` to narrow and re-rank a preset:

```bash
# List and run bundled presets
secstack scan screen --list --format table
secstack scan screen near-52wk-low --size 25
secstack scan screen high-short-interest short-covering --min-mcap 100000000
secstack scan screen --all --size 15

# Ad-hoc Yahoo EquityQuery screen (unbounded market cap unless --min-mcap/--max-mcap given)
secstack scan screen \
  --filter pctheldinsider:gte:20 \
  --filter lastclosetevebitda.lasttwelvemonths:btwn:0,8 \
  --sort lastclosetevebitda.lasttwelvemonths:asc \
  --size 20

# Narrow a preset and override its sort
secstack scan screen near-52wk-low --filter avgdailyvol3m:gte:100000 --sort intradaymarketcap:asc --size 15
```

Bundled preset IDs: `near-52wk-low`, `high-short-interest`, `short-covering`, `insider-heavy`, `fallen-from-grace`, `low-institutional`, `forgotten`. Ad-hoc screens default to sorting by `intradaymarketcap:desc`.

Every `screen_hit` emits raw numbers and decimal `*_fraction` fields — price, 52-week range (`pct_above_52w_low_fraction`), multiples (`trailing_pe`, `pb`, `ps`), snapshot fundamentals (`enterprise_value`, `ev_to_ebitda`, `ev_to_revenue`, `gross_margin_fraction`, `operating_margin_fraction`, `roe_fraction`, `roa_fraction`, `total_cash`, `total_debt`, `free_cashflow`), and `metrics.*` (`short_float_fraction`, `insider_held_fraction`, `institution_held_fraction`, `financial_currency`, etc.). Read `references/guide_screens.md` for Yahoo `EquityQuery` unit rules, live field discovery, and generalized `local_filter` rules.

### SEC Full-Text Theme Search

```bash
secstack scan theme '"spin-off"' --since 2026-01-01 --forms 10-K,10-Q,8-K
secstack scan theme '"Section 280E"' --since 2025-01-01 --until 2026-06-30 --min-mcap 50000000
```

Runs the unified EDGAR EFTS collector (retry, automatic `<300`-hit date-window bisection), deduplicates hits to the most recent matching filing per issuer, and emits `theme_hit` records with CIK, ticker, form, filed date, and accession. Quote exact phrases. `--limit` (default `200`) caps matching documents before issuer deduplication; stderr warns and exits `3` if more hits exist.

For 8-K events (Item `7.01`/`8.01` investor days/conferences, Item `5.07` votes), exhibits, or document-level search, use `secstack filings search`:

```bash
secstack filings search '"investor day"' --form 8-K --item 7.01 --from 2026-06-01 --to 2026-06-30
```

## Composing Pipelines

Because every route emits flat JSONL and downstream commands accept `-` on stdin, triage candidates in one shell pipeline:

```bash
# Screen -> live quote & liquidity check
secstack scan screen near-52wk-low --size 15 --fields ticker \
  | secstack market quote - --fields ticker,price,market_cap,is_otc,short.float_fraction --format table

# Insider clusters (full US exchange + OTC universe by default) -> SEC issuer orientation
secstack scan insiders --days 5 \
  | jq -r 'select(.kind == "insider_cluster") | .ticker // .cik' \
  | secstack company show - --format table

# Theme hits -> fetch matching filing accessions directly to ./sec-cache/
secstack scan theme '"strategic alternatives"' --since 2026-01-01 --fields source.accession \
  | secstack filings get -
```
