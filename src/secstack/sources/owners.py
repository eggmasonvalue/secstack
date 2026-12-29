"""Ownership data: Form 4 insiders, Schedule 13D/G blocks, and 13F institutional holdings.

13F records carry share counts only; dollar values are used internally for ordering and
weights but are never emitted. QoQ share changes are as reported and not split-adjusted.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote

from secstack.core import (
    EXIT_USAGE,
    CliError,
    RunTracker,
    canonical_cik,
    configure_edgar_identity,
    is_cik,
    normalize_accession,
    normalize_edgar_symbol,
    normalize_yahoo_symbol,
    sec_rate_limit,
    suppress_library_noise,
)
from secstack.core.http import fetch_json, fetch_text

BASE_13F = "https://13f.info"
FORMS_13D = ("SCHEDULE 13D", "SCHEDULE 13D/A", "SC 13D", "SC 13D/A")
FORMS_13G = ("SCHEDULE 13G", "SCHEDULE 13G/A", "SC 13G", "SC 13G/A")

# Managers have 45 days after quarter end to file; allow slack for weekends and ingestion.
_FILING_WINDOW = timedelta(days=50)
_MAX_QUARTER_LOOKBACK = 8
_QUARTER_ENDS = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}
_CUSIP_RE = re.compile(r"^(?=.*\d)[0-9A-Z*@#]{8}\d$")
_SECURITY_RE = re.compile(r"^(\S{1,12}) - (.+)$")
_AMENDMENT_RE = re.compile(r"<(?:\w+:)?amendmentNo>\s*(\d+)\s*<")

Progress = Callable[[str], None]


def _silent(_message: str) -> None:
    return None


# --------------------------------------------------------------------------- shared helpers


def _number(raw: Any) -> int | float | None:
    """Parse a numeric value without rounding, keeping integers integral."""
    if raw is None:
        return None
    try:
        dec = Decimal(str(raw).replace(",", "").strip())
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    return int(dec) if dec == dec.to_integral_value() else float(dec)


def _fraction(points: Any) -> float | None:
    """Convert percentage points (9.47) to a decimal fraction (0.0947)."""
    value = _number(points)
    return None if value is None else float(Decimal(str(value)) / 100)


def _iso_date(raw: Any) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    match = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})$", text)
    if match:
        month, day, year = (int(part) for part in match.groups())
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            return None
    match = re.match(r"^\d{4}-\d{2}-\d{2}", text)
    return match.group(0) if match else None


def _sum_optional(values: Iterable[int | float | None]) -> int | float | None:
    present = [value for value in values if value is not None]
    return sum(present) if present else None


def _qoq(current: Any, prior: Any) -> dict[str, Any]:
    change = None if current is None or prior is None else current - prior
    return {
        "prior_shares": prior,
        "qoq_share_change": change,
        "qoq_share_change_fraction": change / prior if change is not None and prior else None,
    }


# --------------------------------------------------------------------------- SEC EDGAR


def _open_company(target: str) -> Any:
    """Resolve a ticker or CIK to an edgartools Company."""
    symbol = normalize_edgar_symbol(target).replace(".", "-")
    configure_edgar_identity()
    sec_rate_limit()
    with suppress_library_noise():
        from edgar import Company
        from edgar.exceptions import CompanyNotFoundError

        try:
            company = Company(symbol)
            _ = company.name  # Force the lookup so failures surface here.
        except CompanyNotFoundError as exc:
            raise CliError(
                "company_not_found", f"No SEC registrant found for {target!r}.", target=target
            ) from exc
        except Exception as exc:
            raise CliError(
                "sec_fetch_failed", f"SEC company lookup failed: {exc}", target=target
            ) from exc
    return company


def _company_filings(company: Any, target: str, **kwargs: Any) -> list[Any]:
    sec_rate_limit()
    with suppress_library_noise():
        try:
            filings = company.get_filings(**kwargs)
            return list(filings) if filings is not None else []
        except Exception as exc:
            raise CliError(
                "sec_fetch_failed",
                f"SEC filing index request failed: {exc}",
                target=target,
                retryable=True,
            ) from exc


def _ticker_of(company: Any, target: str) -> str | None:
    if not is_cik(target):
        return target.strip().upper()
    tickers = getattr(company, "tickers", None) or []
    return str(tickers[0]) if tickers else None


def _sec_source(filing: Any) -> dict[str, Any]:
    accession = str(filing.accession_no)
    folder = accession.replace("-", "")
    return {
        "provider": "sec",
        "form": filing.form,
        "accession": accession,
        "url": f"https://www.sec.gov/Archives/edgar/data/{int(filing.cik)}/{folder}/{accession}-index.html",
    }


def _xml_text(node: ET.Element | None, path: str) -> str | None:
    """Return text at path, reading through the form's optional <value> wrapper."""
    element = node.find(path) if node is not None else None
    if element is None:
        return None
    wrapped = element.find("value")
    text = (wrapped if wrapped is not None else element).text
    return text.strip() or None if text else None


