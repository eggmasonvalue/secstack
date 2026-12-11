"""Fetch earnings call transcripts from Yahoo Finance for a given ticker.

Uses ``agent-browser`` (a browser automation CLI) to scrape the
public Yahoo Finance earnings-call pages (powered by Quartr). Yahoo Finance
requires JavaScript rendering and blocks plain HTTP clients, so a real browser
is the only reliable approach.

Two modes:

  --list    Print the available transcripts (title + URL) without downloading.
  (default) Download all (or a filtered subset) and write to the cache.

Filtering: ``--latest N`` grabs only the N most recent calls; ``--quarter``
and ``--year`` narrow to a specific period (e.g. ``--year 2025 --quarter Q3``).

Output is one ``.md`` file per transcript, structured for LLM consumption:
  - Front-matter metadata (ticker, quarter, date, source URL)
  - AI-generated summary (when Yahoo provides one)
  - Full transcript with Markdown headings per speaker turn, making it
    greppable and easy to jump to a specific speaker or Q&A section.

Files are written to ``<cache>/<TICKER>/transcripts/`` and absolute paths are
printed to stdout (one per line). Progress goes to stderr.

Prerequisite: ``agent-browser`` must be installed and on PATH.
Run ``--help`` for the full flag reference.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import _common as c

_BASE = "https://finance.yahoo.com"
_DELAY = 2.0  # polite delay between page fetches (seconds)
_MAX_ATTEMPTS = 3
_RETRY_DELAY = 3.0  # base backoff between transient Yahoo retries (seconds)
_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_OWNS_SESSION = not bool(os.environ.get("AGENT_BROWSER_SESSION"))
_SESSION = os.environ.get("AGENT_BROWSER_SESSION") or f"secstack-transcripts-{os.getpid()}"
_SESSION_STARTED = False


# ---------------------------------------------------------------------------
# Cache helpers
# ---------------------------------------------------------------------------


def _cache_root(cli_value: str | None = None) -> Path:
    root = cli_value or os.environ.get("TRANSCRIPT_CACHE_DIR") or "transcript-cache"
    return Path(root).resolve()


def _safe(part: str) -> str:
    return re.sub(r"[^\w\-.]", "-", str(part)).strip("-") or "x"


def _transcript_dir(root: Path, ticker: str) -> Path:
    d = root / ticker.upper() / "transcripts"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------------------
# agent-browser helpers
# ---------------------------------------------------------------------------


def _find_agent_browser() -> str:
    import shutil

    for name in ["agent-browser", "agent-browser.cmd"]:
        found = shutil.which(name)
        if found:
            return found
    return "agent-browser"


def _browser_env() -> dict[str, str]:
    """Return subprocess env with an isolated session and desktop User-Agent."""
    env = os.environ.copy()
    env.setdefault("AGENT_BROWSER_SESSION", _SESSION)
    env.setdefault("AGENT_BROWSER_USER_AGENT", _USER_AGENT)
    return env


def _run_agent_browser(args: list[str], timeout: int = 45) -> str:
    """Run an agent-browser command and return stdout."""
    exe = _find_agent_browser()
    try:
        result = subprocess.run(
            [exe, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout + 15,
            shell=False,
            env=_browser_env(),
        )
        if result.returncode != 0:
            stderr = result.stderr.strip()
            if stderr:
                c.log(f"  agent-browser stderr: {stderr[:300]}")
            return ""
        return result.stdout.strip()
    except FileNotFoundError:
        c.log(
            "ERROR: agent-browser is not installed or not on PATH.\n"
            "Install agent-browser and run `agent-browser install` (or run it from the active SECstack Pi profile after bootstrap)."
        )
        sys.exit(2)
    except subprocess.TimeoutExpired:
        c.log("WARNING: agent-browser command timed out.")
        return ""


def _open_url(url: str, timeout: int = 45) -> bool:
    global _SESSION_STARTED
    _SESSION_STARTED = True
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        if _run_agent_browser(["open", url], timeout=timeout):
            return True
        if attempt < _MAX_ATTEMPTS:
            c.log(f"  Browser open failed (attempt {attempt}/{_MAX_ATTEMPTS}); retrying...")
            time.sleep(_RETRY_DELAY * attempt)
    return False


def _close_session() -> None:
    """Close the dedicated agent-browser session if this script started it."""
    if _OWNS_SESSION and _SESSION_STARTED:
        _run_agent_browser(["close"], timeout=15)


def _run_browser_script(script: str, timeout: int = 45) -> str:
    """Run page-context JS via `agent-browser eval`, return stdout."""
    b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
    out = _run_agent_browser(["eval", "-b", b64], timeout=timeout)
    if out.startswith('"') and out.endswith('"'):
        try:
            unwrapped = json.loads(out)
            if isinstance(unwrapped, str):
                return unwrapped
        except Exception:
            pass
    return out


# ---------------------------------------------------------------------------
# Step 1: List available transcripts
# ---------------------------------------------------------------------------


def _is_transient_yahoo_error(text: str) -> bool:
    """Detect Yahoo Finance's transient 'Will be right back...' error page."""
    return bool(re.search(r"will be right back", text, re.I))


