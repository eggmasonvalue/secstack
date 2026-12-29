# CONVENTIONS.md

Terse imperative rules. No rationale here — rationale belongs in `context/DECISIONS.md` when it
passes the decision-log bar.

## Tooling commands

- Lint Python: `uv run ruff check .`
- Format Python: `uv run ruff format .`
- Check formatting: `uv run ruff format --check .`
- Run unit & contract tests: `uv run pytest`
- Lint Markdown: `npx markdownlint-cli2 "**/*.md"`
- Sync dependencies: `uv sync`
- Verify live upstream connectivity: `secstack doctor --live`

## Testing

- Write fast, offline `pytest` unit and contract tests under `tests/` for pure logic, parsers,
  valuation primitives, and CLI input/output/exit-code contracts.
- Never hit live networks in `tests/`; mock or stub upstream clients.
- Use `secstack doctor --live` for live SEC, Yahoo Finance, and 13f.info connectivity checks.
- Do not add LLM prompt-evaluation suites or eval workspaces.

## Python & package structure

- Target Python 3.11; keep `line-length = 100`.
- Write Google-style docstrings on public modules and classes (`ruff` `D` rules).
- Keep all runtime code under `src/secstack/` and lock dependencies in root `pyproject.toml` +
  `uv.lock`.
- Keep `agents/secstack/skills/` pure Markdown guidance and references; do not add skill-local
  scripts or per-skill `pyproject.toml` files.
- Keep `bin/secstack` LF-terminated (`.gitattributes`).
- Call `secstack.core.runtime.bootstrap_runtime()` on CLI entry and wrap noisy third-party calls
  in `suppress_library_noise()`.
- Keep `secstack.value` pure stdlib math with no I/O, network calls, printing, or `sys.exit`.
- Never hard-code `EDGAR_IDENTITY` or `DISCORD_WEBHOOK_URL`; read them from the environment.

## CLI contract

- Emit flat, homogeneous JSONL records on stdout by default.
- Support `--format {jsonl,json,csv,table}`, `--fields`, `--output-limit`, `--out`, and `-v` on
  data commands via `secstack.core.envelope`.
- Keep stderr completely silent on exit `0` unless `-v` is passed.
- Emit structured JSONL diagnostics on stderr for errors and partial failures.
- Use defined exit codes only: `0` ok, `1` failed, `2` usage/setup error, `3` partial batch.
- Accept multi-target positional arguments and explicit `-` for stdin piping; never auto-sniff
  stdin.
- Emit raw unrounded numbers, decimal `*_fraction` rates, ISO-8601 dates/timestamps, 10-digit
  zero-padded CIKs, and canonical dashed (`10-2-6`) SEC accession numbers.
- Write large text artifacts atomically under CIK-keyed `./sec-cache/` (`$SECSTACK_CACHE_DIR`)
  and emit a structured `artifact` pointer with `path` on stdout.
- Gate every SEC EDGAR HTTP request through `secstack.core.cache.sec_rate_limit()`.

## SEC & market domain invariants

- Count only Form 4 open-market purchases (code `P`) as insider buys.
- Emit 13F share counts and QoQ share deltas only; never emit stale 13F dollar values.
- Normalize Yahoo share-class tickers with hyphens (`BRK.B` → `BRK-B`).
- Keep cache output under git-ignored `./sec-cache/`; never commit caches or secrets.

## Markdown & docs

- Keep each `SKILL.md` terse and defer detail to `references/`.
- Keep `EDGAR_IDENTITY` environment setup instructions in root `README.md` only — never in
  `SKILL.md`, `agent.md`, or `worker.md`.
- Ensure all Markdown files pass `npx markdownlint-cli2 "**/*.md"`.
- Append to `context/DECISIONS.md` only when a choice passes the decision-log bar in `AGENTS.md`.

## Git

- Work on a branch and open a PR. Never commit directly to `main`.
