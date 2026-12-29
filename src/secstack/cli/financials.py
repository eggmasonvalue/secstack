"""`secstack financials`: as-filed XBRL statements as flat cells."""

from __future__ import annotations

import argparse
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from secstack.core import (
    EXIT_USAGE,
    CliError,
    OutputOptions,
    RunTracker,
    add_output_args,
    artifact_record,
    cache_root,
    cik_dir,
    normalize_accession,
    output_options_from_args,
    resolve_targets,
    suppress_library_noise,
    write_text_atomic,
)
from secstack.core.envelope import format_records
from secstack.core.inputs import is_accession
from secstack.sources.edgar import (
    ANNUAL_FORMS,
    FILING_KEYS,
    FilingRef,
    add_period_args,
    filing_ref,
    for_each_target,
    list_filings,
    positive_int,
    report_error,
    resolve_issuer,
    sec_call,
    select_filing,
    split_values,
)

DEFAULT_PERIODS = 3
_ACCESSORS = {
    "income": "income_statement",
    "balance": "balance_sheet",
    "cash-flow": "cash_flow_statement",
}
_PERIOD_COLUMN = re.compile(r"^(\d{4}-\d{2}-\d{2})(?: \((.+)\))?$")


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _unit(value: Any) -> str | None:
    unit = _text(value)
    return unit.upper() if unit and re.fullmatch(r"[A-Za-z]{3}", unit) else unit


def _load_xbrl(ref: FilingRef) -> Any:
    xbrl = sec_call(ref.filing.xbrl)
    if xbrl is None:
        raise CliError("no_xbrl", f"{ref.form} {ref.accession} contains no XBRL data.")
    return xbrl


def _statement_cells(ref: FilingRef, xbrl: Any, statement: str) -> list[dict[str, Any]]:
    """Flatten one statement; values carry the sign shown on the face of the filing."""
    accessor = getattr(xbrl.statements, _ACCESSORS[statement], None)
    if accessor is None:
        raise CliError(
            "statement_accessor_missing",
            f"edgartools exposes no {_ACCESSORS[statement]}(); the installed version is unsupported.",
        )
    with suppress_library_noise():
        view = accessor()
        frame = view.to_dataframe(include_unit=True) if view is not None else None
        if frame is None or frame.empty:
            raise CliError(
                "statement_not_found",
                f"No {statement} statement found in {ref.form} {ref.accession}.",
            )
        starts = {}
        for period in view.render().periods:
            suffix = re.search(r"\((.+)\)$", period.label)
            starts[(period.end_date, suffix.group(1) if suffix else None)] = period.start_date
            starts.setdefault((period.end_date, None), period.start_date)
        totals = {
            row["concept"]
            for row in view.get_raw_data()
            if "total" in str(row.get("preferred_label") or "").rsplit("/", 1)[-1].lower()
        }
    if "parent_concept" in frame:
        totals.update(p for p in frame["parent_concept"] if _text(p))

    columns = [(c, m) for c in frame.columns if (m := _PERIOD_COLUMN.match(str(c)))]
    cells = []
    for index, row in enumerate(frame.to_dict("records")):
        if row.get("abstract") is True:
            continue
        for column, match in columns:
            value = row[column]
            if value is None or value != value or value == "":
                continue
            end, tag = match.groups()
            dimension = bool(row.get("dimension"))
            # An untagged start is only safe to reuse when the end date has a single duration.
            same_end = {v for (e, _), v in starts.items() if e == end}
            start = starts.get((end, tag)) or (same_end.pop() if len(same_end) == 1 else None)
            cells.append(
                {
                    "kind": "statement_cell",
                    **ref.identity(),
                    "statement": statement,
                    "row": index,
                    "concept": re.sub(r"^([^_:]+)_", r"\1:", str(row["concept"])),
                    "label": _text(row.get("label")),
                    "value": value,
                    "unit": _unit(row.get("unit")),
                    "period": end,
                    "period_start": start,
                    "period_type": tag or ("duration" if start else "instant"),
                    "is_total": not dimension and row["concept"] in totals,
                    "dimension_axis": _text(row.get("dimension_axis")),
                    "dimension_member": _text(row.get("dimension_member")),
                    "source": ref.source(),
                }
            )
    if not cells:
        raise CliError(
            "statement_not_found",
            f"The {statement} statement in {ref.form} {ref.accession} has no values.",
        )
    return cells


class _Walker:
    """Collects the N newest period ends per statement, newest filing first."""

    def __init__(self, filings: list[Any], make_ref: Callable[[Any], FilingRef]) -> None:
        self.filings = filings
        self.make_ref = make_ref
        self.loaded: dict[int, tuple[FilingRef, Any]] = {}

    def load(self, index: int) -> tuple[FilingRef, Any]:
        if index not in self.loaded:
            ref = self.make_ref(self.filings[index])
            self.loaded[index] = (ref, _load_xbrl(ref))
        return self.loaded[index]

    def collect(self, statement: str, periods: int) -> tuple[list[dict[str, Any]], str | None]:
        """Return cells plus a reason if an older filing stopped the walk early."""
        by_end: dict[str, list[dict[str, Any]]] = {}
        problem = None
        for index, filing in enumerate(self.filings):
            newest = sorted(by_end, reverse=True)[:periods]
            reported = str(getattr(filing, "report_date", "") or "")
            if len(newest) == periods and reported <= newest[-1]:
                break
            try:
                ref, xbrl = self.load(index)
                cells = _statement_cells(ref, xbrl, statement)
            except Exception as exc:
                if not by_end:
                    raise
                problem = str(exc)
                break
            fresh: dict[str, list[dict[str, Any]]] = {}
            for cell in cells:
                if cell["period"] not in by_end:
                    fresh.setdefault(cell["period"], []).append(cell)
            by_end.update(fresh)
        newest = sorted(by_end, reverse=True)[:periods]
        return [cell for end in newest for cell in by_end[end]], problem


