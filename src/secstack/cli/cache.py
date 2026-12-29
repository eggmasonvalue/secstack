"""`secstack cache`: locate, list, and prune the on-disk cache."""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from secstack.core import (
    EXIT_USAGE,
    CliError,
    RunTracker,
    add_output_args,
    cache_root,
    canonical_cik,
    is_cik,
    output_options_from_args,
    suppress_library_noise,
)

_DEFAULT_PRUNE_DAYS = 30
_IN_USE_SECONDS = 60.0  # Matches the stale-lock threshold in core.cache.file_lock
_PROJECT_MARKERS = (".git", "pyproject.toml", "package.json")


@dataclass(frozen=True, slots=True)
class _CachedFile:
    path: Path
    relative: Path
    size: int
    mtime: float

    def record(self, kind: str) -> dict[str, Any]:
        modified = datetime.fromtimestamp(self.mtime, UTC).replace(microsecond=0)
        return {
            "kind": kind,
            "relative_path": self.relative.as_posix(),
            "path": str(self.path),
            "bytes": self.size,
            "modified": modified.isoformat().replace("+00:00", "Z"),
        }


def _root(args: argparse.Namespace) -> Path:
    root = cache_root(args.cache_dir)
    if root.exists() and not root.is_dir():
        raise CliError(
            "invalid_cache_dir", f"Cache path is not a directory: {root}", exit_code=EXIT_USAGE
        )
    return root


def _scan(root: Path) -> Iterator[_CachedFile]:
    for folder, subdirs, names in os.walk(root):
        subdirs.sort()
        for name in sorted(names):
            path = Path(folder) / name
            try:
                info = path.lstat()
            except OSError:
                continue  # Removed by another process mid-scan
            yield _CachedFile(path, path.relative_to(root), info.st_size, info.st_mtime)


def _ticker_cik(symbol: str) -> str | None:
    """Resolve a ticker through edgartools' bundled table, without network access."""
    with suppress_library_noise():
        from edgar.reference.tickers import load_company_tickers_from_package

        table = load_company_tickers_from_package()
    if table is None:
        return None
    matches = table.loc[table["ticker"].str.upper() == symbol.replace(".", "-"), "cik"]
    return None if matches.empty else canonical_cik(int(matches.iloc[0]))


def _matches(entry: _CachedFile, symbol: str, cik: str | None) -> bool:
    """Match the issuer's CIK directory, or the symbol as a whole token of a path component."""
    if cik is not None and cik in entry.relative.parts:
        return True
    pattern = "[-._]".join(re.escape(part) for part in symbol.split("-"))
    token = re.compile(rf"(?<![A-Z0-9]){pattern}(?![A-Z0-9])")
    return any(token.search(part.upper()) for part in entry.relative.parts)


def _handle_path(args: argparse.Namespace) -> int:
    root = _root(args)
    files = list(_scan(root))
    tracker = RunTracker()
    tracker.add(
        {
            "kind": "cache_info",
            "path": str(root),
            "exists": root.is_dir(),
            "files": len(files),
            "total_bytes": sum(f.size for f in files),
        }
    )
    return tracker.finish(output_options_from_args(args))


def _handle_list(args: argparse.Namespace) -> int:
    tracker = RunTracker()
    files = list(_scan(_root(args)))
    if args.ticker is not None:
        symbol = args.ticker.strip().upper().replace(".", "-")
        if not symbol:
            raise CliError("invalid_symbol", "Empty ticker symbol.", exit_code=EXIT_USAGE)
        if is_cik(symbol):
            symbol = cik = canonical_cik(symbol)
        else:
            cik = _ticker_cik(symbol)
            if cik is None:
                tracker.warn(
                    "ticker_unresolved",
                    "No CIK found for ticker; matched file names only. Pass a CIK to be exact.",
                    target=args.ticker,
                )
        files = [f for f in files if _matches(f, symbol, cik)]
    tracker.extend(f.record("cache_file") for f in files)
    return tracker.finish(output_options_from_args(args))


def _check_prunable(root: Path) -> None:
    """Refuse directories that are plainly not a dedicated cache."""
    protected = {Path.cwd().resolve(), Path.home().resolve()}
    contains_protected = any(root == p or root in p.parents for p in protected)
    if contains_protected or any((root / marker).exists() for marker in _PROJECT_MARKERS):
        raise CliError(
            "unsafe_cache_dir",
            f"Refusing to prune {root}: it is not a dedicated cache directory.",
            exit_code=EXIT_USAGE,
        )


def _remove_empty_dirs(root: Path) -> None:
    for folder, _, _ in os.walk(root, topdown=False):
        if Path(folder) != root:
            with contextlib.suppress(OSError):  # Not empty
                os.rmdir(folder)


def _handle_prune(args: argparse.Namespace) -> int:
    if args.older_than_days < 0:
        raise CliError("invalid_argument", "--older-than-days must be >= 0.", exit_code=EXIT_USAGE)
    root = _root(args)
    _check_prunable(root)
    tracker = RunTracker()
    now = time.time()
    for entry in list(_scan(root)):
        age = now - entry.mtime
        if age < args.older_than_days * 86400:
            continue
        if entry.path.suffix in (".lock", ".tmp") and age < _IN_USE_SECONDS:
            continue  # Likely held by a running command
        if not args.dry_run:
            try:
                entry.path.unlink(missing_ok=True)
            except OSError as exc:
                tracker.error("remove_failed", str(exc), target=str(entry.path), retryable=True)
                continue
        status = "matched" if args.dry_run else "removed"
        tracker.add({**entry.record("cache_prune"), "status": status})
    if not args.dry_run:
        _remove_empty_dirs(root)
    return tracker.finish(output_options_from_args(args))


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the `cache` command group."""
    text = "Locate, list, and prune cached files."
    group = subparsers.add_parser("cache", help=text, description=text)
    commands = group.add_subparsers(dest="cache_command", required=True, metavar="COMMAND")

    def leaf(name: str, summary: str, handler: Any) -> argparse.ArgumentParser:
        parser = commands.add_parser(name, help=summary, description=summary)
        parser.add_argument(
            "--cache-dir",
            default=None,
            metavar="PATH",
            help="Cache directory (default: $SECSTACK_CACHE_DIR or ./sec-cache).",
        )
        add_output_args(parser)
        parser.set_defaults(func=handler)
        return parser

    leaf("path", "Show the cache location and size.", _handle_path)
    listing = leaf("list", "List cached files.", _handle_list)
    listing.add_argument("--ticker", default=None, metavar="SYM", help="Only this ticker or CIK.")
    prune = leaf("prune", "Remove stale cached files.", _handle_prune)
    prune.add_argument(
        "--older-than-days",
        type=int,
        default=_DEFAULT_PRUNE_DAYS,
        metavar="INT",
        help="Minimum age to remove (default: %(default)s; 0 removes everything).",
    )
    prune.add_argument("--dry-run", action="store_true", help="Report matches without removing.")
