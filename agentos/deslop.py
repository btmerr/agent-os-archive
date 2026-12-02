"""Bounded recurring deslop-idea emitter (deslop plan L3).

Rides the existing housekeeping cadence
(``MissionService.reconcile_supersession_cleanup``, see agentos/service.py):
when ``deslop.emit_enabled`` is set, ranks hotspots with tools/slopcheck.py's
deterministic mass x file-churn ranking and appends queued Ideas tagged
``deslop`` whose text is generated entirely from the measurement. This
module only queues work — it never edits code, and no Oracle/LLM is
involved anywhere in idea-text generation.

Rate-limited by ``deslop.max_open_ideas`` (counts only currently-queued
deslop Ideas, mirroring ``MissionService.queued_ideas``'s "actionable"
definition — an Idea that has moved to ``planning`` no longer occupies a
slot). Deduped against every deslop-tagged Idea's target, open or retired
(retired targets never resurface), and against files any still-active
Mission already has in its ``writable_paths``. Enforcement-layer targets
(service/transitions/workflow/invariants/graph) get a needs-strong-tests
warning line instead of a refactor instruction, since those files carry
the harness's own safety floor and deserve tests before a rewrite.

See corpus/notes/2026-07-30-deslop-mission-queue.md (M5) and backlog idea
01KYT2AQHF4HA1TPCX54NVWRNF.
"""

from __future__ import annotations
from .storage.node_reads import iter_select

import fnmatch
import subprocess
from pathlib import Path

from . import policy as policy_mod
from .graph import Graph, Node
from .ids import utc_now

TAG = "deslop"
EMIT_CYCLE_KIND = "deslop.emit_cycle"

#: Default churn window for the very first cycle, before any anchor exists.
#: Matches tools/slopcheck.py's own ``--since`` default.
DEFAULT_CHURN_WINDOW = "90d"

#: Trees the ranking sweeps — the product code, mirroring the gate command
#: documented at the top of tools/slopcheck.py.
MEASURE_TARGETS = ("agentos", "tools")

#: Files carrying the harness's own enforcement floor. A hotspot here gets
#: a needs-tests warning, never a refactor instruction.
ENFORCEMENT_PATHS = frozenset({
    "agentos/service.py", "agentos/transitions.py", "agentos/workflow.py",
    "agentos/invariants.py", "agentos/graph.py",
})

#: A mission in one of these states is closed out — it can no longer
#: collide with a proposed target. Mirrors the tuple already used by
#: MissionService.reconcile_supersession_cleanup for the same judgment.
CLOSED_MISSION_STATES = ("MERGED", "CANCELLED", "FAILED")


def _window_label(since: str) -> str:
    if since.endswith("d") and since[:-1].isdigit():
        return f"the last {since[:-1]} days"
    return f"since {since[:12]}"


def _refactor_text(row: dict, since: str) -> str:
    return (
        f"Deslop hotspot: {row['name']} at {row['path']}:{row['line']} "
        f"— CC {row['cc']}, mass {row['mass']:.1f}, churned "
        f"{row['commits']}x {_window_label(since)}. Acceptance bar: suite "
        f"green; erosion delta negative on the target; verbosity not "
        f"worse; {row['name']} below CC 10, or split at natural seams. "
        f"Envelope: writable_paths=[{row['path']}], no behavior change "
        f"beyond the refactor."
    )


def _enforcement_text(row: dict, since: str) -> str:
    return (
        f"Deslop hotspot (enforcement layer): {row['name']} at "
        f"{row['path']}:{row['line']} — CC {row['cc']}, mass "
        f"{row['mass']:.1f}, churned {row['commits']}x "
        f"{_window_label(since)}. {row['path']} sits in the enforcement "
        f"layer (service/transitions/workflow/invariants/graph): "
        f"needs-strong-tests warning — add characterization tests "
        f"proving the target's current behavior before any refactor is "
        f"attempted here; this Idea does not propose a refactor "
        f"instruction."
    )


def _idea_text(row: dict, since: str) -> str:
    if row["path"] in ENFORCEMENT_PATHS:
        return _enforcement_text(row, since)
    return _refactor_text(row, since)


