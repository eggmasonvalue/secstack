"""In-process contract tests for exit codes, stdout records, and stderr diagnostics."""

from __future__ import annotations

import json
import os
import sys
import time

import pytest

from secstack import __version__

# --- top level ------------------------------------------------------------------------------


def test_help_lists_every_command(run_cli):
    result = run_cli("--help")
    assert (result.code, result.err) == (0, "")
    for command in "company filings facts financials owners market calls scan value cache".split():
        assert f"\n    {command} " in result.out
    for command in ("notify", "doctor", "python"):
        assert f"\n    {command} " in result.out


def test_version(run_cli):
    result = run_cli("--version")
    assert (result.code, result.out) == (0, f"secstack {__version__}\n")


def test_no_command_is_usage_error(run_cli):
    result = run_cli()
    assert (result.code, result.out) == (2, "")
    assert "usage: secstack" in result.err


@pytest.mark.parametrize(
    "argv",
    [
        ["bogus"],
        ["value", "bogus"],
        ["value", "dcf"],
        ["value", "dcf", "-", "--wacc", "10%"],
        ["value", "dcf", "no-such-file.json"],
        ["scan", "events"],
        ["cache"],
        ["cache", "prune", "--older-than-days", "soon"],
        ["market", "quote"],
        ["market", "quote", "AAPL", "--format", "xml"],
        ["market", "quote", "AAPL,MSFT"],
    ],
)
def test_invalid_usage_is_one_structured_error(run_cli, argv):
    result = run_cli(*argv)
    assert (result.code, result.out) == (2, "")
    (diagnostic,) = result.diagnostics()
    assert diagnostic["level"] == "error"
    assert diagnostic["code"] and diagnostic["message"]


# --- python escape hatch --------------------------------------------------------------------


@pytest.fixture
def _argv(monkeypatch):
    monkeypatch.setattr(sys, "argv", list(sys.argv))


@pytest.mark.usefixtures("_argv")
def test_python_dash_c(run_cli):
    code = "import sys, secstack.value as v; print(v.gordon(8, growth=0, rate=.1), sys.argv[1:])"
    result = run_cli("python", "-c", code, "--flag", "x")
    assert (result.code, result.out) == (0, "80.0 ['--flag', 'x']\n")


@pytest.mark.usefixtures("_argv")
@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["-c", "raise SystemExit(5)"], 5),
        (["-c", "raise SystemExit"], 0),
        (["-c"], 2),
        (["missing-script.py"], 2),
        (["--help"], 0),
    ],
)
def test_python_exit_codes(run_cli, argv, code):
    assert run_cli("python", *argv).code == code


# --- value ----------------------------------------------------------------------------------

DCF = {"fcff": [-20, 10, 45, 80], "wacc": "10%", "terminal_growth": 0.02, "shares": 10}


def _jsonl(*records) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


@pytest.mark.parametrize(
    "render", [_jsonl, lambda *cases: json.dumps(cases, indent=2), lambda *cases: json.dumps(cases)]
)
def test_value_reads_jsonl_or_json_from_file_or_stdin(run_cli, tmp_path, render):
    text = render({**DCF, "ticker": "A"}, {**DCF, "ticker": "B", "wacc": 0.1})
    path = tmp_path / "cases.json"
    path.write_text(text, encoding="utf-8")
    piped = run_cli("value", "dcf", "-", stdin=text)
    assert (piped.code, piped.err) == (0, "")
    assert run_cli("value", "dcf", path).out == piped.out
    first, second = piped.records()
    assert (first.pop("ticker"), second.pop("ticker")) == ("A", "B")
    assert first == second  # "10%" and 0.1 are the same rate.


