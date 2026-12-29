"""Output formatting, field projection, structured stderr diagnostics, and exit codes."""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_PARTIAL = 3


class CliError(Exception):
    """Structured CLI error mapped to JSONL stderr output and a defined exit code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        target: str | None = None,
        retryable: bool = False,
        candidates: Sequence[Any] | None = None,
        exit_code: int = EXIT_ERROR,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.target = target
        self.retryable = retryable
        self.candidates = list(candidates) if candidates is not None else None
        self.exit_code = exit_code

    def to_dict(self) -> dict[str, Any]:
        """Serialize this error as a JSONL-ready diagnostic dict."""
        payload: dict[str, Any] = {
            "level": "error",
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.target is not None:
            payload["target"] = self.target
        if self.candidates is not None:
            payload["candidates"] = self.candidates
        return payload


@dataclass(slots=True)
class OutputOptions:
    """Formatting and projection options shared across CLI commands."""

    fmt: str = "jsonl"
    fields: list[str] | None = None
    limit: int | None = None
    out: str | None = None
    verbose: bool = False


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with Z suffix."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def clean_value(value: Any) -> Any:
    """Recursively convert pandas/numpy/date/Path/NaN values into clean JSON-safe primitives."""
    if value is None:
        return None
    if type(value).__name__ in ("NAType", "NaTType"):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if isinstance(value, (datetime,)):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): clean_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_value(v) for v in value]
    # Handle numpy/pandas scalars without hard-importing them on every call
    item_fn = getattr(value, "item", None)
    if callable(item_fn):
        try:
            return clean_value(item_fn())
        except Exception:
            pass
    # Handle pandas NA / NaT
    type_name = type(value).__name__
    if type_name in ("NAType", "NaTType"):
        return None
    if isinstance(value, str):
        return value
    return str(value)


def _get_dotted(record: dict[str, Any], path: str) -> Any:
    cur: Any = record
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _set_dotted(target: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = target
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def project_fields(record: dict[str, Any], fields: Sequence[str] | None) -> dict[str, Any]:
    """Return a copy of record containing only the requested (possibly dotted) fields."""
    if not fields:
        return record
    out: dict[str, Any] = {}
    for f in fields:
        key = f.strip()
        if not key:
            continue
        _set_dotted(out, key, _get_dotted(record, key))
    return out


def _flatten_for_tabular(record: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for k, v in record.items():
        col = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            flat.update(_flatten_for_tabular(v, col))
        elif isinstance(v, list):
            flat[col] = json.dumps(v, ensure_ascii=False)
        else:
            flat[col] = v
    return flat


def format_records(records: Sequence[dict[str, Any]], opts: OutputOptions) -> str:
    """Serialize homogeneous data records in jsonl, json, csv, or table format."""
    rows = [clean_value(project_fields(r, opts.fields)) for r in records]
    if opts.limit is not None and opts.limit >= 0:
        rows = rows[: opts.limit]

    fmt = opts.fmt.lower()
    if fmt == "jsonl":
        if not rows:
            return ""
        return "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
    if fmt == "json":
        return json.dumps(rows, ensure_ascii=False, indent=2) + "\n"
    if fmt == "csv":
        if not rows:
            return ""
        flat_rows = [_flatten_for_tabular(r) for r in rows]
        columns: list[str] = []
        seen: set[str] = set()
        for r in flat_rows:
            for k in r:
                if k not in seen:
                    seen.add(k)
                    columns.append(k)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        for r in flat_rows:
            writer.writerow({k: ("" if v is None else v) for k, v in r.items()})
        return buf.getvalue()
    if fmt == "table":
        if not rows:
            return ""
        flat_rows = [_flatten_for_tabular(r) for r in rows]
        columns = []
        seen = set()
        for r in flat_rows:
            for k in r:
                if k not in seen:
                    seen.add(k)
                    columns.append(k)
        str_rows = [["" if r.get(c) is None else str(r.get(c)) for c in columns] for r in flat_rows]
        widths = [
            min(60, max(len(c), *(len(row[i]) for row in str_rows))) for i, c in enumerate(columns)
        ]

        def _fmt_row(vals: Sequence[str]) -> str:
            cells = [
                (v[: w - 1] + "…" if len(v) > w else v).ljust(w)
                for v, w in zip(vals, widths, strict=True)
            ]
            return "  ".join(cells).rstrip()

        lines = [_fmt_row(columns), "  ".join("-" * w for w in widths)]
        lines.extend(_fmt_row(r) for r in str_rows)
        return "\n".join(lines) + "\n"
    raise CliError("invalid_format", f"Unsupported output format: {opts.fmt}", exit_code=EXIT_USAGE)


def emit_records(records: Iterable[dict[str, Any]], opts: OutputOptions) -> int:
    """Write formatted records to stdout (or opts.out) and return emitted count."""
    seq = list(records)
    text = format_records(seq, opts)
    emitted = min(len(seq), opts.limit) if opts.limit is not None else len(seq)
    if opts.out:
        from secstack.core.cache import write_text_atomic

        write_text_atomic(Path(opts.out), text)
    elif text:
        sys.stdout.write(text)
        sys.stdout.flush()
    return emitted


def emit_diagnostic(
    level: str,
    code: str,
    message: str,
    *,
    target: str | None = None,
    retryable: bool | None = None,
    candidates: Sequence[Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Write a single structured JSONL diagnostic line to stderr."""
    payload: dict[str, Any] = {"level": level, "code": code, "message": message}
    if target is not None:
        payload["target"] = target
    if retryable is not None:
        payload["retryable"] = retryable
    if candidates is not None:
        payload["candidates"] = list(candidates)
    if extra:
        payload.update(clean_value(extra))
    sys.stderr.write(json.dumps(clean_value(payload), ensure_ascii=False) + "\n")
    sys.stderr.flush()


