"""Offline tests for the shared EFTS primitive and the two commands built on it."""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from edgar.exceptions import TransportError

from secstack.sources import edgar

START, END = "2024-01-01", "2024-01-08"


class _Page(list):
    """EFTS result page stand-in: a list with a server total and a next page."""

    def __init__(self, hits, total=None):
        super().__init__(hits[:100])
        self.total = len(hits) if total is None else total
        self._rest = hits[100:]

    def next(self):
        """Return the following page, or None at the end."""
        return _Page(self._rest, self.total) if self._rest else None


def _hit(day, number, items=()):
    return SimpleNamespace(
        accession_number=f"0000000001-24-{number:06d}",
        cik="1",
        company="Acme",
        document_id=f"{day}.htm",
        file_type="8-K",
        file_description=None,
        filed=day,
        form="8-K",
        items=list(items),
    )


@pytest.fixture
def efts(monkeypatch):
    """Serve ``per_day`` hits per day; every tenth carries Item 7.01. Return a call log."""
    log = SimpleNamespace(windows=[], sleeps=[], failures=[], kwargs=[])

    def install(per_day):
        def search(_query, *, start_date, end_date, **kwargs):
            log.kwargs.append(kwargs)
            if log.failures and (failure := log.failures.pop(0)):
                raise failure
            low = date.fromisoformat(start_date or START)
            high = min(date.fromisoformat(end_date or END), date.fromisoformat(END))
            log.windows.append((start_date, end_date))
            days = [(low + timedelta(days=i)).isoformat() for i in range((high - low).days + 1)]
            days = [day for day in days if day >= START]
            return _Page(
                [
                    _hit(d, n, ["2.02", *["7.01"] * (n % 10 == 0)])
                    for d in days
                    for n in range(per_day)
                ]
            )

        monkeypatch.setattr("edgar.search_filings", search)
        monkeypatch.setattr(edgar, "sec_rate_limit", lambda: None)
        monkeypatch.setattr(edgar.time, "sleep", log.sleeps.append)
        monkeypatch.setenv("EDGAR_IDENTITY", "Test test@example.com")
        monkeypatch.setattr("edgar.set_identity", lambda _: None)
        monkeypatch.setattr("secstack.core.runtime._CONFIGURED_IDENTITY", None)
        monkeypatch.setattr("secstack.cli.filings.ticker_for_cik", lambda _: "ACME")
        monkeypatch.setattr("secstack.scan.theme.ticker_for_cik", lambda _: "ACME")
        return log

    return install


def _error_body():
    return TransportError("EFTS search failed: no 'hits' block", status_code=200)


def _ids(hits):
    return {(h.accession_number, h.document_id) for h in hits}


def test_small_window_is_not_split(efts):
    log = efts(37)  # 296 hits
    result = edgar.efts_collect("q", start=START, end=END)
    assert (len(result.hits), result.total, result.truncated) == (296, 296, False)
    assert log.windows == [(START, END)]


def test_dense_window_is_bisected_newest_first(efts):
    log = efts(90)  # 720 -> 360 + 360 -> 180 each
    result = edgar.efts_collect("q", start=START, end=END)
    assert len(result.hits) == len(_ids(result.hits)) == result.total == 720
    assert not result.truncated and not result.errors
    filed = [hit.filed for hit in result.hits]
    assert filed == sorted(filed, reverse=True)
    assert log.windows == [
        ("2024-01-01", "2024-01-08"),
        ("2024-01-05", "2024-01-08"),
        ("2024-01-07", "2024-01-08"),
        ("2024-01-05", "2024-01-06"),
        ("2024-01-01", "2024-01-04"),
        ("2024-01-03", "2024-01-04"),
        ("2024-01-01", "2024-01-02"),
    ]


def test_single_dense_day_is_paged(efts):
    log = efts(450)
    result = edgar.efts_collect("q", start=START, end=START)
    assert (len(result.hits), result.truncated) == (450, False)
    assert log.windows == [(START, START)]


def test_open_range_can_be_bisected(efts):
    efts(90)
    assert len(edgar.efts_collect("q").hits) == 720


