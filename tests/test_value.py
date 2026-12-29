"""Unit tests for the pure valuation primitives; expected values are derived by hand."""

from __future__ import annotations

import math

import pytest

from secstack.value import (
    bridge,
    dcf,
    epv,
    gordon,
    grid,
    nav_bridge,
    payoff,
    project,
    pv,
    reverse_dcf,
    solve,
)

approx = pytest.approx

# --- project, pv, gordon --------------------------------------------------------------------


def test_project_stages():
    assert project(100, [(0.10, 2), (-0.50, 1)]) == approx([110, 121, 60.5])


@pytest.mark.parametrize("stages", [[], [(0.1, 0)], [(-1.0, 2)], [(0.1, 1.5)]])
def test_project_rejects(stages):
    with pytest.raises(ValueError):
        project(100, stages)


def test_pv_year_end_and_mid_year():
    assert pv([110, 121], 0.10) == approx(200)
    assert pv([110, 121], 0.10, mid_year=True) == approx(200 * math.sqrt(1.1))
    assert pv([], 0.10) == 0


def test_gordon():
    assert gordon(100, growth=0.02, rate=0.10) == approx(1275)
    assert gordon(100, growth=-0.05, rate=0.10) == approx(95 / 0.15)


@pytest.mark.parametrize("rate", [0.03, 0.02])
def test_gordon_requires_rate_above_growth(rate):
    with pytest.raises(ValueError, match="must exceed growth"):
        gordon(100, growth=0.03, rate=rate)


# --- bridge ---------------------------------------------------------------------------------


def test_bridge_signed_claims_override_net_claims():
    result = bridge(
        1000,
        shares=100,
        net_claims=999,
        claims=[{"label": "debt", "amount": 300}, {"label": "cash", "amount": -100}],
        price=4,
    )
    assert result["total_net_claims"] == approx(200)
    assert result["equity_value"] == approx(800)
    assert result["per_share"] == approx(8)
    assert result["upside_fraction"] == approx(1.0)


def test_bridge_treasury_stock_dilution_is_self_consistent():
    options = [{"count": 10, "strike": 5}, {"count": 50, "strike": 500}]
    result = bridge(1000, shares=100, options=options)
    # If-exercised value is (1000 + 10 * 5) / 110; the 500-strike tranche stays out.
    assert result["per_share"] == approx(1050 / 110)
    assert result["option_dilution_shares"] == approx(10 * (1 - 5 / result["per_share"]))
    assert result["per_share"] * result["diluted_shares"] == approx(1000)


def test_bridge_dilutes_at_market_price_when_equity_is_negative():
    result = bridge(100, shares=100, net_claims=300, options=[{"count": 10, "strike": 5}], price=10)
    assert result["diluted_shares"] == approx(105)
    assert result["per_share"] == approx(-200 / 105)


def test_bridge_proportionate_ownership_scales_ev_only():
    result = bridge(1000, shares=100, net_claims=100, proportionate_ownership=0.8325)
    assert result["attributable_ev"] == approx(832.5)
    assert result["equity_value"] == approx(732.5)


@pytest.mark.parametrize(
    "bad",
    [
        {"shares": 0},
        {"shares": 10, "proportionate_ownership": 0},
        {"shares": 10, "proportionate_ownership": 83.25},
        {"shares": 10, "claims": [{"label": "debt"}]},
        {"shares": 10, "price": -1},
    ],
)
def test_bridge_rejects(bad):
    with pytest.raises(ValueError):
        bridge(1000, **bad)


# --- dcf ------------------------------------------------------------------------------------


def test_dcf_explicit_negative_to_positive():
    result = dcf(
        [-20, 10, 45, 80], wacc=0.10, terminal_growth=0.02, shares=10, net_claims=50, price=50
    )
    explicit = -20 / 1.1 + 10 / 1.21 + 45 / 1.331 + 80 / 1.4641
    terminal = 80 * 1.02 / 0.08 / 1.4641
    assert result["pv_explicit"] == approx(explicit)
    assert result["pv_terminal"] == approx(terminal)
    assert result["per_share"] == approx((explicit + terminal - 50) / 10)
    assert result["terminal_share_fraction"] == approx(terminal / (explicit + terminal))
    assert result["warnings"] == ["high_terminal_share"]


