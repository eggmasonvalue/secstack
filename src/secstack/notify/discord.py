"""Build and deliver Discord alerts from insider-scan JSONL records."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from secstack.core import EXIT_USAGE, CliError

SUPPORTED_KINDS = frozenset({"insider_purchase", "insider_cluster", "schedule_13d"})
MAX_EMBEDS = 10
MAX_MESSAGE_CHARS = 6000
MAX_FIELDS = 25
_ATTEMPTS = 4
_MAX_RETRY_SECONDS = 60.0


def read_records(source: str) -> list[dict[str, Any]]:
    """Read supported records from a JSONL (or JSON array) file, or stdin when ``-``."""
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8-sig")
        if text.lstrip().startswith("["):
            records = json.loads(text)
        else:
            records = [json.loads(line) for line in text.splitlines() if line.strip()]
    except (OSError, ValueError) as exc:
        raise CliError(
            "invalid_input", f"Cannot read records: {exc}", target=source, exit_code=EXIT_USAGE
        ) from exc
    if not all(isinstance(record, dict) for record in records):
        raise CliError(
            "invalid_input", "Expected JSON objects.", target=source, exit_code=EXIT_USAGE
        )
    supported = [record for record in records if record.get("kind") in SUPPORTED_KINDS]
    if records and not supported:
        raise CliError(
            "unsupported_records",
            f"Input has no records of kind {sorted(SUPPORTED_KINDS)}.",
            target=source,
            exit_code=EXIT_USAGE,
        )
    return supported


def only_new(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep records whose latest ``filed`` date is the newest in the input."""
    if not records:
        return []
    newest = max(str(record.get("filed") or "") for record in records)
    if not newest:
        raise CliError(
            "missing_filed_date", "--only-new requires 'filed' dates.", exit_code=EXIT_USAGE
        )
    return [record for record in records if record.get("filed") == newest]


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..." if limit > 3 else text[:limit]


def _embed_chars(embed: dict[str, Any]) -> int:
    return (
        len(embed.get("title", ""))
        + len(embed.get("description", ""))
        + sum(len(f["name"]) + len(f["value"]) for f in embed.get("fields", []))
    )


def limit_embed(embed: dict[str, Any]) -> dict[str, Any]:
    """Return a copy within Discord's per-element and aggregate text limits."""
    result = dict(embed)
    budget = MAX_MESSAGE_CHARS
    for key, limit in (("title", 256), ("description", 4096)):
        if key in result:
            result[key] = _truncate(str(result[key]), min(limit, budget))
            budget -= len(result[key])
    fields = []
    for field in result.get("fields", [])[:MAX_FIELDS]:
        if budget < 2:
            break
        name = _truncate(str(field.get("name") or "n/a"), min(256, budget - 1))
        budget -= len(name)
        value = _truncate(str(field.get("value") or "n/a"), min(1024, budget))
        budget -= len(value)
        fields.append({**field, "name": name, "value": value})
    result["fields"] = fields
    if not result.get("url"):
        result.pop("url", None)
    return result


def _money(value: float | None) -> str:
    if value is None:
        return "n/a"
    for scale, suffix in ((1e9, "B"), (1e6, "M")):
        if value >= scale:
            return f"${value / scale:.1f}{suffix}"
    return f"${value:,.0f}"


def _trade(row: dict[str, Any]) -> str:
    price, shares = row.get("price"), row.get("shares")
    return (
        f"{row.get('insider') or 'Unknown'} ({row.get('role') or 'n/a'}): "
        f"{'n/a' if shares is None else f'{shares:,.0f}'} shares @ "
        f"{'n/a' if price is None else f'${price:,.2f}'}"
    )


def _field(name: str, value: str, inline: bool = True) -> dict[str, Any]:
    return {"name": name, "value": value, "inline": inline}


def _label(record: dict[str, Any]) -> str:
    return f"{record.get('ticker') or 'n/a'} ({record.get('company') or 'n/a'})"


def _cluster_embed(record: dict[str, Any]) -> dict[str, Any]:
    lines = [f"• {_trade(row)}" for row in record.get("transactions") or []]
    shown = lines
    while len("\n".join(shown)) > 4096:
        kept = [line for line in shown if line in lines][:-1]
        shown = [*kept, f"... (+{len(lines) - len(kept)} more)"] if kept else [lines[0][:4000]]
    fields = [
        _field("Market cap", _money(record.get("market_cap"))),
        _field("Owners", str(record.get("num_owners") or "n/a")),
        _field("Total value", _money(record.get("total_value"))),
        _field(
            "Trade dates",
            f"{record.get('first_trade_date') or 'n/a'} to {record.get('last_trade_date') or 'n/a'}",
        ),
        _field("Latest filed", record.get("filed") or "n/a"),
    ]
    if record.get("same_accession"):
        fields.append(_field("Note", "Joint filing (single accession)"))
    return {
        "title": f"Insider purchase cluster: {_label(record)}",
        "color": 0x2ECC71,
        "description": "\n".join(shown),
        "fields": fields,
    }