def _fetch_listing(ticker: str) -> list[dict] | None:
    """Fetch available transcripts, or return None when retrieval fails."""
    url = f"{_BASE}/quote/{ticker}/earnings-calls/"
    script = r"""
JSON.stringify((() => {
  const links = Array.from(document.querySelectorAll('a[href*="earnings_call"]'))
    .map(a => ({
      url: a.getAttribute("href"),
      title: (a.textContent || "").trim() || a.getAttribute("aria-label") || a.getAttribute("href")
    }))
    .filter(x => x.url)
    .filter((x, i, all) => all.findIndex(y => y.url === x.url) === i);
  const text = ((document.querySelector("main") || document.body).innerText || "").slice(0, 5000);
  return { links, text };
})())
"""
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        if not _open_url(url, timeout=45):
            return None
        time.sleep(3)
        raw = _run_browser_script(script)
        if not raw:
            if attempt < _MAX_ATTEMPTS:
                c.log(f"  Empty listing response (attempt {attempt}/{_MAX_ATTEMPTS}); retrying...")
                time.sleep(_RETRY_DELAY * attempt)
                continue
            return None
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            c.log("ERROR: could not parse Yahoo's transcript listing response.")
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("links"), list):
            return None
        if payload["links"]:
            return payload["links"]
        text = str(payload.get("text", ""))
        if re.search(
            r"no (?:earnings call )?transcripts|transcripts? (?:are )?not available", text, re.I
        ):
            return []
        if attempt < _MAX_ATTEMPTS:
            reason = (
                "Yahoo returned a transient 'Will be right back' page"
                if _is_transient_yahoo_error(text)
                else "Yahoo loaded without a transcript list"
            )
            c.log(f"  {reason} (attempt {attempt}/{_MAX_ATTEMPTS}); retrying...")
            time.sleep(_RETRY_DELAY * attempt)
            continue
        c.log("ERROR: Yahoo loaded without a transcript list or an explicit no-data message.")
        return None
    return None


# ---------------------------------------------------------------------------
# Step 2: Fetch a single transcript
# ---------------------------------------------------------------------------


