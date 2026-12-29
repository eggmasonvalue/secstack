# Ownership, Proxies, 13D/G, and 13F Traps

Filing-level traps across Section 16 insider reports, Schedule 13D/13G blockholders, Form 13F institutional holdings, and proxy/voting records.

## Form 4 Insiders (`secstack owners insiders`)

- **Transaction code discipline:** Only code `P` is a voluntary open-market purchase. `S` is a sale, `M` is an option exercise, `F` is tax-withholding share surrender, `A` is a grant/award, and `G` is a gift. Never lump `M`/`F`/`A` into buy/sell ratios.
- **`filing_10b5_1` is filing-level, not row-level:** The Form 4 XML checkbox (`aff10b5One`) sits at the document root, so `secstack owners insiders` repeats the same `filing_10b5_1` value on every transaction row in that filing; a mixed filing can combine 10b5-1 sales with discretionary trades. It is `null` on historical Form 4s filed before the SEC added the checkbox (2023) — verify plan scope and adoption date in the filing footnotes.
- **Per-line `"remaining shares"` trap:** Post-transaction holdings on a Form 4 cover **only that specific ownership line** (e.g., direct common shares) and omit indirect trusts, spouse/entity holdings, other share classes, and unexercised derivatives. Use the proxy beneficial-ownership table (`DEF 14A`) or sum all ownership lines for total insider alignment.
- **Amendments excluded by default:** `secstack owners insiders` queries original Form 4s to prevent double-counting original + `4/A`. If a specific trade looks anomalous, check `secstack filings list <TICKER> --form 4/A` and inspect the `4/A` accession directly.
- **FPI Section 16 exemption:** US-listed foreign private issuers (including Canadian MJDS `40-F` filers) are generally exempt from Section 16 Forms 3/4/5. Zero Form 4 records on an ADR/FPI means the issuer is exempt, not that insiders haven't traded; check Form 20-F `Item 6.E` and `Item 7.A` for management and major-shareholder stakes.

## Schedule 13D & 13G Blockholders (`secstack owners blocks`)

- **Never sum `persons[*].shares`:** A single Schedule 13D/G routinely lists overlapping reporting persons (e.g., fund, general partner, adviser, and controlling individual) sharing beneficial ownership of the same block. Summing `persons[*].shares` double- or triple-counts the stake. Read top-level `total_shares` and `total_percent_fraction`, and check `aggregation_basis` plus each entry's `excluded_from_aggregate` flag before interpreting the position.
- **Pre-December 2024 XML cutoff:** SEC structured XML for Schedules 13D/13G began in December 2024. `secstack owners blocks` returns structured share counts and percentages for newer XML filings and identities/accessions for older HTML filings — fetch older accessions with `secstack filings get <ACCESSION>` to read the cover-page tables and **Item 4 (Purpose of Transaction)**.
- **Amendment chains:** Follow the latest amendment (`13D/A`, `13G/A`) per reporting person rather than summing multiple accessions. Verify whether multiple reporting persons are filing as a single Section 13(d) group sharing beneficial ownership of the same block.
- **13G is not always passive:** Schedule 13G covers qualified institutional investors and exempt pre-IPO holders alongside passive >5% holders. Read the cover-page filing category and check for 13G → 13D conversions.
- **Raw `edgartools` query (`secstack python`):** EDGAR uses both legacy (`SC 13D`, `SC 13G`) and modernized (`SCHEDULE 13D`, `SCHEDULE 13G`) form names plus `/A` suffixes. Query all variants (`["SCHEDULE 13D", "SCHEDULE 13D/A", "SC 13D", "SC 13D/A", "SCHEDULE 13G", "SCHEDULE 13G/A", "SC 13G", "SC 13G/A"]`), and access Item 4 via `schedule.items.item4_purpose_of_transaction` (schedules are not subscriptable by `schedule["Item 4"]`).

## Form 13F Institutional Holdings (`secstack owners holders|manager|position`)

- **Share counts only, no split adjustment:** `secstack` omits stale quarter-end 13F dollar values and emits raw share counts plus QoQ share changes. QoQ changes are **not split-adjusted** — a 2-for-1 split looks like a +100% share jump unless checked against `secstack market bars` split ratios. `prior_shares: null` means no prior-quarter row existed (new position or reporting change).
- **Period-matched share denominator:** Form 13F is quarter-end and lagged up to 45 days. Divide 13F shares by **shares outstanding as of that same quarter-end** (from the period's 10-Q/10-K cover page or `facts get`), not today's share count after buybacks or offerings.
- **Incomplete cap table:** 13F omits short positions, non-13F securities, managers below the $100M 13F threshold, retail holders, and confidential-treatment filings. Multi-class issuers have separate CUSIPs — run `secstack owners resolve-13f` first and check `--cusip` when a ticker maps to multiple classes.
- **Deep fields (`--source sec`):** Routine `holders`, `manager`, and `position` queries use `13f.info` (surfacing underlying SEC periods, CIKs, and accessions). Pass `--source sec` to `secstack owners manager` — or query `Company("<manager_cik>").get_filings(form="13F-HR", amendments=False).latest().obj().holdings` in `secstack python` (already a DataFrame; no `.to_dataframe()`) — when you need investment discretion, other-manager attribution, or voting authority. Remember 13F-HR filings live under the **manager's CIK**, not the operating company's CIK.

## Proxies (`DEF 14A`) and Final Vote Tallies (`8-K Item 5.07`)

- **Free-form navigation:** `DEF 14A` is not item-addressable. Cache it with `secstack filings get <TICKER> --form "DEF 14A"`, inspect the opening table of contents, and grep the cached file for:
  - Beneficial ownership (`Security Ownership of Certain Beneficial Owners`, `Principal Shareholders`) — note the measurement date, share class, voting vs economic power, pledged shares, and footnotes.
  - Executive pay (`Compensation Discussion and Analysis`, `Summary Compensation Table`, `Outstanding Equity Awards`, `Potential Payments upon Termination or Change in Control`, `Pay Versus Performance`) — distinguish grant-date accounting value in the Summary Compensation Table from realized pay and overhang.
  - Equity plan overhang (`Equity Compensation Plan Information`) — keep authorized, outstanding options/RSUs (with weighted-average strike), and shares remaining available distinct.
  - Related-party transactions (`Certain Relationships and Related Transactions`) and auditor fees.
- **Proposals vs actual votes:** The proxy contains proposals and board recommendations; **actual shareholder vote tallies** (for, against, abstain, broker non-votes) are filed afterward in **Form 8-K Item 5.07**:

```bash
secstack filings search "" --target <TICKER> --form 8-K --item 5.07
```

- **FPI governance & pay:** US-listed FPIs rarely file `DEF 14A`. Pull Form 20-F `Item 6` (`6.A` directors/officers, `6.B` compensation, `6.C` board practices, `6.E` share ownership) and `Item 7` (`7.A` major shareholders, `7.B` related-party transactions).
