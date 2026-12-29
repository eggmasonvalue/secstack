"""`secstack value`: evaluate valuation models over JSON cases from a file or stdin."""

from __future__ import annotations

import argparse
import inspect
import json
import sys
from pathlib import Path
from typing import Any

from secstack import value as models
from secstack.core import (
    EXIT_USAGE,
    CliError,
    RunTracker,
    add_output_args,
    output_options_from_args,
    parse_rate,
)

_MODELS = {
    "dcf": (models.dcf, "Discounted cash flow from explicit FCFF or staged growth."),
    "reverse": (models.reverse_dcf, "FCFF growth rate implied by the market price."),
    "epv": (models.epv, "No-growth earnings power value."),
    "bridge": (models.bridge, "Enterprise value to diluted equity value per share."),
    "payoff": (models.payoff, "Probability-weighted scenario payoff."),
    "nav": (models.nav_bridge, "Book assets to realizable net asset value per share."),
}
# Copied from each case to its results so callers can join them back.
_METADATA = ("id", "name", "label", "case", "scenario", "ticker", "cik")
# Fields, at any depth, whose string values are parsed as rates ("12%" or "0.12").
_RATES = frozenset(
    "wacc terminal_growth tax_rate min_growth max_growth stages growth prob "
    "proportionate_ownership realization_fraction".split()
)
_CONFLICTS = (("claims", "net_claims"), ("fcff", "base_fcff"), ("fcff", "stages"))
_ITEM_FIELDS = {
    "claims": ("label", "amount"),
    "liabilities": ("label", "amount"),
    "deductions": ("label", "amount"),
    "options": ("count", "strike"),
    "scenarios": ("name", "prob", "value", "years"),
    "assets": ("label", "book_value", "realization_fraction"),
    "stages": ("growth", "years"),
}


def _fields(name: str) -> tuple[list[str], list[str]]:
    """Return a model's required and optional case fields, read from its signature."""
    params = inspect.signature(_MODELS[name][0]).parameters.values()
    required = [p.name for p in params if p.default is p.empty and p.name != "fcff"]
    optional = [p.name for p in params if p.name not in required]
    return required, [*optional, "base_fcff", "stages"] if name == "dcf" else optional


def _parse_rates(key: str, value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _parse_rates(k, v) for k, v in value.items()}
    if isinstance(value, list):
        return [_parse_rates(key, v) for v in value]
    return parse_rate(value) if key in _RATES and isinstance(value, str) else value


def _validate(name: str, present: set[str]) -> None:
    """Reject unknown, conflicting, and missing top-level fields."""
    required, optional = _fields(name)
    if unknown := sorted(present - {*required, *optional}):
        accepted = sorted({*required, *optional})
        raise CliError("unknown_field", f"Unsupported fields {unknown}; accepted: {accepted}")
    for pair in _CONFLICTS:
        if present.issuperset(pair):
            raise CliError("conflicting_inputs", f"Use either {pair[0]} or {pair[1]}, not both.")
    missing = [field for field in required if field not in present]
    if name == "dcf" and "fcff" not in present and not present >= {"base_fcff", "stages"}:
        missing.append("fcff (or base_fcff with stages)")
    if missing:
        raise CliError("missing_input", f"Missing required fields: {', '.join(missing)}")


def _evaluate(name: str, params: dict[str, Any]) -> dict[str, Any]:
    """Run one validated case, first rejecting shapes the models would misread."""
    for key, value in params.items():
        if key == "mid_year" and not isinstance(value, bool):
            raise CliError("invalid_input", f"mid_year must be true or false, got {value!r}")
        if key in (*_ITEM_FIELDS, "fcff") and not isinstance(value, list):
            raise CliError("invalid_input", f"{key} must be a list, got {value!r}")
        for item in value if key in _ITEM_FIELDS else ():
            unknown = sorted(set(item) - set(_ITEM_FIELDS[key])) if isinstance(item, dict) else []
            if unknown:
                accepted = list(_ITEM_FIELDS[key])
                raise CliError("unknown_field", f"{key}: unsupported {unknown}; use {accepted}")
    try:
        if "stages" in params:
            params = dict(params)
            pairs = [
                (s.get("growth"), s.get("years")) if isinstance(s, dict) else s
                for s in params.pop("stages")
            ]
            params["fcff"] = models.project(params.pop("base_fcff"), pairs)
        return _MODELS[name][0](**params)
    except ValueError as exc:
        code, _, detail = str(exc).partition(": ")
        if code == "no_solution":
            raise CliError(code, detail) from exc
        raise CliError("invalid_input", str(exc)) from exc


