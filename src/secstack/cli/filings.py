"""`secstack filings`: list, fetch, section, search, and diff SEC filings."""

from __future__ import annotations

import argparse
import difflib
import re
from collections.abc import Callable, Iterator, Sequence
from typing import Any

from secstack.core import (
    EXIT_USAGE,
    CliError,
    RunTracker,
    add_output_args,
    cache_root,
    canonical_cik,
    configure_edgar_identity,
    emit_diagnostic,
    normalize_accession,
    output_options_from_args,
    resolve_targets,
)
from secstack.sources.edgar import (
    ANNUAL_FORMS,
    CURRENT_FORMS,
    FILING_KEYS,
    ISSUER_KEYS,
    FilingRef,
    add_period_args,
    efts_collect,
    fetch_document,
    fetch_exhibit,
    fetch_section,
    filing_ref,
    for_each_target,
    iso_date,
    list_exhibits,
    list_filings,
    positive_int,
    report_efts,
    report_error,
    resolve_issuer,
    section_items,
    select_filing,
    split_values,
    ticker_for_cik,
)

_MODIFIED_THRESHOLD = 0.5
_PAGE_FURNITURE = re.compile(r"^(?:\d+|table of contents|.{0,80}\|\s*\d+)$", re.IGNORECASE)


def _item_codes(raw: str | None) -> list[str]:
    return [i.strip() for i in (raw or "").split(",") if i.strip()]


def _list(args: argparse.Namespace) -> int:
    tracker = RunTracker()
    opts = output_options_from_args(args)

    def run(target: str) -> list[dict[str, Any]]:
        issuer = resolve_issuer(target)
        filings = list_filings(
            issuer,
            forms=split_values(args.form),
            start=args.start,
            end=args.end,
            amendments=not args.no_amendments,
        )
        if opts.verbose and len(filings) > args.limit:
            emit_diagnostic(
                "info",
                "limited",
                f"Showing {args.limit} of {len(filings)} matching filings.",
                target=target,
            )
        return [
            {
                "kind": "filing",
                "ticker": issuer.ticker,
                "cik": canonical_cik(f.cik),
                "accession": f.accession_no,
                "form": f.form,
                "is_amendment": str(f.form).endswith("/A"),
                "filed": f.filing_date,
                "period_end": f.report_date or None,
                "primary_document": f.primary_document or None,
                "items": _item_codes(f.items),
                "source": {
                    "provider": "sec",
                    "accession": f.accession_no,
                    "filed": f.filing_date,
                    "url": f.filing_url,
                },
            }
            for f in filings[: args.limit]
        ]

    for_each_target(tracker, resolve_targets(args.targets, keys=ISSUER_KEYS), run)
    return tracker.finish(opts)


def _run_on_filings(
    args: argparse.Namespace,
    func: Callable[[FilingRef], list[dict[str, Any]]],
    *,
    default_forms: Sequence[str] = (),
) -> int:
    """Resolve each target to one filing and collect `func`'s records for it."""
    tracker = RunTracker()
    root = cache_root(getattr(args, "cache_dir", None))
    forms = split_values(args.form) or list(default_forms)

    def run(target: str) -> list[dict[str, Any]]:
        ref = select_filing(
            target,
            forms=forms,
            year=args.year,
            quarter=args.quarter,
            on_or_before=getattr(args, "on_or_before", None),
            root=root,
        )
        return func(ref)

    for_each_target(tracker, resolve_targets(args.targets, keys=FILING_KEYS), run)
    return tracker.finish(output_options_from_args(args))


def _get(args: argparse.Namespace) -> int:
    root = cache_root(args.cache_dir)

    def run(ref: FilingRef) -> list[dict[str, Any]]:
        if args.exhibit:
            return [fetch_exhibit(root, ref, args.exhibit, force=args.force)]
        return [fetch_document(root, ref, force=args.force)]

    return _run_on_filings(args, run)


