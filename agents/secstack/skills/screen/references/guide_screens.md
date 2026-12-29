# Customizing Yahoo Equity Screens

Read this guide when running ad-hoc `--filter`/`--sort` queries, editing `src/secstack/data/screens.json`, or passing a custom JSON file via `secstack scan screen --screens-file <path>`.

## Ad-Hoc `--filter` and `--sort`

Run one-off Yahoo `EquityQuery` screens directly from the CLI without editing JSON:

```bash
secstack scan screen \
  --filter pctheldinsider:gte:15 \
  --filter lastclosetevebitda.lasttwelvemonths:btwn:0,8 \
  --sort lastclosetevebitda.lasttwelvemonths:asc \
  --min-mcap 50000000 --max-mcap 5000000000 --size 20
```

- `--filter FIELD:OP:VALUE` (repeatable, AND-ed): supported ops are `eq`, `gt`, `gte`, `lt`, `lte`, and `btwn` (`LOW,HIGH`). Unknown Yahoo field names fail fast before any request and return close field-name candidates.
- `--sort FIELD[:asc|desc]`: direction defaults to `desc`; ad-hoc screens default to `intradaymarketcap:desc`.
- Without a preset screen ID, `--filter`/`--sort` runs an ad-hoc screen (`screen: "ad-hoc"`) with **unbounded market cap** unless `--min-mcap`/`--max-mcap` are passed.
- With one or more preset screen IDs, `--filter` appends conditions to each preset's filters and `--sort` overrides its sort.

## Discover Live `EquityQuery` Fields

Yahoo's screener schema changes across `yfinance` releases. Inspect the live fields inside the locked environment before adding filters:

```bash
secstack python -c '
import yfinance as yf
q = yf.EquityQuery("eq", ["region", "us"])
print("FIELDS:", q.valid_fields)
print("VALUES:", q.valid_values)
'
```

## Verified Yahoo Screener Unit Rules

Yahoo's screener API mixes units that differ from `secstack`'s normalized decimal-fraction JSONL output:

| Yahoo `EquityQuery` field | Actual unit expected by Yahoo | Example filter value |
|---|---|---|
| `intradaymarketcap` | USD | `50000000` ($50M) |
| `avgdailyvol3m` | Shares / day | `100000` |
| `fiftytwowkpercentchange` | **Percentage points** | `-10` (-10%), `15` (+15%) |
| `pctheldinsider` | **Percentage points** | `15` (15% insider-held) |
| `pctheldinst` | **Percentage points** | `30` (30% institutional-held) |
| `short_percentage_of_float.value` | **Percentage points** | `15` (15% of float short) |
| `short_interest_percentage_change.value` | **Percentage points** | `-20` (short interest down 20%) |
| `lastclose52weeklow` / `lastclose52weekhigh` | **Absolute price (USD), NOT a ratio** | Do not pass `1.15` or `0.50` to Yahoo; use `local_filter` |

## Retained `screen_hit` Fundamental Fields

Every `screen_hit` is enriched from Yahoo's per-ticker snapshot with top-level fundamental fields (raw numbers, decimal `*_fraction` rates, `null` when unavailable):

- Valuation: `enterprise_value`, `ev_to_ebitda`, `ev_to_revenue` (alongside `trailing_pe`, `pb`, `ps`, `dividend_yield_fraction`)
- Profitability & returns: `gross_margin_fraction`, `operating_margin_fraction`, `roe_fraction`, `roa_fraction`
- Balance sheet & cash flow: `total_cash`, `total_debt`, `free_cashflow`
- Currency metadata: `metrics.currency` (quote currency) and `metrics.financial_currency` (denominates `total_cash`, `total_debt`, and `free_cashflow`; can differ for ADRs/FPIs)

## Generalized `local_filter`

Yahoo's `lastclose52weeklow` and `lastclose52weekhigh` screener fields are dollar prices, not ratios to current price, and many fundamental fields are absent from Yahoo's server-side screener. `secstack scan screen` therefore evaluates a generalized `local_filter` array client-side on each returned Yahoo candidate, paging Yahoo until `--size` matches pass:

- **Supported fields:**
  - Derived 52-week ratios: `price_to_low_52w` (`regularMarketPrice / fiftyTwoWeekLow`) and `price_to_high_52w` (`regularMarketPrice / fiftyTwoWeekHigh`).
  - Any numeric `screen_hit` field (including `metrics.*` by bare name — e.g. `ev_to_ebitda`, `roe_fraction`, `free_cashflow`, `short_float_fraction`).
  - Any raw numeric key from the Yahoo quote or per-ticker `info` snapshot (e.g. `enterpriseToEbitda`, `returnOnEquity`).
- **Supported operators:** `eq`, `gt`, `gte`, `lt`, `lte`, `btwn` (`[low, high]`). A missing or non-numeric value fails the rule.
- **Snapshot budget:** Quote-level fields (`price_to_low_52w`, `price_to_high_52w`, `price`, `market_cap`, `high_52w`, `low_52w`, `pct_above_52w_low_fraction`, `pct_below_52w_high_fraction`, `trailing_pe`, `pb`, `dividend_yield_fraction`, `change_52w_fraction`, `avg_daily_volume_3m`) run with zero per-ticker snapshot fetches. Any other `local_filter` field triggers batched per-ticker Yahoo snapshots (capped at 500 lookups per screen, emitting a warning if truncated or if a field never resolves). Pair with coarse Yahoo-side `filters` and a sensible `sort` so relevant candidates appear on early pages.

## Screen JSON Schema

```json
{
  "universe": {
    "region": "us",
    "market_cap_min": 50000000,
    "market_cap_max": 10000000000
  },
  "screens": [
    {
      "id": "low-ev-sales",
      "name": "Low EV/Revenue",
      "description": "Positive trailing EV/revenue at or below 1.0x with positive operating margin",
      "market_cap_min": 100000000,
      "filters": [
        {"field": "lastclosetevtotalrevenue.lasttwelvemonths", "op": "gt", "value": 0},
        {"field": "lastclosetevtotalrevenue.lasttwelvemonths", "op": "lte", "value": 1.0}
      ],
      "local_filter": [
        {"field": "price_to_low_52w", "op": "lte", "value": 1.25},
        {"field": "operating_margin_fraction", "op": "gte", "value": 0.08}
      ],
      "sort": {"field": "lastclosetevtotalrevenue.lasttwelvemonths", "asc": true}
    }
  ]
}
```

- `filters` are AND-ed together in Yahoo's `EquityQuery`. Scalar values become `[field, value]`; JSON lists unpack as `[field, *values]` (for operators like `btwn` and `is-in`).
- Screen-level `market_cap_min` raises the floor for that screen unless overridden by CLI `--min-mcap`, `--max-mcap`, or `--no-mcap-filter`.
- Validate a new screen on a small sample first and inspect the raw JSONL metrics:

```bash
secstack scan screen --screens-file ./my-screens.json low-ev-sales --size 5 --format table
```
