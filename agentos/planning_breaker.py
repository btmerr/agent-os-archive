"""Planning breaker: stop launching planning turns on an engine that keeps failing.

Fail-less plan 2026-10-30, step A4. When the last ``TRIP_AFTER`` distinct
planning jobs on an engine all ended in a transient code
(``planning_retry_transient.transient_code``) within ``WINDOW_SECONDS``, the
Brain launches no new planning on that engine and records the skip as
``dependency_open``. The transient sweep's backed-off retry is the only probe,
one job per engine per sweep; the next success on the engine closes the
breaker, and so does the window running out. Derived from the jobs alone; no
state file.
"""

from __future__ import annotations

from . import policy as policy_mod
from .planning_retry_transient import PLANNING_KINDS, transient_code

POLICY_KEY = "planning.dependency_breaker"
TRIP_AFTER = 3
WINDOW_SECONDS = 1800.0


def enabled() -> bool:
    return policy_mod.get_bool(POLICY_KEY)


def engine_of(job) -> str:
    meta = job.get("meta")
    return str(meta.get("engine") or "") if isinstance(meta, dict) else ""


def open_breakers(jobs, *, now: float) -> dict[str, dict]:
    """Engine to evidence, for every engine whose breaker is open in ``jobs``."""
    finished: dict[str, list] = {}
    for job in jobs:
        if (job.get("kind") in PLANNING_KINDS and job.get("status") in ("done", "error")
                and job.get("finished_at") and engine_of(job)):
            finished.setdefault(engine_of(job), []).append(job)
    found = {}
    for engine, rows in finished.items():
        recent = sorted(rows, key=lambda job: float(job["finished_at"]), reverse=True)[:TRIP_AFTER]
        codes = [transient_code(job.get("error")) if job.get("status") == "error" else None
                 for job in recent]
        if (len(recent) == TRIP_AFTER and None not in codes
                and now - float(recent[-1]["finished_at"]) <= WINDOW_SECONDS):
            found[engine] = {"engine": engine, "codes": codes,
                             "jobs": [str(job.get("job_id")) for job in recent],
                             "closes_at": float(recent[-1]["finished_at"]) + WINDOW_SECONDS}
    return found
