# `secstack.value` Bridge Semantics and API Edge Cases

Pure stdlib valuation primitives live in `secstack.value` and are exposed on the CLI through `secstack value`.

## JSON-stdin CLI contract (`secstack value`)

```text
secstack value {dcf,reverse,epv,bridge,payoff,nav,grid} <FILE|->
```

- **Input shape:** `<FILE>` or `-` (stdin) accepts one JSON object, a JSON array of objects, or JSONL.
- **Metadata pass-through:** top-level `id`, `name`, `label`, `case`, `scenario`, `ticker`, and `cik` are copied onto every emitted output record for joining.
- **Validation:** top-level `null` values are stripped before validation; unrecognized keys fail with `unknown_field`.
- **Rates and scale:** the CLI parses string rates (`"10%"` or `"0.10"`) at any depth for `wacc`, `terminal_growth`, `tax_rate`, `min_growth`, `max_growth`, `stages`, `growth`, `prob`, `proportionate_ownership`, and `realization_fraction`. Direct Python calls require decimal floats (`0.10`). Monetary amounts and `shares` must share one unit scale (e.g., both in millions).

## Equity bridge semantics (`bridge`, `dcf`, `reverse_dcf`, `epv`)

- **`claims` vs. `net_claims`:** claims are signed — positive amounts are senior to common equity and deducted from EV (debt, preferred, minority claims, explicit governance haircuts); negative amounts are excess cash or non-operating assets and added to equity. CLI rejects supplying both (`conflicting_inputs`); in Python, `claims` (`[{"label"?, "amount"}]`) overrides `net_claims` whenever `claims is not None`.
- **`proportionate_ownership` (`(0, 1]`, default `1.0`):** scales `ev` only (`attributable_ev = ev * proportionate_ownership`). State `claims` / `net_claims` on an attributable basis so HoldCo claims, subsidiary debt, and intercompany loans are neither omitted nor double-counted.
- **`options` (`[{"count", "strike"}]`; use `strike: 0` for unvested RSUs):** diluted via the exact treasury-stock fixed point, admitting tranches from lowest strike upward while `strike < implied_per_share`. When `ev <= 0` or `equity_value <= 0`, dilution falls back to market `price` if provided, or `0.0` if `price` is omitted.

## Model contracts and edge cases

| Model | CLI / Python | Required & key optional fields | Edge cases and failure modes |
| :-- | :-- | :-- | :-- |
| **Bridge** | `secstack value bridge` / `bridge()` | `ev`, `shares`; opt `net_claims` or `claims`, `options`, `proportionate_ownership`, `price` | Emits `attributable_ev`, `total_net_claims`, `basic_shares`, `option_dilution_shares`, `diluted_shares`, `dilution_fraction`, `equity_value`, `per_share`, `upside_fraction`. |
| **DCF** | `secstack value dcf` / `dcf()` | Python: `fcff`, `wacc`, `shares`; CLI accepts `fcff` OR `base_fcff` + `stages` (`[{"growth", "years"}]` or `[[growth, years]]`), never both | Provide **exactly one** of `terminal_growth` or `exit_multiple` (multiplies `fcff[-1]`). `mid_year: true` (JSON boolean on CLI) discounts explicit flows from `t - 0.5`, Gordon TV from `N - 0.5`, and exit-multiple TV from year-end `N`. Stable `warnings`: `nonpositive_terminal_flow`, `high_terminal_share` (`> 0.75`), `nonpositive_equity_value`. `terminal_share_fraction` is `null` when `ev <= 0`. |
| **Reverse DCF** | `secstack value reverse` / `reverse_dcf()` | `base_fcff`, `years`, `wacc`, `terminal_growth`, `shares`, `price`; opt `net_claims`/`claims`, `options`, `proportionate_ownership`, `min_growth` (`-0.50`), `max_growth` (`1.50`), `mid_year` | Full `options` and `proportionate_ownership` parity with `dcf`. Fails with `no_solution` if `base_fcff <= 0` or no growth rate in `[min_growth, max_growth]` reproduces `price`. Emits `implied_growth_fraction`, `implied_ev`, `terminal_share_fraction`, `residual_per_share`, `warnings`. |
| **EPV** | `secstack value epv` / `epv()` | `ebit`, `tax_rate`, `wacc`, `shares`; opt `da`, `maint_capex`, plus bridge fields | `normalized_earnings = ebit * (1 - tax_rate) + da - maint_capex`; `ev = normalized_earnings / wacc`. Taxes `ebit` before adding `da` to preserve the depreciation tax shield. Supply **both** `da` and `maint_capex` (positive outflow), or **neither** (assumes `D&A == maint_capex`). `warnings`: `nonpositive_operating_earnings`, `nonpositive_equity_value`. |
| **Payoff** | `secstack value payoff` / `payoff()` | `scenarios` (`[{"name", "prob", "value", "years"?}]`), `price` | `prob` must sum to `1.0` (within `1e-6`); `value >= 0`. Optional `years > 0` adds `annualized_return_fraction`. `worst_case_return_fraction` scans only `prob > 0` rows; `upside_downside_ratio` is `null` when no scenario loses money. |
| **NAV bridge** | `secstack value nav` / `nav_bridge()` | `assets` (`[{"label"?, "book_value", "realization_fraction"?}]`), `shares`; opt `liabilities` (`[{"label"?, "amount"}]`), `burn_to_realization`, `deductions` (`[{"label"?, "amount"}]`), `price` | `realization_fraction` defaults to `1.0` (`>= 0`). `liabilities` are positive outflows deducted in full from both `book_nav` and `realizable_nav`. `burn_to_realization` and uniform `deductions` (wind-down costs, taxes, governance haircuts) reduce `realizable_nav` only. |
| **Grid** | `secstack value grid` / `grid()` | `axes` (`{field: [values]}`), `model` (CLI default `"dcf"`), plus fixed model fields | Evaluates Cartesian product of `axes` with the **last axis varying fastest**. No key may appear in both `axes` and fixed fields. On CLI, infeasible cells write a stderr diagnostic and are omitted without dropping valid cells (exit code `3`). |

