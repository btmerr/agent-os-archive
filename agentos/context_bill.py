"""Context Bill: constructed-prompt + run.usage projection with explicit unknowns.

Every category is either an observed number or an explicit unknown marker with
a stated reason. Missing telemetry is never fabricated as zero.
"""

from __future__ import annotations

import math

from .graph import Graph, Node
from .usage import run_usage_head, mission_usage
from .context_assembly import projection

# Categories with no evidence source yet — always unknown, never zero.
_UNMEASURED: dict[str, str] = {
    "cache_miss": (
        "no evidence source distinguishes cache misses from cold input tokens"
    ),
    "repo_instructions": (
        "repo-level instruction files are not measured at prompt assembly"
    ),
    "skills_corpus": (
        "skills and corpus injection size is not recorded at assembly"
    ),
    "tool_schemas": "tool schema payload size is not recorded",
    "tool_results": "tool result payload size is not recorded",
    "discarded_output": (
        "compacted or discarded output size is not recorded on run.usage"
    ),
}

# Constructed-prompt char fields recorded on Run.payload['prompt_ref'].
_PROMPT_CHAR_FIELDS = (
    "role_preset_chars",
    "mission_block_chars",
    "engine_note_chars",
    "prompt_chars",
)

# run.usage Event fields projected into the bill (cached_input_tokens → cache_read).
_USAGE_FIELDS: tuple[tuple[str, str], ...] = (
    ("tokens", "tokens"),
    ("input_tokens", "input_tokens"),
    ("output_tokens", "output_tokens"),
    ("cache_read", "cached_input_tokens"),
    ("cache_write", "cache_creation_input_tokens"),
    ("reasoning_output_tokens", "reasoning_output_tokens"),
    ("compactions", "compactions"),
    ("cost_usd", "cost_usd"),
)


def _observed(value: int | float) -> dict:
    return {"status": "observed", "value": value}


def _unknown(reason: str) -> dict:
    return {"status": "unknown", "reason": reason}


