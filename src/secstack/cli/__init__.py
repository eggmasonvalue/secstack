"""Top-level `secstack` CLI entrypoint and pre-bootstrapped `secstack python` escape hatch."""

from __future__ import annotations

import argparse
import json
import os
import runpy
import sys
from collections.abc import Sequence
from typing import NoReturn

from secstack import __version__
from secstack.cli import (
    cache,
    calls,
    company,
    doctor,
    facts,
    filings,
    financials,
    market,
    notify,
    owners,
    scan,
    value,
)
from secstack.core.envelope import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_USAGE,
    CliError,
    clean_value,
    emit_diagnostic,
)
from secstack.core.runtime import (
    bootstrap_runtime,
    resolve_edgar_identity,
    suppress_library_noise,
)


class _StructuredArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that emits structured JSONL usage errors on stderr with exit code 2."""

    def error(self, message: str) -> NoReturn:
        emit_diagnostic("error", "invalid_usage", message)
        raise SystemExit(EXIT_USAGE)


def _run_python_escape_hatch(py_args: Sequence[str]) -> int:
    """Run arbitrary Python inside the locked secstack environment with runtime pre-bootstrapped."""
    bootstrap_runtime()
    identity = resolve_edgar_identity()
    if identity:
        try:
            with suppress_library_noise():
                from edgar import set_identity

                set_identity(identity)
        except Exception:
            pass

    args = list(py_args)
    if not args or args[0] in ("-h", "--help"):
        sys.stdout.write(
            "usage: secstack python [-c CODE | -m MODULE | SCRIPT [ARGS...]]\n\n"
            "Run Python inside the locked secstack environment with UTF-8 stdio,\n"
            "truststore TLS, and EDGAR_IDENTITY (when set) pre-configured.\n"
        )
        return EXIT_OK

    if args[0] == "-c":
        if len(args) < 2:
            emit_diagnostic("error", "invalid_usage", "secstack python -c requires a code string.")
            return EXIT_USAGE
        code = args[1]
        sys.argv = ["-c", *args[2:]]
        ns: dict[str, object] = {"__name__": "__main__"}
        exec(compile(code, "<secstack-python>", "exec"), ns)
        return EXIT_OK

    if args[0] == "-m":
        if len(args) < 2:
            emit_diagnostic("error", "invalid_usage", "secstack python -m requires a module name.")
            return EXIT_USAGE
        mod = args[1]
        sys.argv = [mod, *args[2:]]
        runpy.run_module(mod, run_name="__main__", alter_sys=True)
        return EXIT_OK

    if args[0] == "-":
        code = sys.stdin.read()
        sys.argv = ["-", *args[1:]]
        ns = {"__name__": "__main__"}
        exec(compile(code, "<stdin>", "exec"), ns)
        return EXIT_OK

    script_path = os.path.abspath(args[0])
    if not os.path.isfile(script_path):
        emit_diagnostic("error", "script_not_found", f"Script not found: {args[0]}")
        return EXIT_USAGE
    sys.argv = [script_path, *args[1:]]
    runpy.run_path(script_path, run_name="__main__")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    """Build the unified `secstack` CLI parser."""
    parser = _StructuredArgumentParser(
        prog="secstack",
        description="Composable US equity research CLI (EDGAR, Yahoo Finance, 13F, transcripts, valuation).",
    )
    parser.add_argument("--version", action="version", version=f"secstack {__version__}")
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    for mod in (
        company,
        filings,
        facts,
        financials,
        owners,
        market,
        calls,
        scan,
        value,
        cache,
        notify,
        doctor,
    ):
        mod.register(subparsers)

    # Documented in top-level --help; intercepted before argparse so arbitrary python flags pass through.
    subparsers.add_parser(
        "python",
        help="Run Python inside the secstack env with UTF-8, truststore, and EDGAR_IDENTITY ready.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning an integer process exit code."""
    bootstrap_runtime()
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    # Intercept `secstack python ...` before argparse so `-c`, `-m`, and script flags pass cleanly.
    if raw_argv and raw_argv[0] == "python":
        try:
            return _run_python_escape_hatch(raw_argv[1:])
        except SystemExit as exc:
            code = exc.code
            return code if isinstance(code, int) else (EXIT_OK if code is None else EXIT_ERROR)
        except CliError as exc:
            sys.stderr.write(json.dumps(clean_value(exc.to_dict()), ensure_ascii=False) + "\n")
            return exc.exit_code

    parser = build_parser()
    if not raw_argv:
        parser.print_help(sys.stderr)
        return EXIT_USAGE

    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else (EXIT_OK if code is None else EXIT_ERROR)

    handler = getattr(args, "func", None)
    if handler is None:
        parser.print_help(sys.stderr)
        return EXIT_USAGE

    try:
        return int(handler(args))
    except CliError as exc:
        sys.stderr.write(json.dumps(clean_value(exc.to_dict()), ensure_ascii=False) + "\n")
        return exc.exit_code
    except BrokenPipeError:
        return EXIT_OK
    except KeyboardInterrupt:
        emit_diagnostic("error", "interrupted", "Interrupted by user.")
        return 130
    except Exception as exc:
        emit_diagnostic("error", "internal_error", f"{type(exc).__name__}: {exc}")
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