def _grid(params: dict[str, Any], tracker: RunTracker, target: str) -> list[dict[str, Any]]:
    """Evaluate a model over `axes`, reporting infeasible cells without losing the others."""
    name, axes = params.pop("model", "dcf"), params.pop("axes", None)
    if not isinstance(name, str) or name not in _MODELS:
        raise CliError("invalid_model", f"Unknown model {name!r}; choose from {list(_MODELS)}")
    if not isinstance(axes, dict):
        raise CliError("missing_input", 'grid needs axes, e.g. {"wacc": [0.08, 0.10]}')
    _validate(name, {*params, *axes})

    def cell(**inputs: Any) -> dict[str, Any]:
        try:
            return _evaluate(name, inputs)
        except CliError as exc:
            point = json.dumps({key: inputs[key] for key in axes})
            tracker.error(exc.code, f"{exc.message} (at {point})", target=target)
            return {}

    try:
        return [row for row in models.grid(cell, axes, **params) if "kind" in row]
    except ValueError as exc:
        raise CliError("invalid_input", str(exc)) from exc


def _read_cases(source: str) -> list[dict[str, Any]]:
    """Read JSON objects from a file or stdin: one object, an array, or JSONL."""

    def fail(code: str, message: str) -> CliError:
        return CliError(code, message, target=source, exit_code=EXIT_USAGE)

    try:
        raw = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise fail("invalid_input", f"Cannot read input: {exc}") from exc
    text, position, cases = raw.lstrip("\ufeff").strip(), 0, []
    while position < len(text):
        try:
            value, position = json.JSONDecoder().raw_decode(text, position)
        except json.JSONDecodeError as exc:
            raise fail("invalid_json", f"Malformed JSON: {exc}") from exc
        cases.extend(value if isinstance(value, list) else [value])
        while text[position : position + 1].isspace():
            position += 1
    if not cases:
        raise fail("empty_input", "Input holds no JSON cases.")
    if not all(isinstance(case, dict) for case in cases):
        raise fail("invalid_json", "Every case must be a JSON object.")
    return cases


def _handle(args: argparse.Namespace) -> int:
    tracker = RunTracker()
    for number, case in enumerate(_read_cases(args.input), 1):
        params = {key: value for key, value in case.items() if value is not None}
        metadata = {key: params.pop(key) for key in _METADATA if key in params}
        target = str(next(iter(metadata.values()), f"case:{number}"))
        try:
            params = _parse_rates("", params)
            if args.value_command == "grid":
                rows = _grid(params, tracker, target)
            else:
                _validate(args.value_command, set(params))
                rows = [_evaluate(args.value_command, params)]
            tracker.extend({**metadata, **row} for row in rows)
        except CliError as exc:
            tracker.error(exc.code, exc.message, target=target)
    return tracker.finish(output_options_from_args(args))


def _describe(name: str) -> str:
    def show(fields: list[str]) -> str:
        return ", ".join(
            f"{f} [{{{', '.join(_ITEM_FIELDS[f])}}}]" if f in _ITEM_FIELDS else f for f in fields
        )

    required, optional = _fields(name)
    note = " Provide fcff, or base_fcff with stages." if name == "dcf" else ""
    return (
        f"{_MODELS[name][1]} Required fields: {show(required)}. Optional: {show(optional)}.{note}"
    )


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the `value` command group."""
    text = "Valuation models over JSON cases: DCF, reverse DCF, EPV, bridge, payoff, NAV, grids."
    group = subparsers.add_parser("value", help=text, description=text)
    commands = group.add_subparsers(dest="value_command", required=True, metavar="COMMAND")
    leaves = {name: (summary, _describe(name)) for name, (_, summary) in _MODELS.items()}
    leaves["grid"] = (
        "Sensitivity grid of any model over any of its fields.",
        f"Sensitivity grid. Fields: model ({', '.join(_MODELS)}; default dcf), axes "
        "{field: [values]} with the last varying fastest, plus the model's fixed fields.",
    )
    for name, (summary, description) in leaves.items():
        parser = commands.add_parser(name, help=summary, description=description)
        parser.add_argument(
            "input",
            help="JSON or JSONL file of cases, or - for stdin. Rates may be 0.12 or '12%%'.",
        )
        add_output_args(parser)
        parser.set_defaults(func=_handle)
