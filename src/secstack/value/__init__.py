"""Pure, composable valuation primitives.

Every function is stdlib-only math: no I/O, network, printing, or process exits. Invalid inputs
raise ``ValueError``; results are floats or JSON-ready dicts with unrounded numbers.

Conventions:
    * Rates are decimal fractions (``0.10`` is 10%).
    * Monetary amounts and share counts must share one scale (e.g. both in millions).
    * Claims are signed: positive amounts are senior to common equity and are deducted from EV;
      negative amounts are cash or non-operating assets and are added.
    * ``proportionate_ownership`` scales EV only. State claims on an attributable basis.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Sequence
from typing import Any

__all__ = [
    "bridge",
    "dcf",
    "epv",
    "gordon",
    "grid",
    "nav_bridge",
    "payoff",
    "project",
    "pv",
    "reverse_dcf",
    "solve",
]

_PROBABILITY_TOLERANCE = 1e-6
_HIGH_TERMINAL_SHARE = 0.75


# --- validation -------------------------------------------------------------------------------


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {value!r}")
    try:
        out = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} is too large") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return out


def _positive(value: Any, name: str) -> float:
    out = _number(value, name)
    if out <= 0:
        raise ValueError(f"{name} must be > 0, got {out}")
    return out


def _non_negative(value: Any, name: str) -> float:
    out = _number(value, name)
    if out < 0:
        raise ValueError(f"{name} must be >= 0, got {out}")
    return out


def _above_minus_one(value: Any, name: str) -> float:
    out = _number(value, name)
    if out <= -1:
        raise ValueError(f"{name} must be > -1 (-100%), got {out}")
    return out


def _unit_fraction(value: Any, name: str) -> float:
    out = _number(value, name)
    if not 0 <= out <= 1:
        raise ValueError(f"{name} must be a decimal fraction between 0 and 1, got {out}")
    return out


def _discount_rate(value: Any, name: str = "wacc") -> float:
    out = _number(value, name)
    if not 0 < out < 1:
        raise ValueError(f"{name} must be a decimal fraction between 0 and 1 (0.10), got {out}")
    return out


def _ownership(value: Any) -> float:
    out = _unit_fraction(value, "proportionate_ownership")
    if out == 0:
        raise ValueError("proportionate_ownership must be > 0")
    return out


def _year_count(value: Any, name: str = "years") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be an integer >= 1, got {value!r}")
    return value


def _field(item: Any, key: str, where: str) -> Any:
    if not isinstance(item, dict):
        raise ValueError(f"{where} must be an object, got {item!r}")
    if item.get(key) is None:
        raise ValueError(f"{where} is missing {key!r}")
    return item[key]


def _line_items(
    items: Sequence[dict[str, Any]] | None,
    name: str,
    check: Callable[[Any, str], float] = _non_negative,
) -> list[dict[str, Any]]:
    """Validate ``{"label"?, "amount"}`` items, numbering any without a label."""
    out = []
    for i, item in enumerate(items or []):
        where = f"{name}[{i}]"
        amount = check(_field(item, "amount", where), f"{where}.amount")
        out.append({"label": str(item.get("label") or f"{name}_{i + 1}"), "amount": amount})
    return out


def _normalize_options(options: Sequence[dict[str, Any]] | None) -> list[dict[str, float]]:
    out = []
    for i, tranche in enumerate(options or []):
        where = f"options[{i}]"
        count = _non_negative(_field(tranche, "count", where), f"{where}.count")
        strike = _non_negative(_field(tranche, "strike", where), f"{where}.strike")
        out.append({"count": count, "strike": strike})
    return out


def _upside(per_share: float, price: float | None) -> float | None:
    return None if price is None else per_share / price - 1.0


# --- primitives -------------------------------------------------------------------------------


def project(base: float, stages: Sequence[tuple[float, int]]) -> list[float]:
    """Grow ``base`` through ``(growth, years)`` stages; the first element is year 1."""
    level = _number(base, "base")
    if not stages:
        raise ValueError("stages must contain at least one (growth, years) pair")
    flows: list[float] = []
    for i, stage in enumerate(stages):
        if not isinstance(stage, (list, tuple)) or len(stage) != 2:
            raise ValueError(f"stages[{i}] must be a (growth, years) pair, got {stage!r}")
        growth = _above_minus_one(stage[0], f"stages[{i}].growth")
        for _ in range(_year_count(stage[1], f"stages[{i}].years")):
            level *= 1.0 + growth
            if not math.isfinite(level):
                raise ValueError("projection overflowed; reduce growth or years")
            flows.append(level)
    return flows


def pv(flows: Sequence[float], rate: float, *, mid_year: bool = False) -> float:
    """Discount annual flows arriving at year ends, or at mid-year when ``mid_year``."""
    r = _above_minus_one(rate, "rate")
    shift = 0.5 if mid_year else 0.0
    try:
        return math.fsum(
            _number(flow, f"flows[{i}]") * (1.0 + r) ** -(i + 1 - shift)
            for i, flow in enumerate(flows)
        )
    except OverflowError as exc:
        raise ValueError("present value overflowed") from exc


def gordon(last_flow: float, *, growth: float, rate: float) -> float:
    """Value, as of the final flow's date, a perpetuity growing from ``last_flow``."""
    flow = _number(last_flow, "last_flow")
    g = _above_minus_one(growth, "growth")
    r = _number(rate, "rate")
    if r <= g:
        raise ValueError(f"rate ({r}) must exceed growth ({g})")
    return flow * (1.0 + g) / (r - g)


