#!/usr/bin/env python3
"""Find SQL that would walk graph_nodes, journal or graph_edges at scale.

Two steps. ``capture`` runs native test modules with statement-shape
recording on (tools/query_shape_capture.py) and writes one shapes file.
``check`` starts a disposable PostgreSQL 18 cluster, installs the schema,
seeds the three large tables at ``--scale`` times three times today's
production size, runs VACUUM ANALYZE, and asks PostgreSQL for the generic
plan of every captured Agent OS statement. It plans as the runtime role,
with the workspace and principal settings the runtime sets, so row security
shapes the plan as it does in production.

A statement offends when its plan, on one of the three tables:
  seq_scan       reads the table with a sequential scan;
  filter_rows    is estimated to discard more than --filter-rows rows by a
                 filter, summed over the loops that run the scan;
  cost           has a total planned cost above --cost-budget. One cost
                 unit is one sequential page read, so the budget bounds the
                 pages the plan expects to touch.

Without an allowlist the check only reports. With --allowlist it fails for
an offender the allowlist does not name, and for an allowlisted offender
that is gone, so the allowlist can only shrink. --init-allowlist writes the
first allowlist; --shrink-allowlist removes the gone entries.

  python3 tools/query_cost_guard.py capture --out shapes.json tests.test_backlog_reads_native
  python3 tools/query_cost_guard.py check --shapes shapes.json --scale 0.5 \\
      --allowlist tools/query_cost_allowlist.json --report report.json

Use the psycopg interpreter (~/.local/state/agent-os-v1/postgres-python).
The cluster lives in a temporary directory and is removed at exit. The
three tables take about 10 GB of disk per unit of --scale (2.5 GB measured
at 0.25), and seeding took 90 s at 0.25 on a loaded 10-core Mac.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.query_shape_capture import ENVIRONMENT, merge  # noqa: E402

GUARDED = ("graph_nodes", "journal", "graph_edges")
# Production on 2026-11-23: graph_nodes 457k rows (296k Events, 92k
# Receipts), journal 1.23M, graph_edges 1.7M. Scale 1 is three times that.
FULL_SCALE = {"graph_nodes": 1_400_000, "journal": 3_700_000, "graph_edges": 5_000_000}
FILTER_ROWS = 10_000
COST_BUDGET = 100_000
PAYLOAD_BYTES = 600
# ANALYZE samples rows at random, so estimates move a little between runs:
# up to 1.6% at scale 0.5 with STATISTICS_TARGET 1000, and 9.6% with the
# default 100 (two runs each, 2026-11-26). A finding within MARGIN of its
# limit neither fails as new nor counts as fixed; the report lists it as
# borderline.
MARGIN = 0.1
STATISTICS_TARGET = 1000
ALLOWLIST = ROOT / "tools" / "query_cost_allowlist.json"
EXPLAINABLE = ("select", "with", "insert", "update", "delete", "merge", "values", "table")
# Node types as a share of graph_nodes. Events and Receipts are measured
# (65% and 20%); the rest split the remainder by how often the code writes them.
NODE_TYPES = (("Event", 0.648), ("Receipt", 0.201), ("Evidence", 0.04), ("Decision", 0.025),
              ("Answer", 0.025), ("Run", 0.02), ("Idea", 0.012), ("Mission", 0.01),
              ("Conversation", 0.008), ("Review", 0.005), ("Memory", 0.003), ("Artifact", 0.003))
EVENT_KINDS = ("workflow.transition", "run.usage", "operator_brain.action", "job.observed",
               "system_health.product_reading", "operator_brain.effect_claimed", "delivery.observed",
               "library.record_capture", "operator_brain.goal_target_added", "review.finding",
               "planning.step", "gate.result", "notification.sent", "brain.turn", "capacity.sample")
RECEIPT_EFFECTS = ("notification_digest", "apns", "deliver", "merge", "github_comment", "push",
                   "notification_digest_backoff", "run", "review", "deploy")
CHANNELS = ("apns", "ntfy", "in_app", "email")
EDGE_TYPES = (("produced", 0.45), ("receipt_of", 0.2), ("answers", 0.08), ("decides", 0.07),
              ("supersedes", 0.06), ("derived_from", 0.05), ("executed_as", 0.04),
              ("proposes", 0.03), ("references", 0.02))
# Journal kinds as a share of journal. The first five are measured.
JOURNAL_KINDS = (("graph.node_created", 0.37), ("queue.groom_observed", 0.126), ("job.renewed", 0.108),
                 ("delivery.attempt_changed", 0.095), ("github.poll_completed", 0.058),
                 ("graph.edge_created", 0.10), ("workflow.transition", 0.03), ("job.accepted", 0.02),
                 ("job.started", 0.02), ("mission.transitioned", 0.02), ("run.usage", 0.02),
                 ("notification.action_changed", 0.015), ("capacity.changed", 0.01),
                 ("job.retried", 0.008))


def counts(scale: float) -> dict[str, int]:
    return {table: max(1, round(rows * scale)) for table, rows in FULL_SCALE.items()}


def _pick(shares, expression: str) -> str:
    """A CASE that maps ``expression`` in [0,1) to a name by cumulative share."""
    parts, total = [], 0.0
    for name, share in shares[:-1]:
        total += share
        parts.append(f"WHEN {expression} < {total:.4f} THEN '{name}'")
    return f"(CASE {' '.join(parts)} ELSE '{shares[-1][0]}' END)"


def _array(values) -> str:
    return "ARRAY[" + ",".join(f"'{value}'" for value in values) + "]"


def _padding(column: str, size: int) -> str:
    """About ``size`` bytes of text that does not compress, built from md5."""
    pieces = max(1, size // 32)
    return "||".join(f"md5(({column}*{index + 7})::text)" for index in range(pieces))


def _uniform(column: str, salt: int) -> str:
    # A fixed scramble of the row number; deterministic across runs.
    return f"((({column}::bigint*2654435761+{salt}) % 1000003)/1000003.0)"


def seed(admin, scope, main, second, rows: dict[str, int], *, payload_bytes=PAYLOAD_BYTES, log=print):
    """Fill the three large tables of one workspace; 75% in ``main``.

    Indexes that back no constraint are dropped and built again after the
    load, which is several times faster than keeping them during it.
    Replica mode skips foreign keys and triggers, except the trigger that
    derives the query columns from each node's payload.
    """
    nodes, edges, journal = rows["graph_nodes"], rows["graph_edges"], rows["journal"]
    started = time.monotonic()
    definitions = admin.execute(
        "SELECT i.indexname, i.indexdef FROM pg_indexes i JOIN pg_class c ON c.relname=i.indexname "
        "JOIN pg_index x ON x.indexrelid=c.oid AND c.relnamespace='agentos'::regnamespace "
        "WHERE i.schemaname='agentos' AND i.tablename = ANY(%s) AND NOT x.indisprimary "
        "AND NOT EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid=x.indexrelid)",
        (list(GUARDED),)).fetchall()
    for name, _ in definitions:
        admin.execute(f'DROP INDEX agentos."{name}"')
    admin.execute("SET maintenance_work_mem='512MB'")
    admin.execute("SET session_replication_role=replica")
    admin.execute("ALTER TABLE agentos.graph_nodes ENABLE ALWAYS TRIGGER graph_query_documents")
    try:
        # Literals, not parameters: the statements use the % operator, which
        # psycopg would read as a placeholder. Each value is a parsed UUID or int.
        ws, project, other, principal = (f"'{UUID(str(value))}'::uuid"
                                         for value in (scope.workspace, main, second, scope.principal))
        nodes, edges, journal = int(nodes), int(edges), int(journal)
        # The identity fixture already wrote a few journal rows; start after them.
        base = int(admin.execute(f"SELECT coalesce(max(position),0) FROM agentos.journal "
                                 f"WHERE workspace_id={ws}").fetchone()[0])
        node_type = _pick(NODE_TYPES, _uniform("g", 11))
        event_kind = f"({_array(EVENT_KINDS)})[1+floor(power({_uniform('g', 13)},2)*{len(EVENT_KINDS)})::int]"
        effect = f"({_array(RECEIPT_EFFECTS)})[1+floor(power({_uniform('g', 17)},2)*{len(RECEIPT_EFFECTS)})::int]"
        admin.execute(f"""
