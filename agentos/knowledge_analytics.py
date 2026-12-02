"""Pure observational analytics for planning knowledge and shipped memories."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
import json
import math
from typing import Any


SELECTION_SCHEMA = "planning-context-selection.v1"
SETTLED_STATES = frozenset({"MERGED", "ALREADY_SATISFIED", "CANCELLED"})
SUCCESS_STATES = frozenset({"MERGED", "ALREADY_SATISFIED"})


def context_accounting(runs, conversations, supersedes_edges=(), *, reviews=(), turn_in_window=None):
    """Summarize existing prompt refs in the mart, with explicit coverage.

    Byte totals describe supplied text, never provider token consumption.
    Outcome and corrective-work comparisons stay in the existing prompt
    cohorts. This projection adds only context coverage and byte counts.
    """
    from .context_assembly import projection
    from .usage import parse_timestamp
    prompts = []
    undated_planning = 0
    for run in runs:
        if run.get("prepared_candidate"):
            continue
        prompts.append(_payload(run).get("prompt_ref") or {})
    superseded = {(e["epoch"], e["dst"]) for e in supersedes_edges
                  if e.get("edge_type") == "supersedes" and e.get("edge_kind") == "asserted"}
    for conversation in conversations:
        if (conversation["epoch"], conversation["node_id"]) in superseded:
            continue
        for turn in _payload(conversation).get("turns") or []:
            if turn.get("role") == "oracle":
                if turn_in_window is not None:
                    if parse_timestamp(turn.get("at")) is None:
                        undated_planning += 1
                        continue
                    if not turn_in_window(turn["at"]):
                        continue
                prompts.append(turn.get("prompt_ref") or {})
    for review in reviews:
        if (review.get("epoch"), review.get("review_id")) in superseded:
            continue
        reference = _payload(review).get("prompt_ref") or {}
        prompts.append(reference)
        if reference.get("criteria_confirmation"):
            prompts.append(reference["criteria_confirmation"])
    measured_n = 0
    sizes = Counter()
    budgets = Counter()
    for reference in prompts:
        manifest = projection(reference)
        if manifest["status"] != "observed":
            continue
        measured_n += 1
        phase = manifest["phase"]
        budgets[(phase, manifest["budget_status"])] += 1
        for section in manifest["sections"]:
            if section["included"]:
                sizes[(phase, section["category"])] += section["bytes"]
    return {
        "scope": "Agent OS supplied text; CLI-managed context remains unknown",
        "coverage": {"eligible_prompts": len(prompts), "measured_prompts": measured_n,
                     "unknown_prompts": len(prompts) - measured_n,
                     "planning_prompts_with_unknown_time": undated_planning,
                     "measured_rate": _rate(measured_n, len(prompts))},
        "included_bytes": [{"phase": phase, "category": category, "bytes": size}
                           for (phase, category), size in sorted(sizes.items())],
        "budgets": [{"phase": phase, "status": status, "prompt_count": count}
                    for (phase, status), count in sorted(budgets.items())],
        "interpretation": "Observational cohorts. Compare matched tasks before promoting selection.",
    }


def _payload(row: Mapping[str, Any]) -> dict[str, Any]:
    value = row.get("payload_json", row.get("payload"))
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _key(row: Mapping[str, Any], name: str) -> tuple[int, str] | None:
    epoch = row.get("epoch")
    value = row.get(name)
    if (not isinstance(epoch, int) or isinstance(epoch, bool) or epoch <= 0
            or not isinstance(value, str) or not value):
        return None
    return epoch, value


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(dict.fromkeys(item for item in value
                               if isinstance(item, str) and item))


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _wilson95(successes: int, total: int) -> list[float] | None:
    if total <= 0:
        return None
    z = 1.959963984540054
    observed = successes / total
    denominator = 1 + z * z / total
    center = (observed + z * z / (2 * total)) / denominator
    margin = (z / denominator) * math.sqrt(
        observed * (1 - observed) / total + z * z / (4 * total * total))
    return [max(0.0, center - margin), min(1.0, center + margin)]


def _cohort(states: Iterable[str]) -> dict[str, Any]:
    values = list(states)
    outcomes = dict(sorted(Counter(values).items()))
    successes = sum(value in SUCCESS_STATES for value in values)
    return {
        "sample_n": len(values),
        "outcomes": outcomes,
        "successful_n": successes,
        "successful_rate": _rate(successes, len(values)),
        "successful_rate_wilson95": _wilson95(successes, len(values)),
    }


def memory_selection_efficacy(
    conversation_nodes: Iterable[Mapping[str, Any]],
    proposes_edges: Iterable[Mapping[str, Any]],
    memory_rows: Iterable[Mapping[str, Any]],
    mission_rows: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Describe outcome cohorts for recorded planning selections.

    The cohorts are observational.  They do not estimate a causal effect.
    """
    conversations: dict[tuple[int, str], dict[str, Any]] = {}
    for row in conversation_nodes:
        key = _key(row, "node_id") or _key(row, "conversation_id")
        if key is not None:
            conversations.setdefault(key, _payload(row))

    memories = {
        key for row in memory_rows
        if (key := _key(row, "memory_id")) is not None
    }
    missions: dict[tuple[int, str], Mapping[str, Any]] = {}
    for row in mission_rows:
        key = _key(row, "mission_id")
        if key is not None:
            missions.setdefault(key, row)

    bindings: set[tuple[tuple[int, str], tuple[int, str]]] = set()
    for row in proposes_edges:
        epoch = row.get("epoch")
        src, dst = row.get("src"), row.get("dst")
        edge_type = row.get("edge_type", row.get("type"))
        edge_kind = row.get("edge_kind", row.get("kind"))
        if (isinstance(epoch, int) and not isinstance(epoch, bool) and epoch > 0
                and isinstance(src, str) and src and isinstance(dst, str) and dst
                and edge_type == "proposes" and edge_kind == "asserted"):
            conversation_key, mission_key = (epoch, src), (epoch, dst)
            if conversation_key in conversations and mission_key in missions:
                bindings.add((conversation_key, mission_key))

    observations: list[dict[str, Any]] = []
    instrumented = 0
    unsettled_excluded = 0
    missing_memory_counts: Counter[tuple[int, str]] = Counter()
    missing_prior_art_counts: Counter[tuple[int, str]] = Counter()
    for conversation_key, mission_key in sorted(bindings):
        selection = conversations[conversation_key].get(
            "planning_context_selection")
        valid = (isinstance(selection, dict)
                 and selection.get("schema") == SELECTION_SCHEMA
                 and isinstance(selection.get("memory"), dict)
                 and isinstance(selection.get("prior_art"), dict))
        if not valid:
            continue
        instrumented += 1
        memory_ids = _strings(selection["memory"].get("memory_ids"))
        prior_ids = _strings(selection["prior_art"].get("mission_ids"))
        for memory_id in memory_ids:
            if (conversation_key[0], memory_id) not in memories:
                missing_memory_counts[(conversation_key[0], memory_id)] += 1
        for prior_id in prior_ids:
            if (conversation_key[0], prior_id) not in missions:
                missing_prior_art_counts[(conversation_key[0], prior_id)] += 1
        state = missions[mission_key].get("final_state")
        if state not in SETTLED_STATES:
            unsettled_excluded += 1
            continue
        observations.append({
            "epoch": conversation_key[0],
            "state": str(state),
            "memory_ids": memory_ids,
            "prior_art_mission_ids": prior_ids,
        })

    def selection_cohorts(field: str) -> dict[str, Any]:
        selected = [item["state"] for item in observations if item[field]]
        none = [item["state"] for item in observations if not item[field]]
        return {
            "selected_any": _cohort(selected),
            "selected_none": _cohort(none),
            "settled_instrumented_n": len(observations),
            "selected_any_n": len(selected),
            "selected_none_n": len(none),
        }

    per_memory_states: dict[tuple[int, str], list[str]] = defaultdict(list)
    for item in observations:
        for memory_id in item["memory_ids"]:
            if (item["epoch"], memory_id) in memories:
                per_memory_states[(item["epoch"], memory_id)].append(item["state"])
    per_memory = []
    for (epoch, memory_id), states in sorted(per_memory_states.items()):
        per_memory.append({
            "epoch": epoch,
            "memory_id": memory_id,
            **_cohort(states),
        })
    per_prior_states: dict[tuple[int, str], list[str]] = defaultdict(list)
    for item in observations:
        for mission_id in item["prior_art_mission_ids"]:
            if (item["epoch"], mission_id) in missions:
                per_prior_states[(item["epoch"], mission_id)].append(item["state"])
    per_prior_art = [
        {"epoch": epoch, "mission_id": mission_id, **_cohort(states)}
        for (epoch, mission_id), states in sorted(per_prior_states.items())
    ]

    eligible = len(bindings)
    return {
        "analysis_kind": "observational_outcome_cohorts",
        "causal_claim": False,
        "coverage": {
            "eligible": eligible,
            "instrumented": instrumented,
            "unattributed": eligible - instrumented,
            "instrumented_rate": _rate(instrumented, eligible),
            "unsettled_excluded": unsettled_excluded,
        },
        "memory": {
            **selection_cohorts("memory_ids"),
            "per_memory": per_memory,
            "missing_referenced_ids": [
                {"epoch": epoch, "memory_id": memory_id,
                 "selection_count": count}
                for (epoch, memory_id), count
                in sorted(missing_memory_counts.items())
            ],
        },
        "prior_art": {
            **selection_cohorts("prior_art_mission_ids"),
            "per_mission": per_prior_art,
            "missing_referenced_ids": [
                {"epoch": epoch, "mission_id": mission_id,
                 "selection_count": count}
                for (epoch, mission_id), count
                in sorted(missing_prior_art_counts.items())
            ],
        },
    }