def _xml_bool(raw: str | None) -> bool | None:
    return {"1": True, "true": True, "0": False, "false": False}.get((raw or "").lower())


def _parse_owner(node: ET.Element) -> dict[str, Any]:
    relation = node.find("reportingOwnerRelationship")
    flags = (
        ("isDirector", "director"),
        ("isOfficer", "officer"),
        ("isTenPercentOwner", "ten_percent_owner"),
        ("isOther", "other"),
    )
    cik = _xml_text(node, "reportingOwnerId/rptOwnerCik")
    return {
        "cik": canonical_cik(cik) if cik else None,
        "name": _xml_text(node, "reportingOwnerId/rptOwnerName"),
        "roles": [role for tag, role in flags if _xml_bool(_xml_text(relation, tag))],
        "officer_title": _xml_text(relation, "officerTitle"),
    }


def _parse_form4(xml: str, filing: Any, ticker: str | None) -> tuple[int, list[dict[str, Any]]]:
    """Return (issuer_cik, transaction records), one record per reported line.

    The XML is read directly because the edgartools tables drop the nature of ownership on
    derivative lines and issue an extra SEC request per reporting owner.
    """
    root = ET.fromstring(xml)
    issuer_cik = _xml_text(root, "issuer/issuerCik")
    if issuer_cik is None:
        raise ValueError("ownership document has no issuerCik")
    owners = [_parse_owner(node) for node in root.findall("reportingOwner")]
    plan_flag = _xml_bool(_xml_text(root, "aff10b5One"))
    records: list[dict[str, Any]] = []
    for table, path in (
        ("non_derivative", "nonDerivativeTable/nonDerivativeTransaction"),
        ("derivative", "derivativeTable/derivativeTransaction"),
    ):
        for node in root.findall(path):
            shares = _number(_xml_text(node, "transactionAmounts/transactionShares"))
            price = _number(_xml_text(node, "transactionAmounts/transactionPricePerShare"))
            has_value = shares is not None and price is not None
            records.append(
                {
                    "kind": "insider_transaction",
                    "ticker": ticker,
                    "cik": canonical_cik(issuer_cik),
                    "trade_date": _iso_date(_xml_text(node, "transactionDate")),
                    "filed": str(filing.filing_date),
                    "owners": owners,
                    "table": table,
                    "code": _xml_text(node, "transactionCoding/transactionCode"),
                    "acquired_disposed": _xml_text(
                        node, "transactionAmounts/transactionAcquiredDisposedCode"
                    ),
                    "security": _xml_text(node, "securityTitle"),
                    "shares": shares,
                    "price": price,
                    "value_usd": _number(Decimal(str(shares)) * Decimal(str(price)))
                    if has_value
                    else None,
                    "shares_after": _number(
                        _xml_text(node, "postTransactionAmounts/sharesOwnedFollowingTransaction")
                    ),
                    "direct_indirect": _xml_text(node, "ownershipNature/directOrIndirectOwnership"),
                    "nature_of_ownership": _xml_text(node, "ownershipNature/natureOfOwnership"),
                    "underlying_security": _xml_text(
                        node, "underlyingSecurity/underlyingSecurityTitle"
                    ),
                    "underlying_shares": _number(
                        _xml_text(node, "underlyingSecurity/underlyingSecurityShares")
                    ),
                    "exercise_price": _number(_xml_text(node, "conversionOrExercisePrice")),
                    "expiration_date": _iso_date(_xml_text(node, "expirationDate")),
                    "filing_10b5_1": plan_flag,
                    "accession": str(filing.accession_no),
                    "source": _sec_source(filing),
                }
            )
    return int(issuer_cik), records


def fetch_insiders(
    target: str,
    *,
    start: date,
    end: date,
    codes: set[str] | None,
    tracker: RunTracker,
    progress: Progress = _silent,
) -> list[dict[str, Any]]:
    """Fetch original Form 4 transactions filed in the range where target is the issuer."""
    company = _open_company(target)
    ticker = _ticker_of(company, target)
    filings = _company_filings(company, target, form="4", date=f"{start}:{end}", amendments=False)
    progress(f"{target}: {len(filings)} Form 4 filings")
    records: list[dict[str, Any]] = []
    for filing in filings:
        try:
            sec_rate_limit()
            with suppress_library_noise():
                xml = filing.xml()
            if not xml:
                raise ValueError("filing has no ownership XML")
            issuer_cik, rows = _parse_form4(xml, filing, ticker)
        except Exception as exc:
            tracker.error("form4_unavailable", f"{filing.accession_no}: {exc}", target=target)
            continue
        # The index also lists Form 4s this company filed as an owner of other issuers.
        if issuer_cik not in {int(company.cik), int(filing.cik)}:
            continue
        records.extend(row for row in rows if codes is None or row["code"] in codes)
    records.sort(key=lambda row: (row["trade_date"] or "", row["filed"]), reverse=True)
    return records