def _walker_for(args: argparse.Namespace, target: str) -> _Walker:
    if is_accession(target):
        ref = select_filing(target, forms=())
        return _Walker([ref.filing], lambda _: ref)
    issuer = resolve_issuer(target)
    if args.accession:
        ref = select_filing(args.accession, forms=())
        if ref.cik != issuer.cik:
            raise CliError(
                "issuer_mismatch", f"{ref.accession} was filed by CIK {ref.cik}, not {issuer.cik}."
            )
        ref.ticker = issuer.ticker
        return _Walker([ref.filing], lambda _: ref)

    forms = split_values(args.form) or list(ANNUAL_FORMS)
    anchor = select_filing(target, forms=forms, year=args.year, quarter=args.quarter)
    filings = [
        f
        for f in list_filings(issuer, forms=forms, end=anchor.filed, amendments=False)
        if f.form == anchor.form
    ]
    if any(getattr(f, "is_xbrl", False) for f in filings):
        # Most 6-Ks carry no XBRL; skip them, but never slide past the period asked for.
        filings = [f for f in filings if f.is_xbrl]
        floor = [
            f
            for f in filings
            if (args.year is None or int(str(f.filing_date)[:4]) == args.year)
            and (args.quarter is None or (int(str(f.filing_date)[5:7]) + 2) // 3 == args.quarter)
        ]
        if not floor:
            filings = []
    else:
        filings = []
    if not filings:
        raise CliError(
            "no_xbrl",
            f"No matching {'/'.join(forms)} filing contains XBRL financial statements.",
            candidates=[
                {"accession": anchor.accession, "form": anchor.form, "filed": anchor.filed}
            ],
        )
    return _Walker(filings, lambda f: filing_ref(f, ticker=issuer.ticker))


def _write_csv(root: Path, cells: list[dict[str, Any]], statement: str, n: int) -> dict[str, Any]:
    first = cells[0]
    form = first["form"].replace("/", "_").replace(" ", "_")
    name = f"{form}_{first['filed']}_{first['accession']}__{statement}_p{n}.csv"
    path = cik_dir(root, first["cik"]) / "financials" / name
    write_text_atomic(path, format_records(cells, OutputOptions(fmt="csv")))
    ends = list(dict.fromkeys(c["period"] for c in cells))
    return artifact_record(
        artifact_type="financial_statement",
        path=path,
        media_type="text/csv",
        cached=False,
        ticker=first["ticker"],
        cik=first["cik"],
        source=first["source"],
        extra={
            "accession": first["accession"],
            "form": first["form"],
            "filed": first["filed"],
            "statement": statement,
            "periods": ends,
            "accessions": list(dict.fromkeys(c["accession"] for c in cells)),
            "rows": len(cells),
        },
    )


def _financials(args: argparse.Namespace) -> int:
    tracker = RunTracker()
    root = cache_root(args.cache_dir)
    periods = args.periods or DEFAULT_PERIODS
    wanted = list(_ACCESSORS) if args.statement == "all" else [args.statement]
    targets = resolve_targets(args.targets, keys=FILING_KEYS)
    if args.accession:
        args.accession = normalize_accession(args.accession)
        if len(targets) > 1:
            raise CliError(
                "conflicting_selectors",
                "--accession accepts at most one issuer target.",
                exit_code=EXIT_USAGE,
            )
        targets = targets or [args.accession]
    elif not args.targets:
        raise CliError(
            "missing_target", "Provide a ticker, CIK, or accession.", exit_code=EXIT_USAGE
        )

    def run(target: str) -> list[dict[str, Any]]:
        walker = _walker_for(args, target)
        out: list[dict[str, Any]] = []
        for statement in wanted:
            try:
                cells, problem = walker.collect(statement, periods)
            except Exception as exc:
                report_error(tracker, exc, target)
                continue
            found = len({c["period"] for c in cells})
            if found < periods and (problem or args.periods):
                tracker.warn(
                    "periods_unavailable",
                    f"{statement}: found {found} of {periods} periods"
                    + (f" ({problem})" if problem else "."),
                    target=target,
                )
            if args.csv:
                out.append(_write_csv(root, cells, statement, periods))
            else:
                out.extend(cells)
        return out

    for_each_target(tracker, targets, run)
    return tracker.finish(output_options_from_args(args))


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the `financials` command."""
    p = subparsers.add_parser(
        "financials",
        help="Extract as-filed XBRL financial statements.",
        description="Extract as-filed statements as flat cells. Values keep the sign presented in "
        "the filing. Older filings are read when one filing has too few periods; each cell carries "
        "the accession it came from. A single accession is never extended.",
    )
    p.add_argument("targets", nargs="*", help="Tickers, CIKs, or accessions; '-' reads stdin.")
    p.add_argument("--statement", choices=[*_ACCESSORS, "all"], default="all", help="Default: all.")
    p.add_argument("--accession", help="Use exactly this filing.")
    p.add_argument(
        "--form",
        action="append",
        help="Form type; repeatable or comma-separated (default: 10-K, else 20-F/40-F).",
    )
    add_period_args(p)
    p.add_argument(
        "--periods",
        type=positive_int,
        default=None,
        help=f"Distinct period-end dates per statement (default: {DEFAULT_PERIODS}).",
    )
    p.add_argument("--csv", action="store_true", help="Write CSVs to cache; emit artifact records.")
    p.add_argument("--cache-dir", help="Cache root (default: ./sec-cache).")
    add_output_args(p)
    p.set_defaults(func=_financials)
