"""Unit tests for secstack.core contracts."""

from __future__ import annotations

import csv
import io
import json
import os
import time
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from secstack.core import (
    CliError,
    OutputOptions,
    RunTracker,
    canonical_cik,
    canonical_item_key,
    clean_value,
    file_lock,
    normalize_accession,
    normalize_yahoo_symbol,
    parse_rate,
    project_fields,
    resolve_targets,
    write_text_atomic,
)
from secstack.core.envelope import format_records

ACCESSION = "0000320193-24-000123"

# --- clean_value and project_fields ---------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (float("nan"), None),
        (float("inf"), None),
        (float("-inf"), None),
        (np.float64("nan"), None),
        (np.int64(7), 7),
        (pd.NA, None),
        (True, True),
        (0, 0),
        (date(2024, 1, 2), "2024-01-02"),
        (datetime(2024, 1, 2, 3, 4), "2024-01-02T03:04:00Z"),
        (datetime(2024, 1, 2, tzinfo=UTC), "2024-01-02T00:00:00Z"),
        (
            datetime(2024, 1, 2, 5, 30, tzinfo=timezone(timedelta(hours=5, minutes=30))),
            "2024-01-02T00:00:00Z",
        ),
        (Path("a") / "b", str(Path("a") / "b")),
    ],
)
def test_clean_value_scalars(raw, expected):
    cleaned = clean_value(raw)
    assert cleaned == expected
    assert type(cleaned) is type(expected)


def test_clean_value_nat_is_null():
    assert clean_value(pd.NaT) is None


def test_clean_value_recurses_into_strict_json():
    raw = {"a": {"b": [float("nan"), date(2024, 1, 2)]}, 5: (1, Path("x"))}
    cleaned = clean_value(raw)
    assert cleaned == {"a": {"b": [None, "2024-01-02"]}, "5": [1, "x"]}
    json.dumps(cleaned, allow_nan=False)


def test_project_fields_flat_and_dotted():
    record = {"ticker": "AAPL", "price": 1, "source": {"accession": ACCESSION, "form": "4"}}
    assert project_fields(record, ["ticker", "source.accession"]) == {
        "ticker": "AAPL",
        "source": {"accession": ACCESSION},
    }
    assert project_fields(record, ["source.form", "source.accession"]) == {
        "source": {"form": "4", "accession": ACCESSION}
    }
    assert project_fields(record, None) == record


def test_project_fields_missing_paths_are_null():
    assert project_fields({"a": 1}, ["b", "a.c"]) == {"b": None, "a": {"c": None}}


# --- format_records -------------------------------------------------------------------------

ROWS = [
    {"ticker": "A", "n": 1.5, "source": {"form": "4"}, "tags": ["x", "y"]},
    {"ticker": "B", "n": float("nan"), "extra": "a,b"},
    {"ticker": "C", "n": 3},
]


def test_format_jsonl_and_json_agree():
    jsonl = format_records(ROWS, OutputOptions(fmt="jsonl"))
    parsed = [json.loads(line) for line in jsonl.splitlines()]
    assert parsed[1] == {"ticker": "B", "n": None, "extra": "a,b"}
    assert json.loads(format_records(ROWS, OutputOptions(fmt="json"))) == parsed


def test_format_csv_flattens_and_unions_columns():
    rows = list(csv.DictReader(io.StringIO(format_records(ROWS, OutputOptions(fmt="csv")))))
    assert list(rows[0]) == ["ticker", "n", "source.form", "tags", "extra"]
    assert rows[0]["source.form"] == "4"
    assert json.loads(rows[0]["tags"]) == ["x", "y"]
    assert (rows[1]["n"], rows[1]["extra"]) == ("", "a,b")


def test_format_table_aligns_and_truncates():
    rows = [{"ticker": "A", "text": "z" * 100}, {"ticker": "LONG", "text": "ok"}]
    header, rule, first, second = format_records(rows, OutputOptions(fmt="table")).splitlines()
    assert header.split() == ["ticker", "text"]
    assert rule == "-" * 6 + "  " + "-" * 60
    assert first.endswith("z…") and len(first) == len(rule)
    assert second.index("ok") == header.index("text")


@pytest.mark.parametrize(("limit", "count"), [(0, 0), (2, 2), (99, 3), (None, 3)])
def test_format_limit(limit, count):
    text = format_records(ROWS, OutputOptions(limit=limit))
    assert len(text.splitlines()) == count


@pytest.mark.parametrize(("fmt", "text"), [("jsonl", ""), ("json", "[]\n"), ("csv", "")])
def test_format_empty(fmt, text):
    assert format_records([], OutputOptions(fmt=fmt)) == text


def test_format_unknown_is_usage_error():
    with pytest.raises(CliError) as err:
        format_records(ROWS, OutputOptions(fmt="xml"))
    assert err.value.exit_code == 2


# --- RunTracker -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("records", "errors", "warnings", "code"),
    [
        (1, 0, 0, 0),
        (0, 0, 0, 0),
        (0, 2, 0, 1),
        (1, 1, 0, 3),
        (1, 0, 1, 3),
    ],
)
def test_run_tracker_exit_codes(capsys, records, errors, warnings, code):
    tracker = RunTracker()
    tracker.extend({"n": i} for i in range(records))
    for _ in range(errors):
        tracker.error("boom", "failed", target="X", retryable=True)
    for _ in range(warnings):
        tracker.warn("gap", "incomplete")
    assert tracker.finish(OutputOptions()) == code
    out, err = capsys.readouterr()
    assert len(out.splitlines()) == records
    levels = [json.loads(line)["level"] for line in err.splitlines()]
    assert levels == ["error"] * errors + ["warning"] * warnings


