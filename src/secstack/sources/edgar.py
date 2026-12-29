"""SEC EDGAR adapter: issuer and filing resolution, cached artifacts, and error translation.

All `edgartools` access is lazy and goes through `sec_call`, so commands served entirely from
the CIK-keyed cache need neither network access nor an SEC identity.
"""

from __future__ import annotations

import argparse
import json
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, TypeVar

from secstack.core import (
    EXIT_USAGE,
    CliError,
    RunTracker,
    artifact_record,
    canonical_cik,
    canonical_item_key,
    cik_dir,
    configure_edgar_identity,
    file_lock,
    is_accession,
    normalize_accession,
    normalize_edgar_symbol,
    read_json_locked,
    sec_rate_limit,
    suppress_library_noise,
    write_json_atomic,
    write_text_atomic,
)
from secstack.core.cache import safe_component

T = TypeVar("T")

ANNUAL_FORMS = ("10-K", "20-F", "40-F")
CURRENT_FORMS = ("8-K", "6-K")
FILING_KEYS = ("accession", "ticker", "symbol", "cik")
ISSUER_KEYS = ("ticker", "symbol", "cik")

_MARKDOWN = "text/markdown"
_NETWORK_HINTS = ("connect", "timeout", "transport", "toomanyrequests", "ratelimit", "network")

EFTS_MAX_RESULTS = 10_000  # EFTS serves no result past this offset and caps totals at it.
EFTS_WINDOW_CAP = 300
_EFTS_EPOCH = "2001-01-01"
_EFTS_ATTEMPTS = 4


# --------------------------------------------------------------------------- calls and errors


