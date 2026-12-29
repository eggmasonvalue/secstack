"""Process bootstrap: UTF-8 stdio, system TLS trust, EDGAR identity, noise control."""

from __future__ import annotations

import contextlib
import io
import logging
import os
import sys
import warnings
from collections.abc import Iterator

_BOOTSTRAPPED = False
_CONFIGURED_IDENTITY: str | None = None


def bootstrap_runtime() -> None:
    """Configure UTF-8 stdio on Windows and inject system TLS roots via truststore."""
    global _BOOTSTRAPPED
    if _BOOTSTRAPPED:
        return
    if sys.platform.startswith("win"):
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    try:
        import truststore

        truststore.inject_into_ssl()
    except Exception:
        pass
    _BOOTSTRAPPED = True


def resolve_edgar_identity(explicit: str | None = None) -> str | None:
    """Return the SEC fair-access identity from explicit value or $EDGAR_IDENTITY."""
    value = (explicit or os.environ.get("EDGAR_IDENTITY") or "").strip()
    return value or None


def configure_edgar_identity(explicit: str | None = None) -> str:
    """Set edgartools' SEC identity and return it; raise CliError(EXIT_USAGE) if absent."""
    global _CONFIGURED_IDENTITY
    from secstack.core.envelope import EXIT_USAGE, CliError

    identity = resolve_edgar_identity(explicit)
    if not identity:
        raise CliError(
            code="missing_edgar_identity",
            message="EDGAR_IDENTITY environment variable (or --identity) is required for SEC requests.",
            exit_code=EXIT_USAGE,
        )
    if identity != _CONFIGURED_IDENTITY:
        with suppress_library_noise():
            from edgar import set_identity

            set_identity(identity)
        _CONFIGURED_IDENTITY = identity
    return identity


@contextlib.contextmanager
def suppress_library_noise() -> Iterator[None]:
    """Capture stdout/stderr chatter and warnings from third-party libraries (edgartools, yfinance)."""
    buf_out = io.StringIO()
    buf_err = io.StringIO()
    noisy_loggers = [
        "yfinance",
        "edgar",
        "httpx",
        "httpcore",
        "urllib3",
        "curl_cffi",
        "peewee",
    ]
    prev_levels: dict[str, int] = {}
    for name in noisy_loggers:
        logger = logging.getLogger(name)
        prev_levels[name] = logger.level
        logger.setLevel(logging.CRITICAL)
    try:
        with (
            warnings.catch_warnings(),
            contextlib.redirect_stdout(buf_out),
            contextlib.redirect_stderr(buf_err),
        ):
            warnings.simplefilter("ignore")
            yield
    finally:
        for name, level in prev_levels.items():
            logging.getLogger(name).setLevel(level)
