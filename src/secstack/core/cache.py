"""Atomic CIK-keyed on-disk cache, file locking, and cross-process SEC rate limiting."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

DEFAULT_CACHE_DIR_NAME = "sec-cache"
_SEC_MAX_RPS = 8.0  # Conservative margin beneath SEC's 10 req/s per-IP limit


def cache_root(explicit: str | os.PathLike[str] | None = None) -> Path:
    """Return resolved absolute path to the workspace cache directory."""
    raw = explicit or os.environ.get("SECSTACK_CACHE_DIR") or DEFAULT_CACHE_DIR_NAME
    return Path(raw).expanduser().resolve()


def safe_component(value: str) -> str:
    """Sanitize a string into a safe, deterministic filesystem component."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip())
    return cleaned.strip("._") or "item"


def canonical_item_key(item: str, *, form: str | None = None) -> str:
    """Canonicalize an SEC section/item label (e.g. '1A' -> 'item_1a', 'Part I, Item 2' -> 'part_i_item_2')."""
    s = item.strip()
    low = re.sub(r"\s+", " ", s.lower())
    # Strip trailing punctuation
    low = low.rstrip(".:")
    # 10-Q Part-qualified form
    m_part = re.match(r"^part\s+(i{1,2}|[12])\s*[,:\-]?\s*item\s+(\d+[a-z]?)$", low)
    if m_part:
        part_raw, num = m_part.groups()
        part = "i" if part_raw in ("i", "1") else "ii"
        return f"part_{part}_item_{num}"
    # Standard Item X
    m_item = re.match(r"^(?:item\s+)?(\d+[a-z]?(?:\.\d+)?)$", low)
    if m_item:
        num = m_item.group(1)
        if form and form.upper().startswith("10-Q"):
            # Default bare 10-Q items 1-4 to Part I unless caller explicitly passed Part II
            if num in ("1", "2", "3", "4"):
                return f"part_i_item_{num}"
            if num in ("1a", "5", "6"):
                return f"part_ii_item_{num}"
        return f"item_{num.replace('.', '_')}"
    return safe_component(low)


def cik_dir(root: Path, cik: str) -> Path:
    """Return the canonical CIK-keyed directory under cache root."""
    from secstack.core.inputs import canonical_cik

    return root / "issuers" / canonical_cik(cik)


def write_text_atomic(path: Path, text: str) -> Path:
    """Atomically write UTF-8 text to path (creating parent directories)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return path


def write_json_atomic(path: Path, data: Any) -> Path:
    """Atomically write JSON to path."""
    return write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


@contextlib.contextmanager
def file_lock(lock_path: Path, timeout_seconds: float = 15.0) -> Iterator[None]:
    """Cross-platform advisory file lock using exclusive lockfile creation with stale-lock recovery."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_seconds
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, f"{os.getpid()} {time.time():.3f}\n".encode())
            break
        except (FileExistsError, PermissionError):
            # Recover stale locks older than 60s
            try:
                age = time.time() - lock_path.stat().st_mtime
                if age > 60.0:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for lock {lock_path}") from None
            time.sleep(0.03)
    try:
        yield
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            lock_path.unlink()


def read_json_locked(path: Path, default: Any = None) -> Any:
    """Read JSON from path if present; return default on missing/corrupt file."""
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def sec_rate_limit(max_rps: float = _SEC_MAX_RPS) -> None:
    """Enforce a cross-process sliding-window rate limit for SEC EDGAR requests."""
    state_dir = Path(tempfile.gettempdir()) / "secstack-ratelimit"
    lock_path = state_dir / "sec.lock"
    state_path = state_dir / "sec.json"
    min_interval = 1.0 / max(max_rps, 0.5)
    with file_lock(lock_path, timeout_seconds=30.0):
        now = time.time()
        state = read_json_locked(state_path, default={}) or {}
        last = float(state.get("last_ts", 0.0))
        wait = (last + min_interval) - now
        if wait > 0:
            time.sleep(wait)
            now = time.time()
        write_json_atomic(state_path, {"last_ts": now})


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def artifact_record(
    *,
    artifact_type: str,
    path: Path,
    media_type: str,
    cached: bool,
    ticker: str | None = None,
    cik: str | None = None,
    source: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a standard structured pointer record for a disk-cached artifact."""
    resolved = path.resolve()
    rec: dict[str, Any] = {
        "kind": "artifact",
        "artifact_type": artifact_type,
        "ticker": ticker,
        "cik": cik,
        "path": str(resolved),
        "media_type": media_type,
        "bytes": resolved.stat().st_size if resolved.is_file() else 0,
        "sha256": sha256_file(resolved) if resolved.is_file() else None,
        "cached": cached,
    }
    if extra:
        rec.update(extra)
    if source is not None:
        rec["source"] = source
    return rec
