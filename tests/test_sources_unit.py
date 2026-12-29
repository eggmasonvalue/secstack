"""Offline tests for 13F, market, transcript, and filing-diff logic on synthetic payloads."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from secstack.cli import filings as filings_cli
from secstack.core import CliError, RunTracker
from secstack.sources import market, owners
from secstack.sources.edgar import FilingRef

APPLE = "037833100"

# --- 13f.info autocomplete ------------------------------------------------------------------


def _security(ticker: str, name: str, cusip: str, class_name: str = "COM") -> str:
    return (
        f'<li><a href="/cusip/{cusip}"><div>{ticker} - {name}</div>'
        f"<div>{cusip} - {class_name}</div></a></li>"
    )


def _manager(name: str, cik: str) -> str:
    return f'<li><a href="/manager/{cik}-slug"><div>{name}</div><div>Omaha, NE</div></a></li>'


SEARCH_PAGES = {
    "AAPL": _security("AAPLW", "Apple Warrants", "037833999")
    + _security("AAPL", "Apple &amp; Co", APPLE),
    "GOOG": _security("GOOG", "Alphabet Inc", "02079K107", "CAP STK CL C")
    + _security("GOOG", "Google Inc", "38259P706", "CL C")
    + _security("GOOGL", "Alphabet Inc", "02079K305", "CAP STK CL A"),
    "BRK-B": _security("BRK-B", "Berkshire Hathaway", "084670702", "CL B NEW"),
    "ZZZ": _security("ZZZT", "Other Corp", "111111111"),
    "Berkshire Hathaway": _manager("Berkshire Hathaway Inc", "1067983")
    + _security("BRK-B", "Berkshire Hathaway", "084670702"),
    "Harbor": _manager("Harbor One LLC", "11") + _manager("Harbor Two LLC", "22"),
    "Harbor One LLC": _manager("Harbor One LLC (Boston)", "11")
    + _manager("Harbor One LLC II", "33"),
}


@pytest.fixture
def search_pages(monkeypatch):
    def fetch_text(url, **_):
        query = parse_qs(urlparse(url).query)["q"][0]
        return SEARCH_PAGES.get(query, "<ul></ul>"), "text/html", url

    monkeypatch.setattr(owners, "fetch_text", fetch_text)


def test_autocomplete_parses_securities_and_managers(search_pages):
    manager, security = owners.autocomplete("Berkshire Hathaway")
    assert (manager["entity_type"], manager["name"]) == ("manager", "Berkshire Hathaway Inc")
    assert manager["manager_cik"] == "0001067983"
    assert manager["cusip"] is None
    assert (security["ticker"], security["cusip"]) == ("BRK-B", "084670702")
    assert (security["class_name"], security["manager_cik"]) == ("COM", None)


def test_resolve_security_requires_exact_ticker(search_pages):
    assert owners.resolve_security("aapl") == owners.Security(APPLE, "AAPL", "Apple & Co")
    assert owners.resolve_security("BRK.B").cusip == "084670702"
    assert owners.resolve_security(APPLE).cusip == APPLE
    with pytest.raises(CliError) as err:
        owners.resolve_security("ZZZ")
    assert err.value.code == "ticker_not_found"
    assert [c["ticker"] for c in err.value.candidates] == ["ZZZT"]


def test_resolve_security_reports_ambiguous_goog(search_pages):
    with pytest.raises(CliError) as err:
        owners.resolve_security("GOOG")
    assert err.value.code == "ambiguous_ticker"
    assert [c["cusip"] for c in err.value.candidates] == ["02079K107", "38259P706"]


def test_resolve_manager(search_pages):
    assert owners.resolve_manager_cik("1067983") == "0001067983"
    assert owners.resolve_manager_cik("Berkshire Hathaway") == "0001067983"
    assert owners.resolve_manager_cik("Harbor One LLC") == "0000000011"
    with pytest.raises(CliError) as err:
        owners.resolve_manager_cik("Harbor")
    assert err.value.code == "ambiguous_manager"
    assert [c["manager_cik"] for c in err.value.candidates] == ["0000000011", "0000000022"]
    with pytest.raises(CliError) as err:
        owners.resolve_manager_cik("Nobody")
    assert err.value.code == "manager_not_found"


# --- 13F row merging ------------------------------------------------------------------------

DOLLARS = 987654321  # Sentinel that must never reach an emitted record.


def _slug(sequence: int, suffix: str = "", quarter: int = 3) -> str:
    return f"000095012324{sequence:06d}-acme-q{quarter}-2024{suffix}"


def _holder(cik: str, slug: str, shares: str, put_call: str = "") -> list:
    return [[f"Manager {cik}", cik, "slug"], ["2024-09-30", slug], DOLLARS, shares, put_call]


def _assert_no_dollars(records: list[dict]) -> None:
    def keys(node):
        if isinstance(node, dict):
            for key, value in node.items():
                yield key
                yield from keys(value)
        elif isinstance(node, list):
            for value in node:
                yield from keys(value)

    assert records
    assert not [k for k in keys(records) if "value" in k or "usd" in k or "dollar" in k]
    assert str(DOLLARS) not in json.dumps(records)


@pytest.fixture
def holders(monkeypatch, search_pages):
    """Run fetch_holders for Q3 2024 over synthetic current and prior rows."""

    def run(current: list, prior: list | None = None, **kwargs) -> list[dict]:
        pages = {
            f"{owners.BASE_13F}/data/cusip/{APPLE}/2024/3": current,
            f"{owners.BASE_13F}/data/cusip/{APPLE}/2024/2": prior or [],
        }
        monkeypatch.setattr(owners, "fetch_json", lambda url: {"data": pages[url]})
        options = {"period": (2024, 3), "top": 10, "include_options": False, **kwargs}
        records = owners.fetch_holders("AAPL", tracker=RunTracker(), **options)
        _assert_no_dollars(records)
        return records

    return run


def test_holders_merge_split_lines_rank_and_compare(holders):
    records = holders(
        [
            _holder("1", _slug(1), "1,000"),
            _holder("2", _slug(2), "5000"),
            _holder("1", _slug(1), "250"),
            _holder("1", _slug(1), "9999", "put"),
        ],
        [_holder("1", _slug(9, quarter=2), "1000")],
    )
    assert [(r["rank"], r["manager_cik"], r["shares"]) for r in records] == [
        (1, "0000000002", 5000),
        (2, "0000000001", 1250),
    ]
    assert records[1]["qoq_share_change"] == 250
    assert records[1]["qoq_share_change_fraction"] == pytest.approx(0.25)
    # No prior row is unknown, not zero.
    assert records[0]["prior_shares"] is None and records[0]["qoq_share_change"] is None


def test_holders_include_options_keeps_puts_separate(holders):
    rows = [_holder("1", _slug(1), "100"), _holder("1", _slug(1), "900", "put")]
    records = holders(rows, include_options=True)
    assert [(r["put_call"], r["shares"]) for r in records] == [("put", 900), (None, 100)]


def test_holders_new_holdings_amendment_is_additive(holders):
    (record,) = holders(
        [_holder("1", _slug(1), "100"), _holder("1", _slug(2, "-new-holdings"), "40")]
    )
    assert record["shares"] == 140
    assert record["source"]["accessions"] == ["0000950123-24-000001", "0000950123-24-000002"]


def test_holders_restatement_replaces_earlier_filings(holders):
    (record,) = holders(
        [
            _holder("1", _slug(1), "100"),
            _holder("1", _slug(2, "-new-holdings"), "40"),
            _holder("1", _slug(3, "-restatement"), "70"),
            _holder("1", _slug(4, "-new-holdings"), "5"),
        ]
    )
    assert record["shares"] == 75
    assert record["source"]["accessions"] == ["0000950123-24-000003", "0000950123-24-000004"]


def _filing_row(sequence: int, form: str, filed: str, period: str = "2024-09-30") -> str:
    return (
        f'<tr><td data-order="{period}"><a href="/13f/{_slug(sequence)}">Q</a></td>'
        f'<td>1</td><td>1</td><td>1</td><td title="{form}">{form[:4]}</td>'
        f'<td data-order="{filed}">x</td></tr>'
    )


def _holding(ticker: str, cusip: str, value: int, shares: int) -> list:
    return [ticker, f"{ticker} Inc", "COM", cusip, value, 50.0, shares, None, ""]


@pytest.mark.parametrize(
    ("amendment", "expected"),
    [
        ("New Holdings", {"AAA": (150, 0.75), "BBB": (30, 0.25)}),
        ("Restatement", {"AAA": (50, 0.5), "BBB": (30, 0.5)}),
    ],
)
def test_manager_aggregate_applies_amendments(monkeypatch, amendment, expected):
    page = (
        "<h1>Acme Capital</h1><table id='managerFilings'>"
        + _filing_row(2, amendment, "2024-11-20")
        + _filing_row(1, "13F-HR", "2024-11-14")
        + "</table>"
    )
    portfolios = {
        "000095012324000001": [_holding("AAA", "000000001", 200 * DOLLARS, 100)],
        "000095012324000002": [
            _holding("AAA", "000000001", 100 * DOLLARS, 50),
            _holding("BBB", "000000002", 100 * DOLLARS, 30),
        ],
    }
    monkeypatch.setattr(owners, "fetch_text", lambda url: (page, "text/html", url))
    monkeypatch.setattr(
        owners, "fetch_json", lambda url: {"data": portfolios[url.rsplit("/", 1)[1]]}
    )
    records = owners.fetch_manager_aggregate("7", period=None, top=10, tracker=RunTracker())
    assert {r["ticker"]: (r["shares"], pytest.approx(r["weight_fraction"])) for r in records} == (
        expected
    )
    assert {r["manager_cik"] for r in records} == {"0000000007"}
    assert {r["prior_shares"] for r in records} == {None}
    _assert_no_dollars(records)


# --- market quotes --------------------------------------------------------------------------


@pytest.fixture
def quote(monkeypatch):
    """Fetch one quote through a fake yfinance Ticker."""

    def run(symbol: str = "ACME", **info):
        payload = {"symbol": symbol, **info}
        monkeypatch.setattr("yfinance.Ticker", lambda _: SimpleNamespace(info=payload))
        ((_, result),) = market.fetch_quotes([symbol])
        return result

    return run


@pytest.mark.parametrize(
    ("exchange", "full_name", "expected"),
    [
        ("NMS", "NasdaqGS", False),
        ("NYQ", "NYSE", False),
        ("PNK", "OTC Markets OTCPK", True),
        ("OQX", None, True),
        (None, "OTC Markets EXMKT", True),
        (None, None, None),
    ],
)
def test_quote_is_otc_from_venue(quote, exchange, full_name, expected):
    assert quote(exchange=exchange, fullExchangeName=full_name)["is_otc"] is expected


def test_quote_mixed_currency_warning(quote):
    mixed = quote(currency="USD", financialCurrency="TWD")
    assert [w["code"] for w in mixed["warnings"]] == ["mixed_currency"]
    assert (mixed["quote_currency"], mixed["financial_currency"]) == ("USD", "TWD")
    assert quote(currency="USD", financialCurrency="USD")["warnings"] == []
    missing = quote(currency="USD")
    assert missing["financial_currency"] is None and missing["warnings"] == []


@pytest.mark.parametrize(("days", "codes"), [(89, []), (92, ["stale_short_interest"])])
def test_quote_stale_short_interest(quote, days, codes):
    reported = datetime.now(UTC) - timedelta(days=days)
    result = quote(dateShortInterest=reported.timestamp(), sharesShort=10)
    assert [w["code"] for w in result["warnings"]] == codes
    assert result["short"]["as_of"] == reported.date()


def test_quote_normalizes_both_yield_units(quote):
    result = quote(dividendYield=0.41, trailingAnnualDividendYield=0.0039)
    assert result["dividend_yield_fraction"] == pytest.approx(0.0041)
    assert result["trailing_dividend_yield_fraction"] == pytest.approx(0.0039)
    assert quote()["dividend_yield_fraction"] is None


def test_quote_rejects_symbol_mismatch(monkeypatch):
    infos = {"FB": {"symbol": "META"}, "GONE": {}, "OK": {"symbol": "OK"}}
    monkeypatch.setattr("yfinance.Ticker", lambda s: SimpleNamespace(info=infos[s]))
    results = dict(market.fetch_quotes(list(infos)))
    assert results["FB"].code == "symbol_mismatch"
    assert results["FB"].candidates == ["META"]
    assert results["GONE"].code == "not_found"
    assert results["OK"]["ticker"] == "OK"


# --- calls search ---------------------------------------------------------------------------


@pytest.fixture
def call_cache(tmp_path):
    def write(ticker: str, period: str, turns: list[tuple[str, str, str]]) -> None:
        folder = tmp_path / "calls" / ticker
        folder.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps({"ordinal": i, "section": s, "speaker": who, "role": None, "text": text})
            for i, (s, who, text) in enumerate(turns, 1)
        ]
        (folder / f"{period}.turns.jsonl").write_text("\n".join(lines), encoding="utf-8")

    write(
        "ACME",
        "Q1-FY2024",
        [
            ("prepared", "Jane Roe", "Gross margin rose 120 bps."),
            ("qa", "John Doe", "Is the MARGIN durable?"),
            ("qa", "Jane Roe", "Margins should hold (mostly)."),
        ],
    )
    write("ACME", "Q4-FY2023", [("prepared", "Jane Roe", "Margin fell 80 bps.")])
    write("BETA", "Q1-FY2024", [("prepared", "Ann Poe", "Our margin is fine.")])
    return tmp_path


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (
            ["margin", "ACME"],
            [("Q1-FY2024", 1), ("Q1-FY2024", 2), ("Q1-FY2024", 3), ("Q4-FY2023", 1)],
        ),
        (
            ["margin", "ACME", "--last", "1", "--section", "qa"],
            [("Q1-FY2024", 2), ("Q1-FY2024", 3)],
        ),
        (["margin", "ACME", "--section", "qa", "--speaker", "jane"], [("Q1-FY2024", 3)]),
        (["(mostly)", "ACME"], [("Q1-FY2024", 3)]),
        ([r"\b\d{3} bps", "ACME", "--regex"], [("Q1-FY2024", 1)]),
        ([r"\d bps", "ACME"], []),
    ],
)
def test_calls_search_filters(run_cli, call_cache, args, expected):
    result = run_cli("calls", "search", *args, "--cache-dir", call_cache)
    assert result.code == 0
    assert [(r["period"], r["ordinal"]) for r in result.records()] == expected


def test_calls_search_defaults_to_all_tickers(run_cli, call_cache):
    result = run_cli("calls", "search", "margin", "--cache-dir", call_cache)
    assert {r["ticker"] for r in result.records()} == {"ACME", "BETA"}


def test_calls_search_errors(run_cli, call_cache):
    bad = run_cli("calls", "search", "(", "--regex", "--cache-dir", call_cache)
    assert (bad.code, bad.diagnostics()[0]["code"]) == (2, "invalid_regex")
    partial = run_cli("calls", "search", "margin", "BETA", "NONE", "--cache-dir", call_cache)
    assert (partial.code, partial.diagnostics()[0]["code"]) == (3, "not_cached")


# --- filings diff ---------------------------------------------------------------------------

OLD_SECTION = """Our business depends on a small number of large customers in one region.