def _person_record(person: Any) -> dict[str, Any]:
    group = str(person.member_of_group or "").strip().lower()
    return {
        "cik": canonical_cik(person.cik) if person.cik else None,
        "name": person.name,
        "shares": person.aggregate_amount,
        "class_fraction": _fraction(person.percent_of_class),
        "sole_vote": person.sole_voting_power,
        "shared_vote": person.shared_voting_power,
        "sole_dispositive": person.sole_dispositive_power,
        "shared_dispositive": person.shared_dispositive_power,
        "group_member": {"a": True, "b": False}.get(group),
        "excluded_from_aggregate": bool(person.is_aggregate_exclude_shares),
    }


def _block_record(filing: Any, schedule: Any, xml: str, ticker: str | None) -> dict[str, Any]:
    is_13d = "13D" in filing.form
    amendment = _AMENDMENT_RE.search(xml)
    security = schedule.security_info
    return {
        "kind": "beneficial_ownership",
        "ticker": ticker,
        "cik": canonical_cik(schedule.issuer_info.cik or filing.cik),
        "accession": str(filing.accession_no),
        "form": filing.form,
        "is_amendment": filing.form.endswith("/A"),
        "amendment_number": int(amendment.group(1)) if amendment else schedule.amendment_number,
        "filed": str(filing.filing_date),
        "event_date": _iso_date(schedule.event_date),
        "cusip": security.cusip or schedule.issuer_info.cusip or None,
        "class_name": security.title or None,
        "rule_designation": getattr(schedule, "rule_designation", None) or None,
        "is_passive": not is_13d,
        "item4_purpose": (schedule.items.item4_purpose_of_transaction or None) if is_13d else None,
        "has_structured_data": bool(schedule.has_structured_data),
        "aggregation_basis": schedule.aggregation_basis,
        "total_shares": schedule.total_shares,
        "total_percent_fraction": _fraction(schedule.total_percent),
        "persons": [_person_record(person) for person in schedule.reporting_persons],
        "source": _sec_source(filing),
    }


def fetch_blocks(
    target: str,
    *,
    start: date | None,
    end: date | None,
    form: str,
    limit: int,
    tracker: RunTracker,
    progress: Progress = _silent,
) -> list[dict[str, Any]]:
    """Fetch the newest Schedule 13D/G filings in which target is the subject company."""
    company = _open_company(target)
    ticker = _ticker_of(company, target)
    forms = {"13D": FORMS_13D, "13G": FORMS_13G}.get(form, FORMS_13D + FORMS_13G)
    query: dict[str, Any] = {"form": list(forms)}
    if start or end:
        query["date"] = f"{start or ''}:{end or ''}"
    filings = _company_filings(company, target, **query)
    # A blank file number marks a filing made by this company as holder of another issuer;
    # subject filings carry the issuer's 005- number. This avoids opening thousands of
    # filings for asset managers. The issuer CIK is still verified below.
    subject = [f for f in filings if getattr(f, "file_number", None) != ""]
    subject.sort(key=lambda f: (str(f.filing_date), str(f.accession_no)), reverse=True)
    progress(f"{target}: {len(subject)} Schedule 13D/G filings as issuer")
    records: list[dict[str, Any]] = []
    for filing in subject:
        if len(records) >= limit:
            break
        try:
            sec_rate_limit()
            with suppress_library_noise():
                schedule = filing.obj()
                xml = filing.xml() or ""
                issuer = schedule.issuer_info.cik
                if issuer and int(issuer) not in {int(company.cik), int(filing.cik)}:
                    continue
                record = _block_record(filing, schedule, xml, ticker)
        except Exception as exc:
            tracker.error("schedule13_unavailable", f"{filing.accession_no}: {exc}", target=target)
            continue
        record["filings_matched"] = len(subject)
        records.append(record)
    return records


# --------------------------------------------------------------------------- 13f.info


@dataclass(slots=True)
class _Cell:
    order: str = ""
    title: str = ""
    href: str = ""
    text: str = ""


class _AnchorParser(HTMLParser):
    """Collect (href, text chunks) for every anchor."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.anchors: list[tuple[str, list[str]]] = []
        self._open = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Start a new anchor."""
        if tag == "a":
            self.anchors.append((dict(attrs).get("href") or "", []))
            self._open = True

    def handle_endtag(self, tag: str) -> None:
        """Close the current anchor."""
        if tag == "a":
            self._open = False

    def handle_data(self, data: str) -> None:
        """Collect non-empty text inside the current anchor."""
        text = " ".join(data.split())
        if self._open and text:
            self.anchors[-1][1].append(text)


