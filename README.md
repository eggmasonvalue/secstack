# SECstack

SECstack is a long-only US equity research harness covering exchange-listed and OTC/pink-sheet
issuers. It combines a unified `secstack` CLI (`src/secstack/`) with five composable research
skills (`agents/secstack/skills/`) and ships from one repository as both:

- an **Antigravity CLI plugin** (isolated `secstack` bare main agent with zero bleed into coding
  sessions and bounded `run_workflow` fan-out), and
- an isolated **[Pi](https://pi.dev/) profile** (`~/.pi/secstack-agent`, with selected Pi
  extensions, themes, and Pi-managed `agent-browser`).

## Antigravity CLI

SECstack registers one bare custom main agent (`excludeDefaultComponents: true`,
`inheritMcp: false`) with its skills co-located under `agents/secstack/skills/`. Because the
plugin has no top-level `skills/` directory, coding agents (`Default`, `clean`, `bare`) never
load SECstack's research skills or instructions.

### Antigravity prerequisites

- [Antigravity CLI (`agy`)](https://antigravity.google/)
- Python 3.11+ and [uv](https://docs.astral.sh/uv/) on `PATH`
- [`agent-browser`](https://www.npmjs.com/package/agent-browser) on `PATH` for `secstack calls`
  transcript retrieval
- `EDGAR_IDENTITY` exported in your shell for SEC requests (see
  [One-time runtime setup](#one-time-runtime-setup))

### Antigravity install & launch

Install from GitHub (or from a local checkout):

```bash
agy plugin install https://github.com/eggmasonvalue/secstack
```

Verify installation and start a session:

```bash
agy agents
agy --agent secstack
```

Inside any `agy` session, you can also switch to `secstack` via `/agents`.

No manual `uv sync` or shell launcher is required. The agent runs `<plugin-root>/bin/secstack`,
a tracked Bash shim that auto-syncs the committed `uv.lock` into an external cache environment
(`${SECSTACK_VENV:-${XDG_CACHE_HOME:-$HOME/.cache}/secstack/venv}`). The installed plugin
directory stays clean across updates, and cached filings, transcripts, and scan artifacts land
under `./sec-cache/` in your research workspace.

### Workflows in Antigravity

The `secstack` agent enables `run_workflow` with a private bare `worker.md` for horizontal
fan-out—multi-ticker thematic sweeps, shortlist triage after `screen`, peer-comp extraction,
bulk transcript scans, and independent citation audits—capped at `<= 4` concurrent EDGAR
workers (with a cross-process rate limiter inside `secstack` guarding SEC's 10 req/s ceiling).
Single-company thesis synthesis, financial normalization, valuation judgment, and
`diligence` → `pitch-like-lou` rendering stay in the primary context.

## Pi profile

SECstack uses an isolated Pi profile and leaves your default Pi profile untouched:

```text
~/.pi/secstack-agent
```

### Pi install

Prerequisites: Git, Node.js, Pi, Bash (Git Bash on Windows), Python 3.11+, and `uv`.

From Bash, bootstrap the profile in one command:

```bash
(tmp=$(mktemp -d) && git clone --depth 1 https://github.com/eggmasonvalue/secstack "$tmp" && node "$tmp/scripts/bootstrap.mjs"; status=$?; rm -rf "$tmp"; [ "$status" -eq 0 ])
```

`scripts/bootstrap.mjs` is idempotent and safe to rerun. It:

- installs SECstack and its companion top-level Pi packages (`pi-setup` filtered to selected
  extensions and themes, `pi-context-inspector`, `pi-bitter-memory`, and `agent-browser` with
  `allowScripts` enabled);
- syncs the root `pyproject.toml` and `uv.lock` into `~/.pi/secstack-agent/.venv`;
- sets `SECSTACK_VENV="$HOME/.pi/secstack-agent/.venv"` and puts `bin/secstack`, the profile
  venv, and Pi-managed npm binaries on `PATH` via `shellCommandPrefix`;
- links `~/.pi/secstack-agent/SYSTEM.md` to the installed SECstack package; and
- optionally adds a `secpi` Bash launcher to `~/.bashrc`.

Existing profile `auth.json`, `models.json`, provider settings, model selections, sessions, and
unrelated settings are preserved.

### Pi launch & update

Open a new Bash shell (or run `source ~/.bashrc`) and launch with:

```bash
secpi
```

`secpi` forwards standard Pi flags:

```bash
secpi --mode json -p "Run a 5-day insider purchase scan and summarize clusters."
```

Without the launcher, start the profile directly:

```bash
PI_CODING_AGENT_DIR="$HOME/.pi/secstack-agent" pi
```

Update all Pi-managed packages in the profile:

```bash
secpi update --extensions
```

Inside Pi, run `/reload` to pick up updated extensions and skills. Because `bin/secstack`
resolves dependencies from the installed package's committed `uv.lock` into `$SECSTACK_VENV`,
Python dependencies stay aligned automatically after updates.

### Included Pi packages

- `git:github.com/eggmasonvalue/secstack` — unified `secstack` CLI, five research skills,
  research-agent prompt envelope (`restore-tool-envelope.ts`), and startup header
  (`startup-header.ts`)
- `git:github.com/eggmasonvalue/pi-setup` — selected extensions (`annotate`, `btw`,
  `cache-ttl-timer`, `notify`, `session-context`, `session-namer`, `shake`, `tavily-web`,
  `tool-descriptions`, `vibe-spinner`) and themes (`midnight-pastel`, `pastel-dark`,
  `pastel-light`); coding skills excluded
- `git:github.com/eggmasonvalue/pi-context-inspector` — `/system-context` overlay
- `git:github.com/eggmasonvalue/pi-bitter-memory` — compaction archives and workspace session
  search
- `npm:agent-browser` — browser driver for earnings-call transcript retrieval

Research runs in the primary Pi context; no sub-agent package is installed.

## One-time runtime setup

SEC EDGAR requests require a fair-access User-Agent identity (`"Name email@example.com"`).
Export it in your shell profile; never commit it:

```bash
export EDGAR_IDENTITY="Jane Analyst jane@example.com"
```

Earnings-call transcript retrieval (`secstack calls`) uses `agent-browser`. Install its browser
runtime once (globally on `PATH` for Antigravity; managed by Pi's npm root under `secpi`):

```bash
agent-browser install
agent-browser --version
```

Optional Discord delivery for insider scans (`secstack notify discord`):

```bash
export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."
```

Verify local environment, cache writability, and live upstream access (SEC, Yahoo Finance,
13f.info):

```bash
secstack doctor --live
```

## CLI overview & composability

Every command runs through one binary (`secstack` on `PATH` in Pi, or `<plugin-root>/bin/secstack`
in Antigravity). Commands follow a uniform contract:

- **Flat homogeneous JSONL on stdout** with raw unrounded numbers, decimal `*_fraction` rates,
  ISO dates, 10-digit zero-padded CIKs, and dashed (`10-2-6`) accession numbers.
- **Formatting & projection flags** on data commands: `--format {jsonl,json,csv,table}`,
  `--fields a,b.c`, `--output-limit N`, `--out PATH`, and `-v` for verbose progress on stderr.
- **Silent stderr on exit `0`**; structured JSONL diagnostics on stderr on error or partial
  results. Exit codes: `0` ok, `1` failed, `2` usage/setup, `3` partial batch.
- **Multi-target positional args & explicit `-` stdin piping** across commands.
- **Disk-backed large artifacts**: filings, sections, exhibits, statement CSVs, and call
  transcripts are cached atomically under `./sec-cache/` (`$SECSTACK_CACHE_DIR`) and stdout
  emits a structured `artifact` record with `path`.
- **Pre-bootstrapped Python escape hatch**: `secstack python` runs inline code, modules, or
  scripts inside the locked environment with UTF-8 stdio, `truststore` TLS, `EDGAR_IDENTITY`,
  `edgartools`, `yfinance`, `pandas`, `numpy`, and `secstack.value` ready.

Quick examples:

```bash
# Pipe a preset or ad-hoc Yahoo equity screen straight into live quotes
secstack scan screen near-52wk-low --fields ticker \
  | secstack market quote - --fields ticker,price,market_cap
secstack scan screen \
  --filter pctheldinsider:gte:20 \
  --filter lastclosetevebitda.lasttwelvemonths:btwn:0,8 \
  --sort lastclosetevebitda.lasttwelvemonths:asc \
  --size 15 --format table

# Inspect recent 10-K filings and top 13F holders (share counts + QoQ deltas)
secstack filings list NVR --form 10-K --limit 3
secstack owners holders NVR --top 10 --format table

# Run a decoupled insider scan and deliver only the newest day's alerts to Discord
secstack scan insiders --days 5 --out scan.jsonl
secstack notify discord scan.jsonl --only-new

# Implied growth rate via JSON-stdin reverse DCF
printf '%s\n' '{"base_fcff": 1200, "years": 10, "wacc": "10%", "terminal_growth": "3%", "shares": 500, "net_claims": 200, "price": 75}' \
  | secstack value reverse -

# Custom model via the locked Python escape hatch
secstack python -c 'from secstack.value import project, dcf; print(dcf(project(100, [(0.12, 5), (0.06, 5)]), wacc=0.10, terminal_growth=0.03, shares=50, net_claims=-40, price=32))'
```

Run `secstack --help` or `secstack <command> --help` for the complete command tree (`company`,
`filings`, `facts`, `financials`, `owners`, `market`, `calls`, `scan`, `value`, `cache`,
`notify`, `doctor`, `python`).

## Skills

The five research skills live under `agents/secstack/skills/` as pure guidance and references
(overview in [`agents/secstack/skills/README.md`](agents/secstack/skills/README.md)):

```text
screen → diligence → edgar / market → pitch-like-lou
```

## Development

Repository layout and data flow live in [`context/MAP.md`](context/MAP.md); coding and CLI
rules live in [`context/CONVENTIONS.md`](context/CONVENTIONS.md). Run before opening a PR:

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest
npx markdownlint-cli2 "**/*.md"
```

When changing Antigravity plugin metadata or agent definitions, also validate with:

```bash
agy plugin validate .
```