def _sections(args: argparse.Namespace) -> int:
    def run(ref: FilingRef) -> list[dict[str, Any]]:
        return [
            {
                "kind": "section_index",
                **ref.identity(),
                "items": section_items(ref),
                "source": ref.source(),
            }
        ]

    return _run_on_filings(args, run, default_forms=ANNUAL_FORMS)


def _section(args: argparse.Namespace) -> int:
    root = cache_root(args.cache_dir)

    def run(ref: FilingRef) -> list[dict[str, Any]]:
        record, text = fetch_section(root, ref, args.item, force=args.force)
        return [{**record, "text": text} if args.inline else record]

    return _run_on_filings(args, run, default_forms=ANNUAL_FORMS)


def _exhibits(args: argparse.Namespace) -> int:
    return _run_on_filings(args, list_exhibits, default_forms=CURRENT_FORMS)


# --------------------------------------------------------------------------- search


def _normalize_item_code(value: str) -> str:
    return re.sub(r"^item\s*", "", value.strip(), flags=re.IGNORECASE)


def _search_hit(hit: Any, ticker: str | None) -> dict[str, Any]:
    cik = canonical_cik(hit.cik) if hit.cik else None
    url = None
    if cik:
        folder = hit.accession_number.replace("-", "")
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{folder}/{hit.document_id}"
    return {
        "kind": "search_hit",
        "ticker": ticker or (ticker_for_cik(cik) if cik else None),
        "cik": cik,
        "company": hit.company or None,
        "accession": hit.accession_number,
        "document_id": hit.document_id,
        "form": hit.form,
        "filed": hit.filed,
        "items": list(hit.items or []),
        "snippet": None,  # EFTS returns no excerpt.
        "file_type": hit.file_type or None,
        "file_description": hit.file_description or None,
        "source": {
            "provider": "sec",
            "accession": hit.accession_number,
            "filed": hit.filed,
            "url": url,
        },
    }


def _search(args: argparse.Namespace) -> int:
    tracker = RunTracker()
    items = {_normalize_item_code(i) for i in split_values(args.item, upper=False)}
    if not args.query.strip() and not items:
        raise CliError("missing_query", "Provide a search query or --item.", exit_code=EXIT_USAGE)
    try:
        configure_edgar_identity()
        issuer = resolve_issuer(args.target) if args.target else None
        result = efts_collect(
            args.query,
            forms=split_values(args.form),
            items=sorted(items),
            cik=issuer.cik if issuer else None,
            start=args.start,
            end=args.end,
            limit=args.limit,
        )
        tracker.extend(_search_hit(hit, issuer.ticker if issuer else None) for hit in result.hits)
        report_efts(tracker, result, args.query or args.target or ",".join(sorted(items)))
    except Exception as exc:
        report_error(tracker, exc, args.target or args.query)
    return tracker.finish(output_options_from_args(args))


# --------------------------------------------------------------------------- diff


def _paragraphs(text: str) -> list[str]:
    blocks = (re.sub(r"\s+", " ", b).strip() for b in re.split(r"\n\s*\n", text))
    return [b for b in blocks if b and not _PAGE_FURNITURE.match(b)]


def _similarity(old: str, new: str) -> float:
    matcher = difflib.SequenceMatcher(None, old.split(), new.split(), autojunk=False)
    if matcher.real_quick_ratio() < _MODIFIED_THRESHOLD:
        return 0.0
    if matcher.quick_ratio() < _MODIFIED_THRESHOLD:
        return 0.0
    return matcher.ratio()