class _ManagerPageParser(HTMLParser):
    """Extract the manager name and the rows of the filings table."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.name = ""
        self.rows: list[list[_Cell]] = []
        self._in_h1 = False
        self._in_table = False
        self._in_cell = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Track headings, table rows, cells, and filing links."""
        attr = dict(attrs)
        if tag == "h1":
            self._in_h1 = True
        elif tag == "table":
            self._in_table = attr.get("id") == "managerFilings"
        elif self._in_table and tag == "tr":
            self.rows.append([])
        elif self._in_table and tag == "td" and self.rows:
            cell = _Cell(order=attr.get("data-order") or "", title=attr.get("title") or "")
            self.rows[-1].append(cell)
            self._in_cell = True
        elif self._in_cell and tag == "a":
            self.rows[-1][-1].href = attr.get("href") or ""

    def handle_endtag(self, tag: str) -> None:
        """Leave the current heading, cell, or table."""
        if tag == "h1":
            self._in_h1 = False
        elif tag == "td":
            self._in_cell = False
        elif tag == "table":
            self._in_table = False

    def handle_data(self, data: str) -> None:
        """Accumulate heading and cell text."""
        text = " ".join(data.split())
        if not text:
            return
        if self._in_h1:
            self.name = f"{self.name} {text}".strip()
        elif self._in_cell:
            cell = self.rows[-1][-1]
            cell.text = f"{cell.text} {text}".strip()


@dataclass(slots=True, frozen=True)
class ManagerFiling:
    """One 13F filing listed on a manager's page."""

    accession: str
    period_end: str
    form_type: str
    filed: str


@dataclass(slots=True)
class Manager:
    """A 13F manager and its known filings, newest first."""

    cik: str
    name: str | None
    filings: list[ManagerFiling] = field(default_factory=list)

    def effective(self, period_end: str) -> list[ManagerFiling]:
        """Return the filings that together make up the report for a quarter.

        A restatement replaces everything filed before it; NEW HOLDINGS adds to it.
        """
        chosen: list[ManagerFiling] = []
        in_period = [f for f in self.filings if f.period_end == period_end]
        for filing in sorted(reversed(in_period), key=lambda f: f.filed):
            if filing.form_type == "NEW HOLDINGS":
                chosen.append(filing)
            elif filing.form_type in {"13F-HR", "RESTATEMENT"}:
                chosen = [filing]
        return chosen

    def has_full_report(self, period_end: str) -> bool:
        """Return whether a complete report, not just an add-on amendment, exists."""
        return any(f.form_type != "NEW HOLDINGS" for f in self.effective(period_end))

    def periods(self) -> list[str]:
        """Return quarter ends with a complete report, newest first."""
        ends = sorted({f.period_end for f in self.filings}, reverse=True)
        return [end for end in ends if self.has_full_report(end)]


@dataclass(slots=True, frozen=True)
class Security:
    """A security resolved to one CUSIP."""

    cusip: str
    ticker: str | None
    issuer: str | None


def quarter_end(year: int, quarter: int) -> date:
    """Return the last day of a calendar quarter."""
    month, day = _QUARTER_ENDS[quarter]
    return date(year, month, day)


def _prior_quarter(year: int, quarter: int) -> tuple[int, int]:
    return (year - 1, 4) if quarter == 1 else (year, quarter - 1)


def _year_quarter(period_end: str) -> tuple[int, int]:
    parsed = date.fromisoformat(period_end)
    return parsed.year, (parsed.month + 2) // 3


def _prior_end(period_end: str) -> str:
    return quarter_end(*_prior_quarter(*_year_quarter(period_end))).isoformat()


def _slug_accession(slug: str) -> str:
    match = re.search(r"\d{18}", slug)
    if not match:
        raise ValueError(f"no accession in 13f.info filing link {slug!r}")
    return normalize_accession(match.group(0))


def _data_rows(url: str) -> list[list[Any]]:
    payload = fetch_json(url)
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise CliError("upstream_schema_changed", f"Unexpected response shape from {url}")
    return rows


def autocomplete(query: str) -> list[dict[str, Any]]:
    """Return every security and manager candidate 13f.info offers for a query."""
    html, _, _ = fetch_text(f"{BASE_13F}/search/autocomplete?q={quote(query.strip())}")
    parser = _AnchorParser()
    parser.feed(html)
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for href, chunks in parser.anchors:
        match = re.match(r"^/(cusip|manager)/([0-9A-Za-z*@#]+)", href)
        if not match or not chunks or href in seen:
            continue
        seen.add(href)
        is_security = match.group(1) == "cusip"
        named = _SECURITY_RE.match(chunks[0]) if is_security else None
        detail = chunks[1] if len(chunks) > 1 else ""
        candidates.append(
            {
                "kind": "13f_candidate",
                "entity_type": "security" if is_security else "manager",
                "name": named.group(2) if named else chunks[0],
                "ticker": named.group(1) if named else None,
                "cusip": match.group(2).upper() if is_security else None,
                "class_name": (detail.partition(" - ")[2] or None) if is_security else None,
                "manager_cik": None if is_security else canonical_cik(match.group(2)),
                "url": f"{BASE_13F}{href}",
                "source": {"provider": "13f.info"},
            }
        )
    return candidates


