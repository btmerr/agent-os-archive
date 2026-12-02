"""A database-free incident spool and fingerprint ledger.

A failed write on a recovery, remedy or replan path must leave a trace that
does not need the database (2026-11-14: a remedy write, two corrective
replans and three Driver advances failed on statement timeouts and were
only printed). ``record`` appends one redacted JSON line to
``<state_root>/incidents/spool.jsonl`` with a single O_APPEND write and
never raises. ``ledger`` folds the spool into one row per fingerprint
(component + cause) so the most frequent causes stand out.

The spool is bounded: past MAX_SPOOL_BYTES it moves to spool.1.jsonl,
which replaces the one older file.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import time

SCHEMA = "agentos.incident.v1"
SPOOL_NAME = "spool.jsonl"
ROTATED_NAME = "spool.1.jsonl"
MAX_SPOOL_BYTES = 5 * 1024 * 1024
DETAIL_LIMIT = 500
DAY_SECONDS = 86400


def fingerprint(component: str, cause: str) -> str:
    return hashlib.sha256(f"{component}\0{cause}".encode("utf-8")).hexdigest()[:16]


def _redact(text: str) -> str:
    try:
        from .log_signals import redact_line
        return redact_line(text)
    except Exception:
        return "[redaction failed]"


def record(state_root, *, component: str, cause: str, detail: object = "",
           mission_id: str | None = None, now: float | None = None) -> dict:
    """Append one incident line. Never raises; returns the entry it built."""
    entry: dict = {}
    try:
        component, cause = str(component)[:80], _redact(str(cause)[:200])
        entry = {"schema": SCHEMA, "at": time.time() if now is None else float(now),
                 "fingerprint": fingerprint(component, cause), "component": component,
                 "cause": cause, "detail": _redact(str(detail)[:4 * DETAIL_LIMIT])[:DETAIL_LIMIT],
                 "mission_id": None if mission_id is None else str(mission_id)[:80]}
        if state_root is None:
            return entry
        directory = Path(state_root) / "incidents"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        spool = directory / SPOOL_NAME
        try:
            if spool.stat().st_size >= MAX_SPOOL_BYTES:
                os.replace(spool, directory / ROTATED_NAME)
        except FileNotFoundError:
            pass
        line = (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8")
        fd = os.open(spool, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except Exception:
        pass
    return entry


def _entries(state_root):
    directory = Path(state_root) / "incidents"
    for name in (ROTATED_NAME, SPOOL_NAME):
        try:
            with open(directory / name, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        entry = json.loads(line)
                        at = float(entry["at"])
                        key = str(entry["fingerprint"])
                    except (ValueError, KeyError, TypeError):
                        continue
                    yield key, at, entry
        except OSError:
            continue


def ledger(state_root, *, now: float | None = None) -> list[dict]:
    """One row per fingerprint, most frequent in the last day first."""
    now = time.time() if now is None else float(now)
    rows: dict[str, dict] = {}
    for key, at, entry in _entries(state_root):
        row = rows.get(key)
        if row is None:
            row = rows[key] = {"fingerprint": key, "component": entry.get("component"),
                               "cause": entry.get("cause"), "count": 0, "first_at": at,
                               "last_at": at, "last_detail": entry.get("detail"),
                               "last_mission_id": entry.get("mission_id"), "count_24h": 0}
        row["count"] += 1
        row["first_at"] = min(row["first_at"], at)
        if at >= row["last_at"]:
            row.update(last_at=at, last_detail=entry.get("detail"),
                       last_mission_id=entry.get("mission_id"))
        if now - DAY_SECONDS <= at:
            row["count_24h"] += 1
    return sorted(rows.values(), key=lambda row: (-row["count_24h"], -row["last_at"], row["fingerprint"]))


def open_incidents(state_root, *, window_seconds: float = 3600, now: float | None = None) -> list[dict]:
    """Ledger rows whose last occurrence falls inside the window."""
    now = time.time() if now is None else float(now)
    return [row for row in ledger(state_root, now=now) if row["last_at"] >= now - window_seconds]
