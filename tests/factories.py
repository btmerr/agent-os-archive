"""Shared test fixture factories.

The suites rebuilt the same temporary-state-root + graph fixture (and the
service and transport doubles around it) file by file, and every copy
counted against the structure ratchet's near-clone measure. This module is
the canonical home for those shapes. tests/ sits on the lane PYTHONPATH
(``agentos.runner.verify.lane_pythonpath_entries``), so test modules import
it as ``from factories import NativeGraphCase``.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from agentos.oracle.transport import OracleTurn
from agentos.runner.remote import RemoteHost
from agentos.service import MissionService
from tests.native_case import NativeCase


class NativeGraphCase(NativeCase):
    """The graph helpers on a disposable PostgreSQL workspace and state root."""

    def setUp(self):
        super().setUp()
        parent = os.environ.get("AGENTOS_STATE_ROOT")
        if parent:
            # The release gate names a state root it has not created yet.
            Path(parent).mkdir(parents=True, exist_ok=True, mode=0o700)
        self.tmp = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def configure_native_state(self, root=None):
        """Let implicit graph opens resolve this disposable project privately."""
        from unittest import mock

        root = Path(root or self.root).resolve()
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        root.chmod(0o700)
        dsn = root / "runtime.dsn"
        dsn.write_text(self.runtime_dsn, encoding="utf-8")
        dsn.chmod(0o600)
        config = {"version": 1, "workspace": str(self.scope.workspace),
                  "principal": str(self.scope.principal), "project": str(self.project),
                  "host": str(self.identities.host(self.scope.workspace, "native graph fixture")),
                  "dsn_file": str(dsn), "blobs_dir": str(root / "blobs")}
        marker = root / "postgres.json"
        marker.write_text(json.dumps(config), encoding="utf-8")
        marker.chmod(0o600)
        self.enterContext(mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(root)}))
        os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
        return root

    def make_service(self, **overrides):
        from agentos.storage.blobs import BlobStore
        from agentos.storage.service import PostgresServicePersistence

        persistence = PostgresServicePersistence(
            self.graph, blobs=BlobStore(self.root / "blobs"),
            host=self.identities.host(self.scope.workspace, "native graph fixture"),
            notification_channels=[])
        self.addCleanup(persistence.notifier.close)
        return make_service(self.graph, self.root / "state",
                            persistence=persistence, **overrides)

    def make_idea_queue(self, *, mission_row, recovery_check=None):
        """Keep mission-state doubles while using native transactions and job facts."""
        from unittest import mock
        from agentos.idea_queue import IdeaQueue
        from agentos.storage import ideas

        queue = IdeaQueue(self.graph, mission_row=mission_row, recovery_check=recovery_check)
        queue._retirement_transaction = self.graph.transaction
        self.graph._idea_recovery_check = lambda identity: queue._recovery_check(identity)

        def active_job(ids, **options):
            with self.graph.transaction() as tx:
                return ideas.active_job(tx, ids, **options)

        queue.active_planning_job_for = active_job
        settlement_queue = ideas.settlement_queue

        def with_mission_rows(tx, recovery_check=None):
            native = settlement_queue(tx, recovery_check)
            native._mission_row = mission_row
            return native

        self.enterContext(mock.patch.object(ideas, "settlement_queue", side_effect=with_mission_rows))
        return queue

    def insert_mission_row(self, mission_id, state):
        if state not in {"SPEC_READY", "APPROVED"}:
            raise ValueError(f"unsupported fixture mission state: {state}")
        self.workflow.create(self.graph.scope, self.graph.project,
                             mission_id=mission_id, goal="fixture mission", key=mission_id)
        if state == "APPROVED":
            self.transition_event_row(mission_id, state, "approve")

    def settle_planning_job(self, job_id, mission_id, *, status="done", idea_id=None):
        from agentos.storage.blobs import BlobStore
        from agentos.storage.jobs import JobStore

        if status not in {"done", "queued"}:
            raise ValueError(f"unsupported fixture job status: {status}")
        jobs = JobStore(self.database, BlobStore(self.root / "blobs"))
        jobs.accept(self.graph.scope, self.graph.project, job_id=job_id,
                    kind="plan_queued_idea", request={"idea_id": idea_id} if idea_id else {})
        if status == "queued":
            return
        claim = jobs.claim(self.graph.scope, self.graph.project, job_id, expected_version=0)
        jobs.finish(self.graph.scope, self.graph.project, job_id, claim["token"],
                    result={"state": "SPEC_READY", "mission_id": mission_id})

    def transition_event_row(self, mission_id, state, trigger):
        from agentos.workflow import COMMAND, ObservedEvent, WorkflowCommand, trigger_kind

        current = self.workflow.get(self.graph.scope, self.graph.project, mission_id)
        request = WorkflowCommand if trigger_kind(trigger) == COMMAND else ObservedEvent
        applied = self.workflow.apply(self.graph.scope, self.graph.project, request(
            mission_id=mission_id, to_state=state, trigger=trigger,
            expected_version=current["version"]), key=f"{mission_id}:{current['version']}")
        event = self.graph.require(applied["event_id"])
        return {
            "epoch": 1,  # A disposable native workspace has no imported epochs.
            "event_id": applied["event_id"], "mission_id": applied["mission_id"],
            "event_kind": event.payload["kind"], "state": applied["state"],
            "trigger": applied["trigger"], "created_at": applied["at"],
            "payload_json": json.dumps(dict(event.payload)),
        }


def make_service(graph, state_root, **overrides) -> MissionService:
    """A MissionService with the suite's standard empty collaborators."""
    kwargs = {"oracle_transports": {}, "engines": {}}
    kwargs.update(overrides)
    return MissionService(graph, state_root=Path(state_root), **kwargs)


