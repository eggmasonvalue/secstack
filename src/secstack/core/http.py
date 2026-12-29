"""Shared HTTP helpers with retries, backoff, and clean error translation."""

from __future__ import annotations

import json
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from secstack.core.envelope import CliError

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)


def fetch_bytes(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 25.0,
    retries: int = 3,
    backoff: float = 0.75,
) -> tuple[bytes, str, str]:
    """GET url and return (body_bytes, content_type, final_url) with retry on 429/5xx."""
    req_headers = {"User-Agent": BROWSER_UA}
    if headers:
        req_headers.update(headers)
    last_err: Exception | None = None
    for attempt in range(retries):
        req = Request(url, headers=req_headers)
        try:
            with urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                final_url = resp.geturl()
                return body, ctype, final_url
        except HTTPError as exc:
            last_err = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < retries:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                delay = (
                    float(retry_after)
                    if retry_after and retry_after.isdigit()
                    else backoff * (2**attempt)
                )
                time.sleep(min(delay, 10.0))
                continue
            raise CliError(
                code=f"http_{exc.code}",
                message=f"HTTP {exc.code} fetching {url}",
                retryable=exc.code in (429, 500, 502, 503, 504),
            ) from exc
        except (URLError, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(backoff * (2**attempt))
                continue
            raise CliError(
                code="network_error",
                message=f"Network error fetching {url}: {exc}",
                retryable=True,
            ) from exc
    raise CliError("network_error", f"Failed fetching {url}: {last_err}", retryable=True)


def fetch_text(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 25.0,
    retries: int = 3,
) -> tuple[str, str, str]:
    """GET url and decode UTF-8 text."""
    body, ctype, final_url = fetch_bytes(url, headers=headers, timeout=timeout, retries=retries)
    return body.decode("utf-8", errors="replace"), ctype, final_url


def fetch_json(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 25.0,
    retries: int = 3,
) -> Any:
    """GET url expecting JSON and parse it cleanly."""
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    text, ctype, _ = fetch_text(url, headers=hdrs, timeout=timeout, retries=retries)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise CliError(
            code="invalid_json_response",
            message=f"Expected JSON from {url} (content-type: {ctype!r}): {exc}",
            retryable=False,
        ) from exc