def _brief(candidates: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = ("name", "ticker", "cusip", "class_name", "manager_cik")
    return [{k: c[k] for k in keys if c[k] is not None} for c in candidates[:10]]


def resolve_candidates(query: str) -> list[dict[str, Any]]:
    """Resolve a query to 13F candidates, raising when nothing matches."""
    candidates = autocomplete(query)
    if not candidates:
        raise CliError("no_match", f"No 13F security or manager matches {query!r}.", target=query)
    return candidates


def looks_like_cusip(value: str) -> bool:
    """Return whether value has the shape of a 9-character CUSIP."""
    return bool(_CUSIP_RE.match(value.strip().upper()))


def resolve_security(target: str) -> Security:
    """Resolve a CUSIP or exact ticker to one security, never guessing between matches."""
    raw = target.strip().upper()
    if looks_like_cusip(raw):
        for item in autocomplete(raw):
            if item["cusip"] == raw:
                return Security(raw, item["ticker"], item["name"])
        return Security(raw, None, None)
    # 13f.info lists live share classes with a hyphen; dotted symbols can be retired CUSIPs.
    offered: list[dict[str, Any]] = []
    for symbol in dict.fromkeys((normalize_yahoo_symbol(raw), raw)):
        securities = [c for c in autocomplete(symbol) if c["entity_type"] == "security"]
        exact = [c for c in securities if (c["ticker"] or "").upper() == symbol]
        if len(exact) == 1:
            return Security(exact[0]["cusip"], exact[0]["ticker"], exact[0]["name"])
        if exact:
            raise CliError(
                "ambiguous_ticker",
                f"{target!r} maps to {len(exact)} CUSIPs; rerun with one CUSIP.",
                target=target,
                candidates=_brief(exact),
            )
        offered.extend(securities)
    raise CliError(
        "ticker_not_found",
        f"No 13F security has the exact ticker {target!r}.",
        target=target,
        candidates=_brief(offered),
    )


def _manager_key(name: str) -> str:
    base = re.sub(r"\s*\([^)]*\)\s*$", "", name)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", base.casefold()).split())


def resolve_manager_cik(query: str) -> str:
    """Resolve a manager name or CIK to a 10-digit CIK, never guessing between matches."""
    if is_cik(query):
        return canonical_cik(query)
    managers = [c for c in autocomplete(query) if c["entity_type"] == "manager"]
    wanted = _manager_key(query)
    exact = [c for c in managers if _manager_key(c["name"]) == wanted]
    partial = [c for c in managers if wanted and wanted in _manager_key(c["name"])]
    for matches in (exact, partial):
        if len(matches) == 1:
            return matches[0]["manager_cik"]
    if not managers:
        raise CliError("manager_not_found", f"No 13F manager matches {query!r}.", target=query)
    raise CliError(
        "ambiguous_manager",
        f"{query!r} does not identify one manager; rerun with a CIK.",
        target=query,
        candidates=_brief(exact or partial or managers),
    )


def load_manager(cik: str) -> Manager:
    """Load a manager's name and filing list from 13f.info."""
    try:
        html, _, _ = fetch_text(f"{BASE_13F}/manager/{cik}")
    except CliError as exc:
        if exc.code == "http_404":
            raise CliError(
                "manager_not_found", f"No 13F manager has CIK {cik}.", target=cik
            ) from exc
        raise
    parser = _ManagerPageParser()
    parser.feed(html)
    filings = [
        ManagerFiling(
            accession=_slug_accession(row[0].href),
            period_end=row[0].order,
            form_type=(row[4].title or row[4].text).upper(),
            filed=row[5].order,
        )
        for row in parser.rows
        if len(row) >= 6 and row[0].href.startswith("/13f/")
    ]
    if not filings:
        raise CliError("no_filings", f"No 13F filings listed for manager CIK {cik}.", target=cik)
    return Manager(cik=cik, name=parser.name or None, filings=filings)


def _current_slugs(slugs: set[str]) -> set[str]:
    """Drop filings superseded by a restatement, judging by the filing link's suffix."""

    def suffix(slug: str) -> str:
        return re.split(r"-q[1-4]-\d{4}", slug)[-1]

    def order(slug: str) -> str:
        return _slug_accession(slug)[11:]

    restated = [s for s in slugs if "restatement" in suffix(s)]
    if not restated:
        return slugs
    latest = max(restated, key=order)
    kept = {latest}
    for slug in slugs:
        # Accession order is only meaningful between filings from the same submitter.
        earlier = slug[:10] == latest[:10] and order(slug) < order(latest)
        if "new-holdings" in suffix(slug) and not earlier:
            kept.add(slug)
    return kept


def _holder_positions(cusip: str, year: int, quarter: int) -> list[dict[str, Any]]:
    """Return one merged position per manager and option type for a quarter."""
    rows = _data_rows(f"{BASE_13F}/data/cusip/{cusip}/{year}/{quarter}")
    slugs: dict[str, set[str]] = {}
    for row in rows:
        slugs.setdefault(row[0][1], set()).add(row[1][1])
    current = {cik: _current_slugs(found) for cik, found in slugs.items()}
    merged: dict[tuple[str, str | None], dict[str, Any]] = {}
    for (name, cik, _), (period_end, slug), _value, shares, put_call in (r[:5] for r in rows):
        if slug not in current[cik]:
            continue
        key = (cik, put_call or None)
        entry = merged.setdefault(
            key,
            {
                "manager_name": name,
                "manager_cik": canonical_cik(cik),
                "put_call": put_call or None,
                "period_end": period_end,
                "shares": None,
                "accessions": [],
            },
        )
        entry["shares"] = _sum_optional((entry["shares"], _number(shares)))
        accession = _slug_accession(slug)
        if accession not in entry["accessions"]:
            entry["accessions"].append(accession)
    return list(merged.values())


def _latest_holders(cusip: str, target: str) -> tuple[int, int, list[dict[str, Any]]]:
    today = date.today()
    year, quarter = today.year, (today.month + 2) // 3
    while quarter_end(year, quarter) + _FILING_WINDOW > today:
        year, quarter = _prior_quarter(year, quarter)
    for _ in range(_MAX_QUARTER_LOOKBACK):
        positions = _holder_positions(cusip, year, quarter)
        if positions:
            return year, quarter, positions
        year, quarter = _prior_quarter(year, quarter)
    raise CliError(
        "no_13f_data",
        f"No 13F holders of CUSIP {cusip} in the last {_MAX_QUARTER_LOOKBACK} quarters.",
        target=target,
    )


def _warn_open_window(period_end: str, target: str, tracker: RunTracker) -> None:
    if date.fromisoformat(period_end) + _FILING_WINDOW > date.today():
        tracker.warn(
            "filing_window_open",
            f"13F filings for {period_end} are still arriving; results are incomplete.",
            target=target,
        )


def fetch_holders(
    target: str,
    *,
    period: tuple[int, int] | None,
    top: int,
    include_options: bool,
    tracker: RunTracker,
    progress: Progress = _silent,
) -> list[dict[str, Any]]:
    """Rank 13F managers by shares held, with share changes from the prior quarter."""
    security = resolve_security(target)
    cusip = security.cusip
    if period:
        year, quarter = period
        positions = _holder_positions(cusip, year, quarter)
        if not positions:
            raise CliError(
                "no_13f_data",
                f"No 13F holders of CUSIP {cusip} for {year} Q{quarter}.",
                target=target,
            )
        _warn_open_window(quarter_end(year, quarter).isoformat(), target, tracker)
    else:
        year, quarter, positions = _latest_holders(cusip, target)
    progress(f"{target}: {len(positions)} positions in CUSIP {cusip} for {year} Q{quarter}")
    prior: dict[tuple[str, str | None], Any] = {}
    try:
        for item in _holder_positions(cusip, *_prior_quarter(year, quarter)):
            prior[(item["manager_cik"], item["put_call"])] = item["shares"]
    except CliError as exc:
        tracker.warn(
            "prior_quarter_unavailable", f"QoQ changes omitted: {exc.message}", target=target
        )
    ranked = [p for p in positions if include_options or p["put_call"] is None]
    ranked.sort(key=lambda p: p["shares"] or 0, reverse=True)
    return [
        {
            "kind": "holder_13f",
            "ticker": security.ticker,
            "cusip": cusip,
            "period_end": item["period_end"],
            "year": year,
            "quarter": quarter,
            "rank": rank,
            "manager_name": item["manager_name"],
            "manager_cik": item["manager_cik"],
            "put_call": item["put_call"],
            "shares": item["shares"],
            # No prior row may mean a new position or a manager that did not file: stay null.
            **_qoq(item["shares"], prior.get((item["manager_cik"], item["put_call"]))),
            "positions_total": len(ranked),
            "accession": item["accessions"][0],
            "source": {
                "provider": "13f.info",
                "accession": item["accessions"][0],
                "accessions": item["accessions"],
            },
        }
        for rank, item in enumerate(ranked[:top], 1)
    ]


def _portfolio(filings: Sequence[ManagerFiling]) -> dict[tuple[str, str | None], dict[str, Any]]:
    """Merge the filings that make up one quarter into positions by CUSIP and option type."""
    merged: dict[tuple[str, str | None], dict[str, Any]] = {}
    for filing in filings:
        digits = filing.accession.replace("-", "")
        for row in _data_rows(f"{BASE_13F}/data/13f/{digits}"):
            ticker, issuer, class_name, cusip, value, points, shares, principal, put_call = row[:9]
            entry = merged.setdefault(
                (cusip, put_call or None),
                {
                    "ticker": ticker or None,
                    "issuer": issuer,
                    "class_name": class_name,
                    "cusip": cusip,
                    "put_call": put_call or None,
                    "shares": None,
                    "principal": None,
                    "weight": None,
                    "value": 0,
                    "accessions": [],
                },
            )
            entry["shares"] = _sum_optional((entry["shares"], _number(shares)))
            entry["principal"] = _sum_optional((entry["principal"], _number(principal)))
            entry["weight"] = _sum_optional((entry["weight"], _fraction(points)))
            entry["value"] += _number(value) or 0
            if filing.accession not in entry["accessions"]:
                entry["accessions"].append(filing.accession)
    if len(filings) > 1:
        # Published weights are per filing; restate them over the combined portfolio.
        total = sum(e["value"] for e in merged.values() if e["put_call"] is None)
        for entry in merged.values():
            usable = total and entry["put_call"] is None
            entry["weight"] = entry["value"] / total if usable else None
    return merged


def _select_period(available: Sequence[str], period: tuple[int, int] | None, target: str) -> str:
    wanted = quarter_end(*period).isoformat() if period else (available[0] if available else None)
    if wanted is None or wanted not in available:
        raise CliError(
            "no_13f_data",
            f"No complete 13F holdings report for {wanted or 'any quarter'}.",
            target=target,
            candidates=list(available[:8]),
        )
    return wanted


def fetch_manager_aggregate(
    query: str,
    *,
    period: tuple[int, int] | None,
    top: int,
    tracker: RunTracker,
    progress: Progress = _silent,
) -> list[dict[str, Any]]:
    """Return a manager's holdings by position size, with prior-quarter share changes."""
    manager = load_manager(resolve_manager_cik(query))
    period_end = _select_period(manager.periods(), period, query)
    year, quarter = _year_quarter(period_end)
    holdings = _portfolio(manager.effective(period_end))
    progress(f"{manager.name}: {len(holdings)} positions at {period_end}")
    prior: dict[tuple[str, str | None], dict[str, Any]] | None = None
    prior_end = _prior_end(period_end)
    if manager.has_full_report(prior_end):
        try:
            prior = _portfolio(manager.effective(prior_end))
        except CliError as exc:
            tracker.warn(
                "prior_quarter_unavailable", f"QoQ changes omitted: {exc.message}", target=query
            )
    records = []
    ranked = sorted(holdings.items(), key=lambda pair: pair[1]["value"], reverse=True)
    for key, item in ranked[:top]:
        prior_shares = None
        if prior is not None and item["shares"] is not None:
            # The full prior report was read, so a missing line is a reported zero.
            prior_shares = prior[key]["shares"] if key in prior else 0
        records.append(
            {
                "kind": "holding_13f",
                "manager_name": manager.name,
                "manager_cik": manager.cik,
                "period_end": period_end,
                "year": year,
                "quarter": quarter,
                "ticker": item["ticker"],
                "issuer": item["issuer"],
                "class_name": item["class_name"],
                "cusip": item["cusip"],
                "put_call": item["put_call"],
                "shares": item["shares"],
                **_qoq(item["shares"], prior_shares),
                "principal": item["principal"],
                "weight_fraction": item["weight"],
                "view": "aggregate",
                "holdings_total": len(holdings),
                "accession": item["accessions"][0],
                "source": {
                    "provider": "13f.info",
                    "accession": item["accessions"][0],
                    "accessions": item["accessions"],
                },
            }
        )
    return records


def fetch_manager_sec_lines(
    query: str,
    *,
    period: tuple[int, int] | None,
    top: int,
    progress: Progress = _silent,
) -> list[dict[str, Any]]:
    """Return a manager's raw 13F information-table lines from SEC EDGAR."""
    cik = resolve_manager_cik(query)
    company = _open_company(cik)
    filings = _company_filings(company, query, form=["13F-HR", "13F-HR/A"])
    ends = sorted({e for f in filings if (e := _iso_date(f.report_date))}, reverse=True)
    period_end = _select_period(ends, period, query)
    year, quarter = _year_quarter(period_end)
    in_period = [f for f in filings if _iso_date(f.report_date) == period_end]
    in_period.sort(key=lambda f: (str(f.filing_date), str(f.accession_no)))
    parts: list[tuple[Any, Any]] = []
    name = None
    try:
        for filing in in_period:
            sec_rate_limit()
            with suppress_library_noise():
                report = filing.obj()
                table = report.raw_infotable
                name = report.management_company_name or name
                adds = "NEW" in str(report.amendment_type or "").upper()
            if table is None:
                raise ValueError(f"{filing.accession_no} has no readable information table")
            parts = [*parts, (filing, table)] if adds else [(filing, table)]
    except Exception as exc:
        raise CliError("sec_13f_unavailable", f"SEC 13F parse failed: {exc}", target=query) from exc
    lines = [(filing, row) for filing, table in parts for row in table.to_dict("records")]
    progress(f"{name}: {len(lines)} SEC lines at {period_end}")

    def put_call(row: dict[str, Any]) -> str | None:
        return str(row.get("PutCall") or "").strip().lower() or None

    total = sum(row["Value"] for _, row in lines if put_call(row) is None)
    lines.sort(key=lambda line: line[1]["Value"], reverse=True)
    records = []
    for filing, row in lines[:top]:
        is_principal = row.get("Type") == "Principal"
        amount = row["SharesPrnAmount"]
        shares = None if is_principal else amount
        weighted = total and put_call(row) is None
        records.append(
            {
                "kind": "holding_13f",
                "manager_name": name,
                "manager_cik": cik,
                "period_end": period_end,
                "year": year,
                "quarter": quarter,
                "ticker": row.get("Ticker"),
                "issuer": row["Issuer"],
                "class_name": row["Class"],
                "cusip": row["Cusip"],
                "put_call": put_call(row),
                "shares": shares,
                # Lines split by discretion have no stable identity across quarters.
                **_qoq(shares, None),
                "principal": amount if is_principal else None,
                "weight_fraction": row["Value"] / total if weighted else None,
                "discretion": row.get("InvestmentDiscretion") or None,
                "other_managers": re.findall(r"[^,\s]+", str(row.get("OtherManager") or "")),
                "voting": {
                    "sole": row.get("SoleVoting"),
                    "shared": row.get("SharedVoting"),
                    "none": row.get("NonVoting"),
                },
                "view": "sec_line",
                "holdings_total": len(lines),
                "accession": str(filing.accession_no),
                "source": _sec_source(filing),
            }
        )
    return records


def fetch_position(query: str, ticker: str, *, quarters: int) -> list[dict[str, Any]]:
    """Track one manager's position in one security across its latest 13F quarters."""
    security = resolve_security(ticker)
    manager = load_manager(resolve_manager_cik(query))
    rows = _data_rows(f"{BASE_13F}/data/manager/{manager.cik}/cusip/{security.cusip}")
    if not rows:
        raise CliError(
            "no_position",
            f"{manager.name} has never reported CUSIP {security.cusip} on Form 13F.",
            target=ticker,
        )
    periods = manager.periods()
    accessions = {end: [f.accession for f in manager.effective(end)] for end in periods}
    held: dict[tuple[str, str | None], Any] = {}
    for (period_end, slug), _value, _points, shares, put_call, *_ in rows:
        if _slug_accession(slug) in accessions.get(period_end, ()):
            key = (period_end, put_call or None)
            held[key] = _sum_optional((held.get(key), _number(shares)))
    window = periods[:quarters]
    series = {put_call for end, put_call in held if end in window} or {None}
    records = []
    for period_end in window:
        prior_end = _prior_end(period_end)
        year, quarter = _year_quarter(period_end)
        for put_call in sorted(series, key=lambda value: value or ""):
            # A complete report without the line is a reported zero; no report is unknown.
            shares = held.get((period_end, put_call), 0)
            prior = held.get((prior_end, put_call), 0) if prior_end in accessions else None
            records.append(
                {
                    "kind": "position_13f",
                    "manager_name": manager.name,
                    "manager_cik": manager.cik,
                    "ticker": security.ticker,
                    "cusip": security.cusip,
                    "period_end": period_end,
                    "year": year,
                    "quarter": quarter,
                    "put_call": put_call,
                    "shares": shares,
                    **_qoq(shares, prior),
                    "accession": accessions[period_end][0],
                    "source": {
                        "provider": "13f.info",
                        "accession": accessions[period_end][0],
                        "accessions": accessions[period_end],
                    },
                }
            )
    return records


def parse_iso_date(raw: str) -> date:
    """Parse a YYYY-MM-DD command-line date."""
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError as exc:
        raise CliError(
            "invalid_date", f"Expected YYYY-MM-DD, got {raw!r}.", exit_code=EXIT_USAGE
        ) from exc
