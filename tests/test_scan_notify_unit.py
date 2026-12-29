"""Offline tests for screens, insider signals, and Discord delivery."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from secstack.core import CliError, RunTracker
from secstack.notify import discord
from secstack.scan import insiders, screen

# --- screens.json ---------------------------------------------------------------------------

CONFIG = screen.load_screens()
SCREENS = {s["id"]: s for s in CONFIG["screens"]}
PERCENT_FIELDS = {"pctheldinsider", "pctheldinst", "short_percentage_of_float.value"}


def test_screens_schema():
    assert len(SCREENS) == len(CONFIG["screens"])
    assert 0 < CONFIG["universe"]["market_cap_min"] < CONFIG["universe"]["market_cap_max"]
    for item in SCREENS.values():
        assert item["name"] and item["description"] and item["filters"]
        assert isinstance(item["sort"]["asc"], bool)
        # yfinance validates every field name and operator locally.
        screen._build_query(item, screen.Universe(1e6, 1e9), CONFIG["universe"]["region"])


def test_ownership_thresholds_are_percentage_points():
    rules = [r for s in SCREENS.values() for r in s["filters"] if r["field"] in PERCENT_FIELDS]
    assert {r["field"] for r in rules} == PERCENT_FIELDS
    assert all(r["value"] >= 1 for r in rules)


def test_52_week_proximity_is_filtered_locally():
    # Yahoo's lastclose52week* fields are absolute prices, so they cannot express proximity.
    fields = {r["field"] for s in SCREENS.values() for r in s["filters"]}
    assert not [f for f in fields if f.startswith("lastclose52week")]

    def passes(screen_id, price):
        prices = {"regularMarketPrice": price, "fiftyTwoWeekLow": 10, "fiftyTwoWeekHigh": 100}
        return screen.passes_local_filter(prices, SCREENS[screen_id]["local_filter"])

    assert [passes("near-52wk-low", p) for p in (10, 11.5, 11.6)] == [True, True, False]
    assert [passes("fallen-from-grace", p) for p in (39, 40, 60, 61)] == [False, True, True, False]
    rules = SCREENS["near-52wk-low"]["local_filter"]
    assert not screen.passes_local_filter({"regularMarketPrice": 10}, rules)


@pytest.mark.parametrize(
    "rule",
    [
        {"field": "price_to_low_52w", "op": "between", "value": 1},
        {"field": "beta", "op": "lte", "value": "low"},
        {"field": "beta", "op": "btwn", "value": [1]},
        {"field": "price_to_low_52w", "op": "lte"},
    ],
)
def test_load_screens_rejects_bad_local_filter(tmp_path, rule):
    path = tmp_path / "screens.json"
    path.write_text(json.dumps({"screens": [{"id": "x", "local_filter": [rule]}]}))
    with pytest.raises(CliError) as err:
        screen.load_screens(str(path))
    assert (err.value.code, err.value.exit_code) == ("invalid_screens_file", 2)


# --- market-cap universe and scan screen ----------------------------------------------------


def _universe_args(**overrides):
    return SimpleNamespace(
        **{"min_mcap": None, "max_mcap": None, "no_mcap_filter": False, **overrides}
    )


def test_default_bounds_apply_only_to_presets():
    assert not screen.resolve_universe(_universe_args()).active
    assert screen.resolve_universe(_universe_args(min_mcap=5)) == screen.Universe(5, None)
    preset = SCREENS["insider-heavy"]
    assert screen.resolve_universe(_universe_args(), CONFIG, preset) == screen.Universe(5e7, 1e10)
    unfiltered = _universe_args(no_mcap_filter=True)
    assert not screen.resolve_universe(unfiltered, CONFIG, preset).active


def test_unfiltered_market_cap_filter_never_calls_yahoo(monkeypatch, tmp_path):
    monkeypatch.setattr("yfinance.Ticker", lambda _: pytest.fail("Yahoo was called"))
    market = screen.MarketDataCache(tmp_path)
    rows = [{"ticker": "ACME"}, {"ticker": None}]
    tracker = RunTracker()
    kept = screen.filter_by_market_cap(rows, screen.Universe(), market, tracker)
    assert [row["market_cap"] for row in kept] == [None, None]
    assert not tracker.warnings


INFO = {
    "enterpriseValue": 900,
    "enterpriseToEbitda": 6.5,
    "enterpriseToRevenue": 1.5,
    "grossMargins": 0.4,
    "operatingMargins": 0.2,
    "returnOnEquity": 0.15,
    "returnOnAssets": 0.08,
    "totalCash": 50,
    "totalDebt": 75,
    "freeCashflow": -10,
    "beta": 1.1,
}


@pytest.fixture
def yahoo(monkeypatch):
    """Serve three quotes whose EV/EBITDA is 6.5, 13, and 19.5; log queries and lookups."""
    log = SimpleNamespace(queries=[], lookups=[])
    symbols = ["AAA", "BBB", "CCC"]

    def run(query, *, size, offset, **sort):
        log.queries.append((query.to_dict(), sort))
        quotes = [{"symbol": s, "regularMarketPrice": 10, "trailingPE": 9} for s in symbols]
        return {"quotes": quotes[offset : offset + size], "total": len(symbols)}

    def ticker(symbol):
        log.lookups.append(symbol)
        multiple = INFO["enterpriseToEbitda"] * (symbols.index(symbol) + 1)
        return SimpleNamespace(info={**INFO, "enterpriseToEbitda": multiple})

    monkeypatch.setattr("yfinance.screen", run)
    monkeypatch.setattr("yfinance.Ticker", ticker)
    return log


def test_ad_hoc_screen(run_cli, yahoo):
    result = run_cli(
        *("scan", "screen", "--sort", "beta:asc"),
        *("--filter", "pctheldinsider:gte:15", "--filter", "beta:btwn:0.5,1.2"),
        *("--filter", "sector:eq:Technology"),
    )
    assert (result.code, result.err) == (0, "")
    ((query, sort),) = yahoo.queries
    assert query["operands"] == [
        {"operator": "EQ", "operands": ["region", "us"]},
        {"operator": "GTE", "operands": ["pctheldinsider", 15.0]},
        {"operator": "BTWN", "operands": ["beta", 0.5, 1.2]},
        {"operator": "EQ", "operands": ["sector", "Technology"]},
    ]
    assert sort == {"sortField": "beta", "sortAsc": True}
    hit = result.records()[0]
    assert (hit["screen"], hit["rank"], hit["ticker"]) == ("ad-hoc", 1, "AAA")
    expected = {
        "enterprise_value": 900,
        "ev_to_ebitda": 6.5,
        "ev_to_revenue": 1.5,
        "gross_margin_fraction": 0.4,
        "operating_margin_fraction": 0.2,
        "roe_fraction": 0.15,
        "roa_fraction": 0.08,
        "total_cash": 50,
        "total_debt": 75,
        "free_cashflow": -10,
    }
    assert {key: hit[key] for key in expected} == expected


def test_filter_and_sort_refine_a_preset(run_cli, yahoo):
    argv = ("scan", "screen", "insider-heavy", "--filter", "beta:lt:1", "--sort", "beta")
    assert run_cli(*argv).code == 0
    ((query, sort),) = yahoo.queries
    rules = {(rule["operator"], *rule["operands"]) for rule in query["operands"]}
    assert ("GTE", "pctheldinsider", 15) in rules
    assert ("LT", "beta", 1) in rules
    assert ("GTE", "intradaymarketcap", 5e7) in rules
    assert sort == {"sortField": "beta", "sortAsc": False}


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        ((), "missing_screen"),
        (("--filter", "beta:1"), "invalid_filter"),
        (("--filter", "beta:near:1"), "invalid_filter"),
        (("--filter", "beta:gt:high"), "invalid_filter"),
        (("--filter", "beta:btwn:1"), "invalid_filter"),
        (("--filter", "beta:eq:high"), "invalid_filter"),
        (("--filter", "sector:eq:Tech"), "invalid_filter"),
        (("--filter", "pctheldinsiders:gt:1"), "unknown_screen_field"),
        (("--sort", "beta:up"), "invalid_sort"),
    ],
)
def test_ad_hoc_screen_usage_errors(run_cli, yahoo, argv, code):
    result = run_cli("scan", "screen", *argv)
    assert (result.code, yahoo.queries) == (2, [])
    (diagnostic,) = result.diagnostics()
    assert diagnostic["code"] == code
    if code == "unknown_screen_field":
        assert "pctheldinsider" in diagnostic["candidates"]


@pytest.mark.parametrize(
    ("rule", "tickers"),
    [
        ({"field": "ev_to_ebitda", "op": "lte", "value": 13}, ["AAA", "BBB"]),
        ({"field": "enterpriseToEbitda", "op": "btwn", "value": [10, 15]}, ["BBB"]),
        ({"field": "free_cashflow", "op": "lt", "value": 0}, ["AAA", "BBB", "CCC"]),
        ({"field": "trailing_pe", "op": "gt", "value": 10}, []),
    ],
)
def test_local_filter_accepts_any_numeric_field(run_cli, yahoo, tmp_path, rule, tickers):
    path = tmp_path / "screens.json"
    path.write_text(json.dumps({"screens": [{"id": "x", "local_filter": [rule]}]}))
    result = run_cli("scan", "screen", "x", "--screens-file", path)
    assert (result.code, result.err) == (0, "")
    assert [r["ticker"] for r in result.records()] == tickers
    # Snapshots are fetched once each, and only when a rule or a result needs them.
    expected = [] if rule["field"] == "trailing_pe" else ["AAA", "BBB", "CCC"]
    assert sorted(yahoo.lookups) == expected


def test_local_filter_discloses_unknown_fields_and_spent_budget(
    run_cli, yahoo, tmp_path, monkeypatch
):
    path = tmp_path / "screens.json"
    rule = {"field": "ev_to_ebitdaa", "op": "lte", "value": 13}
    path.write_text(json.dumps({"screens": [{"id": "x", "local_filter": [rule]}]}))
    argv = ("scan", "screen", "x", "--screens-file", path)
    result = run_cli(*argv)
    assert (result.code, result.diagnostics()[0]["code"]) == (3, "local_filter_unresolved")
    monkeypatch.setattr(screen, "_INFO_BATCH", 1)
    monkeypatch.setattr(screen, "_MAX_INFO_LOOKUPS", 1)
    assert run_cli(*argv).diagnostics()[0]["code"] == "results_truncated"


# --- insider clusters -----------------------------------------------------------------------


def _purchase(accession, *names):
    owners = [{"name": name, "cik": None, "role": None} for name in names]
    row = dict.fromkeys(("role", "price", "value", "market_cap", "signal", "source", "trade_date"))
    return {
        **row,
        "cik": "0000000001",
        "ticker": "ACME",
        "company": "Acme",
        "insider": " / ".join(names),
        "reporting_owners": owners,
        "shares": 10,
        "filed": "2024-01-02",
        "accession": accession,
    }


@pytest.mark.parametrize(
    ("rows", "same"),
    [
        ([_purchase("a", "Fund LP", "Fund GP"), _purchase("a", "Fund LP", "Fund GP")], True),
        ([_purchase("a", "Fund LP", "Fund GP"), _purchase("b", "Jane Roe")], False),
        ([_purchase("a", "Jane Roe"), _purchase("b", "John Roe")], False),
    ],
)
def test_cluster_same_accession_is_structural(rows, same):
    (cluster,) = insiders.detect_clusters(rows)
    assert cluster["same_accession"] is same
    names = {owner["name"] for row in rows for owner in row["reporting_owners"]}
    assert {owner["name"] for owner in cluster["owners"]} == names
    (embed,) = discord.build_embeds([cluster])
    notes = [f["value"] for f in embed["fields"] if f["name"] == "Note"]
    assert notes == (["Joint filing (single accession)"] if same else [])


# --- insider z-scores -----------------------------------------------------------------------


@pytest.fixture
def closes() -> pd.Series:
    steps = np.random.default_rng(7).normal(0, 0.01, 330)
    index = pd.bdate_range("2023-01-02", periods=330)
    return pd.Series(100 * np.exp(np.cumsum(steps)), index=index)


def test_move_context_matches_definition(closes):
    context = insiders.move_context(closes, closes.index[-1].date().isoformat())
    prices = closes.to_numpy()
    returns = prices[22:] / prices[:-22] - 1
    baseline = returns[:-1][-252:]
    assert context["return_22d_fraction"] == pytest.approx(returns[-1])
    assert context["zscore"] == pytest.approx(
        (returns[-1] - baseline.mean()) / baseline.std(ddof=1)
    )
    assert context["baseline_observations"] == 252


def test_move_context_ignores_later_prices(closes):
    trade = closes.index[250]
    crashed = closes.copy()
    crashed.iloc[251:] *= 0.1
    expected = insiders.move_context(closes.iloc[:251], trade.date().isoformat())
    assert expected is not None
    assert insiders.move_context(crashed, trade.date().isoformat()) == expected


def test_move_context_needs_fresh_and_sufficient_history(closes):
    stale = closes.index[-1] + timedelta(days=8)
    assert insiders.move_context(closes, stale.date().isoformat()) is None
    assert insiders.move_context(closes.iloc[:50], closes.index[49].date().isoformat()) is None


def test_tag_move_context_scores_each_trade_on_its_own_date(monkeypatch, closes):
    history = closes.copy()
    history.iloc[251:] *= 0.5
    frame = pd.DataFrame({"Close": history.tz_localize("America/New_York")})
    monkeypatch.setattr(
        "yfinance.Ticker", lambda _: SimpleNamespace(history=lambda **_: frame.copy())
    )
    days = [closes.index[i].date().isoformat() for i in (250, 252)]
    rows = [{"ticker": "ACME", "trade_date": day} for day in days]
    insiders.tag_move_context(rows, 2.5, RunTracker())
    before = insiders.move_context(closes, days[0])
    assert rows[0]["zscore"] == pytest.approx(before["zscore"])
    assert rows[1]["zscore"] < -2.5
    assert [row["signal"] for row in rows] == ["normal", "dip"]


@pytest.mark.parametrize(
    ("zscore", "signal"),
    [(None, None), (1.5, "rip"), (-1.5, "dip"), (1.49, "normal"), (0, "normal")],
)
def test_classify_signal(zscore, signal):
    assert insiders.classify_signal(zscore, 1.5) == signal


# --- notify discord -------------------------------------------------------------------------

WEBHOOK = "https://discord.test/api/webhooks/1/secret-token"


def _cluster(cik: int, *, filed="2024-01-02", transactions=1):
    trade = {"insider": "Jane Roe", "role": "CEO", "shares": 1000, "price": 12.5}
    return {
        "kind": "insider_cluster",
        "ticker": f"T{cik}",
        "cik": str(cik),
        "company": f"Company {cik}",
        "filed": filed,
        "num_owners": 2,
        "transactions": [trade] * transactions,
        "source": {"url": f"https://sec.test/{cik}"},
    }


def _jsonl(*records) -> str:
    return "\n".join(json.dumps(r) for r in records)


def _assert_within_limits(payload):
    embeds = payload["embeds"]
    assert 1 <= len(embeds) <= 10
    total = 0
    for embed in embeds:
        fields = embed["fields"]
        assert len(fields) <= 25
        assert all(1 <= len(f["name"]) <= 256 and 1 <= len(f["value"]) <= 1024 for f in fields)
        assert len(embed["title"]) <= 256
        assert len(embed.get("description", "")) <= 4096
        total += len(embed["title"]) + len(embed.get("description", ""))
        total += sum(len(f["name"]) + len(f["value"]) for f in fields)
    assert total <= 6000


class _Response:
    """Minimal requests.Response stand-in."""

    def __init__(self, status, *, headers=None, body=None):
        self.status_code = status
        self.headers = headers or {}
        self.text = json.dumps(body)
        self._body = body

    def json(self):
        """Return the decoded body."""
        return self._body


@pytest.fixture
def webhook(monkeypatch):
    """Configure a webhook whose responses are scripted; return posts and sleeps."""
    log = SimpleNamespace(posts=[], sleeps=[], responses=[])

    def post(url, *, json, timeout):
        assert url == WEBHOOK
        log.posts.append(json)
        return log.responses.pop(0) if log.responses else _Response(204)

    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    monkeypatch.setattr("requests.post", post)
    monkeypatch.setattr(discord.time, "sleep", log.sleeps.append)
    return log


def test_discord_only_new_dry_run(run_cli, webhook):
    stdin = _jsonl(_cluster(1, filed="2024-01-01"), _cluster(2), _cluster(3))
    result = run_cli("notify", "discord", "-", "--only-new", "--dry-run", stdin=stdin)
    assert result.code == 0
    (record,) = result.records()
    assert record["kind"] == "discord_payload"
    assert [e["url"] for e in record["payload"]["embeds"]] == [
        "https://sec.test/2",
        "https://sec.test/3",
    ]
    assert webhook.posts == []


def test_discord_dry_run_needs_no_webhook(run_cli, tmp_path):
    path = tmp_path / "records.jsonl"
    path.write_text(_jsonl(_cluster(1)), encoding="utf-8")
    assert run_cli("notify", "discord", path, "--dry-run").code == 0


@pytest.mark.parametrize("url", [None, "", "http://insecure.test"])
def test_discord_missing_webhook_is_usage_error(run_cli, monkeypatch, url):
    if url is not None:
        monkeypatch.setenv("DISCORD_WEBHOOK_URL", url)
    result = run_cli("notify", "discord", "-", stdin=_jsonl(_cluster(1)))
    assert result.code == 2
    assert result.out == ""
    assert result.diagnostics()[0]["code"] == "missing_discord_webhook"


@pytest.mark.parametrize(("count", "transactions"), [(23, 1), (5, 60), (1, 500)])
def test_discord_payloads_respect_limits(count, transactions):
    records = [_cluster(i, transactions=transactions) for i in range(count)]
    payloads = discord.build_payloads(discord.build_embeds(records))
    for payload in payloads:
        _assert_within_limits(payload)
    urls = [e["url"] for p in payloads for e in p["embeds"]]
    assert urls == [f"https://sec.test/{i}" for i in range(count)]


def test_discord_limit_embed_truncates_everything():
    fields = [{"name": "n" * 300, "value": "v" * 2000, "inline": True}] * 40
    big = discord.limit_embed({"title": "t" * 300, "description": "d" * 5000, "fields": fields})
    _assert_within_limits({"embeds": [big]})
    small = discord.limit_embed({"title": "t", "fields": [{"name": "n", "value": "v"}] * 40})
    assert len(small["fields"]) == 25


def test_discord_unclustered_purchases_need_a_signal():
    def purchase(cik, signal):
        return {"kind": "insider_purchase", "cik": str(cik), "ticker": f"T{cik}", "signal": signal}

    records = [_cluster(1), purchase(1, "dip"), purchase(2, "dip"), purchase(3, "normal")]
    assert len(discord.build_embeds(records)) == 2
    assert len(discord.build_embeds(records, all_purchases=True)) == 4


def test_discord_429_honors_retry_after(run_cli, webhook):
    webhook.responses = [
        _Response(429, headers={"Retry-After": "2.5"}),
        _Response(429, body={"retry_after": 0.75}),
        _Response(204),
    ]
    result = run_cli("notify", "discord", "-", stdin=_jsonl(_cluster(1)))
    assert result.code == 0
    assert webhook.sleeps == [2.5, 0.75]
    assert len(webhook.posts) == 3
    assert result.records()[0]["http_status"] == 204


def test_discord_failures_are_structured_and_hide_the_webhook(run_cli, webhook):
    webhook.responses = [_Response(429, headers={"Retry-After": "1"}) for _ in range(4)]
    limited = run_cli("notify", "discord", "-", stdin=_jsonl(_cluster(1)))
    assert limited.code == 1
    assert len(webhook.posts) == 4 and webhook.sleeps == [1, 1, 1]
    (diagnostic,) = limited.diagnostics()
    assert (diagnostic["code"], diagnostic["retryable"]) == ("discord_http_429", True)
    assert "secret-token" not in limited.err

    webhook.responses = [_Response(204), _Response(400, body={"message": "bad"})]
    partial = run_cli("notify", "discord", "-", stdin=_jsonl(*map(_cluster, range(25))))
    assert partial.code == 3
    assert len(partial.records()) == 1
    assert partial.diagnostics()[0]["code"] == "discord_http_400"