# --- identifiers and rates ------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["320193", 320193, "CIK0000320193", " cik320193 "])
def test_canonical_cik(raw):
    assert canonical_cik(raw) == "0000320193"


@pytest.mark.parametrize("raw", ["AAPL", "", "12345678901", "-5"])
def test_canonical_cik_rejects(raw):
    with pytest.raises(CliError) as err:
        canonical_cik(raw)
    assert (err.value.code, err.value.exit_code) == ("invalid_cik", 2)


def test_normalize_accession():
    assert normalize_accession(f" {ACCESSION} ") == ACCESSION
    assert normalize_accession(ACCESSION.replace("-", "")) == ACCESSION
    with pytest.raises(CliError, match="Invalid SEC accession"):
        normalize_accession("0000320193-24-123")


@pytest.mark.parametrize(
    ("raw", "expected"), [("BRK.B", "BRK-B"), (" brk-b ", "BRK-B"), ("aapl", "AAPL")]
)
def test_normalize_yahoo_symbol(raw, expected):
    assert normalize_yahoo_symbol(raw) == expected


@pytest.mark.parametrize("raw", ["AAPL,MSFT", "AAPL MSFT", "  "])
def test_normalize_yahoo_symbol_rejects(raw):
    with pytest.raises(CliError) as err:
        normalize_yahoo_symbol(raw)
    assert (err.value.code, err.value.exit_code) == ("invalid_symbol", 2)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("0.12", 0.12), ("12%", 0.12), ("-5%", -0.05), (" 7.5 % ", 0.075), (0.1, 0.1)],
)
def test_parse_rate(raw, expected):
    assert parse_rate(raw) == pytest.approx(expected)


@pytest.mark.parametrize("raw", ["", "abc", "x%"])
def test_parse_rate_rejects(raw):
    with pytest.raises(CliError) as err:
        parse_rate(raw)
    assert err.value.code == "invalid_rate"


# --- resolve_targets ------------------------------------------------------------------------


def test_resolve_targets_reads_mixed_stdin_and_dedupes():
    stream = io.StringIO(
        "AAPL msft\n\n"
        '{"ticker": "NVDA", "cik": "1045810"}\n'
        '{"ticker": null, "cik": 320193}\n'
        f'{{"accession": "{ACCESSION}"}}\n'
        "aapl\n"
    )
    assert resolve_targets(["MSFT", "-", "TSLA"], stream=stream) == [
        "MSFT",
        "AAPL",
        "NVDA",
        "320193",
        ACCESSION,
        "TSLA",
    ]


def test_resolve_targets_key_priority():
    line = f'{{"ticker": "AAPL", "accession": "{ACCESSION}"}}\n'
    assert resolve_targets(["-"], keys=("accession", "ticker"), stream=io.StringIO(line)) == [
        ACCESSION
    ]


def test_resolve_targets_ignores_stdin_without_dash():
    stream = io.StringIO("MSFT\n")
    assert resolve_targets(["AAPL"], stream=stream) == ["AAPL"]
    assert stream.tell() == 0


@pytest.mark.parametrize(
    ("line", "code"),
    [("{bad", "invalid_stdin_json"), ('{"name": "Apple"}', "missing_stdin_field")],
)
def test_resolve_targets_rejects_bad_jsonl(line, code):
    with pytest.raises(CliError) as err:
        resolve_targets(["-"], stream=io.StringIO(line))
    assert (err.value.code, err.value.exit_code) == (code, 2)


# --- item keys and disk primitives ----------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "form", "expected"),
    [
        ("1A", None, "item_1a"),
        ("Item 1A", None, "item_1a"),
        ("ITEM  1a.", "10-K", "item_1a"),
        ("2", "10-K", "item_2"),
        ("2", "10-Q", "part_i_item_2"),
        ("1A", "10-Q", "part_ii_item_1a"),
        ("Part II, Item 1A", None, "part_ii_item_1a"),
        ("part 2 item 1", "10-Q/A", "part_ii_item_1"),
        ("5.02", "8-K", "item_5_02"),
    ],
)
def test_canonical_item_key(raw, form, expected):
    assert canonical_item_key(raw, form=form) == expected


def test_write_text_atomic_creates_and_replaces(tmp_path):
    path = tmp_path / "deep" / "file.md"
    write_text_atomic(path, "old")
    assert write_text_atomic(path, "né\nw\n") == path
    assert path.read_bytes() == "né\nw\n".encode()
    assert os.listdir(path.parent) == ["file.md"]


def test_write_text_atomic_failure_keeps_original(tmp_path):
    path = write_text_atomic(tmp_path / "file.md", "original")
    with pytest.raises(UnicodeEncodeError):
        write_text_atomic(path, "\ud800")
    assert path.read_text(encoding="utf-8") == "original"
    assert os.listdir(tmp_path) == ["file.md"]


def test_file_lock_excludes_and_releases(tmp_path):
    lock = tmp_path / "locks" / "x.lock"
    with file_lock(lock):
        assert lock.exists()
        with pytest.raises(TimeoutError), file_lock(lock, timeout_seconds=0):
            pytest.fail("acquired a held lock")
        assert lock.exists()
    assert not lock.exists()
    with pytest.raises(RuntimeError), file_lock(lock):
        raise RuntimeError
    assert not lock.exists()


def test_file_lock_recovers_stale_lock(tmp_path):
    lock = tmp_path / "x.lock"
    lock.write_text("dead process")
    stale = time.time() - 120
    os.utime(lock, (stale, stale))
    with file_lock(lock, timeout_seconds=0):
        assert lock.read_text() != "dead process"
