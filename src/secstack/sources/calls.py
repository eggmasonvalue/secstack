"""Earnings-call transcripts: Yahoo Finance (Quartr) scraping plus an offline turn cache.

Yahoo renders transcripts with JavaScript and blocks plain HTTP clients, so retrieval drives the
`agent-browser` CLI. Each Yahoo speaker block is stored as one turn record; long monologues
therefore span several consecutive records.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from secstack.core import EXIT_USAGE, CliError, artifact_record, write_text_atomic
from secstack.core.cache import safe_component
from secstack.core.http import BROWSER_UA

BASE_URL = "https://finance.yahoo.com"
_ATTEMPTS = 3
_RETRY_DELAY = 2.0
_RENDER_TIMEOUT = 15.0
_POLL_INTERVAL = 1.5
_COMMAND_TIMEOUT = 60
_TITLE_PERIOD_RE = re.compile(r"\b(Q[1-4])\s+FY\s*(\d{4})\b", re.IGNORECASE)
_URL_PERIOD_RE = re.compile(r"-(Q[1-4])-(\d{4})-earnings_call", re.IGNORECASE)
_TURNS_FILE_RE = re.compile(r"^(Q[1-4])-FY(\d{4})\.turns\.jsonl$")
_DATE_RE = re.compile(r"[A-Z][a-z]{2} \d{1,2}, \d{4}")

_LISTING_JS = r"""
JSON.stringify({
  href: location.href,
  links: Array.from(document.querySelectorAll('a[href*="earnings_call"]')).map(a => ({
    url: a.getAttribute("href"),
    title: (a.textContent || "").trim() || a.getAttribute("aria-label") || ""
  })),
  text: ((document.querySelector("main") || document.body).innerText || "").slice(0, 5000)
})
"""

_TRANSCRIPT_JS = r"""
JSON.stringify((() => {
  const main = document.querySelector("main");
  const text = el => el ? el.textContent.trim() : "";
  const date = ((main || document.body).textContent || "").match(
    /[A-Z][a-z]{2}\s+\d{1,2},\s+\d{4},?\s+\d{1,2}:\d{2}\s+[AP]M/);
  return {
    title: text(main && main.querySelector("h1")),
    date: date ? date[0] : "",
    summary: text(document.querySelector(".summary p")),
    blocks: Array.from(document.querySelectorAll(".items > .item")).map(item => ({
      speaker: text(item.querySelector(".speakerInfo > span")),
      role: text(item.querySelector(".speakerDesc")),
      text: text(item.querySelector(":scope > p"))
    })).filter(block => block.text)
  };
})())
"""


@dataclass(frozen=True, slots=True)
class CallRef:
    """One earnings call, identified by ticker and fiscal period."""

    ticker: str
    fiscal_year: int
    quarter: str
    title: str | None = None
    url: str | None = None

    @property
    def period(self) -> str:
        """Period label, which is also the cache file stem."""
        return f"{self.quarter}-FY{self.fiscal_year}"

    @property
    def sort_key(self) -> tuple[int, str]:
        """Chronological ordering key."""
        return self.fiscal_year, self.quarter


def call_paths(root: Path, ref: CallRef) -> tuple[Path, Path]:
    """Return the (markdown, turns) cache paths for a call."""
    folder = root / "calls" / safe_component(ref.ticker)
    return folder / f"{ref.period}.md", folder / f"{ref.period}.turns.jsonl"


def is_cached(root: Path, ref: CallRef) -> bool:
    """Return True when both artifacts for a call exist."""
    return all(path.is_file() and path.stat().st_size > 0 for path in call_paths(root, ref))


def cached_tickers(root: Path) -> list[str]:
    """List tickers that have a cached-transcript directory."""
    folder = root / "calls"
    return sorted(p.name for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []


def cached_calls(root: Path, ticker: str) -> list[CallRef]:
    """List cached calls for a ticker, newest first."""
    folder = root / "calls" / safe_component(ticker)
    refs = []
    if folder.is_dir():
        for path in folder.iterdir():
            match = _TURNS_FILE_RE.match(path.name)
            if match:
                refs.append(CallRef(ticker, int(match.group(2)), match.group(1)))
    return sorted(refs, key=lambda ref: ref.sort_key, reverse=True)


def read_turns(path: Path) -> list[dict[str, Any]]:
    """Read a cached turns file, raising CliError when it is unreadable."""
    try:
        with path.open(encoding="utf-8") as fh:
            turns = [json.loads(line) for line in fh if line.strip()]
    except (OSError, ValueError) as exc:
        raise CliError("corrupt_cache", f"Cannot read {path}: {exc}", target=str(path)) from exc
    if not turns or not all(isinstance(turn, dict) for turn in turns):
        raise CliError("corrupt_cache", f"No turn records in {path}.", target=str(path))
    return turns


class BrowserSession:
    """Lazily started, isolated `agent-browser` session closed on context exit."""

    def __init__(self) -> None:
        inherited = os.environ.get("AGENT_BROWSER_SESSION")
        self._owned = not inherited
        self._started = False
        self._env = os.environ.copy()
        self._env["AGENT_BROWSER_SESSION"] = inherited or f"secstack-calls-{os.getpid()}"
        self._env.setdefault("AGENT_BROWSER_USER_AGENT", BROWSER_UA)

    def __enter__(self) -> BrowserSession:
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._owned and self._started:
            self._run("close")

    def _run(self, *args: str) -> str | None:
        """Run one command, returning stdout or None on failure."""
        names = ["agent-browser"]
        if sys.platform == "win32":
            names.insert(0, "agent-browser.cmd")
        executable = next((found for name in names if (found := shutil.which(name))), None)
        if executable is None:
            raise CliError(
                "missing_agent_browser",
                "agent-browser is not on PATH; install it and run `agent-browser install`.",
                exit_code=EXIT_USAGE,
            )
        self._started = True
        # The browser daemon can inherit and hold pipes open, so capture through a file.
        with tempfile.TemporaryFile() as out:
            try:
                result = subprocess.run(
                    [executable, *args],
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.DEVNULL,
                    timeout=_COMMAND_TIMEOUT,
                    env=self._env,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                return None
            if result.returncode != 0:
                return None
            out.seek(0)
            return out.read().decode("utf-8", errors="replace").strip()

    def _evaluate(self, script: str) -> dict[str, Any] | None:
        encoded = base64.b64encode(script.encode()).decode("ascii")
        raw = self._run("eval", "-b", encoded)
        try:
            value = json.loads(raw) if raw else None
            if isinstance(value, str):
                value = json.loads(value)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def load(
        self, url: str, script: str, ready: Callable[[dict[str, Any], dict[str, Any]], bool]
    ) -> dict[str, Any] | None:
        """Open url and poll script until ready(previous, current); return the last payload."""
        payload: dict[str, Any] | None = None
        for attempt in range(_ATTEMPTS):
            if attempt:
                time.sleep(_RETRY_DELAY * attempt)
            if self._run("open", url) is None:
                continue
            previous: dict[str, Any] = {}
            deadline = time.monotonic() + _RENDER_TIMEOUT
            while time.monotonic() < deadline:
                time.sleep(_POLL_INTERVAL)
                current = self._evaluate(script)
                if current is None:
                    continue
                payload = current
                if ready(previous, current):
                    return current
                previous = current
            if payload and re.search(r"no news stories available", payload.get("text", ""), re.I):
                break
        return payload


def _parse_period(title: str, url: str) -> tuple[str, int] | None:
    match = _TITLE_PERIOD_RE.search(title) or _URL_PERIOD_RE.search(url)
    return (match.group(1).upper(), int(match.group(2))) if match else None


def fetch_listing(browser: BrowserSession, ticker: str) -> list[CallRef]:
    """List the calls Yahoo offers for a ticker, newest first."""

    def ready(previous: dict[str, Any], current: dict[str, Any]) -> bool:
        links = current.get("links")
        return "err=404" in current.get("href", "") or bool(
            links and links == previous.get("links")
        )

    payload = browser.load(f"{BASE_URL}/quote/{ticker}/earnings-calls/", _LISTING_JS, ready)
    if payload is None:
        raise CliError(
            "listing_failed",
            f"Could not load Yahoo calls for {ticker}.",
            target=ticker,
            retryable=True,
        )
    if "err=404" in payload.get("href", ""):
        raise CliError("not_found", f"Yahoo has no page for {ticker}.", target=ticker)

    refs: dict[str, CallRef] = {}
    prefix = f"/quote/{ticker}/earnings/".upper()
    for link in payload.get("links") or []:
        url = link.get("url") or ""
        parsed = _parse_period(link.get("title") or "", url)
        if parsed is None or prefix not in url.upper():
            continue
        full_url = f"{BASE_URL}{url}" if url.startswith("/") else url
        ref = CallRef(ticker, parsed[1], parsed[0], link.get("title") or None, full_url)
        refs.setdefault(ref.period, ref)
    if not refs:
        if re.search(r"no news stories available", payload.get("text", ""), re.I):
            raise CliError("no_transcripts", f"Yahoo lists no calls for {ticker}.", target=ticker)
        raise CliError(
            "listing_failed",
            f"Yahoo's page for {ticker} loaded without a transcript list.",
            target=ticker,
            retryable=True,
        )
    return sorted(refs.values(), key=lambda ref: ref.sort_key, reverse=True)


def _qa_start(blocks: list[dict[str, str]]) -> int | None:
    """Find the first Q&A block: an analyst, or an operator introducing questions."""
    management_spoke = False
    for index, block in enumerate(blocks):
        operator = block["speaker"].lower() == "operator"
        analyst = "analyst" in block["role"].lower()
        if management_spoke and (analyst or (operator and "question" in block["text"].lower())):
            return index
        if not operator and not analyst:
            management_spoke = True
    return None


def _build_turns(ref: CallRef, data: dict[str, Any]) -> list[dict[str, Any]]:
    blocks = data["blocks"]
    boundary = _qa_start(blocks)
    match = _DATE_RE.search(re.sub(r"\s+", " ", data.get("date") or ""))
    call_date = None
    if match:
        call_date = datetime.strptime(match.group(), "%b %d, %Y").date().isoformat()
    turns = []
    for index, block in enumerate(blocks):
        section = "unknown"
        if boundary is not None:
            section = "prepared" if index < boundary else "qa"
        turns.append(
            {
                "kind": "call_turn",
                "ticker": ref.ticker,
                "fiscal_year": ref.fiscal_year,
                "quarter": ref.quarter,
                "period": ref.period,
                "date": call_date,
                "ordinal": index + 1,
                "section": section,
                "speaker": block["speaker"] or None,
                "role": block["role"] or None,
                "text": block["text"],
                "source_url": ref.url,
            }
        )
    return turns


def _render_markdown(ref: CallRef, data: dict[str, Any], turns: list[dict[str, Any]]) -> str:
    title = re.sub(r"\s+", " ", data.get("title") or ref.title or f"{ref.ticker} {ref.period}")
    parts = [
        f"# {title}",
        f"- **Ticker:** {ref.ticker}\n- **Period:** {ref.period}\n"
        f"- **Date:** {turns[0]['date'] or 'unknown'}\n- **Source:** {ref.url}",
    ]
    if data.get("summary"):
        parts += ["## Summary", data["summary"]]
    headings = {"prepared": "## Prepared Remarks", "qa": "## Q&A", "unknown": "## Transcript"}
    section = speaker = None
    for turn in turns:
        if turn["section"] != section:
            section, speaker = turn["section"], None
            parts.append(headings[section])
        label = turn["speaker"] or "Unknown speaker"
        if turn["role"]:
            label += f" — {turn['role']}"
        if label != speaker:
            speaker = label
            parts.append(f"### {label}")
        parts.append(turn["text"])
    return "\n\n".join(parts) + "\n"


def download_call(browser: BrowserSession, root: Path, ref: CallRef) -> None:
    """Download one transcript and write its turns and Markdown artifacts."""

    def ready(previous: dict[str, Any], current: dict[str, Any]) -> bool:
        blocks = current.get("blocks")
        return bool(blocks) and len(blocks) == len(previous.get("blocks") or [])

    target = f"{ref.ticker} {ref.period}"
    data = browser.load(ref.url or "", _TRANSCRIPT_JS, ready)
    if not data or not data.get("blocks"):
        raise CliError(
            "transcript_failed", "No transcript content rendered.", target=target, retryable=True
        )
    shown = _TITLE_PERIOD_RE.search(data.get("title") or "")
    if shown and (shown.group(1).upper(), int(shown.group(2))) != (ref.quarter, ref.fiscal_year):
        raise CliError(
            "period_mismatch", f"Page shows {shown.group()} instead of {ref.period}.", target=target
        )
    turns = _build_turns(ref, data)
    markdown_path, turns_path = call_paths(root, ref)
    lines = (json.dumps(turn, ensure_ascii=False) for turn in turns)
    write_text_atomic(turns_path, "\n".join(lines) + "\n")
    write_text_atomic(markdown_path, _render_markdown(ref, data, turns))


def call_artifact(root: Path, ref: CallRef, *, cached: bool) -> dict[str, Any]:
    """Build the stdout pointer record for a cached call."""
    markdown_path, turns_path = call_paths(root, ref)
    turns = read_turns(turns_path)
    return artifact_record(
        artifact_type="call_transcript",
        path=markdown_path,
        media_type="text/markdown",
        cached=cached,
        ticker=ref.ticker,
        source={"provider": "yahoo_quartr", "url": turns[0].get("source_url")},
        extra={
            "period": ref.period,
            "fiscal_year": ref.fiscal_year,
            "quarter": ref.quarter,
            "date": turns[0].get("date"),
            "markdown_path": str(markdown_path),
            "turns_path": str(turns_path),
            "turn_count": len(turns),
            "speakers": list(dict.fromkeys(t["speaker"] for t in turns if t.get("speaker"))),
        },
    )


def call_record(root: Path, ref: CallRef) -> dict[str, Any]:
    """Build a listing record, filling cache details when the call is on disk."""
    markdown_path, turns_path = call_paths(root, ref)
    cached = is_cached(root, ref)
    first = read_turns(turns_path)[0] if cached else {}
    return {
        "kind": "call",
        "ticker": ref.ticker,
        "period": ref.period,
        "fiscal_year": ref.fiscal_year,
        "quarter": ref.quarter,
        "date": first.get("date"),
        "url": ref.url or first.get("source_url"),
        "cached": cached,
        "markdown_path": str(markdown_path) if cached else None,
        "turns_path": str(turns_path) if cached else None,
    }


def search_call(
    root: Path,
    ref: CallRef,
    pattern: re.Pattern[str],
    *,
    speaker: str | None = None,
    section: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield matching turns from one cached call without network access."""
    path = call_paths(root, ref)[1]
    for turn in read_turns(path):
        if section and turn.get("section") != section:
            continue
        if speaker and speaker.casefold() not in (turn.get("speaker") or "").casefold():
            continue
        if not pattern.search(turn.get("text") or ""):
            continue
        yield {
            "kind": "call_match",
            "ticker": ref.ticker,
            "period": ref.period,
            "fiscal_year": ref.fiscal_year,
            "quarter": ref.quarter,
            "ordinal": turn.get("ordinal"),
            "section": turn.get("section"),
            "speaker": turn.get("speaker"),
            "role": turn.get("role"),
            "text": turn.get("text"),
            "path": str(path),
        }