def solve(
    fn: Callable[[float], float],
    target: float,
    bounds: tuple[float, float],
    *,
    tol: float = 1e-7,
    max_iter: int = 120,
) -> float:
    """Find ``x`` in ``bounds`` where ``fn(x) == target`` using bracketed secant/bisection.

    Args:
        fn: Continuous function with one crossing of ``target`` inside ``bounds``.
        target: Desired function value.
        bounds: ``(low, high)`` search bracket.
        tol: Residual tolerance, relative to ``max(1, abs(target))``.
        max_iter: Iteration cap.

    Returns:
        The root.

    Raises:
        ValueError: With a ``no_solution:`` prefix if the bracket has no sign change, straddles
            a discontinuity, or does not converge.
    """
    goal = _number(target, "target")
    lo, hi = _number(bounds[0], "bounds[0]"), _number(bounds[1], "bounds[1]")
    if lo >= hi:
        raise ValueError(f"bounds must be increasing, got ({lo}, {hi})")
    allowed = _positive(tol, "tol") * max(1.0, abs(goal))

    def residual(x: float) -> float:
        return _number(fn(x), f"fn({x})") - goal

    f_lo, f_hi = residual(lo), residual(hi)
    if abs(f_lo) <= allowed:
        return lo
    if abs(f_hi) <= allowed:
        return hi
    if (f_lo > 0) == (f_hi > 0):
        raise ValueError(
            f"no_solution: target {goal} is not bracketed; fn({lo}) = {f_lo + goal}, "
            f"fn({hi}) = {f_hi + goal}"
        )
    # Once the bracket is at float resolution, accept only rounding-sized residuals. A larger one
    # means the sign change is a jump, not a root.
    rounding = max(allowed, 1e-9 * max(abs(f_lo), abs(f_hi)))
    bisect = False
    for _ in range(max_iter):
        width = hi - lo
        mid = lo + width / 2.0
        x = mid if bisect else lo - f_lo * (width / (f_hi - f_lo))
        if not lo < x < hi:
            x = mid
        f_x = residual(x)
        if abs(f_x) <= allowed:
            return x
        if (f_x > 0) == (f_lo > 0):
            lo, f_lo = x, f_x
        else:
            hi, f_hi = x, f_x
        if hi - lo <= 1e-15 * max(1.0, abs(lo), abs(hi)):
            best, f_best = (lo, f_lo) if abs(f_lo) < abs(f_hi) else (hi, f_hi)
            if abs(f_best) <= rounding:
                return best
            raise ValueError(f"no_solution: fn is discontinuous near {best}")
        # Force a bisection whenever the last step failed to halve the bracket.
        bisect = hi - lo > width / 2.0
    raise ValueError(f"no_solution: did not converge within {max_iter} iterations")