def _target_key(target: object) -> tuple[str, int] | None:
    if not isinstance(target, dict):
        return None
    path, line = target.get("path"), target.get("line")
    if not isinstance(path, str) or not isinstance(line, int):
        return None
    return (path, line)


def _deslop_idea_heads(graph: Graph) -> list[Node]:
    """Current head of every deslop-tagged Idea lifecycle, any status."""
    return [node for node in iter_select(graph, 'Idea', tags=(TAG,))
            if not graph.neighbors(node.id, edge_type='supersedes', direction='in')]


def _matches_any(path: str, patterns: list[str]) -> bool:
    """A repository-relative path matches a writable-path glob or its
    directory prefix — mirrors MissionService's own fast-path matching."""
    for pattern in patterns:
        if fnmatch.fnmatch(path, pattern):
            return True
        prefix = pattern[:-1] if pattern.endswith("*") else pattern
        if prefix.endswith("/") and path.startswith(prefix):
            return True
    return False


def _active_mission_writable_paths(service) -> list[str]:
    paths: list[str] = []
    from .storage.mission_rows import PostgresMissionRows
    rows = PostgresMissionRows(service.graph.database, service.graph.scope, service.graph.project).all_current()
    missions = [service.graph.require(row['mission_id']) for row in rows if row['state'] not in CLOSED_MISSION_STATES]
    for mission in missions:
        row = service._maybe_mission_row(mission.id)
        if row is None or row.get("state") in CLOSED_MISSION_STATES:
            continue
        paths.extend(str(p) for p in (mission.payload.get("writable_paths") or []))
    return paths


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _head_commit(root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, timeout=10)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    sha = result.stdout.strip()
    return sha or None


def _last_emit_marker(graph: Graph) -> str | None:
    """The ``head_commit`` recorded by the most recent emitter cycle."""
    from .storage.node_reads import select
    node = next(iter(select(graph, 'Receipt', payload={'kind': EMIT_CYCLE_KIND}, limit=1)), None)
    marker = node.payload.get('head_commit') if node else None
    return marker if isinstance(marker, str) and marker else None


def run_cycle(service) -> list[Node]:
    """Run one bounded emitter cycle; return the Ideas it created.

    A no-op (returns ``[]`` without touching the graph or the repository)
    unless ``deslop.emit_enabled`` is set and at least one queued-Idea slot
    is free under ``deslop.max_open_ideas``.
    """
    if not policy_mod.get_bool("deslop.emit_enabled"):
        return []
    max_open = policy_mod.get_int("deslop.max_open_ideas")
    heads = _deslop_idea_heads(service.graph)
    open_count = sum(
        1 for node in heads if node.payload.get("status") == "queued")
    slots = max_open - open_count
    if slots <= 0:
        return []
    blacklist = {
        key for node in heads
        if (key := _target_key(node.payload.get("deslop_target"))) is not None
    }

    from .service import _load_slopcheck
    slop = _load_slopcheck()
    root = _repo_root()
    since = _last_emit_marker(service.graph) or DEFAULT_CHURN_WINDOW
    report = slop.analyze(slop.load_worktree(root, list(MEASURE_TARGETS), []))
    churn = slop.file_churn(root, since)
    rows = slop.rank_hotspots(report["worst_functions"], churn, None)
    active_paths = _active_mission_writable_paths(service)

    created: list[Node] = []
    for row in rows:
        if slots <= 0:
            break
        key = (row["path"], row["line"])
        if key in blacklist or _matches_any(row["path"], active_paths):
            continue
        payload = {
            "text": _idea_text(row, since),
            "repository_root": str(root),
            "tags": [TAG],
            "status": "queued",
            "deslop_target": {
                "path": row["path"], "line": row["line"], "name": row["name"],
            },
        }
        node = service.graph.put_node("Idea", payload, {"creator": "agentos"})
        created.append(node)
        blacklist.add(key)
        slots -= 1

    head = _head_commit(root)
    if head is not None:
        service.graph.put_node("Receipt", {
            "kind": EMIT_CYCLE_KIND,
            "at": utc_now(),
            "since": since,
            "head_commit": head,
            "hotspots_considered": len(rows),
            "emitted": len(created),
        }, {"creator": "agentos"})
    return created