def test_dcf_steady_growth_stages_equal_single_perpetuity():
    flows = project(100, [(0.02, 5), (0.02, 5)])
    result = dcf(flows, wacc=0.10, terminal_growth=0.02, shares=10)
    assert result["ev"] == approx(100 * 1.02 / 0.08)
    assert result["warnings"] == []


def test_dcf_exit_multiple():
    result = dcf([100, 100], wacc=0.10, exit_multiple=5, shares=10)
    assert result["terminal_value"] == approx(500)
    assert result["ev"] == approx(100 / 1.1 + 600 / 1.21)
    assert "high_terminal_share" not in result["warnings"]


def test_dcf_mid_year_shifts_gordon_but_not_exit_multiple():
    end = dcf([100, 100], wacc=0.10, terminal_growth=0.02, shares=10)
    mid = dcf([100, 100], wacc=0.10, terminal_growth=0.02, shares=10, mid_year=True)
    assert mid["ev"] == approx(end["ev"] * math.sqrt(1.1))
    sale = dcf([100, 100], wacc=0.10, exit_multiple=5, shares=10, mid_year=True)
    assert sale["pv_terminal"] == approx(500 / 1.21)


def test_dcf_warns_on_nonpositive_terminal_flow():
    result = dcf([10, -5], wacc=0.10, terminal_growth=0.02, shares=10)
    assert result["terminal_share_fraction"] is None
    assert result["warnings"] == ["nonpositive_terminal_flow", "nonpositive_equity_value"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"wacc": 0.1},
        {"wacc": 0.1, "terminal_growth": 0.02, "exit_multiple": 5},
        {"wacc": 10, "terminal_growth": 0.02},
        {"wacc": 0.1, "terminal_growth": 0.1},
    ],
)
def test_dcf_rejects(kwargs):
    with pytest.raises(ValueError):
        dcf([100], shares=10, **kwargs)


# --- reverse_dcf ----------------------------------------------------------------------------


@pytest.mark.parametrize("mid_year", [False, True])
@pytest.mark.parametrize("growth", [-0.15, 0.0, 0.12, 0.45])
def test_reverse_dcf_round_trip(growth, mid_year):
    common = {
        "wacc": 0.10,
        "terminal_growth": 0.025,
        "shares": 50,
        "claims": [{"label": "net cash", "amount": -200}],
        "mid_year": mid_year,
    }
    price = dcf(project(100, [(growth, 7)]), **common)["per_share"]
    result = reverse_dcf(100, years=7, price=price, **common)
    assert result["implied_growth_fraction"] == approx(growth, abs=1e-8)
    assert result["residual_per_share"] == approx(0, abs=1e-6)


def test_reverse_dcf_round_trips_options_and_ownership():
    common = {
        "wacc": 0.10,
        "terminal_growth": 0.02,
        "shares": 50,
        "net_claims": 100,
        "options": [{"count": 5, "strike": 10}, {"count": 5, "strike": 1e6}],
        "proportionate_ownership": 0.8,
    }
    price = dcf(project(100, [(0.12, 7)]), **common)["per_share"]
    result = reverse_dcf(100, years=7, price=price, **common)
    assert result["implied_growth_fraction"] == approx(0.12, abs=1e-8)
    assert result["inputs"]["options"] == common["options"]
    assert result["inputs"]["proportionate_ownership"] == 0.8


@pytest.mark.parametrize(("base", "price"), [(100, 1e12), (100, 0.001), (0, 20), (-10, 20)])
def test_reverse_dcf_no_solution(base, price):
    with pytest.raises(ValueError, match=r"^no_solution:"):
        reverse_dcf(base, years=5, wacc=0.10, terminal_growth=0.02, shares=10, price=price)


# --- epv ------------------------------------------------------------------------------------


def test_epv_without_adjustments():
    result = epv(100, tax_rate=0.25, wacc=0.10, shares=10, net_claims=50)
    assert result["normalized_earnings"] == approx(75)
    assert result["per_share"] == approx(70)
    assert result["warnings"] == []


def test_epv_preserves_depreciation_tax_shield():
    result = epv(100, tax_rate=0.25, wacc=0.10, shares=10, da=30, maint_capex=20)
    # Equals taxed EBITDA plus the D&A shield less capex; taxing EBITDA alone would give 77.5.
    assert result["normalized_earnings"] == approx(130 * 0.75 + 30 * 0.25 - 20)
    assert result["ev"] == approx(850)


