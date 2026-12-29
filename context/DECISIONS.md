# DECISIONS.md

Curated ADR log for durable, non-obvious project-level choices. Not a changelog or worklog.

Append-only log of intentional tradeoffs. Newest entries on top. Read before changing or
re-litigating a choice.

Format:

```text
## YYYY-MM-DD — <short decision title>
Context: what forced the choice
Decision: what we chose
Tradeoff: what we gave up / what we rejected and why
Status: active | superseded by <date/title>
```

---

## 2026-12-29 — Unified `secstack` package, committed `uv.lock`, and tracked `bin/secstack` shim

Context: Maintaining separate per-skill `pyproject.toml` files, duplicated `scripts/_common.py`
bootstraps, and per-skill external `uv` cache venvs caused dependency drift, repeated cold venv
syncs, inconsistent error handling, and fragile cross-skill script path invocation in both
Antigravity and Pi.
Decision: Consolidate all runtime code into one root Python package (`src/secstack/` with
`pyproject.toml` and committed `uv.lock`), strip all scripts and `pyproject.toml` files out of
`agents/secstack/skills/` so skills are pure guidance + references, and ship a tracked LF Bash
shim (`bin/secstack`) that executes `uv run --quiet --project "$root" --no-dev --frozen secstack`
against a single external venv (`${SECSTACK_VENV:-${XDG_CACHE_HOME:-$HOME/.cache}/secstack/venv}`).
Keep Antigravity's bare agent isolation (`excludeDefaultComponents: true`, `inheritMcp: false`)
and Pi's `bootstrap.mjs` profile sync pointing at this single root package and shim. Centralize
Windows UTF-8 stdio, `truststore` TLS injection, CIK-keyed `./sec-cache/`, and cross-process SEC
rate limiting in `src/secstack/core/`.
Tradeoff: Individual skills are no longer independently installable as standalone script folders;
in exchange, both harnesses share one locked runtime, one fast venv, one cache layout, one test
suite (`pytest`), and zero duplicated bootstrap code.
Status: active

## 2026-12-29 — Homogeneous flat JSONL stdout, silent stderr on exit 0, and explicit `-` stdin

Context: Earlier scripts emitted human-formatted markdown/tables or file paths with mixed progress
chatter on stdout/stderr, forcing agents to scrape text, guess units, and wrap every script call
in bespoke glue. Auto-sniffing stdin also hung commands invoked under non-TTY tool runners.
Decision: Standardize `secstack` data commands on flat homogeneous JSONL records on stdout with
raw unrounded numbers, decimal `*_fraction` rates, ISO dates, 10-digit zero-padded CIKs, and
dashed (`10-2-6`) accession numbers—plus shared `--format {jsonl,json,csv,table}`, `--fields`,
`--output-limit`, `--out`, and `-v` flags. Keep stderr completely silent on exit `0` (emitting
structured JSONL diagnostics on error/partial), enforce exit codes `0/1/2/3`, cache large text
artifacts to `./sec-cache/` while emitting `artifact` pointers on stdout, and require explicit
`-` for stdin piping.
Tradeoff: Raw JSONL is less immediately readable to humans without `--format table`; in exchange,
commands pipe deterministically in Bash and codemode, never hang on non-TTY stdin, and never
corrupt stdout with library chatter.
Status: active

## 2026-12-29 — Unified EFTS search without regex event NLP, unfiltered SEC scanners, and ad-hoc Yahoo screens

Context: A dedicated `scan events` scanner relied on brittle regex NLP over 8-K Items 7.01/8.01
and duplicated EFTS logic, while default Yahoo market-cap filtering silently excluded OTC and
microcap SEC filings and triggered unnecessary Yahoo calls. Meanwhile, Yahoo screening required
editing `screens.json` for one-off queries.
Decision: Delete `scan events` and route all full-text and 8-K/exhibit discovery through one
unified EFTS primitive (`efts_collect` in `src/secstack/sources/edgar.py`: rate-limited retries,
automatic date-window bisection below 300 hits, client-side `--item` verification, and
`results_truncated` warnings) backing `secstack filings search` and `secstack scan theme`. Leave
`scan insiders` and `scan theme` unfiltered by default (opt-in `--min-mcap`/`--max-mcap`, passed
explicitly by `.github/workflows/insider-scan.yml`), report exact `same_accession` and verbatim
`owners[]` on insider clusters without name-root heuristics, and add ad-hoc `--filter`/`--sort`
plus generalized `local_filter` to `secstack scan screen`.
Tradeoff: Drops canned conference-date parsing and requires explicit bounds when a mid-cap SEC
filter is wanted; gains full US exchange + OTC coverage, zero regex NLP drift, and composable
ad-hoc discovery.
Status: active