def _fetch_transcript(url: str) -> dict | None:
    """Fetch and parse a single transcript page."""
    full_url = f"{_BASE}{url}" if url.startswith("/") else url
    script = r"""
JSON.stringify((() => {
  const main = document.querySelector("main");
  if (!main) {
    return {
      error: "no main element",
      body: (document.body ? document.body.innerText || "" : "").slice(0, 500)
    };
  }
  const h1 = main.querySelector("h1");
  const title = h1 ? h1.textContent.trim() : "";
  const dateMatch = document.body.textContent.match(
    /[A-Z][a-z]{2}\s+\d{1,2},\s+\d{4},?\s+\d{1,2}:\d{2}\s+[AP]M\s+\w+/
  );
  const date = dateMatch ? dateMatch[0] : "";
  const summaryP = document.querySelector(".summary p");
  const summary = summaryP ? summaryP.textContent.trim() : "";
  const items = document.querySelectorAll(".items > .item");
  const blocks = [];
  for (const item of items) {
    const speakerSpan = item.querySelector(".speakerInfo > span");
    const speakerDesc = item.querySelector(".speakerDesc");
    const headline = item.querySelector(".headline");
    const timestampP = headline ? headline.querySelector("p") : null;
    const contentP = item.querySelector(":scope > p");
    const speaker = speakerSpan ? speakerSpan.textContent.trim() : "Unknown";
    const role = speakerDesc ? speakerDesc.textContent.trim() : "";
    const timestamp = timestampP ? timestampP.textContent.trim() : "";
    const text = contentP ? contentP.textContent.trim() : "";
    if (text) {
      blocks.push({ speaker, role, timestamp, text });
    }
  }
  return { title, date, summary, blocks };
})())
"""
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        if not _open_url(full_url, timeout=50):
            return None
        time.sleep(4)
        raw = _run_browser_script(script, timeout=50)
        if not raw:
            if attempt < _MAX_ATTEMPTS:
                c.log(
                    f"    Empty transcript response (attempt {attempt}/{_MAX_ATTEMPTS}); retrying..."
                )
                time.sleep(_RETRY_DELAY * attempt)
                continue
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            c.log("WARNING: could not parse transcript response.")
            return None
        if not data.get("error") and data.get("blocks"):
            return data
        body = str(data.get("body", ""))
        if attempt < _MAX_ATTEMPTS:
            reason = (
                "Yahoo returned a transient 'Will be right back' page"
                if _is_transient_yahoo_error(body)
                else data.get("error") or "no transcript blocks rendered"
            )
            c.log(f"    {reason} (attempt {attempt}/{_MAX_ATTEMPTS}); retrying...")
            time.sleep(_RETRY_DELAY * attempt)
            continue
        if data.get("error"):
            c.log(f"    WARNING: {data['error']}")
            return None
        return data
    return None


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------


def _render_markdown(ticker: str, url: str, data: dict) -> str:
    """Render a parsed transcript as LLM-friendly Markdown."""
    lines = []
    lines.append(f"# {data['title']}")
    lines.append("")
    lines.append(f"- **Ticker:** {ticker.upper()}")
    if data.get("date"):
        lines.append(f"- **Date:** {data['date']}")
    full_url = f"{_BASE}{url}" if url.startswith("/") else url
    lines.append(f"- **Source:** {full_url}")
    lines.append("")

    if data.get("summary"):
        lines.append("## Summary")
        lines.append("")
        lines.append(data["summary"])
        lines.append("")

    # Detect Q&A boundary: first Operator turn after prepared remarks that
    # mentions "question" (the standard transition phrase).
    qa_index = None
    found_non_operator = False
    for i, block in enumerate(data.get("blocks", [])):
        if block["speaker"] != "Operator":
            found_non_operator = True
        elif found_non_operator and "question" in block["text"].lower():
            qa_index = i
            break

    lines.append("## Prepared Remarks")
    lines.append("")

    prev_speaker = None
    for i, block in enumerate(data.get("blocks", [])):
        if qa_index is not None and i == qa_index:
            lines.append("")
            lines.append("## Q&A")
            lines.append("")

        speaker_label = block["speaker"]
        if block.get("role"):
            speaker_label += f" — {block['role']}"

        if block["speaker"] != prev_speaker:
            lines.append(f"### {speaker_label}")
            lines.append("")
            prev_speaker = block["speaker"]

        lines.append(block["text"])
        lines.append("")

    return "\n".join(lines)


