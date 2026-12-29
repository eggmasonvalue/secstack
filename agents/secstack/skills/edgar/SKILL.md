---
name: edgar
description: >-
  Retrieve and inspect SEC filings, exhibits, full-text searches, section diffs, XBRL facts
  and financial statements, Form 4 insider trades, Schedule 13D/13G blockholders, 13F
  institutional holdings, and proxy/voting disclosures for US-listed issuers (including
  US-listed ADRs and FPIs) via the secstack CLI.
---

# EDGAR

Retrieve primary SEC evidence through `secstack` (`company`, `filings`, `facts`, `financials`, `owners`). All commands emit flat homogeneous JSONL on stdout (`--format jsonl|json|csv|table`, `--fields`, `--output-limit`, `--out`), keep stderr silent on exit `0` (`-v` for progress), and accept multiple positional targets or `-` on stdin. Large text downloads cache atomically under `./sec-cache/issuers/<CIK>/` and emit an `artifact` record with `path` — keep full filings on disk, search with `rg`, and read targeted line ranges.

## Issuer Orientation (`secstack company`)

```bash
secstack company resolve NVR BRK-B 0000320193
secstack company show NVR --years 5 --recent 15
```

`company show` surfaces canonical 10-digit CIK, SIC, tickers, multi-year form counts (revealing FPI/domestic status shifts or corporate actions), and recent accessions without downloading filing text. Skip it when you already have an accession or know the target form.

## Filings, Sections, Exhibits, Search & Diff (`secstack filings`)

```bash
# List filings newest-first (use --no-amendments to exclude /A filings)
secstack filings list NVR --form 10-K,10-Q,8-K --from 2024-01-01 --limit 25

# Cache a full filing or specific exhibit as Markdown (returns artifact path)
secstack filings get NVR --form 10-K --year 2025
secstack filings get 0000320193-25-000079
secstack filings get NVR --form 8-K --on-or-before 2026-06-15 --exhibit EX-99.1

# Inspect item keys, pull a single section, or list attached exhibits
secstack filings sections NVR --form 10-K
secstack filings section NVR --form 10-Q --item 2          # bare 10-Q items 1-4 map to Part I (MD&A)
secstack filings section NVR --form 10-K --item 1A --inline
secstack filings exhibits NVR --form 8-K

# Full-text EFTS search (quote phrases; --item verifies 8-K item codes on every hit)
secstack filings search '"lot purchase"' --target NVR --form 10-K
secstack filings search "" --target NVR --form 8-K --item 5.07
secstack filings search '"investor day"' --form 8-K --item 7.01 --from 2026-06-01 --to 2026-06-30

# Paragraph-level section diff across two filings (default: latest vs prior)
secstack filings diff NVR --item 1A --form 10-K
```

- `--year` and `--quarter` select by the **calendar date the filing was filed**, not the fiscal period end.
- Passing an accession number as target bypasses issuer/form/date selectors and retrieves that exact filing (original or `/A`).
- `filings section` canonicalizes bare 10-Q items `1–4` to Part I (`--item 2` = Part I MD&A) and `1a`/`5`/`6` to Part II (`--item 1a` = Part II Risk Factors). Pass `"Part II, Item 2"` explicitly for unregistered sales.
- `filings search` runs on the unified EFTS primitive: rate-limited retry with backoff on transient EFTS failures (including HTTP 200 error bodies), automatic date-window bisection below `300` hits for deep or item-filtered queries, client-side `--item` verification on every hit, and `results_truncated` warnings (exit `3`) when more documents exist than `--limit` (default `50`). Use it as the general discovery tool for 8-K events (Item `7.01`/`8.01` investor days and conferences, Item `5.07` shareholder votes, Item `1.01`/`2.02` agreements and releases), exhibits, and cross-issuer or single-issuer full-text search.

## XBRL Facts & Statements (`secstack facts`, `secstack financials`)