def test_shallow_limit_keeps_relevance_order_and_flags_truncation(efts):
    log = efts(90)
    result = edgar.efts_collect("q", start=START, end=END, limit=150)
    assert log.windows == [(START, END)]
    assert [h.filed for h in result.hits][:91:90] == [START, "2024-01-02"]
    assert (len(result.hits), result.truncated) == (150, True)
    assert not edgar.efts_collect("q", start=START, end=END, limit=720).truncated


def test_items_are_verified_and_sent(efts):
    log = efts(90)
    result = edgar.efts_collect("q", items=["7.01"], start=START, end=END)
    assert len(result.hits) == 72
    assert all("7.01" in hit.items for hit in result.hits)
    assert (result.scanned, result.truncated) == (720, False)
    assert log.kwargs[0]["items"] == ["7.01"]
    capped = edgar.efts_collect("q", items=["7.01"], start=START, end=END, max_scan=200)
    assert (capped.scanned, capped.truncated) == (200, True)


def test_missing_pages_are_flagged(efts, monkeypatch):
    efts(1)
    monkeypatch.setattr("edgar.search_filings", lambda *_, **__: _Page([_hit(START, 1)], total=5))
    assert edgar.efts_collect("q", start=START, end=END).truncated


def test_error_bodies_are_retried_with_backoff(efts):
    log = efts(1)
    log.failures = [_error_body(), TransportError("reset")]
    result = edgar.efts_collect("q", start=START, end=END)
    assert (len(result.hits), result.errors) == (8, [])
    assert log.sleeps == [1, 2]


def test_permanent_errors_are_not_retried(efts):
    log = efts(1)
    log.failures = [TransportError("forbidden", status_code=403)]
    result = edgar.efts_collect("q", start=START, end=END)
    assert (len(result.errors), log.sleeps) == (1, [])


def test_failed_window_keeps_the_rest(efts):
    log = efts(40)  # 320 -> 160 + 160
    log.failures = [None, *[_error_body()] * 4]
    result = edgar.efts_collect("q", start=START, end=END)
    assert (len(result.hits), result.truncated) == (160, False)
    assert [(e.code, e.retryable) for e in result.errors] == [("efts_failed", True)]


# --- commands -------------------------------------------------------------------------------


def test_filings_search_reports_truncation(run_cli, efts):
    efts(10)
    argv = ("filings", "search", "q", "--from", START, "--to", END)
    capped = run_cli(*argv, "--limit", 5)
    assert (capped.code, len(capped.records())) == (3, 5)
    (diagnostic,) = capped.diagnostics()
    assert (diagnostic["code"], diagnostic["server_total"]) == ("results_truncated", 80)
    full = run_cli(*argv, "--limit", 80)
    assert (full.code, full.err, len(full.records())) == (0, "", 80)
    items = run_cli(*argv, "--item", "Item 7.01")
    assert (items.code, len(items.records())) == (0, 8)


def test_filings_search_needs_an_identity(run_cli, efts, monkeypatch):
    efts(1)
    monkeypatch.delenv("EDGAR_IDENTITY")
    result = run_cli("filings", "search", "q")
    assert (result.code, result.diagnostics()[0]["code"]) == (2, "missing_edgar_identity")


def test_theme_is_unfiltered_by_default(run_cli, efts, monkeypatch, tmp_path):
    efts(10)
    monkeypatch.setattr("yfinance.Ticker", lambda _: pytest.fail("Yahoo was called"))
    argv = ("scan", "theme", "q", "--since", START, "--until", END, "--cache-dir", tmp_path)
    result = run_cli(*argv)
    assert (result.code, result.err) == (0, "")
    (record,) = result.records()
    assert (record["matching_documents"], record["market_cap"]) == (80, None)
    capped = run_cli(*argv, "--limit", 20)
    assert (capped.code, capped.diagnostics()[0]["code"]) == (3, "results_truncated")


def test_theme_filters_when_a_bound_is_given(run_cli, efts, monkeypatch, tmp_path):
    efts(1)
    monkeypatch.setattr("yfinance.Ticker", lambda _: SimpleNamespace(info={"marketCap": 5e8}))
    argv = ("scan", "theme", "q", "--since", START, "--until", END, "--cache-dir", tmp_path)
    assert [r["market_cap"] for r in run_cli(*argv, "--min-mcap", 1e8).records()] == [5e8]
    assert run_cli(*argv, "--max-mcap", 1e8).records() == []
