#!/usr/bin/env python3
"""Build and query the private, read-only Agent OS analytics mart.

The builder snapshots the selected authority, verifies every epoch archive
against its manifest, and refreshes a private flattened SQLite analytical file.
It never opens a source graph writable. The report command turns that mart
into the first longitudinal "State of the Factory" report.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import statistics
import sys
import tempfile
from typing import Iterable, Mapping

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from agentos.paths import FILE_MODE, state_root  # noqa: E402
from agentos.attention import ROUTINE_DECISION_KINDS  # noqa: E402
from agentos.artifact_analytics import rank_idea_lineage  # noqa: E402
from agentos.factory_analytics import (  # noqa: E402
    binding_review_rounds,
    declared_writable_exposure,
    notification_efficacy,
    observed_gate_interventions,
    recovery_burden,
    cache_hit_share,
    reasoning_token_efficiency,
    throughput_and_concurrency,
)
from agentos.knowledge_analytics import (  # noqa: E402
    context_accounting,
    memory_selection_efficacy,
    ship_log,
)
from agentos.advisory_analytics import (  # noqa: E402
    approval_risk_cohorts,
    engine_signal_drift,
    failure_episodes,
    retry_economics,
    stage_eta,
)
from agentos.engine_health import (  # noqa: E402
    engine_signal_window_report,
)
from agentos.graph_film import (  # noqa: E402
    FILM_MAX_NODES,
    FILM_SCHEMA,
    GraphFilmError,
    build_graph_film,
    build_public_graph_film,
    render_graph_film_html,
)
from agentos.report_graph import snapshot_graph  # noqa: E402
from agentos.usage import (  # noqa: E402
    normalize_run_usage_v2, normalize_usage_observation, parse_timestamp,
)

MART_SCHEMA = "agentos-graphmart.v1"
REPORT_SCHEMA = "agentos-factory-report.v1"
USAGE_COMPARISON_COVERAGE_THRESHOLD = 0.8
_TERMINAL_STATES = frozenset({
    "MERGED", "ALREADY_SATISFIED", "FAILED", "RECOVERY_REQUIRED",
    "RECOMPOSE_BLOCKED", "CANCELLED",
})
_SUCCESS_STATES = frozenset({"MERGED", "ALREADY_SATISFIED"})
_FINAL_STATES = _SUCCESS_STATES | frozenset({"CANCELLED"})
_STUCK_STATES = frozenset({
    "FAILED", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED",
})
_RETRY_TRIGGERS = frozenset({
    "retry_run", "retry_pipeline", "amendment_approved",
    "amendment_rejected", "cancel",
})


class GraphMartError(RuntimeError):
    """The mart could not be built without weakening its input contract."""


@dataclass(frozen=True)
class Source:
    epoch: int
    kind: str
    path: Path
    sha256: str
    recorded_path: Path | None = None


_DDL = """
CREATE TABLE mart_metadata (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE epochs (
  epoch INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  source_path TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  first_created_at TEXT,
  last_created_at TEXT,
  node_count INTEGER NOT NULL,
  edge_count INTEGER NOT NULL
);
CREATE TABLE nodes (
  epoch INTEGER NOT NULL,
  node_id TEXT NOT NULL,
  node_type TEXT NOT NULL,
  created_at TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  provenance_json TEXT NOT NULL,
  digest TEXT,
  PRIMARY KEY (epoch, node_id)
);
CREATE INDEX nodes_type_time ON nodes(node_type, created_at);
CREATE TABLE edges (
  epoch INTEGER NOT NULL,
  edge_id INTEGER NOT NULL,
  src TEXT NOT NULL,
  dst TEXT NOT NULL,
  edge_type TEXT NOT NULL,
  edge_kind TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (epoch, edge_id)
);
CREATE INDEX edges_src_type ON edges(epoch, src, edge_type);
CREATE INDEX edges_dst_type ON edges(epoch, dst, edge_type);
CREATE TABLE missions (
  epoch INTEGER NOT NULL,
  mission_id TEXT NOT NULL,
  origin_idea_id TEXT,
  conversation_id TEXT,
  created_at TEXT NOT NULL,
  final_state TEXT,
  repository_root TEXT,
  repository_slug TEXT,
  goal TEXT,
  mission_class TEXT,
  execution_engine TEXT,
  planning_engine TEXT,
  review_engine TEXT,
  workflow_mode TEXT,
  payload_json TEXT NOT NULL,
  PRIMARY KEY (epoch, mission_id)
);
CREATE INDEX missions_time ON missions(created_at);
CREATE TABLE runs (
  epoch INTEGER NOT NULL,
  run_id TEXT NOT NULL,
  mission_id TEXT,
  created_at TEXT NOT NULL,
  started_at TEXT,
  engine TEXT,
  model TEXT,
  effort TEXT,
  execution_host TEXT,
  prepared_candidate INTEGER NOT NULL,
  usage_event_id TEXT,
  tokens INTEGER,
  cost_usd REAL,
  wall_time_seconds REAL,
  cost_basis TEXT NOT NULL,
  usage_schema TEXT NOT NULL,
  effective_provider TEXT,
  usage_model TEXT,
  input_tokens INTEGER,
  cached_input_tokens INTEGER,
  output_tokens INTEGER,
  reasoning_output_tokens INTEGER,
  active_execution_seconds REAL,
  raw_provider_json TEXT NOT NULL,
  usage_json TEXT NOT NULL,
  logical_run_id TEXT NOT NULL,
  logical_run_selected INTEGER NOT NULL,
  continuation_of TEXT,
  reviewed_candidate_status TEXT,
  final_diff_lines INTEGER,
  reviewed_manifest_digest TEXT,
  reviewed_head_commit TEXT,
  payload_json TEXT NOT NULL,
  PRIMARY KEY (epoch, run_id)
);
CREATE INDEX runs_mission ON runs(epoch, mission_id);
CREATE INDEX runs_logical ON runs(epoch, logical_run_id, logical_run_selected);
CREATE TABLE reviews (
  epoch INTEGER NOT NULL,
  review_id TEXT NOT NULL,
  run_id TEXT,
  mission_id TEXT,
  created_at TEXT NOT NULL,
  reviewer_engine TEXT,
  approve INTEGER NOT NULL,
  head_commit TEXT,
  blocker_count INTEGER NOT NULL,
  payload_json TEXT NOT NULL,
  PRIMARY KEY (epoch, review_id)
);
CREATE INDEX reviews_run ON reviews(epoch, run_id);
CREATE TABLE decisions (
  epoch INTEGER NOT NULL,
  decision_id TEXT NOT NULL,
  mission_id TEXT,
  created_at TEXT NOT NULL,
  decision_kind TEXT,
  title TEXT,
  answer_id TEXT,
  answered_at TEXT,
  choice TEXT,
  answer_delay_seconds REAL,
  payload_json TEXT NOT NULL,
  answer_payload_json TEXT,
  PRIMARY KEY (epoch, decision_id)
);
CREATE INDEX decisions_mission ON decisions(epoch, mission_id);
CREATE TABLE events (
  epoch INTEGER NOT NULL,
  event_id TEXT NOT NULL,
  owner_node_id TEXT,
  mission_id TEXT,
  run_id TEXT,
  created_at TEXT NOT NULL,
  event_kind TEXT,
  state TEXT,
  trigger TEXT,
  payload_json TEXT NOT NULL,
  PRIMARY KEY (epoch, event_id)
);
CREATE INDEX events_mission_time ON events(epoch, mission_id, created_at);
CREATE INDEX events_kind_time ON events(event_kind, created_at);
CREATE TABLE receipts (
  epoch INTEGER NOT NULL,
  receipt_id TEXT NOT NULL,
  target_node_id TEXT,
  run_id TEXT,
  mission_id TEXT,
  created_at TEXT NOT NULL,
  effect TEXT,
  result TEXT,
  payload_json TEXT NOT NULL,
  PRIMARY KEY (epoch, receipt_id)
);
CREATE INDEX receipts_effect_time ON receipts(effect, created_at);
CREATE TABLE memories (
  epoch INTEGER NOT NULL,
  memory_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  memory_kind TEXT,
  repository_root TEXT,
  statement TEXT,
  source_node_id TEXT,
  mission_id TEXT,
  payload_json TEXT NOT NULL,
  PRIMARY KEY (epoch, memory_id)
);
CREATE INDEX memories_kind_time ON memories(memory_kind, created_at);
"""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return "sha256:" + digest.hexdigest()


def _read_object(raw: str, *, label: str) -> dict:
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise GraphMartError(f"invalid JSON in {label}: {exc}") from exc
    if not isinstance(value, dict):
        raise GraphMartError(f"expected an object in {label}")
    return value


def _text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _archive_sources(root: Path) -> list[Source]:
    sources: list[Source] = []
    archive_root = root / "archive"
    for manifest_path in sorted(archive_root.glob("epoch-*/manifest.json")):
        manifest = _read_object(
            manifest_path.read_text(encoding="utf-8"), label=str(manifest_path))
        epoch = manifest.get("epoch")
        database = manifest.get("database")
        expected = manifest.get("database_sha256")
        if (not isinstance(epoch, int) or epoch <= 0
                or not isinstance(database, str) or Path(database).name != database
                or not isinstance(expected, str)):
            raise GraphMartError(f"invalid epoch manifest {manifest_path}")
        path = manifest_path.parent / database
        if not path.is_file():
            raise GraphMartError(f"archive database missing: {path}")
        observed = _sha256(path)
        if observed != expected:
            raise GraphMartError(
                f"archive digest mismatch for epoch {epoch}: {observed}")
        sources.append(Source(epoch, "archive", path, observed))
    if len({source.epoch for source in sources}) != len(sources):
        raise GraphMartError("duplicate archive epoch")
    return sources


def _current_epoch(root: Path, archives: Iterable[Source]) -> int:
    sidecar = root / "epoch.json"
    if sidecar.is_file():
        payload = _read_object(
            sidecar.read_text(encoding="utf-8"), label=str(sidecar))
        epoch = payload.get("epoch")
        if isinstance(epoch, int) and epoch > 0:
            return epoch
        raise GraphMartError(f"invalid current epoch in {sidecar}")
    return max((source.epoch for source in archives), default=0) + 1


def _connect_source(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _usage_fact_value(fact: object) -> object | None:
    if (isinstance(fact, Mapping)
            and fact.get("status") in {"observed", "estimated"}):
        return fact.get("value")
    return None


def _reviewed_candidate(
    run_id: str, *, payloads: Mapping[str, dict], created: Mapping[str, str],
    reviews_by_run: Mapping[str, list[str]], manifests_by_run: Mapping[str, list[str]],
) -> dict | None:
    """Select the final manifest observation bound to the final binding Review."""
    reviews = [
        review_id for review_id in reviews_by_run.get(run_id, [])
        if not payloads[review_id].get("checkpoint")
        and isinstance(payloads[review_id].get("head_commit"), str)
        and isinstance(payloads[review_id].get("manifest_digest"), str)
    ]
    if not reviews:
        return None
    review_id = max(reviews, key=lambda item: (created[item], item))
    review = payloads[review_id]
    matching = [
        event_id for event_id in manifests_by_run.get(run_id, [])
        if payloads[event_id].get("head_commit") == review["head_commit"]
        and payloads[event_id].get("manifest_digest") == review["manifest_digest"]
    ]
    if not matching:
        return None
    event = payloads[max(matching, key=lambda item: (created[item], item))]
    manifest = event.get("manifest")
    entries = manifest.get("entries") if isinstance(manifest, dict) else None
    binary = bool(
        isinstance(entries, list)
        and any(isinstance(entry, dict) and entry.get("binary") is True
                for entry in entries)
    )
    stats = event.get("candidate_stats")
    lines = stats.get("diff_lines") if isinstance(stats, dict) else None
    result = {
        "manifest_digest": review["manifest_digest"],
        "head_commit": review["head_commit"],
    }
    if binary:
        return {**result, "status": "binary"}
    if isinstance(lines, int) and not isinstance(lines, bool) and lines >= 0:
        return {
            **result, "status": "zero_diff" if lines == 0 else "text",
            "line_delta": lines,
        }
    return result


def _logical_run_projection(
    payloads: Mapping[str, dict], types: Mapping[str, str],
    created: Mapping[str, str],
) -> tuple[dict[str, str], set[str]]:
    run_ids = {node_id for node_id, node_type in types.items()
               if node_type == "Run"}

    def root(run_id: str) -> str:
        seen = {run_id}
        current = run_id
        while True:
            parent = payloads[current].get("continuation_of")
            if not isinstance(parent, str) or parent not in run_ids or parent in seen:
                return current
            seen.add(parent)
            current = parent

    roots = {run_id: root(run_id) for run_id in run_ids}
    groups: dict[str, list[str]] = defaultdict(list)
    for run_id, logical_id in roots.items():
        if not payloads[run_id].get("prepared_candidate"):
            groups[logical_id].append(run_id)
    selected = {
        max(group, key=lambda item: (created[item], item))
        for group in groups.values() if group
    }
    return roots, selected


#: Payload fields other rows read, per node type; only these stay in memory.
_LOOKUP_FIELDS = {"Run": ("continuation_of", "prepared_candidate"),
                  "Review": ("checkpoint", "head_commit", "manifest_digest")}
#: Events kept whole: a Run's usage and its manifest observations.
_KEPT_EVENT_KINDS = ("run.usage", "manifest.observed")
#: Node types that get a row in a derived table.
_DERIVED_TYPES = ("Mission", "Run", "Review", "Decision", "Event", "Receipt", "Memory")
_LOOKUP_EDGES = ("executed_as", "reviewed_by", "decides", "answers", "produced",
                 "receipt_of", "proposes", "derived_from")


def _load_source(mart: sqlite3.Connection, source: Source) -> None:
    """Load one epoch by streaming its rows.

    Memory holds identities and small lookups, never every payload: the core's
    graph carries 2.7 GB of payloads and 1.3 million edges, and holding them
    all failed with MemoryError (2026-11-07). Pass one copies the raw rows and
    collects the lookups; pass two derives the analytical rows.
    """
    source_db = _connect_source(source.path)
    try:
        if not (_table_exists(source_db, "nodes")
                and _table_exists(source_db, "edges")):
            raise GraphMartError(f"source lacks graph tables: {source.path}")
        state_by_mission: dict[str, str] = {}
        if _table_exists(source_db, "missions"):
            state_by_mission = {
                str(row[0]): str(row[1]) for row in source_db.execute(
                    "SELECT mission_id,state FROM missions")
            }
        from agentos.graphmart_incremental import changed_component
        changed, changed_edges = changed_component(
            mart, source.epoch, source_db, state_by_mission)
        _load_rows(mart, source, source_db, changed, changed_edges, state_by_mission)
    finally:
        source_db.close()


def _load_rows(mart: sqlite3.Connection, source: Source, source_db: sqlite3.Connection,
               changed: set[str] | None, changed_edges: set | None,
               state_by_mission: Mapping[str, str]) -> None:
    payloads: dict[str, dict] = {}
    types: dict[str, str] = {}
    created: dict[str, str] = {}
    node_count = edge_count = 0
    for row in source_db.execute(
            "SELECT id,type,payload,provenance,digest,created_at FROM nodes "
            "ORDER BY id"):
        node_id = sys.intern(str(row["id"]))
        payload = _read_object(
            row["payload"], label=f"{source.path}:{node_id}:payload")
        _read_object(row["provenance"], label=f"{source.path}:{node_id}:provenance")
        node_type = sys.intern(str(row["type"]))
        types[node_id] = node_type
        created[node_id] = str(row["created_at"])
        node_count += 1
        if node_type == "Answer" or (
                node_type == "Event" and payload.get("kind") in _KEPT_EVENT_KINDS):
            payloads[node_id] = payload
        elif node_type in _LOOKUP_FIELDS:
            payloads[node_id] = {field: payload.get(field)
                                 for field in _LOOKUP_FIELDS[node_type]}
        if changed is not None and node_id not in changed:
            continue
        mart.execute(
            "INSERT INTO nodes VALUES(?,?,?,?,?,?,?)",
            (source.epoch, node_id, node_type, created[node_id],
             row["payload"], row["provenance"], row["digest"]),
        )
    edges_by_type: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for row in source_db.execute(
            "SELECT id,src,dst,type,kind,created_at FROM edges ORDER BY id"):
        edge_count += 1
        if changed_edges is None or row["id"] in changed_edges:
            mart.execute(
                "INSERT INTO edges VALUES(?,?,?,?,?,?,?)",
                (source.epoch, row["id"], row["src"], row["dst"], row["type"],
                 row["kind"], row["created_at"]),
            )
        edge_type, src, dst = str(row["type"]), str(row["src"]), str(row["dst"])
        # derived_from is most of the graph; only Conversation -> Idea is read.
        if edge_type in _LOOKUP_EDGES and (edge_type != "derived_from" or (
                types.get(src) == "Conversation" and types.get(dst) == "Idea")):
            edges_by_type[edge_type].append((src, dst))
    run_to_mission = {
        dst: src for src, dst in edges_by_type["executed_as"]
        if types.get(src) == "Mission" and types.get(dst) == "Run"
    }
    review_to_run = {
        dst: src for src, dst in edges_by_type["reviewed_by"]
        if types.get(src) == "Run" and types.get(dst) == "Review"
    }
    decision_to_mission = {
        src: dst for src, dst in edges_by_type["decides"]
        if types.get(src) == "Decision" and types.get(dst) == "Mission"
    }
    answers: dict[str, list[str]] = defaultdict(list)
    for answer, decision in edges_by_type["answers"]:
        if types.get(answer) == "Answer" and types.get(decision) == "Decision":
            answers[decision].append(answer)
    produced_by: dict[str, str] = {}
    for owner, artifact in edges_by_type["produced"]:
        produced_by[artifact] = owner
    receipt_target = {
        src: dst for src, dst in edges_by_type["receipt_of"]
        if types.get(src) == "Receipt"
    }
    conversation_to_mission = {
        src: dst for src, dst in edges_by_type["proposes"]
        if types.get(src) == "Conversation" and types.get(dst) == "Mission"
    }
    conversation_to_idea = {
        src: dst for src, dst in edges_by_type["derived_from"]
        if types.get(src) == "Conversation" and types.get(dst) == "Idea"
    }
    mission_to_conversation = {
        mission: conversation for conversation, mission
        in conversation_to_mission.items()
    }

    usage_by_run: dict[str, list[str]] = defaultdict(list)
    manifests_by_run: dict[str, list[str]] = defaultdict(list)
    for event_id, owner in produced_by.items():
        kind = payloads.get(event_id, {}).get("kind")
        if (types.get(event_id) == "Event" and types.get(owner) == "Run"
                and kind == "run.usage"):
            usage_by_run[owner].append(event_id)
        if (types.get(event_id) == "Event" and types.get(owner) == "Run"
                and kind == "manifest.observed"):
            manifests_by_run[owner].append(event_id)
    reviews_by_run: dict[str, list[str]] = defaultdict(list)
    for review_id, run_id in review_to_run.items():
        reviews_by_run[run_id].append(review_id)
    logical_roots, selected_logical_runs = _logical_run_projection(
        payloads, types, created)

    for row in source_db.execute(
            "SELECT id,payload,provenance FROM nodes WHERE type IN ("
            + ",".join("?" * len(_DERIVED_TYPES)) + ") ORDER BY id", _DERIVED_TYPES):
        node_id = str(row["id"])
        if changed is not None and node_id not in changed:
            continue
        node_type = types[node_id]
        payload = _read_object(row["payload"], label=f"{source.path}:{node_id}:payload")
        provenance = _read_object(
            row["provenance"], label=f"{source.path}:{node_id}:provenance")
        payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        if node_type == "Mission":
            repository = payload.get("repository") or {}
            engine_mix = payload.get("engine_mix") or {}
            conversation = mission_to_conversation.get(node_id)
            mart.execute(
                "INSERT INTO missions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (source.epoch, node_id,
                 conversation_to_idea.get(conversation), conversation,
                 created[node_id], state_by_mission.get(node_id),
                 repository.get("root"), repository.get("slug"),
                 payload.get("goal"), payload.get("mission_class"),
                 engine_mix.get("execution") or payload.get("engine"),
                 engine_mix.get("planning"), engine_mix.get("review"),
                 payload.get("workflow_mode"), payload_json),
            )
        elif node_type == "Run":
            usage_ids = usage_by_run.get(node_id, [])
            usage_id = (max(usage_ids, key=lambda item: (created[item], item))
                        if usage_ids else None)
            usage = payloads[usage_id] if usage_id else {}
            candidate = _reviewed_candidate(
                node_id, payloads=payloads, created=created,
                reviews_by_run=reviews_by_run,
                manifests_by_run=manifests_by_run,
            )
            envelope = normalize_run_usage_v2(
                usage, run_payload=payload, reviewed_candidate=candidate)
            normalized = normalize_usage_observation(usage)
            cost_basis = (
                "reported" if normalized.cost_usd is not None else "unpriced")
            wall = usage.get("wall_time_seconds")
            wall = float(wall) if isinstance(wall, (int, float)) \
                and not isinstance(wall, bool) and math.isfinite(wall) else None
            mart.execute(
                "INSERT INTO runs VALUES(" + ",".join("?" * 33) + ")",
                (source.epoch, node_id, run_to_mission.get(node_id),
                 created[node_id], payload.get("started_at"),
                 payload.get("engine"), payload.get("model"),
                 payload.get("effort"), payload.get("execution_host") or "local",
                 int(bool(payload.get("prepared_candidate"))), usage_id,
                 normalized.tokens, normalized.cost_usd, wall, cost_basis,
                 envelope["schema"],
                 _usage_fact_value(envelope["effective_provider"]),
                 _usage_fact_value(envelope["effective_model"]),
                 _usage_fact_value(envelope["tokens"]["input"]),
                 _usage_fact_value(envelope["tokens"]["cache_read"]),
                 _usage_fact_value(envelope["tokens"]["output"]),
                 _usage_fact_value(envelope["tokens"]["reasoning"]),
                 _usage_fact_value(envelope["active_execution_seconds"]),
                 json.dumps(envelope["raw_provider_facts"], sort_keys=True,
                            separators=(",", ":")),
                 json.dumps(envelope, sort_keys=True, separators=(",", ":")),
                 logical_roots[node_id],
                 int(node_id in selected_logical_runs),
                 payload.get("continuation_of"),
                 _usage_fact_value(envelope["reviewed_candidate"]["status"]),
                 _usage_fact_value(envelope["reviewed_candidate"]["line_delta"]),
                 _usage_fact_value(
                     envelope["reviewed_candidate"]["manifest_digest"]),
                 _usage_fact_value(envelope["reviewed_candidate"]["head_commit"]),
                 payload_json),
            )
        elif node_type == "Review":
            run_id = review_to_run.get(node_id)
            blockers = payload.get("blockers")
            mart.execute(
                "INSERT INTO reviews VALUES(?,?,?,?,?,?,?,?,?,?)",
                (source.epoch, node_id, run_id, run_to_mission.get(run_id),
                 created[node_id], payload.get("reviewer_engine"),
                 int(payload.get("approve") is True), payload.get("head_commit"),
                 len(blockers) if isinstance(blockers, list) else 0,
                 payload_json),
            )
        elif node_type == "Decision":
            answer_ids = sorted(answers.get(node_id, []))
            answer_id = answer_ids[-1] if answer_ids else None
            answer = payloads[answer_id] if answer_id else None
            answered_at = created.get(answer_id) if answer_id else None
            delay = _duration_seconds(created[node_id], answered_at)
            mart.execute(
                "INSERT INTO decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (source.epoch, node_id, decision_to_mission.get(node_id),
                 created[node_id], payload.get("kind") or "approval",
                 payload.get("title"), answer_id, answered_at,
                 answer.get("choice") if answer else None, delay, payload_json,
                 (json.dumps(answer, sort_keys=True, separators=(",", ":"))
                  if answer else None)),
            )
        elif node_type == "Event":
            owner = produced_by.get(node_id)
            mission_id = payload.get("mission") or provenance.get("mission")
            run_id = payload.get("run_id")
            if types.get(owner) == "Mission":
                mission_id = mission_id or owner
            elif types.get(owner) == "Run":
                run_id = run_id or owner
                mission_id = mission_id or run_to_mission.get(owner)
            mart.execute(
                "INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?)",
                (source.epoch, node_id, owner, mission_id, run_id,
                 created[node_id], _text(payload.get("kind")),
                 _text(payload.get("state")), _text(payload.get("trigger")),
                 payload_json),
            )
        elif node_type == "Receipt":
            target = receipt_target.get(node_id)
            run_id = payload.get("run")
            if not run_id and types.get(target) == "Run":
                run_id = target
            mission_id = (payload.get("mission")
                          or provenance.get("mission")
                          or run_to_mission.get(run_id))
            result = payload.get("result")
            mart.execute(
                "INSERT INTO receipts VALUES(?,?,?,?,?,?,?,?,?)",
                (source.epoch, node_id, target, run_id, mission_id,
                 created[node_id], payload.get("effect"),
                 (json.dumps(result, sort_keys=True, separators=(",", ":"))
                  if isinstance(result, (dict, list)) else result), payload_json),
            )
        elif node_type == "Memory":
            scope = payload.get("scope") or {}
            memory_source = payload.get("source") or {}
            mart.execute(
                "INSERT INTO memories VALUES(?,?,?,?,?,?,?,?,?)",
                (source.epoch, node_id, created[node_id], payload.get("kind"),
                 scope.get("repo_root"), payload.get("statement"),
                 memory_source.get("node_id"), memory_source.get("mission_id"),
                 payload_json),
            )

    mart.execute(
        "INSERT OR REPLACE INTO epochs VALUES(?,?,?,?,?,?,?,?)",
        (source.epoch, source.kind,
         str(source.recorded_path or source.path), source.sha256,
         min(created.values(), default=None), max(created.values(), default=None),
         node_count, edge_count),
    )


#: SQLite files that sit beside a database while a connection writes it.
_JOURNAL_SUFFIXES = ("-journal", "-wal", "-shm")


def _discard_build_files(temporary: Path, *, strict: bool) -> None:
    """Remove one build's temporary database and its journals, nothing else.

    ``strict=False`` is the failure path: a removal error is swallowed so it
    never replaces the build's original failure.
    """
    failure: OSError | None = None
    for path in (temporary, *(temporary.with_name(temporary.name + suffix)
                              for suffix in _JOURNAL_SUFFIXES)):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            failure = failure or exc
    if failure is not None and strict:
        raise failure


def build_mart(root: Path, output: Path) -> dict:
    """Atomically build a mart from verified archives and a live snapshot."""
    root = Path(root).expanduser().resolve()
    output = Path(output).expanduser().resolve()
    from agentos.storage.runtime import selected_config
    if selected_config(root) is None:
        raise GraphMartError(f"no PostgreSQL graph selected at {root}")
    archives = _archive_sources(root)
    current_epoch = _current_epoch(root, archives)
    if current_epoch in {source.epoch for source in archives}:
        raise GraphMartError(f"current epoch {current_epoch} duplicates archive")
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{output.name}.", suffix=".tmp", dir=output.parent)
    temporary = Path(temporary_name)
    published = False
    try:
        os.close(descriptor)
        temporary.unlink()
        # Beside the export cache when one is set, so the snapshot is a hard
        # link rather than a copy; a killed refresh's folder is swept later.
        from agentos.storage.report_snapshot import report_directory, report_temp_root
        with report_directory("agentos-report-", report_temp_root()) as tmp:
            live_snapshot = Path(tmp) / "graph.sqlite3"
            snapshot_graph(root / "graph.sqlite3", live_snapshot)
            sources = [*archives, Source(
                current_epoch, "postgresql", live_snapshot, _sha256(live_snapshot),
                recorded_path=root / "postgres.json")]
            mart = sqlite3.connect(str(temporary))
            try:
                from agentos.graphmart_incremental import seed
                incremental = seed(output, mart, root, sources)
                if not incremental:
                    mart.executescript(_DDL)
                generated_at = datetime.now(timezone.utc).isoformat().replace(
                    "+00:00", "Z")
                mart.execute("INSERT INTO mart_metadata VALUES(?,?)",
                             ("schema", MART_SCHEMA))
                mart.execute("INSERT INTO mart_metadata VALUES(?,?)",
                             ("generated_at", generated_at))
                mart.execute("INSERT INTO mart_metadata VALUES(?,?)",
                             ("source_state_root", str(root)))
                mart.execute("INSERT INTO mart_metadata VALUES(?,?)", ("extractor_version", "2"))
                mart.execute("INSERT INTO mart_metadata VALUES(?,?)", ("refresh_mode", "incremental" if incremental else "full"))
                with closing(sqlite3.connect(live_snapshot)) as source_db:
                    source = source_db.execute("SELECT value FROM meta WHERE key='report_source'").fetchone()[0]
                mart.execute("INSERT INTO mart_metadata VALUES(?,?)", ("report_source", source))
                for source in sources[-1:] if incremental else sources:
                    _load_source(mart, source)
                mart.commit()
                row = mart.execute("PRAGMA integrity_check").fetchone()
                if not row or row[0] != "ok":
                    raise GraphMartError(f"mart integrity check failed: {row}")
                counts = {
                    table: mart.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    for table in ("epochs", "nodes", "edges", "missions", "runs",
                                  "reviews", "decisions", "events", "receipts",
                                  "memories")
                }
            finally:
                mart.close()
        os.chmod(temporary, FILE_MODE)
        os.replace(temporary, output)
        os.chmod(output, FILE_MODE)
        published = True
    finally:
        # Every connection is closed above; a failed build leaves no files.
        _discard_build_files(temporary, strict=published)
    return {"schema": MART_SCHEMA, "output": str(output), "counts": counts,
            "refresh_mode": "incremental" if incremental else "full"}


def _duration_seconds(start: object, end: object) -> float | None:
    left = parse_timestamp(start)
    right = parse_timestamp(end)
    if left is None or right is None or right < left:
        return None
    return (right - left).total_seconds()


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(fraction * len(ordered)) - 1)
    return round(ordered[index], 3)


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _coverage(numerator: int, denominator: int) -> dict:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "coverage": _rate(numerator, denominator),
    }


def _covered_comparison(
    value: float | None, coverage: Mapping, *, zero_status: str | None = None,
) -> dict:
    observed = coverage.get("coverage")
    if observed is None or observed < USAGE_COMPARISON_COVERAGE_THRESHOLD:
        return {
            "status": "insufficient_coverage",
            "value": None,
            "coverage": dict(coverage),
            "required_coverage": USAGE_COMPARISON_COVERAGE_THRESHOLD,
        }
    if value is None and zero_status:
        return {
            "status": zero_status, "value": None,
            "coverage": dict(coverage),
            "required_coverage": USAGE_COMPARISON_COVERAGE_THRESHOLD,
        }
    return {
        "status": "comparable", "value": value,
        "coverage": dict(coverage),
        "required_coverage": USAGE_COMPARISON_COVERAGE_THRESHOLD,
    }


def _usage_analysis(runs: list[dict]) -> dict:
    denominator = len(runs)
    fields = {
        name: _coverage(sum(run.get(column) is not None for run in runs), denominator)
        for name, column in (
            ("effective_provider", "effective_provider"),
            ("effective_model", "usage_model"),
            ("tokens.total", "tokens"),
            ("tokens.input", "input_tokens"),
            ("tokens.cache_read", "cached_input_tokens"),
            ("tokens.output", "output_tokens"),
            ("tokens.reasoning", "reasoning_output_tokens"),
            ("cost_usd", "cost_usd"),
            ("active_execution_seconds", "active_execution_seconds"),
            ("reviewed_candidate.line_delta", "final_diff_lines"),
        )
    }
    paired = [run for run in runs if run.get("cost_usd") is not None
              and run.get("final_diff_lines") is not None]
    pair_coverage = _coverage(len(paired), denominator)
    diff_lines = sum(run["final_diff_lines"] for run in paired)
    per_diff = (round(sum(run["cost_usd"] for run in paired) / diff_lines, 6)
                if diff_lines else None)
    cost_values = [run["cost_usd"] for run in runs
                   if run.get("cost_usd") is not None]
    cost_per_covered_run = (
        round(sum(cost_values) / len(cost_values), 6) if cost_values else None)
    return {
        "coverage_threshold": USAGE_COMPARISON_COVERAGE_THRESHOLD,
        "logical_run_count": denominator,
        "coverage": fields,
        "candidate_results": {
            "text": sum(run.get("reviewed_candidate_status") == "text"
                        for run in runs),
            "binary": sum(run.get("reviewed_candidate_status") == "binary"
                          for run in runs),
            "zero_diff": sum(run.get("reviewed_candidate_status") == "zero_diff"
                             for run in runs),
        },
        "comparisons": {
            "observed_cost_per_covered_run_usd": _covered_comparison(
                cost_per_covered_run, fields["cost_usd"]),
            "observed_cost_per_reviewed_diff_line_usd": _covered_comparison(
                per_diff, pair_coverage,
                zero_status="zero_diff" if paired and not diff_lines else None),
        },
    }


def _comparison(current: int | float | None,
                previous: int | float | None) -> dict:
    result = {
        "current": current,
        "previous": previous,
        "absolute_change": None,
        "relative_change": None,
    }
    if current is None or previous is None:
        return result
    difference = current - previous
    result["absolute_change"] = (
        difference if isinstance(current, int) and isinstance(previous, int)
        else round(difference, 4))
    if previous != 0:
        result["relative_change"] = round(difference / previous, 4)
    return result


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 3) if values else None


def _comparison_block(*, days: int, start: datetime,
                      previous_start: datetime,
                      current: Mapping[str, int | float | None],
                      previous: Mapping[str, int | float | None],
                      current_stages: Mapping[str, Mapping],
                      previous_stages: Mapping[str, int | float | None]) -> dict:
    return {
        "basis": "preceding_equal_window",
        "window": {
            "days": days,
            "start": previous_start.isoformat().replace("+00:00", "Z"),
            "end": start.isoformat().replace("+00:00", "Z"),
            "end_exclusive": True,
        },
        "metrics": {
            name: _comparison(value, previous.get(name))
            for name, value in current.items()
        },
        "stage_median_seconds": {
            name: _comparison(
                current_stages.get(name, {}).get("median_seconds"),
                previous_stages.get(name))
            for name in sorted(set(current_stages) | set(previous_stages))
        },
    }


def _wilson(successes: int, total: int) -> list[float] | None:
    if not total:
        return None
    z = 1.959963984540054
    proportion = successes / total
    denominator = 1 + z * z / total
    center = (proportion + z * z / (2 * total)) / denominator
    radius = z * math.sqrt(
        proportion * (1 - proportion) / total + z * z / (4 * total * total)
    ) / denominator
    return [round(max(0.0, center - radius), 4),
            round(min(1.0, center + radius), 4)]


def _json_row(row: sqlite3.Row) -> dict:
    return dict(row)


def _rows_in_window(rows: Iterable[dict], predicate) -> list[dict]:
    return [row for row in rows if predicate(row.get("created_at"))]


def _admission_kind(node: Mapping) -> bool:
    try:
        payload = json.loads(node.get("payload_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        return False
    return isinstance(payload, dict) and payload.get("kind") in {
        "admission.assessment", "admission.slot_claim"}


def _planning_view(node: dict) -> dict:
    """A Conversation row with only the payload fields the report reads.

    Turn text makes Conversations the largest nodes (1.37 GB on the core,
    2026-11-07); the report reads each turn's role, time and prompt
    reference, and the planning context selection.
    """
    try:
        payload = json.loads(node["payload_json"])
    except (TypeError, json.JSONDecodeError):
        return node
    if not isinstance(payload, dict):
        return node
    view = {key: payload[key] for key in ("planning_context_selection",) if key in payload}
    if "turns" in payload:
        turns = payload["turns"]
        view["turns"] = [
            {key: turn[key] for key in ("role", "at", "prompt_ref") if key in turn}
            if isinstance(turn, dict) else turn
            for turn in turns] if isinstance(turns, list) else turns
    return {**node, "payload_json": json.dumps(view, sort_keys=True, separators=(",", ":"))}


def _admission_evidence_in_window(
    nodes: Iterable[dict], predicate,
) -> list[dict]:
    selected = []
    for node in nodes:
        if node.get("node_type") != "Evidence" or not predicate(
                node.get("created_at")):
            continue
        try:
            payload = json.loads(node.get("payload_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if payload.get("kind") in {
            "admission.assessment", "admission.slot_claim",
        }:
            selected.append(node)
    return selected


def _transition_durations(events: list[dict]) -> dict[str, list[float]]:
    buckets: dict[str, list[float]] = defaultdict(list)
    for row in _stage_duration_records(events, {}):
        buckets[row["stage"]].append(row["duration_seconds"])
    return buckets


def _stage_duration_records(
    events: list[dict],
    mission_by_key: Mapping[tuple[int, str], Mapping],
) -> list[dict]:
    """Return exact observed stage samples with mission-class attribution."""
    by_mission: dict[tuple[int, str], list[dict]] = defaultdict(list)
    for event in events:
        if event["mission_id"] and event["event_kind"] == "workflow.transition":
            by_mission[(event["epoch"], event["mission_id"])].append(event)
    stage_start = {
        "APPROVED": "queue_admission",
        "RUNNING": "engine_compute",
        "VERIFYING": "verification",
        "REVIEWING": "review",
        "DRAFT_READY": "delivery",
    }
    records = []
    for key, mission_events in by_mission.items():
        mission_events.sort(key=lambda item: (item["created_at"], item["event_id"]))
        episodes: list[dict] = []
        for event in mission_events:
            if episodes and episodes[-1]["state"] == event["state"]:
                continue
            episodes.append(event)
        for index, event in enumerate(episodes[:-1]):
            name = stage_start.get(event["state"])
            if name:
                duration = _duration_seconds(
                    event["created_at"], episodes[index + 1]["created_at"])
                if duration is not None:
                    mission = mission_by_key.get(key, {})
                    records.append({
                        "epoch": key[0],
                        "mission_id": key[1],
                        "mission_class": mission.get("mission_class") or "unknown",
                        "stage": name,
                        "duration_seconds": duration,
                    })
    return records


def _lead_times_for(selected_merges: list[dict],
                    mission_by_key: Mapping[tuple[int, str], dict],
                    node_times: Mapping[str, str]) -> list[float]:
    values: list[float] = []
    for merge in selected_merges:
        key = (merge["epoch"], merge["mission_id"])
        mission = mission_by_key.get(key)
        if not mission:
            continue
        duration = _duration_seconds(
            node_times.get(mission["origin_idea_id"]), merge["created_at"])
        if duration is not None:
            values.append(duration)
    return values


def _approval_boundaries(selected_by_key: Mapping[tuple[int, str], dict],
                         decisions: list[dict]) -> dict[tuple[int, str], datetime]:
    boundaries: dict[tuple[int, str], datetime] = {}
    for decision in decisions:
        key = (decision["epoch"], decision["mission_id"])
        if (key not in selected_by_key
                or decision["decision_kind"] != "approval"
                or decision["choice"] != "approve"):
            continue
        timestamp = parse_timestamp(decision["answered_at"])
        if timestamp is not None:
            boundaries[key] = min(timestamp, boundaries.get(key, timestamp))
    return boundaries


def _inside(value: object, start: datetime, end: object) -> bool:
    timestamp = parse_timestamp(value)
    end_timestamp = parse_timestamp(end)
    return (timestamp is not None and end_timestamp is not None
            and start <= timestamp <= end_timestamp)


def _answer_approver(decision: Mapping) -> str:
    try:
        payload = json.loads(decision.get("answer_payload_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        return ""
    return str(payload.get("approver") or "")


def _decision_interventions(
        selected_by_key: Mapping[tuple[int, str], dict],
        approval_at: Mapping[tuple[int, str], datetime],
        decisions: list[dict]) -> tuple[Counter, Counter, Counter]:
    counts: Counter = Counter()
    by_kind: Counter = Counter()
    excluded_system_answers: Counter = Counter()
    for decision in decisions:
        key = (decision["epoch"], decision["mission_id"])
        if key not in approval_at or not decision["answer_id"]:
            continue
        if (decision["choice"] == "approve"
                and decision["decision_kind"] == "approval"):
            continue
        if _inside(decision["answered_at"], approval_at[key],
                   selected_by_key[key]["created_at"]):
            approver = _answer_approver(decision)
            kind = str(decision.get("decision_kind") or "unknown")
            if approver in {"agentos", "agentos-policy"}:
                excluded_system_answers[kind] += 1
                continue
            counts[key] += 1
            by_kind[kind] += 1
    return counts, by_kind, excluded_system_answers


def _event_interventions(
        selected_by_key: Mapping[tuple[int, str], dict],
        approval_at: Mapping[tuple[int, str], datetime],
        events: list[dict]) -> tuple[Counter, Counter]:
    counts: Counter = Counter()
    by_trigger: Counter = Counter()
    for event in events:
        key = (event["epoch"], event["mission_id"])
        if key not in approval_at or event["trigger"] not in _RETRY_TRIGGERS:
            continue
        if _inside(event["created_at"], approval_at[key],
                   selected_by_key[key]["created_at"]):
            counts[key] += 1
            by_trigger[str(event["trigger"])] += 1
    return counts, by_trigger


def _autonomy_summary(selected_merges: list[dict], decisions: list[dict],
                      events: list[dict]) -> dict:
    selected_by_key = {
        (receipt["epoch"], receipt["mission_id"]): receipt
        for receipt in selected_merges
    }
    approval_at = _approval_boundaries(selected_by_key, decisions)
    interventions, decision_kinds, excluded_system_answers = _decision_interventions(
        selected_by_key, approval_at, decisions)
    event_interventions, event_triggers = _event_interventions(
        selected_by_key, approval_at, events)
    interventions.update(event_interventions)
    untouched = sum(interventions[key] == 0 for key in approval_at)
    return {
        "merged_missions": len(selected_by_key),
        "eligible_missions": len(approval_at),
        "unknown_approval_boundary": len(selected_by_key) - len(approval_at),
        "untouched_after_approval": untouched,
        "index": _rate(untouched, len(approval_at)),
        "post_approval_interventions": sum(interventions.values()),
        "intervention_breakdown": {
            "owner_answers": sum(decision_kinds.values()),
            "recovery_commands": sum(event_triggers.values()),
            "owner_answers_by_kind": dict(sorted(decision_kinds.items())),
            "recovery_commands_by_trigger": dict(sorted(event_triggers.items())),
            "excluded_system_answers": sum(excluded_system_answers.values()),
            "excluded_system_answers_by_kind": dict(
                sorted(excluded_system_answers.items())),
            "recovery_command_actor_limit": (
                "workflow transitions record actor=agentos at the service "
                "boundary, so command origin is not attributable"
            ),
        },
    }


def _open_wait_seconds(decision: Mapping, reference_end: datetime) -> float | None:
    created_at = parse_timestamp(decision.get("created_at"))
    if created_at is None or created_at > reference_end:
        return None
    return (reference_end - created_at).total_seconds()


def _decision_outcomes(
        selected: list[dict],
        mission_by_key: Mapping[tuple[int, str], dict],
        merge_by_mission: Mapping[tuple[int, str], dict]) -> dict:
    mission_keys = {
        (decision["epoch"], decision["mission_id"])
        for decision in selected if decision["mission_id"]
    }
    linked = {key for key in mission_keys if key in mission_by_key}
    terminal = {
        key for key in linked
        if (key in merge_by_mission
            or mission_by_key[key]["final_state"] in _TERMINAL_STATES)
    }
    merged = terminal & set(merge_by_mission)
    unlinked_decisions = sum(
        not decision["mission_id"]
        or (decision["epoch"], decision["mission_id"]) not in mission_by_key
        for decision in selected)
    return {
        "missions": len(linked),
        "unreadable_mission_ids": len(mission_keys - linked),
        "unlinked_decisions": unlinked_decisions,
        "terminal_outcome_missions": len(terminal),
        "active_outcome_missions": len(linked - terminal),
        "merged_outcome_missions": len(merged),
        "merged_outcome_rate": _rate(len(merged), len(terminal)),
    }


def _answered_delays(selected: list[dict]) -> list[float]:
    return [
        float(decision["answer_delay_seconds"]) for decision in selected
        if decision["answer_delay_seconds"] is not None
    ]


def _open_waits(selected: list[dict],
                reference_end: datetime) -> tuple[list[dict], list[float]]:
    open_decisions = [decision for decision in selected
                      if not decision["answer_id"]]
    waits = [
        wait for decision in open_decisions
        if (wait := _open_wait_seconds(decision, reference_end)) is not None
    ]
    return open_decisions, waits


def _attention_kind_summary(
        rows: list[dict], *, reference_end: datetime,
        total_wait: float,
        mission_by_key: Mapping[tuple[int, str], dict],
        merge_by_mission: Mapping[tuple[int, str], dict]) -> dict:
    delays = _answered_delays(rows)
    open_decisions, open_waits = _open_waits(rows, reference_end)
    kind_wait = sum(delays) + sum(open_waits)
    return {
        "raised": len(rows),
        "answered": len(delays),
        "open": len(open_decisions),
        "median_answer_seconds": _median(delays),
        "answered_wait_hours": round(sum(delays) / 3600, 3),
        "open_wait_hours": round(sum(open_waits) / 3600, 3),
        "observed_response_wait_hours": round(kind_wait / 3600, 3),
        "share_of_observed_wait": (
            round(kind_wait / total_wait, 4) if total_wait else None),
        "over_one_hour_answers": sum(delay > 3600 for delay in delays),
        **_decision_outcomes(rows, mission_by_key, merge_by_mission),
    }


def _attention_wait_pareto(by_kind: Mapping[str, Mapping]) -> list[dict]:
    return [
        {
            "kind": kind,
            "observed_response_wait_hours": row[
                "observed_response_wait_hours"],
            "share_of_observed_wait": row["share_of_observed_wait"],
        }
        for kind, row in sorted(
            by_kind.items(),
            key=lambda item: (-item[1]["observed_response_wait_hours"],
                              item[0]))
    ]


def _unknown_wait_decisions(selected: list[dict],
                            open_decisions: list[dict],
                            open_waits: list[float]) -> int:
    answered_unknown = sum(
        bool(decision["answer_id"])
        and decision["answer_delay_seconds"] is None
        for decision in selected)
    return answered_unknown + len(open_decisions) - len(open_waits)


def _attention_summary(
        selected: list[dict], *, reference_end: datetime,
        mission_by_key: Mapping[tuple[int, str], dict],
        merge_by_mission: Mapping[tuple[int, str], dict]) -> dict:
    routine = [
        decision for decision in selected
        if str(decision["decision_kind"] or "unknown")
        in ROUTINE_DECISION_KINDS
    ]
    selected = [
        decision for decision in selected
        if str(decision["decision_kind"] or "unknown")
        not in ROUTINE_DECISION_KINDS
    ]
    routine_delays = _answered_delays(routine)
    answered_delays = _answered_delays(selected)
    open_decisions, open_waits = _open_waits(selected, reference_end)
    answered_wait = sum(answered_delays)
    open_wait = sum(open_waits)
    observed_wait = answered_wait + open_wait
    by_kind: dict[str, dict] = {}
    for kind in sorted({str(decision["decision_kind"] or "unknown")
                        for decision in selected}):
        rows = [decision for decision in selected
                if str(decision["decision_kind"] or "unknown") == kind]
        by_kind[kind] = _attention_kind_summary(
            rows, reference_end=reference_end, total_wait=observed_wait,
            mission_by_key=mission_by_key,
            merge_by_mission=merge_by_mission)
    return {
        "decisions_raised": len(selected),
        "decisions_answered": len(answered_delays),
        "decisions_open": len(open_decisions),
        "median_answer_seconds": _median(answered_delays),
        "p90_answer_seconds": _percentile(answered_delays, 0.9),
        "answered_wait_seconds": round(answered_wait, 3),
        "observed_response_wait_seconds": round(observed_wait, 3),
        "answered_wait_hours": round(answered_wait / 3600, 3),
        "open_wait_hours": round(open_wait / 3600, 3),
        "over_one_hour_answers": sum(
            delay > 3600 for delay in answered_delays),
        "unknown_wait_decisions": _unknown_wait_decisions(
            selected, open_decisions, open_waits),
        "wait_definition": (
            "Decision creation to Answer; open Decisions age through the "
            "report boundary. This measures response latency; it does not "
            "prove pipeline blockage or owner labor."),
        "pipeline_stall_hours": None,
        "pipeline_stall_reason": (
            "not_recorded: Decision linkage does not prove that a pipeline "
            "was blocked for the full response interval"),
        "owner_labor_hours": None,
        "owner_labor_reason": (
            "not_recorded: the graph records response latency, not time spent "
            "by the owner"),
        "outcome_definition": (
            "Current terminal Mission outcomes for each Decision cohort; "
            "association only, not causal effect."),
        "routine_excluded": {
            "decision_kinds": sorted(ROUTINE_DECISION_KINDS),
            "decisions_raised": len(routine),
            "decisions_answered": len(routine_delays),
            "answered_wait_seconds": round(sum(routine_delays), 3),
            "over_one_hour_answers": sum(
                delay > 3600 for delay in routine_delays),
            "reason": (
                "routine queue housekeeping is not operational attention "
                "and does not block a Mission pipeline"
            ),
        },
        "wait_pareto": _attention_wait_pareto(by_kind),
        "by_kind": by_kind,
    }


def _merge_engine(
        key: tuple[int, str],
        merge_by_mission: Mapping[tuple[int, str], dict],
        run_by_key: Mapping[tuple[int, str], dict]) -> str:
    run_id = merge_by_mission[key]["run_id"]
    if not run_id:
        return "unknown"
    run = run_by_key.get((key[0], run_id))
    if not run or run["mission_id"] != key[1]:
        return "unknown"
    return str(run["engine"] or "unknown")


def _survival_engine_row(
        engine: str, mission_keys: set[tuple[int, str]],
        surviving_keys: set[tuple[int, str]], runs: list[dict]) -> dict:
    surviving = mission_keys & surviving_keys
    cohort_runs = [
        run for run in runs
        if (run["epoch"], run["mission_id"]) in mission_keys
    ]
    costs = [run["cost_usd"] for run in cohort_runs
             if run["cost_usd"] is not None]
    unknown_cost = len(cohort_runs) - len(costs)
    return {
        "engine": engine,
        "mature_merged_missions": len(mission_keys),
        "surviving_missions": len(surviving),
        "superseded_missions": len(mission_keys - surviving),
        "survival_rate": _rate(len(surviving), len(mission_keys)),
        "survival_rate_wilson_95": _wilson(
            len(surviving), len(mission_keys)),
        "observed_cost_usd": round(sum(costs), 6),
        "unknown_cost_runs": unknown_cost,
        "cost_basis": "reported" if not unknown_cost else "partly_unpriced",
        "cost_per_surviving_mission_usd": (
            round(sum(costs) / len(surviving), 6)
            if surviving and not unknown_cost else None),
    }


def _survival_by_engine(
        mature_keys: set[tuple[int, str]],
        surviving_keys: set[tuple[int, str]],
        merge_by_mission: Mapping[tuple[int, str], dict],
        run_by_key: Mapping[tuple[int, str], dict],
        runs: list[dict]) -> list[dict]:
    cohorts: dict[str, set[tuple[int, str]]] = defaultdict(set)
    for key in mature_keys:
        cohorts[_merge_engine(key, merge_by_mission, run_by_key)].add(key)
    return [
        _survival_engine_row(engine, mission_keys, surviving_keys, runs)
        for engine, mission_keys in sorted(cohorts.items())
    ]


def _superseded_within_30_days(
        key: tuple[int, str],
        merge_by_mission: Mapping[tuple[int, str], dict],
        superseded_missions: Mapping[tuple[int, str], datetime]) -> bool:
    merged_at = parse_timestamp(merge_by_mission[key]["created_at"])
    superseded_at = superseded_missions.get(key)
    return bool(
        merged_at is not None and superseded_at is not None
        and timedelta(0) <= superseded_at - merged_at <= timedelta(days=30))


def _same_head_false_block(
        review: Mapping,
        reviews_by_mission: Mapping[tuple[int, str], list[dict]],
        merge_by_mission: Mapping[tuple[int, str], dict]) -> bool:
    key = (review["epoch"], review["mission_id"])
    if key not in merge_by_mission:
        return False
    return any(
        other["approve"]
        and other["head_commit"] == review["head_commit"]
        and other["created_at"] > review["created_at"]
        for other in reviews_by_mission[key])


def _mature_terminal_block(
        review: Mapping, *, cutoff: datetime,
        mission_by_key: Mapping[tuple[int, str], dict]) -> bool:
    key = (review["epoch"], review["mission_id"])
    created_at = parse_timestamp(review["created_at"])
    mission = mission_by_key.get(key)
    return bool(
        not review["approve"] and created_at is not None
        and created_at <= cutoff and mission is not None
        and mission["final_state"] in _TERMINAL_STATES)


def _reviewer_calibration_row(
        reviewer: str, selected: list[dict], *, cutoff: datetime,
        mature_keys: set[tuple[int, str]],
        mission_by_key: Mapping[tuple[int, str], dict],
        merge_by_mission: Mapping[tuple[int, str], dict],
        reviews_by_mission: Mapping[tuple[int, str], list[dict]],
        superseded_missions: Mapping[tuple[int, str], datetime]) -> dict:
    mature_approved = [
        review for review in selected if review["approve"]
        and (review["epoch"], review["mission_id"]) in mature_keys
    ]
    mature_blocked = [
        review for review in selected
        if _mature_terminal_block(
            review, cutoff=cutoff, mission_by_key=mission_by_key)
    ]
    misses = sum(
        _superseded_within_30_days(
            (review["epoch"], review["mission_id"]),
            merge_by_mission, superseded_missions)
        for review in mature_approved)
    durable = len(mature_approved) - misses
    false_blocks = sum(
        _same_head_false_block(
            review, reviews_by_mission, merge_by_mission)
        for review in mature_blocked)
    return {
        "reviewer": reviewer,
        "mature_approved_reviews": len(mature_approved),
        "durable_approved_proxy": durable,
        "approved_then_superseded_30d_proxy": misses,
        "approved_durability_proxy_rate": _rate(
            durable, len(mature_approved)),
        "approved_durability_wilson_95": _wilson(
            durable, len(mature_approved)),
        "mature_terminal_blocked_reviews": len(mature_blocked),
        "same_head_false_block_proxy": false_blocks,
        "same_head_false_block_proxy_rate": _rate(
            false_blocks, len(mature_blocked)),
        "same_head_false_block_wilson_95": _wilson(
            false_blocks, len(mature_blocked)),
    }


def _reviewer_calibration(
        reviews: list[dict], *, cutoff: datetime,
        mature_keys: set[tuple[int, str]],
        mission_by_key: Mapping[tuple[int, str], dict],
        merge_by_mission: Mapping[tuple[int, str], dict],
        reviews_by_mission: Mapping[tuple[int, str], list[dict]],
        superseded_missions: Mapping[tuple[int, str], datetime]) -> list[dict]:
    reviewers = sorted({str(review["reviewer_engine"] or "unknown")
                        for review in reviews})
    return [
        _reviewer_calibration_row(
            reviewer,
            [review for review in reviews
             if str(review["reviewer_engine"] or "unknown") == reviewer],
            cutoff=cutoff, mature_keys=mature_keys,
            mission_by_key=mission_by_key,
            merge_by_mission=merge_by_mission,
            reviews_by_mission=reviews_by_mission,
            superseded_missions=superseded_missions)
        for reviewer in reviewers
    ]


def _executor_prompt_reference(run: Mapping) -> dict:
    """Read the existing prompt reference carried by a mart Run."""
    try:
        payload = json.loads(str(run.get("payload_json") or ""))
    except (TypeError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    prompt_ref = payload.get("prompt_ref")
    if not isinstance(prompt_ref, dict):
        return {}
    return prompt_ref


def _executor_prompt_template(run: Mapping) -> tuple[str, int, str] | None:
    """Return the exact executor template triple recorded on one Run."""
    prompt_ref = _executor_prompt_reference(run)
    template = prompt_ref.get("template")
    if not isinstance(template, dict):
        return None
    template_id = template.get("id")
    version = template.get("version")
    digest = template.get("digest")
    if (not isinstance(template_id, str) or not template_id.strip()
            or not isinstance(version, int) or isinstance(version, bool)
            or version <= 0
            or not isinstance(digest, str) or not digest.strip()):
        return None
    return template_id, version, digest


def _executor_context_policy(run: Mapping) -> tuple[str, int]:
    from agentos.context_assembly import projection
    manifest = projection(_executor_prompt_reference(run))
    if manifest["status"] != "observed":
        return "unknown", 0
    return manifest["mode"], manifest["budget_bytes"]


def _prompt_cohort_summary(
    runs: list[dict], missions: list[dict], *,
    start: datetime, end: datetime,
) -> dict:
    """Measure executor prompt cohorts without claiming causal attribution.

    A Mission belongs to the template on its first non-prepared Run. Later
    Runs are a conservative corrective-work proxy. Only final Missions enter
    outcome rates, so an in-flight or recoverable Mission never becomes a
    failure.
    """
    mission_by_key = {
        (mission["epoch"], mission["mission_id"]): mission
        for mission in missions
    }
    runs_by_mission: dict[tuple[int, str], list[dict]] = defaultdict(list)
    for run in runs:
        if run.get("mission_id"):
            runs_by_mission[(run["epoch"], run["mission_id"])].append(run)

    eligible: list[tuple[tuple[int, str], list[dict]]] = []
    for key, mission_runs in runs_by_mission.items():
        mission_runs.sort(key=lambda row: (row["created_at"], row["run_id"]))
        first_at = parse_timestamp(mission_runs[0]["created_at"])
        if first_at is not None and start <= first_at <= end:
            eligible.append((key, mission_runs))

    cohorts: dict[tuple[str, int, str, str, int], list[tuple[dict, list[dict]]]] = \
        defaultdict(list)
    unattributed = 0
    for key, mission_runs in eligible:
        template = _executor_prompt_template(mission_runs[0])
        if template is None or template[0] != "executor.mission":
            unattributed += 1
            continue
        mission = mission_by_key.get(key)
        if mission is None:
            unattributed += 1
            continue
        cohorts[(*template, *_executor_context_policy(mission_runs[0]))].append((mission, mission_runs))

    rows = []
    for (template_id, version, digest, context_mode, byte_budget), members in sorted(
            cohorts.items(), key=lambda item: item[0]):
        terminal = [
            (mission, mission_runs) for mission, mission_runs in members
            if mission.get("final_state") in _FINAL_STATES
        ]
        successes = sum(
            mission.get("final_state") in _SUCCESS_STATES
            for mission, _ in terminal
        )
        corrected = sum(len(mission_runs) > 1 for _, mission_runs in terminal)
        corrective_runs = sum(
            max(0, len(mission_runs) - 1) for _, mission_runs in terminal)
        engines = Counter(
            str(mission_runs[0].get("engine") or "unknown")
            for _, mission_runs in members
        )
        first_seen = min(
            mission_runs[0]["created_at"] for _, mission_runs in members)
        last_seen = max(
            mission_runs[0]["created_at"] for _, mission_runs in members)
        rows.append({
            "template_id": template_id,
            "version": version,
            "template_digest": digest,
            "context_mode": context_mode, "context_budget_bytes": byte_budget or None,
            "context_accounting": context_accounting(
                [run for _, mission_runs in members for run in mission_runs], []),
            "first_seen": first_seen,
            "last_seen": last_seen,
            "attributed_missions": len(members),
            "terminal_missions": len(terminal),
            "unsettled_missions": len(members) - len(terminal),
            "stuck_missions": sum(
                mission.get("final_state") in _STUCK_STATES
                for mission, _ in members),
            "current_states": dict(sorted(Counter(
                str(mission.get("final_state") or "UNKNOWN")
                for mission, _ in members).items())),
            "successful_terminal_missions": successes,
            "terminal_success_rate": _rate(successes, len(terminal)),
            "terminal_success_wilson_95": _wilson(successes, len(terminal)),
            "terminal_missions_with_later_runs": corrected,
            "corrective_run_proxy_rate": _rate(corrected, len(terminal)),
            "corrective_run_proxy_wilson_95": _wilson(
                corrected, len(terminal)),
            "later_runs": corrective_runs,
            "later_runs_per_terminal_mission": (
                round(corrective_runs / len(terminal), 4)
                if terminal else None),
            "execution_engines": dict(sorted(engines.items())),
        })

    attributed = sum(len(members) for members in cohorts.values())
    return {
        "causal_status": "observational_not_randomized",
        "attribution": (
            "A Mission is assigned to the exact template triple on its first "
            "non-prepared Run. Historical Missions without that stamp remain "
            "unattributed."),
        "corrective_run_proxy": (
            "Any later non-prepared Run for a final Mission. This measures "
            "additional execution attempts, not model turns or defect cause."),
        "coverage": {
            "eligible_missions": len(eligible),
            "attributed_missions": attributed,
            "unattributed_missions": unattributed,
            "attribution_rate": _rate(attributed, len(eligible)),
        },
        "rows": rows,
    }


def factory_report(mart_path: Path, *, days: int = 7,
                   now: datetime | None = None) -> dict:
    """Compute the first ranked graph analyses from one immutable mart."""
    if days <= 0:
        raise GraphMartError("days must be positive")
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    start = now - timedelta(days=days)
    previous_start = start - timedelta(days=days)
    connection = sqlite3.connect(
        Path(mart_path).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        metadata = dict(connection.execute("SELECT key,value FROM mart_metadata"))
        if metadata.get("schema") != MART_SCHEMA:
            raise GraphMartError("unsupported or missing mart schema")
        missions = [_json_row(row) for row in connection.execute(
            "SELECT * FROM missions")]
        runs = [_json_row(row) for row in connection.execute(
            "SELECT * FROM runs WHERE logical_run_selected=1")]
        reviews = [_json_row(row) for row in connection.execute(
            "SELECT * FROM reviews")]
        decisions = [_json_row(row) for row in connection.execute(
            "SELECT * FROM decisions")]
        events = [_json_row(row) for row in connection.execute(
            "SELECT * FROM events")]
        receipts = [_json_row(row) for row in connection.execute(
            "SELECT * FROM receipts")]
        # Only these edges, Conversation and admission Evidence payloads are
        # read below; the lineage ranking reads each node and edge once.
        edges = [_json_row(row) for row in connection.execute(
            "SELECT * FROM edges WHERE edge_type='supersedes' ORDER BY rowid")]
        proposes_edges = [_json_row(row) for row in connection.execute(
            "SELECT * FROM edges WHERE edge_type='proposes' ORDER BY rowid")]
        conversation_nodes = [_planning_view(_json_row(row)) for row in connection.execute(
            "SELECT epoch,node_id,node_type,created_at,payload_json FROM nodes "
            "WHERE node_type='Conversation' ORDER BY rowid")]
        admission_evidence = [node for node in map(_json_row, connection.execute(
            "SELECT epoch,node_id,node_type,created_at,payload_json FROM nodes "
            "WHERE node_type='Evidence' ORDER BY rowid")) if _admission_kind(node)]
        artifact_lineage = rank_idea_lineage(
            map(_json_row, connection.execute(
                "SELECT epoch,node_id,node_type,created_at FROM nodes ORDER BY rowid")),
            map(_json_row, connection.execute(
                "SELECT epoch,src,dst,edge_type,edge_kind FROM edges ORDER BY rowid")))
        memories = [_json_row(row) for row in connection.execute(
            "SELECT * FROM memories")]
        epochs = [_json_row(row) for row in connection.execute(
            "SELECT * FROM epochs ORDER BY epoch")]
        node_times = {
            str(node_id): str(created_at)
            for node_id, created_at in connection.execute(
                "SELECT node_id,min(created_at) FROM nodes GROUP BY node_id")
        }
        node_count = connection.execute("SELECT count(*) FROM nodes").fetchone()[0]
        edge_count = connection.execute("SELECT count(*) FROM edges").fetchone()[0]
    finally:
        connection.close()

    def in_window(value: object) -> bool:
        timestamp = parse_timestamp(value)
        return timestamp is not None and start <= timestamp <= now

    def in_previous_window(value: object) -> bool:
        timestamp = parse_timestamp(value)
        return timestamp is not None and previous_start <= timestamp < start

    mission_by_key = {(m["epoch"], m["mission_id"]): m for m in missions}
    run_by_key = {(r["epoch"], r["run_id"]): r for r in runs}
    window_missions = [mission for mission in missions
                       if in_window(mission["created_at"])]
    runs_by_mission: dict[tuple[int, str], list[dict]] = defaultdict(list)
    for run in runs:
        if run["mission_id"]:
            runs_by_mission[(run["epoch"], run["mission_id"])].append(run)
    reviews_by_mission: dict[tuple[int, str], list[dict]] = defaultdict(list)
    for review in reviews:
        if review["mission_id"]:
            reviews_by_mission[(review["epoch"], review["mission_id"])].append(review)
    states_by_mission: dict[tuple[int, str], set[str]] = defaultdict(set)
    for event in events:
        if event["mission_id"] and event["state"]:
            states_by_mission[(event["epoch"], event["mission_id"])].add(
                event["state"])
    delivered_missions = {
        (receipt["epoch"], receipt["mission_id"])
        for receipt in receipts if receipt["effect"] in ("pull_request", "merge")
        and receipt["mission_id"]
    }
    merge_receipts = [receipt for receipt in receipts
                      if receipt["effect"] == "merge"]
    merge_by_mission: dict[tuple[int, str], dict] = {}
    for receipt in merge_receipts:
        mission_id = receipt["mission_id"]
        if not mission_id and receipt["run_id"]:
            run = run_by_key.get((receipt["epoch"], receipt["run_id"]))
            mission_id = run["mission_id"] if run else None
        if mission_id:
            merge_by_mission[(receipt["epoch"], mission_id)] = receipt
    window_merges = [receipt for receipt in merge_by_mission.values()
                     if in_window(receipt["created_at"])]
    previous_merges = [receipt for receipt in merge_by_mission.values()
                       if in_previous_window(receipt["created_at"])]
    deployments = [receipt for receipt in receipts
                   if receipt["effect"] == "deploy"
                   and in_window(receipt["created_at"])]
    previous_deployments = [receipt for receipt in receipts
                            if receipt["effect"] == "deploy"
                            and in_previous_window(receipt["created_at"])]

    stage_names = (
        ("planned", lambda key: True),
        ("approved", lambda key: "APPROVED" in states_by_mission[key]
         or bool(runs_by_mission[key])),
        ("run", lambda key: bool(runs_by_mission[key])),
        ("verified", lambda key: bool(
            states_by_mission[key] & {"REVIEWING", "DRAFT_READY", "MERGED"})),
        ("reviewed", lambda key: bool(reviews_by_mission[key])),
        ("delivered", lambda key: key in delivered_missions),
        ("merged", lambda key: key in merge_by_mission),
    )
    funnel = []
    for name, predicate in stage_names:
        funnel.append({"stage": name, "missions": sum(
            predicate((mission["epoch"], mission["mission_id"]))
            for mission in window_missions)})
    outcomes = Counter((mission["final_state"] or "UNKNOWN")
                       for mission in window_missions)

    superseded_missions: dict[tuple[int, str], datetime] = {}
    for edge in edges:
        source = mission_by_key.get((edge["epoch"], edge["src"]))
        target = mission_by_key.get((edge["epoch"], edge["dst"]))
        if source and target:
            timestamp = parse_timestamp(source["created_at"])
            if timestamp:
                superseded_missions[(edge["epoch"], edge["dst"])] = timestamp
    superseded_window_merges = 0
    for key, merge in merge_by_mission.items():
        if not in_window(merge["created_at"]):
            continue
        superseded_at = superseded_missions.get(key)
        merged_at = parse_timestamp(merge["created_at"])
        if superseded_at and merged_at and timedelta(0) <= superseded_at - merged_at <= timedelta(days=30):
            superseded_window_merges += 1

    lead_times = _lead_times_for(window_merges, mission_by_key, node_times)
    previous_lead_times = _lead_times_for(
        previous_merges, mission_by_key, node_times)

    mttr: list[float] = []
    transition_events: dict[tuple[int, str], list[dict]] = defaultdict(list)
    for event in events:
        if event["event_kind"] == "workflow.transition" and event["mission_id"]:
            transition_events[(event["epoch"], event["mission_id"])].append(event)
    for key, mission_events in transition_events.items():
        mission_events.sort(key=lambda item: (item["created_at"], item["event_id"]))
        failure_at = next((event["created_at"] for event in mission_events
                           if event["state"] in {"FAILED", "RECOVERY_REQUIRED",
                                                  "RECOMPOSE_BLOCKED"}), None)
        merged_at = next((event["created_at"] for event in mission_events
                          if event["state"] == "MERGED"), None)
        duration = _duration_seconds(failure_at, merged_at)
        if duration is not None and in_window(merged_at):
            mttr.append(duration)

    duration_buckets = _transition_durations([
        event for event in events if in_window(event["created_at"])])
    previous_duration_buckets = _transition_durations([
        event for event in events if in_previous_window(event["created_at"])])
    stage_durations = {
        name: {"samples": len(values),
               "median_seconds": (round(statistics.median(values), 3)
                                  if values else None),
               "p90_seconds": _percentile(values, 0.9)}
        for name, values in sorted(duration_buckets.items())
    }

    window_decisions = [decision for decision in decisions
                        if in_window(decision["created_at"])]
    previous_decisions = [decision for decision in decisions
                          if in_previous_window(decision["created_at"])]
    attention = _attention_summary(
        window_decisions, reference_end=now,
        mission_by_key=mission_by_key, merge_by_mission=merge_by_mission)
    previous_attention = _attention_summary(
        previous_decisions, reference_end=start,
        mission_by_key=mission_by_key, merge_by_mission=merge_by_mission)

    autonomy = _autonomy_summary(window_merges, decisions, events)
    previous_autonomy = _autonomy_summary(previous_merges, decisions, events)
    previous_stage_durations = {
        name: _median(values)
        for name, values in previous_duration_buckets.items()
    }
    comparison = _comparison_block(
        days=days, start=start, previous_start=previous_start,
        current={
            "merged_missions": len(window_merges),
            "deployments": len(deployments),
            "median_idea_to_merge_seconds": _median(lead_times),
            "autonomy_index": autonomy["index"],
            "post_approval_interventions": autonomy[
                "post_approval_interventions"],
            "decisions_raised": attention["decisions_raised"],
            "median_answer_seconds": attention["median_answer_seconds"],
            "answered_wait_seconds": attention["answered_wait_seconds"],
            "over_one_hour_answers": attention["over_one_hour_answers"],
        },
        previous={
            "merged_missions": len(previous_merges),
            "deployments": len(previous_deployments),
            "median_idea_to_merge_seconds": _median(previous_lead_times),
            "autonomy_index": previous_autonomy["index"],
            "post_approval_interventions": previous_autonomy[
                "post_approval_interventions"],
            "decisions_raised": previous_attention["decisions_raised"],
            "median_answer_seconds": previous_attention[
                "median_answer_seconds"],
            "answered_wait_seconds": previous_attention[
                "answered_wait_seconds"],
            "over_one_hour_answers": previous_attention[
                "over_one_hour_answers"],
        },
        current_stages=stage_durations,
        previous_stages=previous_stage_durations,
    )

    engine_rows = []
    for engine in sorted({str(run["engine"] or "unknown") for run in runs
                          if in_window(run["created_at"])}):
        selected = [run for run in runs if in_window(run["created_at"])
                    and str(run["engine"] or "unknown") == engine]
        mission_keys = {(run["epoch"], run["mission_id"]) for run in selected
                        if run["mission_id"]}
        merged = sum(key in merge_by_mission for key in mission_keys)
        costs = [run["cost_usd"] for run in selected
                 if run["cost_usd"] is not None]
        unknown_cost = len(selected) - len(costs)
        cost_coverage = _coverage(len(costs), len(selected))
        cost_comparison = _covered_comparison(
            round(sum(costs) / merged, 6) if merged else None,
            cost_coverage,
            zero_status="no_merged_missions" if not merged else None,
        )
        engine_rows.append({
            "engine": engine, "runs": len(selected),
            "missions": len(mission_keys), "merged_missions": merged,
            "merge_rate": _rate(merged, len(mission_keys)),
            "merge_rate_wilson_95": _wilson(merged, len(mission_keys)),
            "cost_coverage": cost_coverage,
            "observed_cost_usd": round(sum(costs), 6),
            "unknown_cost_runs": unknown_cost,
            "cost_basis": "reported" if not unknown_cost else "partly_unpriced",
            "cost_comparison": cost_comparison,
            "cost_per_merged_usd": (
                cost_comparison["value"]
                if cost_comparison["status"] == "comparable" else None),
        })
    run_usage = _usage_analysis([
        run for run in runs if in_window(run["created_at"])
    ])

    mature_cutoff = now - timedelta(days=30)
    mature_keys = {
        key for key, receipt in merge_by_mission.items()
        if (parsed := parse_timestamp(receipt["created_at"])) is not None
        and parsed <= mature_cutoff
    }
    surviving_keys = {key for key in mature_keys
                      if key not in superseded_missions}
    mature_costs = [run["cost_usd"] for run in runs
                    if (run["epoch"], run["mission_id"]) in mature_keys
                    and run["cost_usd"] is not None]
    mature_unknown = sum(
        run["cost_usd"] is None for run in runs
        if (run["epoch"], run["mission_id"]) in mature_keys)
    survival_engine_rows = _survival_by_engine(
        mature_keys, surviving_keys, merge_by_mission, run_by_key, runs)
    reviewer_calibration = _reviewer_calibration(
        reviews, cutoff=mature_cutoff, mature_keys=mature_keys,
        mission_by_key=mission_by_key, merge_by_mission=merge_by_mission,
        reviews_by_mission=reviews_by_mission,
        superseded_missions=superseded_missions)
    prompt_cohorts = _prompt_cohort_summary(
        runs, missions, start=start, end=now)
    window_transition_events = [
        event for event in events
        if event["event_kind"] == "workflow.transition"
        and in_window(event["created_at"])
    ]
    window_admission_evidence = _admission_evidence_in_window(
        admission_evidence, in_window)
    operations = throughput_and_concurrency(
        window_transition_events, window_merges, window_admission_evidence,
        observed_until=now)
    notification_report = notification_efficacy(
        [receipt for receipt in receipts if in_window(receipt["created_at"])],
        decisions,
    )
    selected_usage = {
        (run["epoch"], run["usage_event_id"]): run
        for run in runs if run["usage_event_id"]
    }
    usage_rows = [
        {**event, "final_diff_lines": selected_usage[
            (event["epoch"], event["event_id"])
        ]["final_diff_lines"]}
        for event in events
        if (event["epoch"], event["event_id"]) in selected_usage
        and in_window(event["created_at"])
    ]
    reasoning_efficiency = reasoning_token_efficiency(
        usage_rows,
        runs,
        missions,
    )
    cache_share = cache_hit_share(usage_rows)
    window_reviews = [review for review in reviews
                      if in_window(review["created_at"])]
    window_answers = [
        {
            "decision_id": decision["decision_id"],
            "created_at": decision["answered_at"],
            "payload_json": decision["answer_payload_json"],
        }
        for decision in decisions
        if decision["answer_payload_json"] and in_window(decision["answered_at"])
    ]
    declared_exposure = declared_writable_exposure(
        window_missions, window_reviews)
    gate_interventions = observed_gate_interventions(
        window_answers,
        window_reviews,
        [receipt for receipt in receipts if in_window(receipt["created_at"])],
    )
    recovery_report = recovery_burden(
        _rows_in_window(events, in_window),
        missions, runs, reviews)
    review_rounds = binding_review_rounds(window_reviews)
    knowledge_efficacy = memory_selection_efficacy(
        conversation_nodes, proposes_edges, memories, window_missions)
    context_report = context_accounting(
        _rows_in_window(runs, in_window),
        conversation_nodes, edges, turn_in_window=in_window,
        reviews=_rows_in_window(reviews, in_window))
    shipped = ship_log(memories, missions, receipts)

    conversation_by_key = {
        (node["epoch"], node["node_id"]): node
        for node in conversation_nodes
    }
    risk_missions = []
    for mission in missions:
        prior_art_count = None
        conversation = conversation_by_key.get(
            (mission["epoch"], mission["conversation_id"]))
        if conversation is not None:
            try:
                conversation_payload = json.loads(conversation["payload_json"])
            except (TypeError, json.JSONDecodeError):
                conversation_payload = {}
            selection = conversation_payload.get("planning_context_selection")
            prior_art = (selection or {}).get("prior_art") \
                if isinstance(selection, dict) else None
            mission_ids = (prior_art or {}).get("mission_ids") \
                if isinstance(prior_art, dict) else None
            if isinstance(mission_ids, list):
                prior_art_count = len({
                    item for item in mission_ids
                    if isinstance(item, str) and item
                })
        risk_missions.append({
            **mission,
            "planning_prior_art_hit_count": prior_art_count,
        })
    failure_keys = frozenset(
        (episode["epoch"], episode["mission_id"])
        for episode in failure_episodes(events))
    approval_risk = approval_risk_cohorts(
        risk_missions, decisions, runs, reviews,
        failure_mission_keys=failure_keys)
    eta = stage_eta(_stage_duration_records(events, mission_by_key))
    retries = retry_economics(events)

    signal_rows = []
    window_seconds = float(days * 24 * 60 * 60)
    for event in events:
        if event["event_kind"] not in {"engine.canary", "engine.quota"}:
            continue
        window = (
            "current" if in_window(event["created_at"])
            else "previous" if in_previous_window(event["created_at"])
            else None
        )
        if window is None:
            continue
        enriched = {**event, "window": window,
                    "window_seconds": window_seconds}
        if event["event_kind"] == "engine.quota":
            try:
                quota_payload = json.loads(event["payload_json"])
            except (TypeError, json.JSONDecodeError):
                quota_payload = {}
            state = quota_payload.get("state")
            if state in {"available", "exhausted", "cooldown"}:
                enriched.update({
                    "attempted": True,
                    "quota_limited": state != "available",
                })
        signal_rows.append(enriched)
    signal_drift = engine_signal_drift(signal_rows)
    # Versioned signal semantics: the same rows, compared only when their
    # signal class, probe version, placement, eligibility rules, and
    # observation opportunity are compatible.
    signal_semantics = engine_signal_window_report(
        signal_rows, window_seconds=window_seconds)

    reviewer_rows = []
    for reviewer in sorted({str(review["reviewer_engine"] or "unknown")
                            for review in reviews if in_window(review["created_at"])}):
        selected = [review for review in reviews if in_window(review["created_at"])
                    and str(review["reviewer_engine"] or "unknown") == reviewer]
        approved = [review for review in selected if review["approve"]]
        blocked = [review for review in selected if not review["approve"]]
        approved_merged = sum(
            (review["epoch"], review["mission_id"]) in merge_by_mission
            for review in approved)
        false_block_proxy = 0
        for review in blocked:
            later = [other for other in reviews_by_mission[
                (review["epoch"], review["mission_id"])]
                if other["approve"] and other["head_commit"] == review["head_commit"]
                and other["created_at"] > review["created_at"]]
            false_block_proxy += bool(later and (
                review["epoch"], review["mission_id"]) in merge_by_mission)
        miss_proxy = sum(
            (review["epoch"], review["mission_id"]) in superseded_missions
            for review in approved)
        reviewer_rows.append({
            "reviewer": reviewer, "reviews": len(selected),
            "approved": len(approved), "blocked": len(blocked),
            "block_rate": _rate(len(blocked), len(selected)),
            "approved_then_merged": approved_merged,
            "same_head_false_block_proxy": false_block_proxy,
            "approved_then_superseded_proxy": miss_proxy,
            "proxy_warning": (
                "Calibration fields are conservative lineage proxies, not adjudication."),
        })

    memory_window = [memory for memory in memories if in_window(memory["created_at"])]
    return {
        "schema": REPORT_SCHEMA,
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "window": {"days": days,
                   "start": start.isoformat().replace("+00:00", "Z"),
                   "end": now.isoformat().replace("+00:00", "Z")},
        "comparison": comparison,
        "coverage": {"epochs": epochs, "nodes": node_count,
                     "edges": edge_count, "missions": len(missions),
                     "runs": len(runs)},
        "dora": {
            "deployments": len(deployments),
            "deployment_frequency_per_week": round(len(deployments) * 7 / days, 3),
            "merged_missions": len(window_merges),
            "idea_to_merge_samples": len(lead_times),
            "median_idea_to_merge_seconds": (
                round(statistics.median(lead_times), 3) if lead_times else None),
            "observed_30d_superseded_merges": superseded_window_merges,
            "observed_change_failure_rate": _rate(
                superseded_window_merges, len(window_merges)),
            "change_failure_rate_status": "provisional_until_cohort_is_30_days_old",
            "recovered_failures": len(mttr),
            "median_time_to_recovery_seconds": (
                round(statistics.median(mttr), 3) if mttr else None),
        },
        "funnel": {"stages": funnel, "terminal_states": dict(sorted(outcomes.items()))},
        "time": {"stage_durations": stage_durations},
        "attention": attention,
        "autonomy": {
            "definition": (
                "merged missions with no human Answer or recovery command "
                "after initial approval; system Answers are excluded"
            ),
            **autonomy,
        },
        "engines": engine_rows,
        "run_usage": run_usage,
        "context_accounting": context_report,
        "survival": {
            "engine_attribution": (
                "Engine of the Run named by the merge Receipt; cost includes "
                "all non-prepared Runs for each attributed Mission."),
            "mature_30d_merged_missions": len(mature_keys),
            "surviving_missions": len(surviving_keys),
            "survival_rate": _rate(len(surviving_keys), len(mature_keys)),
            "observed_cost_usd": round(sum(mature_costs), 6),
            "unknown_cost_runs": mature_unknown,
            "cost_per_surviving_mission_usd": (
                round(sum(mature_costs) / len(surviving_keys), 6)
                if surviving_keys and not mature_unknown else None),
            "cost_basis": "reported" if not mature_unknown else "partly_unpriced",
            "by_engine": survival_engine_rows,
        },
        "reviewers": reviewer_rows,
        "reviewer_calibration": {
            "maturity_days": 30,
            "cutoff": mature_cutoff.isoformat().replace("+00:00", "Z"),
            "definition": (
                "Approved durability is one minus a superseded-within-30-days "
                "lineage proxy. False blocks require a later approval of the "
                "same head and an eventual merge. Both are conservative "
                "proxies, not adjudicated correctness."),
            "rows": reviewer_calibration,
        },
        "prompt_cohorts": prompt_cohorts,
        "operations": operations,
        "notifications": notification_report,
        "reasoning_efficiency": reasoning_efficiency,
        "cache_hit_share": cache_share,
        "declared_exposure": declared_exposure,
        "gate_interventions": gate_interventions,
        "recovery_burden": recovery_report,
        "binding_review_rounds": review_rounds,
        "artifact_lineage": artifact_lineage,
        "knowledge": {
            "memories_created": len(memory_window),
            "by_kind": dict(sorted(Counter(
                memory["memory_kind"] or "unknown"
                for memory in memory_window).items())),
            "selection_efficacy": knowledge_efficacy,
        },
        "ship_log": shipped,
        "approval_risk": approval_risk,
        "stage_eta": eta,
        "retry_economics": retries,
        "engine_signal_drift": signal_drift,
        "engine_signal_semantics": signal_semantics,
    }


def _hours(seconds: object) -> str:
    if seconds is None:
        return "—"
    value = float(seconds)
    if value < 3600:
        return f"{value / 60:.1f}m"
    return f"{value / 3600:.1f}h"


def _percent(value: object) -> str:
    return "—" if value is None else f"{float(value) * 100:.1f}%"


def _count(value: object) -> str:
    return "—" if value is None else str(int(value))


def _change(comparison: Mapping, kind: str) -> str:
    difference = comparison.get("absolute_change")
    if difference is None:
        return "—"
    relative = comparison.get("relative_change")
    if kind == "rate":
        return f"{float(difference) * 100:+.1f} pp"
    if kind == "duration":
        sign = "+" if float(difference) > 0 else "−" if difference < 0 else ""
        displayed = sign + _hours(abs(float(difference)))
    else:
        displayed = f"{int(difference):+d}"
    if relative is not None:
        displayed += f" ({float(relative):+.1%})"
    return displayed


def _attention_line(attention: Mapping) -> str:
    base = (
        f"Observed Decision response wait: "
        f"{_hours(attention['observed_response_wait_seconds'])}; "
        f"{attention['over_one_hour_answers']} answers exceeded one hour"
    )
    pareto = attention["wait_pareto"]
    if not pareto:
        return base + "."
    leader = pareto[0]
    kind = str(leader["kind"]).replace("_", " ")
    return (base + f"; {kind} contributed "
            f"{_percent(leader['share_of_observed_wait'])}.")


def _survival_engine_markdown_rows(rows: list[Mapping]) -> list[str]:
    rendered = []
    for row in rows:
        interval = row["survival_rate_wilson_95"]
        interval_text = ("—" if interval is None else
                         f"{_percent(interval[0])}–{_percent(interval[1])}")
        per_survivor = (
            "—" if row["cost_per_surviving_mission_usd"] is None
            else f"${row['cost_per_surviving_mission_usd']:.2f}")
        rendered.append(
            f"| {row['engine']} | {row['mature_merged_missions']} | "
            f"{row['surviving_missions']} | {_percent(row['survival_rate'])} | "
            f"{interval_text} | ${row['observed_cost_usd']:.2f} "
            f"({row['cost_basis']}) | {per_survivor} |")
    return rendered


def _reviewer_calibration_markdown_rows(rows: list[Mapping]) -> list[str]:
    rendered = []
    for row in rows:
        durability_interval = row["approved_durability_wilson_95"]
        durability_interval_text = (
            "—" if durability_interval is None else
            f"{_percent(durability_interval[0])}–"
            f"{_percent(durability_interval[1])}")
        false_block_interval = row["same_head_false_block_wilson_95"]
        false_block_interval_text = (
            "—" if false_block_interval is None else
            f"{_percent(false_block_interval[0])}–"
            f"{_percent(false_block_interval[1])}")
        rendered.append(
            f"| {row['reviewer']} | {row['mature_approved_reviews']} | "
            f"{_percent(row['approved_durability_proxy_rate'])} | "
            f"{durability_interval_text} | "
            f"{row['approved_then_superseded_30d_proxy']} | "
            f"{row['mature_terminal_blocked_reviews']} | "
            f"{_percent(row['same_head_false_block_proxy_rate'])} | "
            f"{false_block_interval_text} |")
    return rendered


def _prompt_cohort_markdown_rows(rows: list[Mapping]) -> list[str]:
    rendered = []
    for row in rows:
        success_interval = row["terminal_success_wilson_95"]
        success_interval_text = (
            "—" if success_interval is None else
            f"{_percent(success_interval[0])}–{_percent(success_interval[1])}")
        corrective_interval = row["corrective_run_proxy_wilson_95"]
        corrective_interval_text = (
            "—" if corrective_interval is None else
            f"{_percent(corrective_interval[0])}–"
            f"{_percent(corrective_interval[1])}")
        later_runs = row["later_runs_per_terminal_mission"]
        engine_mix = ", ".join(
            f"{engine} {count}"
            for engine, count in row["execution_engines"].items())
        rendered.append(
            f"| {row['template_id']} | v{row['version']} ({row['context_mode']}) | "
            f"{row['attributed_missions']} | {row['terminal_missions']} | "
            f"{_percent(row['terminal_success_rate'])} | "
            f"{success_interval_text} | "
            f"{_percent(row['corrective_run_proxy_rate'])} | "
            f"{corrective_interval_text} | "
            f"{later_runs if later_runs is not None else '—'} | "
            f"{engine_mix or '—'} |")
    return rendered


def render_markdown(report: Mapping) -> str:
    """Render the compact weekly operator report."""
    dora = report["dora"]
    attention = report["attention"]
    autonomy = report["autonomy"]
    comparison = report["comparison"]
    lines = [
        "# State of the Factory",
        "",
        f"Window: {report['window']['start']} to {report['window']['end']}",
        "",
        "## Pulse",
        "",
        f"- {dora['merged_missions']} missions merged; "
        f"{dora['deployments']} deployments.",
        f"- Median Idea-to-merge: {_hours(dora['median_idea_to_merge_seconds'])}.",
        f"- Post-approval autonomy: {_percent(autonomy['index'])} "
        f"({autonomy['untouched_after_approval']}/"
        f"{autonomy['eligible_missions']} measurable merges; "
        f"{autonomy['unknown_approval_boundary']} unknown approval boundaries).",
        f"- Post-approval interventions: "
        f"{autonomy['intervention_breakdown']['owner_answers']} owner Answers + "
        f"{autonomy['intervention_breakdown']['recovery_commands']} recovery "
        f"commands; {autonomy['intervention_breakdown']['excluded_system_answers']} "
        "system Answers excluded.",
        f"- Operational decisions: {attention['decisions_raised']} raised, "
        f"{attention['decisions_open']} open; median answer "
        f"{_hours(attention['median_answer_seconds'])}.",
        f"- Routine queue housekeeping excluded from attention latency: "
        f"{attention['routine_excluded']['decisions_raised']} decisions, "
        f"{_hours(attention['routine_excluded']['answered_wait_seconds'])} "
        "of response delay.",
        f"- {_attention_line(attention)}",
        "",
        f"## Compared with the preceding {comparison['window']['days']} days",
        "",
        f"Previous window: {comparison['window']['start']} to "
        f"{comparison['window']['end']} (end exclusive)",
        "",
        "| Metric | Current | Previous | Change |",
        "|---|---:|---:|---:|",
    ]
    comparison_rows = (
        ("Missions merged", "merged_missions", _count, "count"),
        ("Deployments", "deployments", _count, "count"),
        ("Median Idea-to-merge", "median_idea_to_merge_seconds", _hours,
         "duration"),
        ("Post-approval autonomy", "autonomy_index", _percent, "rate"),
        ("Operational decisions raised", "decisions_raised", _count, "count"),
        ("Median owner answer", "median_answer_seconds", _hours, "duration"),
        ("Answered Decision response wait", "answered_wait_seconds", _hours,
         "duration"),
        ("Answers over one hour", "over_one_hour_answers", _count, "count"),
    )
    for label, key, formatter, change_kind in comparison_rows:
        metric = comparison["metrics"][key]
        lines.append(
            f"| {label} | {formatter(metric['current'])} | "
            f"{formatter(metric['previous'])} | "
            f"{_change(metric, change_kind)} |")
    lines += [
        "",
        "## Mission funnel",
        "",
        "| Stage | Missions |",
        "|---|---:|",
    ]
    lines.extend(f"| {row['stage']} | {row['missions']} |"
                 for row in report["funnel"]["stages"])
    lines += ["", "## Flow time", "",
              "| Stage | Samples | Median | P90 |",
              "|---|---:|---:|---:|"]
    for stage, row in report["time"]["stage_durations"].items():
        lines.append(
            f"| {stage.replace('_', ' ')} | {row['samples']} | "
            f"{_hours(row['median_seconds'])} | {_hours(row['p90_seconds'])} |")
    context = report["context_accounting"]
    coverage = context["coverage"]
    lines += ["", "## Supplied context", "", context["scope"] + ".", "",
              f"Measured prompts: {coverage['measured_prompts']}/"
              f"{coverage['eligible_prompts']}; unknown: {coverage['unknown_prompts']}.", "",
              f"Planning prompts excluded for unknown time: {coverage['planning_prompts_with_unknown_time']}.", "",
              "Byte counts describe supplied text, not billed tokens or hidden CLI context.", "",
              "| Phase | Category | Included bytes |", "|---|---|---:|"]
    for row in context["included_bytes"]:
        lines.append(f"| {row['phase']} | {row['category']} | {row['bytes']} |")
    usage = report["run_usage"]
    lines += ["", "## Run usage coverage", "",
              f"Comparisons require {_percent(usage['coverage_threshold'])} "
              "coverage. Coverage is shown before every usage ratio.", "",
              "| Field | Numerator | Denominator | Coverage |",
              "|---|---:|---:|---:|"]
    for field, coverage in usage["coverage"].items():
        lines.append(
            f"| {field} | {coverage['numerator']} | {coverage['denominator']} | "
            f"{_percent(coverage['coverage'])} |")
    per_diff = usage["comparisons"][
        "observed_cost_per_reviewed_diff_line_usd"]
    lines += ["", "Cost per reviewed diff line: " + (
        f"${per_diff['value']:.6f}" if per_diff["status"] == "comparable"
        else per_diff["status"].replace("_", " ")) + "."]
    lines += ["", "## Engine economics", "",
              "| Engine | Runs | Merged | Cost coverage | Merge rate | Observed cost | $/merge |",
              "|---|---:|---:|---:|---:|---:|---:|"]
    for row in report["engines"]:
        per_merge = ("—" if row["cost_per_merged_usd"] is None
                     else f"${row['cost_per_merged_usd']:.2f}")
        lines.append(
            f"| {row['engine']} | {row['runs']} | {row['merged_missions']} | "
            f"{row['cost_coverage']['numerator']}/"
            f"{row['cost_coverage']['denominator']} "
            f"({_percent(row['cost_coverage']['coverage'])}) | "
            f"{_percent(row['merge_rate'])} | ${row['observed_cost_usd']:.2f} "
            f"({row['cost_basis']}) | {per_merge} |")
    prompt_cohorts = report["prompt_cohorts"]
    prompt_coverage = prompt_cohorts["coverage"]
    lines += ["", "## Executor prompt cohorts", "",
              "Observed cohorts only; template versions were not randomly "
              "assigned, so differences do not prove causation.", "",
              f"Attribution: {prompt_coverage['attributed_missions']}/"
              f"{prompt_coverage['eligible_missions']} Missions "
              f"({_percent(prompt_coverage['attribution_rate'])}).", "",
              "| Template | Version | Missions | Terminal | Success | 95% interval | Later-Run proxy | 95% interval | Later Runs / terminal | Engine mix |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
    lines.extend(_prompt_cohort_markdown_rows(prompt_cohorts["rows"]))
    lines += ["", "## Operational attention by decision kind", "",
              "Routine queue-retirement housekeeping is excluded from these "
              "latency totals.", "",
              "| Kind | Raised | Open | Median answer | Response wait | Wait share | >1h | Merged outcomes |",
              "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for kind, row in report["attention"]["by_kind"].items():
        outcome = ("—" if row["merged_outcome_rate"] is None else
                   f"{row['merged_outcome_missions']}/"
                   f"{row['terminal_outcome_missions']} "
                   f"({_percent(row['merged_outcome_rate'])})")
        lines.append(
            f"| {kind} | {row['raised']} | {row['open']} | "
            f"{_hours(row['median_answer_seconds'])} | "
            f"{_hours(row['observed_response_wait_hours'] * 3600)} | "
            f"{_percent(row['share_of_observed_wait'])} | "
            f"{row['over_one_hour_answers']} | {outcome} |")
    survival = report["survival"]
    lines += ["", "## Thirty-day survival", "",
              f"- {_percent(survival['survival_rate'])} "
              f"({survival['surviving_missions']}/"
              f"{survival['mature_30d_merged_missions']}) mature merged missions "
              "have no superseding Mission lineage.",
              f"- Cost per surviving mission: "
              + ("—" if survival["cost_per_surviving_mission_usd"] is None
                 else f"${survival['cost_per_surviving_mission_usd']:.2f}"),
              "", "### Survival-adjusted engine cost", "",
              "| Engine | Mature merges | Surviving | Survival | 95% interval | Observed cost | $/survivor |",
              "|---|---:|---:|---:|---:|---:|---:|"]
    lines.extend(_survival_engine_markdown_rows(survival["by_engine"]))
    lines += ["", "## Recent reviewer activity", "",
              "| Reviewer | Reviews | Block rate | Same-head false blocks | Approved then superseded |",
              "|---|---:|---:|---:|---:|"]
    for row in report["reviewers"]:
        lines.append(
            f"| {row['reviewer']} | {row['reviews']} | "
            f"{_percent(row['block_rate'])} | "
            f"{row['same_head_false_block_proxy']} | "
            f"{row['approved_then_superseded_proxy']} |")
    lines += ["", "## Mature reviewer calibration proxies", "",
              "| Reviewer | Mature approvals | Durability proxy | 95% interval | Superseded ≤30d | Mature blocks | Same-head false-block rate | 95% interval |",
              "|---|---:|---:|---:|---:|---:|---:|---:|"]
    lines.extend(_reviewer_calibration_markdown_rows(
        report["reviewer_calibration"]["rows"]))
    operations = report["operations"]
    busiest = sorted(
        (row for row in operations["merge_weekday_hour"]
         if row["merge_count"]),
        key=lambda row: (-row["merge_count"], row["utc_weekday"],
                         row["utc_hour"]),
    )[:5]
    lines += ["", "## Throughput and observed concurrency", "",
              f"- {operations['merge_count']} distinct Missions have a merge "
              f"Receipt in this window.",
              f"- Observed active-pipeline peak: "
              f"{operations['concurrency']['observed_peak']}. Historical "
              "capacity was not recorded, so utilization remains unknown.",
              "", "| UTC weekday | Hour | Merges |",
              "|---|---:|---:|"]
    lines.extend(
        f"| {row['utc_weekday_name']} | {row['utc_hour']:02d}:00 | "
        f"{row['merge_count']} |" for row in busiest)
    capacity = operations["admission_capacity"]
    lines += ["", "### Admission capacity evidence", "",
              f"{capacity['slot_claim_count']} admitted slot claims and "
              f"{capacity['assessment_count']} admission assessments were "
              "recorded. Utilization is occupancy after each admitted claim; "
              "each capacity dimension keeps its own denominator.", "",
              "| Dimension | Samples | Median | P90 | At capacity |",
              "|---|---:|---:|---:|---:|"]
    for dimension, row in capacity["dimensions"].items():
        lines.append(
            f"| {dimension} | {row['sample_count']} | "
            f"{_percent(row['median_utilization_after_claim'])} | "
            f"{_percent(row['p90_utilization_after_claim'])} | "
            f"{row['at_capacity_after_claim_count']} "
            f"({_percent(row['at_capacity_after_claim_rate'])}) |")
    notifications = report["notifications"]
    lines += ["", "## Notification evidence", "",
              "Delivery and later answers are associated by Decision ID; this "
              "does not prove the notification caused the answer.", "",
              "| Stage | Receipts | Decisions |",
              "|---|---:|---:|"]
    for stage, row in notifications["lifecycle"].items():
        lines.append(
            f"| {stage.replace('_', ' ')} | {row['receipt_count']} | "
            f"{row['decision_count']} |")
    digest = notifications["routine_digest"]
    lines += ["", "Routine state digests are reported separately: "
              f"{digest['attempt_receipts']} attempts, "
              f"{digest['confirmed_receipts']} confirmed, "
              f"{digest['ambiguous_receipts']} ambiguous, and "
              f"{digest['failed_receipts']} failed."]
    reasoning = report["reasoning_efficiency"]
    lines += ["", "## Reasoning-token efficiency", "",
              f"Coverage: {reasoning['coverage']['reasoning_token_record_count']}/"
              f"{reasoning['coverage']['usage_record_count']} usage records; "
              f"final diff lines on "
              f"{reasoning['coverage']['final_diff_line_record_count']}/"
              f"{reasoning['coverage']['usage_record_count']}. Older records "
              "remain explicitly unattributed.", "",
              "| Engine | Model | Usage | Coverage | Tokens / successful Mission |",
              "|---|---|---:|---:|---:|"]
    for row in reasoning["cohorts"]:
        per_success = row["reasoning_tokens_per_successful_final_mission"]
        lines.append(
            f"| {row['engine']} | {row['model']} | "
            f"{row['usage_record_count']} | "
            f"{_percent(row['reasoning_token_coverage'])} | "
            f"{round(per_success, 1) if per_success is not None else '—'} |")
    exposure = report["declared_exposure"]
    lines += ["", "## Declared writable exposure", "",
              "This is declared scope, not observed changed-module risk.", "",
              "| Scope band | Missions | Reviewed | Review blocks |",
              "|---|---:|---:|---:|"]
    for row in exposure["by_declared_exposure"]:
        lines.append(
            f"| {row['declared_exposure']} | {row['mission_count']} | "
            f"{row['reviewed_mission_count']} | "
            f"{_percent(row['review_block']['rate'])} |")
    gates = report["gate_interventions"]["categories"]
    lines += ["", "## Observed gate interventions", "",
              "These are observed interventions, not adjudicated defects or ROI.",
              "", "| Gate | Observed | Blocking / non-green |",
              "|---|---:|---:|",
              f"| Approval preflight | — | "
              f"{gates['approval_preflight']['blocking_finding_count']} findings |",
              f"| Independent review | "
              f"{gates['independent_review']['observed_review_count']} | "
              f"{gates['independent_review']['blocked_review_count']} |",
              f"| Checkpoint review | "
              f"{gates['checkpoint_review']['observed_review_count']} | "
              f"{gates['checkpoint_review']['blocked_review_count']} |",
              f"| Prospective merge gate | "
              f"{gates['prospective_merge_gate']['observed_receipt_count']} | "
              f"{gates['prospective_merge_gate']['non_green_receipt_count']} |"]
    recovery = report["recovery_burden"]
    recovery_summary = recovery["summary"]
    lines += ["", "## Recovery burden", "",
              f"{recovery_summary['command_count']} explicit recovery commands "
              f"touched {recovery_summary['mission_count']} Missions; "
              f"{recovery_summary['repeat_command_mission_count']} Missions "
              "needed more than one command; "
              f"{recovery_summary['interrupted_resume_command_count']} commands "
              "only resumed an interrupted pipeline.",
              f"The top Mission accounts for "
              f"{_percent(recovery_summary['top_mission_command_share'])}; "
              f"the top three account for "
              f"{_percent(recovery_summary['top_three_mission_command_share'])}.",
              "Run cost is whole-Mission observed cost, not incremental "
              "recovery or review cost.", "",
              "| Mission | Outcome | Engine | Commands | Attempts | Prior failures | Shape | Blocked reviews | Distinct blocked heads | Recovery to terminal |",
              "|---|---|---|---:|---:|---|---|---:|---:|---:|"]
    for row in recovery["rows"][:10]:
        lines.append(
            f"| {row['mission_id']} | {row['final_state']} | "
            f"{row['engine']} | {row['command_count']} | "
            f"{row['effective_attempt_count']} | "
            + ", ".join(
                f"{trigger} {count}" for trigger, count in
                row['preceding_failure_triggers'].items()) + " | "
            f"{row['loop_shape'].replace('_', ' ')} | "
            f"{row['blocked_binding_review_count']} | "
            f"{row['distinct_blocked_head_count']} | "
            f"{_hours(row['first_recovery_to_terminal_seconds'])} |")
    review_rounds = report["binding_review_rounds"]
    round_summary = review_rounds["summary"]
    lines += ["", "## Binding review rounds", "",
              f"Round data covers {round_summary['recorded_review_count']} "
              f"reviews across {review_rounds['mission_count']} Missions; "
              f"{round_summary['unknown_round_review_count']} older reviews "
              "have no recorded round.",
              f"{round_summary['repair_round_mission_count']} Missions needed "
              "more than one binding review round; the observed maximum was "
              f"{round_summary['max_observed_round'] or '—'}.", "",
              "| Mission | Recorded reviews | Max round | Blocked rounds | Cumulative findings | Current blockers |",
              "|---|---:|---:|---:|---:|---:|"]
    for row in sorted(
            review_rounds["by_mission"],
            key=lambda item: (-item["max_round"], item["mission_id"]),
    )[:10]:
        lines.append(
            f"| {row['mission_id']} | {row['recorded_round_count']} | "
            f"{row['max_round']} | {row['blocked_round_count']} | "
            f"{row['cumulative_finding_count']} | "
            f"{row['current_blocker_count']} |")
    lineage = report["artifact_lineage"]
    lines += ["", "## Artifact lineage impact", "",
              "This is causal artifact lineage, not code or runtime blast radius.",
              "", "| Rank | Idea | Descendants | Max depth |",
              "|---:|---|---:|---:|"]
    for row in lineage["ranked_exact"][:10]:
        lines.append(
            f"| {row['rank']} | {row['root']['node_id']} | "
            f"{row['descendant_count']} | {row['max_depth']} |")
    efficacy = report["knowledge"]["selection_efficacy"]
    coverage = efficacy["coverage"]
    lines += ["", "## Planning memory efficacy", "",
              "Outcome cohorts are observational; selection does not prove "
              "that a Memory caused the result.", "",
              f"Instrumented planning bindings: {coverage['instrumented']}/"
              f"{coverage['eligible']} "
              f"({_percent(coverage['instrumented_rate'])}); "
              f"{coverage['unsettled_excluded']} unsettled outcomes excluded.",
              "", "| Context | Settled sample | Success | 95% interval |",
              "|---|---:|---:|---:|"]
    for label, row in (
        ("Memory selected", efficacy["memory"]["selected_any"]),
        ("No Memory selected", efficacy["memory"]["selected_none"]),
        ("Prior art selected", efficacy["prior_art"]["selected_any"]),
        ("No prior art selected", efficacy["prior_art"]["selected_none"]),
    ):
        interval = row["successful_rate_wilson95"]
        interval_text = (
            "—" if interval is None
            else f"{_percent(interval[0])}–{_percent(interval[1])}"
        )
        lines.append(
            f"| {label} | {row['sample_n']} | "
            f"{_percent(row['successful_rate'])} | {interval_text} |")
    lines += ["", "## Ship log", "",
              "| Shipped | Change | Build source | Commit |",
              "|---|---|---|---|"]
    for row in report["ship_log"]["rows"][:10]:
        lines.append(
            f"| {row['created_at'] or '—'} | {row['statement'] or '—'} | "
            f"{row['mission_goal'] or '—'} | {row['sha'] or '—'} |")
    risk = report["approval_risk"]
    lines += ["", "## Approval-time risk cohorts", "",
              "Advisory aggregate associations only. No individual score and "
              "no gate consumes this table. First-pass = success with no "
              "failure episode.", "",
              "| Feature | Value | Known outcomes | Success | First-pass "
              "| 95% interval |",
              "|---|---|---:|---:|---:|---:|"]
    for row in (item for item in risk["cohorts"]
                if item["estimate_available"]):
        interval = row["success_rate_interval"]
        first_pass = ("—" if row.get("first_pass_rate") is None
                      else _percent(row["first_pass_rate"]))
        lines.append(
            f"| {row['feature']} | {row['value']} | "
            f"{row['known_terminal_count']} | {_percent(row['success_rate'])} | "
            f"{first_pass} | "
            f"{_percent(interval['low'])}–{_percent(interval['high'])} |")
    lines += ["", "## Stage ETA reference", "",
              "Historical p50/p90 appears only with at least five samples.",
              "", "| Class | Stage | Samples | P50 | P90 |",
              "|---|---|---:|---:|---:|"]
    for row in (item for item in report["stage_eta"]["estimates"]
                if item["estimate_available"]):
        lines.append(
            f"| {row['mission_class']} | {row['stage']} | "
            f"{row['sample_count']} | {_hours(row['p50_seconds'])} | "
            f"{_hours(row['p90_seconds'])} |")
    retry_cells = report["retry_economics"]["cells"]
    lines += ["", "## Retry economics", "",
              "Per failure-entry episode: what was done next and how it "
              "settled. Advisory association only; rates need at least "
              "five settled episodes.", "",
              "| Failure | Next action | N | Recovered | Failed again | "
              "Cancelled | Open | Rate | Median settle |",
              "|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    for row in retry_cells[:12]:
        rate = ("—" if row["recovery_rate"] is None
                else _percent(row["recovery_rate"]))
        settle = ("—" if row["median_minutes_to_settle"] is None
                  else f"{row['median_minutes_to_settle']:.0f}m")
        lines.append(
            f"| {row['failure']} | {row['action']} | {row['n']} | "
            f"{row['recovered']} | {row['failed_again']} | "
            f"{row['cancelled']} | {row['open']} | {rate} | {settle} |")
    lines += ["", "## Engine signal drift", "",
              "Descriptive equal-window changes only; these are not alerts or "
              "health verdicts.", "",
              "| Engine | Signal | Previous | Current | Change |",
              "|---|---|---:|---:|---:|"]
    for row in (item for item in report["engine_signal_drift"]["comparisons"]
                if item["comparison_available"]):
        lines.append(
            f"| {row['engine']} | {row['signal_kind']} | "
            f"{_percent(row['previous']['signal_rate'])} | "
            f"{_percent(row['current']['signal_rate'])} | "
            f"{_percent(row['rate_delta'])} |")
    semantics = report["engine_signal_semantics"]
    lines += ["", "## Engine signal semantics", "",
              "Equal windows are compared only when signal class, probe "
              "version, placement, eligibility rules, and observation "
              "opportunity match. Nothing here changes routing.", "",
              "| Engine | Signal | Placement | Expected | Eligible | "
              "Observed | Adverse | Coverage | Adverse rate | 95% interval | "
              "Comparison |",
              "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|"]
    for group in semantics["groups"]:
        window = group["current"]
        interval = window["adverse_rate_confidence_interval"]
        comparison = group["comparison"]
        verdict = (
            f"Δ {_percent(comparison['adverse_rate_delta'])}"
            if comparison["comparable"]
            else f"incomparable: {comparison['reason']}")
        lines.append(
            f"| {group['engine']} | {group['signal_class']} | "
            f"{group['placement']} | {window['expected']} | "
            f"{window['eligible']} | {window['observed']} | "
            f"{window['adverse']} | {_percent(window['coverage'])} | "
            f"{_percent(window['adverse_rate'])} | "
            + ("—" if interval is None else
               f"{_percent(interval['low'])}–{_percent(interval['high'])}")
            + f" | {verdict} |")
    lines += ["", "Adverse totals by failure category, current window:", ""]
    for group in semantics["groups"]:
        failures = ", ".join(
            f"{name} {count}"
            for name, count in group["current"]["failures"].items())
        excluded = ", ".join(
            f"{row['reason']} {row['count']}"
            for row in group["current"]["excluded"]) or "none"
        lines.append(
            f"- {group['engine']} / {group['signal_class']} / "
            f"{group['placement']}: total {group['current']['adverse']} "
            f"= {failures}; excluded: {excluded}")
    lines += ["", "## Honesty notes", "",
              "- Cost uses reported run usage only. A partly-unpriced cohort has no $/merge.",
              "- Thirty-day survival stays null until a mature cohort exists.",
              "- Reviewer calibration fields are lineage proxies, not adjudicated truth.",
              "- Prompt-version cohorts are observational. Later Runs are an additional-execution proxy, not model turns or defect cause.",
              "- Decision response wait proves neither pipeline blockage nor owner labor; both remain null.",
              "- Engine signal windows are compared only across compatible probe semantics and placement; an incomparable or zero-opportunity window reports its reason and no rate.",
              "- Historical concurrency capacity was not recorded; no utilization rate is inferred.",
              "- Changed diff lines and adjudicated gate defects are not recorded consistently; those ratios remain null.",
              ""]
    return "\n".join(lines)


def write_report(report: Mapping, *, json_path: Path,
                 markdown_path: Path) -> dict:
    for path in (json_path, markdown_path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _atomic_private_write(
        json_path, json.dumps(report, indent=2, sort_keys=True) + "\n")
    _atomic_private_write(markdown_path, render_markdown(report))
    return {"json": str(json_path), "markdown": str(markdown_path)}


def _atomic_private_write(path: Path, content: str) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, FILE_MODE)
        os.replace(temporary, path)
        os.chmod(path, FILE_MODE)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _refresh_lock(root: Path):
    analytics = root / "analytics"
    analytics.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = analytics / "factory-refresh.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, FILE_MODE)
    os.chmod(lock_path, FILE_MODE)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise GraphMartError(
                f"factory report refresh already running: {lock_path}") from exc
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def refresh_report(root: Path, mart_path: Path, *, days: int = 7,
                   now: datetime | None = None) -> dict:
    if days <= 0:
        raise GraphMartError("days must be positive")
    root = Path(root).expanduser().resolve()
    mart_path = Path(mart_path).expanduser().resolve()
    with _refresh_lock(root):
        build_result = build_mart(root, mart_path)
        generated = factory_report(mart_path, days=days, now=now)
        date = generated["generated_at"][:10]
        film_now = datetime.fromisoformat(
            generated["generated_at"].replace("Z", "+00:00"))
        film = build_graph_film(mart_path, days=days, now=film_now)
        film_html = render_graph_film_html(film)
        paths = write_report(
            generated,
            json_path=root / "analytics" / f"factory-{date}.json",
            markdown_path=root / "analytics" / f"factory-{date}.md")
        film_path = root / "analytics" / f"factory-{date}-graph.html"
        _atomic_private_write(film_path, film_html)
    return {
        "schema": REPORT_SCHEMA,
        "mart": str(mart_path),
        **paths,
        "film": str(film_path),
        "build": build_result,
    }


def main(argv: list[str] | None = None) -> int:
    default_root = state_root()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build")
    build.add_argument("--state-root", type=Path, default=default_root)
    build.add_argument("--out", type=Path, default=None)

    report = subparsers.add_parser("report")
    report.add_argument("--mart", type=Path, default=None)
    report.add_argument("--days", type=int, default=7)
    report.add_argument("--json-out", type=Path, default=None)
    report.add_argument("--markdown-out", type=Path, default=None)

    refresh = subparsers.add_parser("refresh")
    refresh.add_argument("--state-root", type=Path, default=default_root)
    refresh.add_argument("--out", type=Path, default=None)
    refresh.add_argument("--days", type=int, default=7)

    film = subparsers.add_parser("film")
    film.add_argument("--mart", type=Path, default=None)
    film.add_argument("--days", type=int, default=7)
    film.add_argument("--max-nodes", type=int, default=FILM_MAX_NODES)
    film.add_argument("--html-out", type=Path, default=None)
    film.add_argument(
        "--public-redacted", action="store_true",
        help="export only anonymized hourly aggregates; requires --html-out",
    )

    args = parser.parse_args(argv)
    if args.command == "build":
        output = args.out or args.state_root / "analytics" / "graphmart.sqlite3"
        print(json.dumps(build_mart(args.state_root, output), indent=2))
        return 0
    if args.command == "refresh":
        mart_path = args.out or args.state_root / "analytics" / "graphmart.sqlite3"
        print(json.dumps(refresh_report(
            args.state_root, mart_path, days=args.days), indent=2))
        return 0

    if args.command == "film":
        if args.public_redacted and args.html_out is None:
            parser.error("film --public-redacted requires --html-out")
        mart_path = args.mart or default_root / "analytics" / "graphmart.sqlite3"
        generated = build_graph_film(
            mart_path, days=args.days, max_nodes=args.max_nodes)
        if args.public_redacted:
            generated = build_public_graph_film(generated)
        date = generated["generated_at"][:10]
        html_path = (args.html_out or default_root / "analytics"
                     / f"factory-{date}-graph.html")
        html_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _atomic_private_write(html_path, render_graph_film_html(generated))
        print(json.dumps({
            "schema": FILM_SCHEMA,
            "mart": str(mart_path),
            "html": str(html_path),
            "coverage": generated["coverage"],
        }, indent=2))
        return 0

    root = default_root
    mart_path = args.mart or root / "analytics" / "graphmart.sqlite3"
    if not mart_path.is_file():
        raise GraphMartError(f"no mart at {mart_path}; run build first")
    generated = factory_report(mart_path, days=args.days)
    date = generated["generated_at"][:10]
    json_path = (args.json_out if args.command == "report" and args.json_out
                 else root / "analytics" / f"factory-{date}.json")
    markdown_path = (
        args.markdown_out
        if args.command == "report" and args.markdown_out
        else root / "analytics" / f"factory-{date}.md")
    paths = write_report(generated, json_path=json_path,
                         markdown_path=markdown_path)
    result = {"schema": REPORT_SCHEMA, "mart": str(mart_path), **paths}
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (GraphMartError, GraphFilmError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        raise SystemExit(2)