def _numeric(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def _prompt_char_entry(prompt_ref: dict, key: str) -> dict:
    value = _numeric(prompt_ref.get(key))
    if value is not None:
        return _observed(int(value) if isinstance(value, float) and value == int(value)
                         else value)
    if key == "engine_note_chars" and (
            _numeric(prompt_ref.get("role_preset_chars")) is not None
            or _numeric(prompt_ref.get("mission_block_chars")) is not None):
        # Attribution is present but no engine note was appended.
        return _observed(0)
    return _unknown(
        f"prompt_ref lacks {key} (pre-Context-Bill run or missing attribution)"
    )


def _usage_entry(usage_payload: dict | None, source_key: str) -> dict:
    if usage_payload is None:
        return _unknown("no run.usage Event recorded for this run")
    value = _numeric(usage_payload.get(source_key))
    if value is not None:
        return _observed(value)
    return _unknown(
        f"run.usage.{source_key} not populated for this engine/run"
    )


def run_context_bill(graph: Graph, run: Node) -> dict:
    """Project one run's constructed prompt + usage into a Context Bill."""
    prompt_ref = run.payload.get("prompt_ref")
    if not isinstance(prompt_ref, dict):
        prompt_ref = {}
    usage = run_usage_head(graph, run)
    usage_payload = usage.payload if usage is not None else None

    constructed = {
        key: _prompt_char_entry(prompt_ref, key) for key in _PROMPT_CHAR_FIELDS
    }
    categories: dict[str, dict] = {
        bill_key: _usage_entry(usage_payload, source_key)
        for bill_key, source_key in _USAGE_FIELDS
    }
    for key, reason in _UNMEASURED.items():
        categories[key] = _unknown(reason)

    mission_id = run.provenance.get("mission")
    return {
        "run_id": run.id,
        "mission_id": mission_id if isinstance(mission_id, str) else None,
        "engine": (
            (usage_payload or {}).get("engine")
            or run.payload.get("engine")
        ),
        "usage_event_id": usage.id if usage is not None else None,
        "constructed_prompt": constructed,
        "categories": categories,
        "context": projection(prompt_ref),
        "context_observations": (usage_payload or {}).get("context_observations")
            or _unknown("CLI context observations were not recorded"),
        "reviews": [{"review_id": node.id,
                     "context": projection(node.payload.get("prompt_ref") or {}),
                     "criteria_confirmation": projection((node.payload.get("prompt_ref") or {}).get(
                         "criteria_confirmation") or {})}
                    for _, node in graph.neighbors(run.id, edge_type="produced", direction="out")
                    if node.type == "Review"],
    }


def mission_context_bill(graph: Graph, mission: Node) -> dict:
    """Per-run Context Bills for a mission plus an aggregate over those runs."""
    runs = [
        node for _, node in graph.neighbors(
            mission.id, edge_type="executed_as", direction="out",
        ) if node.type == "Run" and not node.payload.get("prepared_candidate")
    ]
    runs.sort(key=lambda node: node.id)
    bills = [run_context_bill(graph, run) for run in runs]
    conversation_id = mission.provenance.get("conversation")
    conversation = graph.head_of(conversation_id) if conversation_id and graph.get(conversation_id) else None
    planning = [{"turn": index, "context": projection(turn.get("prompt_ref") or {}),
                 "usage": turn.get("usage") or _unknown("planning usage not recorded")}
                for index, turn in enumerate((conversation.payload if conversation else {}).get("turns") or [])
                if turn.get("role") == "oracle"]
    return {
        "mission_id": mission.id,
        "runs": bills,
        "aggregate": _aggregate_bills(bills),
        "run_count": len(bills),
        "planning": planning,
    }


def context_bill(
    graph: Graph,
    *,
    mission: Node | None = None,
    run: Node | None = None,
) -> dict:
    """Read-side Context Bill projection (burn_report-shaped entry point).

    Pass exactly one of ``mission`` or ``run``. Mission scope returns per-run
    bills plus an aggregate; run scope returns a single bill.
    """
    if (mission is None) == (run is None):
        raise ValueError("context_bill requires exactly one of mission or run")
    if run is not None:
        return run_context_bill(graph, run)
    assert mission is not None
    return mission_context_bill(graph, mission)


def mission_accounting(graph: Graph, mission: Node) -> dict:
    """Full-detail accounting; summary requests never call this projection."""
    return {"usage": mission_usage(graph, mission),
            "context_bill": context_bill(graph, mission=mission)}


def _aggregate_bills(bills: list[dict]) -> dict:
    """Sum observed numbers across runs; any unknown keeps the aggregate unknown."""
    if not bills:
        return {
            "constructed_prompt": {
                key: _unknown("no runs on mission") for key in _PROMPT_CHAR_FIELDS
            },
            "categories": {
                **{
                    bill_key: _unknown("no runs on mission")
                    for bill_key, _ in _USAGE_FIELDS
                },
                **{key: _unknown(reason) for key, reason in _UNMEASURED.items()},
            },
        }

    constructed = {
        key: _sum_entries([bill["constructed_prompt"][key] for bill in bills], key)
        for key in _PROMPT_CHAR_FIELDS
    }
    category_keys = list(bills[0]["categories"])
    categories = {
        key: _sum_entries([bill["categories"][key] for bill in bills], key)
        for key in category_keys
    }
    return {"constructed_prompt": constructed, "categories": categories}


def _sum_entries(entries: list[dict], key: str) -> dict:
    if key in _UNMEASURED:
        return _unknown(_UNMEASURED[key])
    values: list[int | float] = []
    for entry in entries:
        if entry.get("status") != "observed":
            reason = entry.get("reason") or f"{key} unobserved on at least one run"
            return _unknown(reason)
        value = entry.get("value")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return _unknown(f"{key} observed entry is non-numeric")
        values.append(value)
    total = sum(values)
    if all(isinstance(v, int) for v in values):
        return _observed(int(total))
    return _observed(float(total))