@dataclass(slots=True)
class RunTracker:
    """Tracks records, per-target errors, and coverage warnings for clean exit-code selection."""

    records: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)

    def add(self, record: dict[str, Any]) -> None:
        """Append a single output record."""
        self.records.append(record)

    def extend(self, records: Iterable[dict[str, Any]]) -> None:
        """Append multiple output records."""
        self.records.extend(records)

    def error(
        self,
        code: str,
        message: str,
        *,
        target: str | None = None,
        retryable: bool = False,
        candidates: Sequence[Any] | None = None,
    ) -> None:
        """Record and emit a structured error diagnostic on stderr."""
        err = CliError(
            code,
            message,
            target=target,
            retryable=retryable,
            candidates=candidates,
        ).to_dict()
        self.errors.append(err)
        sys.stderr.write(json.dumps(clean_value(err), ensure_ascii=False) + "\n")
        sys.stderr.flush()

    def warn(
        self,
        code: str,
        message: str,
        *,
        target: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Record and emit a structured warning diagnostic on stderr."""
        self.warnings.append({"code": code, "message": message, "target": target})
        emit_diagnostic("warning", code, message, target=target, extra=extra)

    def finish(self, opts: OutputOptions, *, allow_empty_ok: bool = True) -> int:
        """Emit records and compute exit code (0=ok, 1=failed, 3=partial)."""
        emit_records(self.records, opts)
        if not self.errors and not self.warnings:
            return EXIT_OK
        if self.records:
            return EXIT_PARTIAL
        if self.errors:
            return EXIT_ERROR
        return EXIT_OK if allow_empty_ok and not self.warnings else EXIT_PARTIAL


def add_output_args(parser: argparse.ArgumentParser) -> None:
    """Attach standard composable output flags to a subcommand parser."""
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=["jsonl", "json", "csv", "table"],
        default="jsonl",
        help="Output format (default: jsonl).",
    )
    parser.add_argument(
        "--fields",
        default=None,
        help="Comma-separated fields to project (supports dot paths like source.accession).",
    )
    parser.add_argument(
        "--output-limit",
        dest="output_limit",
        type=int,
        default=None,
        help="Cap total emitted records on stdout.",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Write formatted output to a file instead of stdout.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Emit progress diagnostics on stderr.",
    )


def output_options_from_args(args: argparse.Namespace) -> OutputOptions:
    """Build OutputOptions from parsed argparse arguments."""
    raw_fields = getattr(args, "fields", None)
    fields = [f.strip() for f in raw_fields.split(",") if f.strip()] if raw_fields else None
    return OutputOptions(
        fmt=getattr(args, "output_format", "jsonl") or "jsonl",
        fields=fields,
        limit=getattr(args, "output_limit", None),
        out=getattr(args, "out", None),
        verbose=bool(getattr(args, "verbose", False)),
    )
