"""`secstack facts`: search and extract filed XBRL company facts."""

from __future__ import annotations

import argparse
import re
from typing import Any

from secstack.core import (
    CliError,
    RunTracker,
    add_output_args,
    output_options_from_args,
    resolve_targets,
    suppress_library_noise,
)
from secstack.sources.edgar import (
    ISSUER_KEYS,
    Issuer,
    for_each_target,
    iso_date,
    positive_int,
    resolve_issuer,
    sec_call,
    split_values,
)


def _load_facts(issuer: Issuer) -> Any:
    facts = sec_call(issuer.company.get_facts)
    if facts is None:
        raise CliError("no_facts", "SEC has no XBRL company facts for this issuer.")
    return facts


def _source(accession: str | None, filed: Any) -> dict[str, Any]:
    return {"provider": "sec", "accession": accession, "filed": filed}


def _tokens(text: str) -> list[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    return re.findall(r"[a-z0-9]+", spaced.lower())


def _rank_concepts(all_facts: list[Any], query: str) -> list[Any]:
    """Return the latest fact per matching (concept, unit), best match first."""
    latest: dict[tuple[str, str], Any] = {}
    for fact in all_facts:
        key = (fact.concept, fact.unit)
        held = latest.get(key)
        order = (str(fact.period_end), str(fact.filing_date))
        if held is None or order > (str(held.period_end), str(held.filing_date)):
            latest[key] = fact
    squashed = "".join(_tokens(query))
    wanted = _tokens(query)
    ranked = []
    for fact in latest.values():
        name = fact.concept.split(":")[-1].lower()
        haystack = f"{fact.concept} {fact.label or ''}".lower()
        if squashed and (squashed in name or all(t in haystack for t in wanted)):
            ranked.append((name != squashed, not name.startswith(squashed), len(name), fact))
    # Stable sorts: recency breaks ties within equal match quality.
    ranked.sort(key=lambda r: str(r[3].period_end), reverse=True)
    ranked.sort(key=lambda r: r[:3])
    return [r[3] for r in ranked]


def _search(args: argparse.Namespace) -> int:
    tracker = RunTracker()

    def run(target: str) -> list[dict[str, Any]]:
        issuer = resolve_issuer(target)
        facts = _load_facts(issuer)
        return [
            {
                "kind": "concept",
                "ticker": issuer.ticker,
                "cik": issuer.cik,
                "concept": f.concept,
                "label": f.label or None,
                "latest_value": f.value,
                "unit": f.unit,
                "period_start": f.period_start,
                "period_end": f.period_end,
                "form": f.form_type,
                "filed": f.filing_date,
                "accession": f.accession,
                "source": _source(f.accession, f.filing_date),
            }
            for f in _rank_concepts(facts.get_all_facts(), args.query)[: args.limit]
        ]

    for_each_target(tracker, resolve_targets([args.target], keys=ISSUER_KEYS), run)
    return tracker.finish(output_options_from_args(args))


def _match_concepts(all_facts: list[Any], wanted: str) -> list[str]:
    """Match a concept name case-insensitively; a bare name matches any taxonomy."""
    want = re.sub(r"^([A-Za-z][\w-]*?)_(?=[A-Z])", r"\1:", wanted.strip()).lower()
    names = {f.concept for f in all_facts}
    if ":" in want:
        return sorted(n for n in names if n.lower() == want)
    return sorted(n for n in names if n.split(":")[-1].lower() == want)


def _get(args: argparse.Namespace) -> int:
    tracker = RunTracker()
    forms = set(split_values(args.form))

    def keep(row: dict[str, Any]) -> bool:
        end, filed = str(row["period_end"])[:10], str(row["filing_date"])[:10]
        form = str(row["form_type"]).upper()
        return (
            (not args.start or end >= args.start)
            and (not args.end or end <= args.end)
            and (not args.known_by or filed <= args.known_by)
            and (not forms or form in forms or form.removesuffix("/A") in forms)
        )

    def day(value: Any) -> str | None:
        text = str(value)[:10]
        return text if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text) else None

    def run(target: str) -> list[dict[str, Any]]:
        issuer = resolve_issuer(target)
        facts = _load_facts(issuer)
        all_facts = facts.get_all_facts()
        out: list[dict[str, Any]] = []
        for wanted in split_values(args.concept, upper=False):
            names = _match_concepts(all_facts, wanted)
            if not names:
                close = dict.fromkeys(f.concept for f in _rank_concepts(all_facts, wanted))
                tracker.error(
                    "concept_not_found",
                    f"No filed facts for concept {wanted!r}.",
                    target=target,
                    candidates=list(close)[:10],
                )
                continue
            for name in names:
                with suppress_library_noise():
                    # facts.to_dataframe() would drop accession, form, and filing date.
                    frame = facts.query().by_concept(name, exact=True).to_dataframe()
                rows = [r for r in frame.to_dict("records") if keep(r)]
                rows.sort(key=lambda r: (str(r["period_end"]), str(r["filing_date"])))
                for r in rows:
                    filed = day(r["filing_date"])
                    fiscal_year = r["fiscal_year"]
                    out.append(
                        {
                            "kind": "fact",
                            "ticker": issuer.ticker,
                            "cik": issuer.cik,
                            "concept": r["concept"],
                            "label": r["label"],
                            "value": r["value"],
                            "unit": r["unit"],
                            "period_start": day(r["period_start"]),
                            "period_end": day(r["period_end"]),
                            "fiscal_year": int(fiscal_year) if fiscal_year == fiscal_year else None,
                            "fiscal_period": r["fiscal_period"],
                            "form": r["form_type"],
                            "filed": filed,
                            "accession": r["accession"],
                            "source": _source(r["accession"], filed),
                        }
                    )
        return out

    for_each_target(tracker, resolve_targets(args.targets, keys=ISSUER_KEYS), run)
    return tracker.finish(output_options_from_args(args))


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the `facts` command group."""
    group = subparsers.add_parser("facts", help="Search and extract XBRL company facts.")
    commands = group.add_subparsers(dest="facts_command", required=True)

    p = commands.add_parser("search", help="Find concepts an issuer has reported.")
    p.add_argument("target", help="Ticker or CIK.")
    p.add_argument("query", help="Words to match in concept names and labels.")
    p.add_argument("--limit", type=positive_int, default=30, help="Maximum concepts (default: 30).")
    add_output_args(p)
    p.set_defaults(func=_search)

    p = commands.add_parser(
        "get",
        help="Extract every filed observation of a concept.",
        description="Extract every filed observation, including restatements. fiscal_year and "
        "fiscal_period describe the reporting filing; use period_start/period_end for the period.",
    )
    p.add_argument("targets", nargs="+", help="Tickers or CIKs; '-' reads stdin.")
    p.add_argument(
        "--concept", action="append", required=True, help="e.g. us-gaap:Revenues; repeatable."
    )
    p.add_argument("--from", dest="start", type=iso_date, help="Period ends on or after.")
    p.add_argument("--to", dest="end", type=iso_date, help="Period ends on or before.")
    p.add_argument("--known-by", type=iso_date, help="Only facts filed on or before this date.")
    p.add_argument("--form", action="append", help="Form filter; includes its /A amendments.")
    add_output_args(p)
    p.set_defaults(func=_get)
