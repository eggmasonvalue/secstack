# SEC Filings, FPIs, XBRL, and `edgartools` Traps

Domain-specific quirks that cause silent extraction errors in SEC filings and inline `secstack python` scripts.

## Filing & Form Semantics

### Originals vs Amendments (`/A`)

- `10-K/A` and `10-Q/A` filings frequently contain **only the amended item** (e.g., Part III governance incorporated late, or a single restated footnote) and often lack a complete XBRL statement tree.
- Default `secstack filings get`, `section`, and `financials` target original filings; pass `--no-amendments` on `filings list` when building an archive of full periodic reports, and fetch a specific `/A` by exact accession when verifying a restatement or Part III proxy-delay filing.

### Filing Date vs Fiscal Period (`--year`, `--quarter`)

- `--year` and `--quarter` on `secstack filings` and `secstack financials` match the **calendar date the filing hit EDGAR**, not the issuer's fiscal year. A FY2025 10-K for a December year-end issuer is filed in February 2026 (`--year 2026`). Check `filings list` or `company show` when fiscal and calendar years straddle a boundary.

### US-Listed Foreign Private Issuers & ADRs (`20-F`, `40-F`, `6-K`)

US-listed FPIs and ADRs file on distinct form rules:

- **Form 20-F** uses a different item numbering scheme than 10-K:
  - `Item 3.D` Risk Factors · `Item 4` Business · `Item 5` Operating & Financial Review (MD&A) · `Item 6` Directors, Senior Management & Compensation · `Item 7.A` Major Shareholders · `Item 7.B` Related Party Transactions.
  - When grepping cached 20-F Markdown for `Item 7.A`, terminate at `Item 8` rather than searching for `"Related Party Transactions"` — that phrase appears in Item 7's full heading (`Major Shareholders and Related Party Transactions`).
- **Form 40-F** (Canadian MJDS issuers) usually wraps the home-country AIF, MD&A, and audited financials as **exhibits** rather than US item sections. Run `secstack filings exhibits <TICKER> --form 40-F` and fetch the exhibits directly.
- **Form 6-K** is a free-form current report, not a standardized quarterly form. Its primary body is often a 2-page cover letter while the actual interim results or press release sit in `EX-99.1` or `EX-99.2`. Run `secstack filings exhibits <ACCESSION>` and pull the attachment with `secstack filings get <ACCESSION> --exhibit EX-99.1`. Some FPIs file semi-annual (6M) or nine-month (9M) XBRL on 6-K — always inspect `period_start` and `period_end` before calling a 6-K period a quarter.

### Free-Form Filings (`DEF 14A`, `S-1`, `S-4`, `424B`, `6-K`)

- Free-form filings have no SEC item taxonomy (`filings sections` returns empty). Cache the full Markdown via `secstack filings get`, read the opening ~100 lines for the filing's own table of contents, then search the cached file with `rg`.
- Markdown converted from SEC HTML tables often has sparse `#` headings; grep by section wording or table headers rather than Markdown heading prefixes.

## XBRL Traps

- **Consolidated vs dimensional cells (`secstack financials`):** `statement_cell` records include both consolidated rows (`dimension_axis == null`) and dimensional breakdowns (segment, geography, share class, equity component). Always filter `dimension_axis == null` before summing or tabulating face-of-statement figures.
- **Sign mismatch (`facts get` vs `financials`):** `secstack financials` preserves the sign displayed on the face of the filing (e.g., capex or interest expense shown negative on a cash-flow/income statement). `secstack facts get` reads SEC CompanyFacts raw XBRL values, where debit/credit taxonomy definitions make many expenses and cash outflows positive. Never mix raw `facts` signs with `financials` signs without checking one known period.
- **Comparative duration mixing (`facts get`):** One 10-Q or 10-K files multiple comparative durations under the same concept (e.g., 3-month Q3, 9-month YTD, and prior-year comparatives), all sharing the *filing's* `fiscal_year` and `fiscal_period`. Compute actual duration from `period_start` and `period_end` (`null` `period_start` = balance-sheet instant).
- **IFRS & extension taxonomies:** US-listed FPIs frequently tag facts under `ifrs-full:*` (e.g., `ifrs-full:Revenue`) or issuer-specific extension prefixes instead of `us-gaap:*`. Run `secstack facts search <TICKER> <term>` first rather than assuming a `us-gaap:` tag exists.

## Direct `edgartools` API Traps (`secstack python`)

When dropping to `secstack python` for custom extraction, watch these non-obvious `edgartools` behaviors:

- **Ticker attribute:** Use `company.tickers` (list) or `company.get_ticker()` (str). There is no `company.ticker` (`AttributeError`).
- **Exact accession lookup:** `from edgar import find; filing = find("0000320193-25-000079")`.
- **Year filtering:** Pass `year=` to `company.get_filings(form="10-K", year=2025, amendments=False)` — `EntityFilings.filter()` does not accept `year=`.
- **Section extraction:** `filing.markdown()` silently ignores any section argument and returns the entire filing. Sections come from `filing.obj()[code]`.
- **10-Q bare item trap in raw `edgartools`:** On a `TenQ` object, `report["Item 2"]` silently resolves to **Part II, Item 2 (Unregistered Sales)** rather than Part I MD&A. Pass `"Part I, Item 2"` explicitly (or use `secstack filings section`, which canonicalizes bare 10-Q items `1–4` to Part I automatically).
- **Attachment indexing:** `filing.attachments` indexes by 1-based SEC sequence number (which can skip values). Cast `atts = list(filing.attachments)` before 0-based slicing or indexing.
- **Statement accessor paths:** On `xbrl = filing.xbrl()`, statements live under `xbrl.statements` (`income_statement()`, `balance_sheet()`, `cash_flow_statement()`). On `company.get_financials()`, those methods sit directly on the returned object without `.statements`.
- **Runtime API inspection:** Every `edgartools` object supports `.to_context()` for compact previews and `.docs.search("<topic>")` for live API docs inside `secstack python`.