def sec_call(func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run an edgartools call with SEC identity, rate limiting, and library noise suppressed."""
    configure_edgar_identity()
    sec_rate_limit()
    with suppress_library_noise():
        return func(*args, **kwargs)


def translate_error(exc: Exception, target: str | None = None) -> CliError:
    """Convert any exception into a structured `CliError`."""
    if isinstance(exc, CliError):
        if exc.target is None:
            exc.target = target
        return exc
    names = " ".join(cls.__name__.lower() for cls in type(exc).__mro__)
    message = f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else 'no detail'}"
    if "companynotfound" in names:
        return CliError("company_not_found", f"No SEC issuer matches {target!r}.", target=target)
    if isinstance(exc, (TimeoutError, ConnectionError)) or any(h in names for h in _NETWORK_HINTS):
        return CliError("network_error", message, target=target, retryable=True)
    return CliError("sec_error", message, target=target)


def report_error(tracker: RunTracker, exc: Exception, target: str | None = None) -> None:
    """Record an exception on the tracker; a missing SEC identity aborts the whole run."""
    err = translate_error(exc, target)
    if err.code == "missing_edgar_identity":
        raise err
    tracker.error(
        err.code,
        err.message,
        target=err.target,
        retryable=err.retryable,
        candidates=err.candidates,
    )


def for_each_target(
    tracker: RunTracker,
    targets: Sequence[str],
    func: Callable[[str], list[dict[str, Any]]],
) -> None:
    """Collect records per target, isolating failures so one bad target never aborts others."""
    for target in targets:
        try:
            tracker.extend(func(target))
        except Exception as exc:
            report_error(tracker, exc, target)


# --------------------------------------------------------------------------- argparse helpers


def iso_date(value: str) -> str:
    """Argparse type: validate a YYYY-MM-DD date."""
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!r}") from exc


def positive_int(value: str) -> int:
    """Argparse type: validate an integer of at least 1."""
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}") from exc
    if number < 1:
        raise argparse.ArgumentTypeError(f"expected a value >= 1, got {number}")
    return number


def split_values(values: Sequence[str] | None, *, upper: bool = True) -> list[str]:
    """Flatten repeatable and comma-separated option values."""
    out = [part.strip() for raw in values or [] for part in raw.split(",") if part.strip()]
    return [v.upper() for v in out] if upper else out


def add_period_args(parser: argparse.ArgumentParser) -> None:
    """Attach the calendar filing-date selectors shared by single-filing commands."""
    parser.add_argument("--year", type=int, help="Calendar year the filing was FILED.")
    parser.add_argument(
        "--quarter", type=int, choices=[1, 2, 3, 4], help="Calendar quarter the filing was FILED."
    )


# --------------------------------------------------------------------------- issuers


@dataclass(slots=True)
class Issuer:
    """A resolved SEC issuer and its underlying edgartools `Company`."""

    ticker: str | None
    cik: str
    company: Any

    @property
    def tickers(self) -> list[str]:
        """All tickers SEC associates with the issuer."""
        return [str(t) for t in (self.company.tickers or [])]


def resolve_issuer(target: str) -> Issuer:
    """Resolve a ticker or CIK, raising `company_not_found` for unknown issuers."""
    if is_accession(target):
        raise CliError(
            "invalid_issuer",
            "Expected a ticker or CIK, not an accession number.",
            target=target,
            exit_code=EXIT_USAGE,
        )
    symbol = normalize_edgar_symbol(target)

    def load() -> Any:
        from edgar import Company

        company = Company(symbol)
        return None if company.not_found else company

    company = sec_call(load)
    if company is None:
        raise CliError("company_not_found", f"No SEC issuer matches {target!r}.", target=target)
    tickers = [str(t) for t in (company.tickers or [])]
    dashed = symbol.replace(".", "-")
    ticker = dashed if dashed in tickers else (tickers[0] if tickers else None)
    return Issuer(ticker=ticker, cik=canonical_cik(company.cik), company=company)


def ticker_for_cik(cik: str) -> str | None:
    """Best-effort primary ticker lookup for a CIK."""
    try:

        def lookup() -> str:
            from edgar.reference.tickers import find_ticker

            return find_ticker(int(cik))

        with suppress_library_noise():
            return lookup() or None
    except Exception:
        return None


# --------------------------------------------------------------------------- filings


def list_filings(
    issuer: Issuer,
    *,
    forms: Sequence[str] = (),
    start: str | None = None,
    end: str | None = None,
    amendments: bool = True,
    year: int | None = None,
    quarter: int | None = None,
) -> list[Any]:
    """List an issuer's filings newest-first, filtered by form and filing date."""
    kwargs: dict[str, Any] = {"amendments": amendments or any(f.endswith("/A") for f in forms)}
    if forms:
        kwargs["form"] = list(forms)
    found = sec_call(lambda: list(issuer.company.get_filings(**kwargs) or []))
    selected = []
    for filing in found:
        filed = str(filing.filing_date)
        if (start and filed < start) or (end and filed > end):
            continue
        if year is not None and int(filed[:4]) != year:
            continue
        if quarter is not None and (int(filed[5:7]) + 2) // 3 != quarter:
            continue
        selected.append(filing)
    selected.sort(key=lambda f: str(f.filing_date), reverse=True)
    return selected


def _filing_url(filing: Any) -> str | None:
    for attr in ("filing_url", "homepage_url"):
        try:
            url = sec_call(getattr, filing, attr, None)
        except CliError:
            raise
        except Exception:
            continue
        if url:
            return str(url)
    return None


@dataclass(slots=True)
class FilingRef:
    """Filing identity that can be rebuilt from cache metadata, loading the filing lazily."""

    ticker: str | None
    cik: str
    accession: str
    form: str
    filed: str
    url: str | None
    artifacts: dict[str, dict[str, Any]] = field(default_factory=dict)
    _filing: Any = None
    _obj: Any = None

    @property
    def filing(self) -> Any:
        """The live edgartools filing, fetched on first access."""
        if self._filing is None:
            self._filing = _load_accession(self.accession)
        return self._filing

    @property
    def obj(self) -> Any:
        """The parsed edgartools form object, or None if the form has none."""
        if self._obj is None:
            self._obj = sec_call(self.filing.obj)
        return self._obj

    @property
    def stem(self) -> str:
        """Filename stem `<FORM>_<FILED>_<ACCESSION>`."""
        return f"{safe_component(self.form)}_{self.filed}_{self.accession}"

    def source(self) -> dict[str, Any]:
        """Provenance block for emitted records."""
        return {
            "provider": "sec",
            "accession": self.accession,
            "filed": self.filed,
            "url": self.url,
        }

    def identity(self) -> dict[str, Any]:
        """Common identity fields for emitted records."""
        return {
            "ticker": self.ticker,
            "cik": self.cik,
            "accession": self.accession,
            "form": self.form,
            "filed": self.filed,
        }


def _load_accession(accession: str) -> Any:
    def load() -> Any:
        from edgar import get_by_accession_number

        return get_by_accession_number(accession)

    filing = sec_call(load)
    if filing is None:
        raise CliError("filing_not_found", f"No SEC filing has accession {accession}.")
    return filing


def filing_ref(filing: Any, *, ticker: str | None = None) -> FilingRef:
    """Build a `FilingRef` from a live edgartools filing."""
    cik = canonical_cik(filing.cik)
    return FilingRef(
        ticker=ticker or ticker_for_cik(cik),
        cik=cik,
        accession=str(filing.accession_no),
        form=str(filing.form),
        filed=str(filing.filing_date),
        url=_filing_url(filing),
        _filing=filing,
    )


def _cached_ref(root: Path, accession: str) -> FilingRef | None:
    for path in (root / "issuers").glob(f"*/filings/*_{accession}.json"):
        meta = read_json_locked(path)
        if isinstance(meta, dict) and all(meta.get(k) for k in ("cik", "form", "filed")):
            return FilingRef(
                ticker=meta.get("ticker"),
                cik=meta["cik"],
                accession=accession,
                form=meta["form"],
                filed=meta["filed"],
                url=meta.get("url"),
                artifacts=meta.get("artifacts") or {},
            )
    return None


def select_filing(
    target: str,
    *,
    forms: Sequence[str],
    year: int | None = None,
    quarter: int | None = None,
    on_or_before: str | None = None,
    root: Path | None = None,
) -> FilingRef:
    """Resolve an accession, or the newest original filing matching issuer selectors.

    Accessions already described in the cache are resolved without touching the network.
    """
    if is_accession(target):
        accession = normalize_accession(target)
        cached = _cached_ref(root, accession) if root is not None else None
        return cached or filing_ref(_load_accession(accession))
    issuer = resolve_issuer(target)
    if not forms:
        raise CliError(
            "missing_form",
            "--form is required when selecting a filing by issuer.",
            target=target,
            exit_code=EXIT_USAGE,
        )
    filings = list_filings(
        issuer, forms=forms, end=on_or_before, amendments=False, year=year, quarter=quarter
    )
    if not filings:
        nearby = list_filings(issuer, forms=forms, amendments=False)[:5]
        raise CliError(
            "filing_not_found",
            f"No {'/'.join(forms)} filing matches the selectors.",
            target=target,
            candidates=[
                {"accession": f.accession_no, "form": f.form, "filed": str(f.filing_date)}
                for f in nearby
            ],
        )
    return filing_ref(filings[0], ticker=issuer.ticker)


# --------------------------------------------------------------------------- full-text search


@dataclass(slots=True)
class EftsResult:
    """Hits gathered by `efts_collect`, with what is needed to judge their completeness.

    ``total`` is the server's document count for the whole query, which EFTS saturates at
    10,000. ``truncated`` means documents exist, or may exist, that were never examined.
    """

    hits: list[Any] = field(default_factory=list)
    total: int = 0
    scanned: int = 0
    truncated: bool = False
    errors: list[CliError] = field(default_factory=list)


def _efts_transient(exc: Exception) -> bool:
    """Whether a retry may help; EFTS often reports transient failures as HTTP 200 error bodies."""
    response = getattr(exc, "response", None)
    status = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
    if status is not None:
        return status in (200, 429) or status >= 500
    return isinstance(exc, json.JSONDecodeError) or translate_error(exc).retryable


def _efts_call(call: Callable[[], T]) -> T:
    for attempt in range(_EFTS_ATTEMPTS):
        try:
            sec_rate_limit()
            with suppress_library_noise():
                return call()
        except Exception as exc:
            if not _efts_transient(exc):
                raise translate_error(exc) from exc
            if attempt + 1 == _EFTS_ATTEMPTS:
                raise CliError("efts_failed", f"EFTS search failed: {exc}", retryable=True) from exc
            time.sleep(2**attempt)
    raise AssertionError("unreachable")


def efts_search(
    query: str,
    *,
    forms: Sequence[str] | None = None,
    items: Sequence[str] | None = None,
    cik: str | None = None,
    start: str | None = None,
    end: str | None = None,
) -> Any:
    """Return the first EFTS result page, retrying transient failures.

    Callers must have configured the SEC identity.
    """

    def call() -> Any:
        import edgar

        return edgar.search_filings(
            query,
            forms=list(forms) if forms else None,
            items=list(items) if items else None,
            cik=cik,
            start_date=start,
            end_date=end,
            limit=100,
        )

    return _efts_call(call)


def efts_collect(
    query: str,
    *,
    forms: Sequence[str] | None = None,
    items: Sequence[str] | None = None,
    cik: str | None = None,
    start: str | None = None,
    end: str | None = None,
    limit: int | None = None,
    window_cap: int = EFTS_WINDOW_CAP,
    max_scan: int = EFTS_MAX_RESULTS,
) -> EftsResult:
    """Collect unique EFTS document hits, verifying `items` on every hit.

    EFTS applies its ``items`` parameter to some queries and silently ignores it for others, so
    it only narrows the scan. A request for at most `window_cap` hits without `items` is served
    from the top of the relevance ranking. Anything deeper that matches `window_cap` or more
    documents bisects the filing-date range, and then returns hits newest first.

    Args:
        query: EFTS query text; may be empty when `items` is given.
        forms: Form types to match.
        items: 8-K item codes, any of which a hit must carry.
        cik: Restrict to one filer.
        start: First filing date; open ranges begin when the index does, in 2001.
        end: Last filing date.
        limit: Maximum hits to return.
        window_cap: Document count at which a date window is split.
        max_scan: Maximum documents to examine.
    """
    wanted = set(items or ())
    splittable = bool(wanted) or limit is None or limit > window_cap
    was_split = False
    out = EftsResult()
    seen: set[tuple[str, str | None]] = set()
    windows = [(start, end)]
    first = True

    def full() -> bool:
        return (limit is not None and len(out.hits) >= limit) or len(seen) >= max_scan

    while windows and not full():
        low, high = windows.pop()
        target = f"{query} {low or ''}:{high or ''}".strip()
        try:
            page = efts_search(query, forms=forms, items=items, cik=cik, start=low, end=high)
        except CliError as exc:
            exc.target = target
            out.errors.append(exc)
            continue
        window_total = page.total
        if first:
            out.total, first = window_total, False
        if splittable and window_total >= window_cap:
            begin = date.fromisoformat(low or _EFTS_EPOCH)
            # EFTS dates filings in US Eastern time, so tomorrow covers every time zone.
            finish = date.fromisoformat(high) if high else date.today() + timedelta(days=1)
            if begin < finish:
                middle = begin + (finish - begin) // 2
                after = middle + timedelta(days=1)
                windows.append((begin.isoformat(), middle.isoformat()))
                windows.append((after.isoformat(), finish.isoformat()))
                was_split = True
                continue
        before, failed = len(seen), False
        while page is not None and len(page):
            for hit in page:
                if full():
                    break
                key = (hit.accession_number, hit.document_id)
                if key in seen:
                    continue
                seen.add(key)
                if not wanted or wanted.intersection(hit.items or ()):
                    out.hits.append(hit)
            if full() or len(seen) - before >= window_total:
                break
            try:
                page = _efts_call(page.next)
            except CliError as exc:
                exc.target = target
                out.errors.append(exc)
                failed = True
                break
        # A saturated total hides an unknown remainder; repeated hits mean paging skipped others.
        complete = len(seen) - before >= window_total and window_total < EFTS_MAX_RESULTS
        if full():
            unread = bool(windows) and out.total >= EFTS_MAX_RESULTS
            out.truncated = out.truncated or not complete or len(seen) < out.total or unread
        elif not complete and not failed:
            out.truncated = True
    out.scanned = len(seen)
    if was_split:
        out.hits.sort(key=lambda hit: hit.filed or "", reverse=True)
    return out


def report_efts(tracker: RunTracker, result: EftsResult, target: str) -> None:
    """Report failed EFTS windows as errors and incomplete coverage as `results_truncated`."""
    for err in result.errors:
        report_error(tracker, err, target)
    if result.truncated:
        total = f"{result.total}{'+' if result.total >= EFTS_MAX_RESULTS else ''}"
        tracker.warn(
            "results_truncated",
            f"Kept {len(result.hits)} hits from {result.scanned} of {total} indexed documents; "
            "raise --limit or narrow the query or date range.",
            target=target,
            extra={
                "returned": len(result.hits),
                "scanned": result.scanned,
                "server_total": result.total,
            },
        )


# --------------------------------------------------------------------------- cached artifacts


def _filings_dir(root: Path, ref: FilingRef) -> Path:
    return cik_dir(root, ref.cik) / "filings"


def _store(root: Path, ref: FilingRef, path: Path, text: str, extra: dict[str, Any]) -> None:
    """Write an artifact, then its metadata, so metadata never points at a missing file."""
    write_text_atomic(path, text)
    meta_path = path.parent / f"{ref.stem}.json"
    with file_lock(meta_path.with_suffix(".lock")):
        meta = read_json_locked(meta_path, default={})
        artifacts = meta.get("artifacts") if isinstance(meta, dict) else None
        artifacts = {**(artifacts or {}), path.name: extra}
        write_json_atomic(meta_path, {**ref.identity(), "url": ref.url, "artifacts": artifacts})
    ref.artifacts = artifacts


def _is_cached(path: Path, force: bool) -> bool:
    return not force and path.is_file() and path.stat().st_size > 0


def _artifact(
    ref: FilingRef, path: Path, kind: str, cached: bool, extra: dict[str, Any]
) -> dict[str, Any]:
    return artifact_record(
        artifact_type=kind,
        path=path,
        media_type=_MARKDOWN,
        cached=cached,
        ticker=ref.ticker,
        cik=ref.cik,
        source=ref.source(),
        extra={"accession": ref.accession, "form": ref.form, "filed": ref.filed, **extra},
    )


def fetch_document(root: Path, ref: FilingRef, *, force: bool = False) -> dict[str, Any]:
    """Cache a filing's primary document as Markdown and return its artifact record."""
    path = _filings_dir(root, ref) / f"{ref.stem}.md"
    cached = _is_cached(path, force)
    if not cached:
        text = sec_call(ref.filing.markdown)
        if not text or not text.strip():
            raise CliError(
                "empty_document",
                "Primary document produced no Markdown; list exhibits and fetch one instead.",
            )
        _store(root, ref, path, text, {})
    return _artifact(ref, path, "filing", cached, {})


def list_exhibits(ref: FilingRef) -> list[dict[str, Any]]:
    """Describe every document attached to a filing."""
    rows = []
    for att in sec_call(lambda: list(ref.filing.attachments)):
        size = att.size
        if size is None and getattr(att, "sgml_document", None) is not None:
            # Content is already in memory from the SGML submission; no extra request.
            with suppress_library_noise():
                content = att.content
            if content is not None:
                size = len(content.encode("utf-8") if isinstance(content, str) else content)
        seq = str(att.sequence_number or "").strip()
        rows.append(
            {
                "kind": "exhibit",
                **ref.identity(),
                "seq": int(seq) if seq.isdigit() else None,
                "document": att.document or None,
                "exhibit_type": att.document_type or None,
                "description": att.description or None,
                "size": size,
                "is_binary": bool(att.is_binary()),
                "source": {**ref.source(), "url": att.url},
            }
        )
    return rows


def _match_exhibit(attachments: Sequence[Any], selector: str) -> Any:
    want = selector.strip().upper()
    if re.fullmatch(r"\d+(\.\d+)?", want):
        want = f"EX-{want}"

    def kind(att: Any) -> str:
        return str(att.document_type or "").upper()

    matches = [a for a in attachments if str(a.document or "").upper() == want]
    matches = matches or [a for a in attachments if kind(a) == want]
    matches = matches or [a for a in attachments if kind(a).startswith(f"{want}.")]
    if len(matches) == 1:
        return matches[0]
    pool = matches or attachments
    raise CliError(
        "ambiguous_exhibit" if matches else "exhibit_not_found",
        f"{len(matches)} exhibits match {selector!r}; select one by document filename."
        if matches
        else f"No exhibit matches {selector!r}.",
        candidates=[
            {"exhibit_type": a.document_type, "document": a.document}
            for a in pool
            if matches or not kind(a).startswith(("EX-101", "XML", "GRAPHIC"))
        ],
    )


def fetch_exhibit(
    root: Path, ref: FilingRef, selector: str, *, force: bool = False
) -> dict[str, Any]:
    """Cache one exhibit, selected by type (`EX-10.1`) or filename, as Markdown."""
    if not force:
        want = selector.strip().upper()
        for name, extra in ref.artifacts.items():
            path = _filings_dir(root, ref) / name
            keys = {str(extra.get(k) or "").upper() for k in ("exhibit_type", "document")}
            if want and (want in keys or f"EX-{want}" in keys) and _is_cached(path, force):
                return _artifact(ref, path, "exhibit", True, extra)
    attachments = sec_call(lambda: list(ref.filing.attachments))
    att = _match_exhibit(attachments, selector)
    extra = {"exhibit_type": att.document_type, "document": att.document}
    unique = sum(a.document_type == att.document_type for a in attachments) == 1
    label = safe_component(att.document_type if unique else att.document)
    path = _filings_dir(root, ref) / f"{ref.stem}__{label}.md"
    cached = _is_cached(path, force)
    if not cached:
        if att.is_binary():
            raise CliError(
                "binary_exhibit", f"{att.document} is binary; download it from {att.url}."
            )
        text = sec_call(att.markdown) or sec_call(lambda: att.content)
        if isinstance(text, bytes):
            text = text.decode("utf-8", errors="replace")
        if not text or not text.strip():
            raise CliError("empty_document", f"Exhibit {att.document} produced no text.")
        # A type that repeats is stored by filename only, so a later type lookup stays ambiguous.
        _store(root, ref, path, text, extra if unique else {**extra, "exhibit_type": None})
    return _artifact(ref, path, "exhibit", cached, extra)


# --------------------------------------------------------------------------- sections


def section_items(ref: FilingRef) -> list[str]:
    """Return a filing's canonical item labels, or raise if the form is not item-addressable."""
    obj = ref.obj
    with suppress_library_noise():
        items = getattr(obj, "items", None)
        labels = [str(i) for i in items] if isinstance(items, (list, tuple)) else []
    if not labels or not hasattr(obj, "__getitem__"):
        raise CliError(
            "not_item_addressable",
            f"{ref.form} {ref.accession} has no addressable items; fetch the full filing.",
        )
    return labels


def _lookup_key(label: str, key: str) -> str:
    """Always look 10-Q items up part-qualified so Part II can never stand in for Part I."""
    match = re.fullmatch(r"part_(i{1,2})_item_(\w+)", key)
    if match and not label.lower().startswith("part"):
        return f"Part {match.group(1).upper()}, Item {match.group(2).upper()}"
    return label


def fetch_section(
    root: Path, ref: FilingRef, item: str, *, force: bool = False
) -> tuple[dict[str, Any], str]:
    """Cache one filing section and return its artifact record and text."""
    key = canonical_item_key(item, form=ref.form)
    path = _filings_dir(root, ref) / f"{ref.stem}__{key}.md"
    if _is_cached(path, force) and path.name in ref.artifacts:
        extra = ref.artifacts[path.name]
        return _artifact(ref, path, "section", True, extra), path.read_text(encoding="utf-8")
    labels = section_items(ref)
    label = next((x for x in labels if canonical_item_key(x, form=ref.form) == key), None)
    text = ""
    if label is not None:
        obj, lookup = ref.obj, _lookup_key(label, key)
        with suppress_library_noise():
            text = str(obj[lookup] or "")
    if label is None or not text.strip():
        raise CliError(
            "section_not_found",
            f"Item {item!r} is absent or empty in {ref.form} {ref.accession}.",
            candidates=labels,
        )
    extra = {"item": _lookup_key(label, key)}
    _store(root, ref, path, text, extra)
    return _artifact(ref, path, "section", False, extra), text