INSERT INTO agentos.graph_nodes(workspace_id,project_id,id,source_order,type,schema_version,
 payload,provenance,digest,created_at)
SELECT {ws}, CASE WHEN g % 4 = 0 THEN {other} ELSE {project} END, 'n'||lpad(g::text,12,'0'), g, t,
 1, convert_to(p::text,'UTF8'), convert_to(v::text,'UTF8'), md5(g::text),
 to_char(timestamptz '2026-06-01 00:00:00+00' + g * interval '7 seconds', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')
FROM generate_series(1,{nodes}) g
CROSS JOIN LATERAL (SELECT {node_type} AS t) kind
CROSS JOIN LATERAL (SELECT CASE
  WHEN t='Event' THEN jsonb_build_object('kind',{event_kind},'run','run-'||g/50,
   'engine',({_array(('claude','codex','kimi','fable','grok','muse'))})[1+g%6],'key','key-'||g%20000,
   'mission_id','m-'||g/400,'target_key','target-'||g%3000,'goal_id','goal-'||g%40,
   'target_id','target-'||g%3000,'reading_digest',md5((g%5000)::text),'status','observed')
  WHEN t='Receipt' THEN jsonb_build_object('effect',{effect},'run','run-'||g/50,
   'channel',({_array(CHANNELS)})[1+g%4],'attempt_receipt_id','attempt-'||g,
   'status',(ARRAY['delivered','failed','ambiguous'])[1+g%3],'key','key-'||g%20000,
   'name','name-'||g%200,'mission_id','m-'||g/400)
  ELSE jsonb_build_object('title',t||' '||g%2000,'status',(ARRAY['open','planning','done','closed'])[1+g%4],
   'name','name-'||g%200,'kind',lower(t)||'.card','mission_id','m-'||g/400,
   'repository',jsonb_build_object('root','/repos/project-'||g%3))
  END || jsonb_build_object('detail',{_padding('g', payload_bytes)}) AS p,
  jsonb_build_object('creator',(ARRAY['brain','operator','pipeline','fixture'])[1+g%4]) AS v) body
""")
        log(f"seeded graph_nodes: {nodes} rows, {time.monotonic() - started:.0f} s")
        source_count = max(1, nodes // 20)
        edge_type = _pick(EDGE_TYPES, _uniform("g", 19))
        admin.execute(f"""
INSERT INTO agentos.graph_edges(workspace_id,project_id,id,src,dst,type,kind,created_at,
 query_work,query_source_order,query_target_order)
SELECT {ws}, CASE WHEN d % 4 = 0 THEN {other} ELSE {project} END, g,
 'n'||lpad(s::text,12,'0'), 'n'||lpad(d::text,12,'0'), {edge_type},
 CASE WHEN g % 20 = 0 THEN 'derived' ELSE 'asserted' END,
 to_char(timestamptz '2026-06-01 00:00:00+00' + g * interval '2 seconds', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
 g % 50 = 0, s, d
FROM generate_series(1,{edges}) g
CROSS JOIN LATERAL (SELECT 1 + (g::bigint*7919) % {nodes} AS d) dst
CROSS JOIN LATERAL (SELECT 1 + ((g::bigint*104729) % {source_count}) * 20 AS s) src
""")
        log(f"seeded graph_edges: {edges} rows, {time.monotonic() - started:.0f} s")
        journal_kind = _pick(JOURNAL_KINDS, _uniform("g", 23))
        admin.execute(f"""
INSERT INTO agentos.journal(workspace_id,position,id,project_id,principal_id,stream,version,kind,body,hash,recorded_at)
SELECT {ws}, g, md5('journal'||g)::uuid, CASE WHEN g % 10 < 3 THEN {other} ELSE {project} END, {principal},
 CASE WHEN k='graph.node_created' THEN 'node:n'||lpad((1 + g % {nodes})::text,12,'0')
      ELSE split_part(k,'.',1)||':'||g % 5000 END,
 CASE WHEN k='graph.node_created' THEN g / {nodes} ELSE g / 5000 END, k,
 convert_to(jsonb_build_object('kind',k,'detail',{_padding('g', payload_bytes // 2)})::text,'UTF8'),
 md5(g::text), timestamptz '2026-06-01 00:00:00+00' + g * interval '3 seconds'
FROM generate_series({base + 1},{base + journal}) g CROSS JOIN LATERAL (SELECT {journal_kind} AS k) kind
""")
        log(f"seeded journal: {journal} rows, {time.monotonic() - started:.0f} s")
        admin.execute(f"UPDATE agentos.journal_heads SET position={base + journal} WHERE workspace_id={ws}")
        admin.execute(f"UPDATE agentos.graph_heads SET node_position={nodes}, edge_position={edges} "
                      f"WHERE workspace_id={ws}")
    finally:
        admin.execute("ALTER TABLE agentos.graph_nodes ENABLE TRIGGER graph_query_documents")
        admin.execute("SET session_replication_role=origin")
    for _, definition in definitions:
        admin.execute(definition)
    log(f"rebuilt {len(definitions)} indexes, {time.monotonic() - started:.0f} s")
    # A larger sample than the default 30,000 rows keeps the estimates, and
    # so the verdicts, close from one run to the next.
    admin.execute(f"SET default_statistics_target={STATISTICS_TARGET}")
    for table in GUARDED:
        admin.execute(f"VACUUM ANALYZE agentos.{table}")
    admin.execute("ANALYZE")
    admin.execute("RESET default_statistics_target")
    log(f"vacuumed and analyzed, {time.monotonic() - started:.0f} s")


def explainable(sql: str) -> bool:
    text = re.sub(r"^(\s|--[^\n]*\n|/\*.*?\*/|\()+", "", sql, flags=re.S)
    word = re.match(r"[A-Za-z]+", text)
    return bool(word) and word.group().lower() in EXPLAINABLE


_POSTGRES_TYPES = {"int": "bigint", "str": "text", "UUID": "uuid", "bool": "boolean", "float": "double precision",
                   "datetime": "timestamptz", "date": "date", "Jsonb": "jsonb", "Json": "json",
                   "bytes": "bytea", "Decimal": "numeric", "timedelta": "interval"}


def _declared_types(parameter_types) -> list[str] | None:
    """PostgreSQL types for PREPARE, from the captured Python type names."""
    if parameter_types is None:
        return None
    names = list(parameter_types.values()) if isinstance(parameter_types, dict) else list(parameter_types)
    declared = []
    for name in names:
        if name not in _POSTGRES_TYPES:
            break
        declared.append(_POSTGRES_TYPES[name])
    return declared


def plan_of(conn, scope, shape) -> dict:
    """The generic plan of one shape as the runtime role, in a rolled-back transaction.

    EXPLAIN (GENERIC_PLAN) needs no parameter values. When PostgreSQL cannot
    infer a parameter type, PREPARE with the captured types and EXPLAIN
    EXECUTE under plan_cache_mode=force_generic_plan gives the same plan.
    """
    import psycopg

    def attempt(statements):
        try:
            with conn.transaction(force_rollback=True):
                conn.execute("SELECT set_config('agentos.workspace_id',%s,true),"
                             "set_config('agentos.principal_id',%s,true),"
                             "set_config('statement_timeout','20s',true),"
                             "set_config('plan_cache_mode','force_generic_plan',true)",
                             (str(scope.workspace), str(scope.principal)))
                for statement in statements[:-1]:
                    conn.execute(statement, prepare=False)
                return conn.execute(statements[-1], prepare=False).fetchone()[0][0]["Plan"]
        except psycopg.Error as exc:
            return {"error": f"{exc.sqlstate}: {str(exc).splitlines()[0][:200]}"}

    sql = shape["sql"]
    plan = attempt([f"EXPLAIN (GENERIC_PLAN, FORMAT JSON) {sql}"])
    if "error" in plan and "could not determine data type" in plan["error"]:
        declared = _declared_types(shape.get("parameter_types"))
        if declared:
            count = len(shape["parameter_types"])
            nulls = ",".join(["NULL"] * count)
            fallback = attempt([f"PREPARE guard_shape({','.join(declared)}) AS {sql}",
                                f"EXPLAIN (FORMAT JSON) EXECUTE guard_shape({nulls})"])
            if "error" not in fallback:
                return fallback
    return plan


_QUOTED = re.compile(r"'(?:[^']|'')*'")
_OUTER = re.compile(r"\(InitPlan \d+\)\.col\d+|\(SubPlan \d+\)|\$\d+|"
                    r"\b[a-z_][a-z0-9_]*\.\"?[a-z_][a-z0-9_]*\"?\b(?!\s*\()")


def standalone_condition(condition: str, alias: str, relation: str) -> str:
    """A scan's condition with every outside reference made a $n parameter.

    Columns of the scanned relation stay; references to other relations,
    init plans and sub plans become parameters, numbered from 1 in order.
    """
    pieces, last, count = [], 0, 0

    def swap(text):
        nonlocal count
        own = re.compile(rf"\b(?:{re.escape(alias)}|{re.escape(relation)})\.(?=[a-z_\"])")
        text = own.sub("", text)

        def number(match):
            nonlocal count
            count += 1
            return f"${count}"
        return _OUTER.sub(number, text)

    for match in _QUOTED.finditer(condition):
        pieces.append(swap(condition[last:match.start()]))
        pieces.append(match.group())
        last = match.end()
    pieces.append(swap(condition[last:]))
    return "".join(pieces)


class Estimator:
    """Rows a filter discards on each loop of a scan, from planner estimates.

    The plan states rows after the filter only. Rows before it come from a
    second generic plan of the scan's index condition (with the index
    predicate) alone, or the whole table for a sequential scan.

    Row security adds clauses to every filter. The planner guesses that
    they keep about a quarter of the rows, though in production they keep
    all of them. So the second plan runs twice: as the owner, which gives
    the rows the scan reads, and as the runtime role, which gives the same
    rows after the row-security guess. The ratio of the two undoes that
    guess, so only the statement's own filter counts. None means the
    condition could not be planned on its own.
    """

    def __init__(self, admin, runtime, scope):
        self.admin, self.runtime, self.scope = admin, runtime, scope
        self.cache: dict[tuple, tuple | None] = {}

    def predicate(self, index):
        if ("predicate", index) not in self.cache:
            row = self.admin.execute(
                "SELECT pg_get_expr(x.indpred, x.indrelid) FROM pg_index x JOIN pg_class c ON c.oid=x.indexrelid "
                "WHERE c.relname=%s AND c.relnamespace='agentos'::regnamespace", (index,)).fetchone()
            self.cache[("predicate", index)] = row[0] if row else None
        return self.cache[("predicate", index)]

    def condition_rows(self, relation, alias, condition, index=None):
        """(rows as the owner, rows as the runtime role) for one condition."""
        parts = [standalone_condition(condition, alias, relation)] if condition else []
        predicate = self.predicate(index) if index else None
        if predicate:
            parts.append(f"({predicate})")
        key = (relation, tuple(parts))
        if key not in self.cache:
            import psycopg
            sql = f"SELECT 1 FROM agentos.{relation} WHERE " + (" AND ".join(parts) or "true")
            try:
                with self.admin.transaction(force_rollback=True):
                    owner = self.admin.execute(f"EXPLAIN (GENERIC_PLAN, FORMAT JSON) {sql}",
                                               prepare=False).fetchone()[0][0]["Plan"]
            except psycopg.Error:
                owner = {"error": True}
            runtime = plan_of(self.runtime, self.scope, {"sql": sql, "parameter_types": None})
            self.cache[key] = (None if "error" in owner or "error" in runtime
                               else (float(owner["Plan Rows"]), max(1.0, float(runtime["Plan Rows"]))))
        return self.cache[key]

    def __call__(self, node):
        relation, kind = node.get("Relation Name"), node["Node Type"]
        alias = node.get("Alias", relation)
        if kind == "Seq Scan":
            rows = self.condition_rows(relation, alias, None)
        elif kind == "Bitmap Heap Scan":
            child = (node.get("Plans") or [{}])[0]
            if child.get("Node Type") == "Bitmap Index Scan" and "Index Cond" in child:
                rows = self.condition_rows(relation, alias, child["Index Cond"], child.get("Index Name"))
            else:
                rows = self.condition_rows(relation, alias, node.get("Recheck Cond"))
        else:
            rows = self.condition_rows(relation, alias, node.get("Index Cond"), node.get("Index Name"))
        if rows is None:
            return None
        owner, runtime = rows
        return max(0.0, owner - node["Plan Rows"] * owner / runtime)


def judge(plan: dict, discarded, *, filter_rows=FILTER_ROWS, cost_budget=COST_BUDGET) -> dict:
    """Findings for one plan; ``discarded(node)`` estimates the rows one loop
    of a filtered scan discards, or None when it cannot.

    Loops: the inner side of a nested loop runs once per outer row, a sub
    plan once per row of the node that holds it, and the input of a limit
    only for the share of rows the limit keeps. These are planner estimates,
    so the filter figure is an estimate too, and a row read on several
    loops counts once per loop.
    """
    findings, touched, unknown, ratios = [], set(), [], [0.0]

    def walk(node, loops):
        relation = node.get("Relation Name")
        if relation in GUARDED:
            touched.add(relation)
            scan = f"{node['Node Type']} on {relation}"
            if node["Node Type"] == "Seq Scan":
                ratios.append(math.inf)
                findings.append({"rule": "seq_scan", "scan": scan, "estimated_rows": round(node["Plan Rows"] * loops)})
            if "Filter" in node:
                per_loop = discarded(node)
                if per_loop is None:
                    unknown.append(scan)
                else:
                    removed = per_loop * loops
                    ratios.append(removed / filter_rows)
                    if removed > filter_rows:
                        findings.append({"rule": "filter_rows", "scan": scan, "filter": node["Filter"][:300],
                                         "estimated_removed": round(removed)})
        children = node.get("Plans") or []
        outer_rows = next((child["Plan Rows"] for child in children
                           if child.get("Parent Relationship") == "Outer"), 1)
        for child in children:
            relationship = child.get("Parent Relationship")
            if node["Node Type"] == "Nested Loop" and relationship == "Inner":
                walk(child, loops * max(1.0, outer_rows))
            elif relationship == "SubPlan":
                walk(child, loops * max(1.0, node["Plan Rows"]))
            elif relationship == "InitPlan":
                walk(child, 1.0)
            elif node["Node Type"] == "Limit" and child["Plan Rows"] > 0:
                # A limit stops its input early; the planner costs only that share.
                walk(child, loops * min(1.0, node["Plan Rows"] / child["Plan Rows"]))
            else:
                walk(child, loops)

    walk(plan, 1.0)
    cost = plan["Total Cost"]
    if touched:
        ratios.append(cost / cost_budget)
        if cost > cost_budget:
            findings.append({"rule": "cost", "total_cost": round(cost)})
    return {"tables": sorted(touched), "total_cost": round(cost), "findings": findings,
            "filter_unestimated": unknown, "peak": max(ratios)}


def _site(shape):
    sites = [site for site in shape["sites"] if site["path"].startswith("agentos/")]
    return sites[0] if sites else None


def evaluate(admin, runtime, scope, shapes, *, filter_rows=FILTER_ROWS, cost_budget=COST_BUDGET, log=print):
    """Plan and judge every Agent OS shape. Returns the report body."""
    estimator = Estimator(admin, runtime, scope)
    offenders, errors, near = [], [], []
    tally = {"shapes": len(shapes), "test_only": 0, "not_explainable": 0, "truncated": 0,
             "explained": 0, "touching_large_tables": 0, "filters_unestimated": 0, "errors": 0, "offenders": 0}
    started = time.monotonic()
    for shape in shapes:
        site = _site(shape)
        if site is None:
            tally["test_only"] += 1
            continue
        if shape.get("truncated"):
            tally["truncated"] += 1
            continue
        if not explainable(shape["sql"]):
            tally["not_explainable"] += 1
            continue
        plan = plan_of(runtime, scope, shape)
        where = f"{site['path']}:{site['line']}"
        if "error" in plan:
            tally["errors"] += 1
            errors.append({"digest": shape["digest"], "site": where, "error": plan["error"],
                           "statement": " ".join(shape["sql"].split())[:240]})
            continue
        tally["explained"] += 1
        verdict = judge(plan, estimator, filter_rows=filter_rows, cost_budget=cost_budget)
        if verdict["tables"]:
            tally["touching_large_tables"] += 1
        tally["filters_unestimated"] += len(verdict["filter_unestimated"])
        if not verdict["findings"] and verdict["peak"] >= 1 - MARGIN:
            near.append({"digest": shape["digest"], "site": where, "peak": round(verdict["peak"], 3)})
        if verdict["findings"]:
            peak = verdict["peak"]
            offenders.append({"digest": shape["digest"], "site": where, "function": site["function"],
                              "via": site.get("via"),
                              "peak": round(peak, 3) if math.isfinite(peak) else "seq_scan",
                              "rules": sorted({item["rule"] for item in verdict["findings"]}),
                              "total_cost": verdict["total_cost"], "findings": verdict["findings"],
                              "calls_in_tests": shape["count"], "callers": shape.get("callers", [])[:2],
                              "statement": " ".join(shape["sql"].split())[:400], "plan": outline(plan)})
    tally["offenders"] = len(offenders)
    log(f"planned {tally['explained']} shapes in {time.monotonic() - started:.0f} s")
    offenders.sort(key=lambda item: (-len(item["rules"]), -item["total_cost"]))
    return {"summary": tally, "offenders": offenders, "near": near, "errors": errors}


def settings(scale, filter_rows, cost_budget, payload_bytes):
    return {"scale": scale, "filter_rows": filter_rows, "cost_budget": cost_budget, "payload_bytes": payload_bytes}


def _clear(item):
    """True when an offender is beyond the noise margin of its limit."""
    return item["peak"] == "seq_scan" or item["peak"] >= 1 + MARGIN


def ratchet(offenders, allowlist, captured_digests, near=()) -> dict:
    """Compare offenders with the allowlist. Only a shrinking allowlist passes.

    new: offenders the allowlist does not name. fixed: allowlisted shapes
    that were planned and are now clear of every limit by MARGIN. missing:
    allowlisted shapes the capture did not see. Each of the three fails the
    check. borderline: unlisted offenders within MARGIN of a limit; they
    are reported and do not fail, because sampling noise can cross a limit.
    """
    allowed = {entry["digest"]: entry for entry in allowlist["entries"]}
    current = {item["digest"] for item in offenders} | {item["digest"] for item in near}
    unlisted = [item for item in offenders if item["digest"] not in allowed]
    return {"new": [item for item in unlisted if _clear(item)],
            "fixed": [entry for digest, entry in allowed.items() if digest not in current and digest in captured_digests],
            "missing": [entry for digest, entry in allowed.items() if digest not in captured_digests],
            "borderline": [item for item in unlisted if not _clear(item)]}


def allowlist_document(offenders, configured) -> dict:
    entries = [{"digest": item["digest"], "site": item["site"], "function": item["function"],
                "via": item.get("via"), "rules": item["rules"], "statement": item["statement"][:160]}
               for item in sorted(offenders, key=lambda item: (item["site"], item["digest"]))]
    return {"schema": "agentos-query-cost-allowlist", "version": 1, "settings": configured,
            "note": "Today's offenders. Remove an entry when its statement is fixed; never add one.",
            "entries": entries}


# Runs one disposable command proof as tools/release_gate.py does.
PROOF_RUNNER = """
import importlib, sys
from pathlib import Path
root = Path.cwd(); sys.path.insert(0, str(root))
from tools.query_shape_capture import install_from_environment
install_from_environment()
from tests.native_case import postgres_binaries
path = sys.argv[1]
module = importlib.import_module(path[:-3].replace('/', '.'))
binaries = postgres_binaries()
module.prove(root, binaries) if path == 'tools/postgres_cli_startup_proof.py' else module.prove(binaries)
"""


def outline(plan, limit=40) -> list[str]:
    """One line per plan node: type, relation, index, estimated rows and cost."""
    lines = []

    def walk(node, depth):
        if len(lines) >= limit:
            return
        target = f" on {node['Relation Name']}" if "Relation Name" in node else ""
        index = f" using {node['Index Name']}" if "Index Name" in node else ""
        lines.append(f"{'  ' * depth}{node['Node Type']}{target}{index} rows={node['Plan Rows']:.0f} "
                     f"cost={node['Total Cost']:.0f}" + (" filter" if "Filter" in node else ""))
        for child in node.get("Plans") or []:
            walk(child, depth + 1)

    walk(plan, 0)
    return lines


def run_capture(arguments) -> int:
    """Run each module in its own process with shape recording on, then merge.

    A name ending in .py is a disposable command proof; anything else is a
    unittest module. A failing module still contributes the shapes it ran;
    one killed at --timeout contributes none, so the timeout is generous.
    """
    with tempfile.TemporaryDirectory(prefix="aos-shapes-") as directory:
        # Some modules import tests/support.py by its bare name, as the gate allows.
        search = os.pathsep.join(filter(None, [str(ROOT / "tests"), os.environ.get("PYTHONPATH")]))
        environment = {**os.environ, ENVIRONMENT: directory, "PYTHONPATH": search}

        deadline = (time.monotonic() + arguments.deadline) if getattr(arguments, "deadline", None) else None

        def one(module):
            started = time.monotonic()
            if deadline is not None and started > deadline:
                # The nightly run has a wall-clock budget; a skipped module
                # adds no shapes, so its allowlist entries read as missing.
                print(f"{module}: skipped, past the run's deadline", flush=True)
                return module, "skipped"
            argv = ([sys.executable, "-c", PROOF_RUNNER, module] if module.endswith(".py")
                    else [sys.executable, "-m", "unittest", module])
            # Its own session, so stopping this command does not kill a module
            # mid-run and leave its disposable cluster behind.
            process = subprocess.Popen(argv, cwd=ROOT, env=environment, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                code = process.wait(timeout=arguments.timeout)
            except subprocess.TimeoutExpired:
                # An interrupt runs the module's exit handlers: they stop its
                # cluster and write the shapes it saw. A kill would do neither.
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=120)
                    code = "timeout"
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    code = "killed"
            print(f"{module}: exit {code}, {time.monotonic() - started:.0f} s", flush=True)
            return module, code

        with ThreadPoolExecutor(max_workers=arguments.jobs) as pool:
            outcomes = list(pool.map(one, arguments.modules))
        documents = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(Path(directory).glob("shapes-*.json"))]
    merged = merge(documents)
    merged["modules"] = {module: code for module, code in outcomes}
    Path(arguments.out).write_text(json.dumps(merged, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    failed = [module for module, code in outcomes if code != 0]
    print(f"{len(merged['shapes'])} shapes from {len(documents)} processes; {len(failed)} modules failed: "
          + ", ".join(failed[:20]))
    return 0


def run_check(arguments) -> int:
    import psycopg
    from psycopg.conninfo import make_conninfo
    from tests.native_case import postgres_binaries
    from tools.postgres_rehearsal import native_fixture, scoped_identity

    shapes = merge(json.loads(Path(path).read_text(encoding="utf-8")) for path in arguments.shapes)["shapes"]
    configured = settings(arguments.scale, arguments.filter_rows, arguments.cost_budget, arguments.payload_bytes)
    allowlist = None
    if arguments.allowlist and not arguments.init_allowlist:
        allowlist = json.loads(Path(arguments.allowlist).read_text(encoding="utf-8"))
        if allowlist.get("settings") != configured:
            print(f"The allowlist was made with {allowlist.get('settings')}; this run uses {configured}. "
                  "Run with the allowlist's settings.", file=sys.stderr)
            return 2
    started = time.monotonic()
    binaries = Path(arguments.postgres_bin) if arguments.postgres_bin else postgres_binaries()
    with native_fixture(binaries) as (dsn, admin):
        scope, _, project, private = scoped_identity(admin, "query-cost-guard")
        rows = counts(arguments.scale)
        seed(admin, scope, project, private, rows, payload_bytes=arguments.payload_bytes)
        with psycopg.connect(make_conninfo(dsn, user="aos_runtime"), autocommit=True,
                             options="-c search_path=agentos,pg_catalog") as runtime:
            body = evaluate(admin, runtime, scope, shapes, filter_rows=arguments.filter_rows,
                            cost_budget=arguments.cost_budget)
        sizes = {table: admin.execute("SELECT pg_size_pretty(pg_total_relation_size(%s::regclass))",
                                      (f"agentos.{table}",)).fetchone()[0] for table in GUARDED}
    report = {"schema": "agentos-query-cost-report", "version": 1, "settings": configured, "rows": rows,
              "sizes": sizes, "seconds": round(time.monotonic() - started), **body}
    exit_code = 0
    if arguments.init_allowlist:
        target = Path(arguments.allowlist or ALLOWLIST)
        if target.exists():
            print(f"{target} exists; an allowlist is made once and then only shrinks.", file=sys.stderr)
            return 2
        target.write_text(json.dumps(allowlist_document(body["offenders"], configured), indent=1) + "\n",
                          encoding="utf-8")
    elif allowlist is not None:
        captured = {shape["digest"] for shape in shapes}
        report["ratchet"] = ratchet(body["offenders"], allowlist, captured, body["near"])
        if arguments.shrink_allowlist:
            gone = {entry["digest"] for entry in report["ratchet"]["fixed"] + report["ratchet"]["missing"]}
            allowlist["entries"] = [entry for entry in allowlist["entries"] if entry["digest"] not in gone]
            Path(arguments.allowlist).write_text(json.dumps(allowlist, indent=1) + "\n", encoding="utf-8")
            report["ratchet"]["fixed"], report["ratchet"]["missing"] = [], []
        if any(report["ratchet"][name] for name in ("new", "fixed", "missing")):
            exit_code = 1
    if arguments.report:
        Path(arguments.report).write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    summary = report["summary"]
    print(f"scale {arguments.scale}: {rows}; {summary}; {report['seconds']} s")
    for item in body["offenders"][:arguments.show]:
        via = f" via {item['via']}" if item.get("via") else ""
        print(f"  {item['site']} {item['function']}{via} {','.join(item['rules'])} cost={item['total_cost']}")
    if "ratchet" in report:
        for label, items in report["ratchet"].items():
            for item in items:
                print(f"{label}: {item['site']} {item['digest']} {','.join(item['rules'])}")
    return exit_code


# The nightly run: every module that starts a PostgreSQL cluster, plus each
# command proof a Fly gate Machine can host. Modules without a cluster record
# no statements, so leaving them out changes nothing but the run time.
NATIVE_MARKERS = ("NativeCase", "NativeGraphCase", "native_database")
REPORT_PREFIX = "AGENTOS_FLY_SHARD_REPORT="


def nightly_modules(root=ROOT) -> list[str]:
    from agentos.test_impact import disposable_command_proofs
    from tools.release_gate import fly_command_proofs
    tests = [f"tests.{path.stem}" for path in sorted((root / "tests").glob("test_*.py"))
             if any(marker in path.read_text(encoding="utf-8") for marker in NATIVE_MARKERS)]
    return [*tests, *fly_command_proofs(disposable_command_proofs(root))]


def nightly_summary(report, modules, seconds) -> dict:
    """The nightly verdict: only an offender the allowlist does not name fails.

    A fixed or missing entry means the allowlist can shrink; it never fails.
    """
    ratchet = report.get("ratchet") or {}
    brief = lambda items: [{key: item.get(key) for key in ("site", "function", "digest", "rules", "total_cost", "peak")}
                           for item in items[:20]]
    return {"new": brief(ratchet.get("new") or []), "fixed": brief(ratchet.get("fixed") or []),
            "missing": len(ratchet.get("missing") or []), "shapes": report.get("summary", {}).get("shapes"),
            "modules": len(modules), "failed_modules": sorted(name for name, code in modules.items() if code != 0),
            "seconds": seconds}


def run_nightly(arguments) -> int:
    """Capture, check against the allowlist, and print one gate-format report line."""
    started = time.monotonic()
    modules = nightly_modules()
    with tempfile.TemporaryDirectory(prefix="aos-nightly-") as directory:
        shapes, report = Path(directory) / "shapes.json", Path(directory) / "report.json"
        run_capture(argparse.Namespace(out=str(shapes), jobs=arguments.jobs, timeout=arguments.timeout,
                                       deadline=arguments.deadline, modules=modules))
        captured = time.monotonic()
        allowlist = json.loads(ALLOWLIST.read_text(encoding="utf-8"))
        configured = allowlist["settings"]
        code = run_check(argparse.Namespace(
            shapes=[str(shapes)], scale=configured["scale"], filter_rows=configured["filter_rows"],
            cost_budget=configured["cost_budget"], payload_bytes=configured["payload_bytes"],
            allowlist=str(ALLOWLIST), init_allowlist=False, shrink_allowlist=False,
            report=str(report), show=0, postgres_bin=arguments.postgres_bin))
        result = json.loads(report.read_text(encoding="utf-8")) if report.is_file() else {}
        modules_run = json.loads(shapes.read_text(encoding="utf-8")).get("modules", {})
    summary = nightly_summary(result, modules_run, {
        "capture": round(captured - started), "check": round(time.monotonic() - captured)})
    passed = code in (0, 1) and bool(result) and not summary["new"]
    evidence = [f"new offender {item['site']} {item['digest']} {','.join(item['rules'] or [])}"
                for item in summary["new"]] or ([] if passed else [f"check exit {code}"])
    print(REPORT_PREFIX + json.dumps({"schema": "agentos.fly-shard-report.v1", "passed": passed,
                                      "evidence": evidence, "cost_guard": summary}, sort_keys=True), flush=True)
    return 0 if passed else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("capture", help="run native test modules and record statement shapes")
    capture.add_argument("--out", required=True)
    capture.add_argument("--jobs", type=int, default=4)
    capture.add_argument("--timeout", type=int, default=3600, help="seconds per module")
    capture.add_argument("--deadline", type=int, help="seconds after which unstarted modules are skipped")
    capture.add_argument("modules", nargs="+")
    nightly = commands.add_parser("nightly", help="capture every native module, check, print one report line")
    nightly.add_argument("--jobs", type=int, default=os.cpu_count() or 2)
    nightly.add_argument("--timeout", type=int, default=900, help="seconds per module")
    nightly.add_argument("--deadline", type=int, default=5400, help="seconds before unstarted modules are skipped")
    nightly.add_argument("--postgres-bin")
    check = commands.add_parser("check", help="plan captured shapes against a seeded database")
    check.add_argument("--shapes", required=True, nargs="+", help="one or more capture files")
    check.add_argument("--scale", type=float, default=0.01,
                       help="fraction of three times production size (default 0.01)")
    check.add_argument("--filter-rows", type=int, default=FILTER_ROWS)
    check.add_argument("--cost-budget", type=int, default=COST_BUDGET)
    check.add_argument("--payload-bytes", type=int, default=PAYLOAD_BYTES)
    check.add_argument("--allowlist")
    check.add_argument("--init-allowlist", action="store_true")
    check.add_argument("--shrink-allowlist", action="store_true")
    check.add_argument("--report")
    check.add_argument("--show", type=int, default=20)
    check.add_argument("--postgres-bin")
    arguments = parser.parse_args(argv)
    runners = {"capture": run_capture, "check": run_check, "nightly": run_nightly}
    return runners[arguments.command](arguments)


if __name__ == "__main__":
    sys.exit(main())