def grid(
    fn: Callable[..., dict[str, Any]],
    axes: dict[str, Sequence[Any]],
    **fixed: Any,
) -> list[dict[str, Any]]:
    """Evaluate ``fn`` over the Cartesian product of ``axes``; the last axis varies fastest.

    Each row holds the axis values followed by the fields returned by ``fn``.
    """
    if not axes:
        raise ValueError("axes must contain at least one axis")
    for name, values in axes.items():
        if isinstance(values, (str, bytes)) or not isinstance(values, Sequence) or not values:
            raise ValueError(f"axis {name!r} must be a non-empty list of values")
    overlap = sorted(set(axes) & set(fixed))
    if overlap:
        raise ValueError(f"inputs are both an axis and fixed: {', '.join(overlap)}")
    rows = []
    for combo in itertools.product(*axes.values()):
        point = dict(zip(axes, combo, strict=True))
        try:
            result = fn(**fixed, **point)
        except ValueError as exc:
            raise ValueError(f"{exc} (at {point})") from exc
        rows.append({**point, **result})
    return rows


# --- equity bridge ----------------------------------------------------------------------------


def _option_dilution(
    equity: float,
    shares: float,
    options: Sequence[dict[str, float]],
    market_price: float | None,
) -> float:
    """Return net new shares under the treasury stock method."""
    if market_price is not None:
        return math.fsum(
            o["count"] * (1.0 - o["strike"] / market_price)
            for o in options
            if o["strike"] < market_price
        )
    # Admit tranches from the lowest strike while they stay in the money. Exercising one with
    # strike below value keeps value above that strike, so this lands on the exact fixed point.
    proceeds, diluted = equity, shares
    for tranche in sorted(options, key=lambda o: o["strike"]):
        if tranche["strike"] >= proceeds / diluted:
            break
        proceeds += tranche["count"] * tranche["strike"]
        diluted += tranche["count"]
    # At the fixed point, net diluted shares equal equity / per-share value.
    return equity / (proceeds / diluted) - shares if diluted > shares else 0.0


def bridge(
    ev: float,
    *,
    shares: float,
    net_claims: float = 0.0,
    claims: Sequence[dict[str, Any]] | None = None,
    options: Sequence[dict[str, Any]] | None = None,
    proportionate_ownership: float = 1.0,
    price: float | None = None,
) -> dict[str, Any]:
    """Reconcile enterprise value to diluted equity value per share.

    Args:
        ev: Enterprise value of the whole (100%-owned) operation.
        shares: Basic shares outstanding.
        net_claims: Net amount senior to common; ignored when ``claims`` is provided.
        claims: Signed ``{"label", "amount"}`` items; negative amounts add to equity.
        options: ``{"count", "strike"}`` tranches, diluted by the treasury stock method at the
            implied per-share value, or at ``price`` when EV or equity is non-positive.
        proportionate_ownership: Fraction of EV attributable to this issuer.
        price: Market price, for upside.

    Returns:
        A ``kind: "bridge"`` record.
    """
    ev = _number(ev, "ev")
    basic = _positive(shares, "shares")
    ownership = _ownership(proportionate_ownership)
    market = None if price is None else _positive(price, "price")
    items = _line_items(claims, "claims", _number)
    total_claims = (
        _number(net_claims, "net_claims")
        if claims is None
        else math.fsum(c["amount"] for c in items)
    )
    attributable = ev * ownership
    equity = attributable - total_claims
    tranches = _normalize_options(options)
    if market is not None and (ev <= 0 or equity <= 0):
        dilution = _option_dilution(equity, basic, tranches, market)
    elif equity > 0:
        dilution = _option_dilution(equity, basic, tranches, None)
    else:
        dilution = 0.0
    diluted = basic + dilution
    per_share = equity / diluted
    return {
        "kind": "bridge",
        "ev": ev,
        "proportionate_ownership": ownership,
        "attributable_ev": attributable,
        "total_net_claims": total_claims,
        "claims": items,
        "basic_shares": basic,
        "option_dilution_shares": dilution,
        "diluted_shares": diluted,
        "dilution_fraction": dilution / basic,
        "equity_value": equity,
        "per_share": per_share,
        "upside_fraction": _upside(per_share, market),
    }


def _bridge_inputs(
    equity: dict[str, Any], options: Sequence[dict[str, Any]] | None, price: float | None
) -> dict[str, Any]:
    return {
        "shares": equity["basic_shares"],
        "net_claims": equity["total_net_claims"],
        "claims": equity["claims"],
        "options": _normalize_options(options),
        "proportionate_ownership": equity["proportionate_ownership"],
        "price": price,
    }


