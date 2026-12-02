#!/usr/bin/env python3
"""Report recorded mission costs without changing durable graph data."""

from __future__ import annotations

import sys

# Direct script execution must not expose tools/operator.py as stdlib operator.
if __package__ in (None, ""):
    sys.path.pop(0)

import argparse
import json
import math
import os
from pathlib import Path

# Also suppress import caches when invoked without python -B.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.graph import Graph, GraphError
from agentos.report_graph import ReportGraphError, open_report_graph
import sqlite3
from agentos.usage import normalize_usage_observation, run_usage_head


def _source(phase, source_id, payload, reason=None, **extra):
    observation = normalize_usage_observation(payload)
    unknowns = []
    if observation.tokens is None:
        unknowns.append("tokens unavailable or invalid")
    if observation.cost_usd is None:
        unknowns.append("cost unavailable or invalid")
    return {
        "phase": phase, "source_id": source_id, **observation.as_dict(),
        "engine": payload.get("engine"), "effective_model": payload.get("effective_model"),
        "duration_ms": payload.get("duration_ms"),
        "cost_basis": payload.get("cost_basis", "not_recorded"),
        "unknown_reason": reason or ("; ".join(unknowns) or None), **extra,
    }


def _summary(records):
    tokens = [r["tokens"] for r in records if r["tokens"] is not None]
    costs = [r["cost_usd"] for r in records if r["cost_usd"] is not None]
    cost = math.fsum(costs) if costs else None
    if cost is not None and not math.isfinite(cost):
        raise ValueError("recorded costs exceed the finite report range")
    return {
        "record_count": len(records),
        "observed_tokens": sum(tokens) if tokens else None,
        "observed_cost_usd": cost,
        "unknown_token_records": len(records) - len(tokens),
        "unknown_cost_records": len(records) - len(costs),
    }


def mission_cost(graph: Graph, mission_id: str) -> dict:
    mission = graph.get(mission_id)
    if mission is None:
        raise ValueError(f"unknown mission: {mission_id}")
    if mission.type != "Mission":
        raise ValueError(f"{mission_id} is a {mission.type}, expected Mission")
    mission = graph.head_of(mission.id)
    if mission.type != "Mission":
        raise ValueError("mission head is not a Mission")
    sources = []
    conversation_id = mission.provenance.get("conversation")
    if isinstance(conversation_id, str) and graph.get(conversation_id):
        conversation = graph.head_of(conversation_id)
        if conversation.type == "Conversation":
            turns = conversation.payload.get("turns") or []
            if not isinstance(turns, list):
                raise ValueError("conversation turns are malformed")
            for index, turn in enumerate(turns):
                if isinstance(turn, dict) and turn.get("role") == "oracle":
                    usage = turn.get("usage")
                    if not isinstance(usage, dict):
                        usage = {"tokens": turn.get("tokens")}
                    sources.append(_source(
                        "planning", f"{conversation.id}:{index}",
                        usage,
                        None,
                    ))
    runs = {node.id: node for _, node in graph.neighbors(
        mission.id, edge_type="executed_as", direction="out",
    ) if node.type == "Run"}
    reviews = {}
    for run in sorted(runs.values(), key=lambda node: node.id):
        if not run.payload.get("prepared_candidate"):
            usage = run_usage_head(graph, run)
            if usage and (usage.type != "Event" or usage.payload.get("kind") != "run.usage"):
                raise ValueError(f"invalid usage head for Run {run.id}")
            sources.append(_source(
                "execution", run.id, usage.payload if usage else {},
                None if usage else "Run has no usage Event; tokens and cost are unknown",
                usage_event_id=usage.id if usage else None,
            ))
        for _, review in graph.neighbors(run.id, edge_type="reviewed_by", direction="out"):
            if review.type == "Review":
                review = graph.head_of(review.id)
                if review.type != "Review":
                    raise ValueError("review head is not a Review")
                reviews[review.id] = review
    for review_id in sorted(reviews):
        review = reviews[review_id]
        observations = review.payload.get("usage_observations")
        if isinstance(observations, list) and observations:
            for index, usage in enumerate(observations):
                sources.append(_source("review", f"{review_id}:{index}",
                                       usage if isinstance(usage, dict) else {}))
        else:
            sources.append(_source("review", review_id, {},
                "Review has no provider usage receipt; tokens and cost are unknown"))
        if review.payload.get("scoring"):
            sources.append(_source("review", f"{review_id}:scoring", {},
                "Mechanical scorer provider accounting is not recorded"))
    phases = {phase: _summary([s for s in sources if s["phase"] == phase])
              for phase in ("planning", "execution", "review")}
    limitations = ["Reported provider costs are not a billing reconciliation or subscription allocation"]
    for phase, summary in phases.items():
        if not summary["record_count"]:
            limitations.append(f"{phase.capitalize()} accounting is unavailable: no recorded sources")
        elif summary["unknown_cost_records"] or summary["unknown_token_records"]:
            limitations.append(
                f"{phase.capitalize()} accounting has "
                f"{summary['unknown_cost_records']} unknown cost record(s) and "
                f"{summary['unknown_token_records']} unknown token record(s)"
            )
    return {
        "mission_id": mission.id, "sources": sources, "phases": phases,
        "observed_cost_usd": _summary(sources)["observed_cost_usd"],
        "cost_complete": bool(sources) and all(
            p["record_count"] and not p["unknown_cost_records"] for p in phases.values()),
        "limitations": limitations,
    }


def format_text(report: dict) -> str:
    def cost(value):
        return "unknown" if value is None else f"${value:.6g} USD"

    lines = [f"Mission {report['mission_id']}",
             f"Known cost: {cost(report['observed_cost_usd'])}",
             f"All-in cost complete: {'yes' if report['cost_complete'] else 'no'}"]
    for phase, summary in report["phases"].items():
        tokens = summary["observed_tokens"]
        lines.append(
            f"{phase.capitalize()}: {summary['record_count']} records; "
            f"known cost {cost(summary['observed_cost_usd'])}; "
            f"tokens {tokens if tokens is not None else 'unknown'}; "
            f"unknown costs {summary['unknown_cost_records']}, "
            f"unknown tokens {summary['unknown_token_records']}"
        )
    lines.extend(f"Limitation: {item}" for item in report["limitations"])
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mission_id")
    parser.add_argument("--graph", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    path = args.graph or Path(os.environ.get("AGENTOS_STATE_ROOT") or
                              Path.home() / ".local/state/agent-os-v1") / "graph.sqlite3"
    try:
        with open_report_graph(path.expanduser(), explicit=False) as graph:
            report = mission_cost(graph, args.mission_id)
        print(json.dumps(report, indent=2, allow_nan=False) if args.json else format_text(report))
        return 0
    except (OSError, sqlite3.Error, GraphError, ReportGraphError, ValueError, TypeError,
            AttributeError, OverflowError) as exc:
        print(f"mission_cost: cannot report from {path}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
