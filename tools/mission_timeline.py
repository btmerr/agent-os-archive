#!/usr/bin/env python3
"""Report graph-observed mission wall time without opening run artifacts."""

from __future__ import annotations

import sys

# Direct script execution must not expose tools/operator.py as stdlib operator.
if __package__ in (None, ""):
    sys.path.pop(0)

import argparse
import json
from pathlib import Path
import sqlite3
from datetime import datetime, timezone

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.graph import Graph, GraphError, Node
from agentos.report_graph import ReportGraphError, open_report_graph
from agentos.usage import parse_timestamp


FINAL_STATES = {"MERGED", "CANCELLED", "ALREADY_SATISFIED"}
ACTIVE_PHASES = {"execution", "verification", "review", "delivery"}


def timestamp(value: object) -> datetime | None:
    parsed = parse_timestamp(value)
    if parsed is None:
        return None
    return parsed.replace(microsecond=parsed.microsecond // 1000 * 1000)


def formatted(value: datetime | None) -> str | None:
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z") if value else None


def event_time(event: Node | None) -> datetime | None:
    return timestamp(event.payload.get("at")) if event else None


def event_order(event: Node) -> tuple:
    at = event_time(event)
    version = event.payload.get("version")
    return (at is None, at or datetime.max.replace(tzinfo=timezone.utc),
            version if isinstance(version, int) else -1, event.id)


def linked(graph: Graph, owner: str, edge: str, kind: str, direction="out") -> list[Node]:
    return [node for _, node in graph.neighbors(
        owner, edge_type=edge, direction=direction,
    ) if node.type == kind]


def union(spans: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def seconds(spans: list[tuple[datetime, datetime]]) -> float:
    return sum((end - start).total_seconds() for start, end in spans)


def mission_timeline(graph: Graph, mission_id: str, now: datetime) -> dict:
    mission = graph.get(mission_id)
    if mission is None or mission.type != "Mission":
        raise GraphError("mission_not_found", mission_id)
    intervals = []
    timed = []

    def add(phase, start, end, sources, run_id=None, *, opened=False):
        effective_end = now if opened and end is None else end
        valid = start is not None and effective_end is not None and effective_end >= start
        status = ("open" if opened and end is None else "closed") if valid else "unknown"
        intervals.append({
            "phase": phase, "run_id": run_id,
            "start_at": formatted(start), "end_at": formatted(end),
            "duration_seconds": (effective_end - start).total_seconds() if valid else None,
            "status": status, "source_ids": list(dict.fromkeys(sources)),
        })
        if valid:
            timed.append((phase, start, effective_end))

    wall_start = timestamp(mission.created_at)
    conversations = {node.id: node for node in linked(
        graph, mission.id, "proposes", "Conversation", "in")}
    provenance_id = mission.provenance.get("conversation")
    # Provenance identifies the revision; the asserted proposes edge binds it.
    if provenance_id in conversations:
        conversations = {provenance_id: conversations[provenance_id]}
    ancestry = {}
    pending = list(conversations.values())
    while pending:
        node = pending.pop()
        if node.id in ancestry:
            continue
        ancestry[node.id] = node
        pending.extend(linked(graph, node.id, "supersedes", "Conversation"))
    if ancestry:
        oldest = min(ancestry.values(), key=lambda node: (
            timestamp(node.created_at) is None,
            timestamp(node.created_at) or now, node.id))
        start = timestamp(oldest.created_at)
        add("planning", start, wall_start, [mission.id, *sorted(ancestry)])
        if start is not None and wall_start is not None and start <= wall_start:
            wall_start = start

    transitions = sorted((event for event in graph.produced_events(
        mission.id, kind="workflow.transition")
        if event.payload.get("mission") == mission.id), key=event_order)
    state = transitions[-1].payload.get("state", "SPEC_READY") if transitions else "SPEC_READY"
    finals = [event for event in transitions if event.payload.get("state") in FINAL_STATES]
    wall_end = event_time(finals[-1]) if finals else now

    # These are recorded lifecycle states, not guesses about who caused a wait.
    wait_phases = {"APPROVED": "dispatch_wait", "DRAFT_READY": "merge_wait",
                   "FAILED": "recovery_wait", "RECOVERY_REQUIRED": "recovery_wait"}
    for index, event in enumerate(transitions):
        phase = wait_phases.get(event.payload.get("state"))
        if phase:
            following = transitions[index + 1] if index + 1 < len(transitions) else None
            add(phase, event_time(event), event_time(following),
                [event.id] + ([following.id] if following else []), opened=following is None)

    runs = {run.id: run for run in linked(graph, mission.id, "executed_as", "Run")}
    bindings = []
    bound = None
    for event in transitions:
        explicit = event.payload.get("run_id")
        if explicit:
            bound = explicit if explicit in runs else None
        bindings.append(bound)

    # A queued observation starts one wait; repeated admissions add evidence.
    waiting = []
    for event in transitions:
        payload = event.payload
        if waiting and (payload.get("state") != "APPROVED" or payload.get("trigger") == "launch"):
            add("capacity_wait", event_time(waiting[0]), event_time(event),
                [item.id for item in waiting] + [event.id])
            waiting = []
        blocked = payload.get("blocked")
        if (payload.get("state") == "APPROVED" and payload.get("trigger") == "admission"
                and isinstance(blocked, str) and blocked.startswith("queued:")):
            waiting.append(event)
    if waiting:
        add("capacity_wait", event_time(waiting[0]), None,
            [item.id for item in waiting], opened=state == "APPROVED")

    run_events = {}
    reviews = {}
    for run in runs.values():
        run_events[run.id] = sorted(graph.produced_events(run.id, kind="delivery.draft_pr"), key=event_order)
        reviews[run.id] = linked(graph, run.id, "reviewed_by", "Review")
        if run.payload.get("prepared_candidate"):
            continue
        starts = sorted(graph.produced_events(run.id, kind="run.started"), key=event_order)
        finishes = sorted(graph.produced_events(run.id, kind="run.finished"), key=event_order)
        start = event_time(starts[0]) if starts else None
        end = event_time(finishes[-1]) if finishes else None
        contradicted = any(
            event.payload.get("state") not in {"APPROVED", "RUNNING"}
            and (event_time(event) is None or start is None or event_time(event) >= start)
            for event in transitions)
        add("execution", start, end,
            [run.id] + [item.id for item in starts + finishes], run.id,
            opened=not finishes and state == "RUNNING" and not contradicted)

    used_reviews = set()
    delivery_open_reviews = set()
    for index, event in enumerate(transitions):
        stage = event.payload.get("state")
        if stage not in {"VERIFYING", "REVIEWING"}:
            continue
        if index and transitions[index - 1].payload.get("state") == stage:
            continue
        following = next((item for item in transitions[index + 1:]
                          if item.payload.get("state") != stage), None)
        start, end = event_time(event), event_time(following)
        run_id = bindings[index]
        sources = [event.id] + ([following.id] if following else [])
        if stage == "VERIFYING":
            add("verification", start, end, sources, run_id, opened=following is None)
            continue
        candidates = [review for review in reviews.get(run_id, [])
                      if review.id not in used_reviews and start is not None
                      and timestamp(review.created_at) is not None
                      and timestamp(review.created_at) >= start
                      and (following is None or (end is not None and timestamp(review.created_at) <= end))]
        review = min(candidates, key=lambda item: (timestamp(item.created_at), item.id)) if candidates else None
        if review:
            used_reviews.add(review.id)
            if following is None and bindings[-1] == run_id:
                delivery_open_reviews.add(review.id)
            add("review", start, timestamp(review.created_at), [event.id, review.id], run_id)
        else:
            add("review", start, end, sources, run_id, opened=following is None)

    for run_id, run_reviews in reviews.items():
        for review in run_reviews:
            if review.payload.get("outcome") != "approved":
                continue
            start = timestamp(review.created_at)
            drafts = [event for event in run_events[run_id]
                      if start is not None and event_time(event) is not None and event_time(event) >= start]
            draft = drafts[0] if drafts else None
            # An invalid delivery timestamp remains evidence, never a duration.
            invalid = [event for event in run_events[run_id] if event_time(event) is None]
            add("delivery", start, event_time(draft),
                [review.id] + ([draft.id] if draft else [item.id for item in invalid]), run_id,
                opened=draft is None and not invalid and review.id in delivery_open_reviews)

    active = [(start, end) for phase, start, end in timed if phase in ACTIVE_PHASES]
    planning = [(start, end) for phase, start, end in timed if phase == "planning"]
    capacity = [(start, end) for phase, start, end in timed if phase == "capacity_wait"]
    unknown = []
    wall_valid = wall_start is not None and wall_end is not None and wall_end >= wall_start
    if wall_valid:
        covered = union([(max(start, wall_start), min(end, wall_end))
                         for _, start, end in timed if start < wall_end and end > wall_start])
        cursor = wall_start
        for start, end in covered:
            if start > cursor:
                unknown.append((cursor, start))
            cursor = max(cursor, end)
        if cursor < wall_end:
            unknown.append((cursor, wall_end))
        for start, end in unknown:
            add("unknown", start, end, [])
    intervals.sort(key=lambda item: (item["start_at"] is None, item["start_at"] or "",
                                     item["phase"], item["run_id"] or ""))
    return {
        "schema": "mission-timeline.v1", "mission_id": mission.id,
        "as_of": formatted(now), "state": state,
        "wall_elapsed_seconds": (wall_end - wall_start).total_seconds() if wall_valid else None,
        "summary": {
            "active_union_seconds": seconds(union(active)),
            "active_sum_seconds": seconds(active),
            "planning_seconds": seconds(union(planning)),
            "capacity_wait_seconds": seconds(union(capacity)),
            "unknown_seconds": seconds(unknown),
            "recorded_wait_union_seconds": seconds(union([
                (start, end) for phase, start, end in timed if phase in wait_phases.values()])),
            "retry_count": sum(event.payload.get("trigger") == "retry_run" for event in transitions),
        },
        "intervals": intervals,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mission_id")
    parser.add_argument("--graph", required=True, type=Path)
    parser.add_argument("--json", required=True, action="store_true")
    parser.add_argument("--now", help="ISO8601 observation time (defaults to current UTC)")
    args = parser.parse_args()
    now = timestamp(args.now) if args.now is not None else timestamp(datetime.now(timezone.utc).isoformat())
    if now is None:
        parser.error("--now must be an ISO8601 timestamp")
    try:
        with open_report_graph(args.graph, explicit=False) as graph:
            report = mission_timeline(graph, args.mission_id, now)
    except (GraphError, ReportGraphError, sqlite3.Error, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(report, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
