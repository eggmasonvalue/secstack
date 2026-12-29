# MAP.md

Where things live and how data flows. Read before touching module layout, ownership, or data flow.

## Repository shape

A dual-harness repository bundling one unified Python CLI package (`secstack`) with five pure-guidance
equity research skills under `agents/secstack/skills/`, shipping as both an Antigravity CLI plugin
and an isolated Pi package.

```text
pyproject.toml               Root package definition (`secstack` console script, ruff, pytest)
uv.lock                      Committed lockfile consumed by bin/secstack, Pi bootstrap, and CI
bin/secstack                 Tracked LF Bash shim auto-syncing external $SECSTACK_VENV via uv
src/secstack/
  core/                      Runtime bootstrap, JSONL envelope, HTTP retries, stdin/symbol parsing, CIK cache & rate limiter
  sources/                   Data-source adapters (edgar.py, owners.py, market.py, calls.py)
  scan/                      Discovery scanners (insiders.py, screen.py, theme.py)
  notify/                    Alert delivery (discord.py)
  value/                     Pure stdlib valuation primitives (dcf, reverse_dcf, epv, bridge, nav_bridge, payoff, grid)
  cli/                       Subcommand handlers + `secstack python` escape hatch
  data/screens.json          Built-in Yahoo equity screen definitions
tests/                       Offline unit and CLI contract test suite (pytest)
.antigravity-plugin/
  plugin.json                Antigravity plugin manifest (0 top-level skills · 1 agent -> zero global bleed)
agents/secstack/
  agent.md                   Antigravity bare main agent (excludeDefaultComponents, inheritMcp: false)
  worker.md                  Private bare leaf worker spawned by run_workflow
  skills/                    Pure guidance + references (no scripts, no per-skill pyproject.toml)
    screen/                  Discovery guidance + guide_screens.md
    edgar/                   SEC retrieval guidance + guide_filings_and_xbrl.md, guide_ownership_and_governance.md
    market/                  Market data and transcript guidance
    diligence/               Long-only single-company research method + guide_valuation.md
    pitch-like-lou/          VIC-style pitch rendering + 7-pitch reference corpus
    run-workflow/            Antigravity-only run_workflow orchestration guide (excluded from Pi package.json)
package.json                 Pi package manifest exposing extensions and the five research skills
SYSTEM.md                    Pi research-agent identity linked into ~/.pi/secstack-agent/
extensions/                  Pi extensions: restore-tool-envelope.ts and startup-header.ts
scripts/bootstrap.mjs        Isolated Pi-profile installer (~/.pi/secstack-agent)
.github/workflows/           CI (lint.yml) and scheduled insider scan + Discord delivery (insider-scan.yml)
context/                     Agent-maintained project documentation (MAP, CONVENTIONS, DECISIONS)
```

Neither harness exposes `agents/secstack/skills/README.md` as a skill. Pi's `package.json` exposes
only the five research skills and omits `run-workflow`.

## Package internals (`src/secstack/`)

- `core/runtime.py` — process bootstrap (Windows UTF-8 stdio, `truststore` system TLS injection),
  `EDGAR_IDENTITY` resolution, and third-party noise suppression (`edgartools`, `yfinance`, etc.).
- `core/envelope.py` — flat homogeneous JSONL/JSON/CSV/table formatting, dotted `--fields`
  projection, `--output-limit`, `--out`, structured JSONL stderr diagnostics, `RunTracker`, and
  exit codes (`0` ok, `1` error, `2` usage/setup, `3` partial batch).
- `core/inputs.py` — explicit `-` stdin piping, symbol normalization (Yahoo `BRK.B -> BRK-B`,
  EDGAR CIK/ticker), 10-digit canonical CIKs, dashed (`10-2-6`) accessions, and rate parsing.