def _purchase_embed(record: dict[str, Any]) -> dict[str, Any]:
    signal = record.get("signal")
    move, zscore = record.get("return_22d_fraction"), record.get("zscore")
    prefix = {"dip": "Dip purchase", "rip": "Rip purchase"}.get(signal, "Insider purchase")
    return {
        "title": f"{prefix}: {_label(record)}",
        "color": {"dip": 0x3498DB, "rip": 0xE74C3C}.get(signal, 0x95A5A6),
        "description": _trade(record),
        "fields": [
            _field("22d move", "n/a" if move is None else f"{move * 100:+.1f}%"),
            _field("Z-score", "n/a" if zscore is None else f"{zscore:+.1f}σ"),
            _field("Market cap", _money(record.get("market_cap"))),
            _field("Trade date", record.get("trade_date") or "n/a"),
            _field("Filed", record.get("filed") or "n/a"),
        ],
    }


def _schedule_embed(record: dict[str, Any]) -> dict[str, Any]:
    people = record.get("reporting_persons") or []
    names = "; ".join(dict.fromkeys(str(p.get("name")) for p in people))
    stake = record.get("class_fraction")
    return {
        "title": f"{record.get('form') or 'Schedule 13D'}: {_label(record)}",
        "color": 0xE67E22,
        "fields": [
            _field("Reporting person(s)", names or "(see filing)", inline=False),
            _field("Stake", "n/a" if stake is None else f"{stake * 100:.2f}%"),
            _field("Market cap", _money(record.get("market_cap"))),
            _field("Filed", record.get("filed") or "n/a"),
        ],
    }


def build_embeds(
    records: list[dict[str, Any]], *, all_purchases: bool = False
) -> list[dict[str, Any]]:
    """Build embeds for clusters, purchases, then 13Ds.

    Purchases are limited to dips and rips outside the included clusters unless
    ``all_purchases`` is set.
    """
    clusters = [r for r in records if r["kind"] == "insider_cluster"]
    clustered = {r.get("cik") or r.get("ticker") for r in clusters}
    purchases = [
        r
        for r in records
        if r["kind"] == "insider_purchase"
        and (
            all_purchases
            or (
                r.get("signal") in ("dip", "rip")
                and (r.get("cik") or r.get("ticker")) not in clustered
            )
        )
    ]
    purchases.sort(key=lambda r: abs(r.get("zscore") or 0), reverse=True)
    pairs = [(r, _cluster_embed(r)) for r in clusters]
    pairs += [(r, _purchase_embed(r)) for r in purchases]
    pairs += [(r, _schedule_embed(r)) for r in records if r["kind"] == "schedule_13d"]
    return [
        limit_embed({**embed, "url": (record.get("source") or {}).get("url")})
        for record, embed in pairs
    ]


def build_payloads(embeds: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pack embeds into messages within Discord's count and text budgets."""
    batches: list[list[dict[str, Any]]] = []
    chars = 0
    for embed in embeds:
        size = _embed_chars(embed)
        if not batches or len(batches[-1]) == MAX_EMBEDS or chars + size > MAX_MESSAGE_CHARS:
            batches.append([])
            chars = 0
        batches[-1].append(embed)
        chars += size
    return [{"embeds": batch, "allowed_mentions": {"parse": []}} for batch in batches]


def webhook_from_env() -> str:
    """Return ``$DISCORD_WEBHOOK_URL`` or raise a usage error."""
    url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not url.startswith("https://"):
        raise CliError(
            "missing_discord_webhook",
            "DISCORD_WEBHOOK_URL must be set to an https webhook URL (or use --dry-run).",
            exit_code=EXIT_USAGE,
        )
    return url


def _retry_delay(response: Any) -> float:
    candidates = [response.headers.get("Retry-After")]
    try:
        candidates.append(response.json().get("retry_after"))
    except (ValueError, AttributeError):
        pass
    for value in candidates:
        try:
            return min(max(float(value), 0.0), _MAX_RETRY_SECONDS)
        except (TypeError, ValueError):
            continue
    return 1.0


def post_payload(url: str, payload: dict[str, Any]) -> int:
    """Post one message, honoring 429 delays, and return the HTTP status.

    Errors never include the webhook URL because it embeds the credential.
    """
    import requests

    for attempt in range(_ATTEMPTS):
        try:
            response = requests.post(url, json=payload, timeout=30)
        except requests.RequestException as exc:
            raise CliError(
                "discord_transport_failed",
                f"Discord request failed: {type(exc).__name__}",
                retryable=True,
            ) from None
        if 200 <= response.status_code < 300:
            return response.status_code
        if response.status_code == 429 and attempt + 1 < _ATTEMPTS:
            time.sleep(_retry_delay(response))
            continue
        break
    raise CliError(
        f"discord_http_{response.status_code}",
        f"Discord returned HTTP {response.status_code}: {_truncate(response.text, 500)}",
        retryable=response.status_code == 429 or response.status_code >= 500,
    )
