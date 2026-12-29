"""`secstack doctor`: check the environment and, optionally, live data sources."""

from __future__ import annotations

import argparse
import math
import platform
import shutil
import sys
import tempfile
from collections.abc import Callable
from importlib import metadata
from pathlib import Path

from secstack.core import (
    EXIT_ERROR,
    EXIT_OK,
    CliError,
    add_output_args,
    bootstrap_runtime,
    cache_root,
    configure_edgar_identity,
    emit_diagnostic,
    emit_records,
    output_options_from_args,
    resolve_edgar_identity,
    sec_rate_limit,
    suppress_library_noise,
)
from secstack.core.http import fetch_text

_MIN_PYTHON = (3, 11)
_PACKAGES = ("edgartools", "yfinance", "pandas", "numpy", "truststore")
_AAPL_CUSIP_PATH = "/cusip/037833100"

_Result = tuple[str, str]  # (status, detail)


def _check_python() -> _Result:
    if sys.version_info < _MIN_PYTHON:
        required = ".".join(map(str, _MIN_PYTHON))
        return "fail", f"Python {platform.python_version()}; {required}+ is required"
    return "ok", f"Python {platform.python_version()}"


def _check_package(name: str) -> _Result:
    try:
        return "ok", f"{name} {metadata.version(name)}"
    except metadata.PackageNotFoundError:
        return "fail", f"{name} is not installed; run `uv sync`"


def _check_identity() -> _Result:
    if resolve_edgar_identity():
        return "ok", "EDGAR_IDENTITY is set"
    return "fail", "EDGAR_IDENTITY is not set; SEC commands need it ('Name email@example.com')"


def _check_agent_browser() -> _Result:
    path = shutil.which("agent-browser")
    if path:
        return "ok", path
    return "warn", "agent-browser is not on PATH; browser-based fetching is unavailable"


def _check_cache_dir(root: Path) -> _Result:
    """Probe the cache directory, or the ancestor it would be created in."""
    probe = next(p for p in (root, *root.parents) if p.exists())
    if not probe.is_dir():
        return "fail", f"{probe} is not a directory"
    try:
        with tempfile.TemporaryFile(dir=probe):
            pass
    except OSError as exc:
        return "fail", f"{root} is not writable: {exc}"
    return "ok", str(root) if probe == root else f"{root} (will be created on first use)"


def _check_sec_live() -> _Result:
    configure_edgar_identity()
    sec_rate_limit()
    with suppress_library_noise():
        from edgar import Company

        financials = Company("AAPL").get_financials()
        if financials is None:
            return "fail", "SEC EDGAR returned no financials for AAPL"
        accessor = getattr(financials, "cash_flow_statement", None)
        if not callable(accessor):
            return "fail", "edgartools Financials has no cash_flow_statement(); check its version"
        statement = accessor()
    if statement is None:
        return "fail", "cash_flow_statement() returned nothing for AAPL"
    return "ok", "Fetched AAPL financials; cash_flow_statement() works"


def _check_yahoo_live() -> _Result:
    with suppress_library_noise():
        import yfinance

        price = yfinance.Ticker("AAPL").fast_info["lastPrice"]
    if price is None or not math.isfinite(price) or price <= 0:
        return "fail", f"Yahoo Finance returned no usable AAPL price: {price!r}"
    return "ok", f"AAPL last price {float(price)}"


def _check_13f_live() -> _Result:
    url = "https://13f.info/search/autocomplete?q=AAPL"
    text, content_type, _ = fetch_text(url)
    if "html" not in content_type.lower():
        return "fail", f"Expected HTML from {url}, got {content_type!r}"
    if _AAPL_CUSIP_PATH not in text:
        return "fail", f"{url} did not include {_AAPL_CUSIP_PATH}"
    return "ok", f"Autocomplete includes {_AAPL_CUSIP_PATH}"


def _run(check: Callable[[], _Result]) -> _Result:
    try:
        return check()
    except CliError as exc:
        return "fail", f"{exc.code}: {exc.message}"
    except Exception as exc:
        return "fail", f"{type(exc).__name__}: {exc}"


def _handle(args: argparse.Namespace) -> int:
    root = cache_root(args.cache_dir)
    checks: list[tuple[str, Callable[[], _Result]]] = [
        ("python_version", _check_python),
        *((f"package_{name}", lambda name=name: _check_package(name)) for name in _PACKAGES),
        ("edgar_identity", _check_identity),
        ("agent_browser", _check_agent_browser),
        ("cache_dir_writable", lambda: _check_cache_dir(root)),
    ]
    if args.live:
        bootstrap_runtime()
        checks += [
            ("live_sec_edgar", _check_sec_live),
            ("live_yahoo_finance", _check_yahoo_live),
            ("live_13f_info", _check_13f_live),
        ]
    opts = output_options_from_args(args)
    records = []
    for name, check in checks:
        if opts.verbose:
            emit_diagnostic("info", "check_started", f"Running {name}", target=name)
        status, detail = _run(check)
        records.append({"kind": "health_check", "check": name, "status": status, "detail": detail})
    emit_records(records, opts)
    failed = [r for r in records if r["status"] == "fail"]
    for record in failed:
        emit_diagnostic("error", "check_failed", record["detail"], target=record["check"])
    # RunTracker.finish would report records plus errors as partial; a failed check is a failure.
    return EXIT_ERROR if failed else EXIT_OK


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the `doctor` command."""
    text = "Check the environment and, with --live, upstream data sources."
    parser = subparsers.add_parser("doctor", help=text, description=text)
    parser.add_argument("--live", action="store_true", help="Also query SEC, Yahoo, and 13f.info.")
    parser.add_argument(
        "--cache-dir",
        default=None,
        metavar="PATH",
        help="Cache directory to check (default: $SECSTACK_CACHE_DIR or ./sec-cache).",
    )
    add_output_args(parser)
    parser.set_defaults(func=_handle)