def _pair_block(old: list[str], new: list[str]) -> Iterator[tuple[str, str | None, str | None]]:
    """Pair similar paragraphs in a replaced block; leftovers are pure removals/additions."""
    scored = sorted(
        ((_similarity(o, n), i, j) for i, o in enumerate(old) for j, n in enumerate(new)),
        key=lambda s: (-s[0], s[1], s[2]),
    )
    pairs: dict[int, int] = {}
    used: set[int] = set()
    for score, i, j in scored:
        if score < _MODIFIED_THRESHOLD:
            break
        if i not in pairs and j not in used:
            pairs[i] = j
            used.add(j)
    for i, text in enumerate(old):
        if i in pairs:
            yield "modified", text, new[pairs[i]]
        else:
            yield "removed", text, None
    for j, text in enumerate(new):
        if j not in used:
            yield "added", None, text


def _changes(old: list[str], new: list[str]) -> Iterator[tuple[str, str | None, str | None]]:
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            yield from _pair_block(old[i1:i2], new[j1:j2])


def _diff_pair(args: argparse.Namespace) -> tuple[FilingRef, FilingRef]:
    """Resolve (old, new): explicit accessions, or consecutive filings of the same form."""
    root = cache_root(args.cache_dir)
    old_acc = normalize_accession(args.from_accession) if args.from_accession else None
    new_acc = normalize_accession(args.to_accession) if args.to_accession else None
    if old_acc and new_acc:
        return (
            select_filing(old_acc, forms=(), root=root),
            select_filing(new_acc, forms=(), root=root),
        )
    issuer = resolve_issuer(args.target)
    forms = split_values(args.form) or list(ANNUAL_FORMS)
    filings = list_filings(issuer, forms=forms, amendments=False)
    anchor = 0
    if old_acc or new_acc:
        accessions = [str(f.accession_no) for f in filings]
        wanted = new_acc or old_acc
        if wanted not in accessions:
            raise CliError(
                "filing_not_found",
                f"{wanted} is not a {'/'.join(forms)} filing of {args.target}.",
                candidates=accessions[:10],
            )
        anchor = accessions.index(wanted)
    if filings:
        filings = [f for f in filings if f.form == filings[anchor].form or f is filings[anchor]]
    if old_acc:
        old_index = next(i for i, f in enumerate(filings) if f.accession_no == old_acc)
        new_index = old_index - 1
    else:
        new_index = next(
            (i for i, f in enumerate(filings) if not new_acc or f.accession_no == new_acc), 0
        )
        old_index = new_index + 1
    if new_index < 0 or old_index >= len(filings):
        raise CliError(
            "no_consecutive_filing", f"No consecutive {'/'.join(forms)} filing to compare against."
        )
    return (
        filing_ref(filings[old_index], ticker=issuer.ticker),
        filing_ref(filings[new_index], ticker=issuer.ticker),
    )


def _diff(args: argparse.Namespace) -> int:
    tracker = RunTracker()
    root = cache_root(args.cache_dir)
    try:
        old, new = _diff_pair(args)
        if old.cik != new.cik:
            raise CliError(
                "issuer_mismatch", f"Accessions belong to different issuers: {old.cik}, {new.cik}."
            )
        _, old_text = fetch_section(root, old, args.item)
        record, new_text = fetch_section(root, new, args.item)
        for change, before, after in _changes(_paragraphs(old_text), _paragraphs(new_text)):
            tracker.add(
                {
                    "kind": "section_diff",
                    "ticker": new.ticker,
                    "cik": new.cik,
                    "form": new.form,
                    "item": record["item"],
                    "old_accession": old.accession,
                    "new_accession": new.accession,
                    "old_filed": old.filed,
                    "new_filed": new.filed,
                    "change": change,
                    "old_text": before,
                    "new_text": after,
                }
            )
    except Exception as exc:
        report_error(tracker, exc, args.target)
    return tracker.finish(output_options_from_args(args))


# --------------------------------------------------------------------------- registration


def _add_form(parser: argparse.ArgumentParser, note: str) -> None:
    parser.add_argument(
        "--form", action="append", help=f"Form type; repeatable or comma-separated ({note})."
    )


