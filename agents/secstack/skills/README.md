# SECstack Skills

Five composable [agent skills](https://agentskills.io/home) for long-only fundamental research on US-listed (exchange and OTC) equities, all backed by the unified `secstack` CLI (`src/secstack/`).

## The Stack

| Layer | Skill | CLI groups | Job |
|---|---|---|---|
| **Discovery** | [`screen`](screen/) | `secstack scan` | Surface US exchange and OTC candidates from Form 4 clusters, 13Ds, Yahoo screens, EDGAR themes, and 8-K events. |
| **Data** | [`edgar`](edgar/) | `secstack company`, `filings`, `facts`, `financials`, `owners` | Pull SEC filings, sections, exhibits, diffs, XBRL facts/statements, Form 4s, 13D/Gs, and 13Fs. |
| **Data** | [`market`](market/) | `secstack market`, `calls` | Pull Yahoo quotes, daily bars, trailing returns, peers, consensus estimates, calendars, and earnings-call transcripts. |
| **Analysis** | [`diligence`](diligence/) | `secstack value` | Underwrite one US-listed equity from primary records into a scoped answer or full investment memo. |
| **Pitch** | [`pitch-like-lou`](pitch-like-lou/) | — | Distill completed long-only underwriting into a tight, numbers-first VIC-style pitch. |

An Antigravity-only [`run-workflow`](run-workflow/) skill documents `run_workflow` fan-out patterns using `worker.md`; Pi excludes it via `package.json`.

## Pipeline

```text
  screen  (surface tickers)
     │
     ▼
  diligence  (underwrite one issuer)
     ├── edgar   (filings, XBRL, ownership)
     ├── market  (price, peers, transcripts)
     ├── value   (DCF, reverse DCF, EPV, bridge, payoff, grids)
     ▼
  pitch-like-lou  (optional VIC-style pitch distillation)
```

## Shared CLI Contract

All data, discovery, and valuation commands run through one binary (`secstack` on `PATH` in Pi; `<plugin-root>/bin/secstack` in Antigravity):

- **Stdout:** Flat homogeneous JSONL by default (raw unrounded numbers, decimal `*_fraction` rates, ISO dates, 10-digit CIKs, dashed accessions), with `--format jsonl|json|csv|table`, `--fields a,b.c`, `--output-limit`, and `--out`.
- **Stderr & exit codes:** Silent stderr on exit `0` (`-v` enables progress); structured JSONL diagnostics on error (`1` failed, `2` usage/setup, `3` partial batch).
- **Composition:** Multi-target positional arguments and `-` stdin piping across commands.
- **Cache:** Large text artifacts (filings, sections, exhibits, transcripts) cache atomically under `./sec-cache/` (CIK-keyed for issuers, `calls/<TICKER>/` for transcripts); stdout emits an `artifact` record with `path`. Manage via `secstack cache {path,list,prune}`.
- **Escape hatch:** `secstack python -c '...'` runs Python inside the locked environment with UTF-8 stdio, OS TLS truststore, `edgartools`, `yfinance`, `pandas`, `numpy`, and `secstack.value` pre-bootstrapped.

Each skill keeps `SKILL.md` terse and moves deep domain traps into `references/`. Load only the guide required for the question.