@pytest.mark.parametrize("partial", [{"da": 30}, {"maint_capex": 20}])
def test_epv_requires_both_adjustments(partial):
    with pytest.raises(ValueError, match="both da and maint_capex"):
        epv(100, tax_rate=0.25, wacc=0.10, shares=10, **partial)


def test_epv_negative_ebit_warns():
    result = epv(-10, tax_rate=0.25, wacc=0.10, shares=10)
    assert result["warnings"] == ["nonpositive_operating_earnings", "nonpositive_equity_value"]


# --- payoff and nav_bridge ------------------------------------------------------------------


def test_payoff():
    result = payoff(
        [
            {"name": "bull", "prob": 0.3, "value": 200, "years": 2},
            {"name": "base", "prob": 0.5, "value": 120},
            {"name": "bear", "prob": 0.2, "value": 50, "years": 0.5},
        ],
        price=100,
    )
    assert result["expected_value"] == approx(130)
    assert result["expected_return_fraction"] == approx(0.3)
    assert result["worst_case_name"] == "bear"
    assert result["upside_downside_ratio"] == approx(0.4 / 0.1)
    annualized = [s["annualized_return_fraction"] for s in result["scenarios"]]
    assert annualized == [approx(math.sqrt(2) - 1), None, approx(-0.75)]


def test_payoff_rejects_probabilities_not_summing_to_one():
    with pytest.raises(ValueError, match=r"sum to 1\.0"):
        payoff([{"name": "only", "prob": 0.9, "value": 1}], price=1)


def test_nav_bridge():
    result = nav_bridge(
        [
            {"label": "cash", "book_value": 100},
            {"label": "inventory", "book_value": 200, "realization_fraction": 0.5},
        ],
        [{"label": "debt", "amount": 60}],
        shares=10,
        burn_to_realization=20,
        deductions=[{"label": "governance", "amount": 10}, {"amount": 5}],
        price=7,
    )
    assert result["total_deductions"] == approx(15)
    assert result["deductions"][1] == {"label": "deductions_2", "amount": 5}
    assert result["book_nav"] == approx(240)
    assert result["total_realizable_assets"] == approx(200)
    assert result["realizable_nav"] == approx(200 - 60 - 20 - 15)
    assert result["per_share"] == approx(10.5)
    assert result["upside_fraction"] == approx(0.5)


def test_nav_bridge_optional_items_and_signs():
    assets = [{"book_value": 100}]
    assert nav_bridge(assets, shares=10)["per_share"] == approx(10)
    for name in ("liabilities", "deductions"):
        with pytest.raises(ValueError, match=name):
            nav_bridge(assets, shares=10, **{name: [{"amount": -1}]})


# --- solve and grid -------------------------------------------------------------------------


def test_solve_finds_root():
    assert solve(lambda x: x * x, 2, (0, 10)) == approx(math.sqrt(2), abs=1e-6)
    assert solve(lambda x: -x, -3, (0, 10)) == approx(3)
    assert solve(lambda x: x, 0, (0, 1)) == 0


@pytest.mark.parametrize("fn", [lambda x: x * x + 1, lambda x: -1 if x < 0.3 else 1])
def test_solve_reports_no_solution(fn):
    with pytest.raises(ValueError, match=r"^no_solution:"):
        solve(fn, 0, (-1, 1))


def test_grid_order_and_values():
    axes = {"wacc": [0.08, 0.10], "terminal_growth": [0.01, 0.02, 0.03]}
    rows = grid(dcf, axes, fcff=[100], shares=10)
    assert [(r["wacc"], r["terminal_growth"]) for r in rows] == [
        (w, g) for w in axes["wacc"] for g in axes["terminal_growth"]
    ]
    for row in rows:
        assert row["ev"] == approx(100 / (row["wacc"] - row["terminal_growth"]))


def test_grid_errors_name_the_failing_point():
    with pytest.raises(ValueError, match=r"at \{'wacc': 0\.01\}"):
        grid(dcf, {"wacc": [0.1, 0.01]}, fcff=[100], terminal_growth=0.02, shares=10)


@pytest.mark.parametrize("axes", [{}, {"wacc": []}, {"wacc": "0.1"}, {"shares": [1]}])
def test_grid_rejects_bad_axes(axes):
    with pytest.raises(ValueError):
        grid(dcf, axes, shares=10)