class InMemoryRemoteTransport:
    """A network-free remote transport for constructed service fixtures."""

    def probe(self, host: RemoteHost) -> dict:
        return {"reachable": True, "host": host.name}


@dataclass(frozen=True)
class ApplicationContext:
    """The real application graph and collaborators owned by a test."""

    graph: Any
    state_root: Path
    engines: dict[str, Any]
    oracle_transports: dict[str, Any]
    remote_transport: Any
    service: MissionService


def make_application_context(
    graph: Any,
    state_root: Path | str,
    *,
    engines: dict[str, Any] | None = None,
    oracle_transports: dict[str, Any] | None = None,
    remote_transport: Any | None = None,
    remote_hosts: Iterable[RemoteHost] = (),
    **service_overrides,
) -> ApplicationContext:
    """Build a real MissionService from network-free, in-memory test inputs."""
    root = Path(state_root)
    configured_engines = dict(engines or {})
    configured_transports = dict(oracle_transports or {})
    configured_remote_transport = (
        remote_transport
        if remote_transport is not None
        else InMemoryRemoteTransport()
    )
    hosts = tuple(remote_hosts)
    if hosts:
        (root / "hosts.json").write_text(
            json.dumps({"hosts": [host.to_dict() for host in hosts]}),
            encoding="utf-8",
        )
    service = MissionService(
        graph,
        state_root=root,
        oracle_transports=configured_transports,
        engines=configured_engines,
        remote_transport=configured_remote_transport,
        **service_overrides,
    )
    return ApplicationContext(
        graph=graph,
        state_root=root,
        engines=configured_engines,
        oracle_transports=configured_transports,
        remote_transport=configured_remote_transport,
        service=service,
    )


def insert_mission_row(graph, mission_id, state, *, run_id=None,
                       updated_at="now") -> None:
    """One row in the missions projection table, the way suites seed it."""
    with graph.operational() as conn:
        conn.execute(
            "INSERT INTO missions(mission_id,state,run_id,updated_at) "
            "VALUES(?,?,?,?)",
            (mission_id, state, run_id, updated_at),
        )


class ScriptedOracleTransport:
    """An OracleTransport double that replays queued JSON turns in order.

    Records every prompt, workdir, and kwargs dict so assertions can reach
    whichever slice they care about. One canonical shape for the previous
    per-suite ScriptedTransport variants.
    """

    engine_id = "stub"

    def __init__(self, turns):
        self.turns = list(turns)
        self.prompts: list[str] = []
        self.workdirs: list[Path] = []
        self.calls: list[dict] = []

    def run_turn(self, *, prompt="", workdir=None, **kwargs) -> OracleTurn:
        self.prompts.append(prompt)
        if workdir is not None:
            self.workdirs.append(Path(workdir))
        self.calls.append(dict(kwargs))
        value = self.turns.pop(0)
        if isinstance(value, BaseException):
            raise value
        return OracleTurn("stub", "thread-1", json.dumps(with_requirements(value)), 7, "")


def with_requirements(turn):
    """A scripted proposal as a compliant planner sends it: a proposal that
    names no requirements records its goal as the one requirement its
    mission covers. Suites about requirement tracking script them."""
    if not isinstance(turn, dict) or turn.get("kind") != "proposal" or turn.get("requirements"):
        return turn
    mission = turn.get("mission")
    # An empty mission stays empty: the planner refuses it as an empty proposal.
    if not isinstance(mission, dict) or not mission:
        return turn
    goal = str(mission.get("goal") or "the requested outcome").strip() or "the requested outcome"
    return {**turn, "requirements": [{"id": "R1", "text": goal[:200]}],
            "mission": {**mission, "covers": mission.get("covers") or ["R1"]}}


def transition_event_row(mid, seq, state, trigger, *, prior="RUNNING",
                         input_kind="command", blocked=None, epoch=1):
    """One mart-shaped workflow.transition row, the way analytics and
    failure-index suites seed mission histories."""
    return {
        "epoch": epoch, "event_id": f"e-{mid}-{seq:03d}", "mission_id": mid,
        "event_kind": "workflow.transition", "state": state,
        "trigger": trigger,
        "created_at": f"2026-08-20T01:{seq:02d}:00Z",
        "payload_json": json.dumps({
            "kind": "workflow.transition", "state": state,
            "prior_state": prior, "trigger": trigger,
            "input_kind": input_kind, "blocked": blocked,
        }),
    }


def settle_planning_job(graph, job_id, mission_id, *, status="done",
                        idea_id=None):
    """Record one durable ``plan_queued_idea`` job (for ``idea_id`` when
    given) whose stored planner view names ``mission_id``; ``status`` other
    than ``done`` leaves it unsettled."""
    import json
    from agentos.oracle.jobs import _DDL
    with graph.transaction():
        db = graph.operational()
        for statement in filter(str.strip, _DDL.split(";")):
            db.execute(statement)
        db.execute(
            "INSERT INTO planning_jobs (job_id, kind, request_json, meta_json, "
            "accepted_at, result_json, current_attempt) "
            "VALUES (?, 'plan_queued_idea', ?, '{}', 0, ?, 1)",
            (job_id, json.dumps({"idea_id": idea_id} if idea_id else {}),
             json.dumps({"state": "SPEC_READY", "mission_id": mission_id})))
        db.execute(
            "INSERT INTO planning_job_attempts (job_id, attempt, status) "
            "VALUES (?, 1, ?)", (job_id, status))