# --- models -----------------------------------------------------------------------------------


def dcf(
    fcff: Sequence[float],
    *,
    wacc: float,
    terminal_growth: float | None = None,
    exit_multiple: float | None = None,
    shares: float,
    net_claims: float = 0.0,
    claims: Sequence[dict[str, Any]] | None = None,
    options: Sequence[dict[str, Any]] | None = None,
    proportionate_ownership: float = 1.0,
    price: float | None = None,
    mid_year: bool = False,
) -> dict[str, Any]:
    """Value explicit annual FCFF plus a Gordon or exit-multiple terminal value.

    Exactly one of ``terminal_growth`` and ``exit_multiple`` (applied to final-year FCFF) is
    required. With ``mid_year``, a Gordon terminal value is discounted from mid-year like the
    flows it extends, while an exit multiple is a year-end sale.

    Returns:
        A ``kind: "valuation"`` record. ``warnings`` lists stable codes, and
        ``terminal_share_fraction`` is null when EV is non-positive.
    """
    flows = [_number(f, f"fcff[{i}]") for i, f in enumerate(fcff)]
    if not flows:
        raise ValueError("fcff must contain at least one flow")
    rate = _discount_rate(wacc)
    if (terminal_growth is None) == (exit_multiple is None):
        raise ValueError("provide exactly one of terminal_growth or exit_multiple")
    warnings: list[str] = []
    if exit_multiple is None:
        terminal = gordon(flows[-1], growth=terminal_growth, rate=rate)
        terminal_years = len(flows) - (0.5 if mid_year else 0.0)
    else:
        terminal = flows[-1] * _non_negative(exit_multiple, "exit_multiple")
        terminal_years = float(len(flows))
    if flows[-1] <= 0:
        warnings.append("nonpositive_terminal_flow")

    pv_explicit = pv(flows, rate, mid_year=mid_year)
    pv_terminal = terminal * (1.0 + rate) ** -terminal_years
    ev = pv_explicit + pv_terminal
    equity = bridge(
        ev,
        shares=shares,
        net_claims=net_claims,
        claims=claims,
        options=options,
        proportionate_ownership=proportionate_ownership,
        price=price,
    )
    terminal_share = pv_terminal / ev if ev > 0 else None
    if terminal_share is not None and terminal_share > _HIGH_TERMINAL_SHARE:
        warnings.append("high_terminal_share")
    if equity["equity_value"] <= 0:
        warnings.append("nonpositive_equity_value")
    return {
        "kind": "valuation",
        "model": "dcf",
        "ev": ev,
        "pv_explicit": pv_explicit,
        "terminal_value": terminal,
        "pv_terminal": pv_terminal,
        "terminal_share_fraction": terminal_share,
        "equity_value": equity["equity_value"],
        "diluted_shares": equity["diluted_shares"],
        "per_share": equity["per_share"],
        "upside_fraction": equity["upside_fraction"],
        "warnings": warnings,
        "inputs": {
            "fcff": flows,
            "wacc": rate,
            "terminal_growth": terminal_growth,
            "exit_multiple": exit_multiple,
            "mid_year": bool(mid_year),
            **_bridge_inputs(equity, options, price),
        },
    }