def test_value_batch_partial_copies_metadata(run_cli):
    metadata = {"id": 7, "name": "Base", "ticker": "BASE", "scenario": "bull"}
    stdin = _jsonl(
        {**DCF, **metadata, "price": None},
        {**DCF, "ticker": "BAD", "wacc": 0.01},
        {**DCF, "ticker": "TYPO", "waac": 0.1},
        {**DCF, "ticker": "BOTH", "base_fcff": 5},
        {"ticker": "NONE", "wacc": 0.1},
        {**DCF, "wacc": "ten"},
    )
    result = run_cli("value", "dcf", "-", stdin=stdin)
    assert result.code == 3
    (record,) = result.records()
    assert {key: record[key] for key in metadata} == metadata
    assert [(d["target"], d["code"]) for d in result.diagnostics()] == [
        ("BAD", "invalid_input"),
        ("TYPO", "unknown_field"),
        ("BOTH", "conflicting_inputs"),
        ("NONE", "missing_input"),
        ("case:6", "invalid_rate"),
    ]


@pytest.mark.parametrize("stages", [[["12%", 2]], [{"growth": "12%", "years": 2}], [[0.12, 2]]])
def test_value_dcf_projects_stages(run_cli, stages):
    case = {k: v for k, v in DCF.items() if k != "fcff"}
    result = run_cli(
        "value", "dcf", "-", stdin=_jsonl({**case, "base_fcff": 100, "stages": stages})
    )
    assert result.records()[0]["inputs"]["fcff"] == pytest.approx([112, 125.44])


@pytest.mark.parametrize(
    ("extra", "code"),
    [
        ({"mid_year": "false"}, "invalid_input"),
        ({"claims": 5}, "invalid_input"),
        ({"claims": [{"lable": "debt", "amount": 5}]}, "unknown_field"),
        ({"fcff": []}, "invalid_input"),
    ],
)
def test_value_rejects_misread_shapes(run_cli, extra, code):
    result = run_cli("value", "dcf", "-", stdin=_jsonl({**DCF, **extra}))
    assert (result.code, result.out) == (1, "")
    assert [d["code"] for d in result.diagnostics()] == [code]


@pytest.mark.parametrize(
    ("stdin", "code"),
    [
        ("", "empty_input"),
        ("[]", "empty_input"),
        ("{oops\n", "invalid_json"),
        ("[1]", "invalid_json"),
    ],
)
def test_value_rejects_malformed_input(run_cli, stdin, code):
    result = run_cli("value", "dcf", "-", stdin=stdin)
    assert (result.code, result.out) == (2, "")
    assert result.diagnostics()[0]["code"] == code


@pytest.mark.parametrize(("base", "price"), [(100, 1e12), (-10, 20)])
def test_value_reverse_no_solution(run_cli, base, price):
    case = {k: v for k, v in DCF.items() if k != "fcff"}
    result = run_cli(
        "value",
        "reverse",
        "-",
        stdin=_jsonl({**case, "base_fcff": base, "years": 5, "price": price}),
    )
    assert (result.code, result.out) == (1, "")
    (diagnostic,) = result.diagnostics()
    assert diagnostic["code"] == "no_solution"
    assert not diagnostic["message"].startswith("no_solution")


@pytest.mark.parametrize(
    ("case", "field", "expected"),
    [
        (
            {
                "model": "payoff",
                "axes": {"price": [10, 20]},
                "scenarios": [
                    {"name": "bull", "prob": "50%", "value": 30},
                    {"name": "bear", "prob": 0.5, "value": 10},
                ],
            },
            "expected_return_fraction",
            [1.0, 0.0],
        ),
        (
            {
                "model": "nav",
                "axes": {"burn_to_realization": [0, 50]},
                "assets": [{"book_value": 200, "realization_fraction": "50%"}],
                "deductions": [{"label": "wind-down", "amount": 20}],
                "shares": 10,
            },
            "per_share",
            [8.0, 3.0],
        ),
    ],
)
def test_value_grid_covers_every_model(run_cli, case, field, expected):
    result = run_cli("value", "grid", "-", stdin=_jsonl(case))
    assert (result.code, result.err) == (0, "")
    assert [r[field] for r in result.records()] == pytest.approx(expected)