## 2026-12-29 — JSON-stdin `secstack value`, pure `secstack.value` library, and `secstack python` escape hatch

Context: Standalone `dcf.py` and `epv.py` scripts handled only fixed single-stage templates, while
wide per-model CLI flag trees duplicated Python signatures and broke down on nested structures
(claims, option tranches, scenarios, NAV assets, multi-axis grids).
Decision: Implement pure, stdlib-only valuation primitives in `src/secstack/value/` (`project`,
`pv`, `gordon`, `solve`, `grid`, `bridge`, `nav_bridge`, `dcf`, `reverse_dcf`, `epv`, `payoff`),
expose them via a sleek JSON/JSONL-stdin CLI (`secstack value {dcf,reverse,epv,bridge,payoff,nav,grid} <file|->`)
whose accepted fields are derived directly from function signatures, and provide `secstack python`
(`-c`, `-m`, `-`, or script path) for bespoke modeling inside the locked environment with UTF-8
stdio, `truststore` TLS, `EDGAR_IDENTITY`, `edgartools`, `yfinance`, `pandas`, `numpy`, and
`secstack.value` ready.
Tradeoff: Callers pass JSON objects instead of positional CLI flags for structured valuation runs;
eliminates flag bloat and the cliff between CLI templates and custom Python models without
polluting skills with scripts.
Status: active

## 2026-12-29 — Decoupled scan JSONL and `secstack notify discord --only-new`

Context: Coupling Discord webhook delivery directly inside the insider-scanner script made scans
harder to test, inspect, replay, or fan out to other consumers, and risked re-alerting prior days
within a 5-day cluster lookback window.
Decision: Keep `secstack scan insiders` strictly a pure scanner emitting JSONL (`--out scan.jsonl`
or stdout) and move alert formatting, embed sizing, and webhook delivery into a separate
`secstack notify discord <input|->` command with `--only-new` (alerting only on the newest
`filed` date in the input), `--all-purchases`, and `--dry-run`. Wire `.github/workflows/insider-scan.yml`
as two steps (`scan insiders --min-mcap 50000000 --max-mcap 10000000000 --out scan.jsonl` →
`notify discord scan.jsonl --only-new`) and upload `scan.jsonl` as an artifact.
Tradeoff: Callers run two commands instead of one flag; gains replayable scan artifacts, clean
unit testing of Discord formatting, and zero coupling between discovery and delivery.
Status: active

## 2026-12-29 — Minimal underwriting floor in `diligence` and lean `pitch-like-lou` corpus manifest

Context: Static archetype playbooks (`references/archetypes/*.md`), a rigid `memo_template.md`,
redundant analytical prose guides, and bracketed evidence-badge scaffolding pushed research into
box-checking and form-filling rather than isolating the variables that decide whether a stock is
mispriced.
Decision: Keep `diligence` minimal — embed Norbert Lou's underwriting floor directly in
`diligence/SKILL.md` with only `references/guide_valuation.md` alongside it — and keep
`pitch-like-lou` as a lean craft guide and 7-pitch corpus manifest without template scripts or
fixed memo skeletons.
Tradeoff: Gives up canned per-archetype checklists and multi-guide scaffolding; gains sharper,
decision-driven analysis with minimal prompt bloat.
Status: active

## 2026-11-21 — Package Antigravity plugin and Pi from a single skill root under `agents/secstack/skills/`

Context: An Antigravity plugin with a top-level `skills/` folder exposes those skills to every
session while enabled, causing equity-research prompts and slash commands to bleed into coding
agents (`Default`, `clean`, `bare`). Meanwhile, both Pi and Antigravity must share one source of
truth for the five research skills.
Decision: Place `.antigravity-plugin/plugin.json` at the repo root, keep no top-level `skills/`
directory, and relocate the five research skills into `agents/secstack/skills/` alongside
`agent.md`, `worker.md`, and an Antigravity-only `run-workflow` skill. Point Pi's `package.json`
and `scripts/bootstrap.mjs` at the five research directories under `agents/secstack/skills/` while
omitting `run-workflow`.
Tradeoff: Antigravity's plugin UI reports `0 skills · 1 agent`, and moving `skills/` updates
`package.json`, `bootstrap.mjs`, and workflows; in exchange, coding sessions get zero bleed and
both harnesses share a single skill tree.
Status: active

## 2026-11-21 — Run the Antigravity `secstack` agent bare with external `uv` cache venvs