def _add_dates(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--from", dest="start", type=iso_date, help="Filed on or after this date.")
    parser.add_argument("--to", dest="end", type=iso_date, help="Filed on or before this date.")


def _add_cache(parser: argparse.ArgumentParser, *, force: bool = True) -> None:
    parser.add_argument("--cache-dir", help="Cache root (default: ./sec-cache).")
    if force:
        parser.add_argument("--force", action="store_true", help="Refetch even if cached.")


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the `filings` command group."""
    group = subparsers.add_parser("filings", help="List, fetch, search, and diff SEC filings.")
    commands = group.add_subparsers(dest="filings_command", required=True)
    filing_help = "Accessions (other selectors ignored), tickers, or CIKs; '-' reads stdin."
    annual = "default: 10-K, else 20-F/40-F"

    p = commands.add_parser("list", help="List filings, newest first.")
    p.add_argument("targets", nargs="+", help="Tickers or CIKs; '-' reads stdin.")
    _add_form(p, "default: all")
    _add_dates(p)
    p.add_argument("--limit", type=positive_int, default=20, help="Per target (default: 20).")
    p.add_argument("--no-amendments", action="store_true", help="Exclude /A filings.")
    add_output_args(p)
    p.set_defaults(func=_list)

    p = commands.add_parser("get", help="Cache a filing or exhibit as Markdown.")
    p.add_argument("targets", nargs="+", help=filing_help)
    _add_form(p, "required for issuer targets")
    add_period_args(p)
    p.add_argument("--on-or-before", type=iso_date, help="Newest filing filed by this date.")
    p.add_argument("--exhibit", help="Exhibit type (EX-10.1) or document filename.")
    _add_cache(p)
    add_output_args(p)
    p.set_defaults(func=_get)

    p = commands.add_parser("sections", help="List a filing's item keys.")
    p.add_argument("targets", nargs="+", help=filing_help)
    _add_form(p, annual)
    add_period_args(p)
    add_output_args(p)
    p.set_defaults(func=_sections)

    p = commands.add_parser("section", help="Cache one filing section as Markdown.")
    p.add_argument("targets", nargs="+", help=filing_help)
    p.add_argument(
        "--item", required=True, help="Item key, e.g. 1A. Bare 10-Q items 1-4 mean Part I."
    )
    _add_form(p, annual)
    add_period_args(p)
    p.add_argument("--inline", action="store_true", help="Include section text in the record.")
    _add_cache(p)
    add_output_args(p)
    p.set_defaults(func=_section)

    p = commands.add_parser("exhibits", help="List documents attached to a filing.")
    p.add_argument("targets", nargs="+", help=filing_help)
    _add_form(p, "default: 8-K, else 6-K")
    add_period_args(p)
    add_output_args(p)
    p.set_defaults(func=_exhibits)

    p = commands.add_parser("search", help="Full-text search across SEC filings.")
    p.add_argument("query", help="EFTS query; quote phrases. May be empty with --item.")
    p.add_argument("--target", help="Restrict to one ticker or CIK.")
    _add_form(p, "default: all")
    p.add_argument("--item", action="append", help="8-K item code, verified on every hit.")
    _add_dates(p)
    p.add_argument(
        "--limit",
        type=positive_int,
        default=50,
        help="Maximum hits (default: 50); exit 3 if more exist.",
    )
    add_output_args(p)
    p.set_defaults(func=_search)

    p = commands.add_parser("diff", help="Paragraph-level diff of a section across two filings.")
    p.add_argument("target", help="Ticker or CIK.")
    p.add_argument("--item", required=True, help="Item key, e.g. 1A.")
    _add_form(p, annual)
    p.add_argument("--from-accession", help="Older filing (default: the one before --to).")
    p.add_argument("--to-accession", help="Newer filing (default: latest, or next after --from).")
    _add_cache(p, force=False)
    add_output_args(p)
    p.set_defaults(func=_diff)