def _filename_from_title(title: str) -> str:
    """Convert 'CMTL Q3 FY2026 earnings call transcript' -> 'Q3-FY2026.md'."""
    m = re.search(r"(Q\d)\s+(FY\d{4})", title, re.IGNORECASE)
    if m:
        return f"{m.group(1).upper()}-{m.group(2).upper()}.md"
    return _safe(title[:60]) + ".md"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    p = argparse.ArgumentParser(description="Fetch earnings call transcripts from Yahoo Finance.")
    p.add_argument("--ticker", required=True, help="Stock ticker (Yahoo symbol).")
    p.add_argument(
        "--list", action="store_true", help="List available transcripts without downloading."
    )
    p.add_argument(
        "--latest", type=int, default=0, help="Download only the N most recent transcripts."
    )
    p.add_argument(
        "--quarter", type=str, default=None, help="Filter to a specific quarter (e.g. Q3)."
    )
    p.add_argument(
        "--year", type=int, default=None, help="Filter to a specific fiscal year (e.g. 2025)."
    )
    p.add_argument(
        "--cache-dir",
        default=None,
        help="Cache root (default: $TRANSCRIPT_CACHE_DIR or ./transcript-cache).",
    )
    args = p.parse_args()

    if args.latest < 0:
        p.error("--latest must be zero or greater.")
    if args.quarter and not re.fullmatch(r"Q[1-4]", args.quarter.upper()):
        p.error("--quarter must be Q1, Q2, Q3, or Q4.")

    ticker = args.ticker.upper()

    try:
        _run_main(ticker, args)
    finally:
        _close_session()


def _run_main(ticker: str, args: argparse.Namespace) -> None:
    # Step 1: Fetch listing
    c.log(f"Fetching transcript listing for {ticker}...")
    transcripts = _fetch_listing(ticker)
    if transcripts is None:
        c.log(f"ERROR: transcript listing retrieval failed for {ticker}.")
        if "." in ticker:
            c.log(f"HINT: Yahoo writes share classes with a hyphen: {ticker.replace('.', '-')}")
        sys.exit(1)
    if not transcripts:
        c.log(f"No earnings call transcripts found for {ticker}.")
        sys.exit(0)

    c.log(f"Found {len(transcripts)} transcript(s) for {ticker}.")

    # Apply filters
    if args.quarter:
        q = args.quarter.upper()
        transcripts = [t for t in transcripts if q in t["title"].upper()]
    if args.year:
        y = str(args.year)
        transcripts = [t for t in transcripts if y in t["title"]]
    if args.latest and args.latest > 0:
        transcripts = transcripts[: args.latest]

    if args.list:
        print(f"# Earnings call transcripts for {ticker}\n")
        for i, t in enumerate(transcripts, 1):
            full_url = f"{_BASE}{t['url']}" if t["url"].startswith("/") else t["url"]
            print(f"{i}. [{t['title']}]({full_url})")
        sys.exit(0)

    if not transcripts:
        c.log("No transcripts match the filter criteria.")
        sys.exit(0)

    # Step 2: Download each transcript
    root = _cache_root(args.cache_dir)
    out_dir = _transcript_dir(root, ticker)
    c.log(f"Saving to: {out_dir}")
    completed = 0
    failed = 0

    for i, t in enumerate(transcripts):
        fname = _filename_from_title(t["title"])
        out_path = out_dir / fname

        if out_path.exists():
            c.log(f"  [{i + 1}/{len(transcripts)}] Already cached: {fname}")
            c.emit(out_path)
            completed += 1
            continue

        c.log(f"  [{i + 1}/{len(transcripts)}] Downloading: {t['title']}")
        data = _fetch_transcript(t["url"])
        if not data or not data.get("blocks"):
            c.log("    ERROR: no transcript content found, skipping.")
            failed += 1
            continue

        md = _render_markdown(ticker, t["url"], data)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_text(md, encoding="utf-8")
        block_count = len(data.get("blocks", []))
        c.log(f"    Saved: {fname} ({block_count} speaker turns)")
        c.emit(out_path)
        completed += 1

        if i < len(transcripts) - 1:
            time.sleep(_DELAY)

    if failed:
        c.log(f"ERROR: {failed} transcript(s) failed; {completed} completed or cached.")
        sys.exit(1)
    c.log(f"Done: {completed} transcript(s) completed or cached.")


if __name__ == "__main__":
    main()
