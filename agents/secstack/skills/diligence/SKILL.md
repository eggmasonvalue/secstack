---
name: diligence
description: >-
  Conduct long-only bottom-up fundamental research on US-listed equities—exchange-listed and
  OTC/pink-sheet stocks, including US-listed ADRs and foreign private issuers. Use for an
  investment thesis, buy/pass/watch verdict, valuation, earnings-quality review, corporate-action
  underwriting, bull/bear assessment, or full due-diligence memo when the user wants an investment
  judgment rather than a raw filing or quote lookup.
---

# Diligence

Turn primary evidence on one US-listed equity into a decisive Buy, Watch, or Pass judgment. Treat
the rules below as a **minimum quality floor and disqualifier bar, not a checklist or step-by-step
waterfall**—pursue the 1–3 crux facts that actually decide the bet, and stop early on a clean Pass
the moment a kill-test trips.

## Minimum quality floor

- **Lead with the catch.** Attack the strongest reason the market prices the stock here before
  building a bull case; test lethal disqualifiers first (off-balance-sheet claims, cash burn,
  near-term maturities, product decay, or controlling-holder leakage).
- **`g = 0%` FCF yield baseline.** Test whether normalized zero-growth free cash flow already clears
  the required return or sets a hard floor before crediting growth; treat unproven growth as upside,
  not load-bearing collateral.
- **Barbell skepticism.** High-conviction longs sit near one of two poles: durable high-ROIC
  compounders at modest multiples, or liquid asset-/contract-backed situations with hard downside
  coverage. Distrust mediocre, leveraged, low-ROIC businesses at optically low P/E multiples.
- **Excavate binding records across entities.** Go past summaries and press releases to material
  contracts (`EX-2.*`, `EX-10.*`), debt indentures, parent/acquirer/counterparty filings, Schedule
  13D exhibits, proxy pay tables, and deconsolidated footnotes.
- **Match ownership to cash flows and claims.** When a HoldCo owns <100% of an OpCo, pair
  proportionate EV with attributable net claims, restricted cash, intercompany loans, and
  treasury-stock diluted shares.
- **Price governance, dilution, and claim priority.** Separate likeable management from capital
  allocation; deduct explicit dollar or earnings haircuts for excessive SBC, option repricing, or
  controlling-holder extraction. In restructurings, check intercompany ledgers for
  substantive-consolidation risk and verify class representation and blocking leverage—paper
  seniority alone does not collect.
- **Name the mispricing source and falsifiers.** State why the security is mispriced (forced
  index/LP selling, dropped coverage, OTC/bankruptcy stigma, temporary accounting noise vs. real
  decay) and the observable operating, legal, or balance-sheet evidence that breaks the thesis.

## Non-obvious accounting and bridge traps

- **Enterprise vs. equity cash flow:** never feed post-interest CFO or net income into an enterprise
  EV DCF and also subtract debt—that double-counts financing.
- **SBC symmetry:** never add back stock-based compensation to FCF without pricing ongoing share
  dilution or deducting it as a cash-equivalent expense.
- **Lease capitalization symmetry:** if operating-lease liabilities sit in EV debt, add back the
  matching lease interest/rent to EBIT/EBITDA (or exclude both consistently).
- **Serial restructuring and roll-up capex:** recurring "one-time" restructuring charges and bolt-on
  acquisitions required to keep revenue flat are operating costs and maintenance capex, not FCF.
- **Maintenance capex audit:** cross-check management's maintenance-capex claim against 5–10 years
  of actuals and `D&A + delta Net PP&E`, checking AP-accrual timing across GAAP/IFRS regimes.

## Valuation tools

- **Standard models (JSON/JSONL stdin):** `secstack value {dcf,reverse,epv,bridge,payoff,nav,grid} -`
  reads JSON cases from a file or `-` (stdin), accepting decimal (`0.10`) or percent (`"10%"`) rates.
- **Bespoke modeling:** `secstack python` with
  `from secstack.value import project, pv, gordon, bridge, dcf, reverse_dcf, epv, payoff, nav_bridge, solve, grid`
  for unit-economics builds, SOTP, or custom `solve()` inversions.
- **API & bridge edge cases:** read `references/guide_valuation.md`.

```bash
# Staged DCF with signed claims, options, and proportionate OpCo ownership
secstack value dcf - <<'JSON'
{"case":"base","base_fcff":120,"stages":[{"growth":"10%","years":5},{"growth":"5%","years":5}],
 "terminal_growth":"2.5%","wacc":"10%","shares":50,
 "claims":[{"label":"debt","amount":300},{"label":"excess_cash","amount":-110}],
 "options":[{"count":2.5,"strike":18}],"proportionate_ownership":"85%","price":24}
JSON

# Zero-growth EPV floor and event payoff
secstack value epv - <<< '{"ebit":180,"tax_rate":"21%","da":40,"maint_capex":35,"wacc":"10%","shares":50,"net_claims":190,"price":24}'
secstack value payoff - <<< '{"price":34.1,"scenarios":[{"name":"takeout","prob":0.65,"value":52,"years":0.75},{"name":"standalone","prob":0.25,"value":38,"years":1.5},{"name":"break","prob":0.10,"value":22,"years":1.0}]}'

# Bespoke Python using secstack.value primitives
secstack python -c 'from secstack.value import dcf, project; print(dcf(project(120, [(0.08, 5)]), wacc=0.10, exit_multiple=10, shares=50, net_claims=190, price=24)["per_share"])'
```