Context: On `agy v1.5.14`, omitting `excludeDefaultComponents` keeps `<artifacts>` (pushing
reports into `~/.gemini/antigravity-cli/brain/<uuid>` instead of the research workspace),
`<communication_style>`, and workspace `.agents/skills/` bleed. Conversely,
`excludeDefaultComponents: true` strips `<skills>` completely and Antigravity does not expand
`${PLUGIN_ROOT}` in `agent.md`. Separately, `agy plugin install` unpacks files without running a
post-install `uv sync` or providing a shell-prefix hook.
Decision: Configure `agents/secstack/agent.md` with `excludeDefaultComponents: true` and
`inheritMcp: false`, inline the concise six-skill catalog with ordered plugin-root resolution,
and instruct `agent.md` and `worker.md` to invoke dependency-backed skill scripts via per-skill
`UV_PROJECT_ENVIRONMENT="${XDG_CACHE_HOME:-$HOME/.cache}/secstack/<skill>" uv run --project ...`.
Tradeoff: Bare mode drops skill slash commands (such as `/screen`) and requires keeping the short
catalog entries in `agent.md` in sync with `SKILL.md` frontmatter; in exchange, Turn-0 overhead
stays ~3.5k tokens, isolation is complete, memos stay in the research workspace, and the
installed plugin directory stays clean across updates.
Status: superseded by 2026-12-29 — Unified `secstack` package, committed `uv.lock`, and tracked `bin/secstack` shim (bare-agent isolation remains active; per-skill cache venvs were replaced by `bin/secstack` and a single `$SECSTACK_VENV`)

## 2026-11-21 — Allow bounded `run_workflow` fan-out in Antigravity while keeping single-company diligence in the primary context

