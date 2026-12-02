"""Durably admitted planning-schema recovery using the existing job worker."""

import math
from threading import Thread

from agentos.engine_health import _planning_schema_latest, PLANNING_SCHEMA_EVENT_KIND
from agentos.ids import ulid
from agentos.mission import PLANNING_INELIGIBLE_ENGINES
from agentos.oracle.planner import Planner
from .database import StorageError, skip_when_busy, writer_snapshot
from .graph import EventFolds, GraphStore
from .delivery_attempts import epoch
from .jobs import JobStore
from .planning_worker import PlanningWorker

KIND = "planning_schema_probe"
_OUTCOMES = EventFolds()


def latest(tx):
    """Each engine's newest recorded planning-schema outcome.

    Every tick asked this once per engine, streaming every outcome Event each
    time (1.24 M scans and 116 M rows in 43 h, 2026-10-08). Outcomes are
    recorded rarely, so the fold is reused until one is appended.
    """
    return _OUTCOMES.read(tx, PLANNING_SCHEMA_EVENT_KIND, "latest",
                          lambda: _planning_schema_latest(tx.iter_events(kind=PLANNING_SCHEMA_EVENT_KIND)))


def eligible(engine, observation, capability):
    flags = capability.get("eligibility") or {}
    return (engine not in PLANNING_INELIGIBLE_ENGINES
            and int(observation.get("consecutive_failures") or 0) >= 2
            and bool(flags.get("selectable")) and not bool(flags.get("planning")))


def owed(tx, persistence, engine, now, capability):
    """``(observation, prior job)`` when a new probe is due, else None."""
    from agentos.service import _PLANNING_SCHEMA_RECOVERY_INTERVAL_SECONDS
    if epoch(tx)["epoch"] != persistence.registry.epoch:
        raise StorageError("storage.planning_probe_worker_fenced")
    observation = latest(tx).get(engine) or {}
    if not eligible(engine, observation, capability):
        return None
    prior = tx.conn.execute("SELECT id,status,meta FROM job_current WHERE workspace_id=%s AND project_id=%s "
        "AND kind=%s AND meta->>'engine'=%s ORDER BY source_position DESC LIMIT 1",
        (tx.scope.workspace, tx.project, KIND, engine)).fetchone()
    if prior and prior["status"] != "done":
        # Running, expired/uncertain and restored errors need disposition,
        # not an automatic new probe that hides the unresolved attempt.
        return None
    last = max(float(observation.get("observed_at") or 0), float(prior["meta"]["requested_at"]) if prior else 0)
    if now - last < _PLANNING_SCHEMA_RECOVERY_INTERVAL_SECONDS:
        return None
    return observation, prior


def admit(persistence, service, engine, now, capability):
    if not math.isfinite(now):
        raise ValueError("storage.planning_probe_clock_invalid")
    graph = service.graph
    # Nearly every tick finds no probe due. Decide that under a snapshot so
    # the tick never queues for the workspace commit-order lock.
    with writer_snapshot(graph.database, graph.scope, graph.project) as conn:
        if owed(GraphStore(conn, graph.scope, graph.project, project_only=True),
                persistence, engine, now, capability) is None:
            return None
    with graph.transaction() as tx:
        found = owed(tx, persistence, engine, now, capability)
        if found is None:
            return None
        observation = found[0]
        if persistence.blobs is None:
            raise StorageError("storage.planning_probe_blobs_required")
        jobs, identity = JobStore(graph.database, persistence.blobs), ulid()
        request = {"engine": engine, "schema_event_id": observation["event_id"]}
        jobs.accept_locked(tx.conn, tx.scope, tx.project, job_id=identity, kind=KIND, request=request,
            meta={"engine": engine, "requested_at": now, "host": str(persistence.registry.host), "epoch": persistence.registry.epoch})
        claim = jobs.claim_locked(tx.conn, tx.scope, tx.project, job_id=identity, expected_version=0)
        return identity, claim


def run(persistence, service, identity, claim):
    def probe(bound, request, _job_id, _stream):
        engine = request["engine"]
        capability = service.engine_capabilities().get(engine) or {}
        with bound.transaction() as tx:
            observation = latest(tx).get(engine) or {}
        if (engine not in service.transports or observation.get("event_id") != request["schema_event_id"]
                or not eligible(engine, observation, capability)):
            return {"engine": engine, "skipped": True, "reason": "eligibility_changed"}
        try:
            Planner(bound, {engine: service.transports[engine]}).probe_planning_schema(engine)
        except Exception as exc:
            if getattr(exc, "code", None) != "oracle.reply_schema_invalid":
                raise
            # A completed negative capability observation is different from
            # a transport failure whose provider outcome is unknown.
            return {"engine": engine, "passed": False, "error_code": "oracle.reply_schema_invalid"}
        return {"engine": engine, "passed": True}

    graph = service.graph
    worker = PlanningWorker(graph.database, persistence.blobs, graph.scope, graph.project,
        handlers={KIND: probe}, stream_root=service.state_root / "planning-probe-streams")
    return worker.run_claimed(identity, claim)


def schedule(persistence, service, now, capabilities):
    engines = sorted(service.transports)
    if not engines:
        return []
    graph = service.graph
    # One snapshot per tick finds the engines that could owe a probe (nearly
    # always none); admission below re-checks each one in full.
    with writer_snapshot(graph.database, graph.scope, graph.project) as conn:
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        if epoch(tx)["epoch"] != persistence.registry.epoch:
            raise StorageError("storage.planning_probe_worker_fenced")
        table = latest(tx)
    launched = []
    for engine in engines:
        if not eligible(engine, table.get(engine) or {}, capabilities.get(engine) or {}):
            continue
        accepted = None
        # A busy commit-order lock skips this engine until the next tick.
        with skip_when_busy():
            accepted = admit(persistence, service, engine, now, capabilities.get(engine) or {})
        if accepted is None:
            continue
        identity, claim = accepted
        def work(identity=identity, claim=claim):
            try:
                run(persistence, service, identity, claim)
            except Exception:
                # The job worker retains failure evidence. No implicit retry.
                pass
        Thread(target=work, name=f"agentos-schema-probe-{identity}", daemon=True).start()
        launched.append(engine)
    return launched