def test_value_grid_keeps_feasible_cells(run_cli):
    case = {**DCF, "ticker": "ACME", "axes": {"wacc": ["1%", "10%"]}}
    del case["wacc"]
    result = run_cli("value", "grid", "-", stdin=_jsonl(case))
    assert result.code == 3
    assert [(r["ticker"], r["wacc"]) for r in result.records()] == [("ACME", 0.1)]
    assert '"wacc": 0.01' in result.diagnostics()[0]["message"]


def test_output_flags(run_cli, tmp_path):
    out = tmp_path / "out.csv"
    case = {**DCF, "axes": {"wacc": ["8%", "10%", "12%"]}}
    del case["wacc"]
    result = run_cli(
        "value",
        "grid",
        "-",
        "--fields",
        "wacc,inputs.shares",
        "--format",
        "csv",
        "--output-limit",
        2,
        "--out",
        out,
        stdin=_jsonl(case),
    )
    assert (result.code, result.out) == (0, "")
    assert out.read_text(encoding="utf-8") == "wacc,inputs.shares\n0.08,10.0\n0.1,10.0\n"


# --- cache ----------------------------------------------------------------------------------


@pytest.fixture
def cache_dir(tmp_path):
    root = tmp_path / "cache"
    ages = {"issuers/0000320193/old.md": 40, "issuers/0000789019/new.md": 1, "calls/x.jsonl": 90}
    for name, days in ages.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"12345")
        stamp = time.time() - days * 86400
        os.utime(path, (stamp, stamp))
    return root


def test_cache_path(run_cli, cache_dir, monkeypatch):
    (record,) = run_cli("cache", "path", "--cache-dir", cache_dir).records()
    assert record["path"] == str(cache_dir.resolve())
    assert (record["exists"], record["files"], record["total_bytes"]) == (True, 3, 15)
    monkeypatch.setenv("SECSTACK_CACHE_DIR", str(cache_dir / "missing"))
    result = run_cli("cache", "path")
    assert result.code == 0
    assert result.records()[0]["exists"] is False


def test_cache_list(run_cli, cache_dir):
    result = run_cli("cache", "list", "--cache-dir", cache_dir)
    assert result.code == 0
    assert [r["relative_path"] for r in result.records()] == [
        "calls/x.jsonl",
        "issuers/0000320193/old.md",
        "issuers/0000789019/new.md",
    ]
    (only,) = run_cli("cache", "list", "--ticker", "320193", "--cache-dir", cache_dir).records()
    assert only["relative_path"] == "issuers/0000320193/old.md"


def test_cache_prune_dry_run_matches_real_prune(run_cli, cache_dir):
    def files():
        return {p.relative_to(cache_dir).as_posix() for p in cache_dir.rglob("*") if p.is_file()}

    before = files()
    preview = run_cli("cache", "prune", "--dry-run", "--cache-dir", cache_dir)
    assert preview.code == 0
    assert {r["status"] for r in preview.records()} == {"matched"}
    assert files() == before
    removed = run_cli("cache", "prune", "--cache-dir", cache_dir)
    assert {r["status"] for r in removed.records()} == {"removed"}
    paths = {r["relative_path"] for r in preview.records()}
    assert paths == {r["relative_path"] for r in removed.records()}
    assert files() == before - paths == {"issuers/0000789019/new.md"}


def test_cache_prune_refuses_a_project_directory(run_cli, cache_dir):
    (cache_dir / "pyproject.toml").touch()
    result = run_cli("cache", "prune", "--older-than-days", 0, "--cache-dir", cache_dir)
    assert result.code == 2
    assert result.diagnostics()[0]["code"] == "unsafe_cache_dir"
    assert (cache_dir / "calls" / "x.jsonl").exists()