## Python-only primitives (`secstack.value`)

- `project(base, stages)` — grows `base` through `[(growth, years), ...]`; element `0` is year 1.
- `pv(flows, rate, *, mid_year=False)` — discounts annual flows at year-end or mid-year.
- `gordon(last_flow, *, growth, rate)` — perpetuity as of final-flow date (`rate > growth`).
- `solve(fn, target, bounds, *, tol=1e-7, max_iter=120)` — bracketed secant/bisection root finder. Raises `ValueError("no_solution: ...")` when `bounds` lacks a sign change or `fn` jumps across a discontinuity; split brackets around piecewise floors or caps before solving.

## Verified examples

```bash
# Realizable NAV bridge with uniform deductions over JSON stdin
secstack value nav - <<'JSON'
{
  "case": "asset_floor",
  "assets": [
    {"label": "cash_and_mkt_sec", "book_value": 12.4, "realization_fraction": 1.0},
    {"label": "receivables", "book_value": 3.0, "realization_fraction": "80%"}
  ],
  "liabilities": [{"label": "total_liabilities", "amount": 2.1}],
  "burn_to_realization": 0.4,
  "deductions": [
    {"label": "wind_down", "amount": 0.5},
    {"label": "governance_haircut", "amount": 1.0}
  ],
  "shares": 2.5,
  "price": 2.20
}
JSON

# Reverse-DCF grid with options and proportionate ownership
secstack value grid - --format table --fields wacc,terminal_growth,implied_growth_fraction <<'JSON'
{
  "model": "reverse",
  "base_fcff": 120,
  "years": 10,
  "shares": 50,
  "claims": [{"label": "debt", "amount": 300}, {"label": "excess_cash", "amount": -110}],
  "options": [{"count": 2.5, "strike": 18}],
  "proportionate_ownership": "85%",
  "price": 24,
  "axes": {"wacc": ["9%", "10%", "11%"], "terminal_growth": ["2%", "3%"]}
}
JSON

# Bespoke root-finding in secstack python (invert a custom multiple/contract formula)
secstack python -c '
import json
from secstack.value import bridge, solve

implied_ev = solve(
    lambda ev: bridge(ev, shares=50, net_claims=190, options=[{"count": 2.5, "strike": 18}])["per_share"],
    target=24.0,
    bounds=(200.0, 4000.0),
)
print(json.dumps({"implied_ev": round(implied_ev, 4)}))
'
```