def _timestamp(value: object) -> float:
    if not isinstance(value, str) or not value:
        return float("-inf")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return float("-inf")


def ship_log(
    memory_rows: Iterable[Mapping[str, Any]],
    mission_rows: Iterable[Mapping[str, Any]],
    receipt_rows: Iterable[Mapping[str, Any]],
    *,
    limit: int = 20,
) -> dict[str, Any]:
    """Return a bounded newest-first log backed by merge Memories."""
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        raise ValueError("limit must be a positive integer")
    missions: dict[tuple[int, str], Mapping[str, Any]] = {}
    for row in mission_rows:
        key = _key(row, "mission_id")
        if key is not None:
            missions.setdefault(key, row)

    receipts: dict[tuple[int, str], list[Mapping[str, Any]]] = defaultdict(list)
    for row in receipt_rows:
        key = _key(row, "mission_id")
        if key is not None and row.get("effect") == "merge":
            receipts[key].append(row)
    for rows in receipts.values():
        rows.sort(key=lambda row: (
            -_timestamp(row.get("created_at")), str(row.get("receipt_id") or "")))

    merge_memories = []
    for row in memory_rows:
        key = _key(row, "memory_id")
        if key is not None and row.get("memory_kind") == "merge":
            merge_memories.append(row)
    merge_memories.sort(key=lambda row: (
        -_timestamp(row.get("created_at")), str(row.get("memory_id") or "")))

    entries = []
    for memory in merge_memories[:limit]:
        epoch = int(memory["epoch"])
        mission_id = memory.get("mission_id")
        mission_key = ((epoch, mission_id)
                       if isinstance(mission_id, str) and mission_id else None)
        mission = missions.get(mission_key) if mission_key else None
        receipt = receipts.get(mission_key, [None])[0] if mission_key else None
        receipt_payload = _payload(receipt) if receipt is not None else {}
        missing_links = []
        if mission_key is None:
            missing_links.append("source_mission_id")
        elif mission is None:
            missing_links.append("source_mission")
        if receipt is None:
            missing_links.append("merge_receipt")
        entries.append({
            "epoch": epoch,
            "memory_id": memory.get("memory_id"),
            "created_at": memory.get("created_at"),
            "statement": memory.get("statement"),
            "mission_id": mission_id,
            "mission_goal": mission.get("goal") if mission else None,
            "origin_idea_id": mission.get("origin_idea_id") if mission else None,
            "merge_receipt_id": receipt.get("receipt_id") if receipt else None,
            "sha": receipt_payload.get("sha") if receipt else None,
            "url": receipt_payload.get("url") if receipt else None,
            "missing_links": missing_links,
        })
    return {
        "analysis_kind": "provenance_backed_ship_log",
        "merge_memory_count": len(merge_memories),
        "limit": limit,
        "rows": entries,
    }