Context: `2026-08-12 — Keep research in the primary Pi context` rejected general sub-agents due
to tool-descriptor tax, weaker-model delegation, and lossy handoffs. Antigravity's `run_workflow`
adds only one tool (~395 tokens), spawns a bare `worker.md` (~2k tokens) on the same frontier
model, enforces JSON-Schema `finish` outputs, supports stateful follow-up turns within a workflow,
and shares `./sec-cache/` on disk.
Decision: Expose `run_workflow` with private `agents/secstack/worker.md` in the Antigravity
`secstack` agent strictly for horizontal multi-ticker sweeps, shortlist triage, peer-comp
extraction, bulk transcript scans, and independent post-memo citation audits—with lossless
provenance schemas and `<= 4` concurrent EDGAR workers (respecting SEC's 10 req/s IP limit).
Keep single-company thesis formation, normalization, valuation judgment, and `diligence` →
`pitch-like-lou` rendering in the primary context. Pi remains single-context.
Tradeoff: Adds ~395 Turn-0 tokens and an Antigravity-only `run-workflow` skill; unlocks clean
multi-ticker sweeps without polluting the primary window with 100k+ tokens of raw peer filings.
Status: active

## 2026-08-31 — Distill routine 13F queries while preserving SEC-level provenance

Context: SEC 13F filings are authoritative but awkward for reverse stock-holder lookup and
routine manager history, while 13f.info already resolves managers, CUSIPs, filing portfolios,
and position histories. Exposing provider URLs or low-level CUSIP flags would invite agents to
leave the tool surface and repeat work.
Decision: Use 13f.info behind `secstack owners {holders,manager,position}` for routine stock-,
manager-, and manager-position queries. Keep the agent-facing interface job-based, abstract the
intermediary from generated reports, and expose the underlying SEC period, CIK, and accession.
Use `--source sec` (raw EDGAR) for fields the distilled route omits, provider failure,
discrepancies, or requested verification.
Tradeoff: Routine queries depend on an unofficial distilled backend and its HTML/JSON shape, but
agents get a smaller, more capable interface while retaining a direct path to the regulatory
record.
Status: active

## 2026-08-12 — Replace Pi's coding identity without duplicating tool or skill guidance

Context: A profile-level `SYSTEM.md` replaces Pi's default prompt, which removes the
coding-agent identity as required but also suppresses Pi's dynamic tool snippets and guidelines.
A copied system file would also become stale after `pi update --extensions`.
Decision: Keep a one-line research identity in the SECstack package; bootstrap creates a relative
profile `SYSTEM.md` symlink to it. A package extension (`extensions/restore-tool-envelope.ts`)
reconstructs Pi's prompt envelope from live tool metadata, leaving all research procedure in the
matching skills.
Tradeoff: The extension mirrors a small, stable part of Pi's prompt assembly, but preserves
active-tool changes automatically and avoids a second copy of tool or research guidance.
Status: active

## 2026-08-12 — Keep the profile free of coding-task resources

Context: The shared `pi-setup` package includes global coding guidance and coding-oriented
skills, but SECstack is a dedicated research profile.
Decision: Load only SECstack's selected `pi-setup` extensions and themes. Do not link
`AGENTS.md` or `APPEND_SYSTEM.md`, and exclude all `pi-setup` skills by keeping the package's
skill filter empty.
Tradeoff: The profile does not inherit general coding workflow improvements, preserving a
smaller research-specific context and avoiding unrelated instructions.
Status: active

## 2026-08-12 — Keep research in the primary Pi context

Context: Sub-agent tools consume substantial context for their descriptors, can hide vital
research context, and introduce uncertain quality and cost tradeoffs when only weaker models
are available for delegation.
Decision: Do not install or invoke `pi-subagent`; the research workflow runs in the primary
Pi context.
Tradeoff: Research cannot be split across independent agents, but the full evidence trail and
model judgment stay together without an extra model-selection or context-budget dependency.
Status: active

## 2025-06-21 — Fetch earnings-call transcripts through `agent-browser` instead of a direct HTTP client

Context: Yahoo Finance transcript pages are JavaScript-rendered and bot-hostile when scraped with
a plain HTTP client.
Decision: Drive `secstack calls` (used by the `market` skill) through `agent-browser` and cache
rendered Markdown and speaker-turn JSONL under `./sec-cache/calls/`.
Tradeoff: Adds a Node/`agent-browser` install step in exchange for reliable access to dynamic
transcript pages and fast offline search across cached turns.
Status: active

## 2025-06-20 — Insider signals are volatility-adjusted via z-score

Context: A fixed percentage move (e.g. -20%) is routine for a biotech but exceptional for a
utility, so a flat threshold misfires across the universe.
Decision: Tag dip/rip buys by the z-score of the 22-trading-day return as of the transaction date
against that stock's prior 252 rolling 22-day returns (default ±1.5σ) rather than a fixed percent
move; only Form 4 open-market purchases (code `P`) are counted.
Tradeoff: Requires per-stock volatility history and tuning of the z-score threshold; rejects the
simpler but universe-blind fixed-percent rule.
Status: active

## 2025-06-18 — Drop dollar values from 13F holdings output

Context: 13F dollar figures are stale (quarter-lagged, snapshot-priced) and invited false
precision in downstream memos.
Decision: Emit share counts and QoQ share deltas only; the analyst divides 13F shares by shares
outstanding to derive ownership percentage.
Tradeoff: Loses an at-a-glance dollar figure in exchange for not anchoring on misleading stale
values.
Status: active

## 2025-06-16 — Progressive disclosure across all `SKILL.md` files

Context: Loading every reference and guide into context up front is token-heavy and drowns the
model's own judgment.
Decision: Each `SKILL.md` stays terse and points to `references/` guides the agent loads only
when needed; capabilities are framed around jobs, not file types.
Tradeoff: An agent must take an extra hop to load detail; gains a smaller, sharper default
context window.
Status: active

## 2025-06-15 — Consolidate the skills into a single monorepo

Context: Five related skills were drifting independently with duplicated bootstrap and
cross-references.
Decision: Keep all skills in one repo with shared root tooling (ruff, markdownlint, CI) while
each skill stayed self-contained and independently installable.
Tradeoff: One repo's CI gates every skill; gains shared conventions and a single source of truth
for cross-skill paths.
Status: superseded by 2026-12-29 — Unified `secstack` package, committed `uv.lock`, and tracked `bin/secstack` shim (monorepo kept; independent per-skill installability dropped in favor of one unified CLI package)

## 2025-06-15 — Centralize runtime bootstrap in each skill's `_common.py`

Context: Windows consoles raise `UnicodeEncodeError` on emoji-rich output, and corporate
TLS-inspecting proxies break HTTPS with `CERTIFICATE_VERIFY_FAILED`.
Decision: On import, each skill's `_common.py` reconfigured stdout/stderr to UTF-8 on Windows
and injected `truststore` into SSL when available; it also owned the SEC identity contract and
cache layout shared across scripts.
Tradeoff: Import side effects and three copied `_common.py` files in exchange for identical
runtime setup per skill.
Status: superseded by 2026-12-29 — Unified `secstack` package, committed `uv.lock`, and tracked `bin/secstack` shim (runtime bootstrap now lives once in `src/secstack/core/runtime.py`)