- `core/cache.py` — atomic UTF-8/JSON writes, advisory file locks with stale-lock recovery,
  CIK-keyed issuer paths under `./sec-cache/` (`$SECSTACK_CACHE_DIR`), and a cross-process
  sliding-window SEC rate limiter (capped conservatively below SEC's 10 req/s per-IP limit).
- `core/http.py` — shared HTTP helpers with retry/backoff on `429`/`5xx` and `CliError` mapping.
- `sources/` — `edgar.py` (company, filings, sections, exhibits, unified EFTS search with retry
  and `<300`-hit date-window bisection, diffs, XBRL facts & as-filed statements), `owners.py`
  (Form 4, 13D/G, 13F via 13f.info with raw SEC fallback), `market.py` (Yahoo quote, bars, returns,
  peers, estimates, calendar), `calls.py` (Yahoo/Quartr transcript scraping via `agent-browser` +
  offline turn cache).
- `scan/` — `insiders.py` (unfiltered by default; Form 4 code `P` buys, z-score dip/rip tags,
  reporting-owner clusters with `same_accession` and verbatim `owners[]`, Schedule 13Ds),
  `screen.py` (preset `data/screens.json` and ad-hoc `--filter`/`--sort` Yahoo equity screens,
  generalized `local_filter`, and retained fundamental snapshot fields), `theme.py` (unfiltered by
  default; SEC EFTS keyword scan via unified `efts_collect`).
- `notify/discord.py` — reads insider scan JSONL (file or `-`), filters with `--only-new` /
  `--all-purchases`, enforces Discord embed size limits, and posts to `$DISCORD_WEBHOOK_URL`.
- `value/__init__.py` — pure stdlib math (`project`, `pv`, `gordon`, `solve`, `grid`, `bridge`,
  `nav_bridge`, `dcf`, `reverse_dcf`, `epv`, `payoff`).
- `cli/` — thin argparse wiring for `company`, `filings`, `facts`, `financials`, `owners`,
  `market`, `calls`, `scan`, `value` (JSON/JSONL case evaluator from file or `-` stdin), `cache`,
  `notify`, `doctor`, plus `secstack python` in `cli/__init__.py`.

## Workspace cache layout (`./sec-cache/`)

All on-disk artifacts live under one workspace cache root (`--cache-dir`, `$SECSTACK_CACHE_DIR`,
or `./sec-cache` by default):

- `issuers/<10-digit-cik>/` — cached SEC filings, sections, exhibits, diffs, and statement CSVs.
- `calls/<ticker>/` — cached earnings-call Markdown (`<Q>-FY<YYYY>.md`) and speaker turn JSONL
  (`<Q>-FY<YYYY>.turns.jsonl`).
- Scan helper caches (market-cap / return lookups) alongside issuer data inside the same root.

Large text responses write atomically to `./sec-cache/` and emit a structured `artifact` record
with `path` on stdout; manage them with `secstack cache path|list|prune`.

## Antigravity plugin data flow

Installing via `agy plugin install` unpacks the repository to
`~/.gemini/config/plugins/secstack/` and registers only the `secstack` main agent (`mainAgent:
true`, `subagent: false`). With no top-level `skills/` directory and `worker.md` co-located under
`agents/secstack/`, coding sessions (`Default`, `clean`, `bare`) never load SECstack resources.

- `agent.md` runs with `excludeDefaultComponents: true` and `inheritMcp: false`, resolves
  `<plugin-root>` (workspace override, local checkout, or installed plugin), and invokes
  `<plugin-root>/bin/secstack`.
- `bin/secstack` sets `UV_PROJECT_ENVIRONMENT="${SECSTACK_VENV:-${XDG_CACHE_HOME:-$HOME/.cache}/secstack/venv}"`
  and execs `uv run --quiet --project "$root" --no-dev --frozen secstack "$@"`. The plugin tree
  stays clean across updates while `./sec-cache/` lands in the user's research workspace.
- `run_workflow` spawns `worker.md` (`type_name="worker"`) for horizontal multi-ticker fan-out,
  peer comps, bulk transcript sweeps, and independent citation audits (`<= 4` concurrent EDGAR
  workers). Single-company synthesis stays in the primary context.

## Pi profile data flow

`scripts/bootstrap.mjs` configures the isolated profile at `~/.pi/secstack-agent`. Its
`settings.json` manages separate top-level Pi package entries for:

- `git:github.com/eggmasonvalue/secstack`
- `git:github.com/eggmasonvalue/pi-setup` (filtered extensions and themes; `skills: []`)
- `git:github.com/eggmasonvalue/pi-context-inspector`
- `git:github.com/eggmasonvalue/pi-bitter-memory`
- `npm:agent-browser` (with `allowScripts` enabled in `~/.pi/secstack-agent/npm/package.json`)

The bootstrap syncs the installed package's root `pyproject.toml` and `uv.lock` into
`~/.pi/secstack-agent/.venv`, sets `SECSTACK_VENV="$HOME/.pi/secstack-agent/.venv"`, and puts
`<installed-secstack>/bin` (`bin/secstack`), the profile venv, and Pi-managed npm binaries on
`PATH` via `shellCommandPrefix` (and the optional `secpi` Bash launcher in `~/.bashrc`). It
creates a relative `SYSTEM.md` symlink into the installed SECstack package.

SECstack's `extensions/restore-tool-envelope.ts` restores Pi's live tool snippets and guidelines
after `SYSTEM.md` replaces Pi's coding-agent identity; `extensions/startup-header.ts` renders the
SECstack research header. Research runs in the primary Pi context with no sub-agent package.
Profile auth, models, sessions, and unrelated settings remain untouched.

## GitHub Actions data flow

- `.github/workflows/lint.yml` — runs `uv run --frozen ruff check .`,
  `uv run --frozen ruff format --check .`, `uv run --frozen pytest`, and
  `npx markdownlint-cli2 "**/*.md"` on pushes to `main`/`master` and pull requests.
- `.github/workflows/insider-scan.yml` — scheduled weekdays at 12:00 UTC (and `workflow_dispatch`):
  1. Runs `./bin/secstack scan insiders --end ... --days ... --zscore ... --min-mcap 50000000 --max-mcap 10000000000 --out scan.jsonl`
     with `EDGAR_IDENTITY` (explicit market-cap bounds because `scan insiders` is unfiltered by
     default), accepting exit `0` (clean) or `3` (partial batch).
  2. When `DISCORD_WEBHOOK_URL` is configured, runs
     `./bin/secstack notify discord scan.jsonl --only-new`.
  3. Uploads `scan.jsonl` as a 90-day workflow artifact.

## Research data flow

```mermaid
flowchart TD
    SC[screen<br/>idea discovery] --> DIL[diligence<br/>underwriting + valuation]
    DIL --> EDG[edgar<br/>filings / XBRL / ownership]
    DIL --> MKT[market<br/>quotes / peers / calls]
    DIL --> PLL[pitch-like-lou<br/>VIC-style pitch]
    SC -.-> CLI[(secstack CLI<br/>+ ./sec-cache/)]
    EDG -.-> CLI
    MKT -.-> CLI
    DIL -.-> CLI
```

- All five research skills are pure guidance and reference docs driving one `secstack` CLI.
- `edgar` and `market` remain independent data-skill domains; `diligence` owns analytical
  synthesis and valuation; `pitch-like-lou` renders a finished thesis.
- Routine 13F queries (`owners holders|manager|position`) use 13f.info while exposing underlying
  SEC periods, CIKs, and accessions; `--source sec` routes directly to raw EDGAR 13F XML.

For installation and CLI quickstart, see [`README.md`](../README.md). For the skill catalog, see
[`agents/secstack/skills/README.md`](../agents/secstack/skills/README.md).