def reverse_dcf(
    base_fcff: float,
    *,
    years: int,
    wacc: float,
    terminal_growth: float,
    shares: float,
    price: float,
    net_claims: float = 0.0,
    claims: Sequence[dict[str, Any]] | None = None,
    options: Sequence[dict[str, Any]] | None = None,
    proportionate_ownership: float = 1.0,
    min_growth: float = -0.50,
    max_growth: float = 1.50,
    mid_year: bool = False,
) -> dict[str, Any]:
    """Solve the explicit-stage FCFF growth rate implied by the market ``price``.

    Raises:
        ValueError: With a ``no_solution:`` prefix if ``base_fcff`` is non-positive or no growth
            rate within ``[min_growth, max_growth]`` reproduces ``price``.
    """
    base = _number(base_fcff, "base_fcff")
    if base <= 0:
        raise ValueError(f"no_solution: base_fcff must be > 0 to imply a growth rate, got {base}")
    n_years = _year_count(years)
    market = _positive(price, "price")
    low = _above_minus_one(min_growth, "min_growth")
    high = _above_minus_one(max_growth, "max_growth")

    def value_at(growth: float) -> dict[str, Any]:
        return dcf(
            project(base, [(growth, n_years)]),
            wacc=wacc,
            terminal_growth=terminal_growth,
            shares=shares,
            net_claims=net_claims,
            claims=claims,
            options=options,
            proportionate_ownership=proportionate_ownership,
            price=market,
            mid_year=mid_year,
        )

    growth = solve(lambda g: value_at(g)["per_share"], market, (low, high), tol=1e-10)
    implied = value_at(growth)
    inputs = implied["inputs"]
    return {
        "kind": "valuation",
        "model": "reverse_dcf",
        "implied_growth_fraction": growth,
        "implied_ev": implied["ev"],
        "terminal_share_fraction": implied["terminal_share_fraction"],
        "residual_per_share": implied["per_share"] - market,
        "warnings": implied["warnings"],
        "inputs": {
            "base_fcff": base,
            "years": n_years,
            "wacc": inputs["wacc"],
            "terminal_growth": terminal_growth,
            "shares": inputs["shares"],
            "net_claims": inputs["net_claims"],
            "claims": inputs["claims"],
            "options": inputs["options"],
            "proportionate_ownership": inputs["proportionate_ownership"],
            "price": market,
            "min_growth": low,
            "max_growth": high,
            "mid_year": bool(mid_year),
        },
    }


def epv(
    ebit: float,
    *,
    tax_rate: float,
    wacc: float,
    shares: float,
    da: float | None = None,
    maint_capex: float | None = None,
    net_claims: float = 0.0,
    claims: Sequence[dict[str, Any]] | None = None,
    options: Sequence[dict[str, Any]] | None = None,
    proportionate_ownership: float = 1.0,
    price: float | None = None,
) -> dict[str, Any]:
    """Capitalize normalized no-growth operating earnings at ``wacc``.

    ``ebit`` is after D&A, so taxing it before adding back ``da`` keeps the depreciation tax
    shield: ``ebit * (1 - tax_rate) + da - maint_capex``. Pass both adjustments or neither;
    ``maint_capex`` is a positive outflow.
    """
    operating = _number(ebit, "ebit")
    tax = _unit_fraction(tax_rate, "tax_rate")
    rate = _discount_rate(wacc)
    if (da is None) != (maint_capex is None):
        raise ValueError("provide both da and maint_capex, or neither")
    nopat = operating * (1.0 - tax)
    earnings = nopat
    if da is not None:
        earnings += _non_negative(da, "da") - _non_negative(maint_capex, "maint_capex")
    ev = earnings / rate
    equity = bridge(
        ev,
        shares=shares,
        net_claims=net_claims,
        claims=claims,
        options=options,
        proportionate_ownership=proportionate_ownership,
        price=price,
    )
    warnings = []
    if earnings <= 0:
        warnings.append("nonpositive_operating_earnings")
    if equity["equity_value"] <= 0:
        warnings.append("nonpositive_equity_value")
    return {
        "kind": "valuation",
        "model": "epv",
        "nopat": nopat,
        "normalized_earnings": earnings,
        "ev": ev,
        "equity_value": equity["equity_value"],
        "diluted_shares": equity["diluted_shares"],
        "per_share": equity["per_share"],
        "upside_fraction": equity["upside_fraction"],
        "warnings": warnings,
        "inputs": {
            "ebit": operating,
            "tax_rate": tax,
            "wacc": rate,
            "da": da,
            "maint_capex": maint_capex,
            **_bridge_inputs(equity, options, price),
        },
    }