```bash
# Discover issuer-reported XBRL concepts, then pull every filed observation
secstack facts search NVR "inventory"
secstack facts get NVR --concept us-gaap:Revenues --from 2020-01-01
secstack facts get NVR --concept us-gaap:OperatingIncomeLoss --known-by 2025-03-01 --form 10-K

# Extract as-filed financial statements as flat statement_cell records (or --csv artifacts)
secstack financials NVR --statement all --periods 5
secstack financials NVR --statement cash-flow --form 10-Q --periods 4 --csv
secstack financials 0000320193-25-000079 --statement balance
```

Key XBRL rules:

- **Consolidated vs dimensional rows (`financials`):** Filter `dimension_axis == null` (`jq 'select(.dimension_axis == null)'`) for consolidated face-of-statement lines; non-null rows are segment, product, or equity-component breakdowns.
- **Sign conventions:** `secstack financials` keeps the exact sign printed on the face of the filing. `secstack facts get` returns raw SEC CompanyFacts values, where outflows or expenses (capex, dividends, COGS) are commonly positive.
- **Period slicing (`facts get`):** `fiscal_year` and `fiscal_period` identify the *reporting filing*, not necessarily a comparative row's own period. Always filter and group by `period_start` and `period_end`. Use `--known-by YYYY-MM-DD` for point-in-time backtesting or isolating restatements.
- **Multi-filing walk (`financials`):** When one filing contains fewer than `--periods` distinct period ends, `secstack financials` walks prior filings automatically and tags every cell with its `source.accession`. A single explicit accession is never extended.

## Ownership (`secstack owners`)

```bash
# Form 4 open-market transactions (excludes 4/A amendments)
secstack owners insiders NVR --days 365 --code P,S --format table

# Schedule 13D/13G blockholder filings (structured XML shares begin Dec 2024)
secstack owners blocks NVR --form 13D --limit 20

# 13F institutional holders, manager portfolios, and position histories (share counts only)
secstack owners resolve-13f "Berkshire Hathaway" NVR
secstack owners holders NVR --top 25 --format table
secstack owners manager 0001067983 --top 30 --source sec
secstack owners position "Berkshire Hathaway" NVR --quarters 8
```

- 13F commands emit **raw share counts and QoQ share deltas only** (never stale 13F dollar values). QoQ deltas are not split-adjusted; `prior_shares: null` means no prior-quarter row.
- Use `--source sec` on `owners manager` when you need raw SEC voting authority and investment discretion fields.

## Composing Pipelines

```bash
# Pull consolidated 5-year revenue and operating income directly into a table
secstack financials NVR --statement income --periods 5 \
  | jq -c 'select(.dimension_axis == null and (.concept | test("Revenue|OperatingIncome")))' \
  | jq -r '[.period, .concept, .value] | @tsv'

# Fetch every 8-K with Item 5.07 (shareholder vote results) for an issuer
secstack filings search "" --target NVR --form 8-K --item 5.07 --fields source.accession \
  | secstack filings get -
```

## Reference Guides & `secstack python` Escape Hatch

Load only the guide needed for edge cases:

- `references/guide_filings_and_xbrl.md` — FPI/ADR form quirks (`20-F`, `40-F`, `6-K`), IFRS taxonomies, amendment semantics, XBRL duration traps, and direct `edgartools` API traps.
- `references/guide_ownership_and_governance.md` — Form 4 line-item traps, pre-Dec-2024 13D/G parsing, 13F denominator/CUSIP traps, DEF 14A navigation, and 8-K Item 5.07 voting.

When a task requires custom `edgartools` traversal outside the CLI, run Python inside the pre-bootstrapped environment (`UTF-8` stdio, OS TLS truststore, SEC session, `edgartools`, `pandas`, `numpy`):

```bash
secstack python -c '
from edgar import Company
c = Company("NVR")
f = c.get_filings(form="10-K", amendments=False).latest()
print(f.accession_no, [a.document for a in list(f.attachments)[:8]])
'
```
