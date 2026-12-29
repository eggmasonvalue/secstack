"""Shared fixtures: a hard network block and an in-process CLI runner."""

from __future__ import annotations

import io
import json
import socket
from types import SimpleNamespace

import pytest

from secstack.cli import main
from secstack.core import runtime


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """Fail on any network use and isolate tests from the developer's environment."""

    def blocked(*args, **kwargs):
        pytest.fail(f"network access attempted: {args[-1:]}")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    for name in (
        "EDGAR_IDENTITY",
        "DISCORD_WEBHOOK_URL",
        "SECSTACK_CACHE_DIR",
        "AGENT_BROWSER_SESSION",
    ):
        monkeypatch.delenv(name, raising=False)
    # Skip process-wide stream and TLS changes when calling main() in-process.
    monkeypatch.setattr(runtime, "_BOOTSTRAPPED", True)


@pytest.fixture
def run_cli(capsys, monkeypatch):
    """Run the CLI in-process; without ``stdin`` any stdin read is an error."""

    def run(*argv: object, stdin: str | None = None) -> SimpleNamespace:
        if stdin is not None:
            monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        capsys.readouterr()
        code = main([str(arg) for arg in argv])
        out, err = capsys.readouterr()
        return SimpleNamespace(
            code=code,
            out=out,
            err=err,
            records=lambda: [json.loads(line) for line in out.splitlines()],
            diagnostics=lambda: [json.loads(line) for line in err.splitlines()],
        )

    return run