def payoff(scenarios: Sequence[dict[str, Any]], *, price: float) -> dict[str, Any]:
    """Probability-weight per-share scenario values against ``price``.

    Args:
        scenarios: ``{"name", "prob", "value", "years"?}`` items whose probabilities sum to 1.
        price: Current price per share.

    Returns:
        A ``kind: "payoff"`` record. ``worst_case_return_fraction`` covers scenarios with
        non-zero probability. ``upside_downside_ratio`` is probability-weighted gains over
        probability-weighted losses, or null when no scenario loses money.
    """
    market = _positive(price, "price")
    if not scenarios:
        raise ValueError("scenarios must contain at least one scenario")
    rows = []
    for i, scenario in enumerate(scenarios):
        where = f"scenarios[{i}]"
        prob = _unit_fraction(_field(scenario, "prob", where), f"{where}.prob")
        value = _non_negative(_field(scenario, "value", where), f"{where}.value")
        years = scenario.get("years")
        annualized = None
        if years is not None:
            years = _positive(years, f"{where}.years")
            try:
                annualized = (value / market) ** (1.0 / years) - 1.0
            except OverflowError as exc:
                raise ValueError(f"{where}.years is too short to annualize") from exc
        rows.append(
            {
                "name": str(_field(scenario, "name", where)),
                "prob": prob,
                "value": value,
                "years": years,
                "return_fraction": value / market - 1.0,
                "annualized_return_fraction": annualized,
            }
        )
    total = math.fsum(r["prob"] for r in rows)
    if abs(total - 1.0) > _PROBABILITY_TOLERANCE:
        raise ValueError(f"scenario probabilities must sum to 1.0, got {total}")
    expected = math.fsum(r["prob"] * r["value"] for r in rows)
    gains = math.fsum(r["prob"] * max(r["return_fraction"], 0.0) for r in rows)
    losses = math.fsum(r["prob"] * max(-r["return_fraction"], 0.0) for r in rows)
    worst = min((r for r in rows if r["prob"] > 0), key=lambda r: r["value"])
    return {
        "kind": "payoff",
        "price": market,
        "expected_value": expected,
        "expected_return_fraction": expected / market - 1.0,
        "worst_case_name": worst["name"],
        "worst_case_return_fraction": worst["return_fraction"],
        "upside_downside_ratio": gains / losses if losses > 0 else None,
        "scenarios": rows,
    }


def nav_bridge(
    assets: Sequence[dict[str, Any]],
    liabilities: Sequence[dict[str, Any]] | None = None,
    *,
    shares: float,
    burn_to_realization: float = 0.0,
    deductions: Sequence[dict[str, Any]] | None = None,
    price: float | None = None,
) -> dict[str, Any]:
    """Bridge book assets to realizable net asset value per share.

    Args:
        assets: ``{"label", "book_value", "realization_fraction"?}`` items (default 1.0).
        liabilities: ``{"label", "amount"}`` items, as positive amounts deducted in full.
        shares: Shares outstanding.
        burn_to_realization: Cash consumed before assets are realized.
        deductions: Further ``{"label", "amount"}`` items, as positive monetary amounts, such as
            wind-down costs or a governance discount. They reduce realizable NAV, not book NAV.
        price: Market price, for upside.
    """
    count = _positive(shares, "shares")
    market = None if price is None else _positive(price, "price")
    burn = _non_negative(burn_to_realization, "burn_to_realization")
    asset_rows = []
    for i, asset in enumerate(assets):
        where = f"assets[{i}]"
        book = _non_negative(_field(asset, "book_value", where), f"{where}.book_value")
        raw = asset.get("realization_fraction")
        fraction = _non_negative(1.0 if raw is None else raw, f"{where}.realization_fraction")
        asset_rows.append(
            {
                "label": str(asset.get("label") or f"asset_{i + 1}"),
                "book_value": book,
                "realization_fraction": fraction,
                "realizable_value": book * fraction,
            }
        )
    liability_rows = _line_items(liabilities, "liabilities")
    deduction_rows = _line_items(deductions, "deductions")
    book_total = math.fsum(a["book_value"] for a in asset_rows)
    realizable = math.fsum(a["realizable_value"] for a in asset_rows)
    owed = math.fsum(item["amount"] for item in liability_rows)
    deducted = math.fsum(item["amount"] for item in deduction_rows)
    nav = realizable - owed - burn - deducted
    return {
        "kind": "nav_bridge",
        "total_book_assets": book_total,
        "total_realizable_assets": realizable,
        "total_liabilities": owed,
        "burn_to_realization": burn,
        "total_deductions": deducted,
        "book_nav": book_total - owed,
        "realizable_nav": nav,
        "shares": count,
        "per_share": nav / count,
        "upside_fraction": _upside(nav / count, market),
        "assets": asset_rows,
        "liabilities": liability_rows,
        "deductions": deduction_rows,
    }
