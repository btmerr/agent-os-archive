"""Read-only projection of the latest private factory report."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Mapping


FACTORY_REPORT_SCHEMA = "agentos-factory-report.v1"
PULSE_SCHEMA = "agentos-pulse.v1"
STALE_AFTER_SECONDS = 36 * 60 * 60
MAX_REPORT_BYTES = 4 * 1024 * 1024
_REPORT_SECTIONS = (
    "window", "dora", "funnel", "time", "attention", "autonomy",
    "engines", "survival", "operations", "notifications",
    "reasoning_efficiency", "declared_exposure", "gate_interventions",
    "artifact_lineage", "knowledge", "ship_log", "approval_risk",
    "stage_eta", "engine_signal_drift",
)


def _unavailable(reason: str) -> dict:
    return {
        "schema": PULSE_SCHEMA,
        "status": "unavailable",
        "reason": reason,
        "generated_at": None,
        "age_seconds": None,
        "report": None,
    }


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _read_report(path: Path) -> Mapping | None:
    try:
        if path.stat().st_size > MAX_REPORT_BYTES:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(value, Mapping) or value.get("schema") != FACTORY_REPORT_SCHEMA:
        return None
    if any(not isinstance(value.get(section), (Mapping, list))
           for section in _REPORT_SECTIONS):
        return None
    return value


def pulse_snapshot(state_root: Path, *, now: datetime | None = None) -> dict:
    """Return the newest validated report without exposing state-root paths."""
    reports = sorted(
        (Path(state_root) / "analytics").glob("factory-????-??-??.json"),
        reverse=True,
    )
    if not reports:
        return _unavailable("no_report")
    value = _read_report(reports[0])
    if value is None:
        return _unavailable("report_invalid")
    generated = _timestamp(value.get("generated_at"))
    if generated is None:
        return _unavailable("report_invalid")
    observed_now = now or datetime.now(timezone.utc)
    if observed_now.tzinfo is None:
        observed_now = observed_now.replace(tzinfo=timezone.utc)
    age_seconds = max(0, round(
        (observed_now.astimezone(timezone.utc) - generated).total_seconds()))
    report = {section: value[section] for section in _REPORT_SECTIONS}
    return {
        "schema": PULSE_SCHEMA,
        "status": "stale" if age_seconds > STALE_AFTER_SECONDS else "ready",
        "reason": None,
        "generated_at": value["generated_at"],
        "age_seconds": age_seconds,
        "report": report,
    }
