"""Input parsing: explicit `-` stdin piping, symbol normalization, and rate parsing."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Sequence
from typing import TextIO

from secstack.core.envelope import EXIT_USAGE, CliError

_ACCESSION_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
_ACCESSION_COMPACT_RE = re.compile(r"^\d{18}$")
_CIK_RE = re.compile(r"^\d{1,10}$")


def is_accession(value: str) -> bool:
    """Return True if value looks like an SEC accession number (dashed or 18-digit)."""
    s = value.strip()
    return bool(_ACCESSION_RE.match(s) or _ACCESSION_COMPACT_RE.match(s))


def normalize_accession(value: str) -> str:
    """Normalize an SEC accession number to canonical dashed 10-2-6 format."""
    s = value.strip()
    if _ACCESSION_RE.match(s):
        return s
    if _ACCESSION_COMPACT_RE.match(s):
        return f"{s[:10]}-{s[10:12]}-{s[12:]}"
    raise CliError(
        "invalid_accession", f"Invalid SEC accession number: {value!r}", exit_code=EXIT_USAGE
    )


def is_cik(value: str) -> bool:
    """Return True if value is a numeric CIK (1-10 digits, optionally prefixed with CIK)."""
    s = value.strip().upper()
    if s.startswith("CIK"):
        s = s[3:]
    return bool(_CIK_RE.match(s))


def canonical_cik(value: str | int) -> str:
    """Zero-pad a numeric CIK to its canonical 10-digit string form."""
    s = str(value).strip().upper()
    if s.startswith("CIK"):
        s = s[3:]
    if not _CIK_RE.match(s):
        raise CliError("invalid_cik", f"Invalid CIK: {value!r}", exit_code=EXIT_USAGE)
    return s.zfill(10)


def normalize_yahoo_symbol(symbol: str) -> str:
    """Normalize a US equity ticker for Yahoo Finance (e.g. BRK.B -> BRK-B, strips whitespace)."""
    s = symbol.strip().upper()
    if not s:
        raise CliError("invalid_symbol", "Empty ticker symbol.", exit_code=EXIT_USAGE)
    # Yahoo uses '-' for US share-class separators (BRK-B, BF-B, CWEN-A); reject comma-joined typos.
    if "," in s or " " in s:
        raise CliError(
            "invalid_symbol",
            f"Pass multiple tickers as separate arguments, not {symbol!r}.",
            target=symbol,
            exit_code=EXIT_USAGE,
        )
    return s.replace(".", "-")


def normalize_edgar_symbol(symbol: str) -> str:
    """Normalize a ticker or CIK for SEC EDGAR lookups."""
    s = symbol.strip().upper()
    if not s:
        raise CliError("invalid_symbol", "Empty issuer identifier.", exit_code=EXIT_USAGE)
    if "," in s:
        raise CliError(
            "invalid_symbol",
            f"Pass multiple issuers as separate arguments, not {symbol!r}.",
            target=symbol,
            exit_code=EXIT_USAGE,
        )
    if is_cik(s):
        return canonical_cik(s)
    # edgartools accepts hyphenated share classes (BRK-B); keep clean uppercase
    return s


def parse_rate(raw: str | float | int) -> float:
    """Parse a decimal rate (0.12) or percentage string ('12%') into a decimal fraction."""
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw).strip()
    if not s:
        raise CliError("invalid_rate", "Empty rate value.", exit_code=EXIT_USAGE)
    if s.endswith("%"):
        try:
            return float(s[:-1].strip()) / 100.0
        except ValueError as exc:
            raise CliError(
                "invalid_rate", f"Invalid percentage rate: {raw!r}", exit_code=EXIT_USAGE
            ) from exc
    try:
        return float(s)
    except ValueError as exc:
        raise CliError(
            "invalid_rate", f"Invalid decimal rate: {raw!r}", exit_code=EXIT_USAGE
        ) from exc


def read_stdin_items(
    *,
    keys: Sequence[str] = ("ticker", "symbol", "cik", "accession"),
    stream: TextIO | None = None,
) -> list[str]:
    """Read bare identifiers or JSONL records from stdin, extracting the first matching key."""
    src = stream if stream is not None else sys.stdin
    items: list[str] = []
    for raw_line in src:
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                raise CliError(
                    "invalid_stdin_json",
                    f"Malformed JSONL on stdin: {exc}",
                    exit_code=EXIT_USAGE,
                ) from exc
            if not isinstance(obj, dict):
                raise CliError(
                    "invalid_stdin_json",
                    "Expected JSON object per line on stdin.",
                    exit_code=EXIT_USAGE,
                )
            extracted = None
            for k in keys:
                val = obj.get(k)
                if val is not None and str(val).strip():
                    extracted = str(val).strip()
                    break
            if extracted is None:
                raise CliError(
                    "missing_stdin_field",
                    f"JSONL stdin object missing any of {list(keys)}.",
                    exit_code=EXIT_USAGE,
                )
            items.append(extracted)
        elif line.startswith("["):
            try:
                arr = json.loads(line)
            except json.JSONDecodeError as exc:
                raise CliError(
                    "invalid_stdin_json", f"Malformed JSON on stdin: {exc}", exit_code=EXIT_USAGE
                ) from exc
            if isinstance(arr, list):
                for entry in arr:
                    if isinstance(entry, str) and entry.strip():
                        items.append(entry.strip())
                    elif isinstance(entry, dict):
                        for k in keys:
                            val = entry.get(k)
                            if val is not None and str(val).strip():
                                items.append(str(val).strip())
                                break
        else:
            # Allow whitespace-separated tokens on bare lines
            for tok in line.split():
                if tok.strip():
                    items.append(tok.strip())
    return items


def resolve_targets(
    raw_targets: Sequence[str],
    *,
    keys: Sequence[str] = ("ticker", "symbol", "cik", "accession"),
    dedupe: bool = True,
    stream: TextIO | None = None,
) -> list[str]:
    """Expand positional targets, reading stdin ONLY when '-' is explicitly passed."""
    resolved: list[str] = []
    stdin_read = False
    for item in raw_targets:
        if item == "-":
            if not stdin_read:
                resolved.extend(read_stdin_items(keys=keys, stream=stream))
                stdin_read = True
        else:
            s = item.strip()
            if s:
                resolved.append(s)
    if not dedupe:
        return resolved
    seen: set[str] = set()
    unique: list[str] = []
    for item in resolved:
        k = item.upper()
        if k not in seen:
            seen.add(k)
            unique.append(item)
    return unique