We rely on leased facilities.

12

Pandemic restrictions may disrupt our operations."""

NEW_SECTION = """Our business depends on a small number of very large customers in one region.

We rely on   leased
facilities.

Table of Contents

Tariffs could raise input costs significantly."""


def test_filings_diff_classifies_paragraphs(monkeypatch, run_cli, tmp_path):
    old = FilingRef("ACME", "0000000001", "0000000001-23-000001", "10-K", "2023-02-01", None)
    new = FilingRef("ACME", "0000000001", "0000000001-24-000001", "10-K", "2024-02-01", None)
    texts = {old.accession: OLD_SECTION, new.accession: NEW_SECTION}
    monkeypatch.setattr(filings_cli, "_diff_pair", lambda _: (old, new))
    monkeypatch.setattr(
        filings_cli,
        "fetch_section",
        lambda _root, ref, _item: ({"item": "item_1a"}, texts[ref.accession]),
    )
    result = run_cli("filings", "diff", "ACME", "--item", "1A", "--cache-dir", tmp_path)
    assert result.code == 0
    changes = {r["change"]: r for r in result.records()}
    # Rewrapped paragraphs and page furniture are not changes.
    assert len(result.records()) == 3
    assert "very large" in changes["modified"]["new_text"]
    assert "very large" not in changes["modified"]["old_text"]
    assert changes["removed"]["old_text"].startswith("Pandemic")
    assert changes["removed"]["new_text"] is None
    assert changes["added"]["new_text"].startswith("Tariffs")
    assert changes["added"]["old_accession"] == old.accession


def test_diff_of_identical_text_is_empty():
    paragraphs = filings_cli._paragraphs(OLD_SECTION)
    assert len(paragraphs) == 3
    assert list(filings_cli._changes(paragraphs, paragraphs)) == []
