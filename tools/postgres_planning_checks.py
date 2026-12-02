"""Behavioral checks shared by the disposable native service proof."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch

from agentos.oracle.planner import Planner
from agentos.storage.conversations import ConversationStore
from agentos.storage.database import StorageError
from agentos.storage.planning import _check_revision
from tools.postgres_core_proof import rejected


def proposal(graph, root, *, parent=None):
    from tests.test_planner_graph_integrity import mission_payload

    conversation = graph.put_node("Conversation", {"turns": [], "engine": "codex",
        "repository": {"root": root, "base_branch": "main", "base_commit": "abc123", "slug": None},
        "available_execution_engines": ["codex"]}, {"creator": "fixture"})
    if parent:
        graph.put_edge(conversation.id, parent, "supersedes")
    return Planner(graph, {}, {"codex"})._advance(conversation,
        {"kind": "proposal", "text": "Ready", "mission": mission_payload()}, idea=None)


def exercise_planning(service, reading, other):
    import psycopg

    graph = service.graph
    bindings = ConversationStore(graph.database)
    with TemporaryDirectory(prefix="aos-native-planning-") as root:
        view = proposal(graph, root)
        conversation = view["conversation_id"]
        with ThreadPoolExecutor(max_workers=2) as workers:
            list(workers.map(lambda _: service._absorb_planner_view(dict(view)), range(2)))
        row = service._mission_row(view["mission_id"])
        assert row["state"] == "SPEC_READY" and row["workflow_version"] == 0
        assert row["conversation_id"] == conversation and row["decision_id"] == view["decision_id"]
        binding = bindings.get(graph.scope, graph.project, conversation)
        assert binding["version"] == 0 and binding["mission_id"] == view["mission_id"]
        rejected(psycopg.errors.InsufficientPrivilege, lambda: reading._absorb_planner_view(dict(view)))
        rejected(StorageError, lambda: other.absorb_planner_view(conversation, view, "unused"))
        service._command(view["mission_id"], "APPROVED", trigger="approve", actor="fixture")
        service._absorb_planner_view(dict(view))
        assert service.reducer.current(view["mission_id"]) == ("APPROVED", 1)
        assert bindings.get(graph.scope, graph.project, conversation) == binding
        revised = proposal(graph, root, parent=conversation)
        service._absorb_planner_view(dict(revised))
        latest = bindings.get(graph.scope, graph.project, conversation)
        assert latest["version"] == 1 and latest["revision_id"] == revised["conversation_id"]
        rejected(StorageError, lambda: service._absorb_planner_view(dict(view)))
        branch = proposal(graph, root, parent=conversation)
        rejected(StorageError, lambda: service._absorb_planner_view(dict(branch)))
        assert bindings.get(graph.scope, graph.project, conversation) == latest
        assert service.reducer.current(view["mission_id"]) == ("APPROVED", 1)
        exercise_failed_adoption(service, root, bindings)
        exercise_incremental_planning(service, root, bindings)
        exercise_planning_reads(service, other, Path(root))


def exercise_failed_adoption(service, root, bindings):
    graph = service.graph
    view = proposal(graph, root)
    missing_link = graph.put_node("Decision", {}, {"creator": "fixture"})
    before = graph.mutation_token()
    rejected(StorageError, lambda: service._absorb_planner_view({**view, "decision_id": missing_link.id}))
    assert graph.mutation_token() == before
    assert bindings.get(graph.scope, graph.project, view["conversation_id"]) is None
    assert graph.mission_rows(mission_id=view["mission_id"]) == []
    with patch("agentos.storage.workflow.append", side_effect=RuntimeError("creation journal unavailable")):
        rejected(RuntimeError, lambda: service._absorb_planner_view(dict(view)))
    assert graph.mutation_token() == before
    assert bindings.get(graph.scope, graph.project, view["conversation_id"]) is None
    assert graph.mission_rows(mission_id=view["mission_id"]) == []
    service._absorb_planner_view(dict(view))
    replacement = proposal(graph, root, parent=view["conversation_id"])
    service._absorb_planner_view(dict(replacement))
    assert service.reducer.current(view["mission_id"]) == ("CANCELLED", 1)
    answers = graph.neighbors(view["decision_id"], edge_type="answers", direction="in")
    assert len(answers) == 1 and answers[0][1].payload["choice"] == "withdrawn"
    assert graph.neighbors(replacement["mission_id"], edge_type="supersedes")[0][1].id == view["mission_id"]


def exercise_incremental_planning(service, root, bindings):
    graph = service.graph
    view = proposal(graph, root)
    conversation = view["conversation_id"]
    service._absorb_planner_view({"conversation_id": conversation})
    service._absorb_planner_view(dict(view))
    assert bindings.get(graph.scope, graph.project, conversation)["version"] == 1
    before = graph.mutation_token()
    rejected(StorageError, lambda: service._absorb_planner_view({"conversation_id": conversation}))
    rejected(StorageError, lambda: graph.absorb_planner_view("wrong-root", view, "unused"))
    assert graph.mutation_token() == before
    rejected(StorageError, lambda: _check_revision({"revision_id": None, "mission_id": view["mission_id"]},
                                                   conversation, view["mission_id"], {conversation}))
    conflicting = graph.put_node("Mission", {"goal": "conflicting proposal"}, {"creator": "fixture"})
    graph.put_edge(conversation, conflicting.id, "proposes")
    before = graph.mutation_token()
    rejected(StorageError, lambda: service._absorb_planner_view({"conversation_id": conversation, "mission_id": conflicting.id}))
    assert graph.mutation_token() == before


def exercise_planning_reads(service, other, root):
    from agentos.oracle.planner import memory_context_selection
    from tests.factories import ScriptedOracleTransport
    from tests.test_planning_interview import proposal as oracle_proposal
    from tests.support import git

    graph = service.graph
    root = root.resolve()
    for relative in ("docs/COST_MODEL.md", "agentos/routing.py", "agentos/oracle/planner.py"):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "seed")
    memory = {"scope": {"repo_root": str(root)}, "kind": "failure", "statement": "preserve the admin command test", "source": {}}
    old = graph.put_node("Memory", {**memory, "statement": "stale instruction"}, {"creator": "agentos"})
    trusted = graph.put_node("Memory", memory, {"creator": "agentos"})
    graph.put_edge(trusted.id, old.id, "supersedes")
    graph.put_node("Memory", {**memory, "statement": "untrusted instruction"}, {"creator": "untrusted"})
    other.put_node("Memory", {**memory, "statement": "private instruction"}, {"creator": "agentos"})
    selected = memory_context_selection(graph, {"root": str(root)})
    assert selected["memory_ids"] == [trusted.id] and selected["candidate_count"] == 3
    transport = ScriptedOracleTransport([oracle_proposal()])
    planner = Planner(graph, {"stub": transport}, {"stub"})
    view = planner.start(idea_text="Add the offline admin command", repo_root=str(root), engine="stub", planning_job_id="native-scripted-job")
    assert len(transport.calls) == 1 and view["state"] == "SPEC_READY"
    assert memory["statement"] in transport.prompts[0]
    assert "private instruction" not in transport.prompts[0] and "untrusted instruction" not in transport.prompts[0]
    service._absorb_planner_view(dict(view))
    recovered = planner.completed_job("native-scripted-job")
    assert recovered["mission_id"] == view["mission_id"] and recovered["decision_id"] == view["decision_id"]
    assert planner.start(idea_text="retry", repo_root=str(root), engine="stub", planning_job_id="native-scripted-job")["mission_id"] == view["mission_id"]
    assert len(transport.calls) == 1
    assert Planner(other, {}, set()).completed_job("native-scripted-job") is None
    service._command(view["mission_id"], "APPROVED", trigger="approve", actor="fixture")
    competing = planner._competing_work_context({"root": str(root)})
    assert view["mission_id"] in competing and "service-mission" not in competing
    assert view["mission_id"] not in planner._competing_work_context({"root": str(root)}, limit=0)
    assert graph.mission_rows(mission_ids=[view["mission_id"]], limit=1)[0]["state"] == "APPROVED"
    assert other.mission_rows(mission_ids=[view["mission_id"]], limit=1) == []
    transport.turns.append({"kind": "message", "text": "1. Should the command include a help flag?", "sense": None, "mission": None})
    reply = planner.reply(conversation_id=view["conversation_id"], user_message="Add help for the command", planning_job_id="native-scripted-reply")
    assert reply["state"] == "PLANNING" and len(transport.calls) == 2
    service._absorb_planner_view(dict(reply))
    assert planner.completed_job("native-scripted-reply")["conversation_id"] == reply["conversation_id"]
    exercise_schema_streak(graph, other)
    exercise_public_planning(service, root)


def exercise_public_planning(service, root):
    import time
    from agentos.service import MissionService
    from agentos.storage.service import PostgresServicePersistence
    from agentos.engine_health import record_canary_event, clear_canary_cache, record_planning_schema_event
    from tests.factories import ScriptedOracleTransport
    from tests.test_planning_interview import proposal as oracle_proposal

    graph = service.graph
    transport = ScriptedOracleTransport([oracle_proposal()])
    public = MissionService(graph, state_root=root, oracle_transports={"stub": transport}, engines={"stub": object()},
        persistence=PostgresServicePersistence(graph, host=service.registry.host, notification_channels=[]))
    result = public.new_idea(idea_text="Add the offline admin command", repo_root=str(root), engine="stub")
    assert result["state"] == "SPEC_READY" and public.mission_status(result["mission_id"])["state"] == "SPEC_READY"
    review_context_fixture(public, result, root)
    transport.turns.append({"kind": "message", "text": "1. Should this include command help?", "sense": None, "mission": None})
    reply = public.reply(conversation_id=result["conversation_id"], message="Add a help flag")
    assert reply["state"] == "PLANNING" and reply["conversation_id"] != result["conversation_id"]
    assert "fixture review finding" in transport.prompts[-1]
    record_canary_event(graph, {"engine": "codex", "passed": True, "latency_ms": 1, "observed_at": time.time()})
    clear_canary_cache(graph)
    assert public.engine_capabilities()["codex"]["canary"]["state"] == "passed"
    record_planning_schema_event(graph, "stub", passed=False)
    record_planning_schema_event(graph, "stub", passed=False)
    assert not public.engine_capabilities()["stub"]["eligibility"]["planning"]
    assert len(transport.calls) == 2
    assert public.notifier.close() == []


def review_context_fixture(service, view, root):
    from tests.support import git

    graph = service.graph
    mission = view["mission_id"]
    run = graph.put_node("Run", {"engine": "stub"}, {"creator": "fixture"})
    evidence = graph.put_node("Evidence", {"head_commit": git(root, "rev-parse", "HEAD")}, {"creator": "fixture"})
    graph.put_edge(run.id, evidence.id, "produced")
    service._command(mission, "APPROVED", trigger="approve", actor="fixture")
    service._observe(mission, "RUNNING", trigger="launch", run_id=run.id)
    service._observe(mission, "VERIFYING", trigger="verify_begin")
    service._observe(mission, "REVIEWING", trigger="review_begin")
    service._observe(mission, "FAILED", trigger="overseer_blocked", blocked="overseer blocked: fixture review finding")
    rows = graph.mission_rows(review_blocked=True, limit=25)
    assert [row["mission_id"] for row in rows] == [mission]
    assert "fixture review finding" in service._review_blocked_recovery_context(view["conversation_id"])


def exercise_schema_streak(graph, other):
    from agentos.engine_health import record_planning_schema_event, clear_planning_schema_cache, cached_planning_schema_table

    record_planning_schema_event(graph, "second", passed=False)
    clear_planning_schema_cache(graph)
    with ThreadPoolExecutor(max_workers=4) as workers:
        rows = list(workers.map(lambda _: record_planning_schema_event(graph, "racing", passed=False)[1], range(4)))
    assert sorted(row["consecutive_failures"] for row in rows) == [1, 2, 3, 4]
    assert cached_planning_schema_table(graph)["second"]["consecutive_failures"] == 1
    assert cached_planning_schema_table(graph)["racing"]["consecutive_failures"] == 4
    record_planning_schema_event(graph, "racing", passed=True)
    assert record_planning_schema_event(graph, "racing", passed=False)[1]["consecutive_failures"] == 1
    assert "racing" not in cached_planning_schema_table(other)
    before = graph.mutation_token()
    with patch("agentos.storage.graph.append", side_effect=RuntimeError("schema event journal unavailable")):
        rejected(RuntimeError, lambda: record_planning_schema_event(graph, "racing", passed=False))
    assert graph.mutation_token() == before
    assert cached_planning_schema_table(graph)["racing"]["consecutive_failures"] == 1


def exercise_attempt(service, reading, root):
    import time
    import psycopg
    from uuid import uuid4
    from agentos.storage.blobs import BlobStore
    from agentos.storage.jobs import JobStore
    from agentos.storage.planning_attempt import PlanningAttempt
    from agentos.storage.service import PostgresServicePersistence
    from agentos.service import MissionService

    graph = service.graph
    blobs = BlobStore(root / "bodies")
    jobs = JobStore(graph.database, blobs)
    jobs.accept(graph.scope, graph.project, job_id="bound-attempt", kind="planning", request={})
    claimed = jobs.claim(graph.scope, graph.project, "bound-attempt", expected_version=0)
    attempt = PlanningAttempt(graph.database, blobs, graph.scope, graph.project, "bound-attempt", claimed["token"])
    bound = attempt.graph()
    planner = Planner(bound, {}, set())
    assert planner._claim_planning_retry("bound-attempt", "fixture", {"reason": "fixture"})
    assert not planner._claim_planning_retry("bound-attempt", "fixture", {"reason": "duplicate"})
    rejected(StorageError, lambda: planner._claim_planning_retry("another-job", "fixture", {}))
    rejected(StorageError, lambda: jobs.renew(graph.scope, graph.project, "bound-attempt", uuid4()))
    rejected(psycopg.errors.InsufficientPrivilege, lambda: jobs.renew(reading.graph.scope, graph.project, "bound-attempt", claimed["token"]))
    before = jobs.get(graph.scope, graph.project, "bound-attempt")
    with patch("agentos.storage.jobs.record", side_effect=RuntimeError("renewal journal unavailable")) as recorder:
        renewed = attempt.renew()
        recorder.assert_not_called()
    assert renewed["version"] == before["version"] + 1
    assert renewed["current_attempt"] == claimed["attempt"]
    assert renewed["source_position"] == before["source_position"]
    current = jobs.get(graph.scope, graph.project, "bound-attempt")
    assert current["claim_token"] == claimed["token"]
    assert current["current_attempt"] == renewed["current_attempt"]
    assert current["source_position"] == renewed["source_position"]
    assert (current["version"], current["lease_until"]) == (renewed["version"], renewed["lease_until"])
    transaction = graph.database.transaction
    uncommitted_versions = []

    @contextmanager
    def fail_after_lease_update(*args, **kwargs):
        with transaction(*args, **kwargs) as conn:
            yield conn
            updated = conn.execute("SELECT version,lease_until,claim_token,current_attempt,source_position "
                "FROM jobs WHERE workspace_id=%s AND project_id=%s AND id=%s",
                (graph.scope.workspace, graph.project, "bound-attempt")).fetchone()
            assert updated["version"] == current["version"] + 1
            assert updated["lease_until"] != current["lease_until"]
            assert all(updated[key] == current[key] for key in ("claim_token", "current_attempt", "source_position"))
            uncommitted_versions.append(updated["version"])
            raise RuntimeError("renewal transaction failed before commit")

    with patch.object(graph.database, "transaction", fail_after_lease_update):
        rejected(RuntimeError, attempt.renew)
    assert uncommitted_versions == [current["version"] + 1]
    assert jobs.get(graph.scope, graph.project, "bound-attempt") == current
    active_service = MissionService(bound, state_root=root, oracle_transports={}, engines={},
        persistence=PostgresServicePersistence(bound, host=service.registry.host, notification_channels=[]))
    view = proposal(bound, str(root))
    active_service._absorb_planner_view(dict(view))
    assert active_service._cursor(view["mission_id"]).state == "SPEC_READY"
    attempt.renew(lease_seconds=1)
    before_graph = graph.mutation_token()
    def expires_during_write():
        with bound.transaction() as tx:
            tx.put_node("Event", {"kind": "must-rollback"}, {"creator": "fixture"})
            time.sleep(1.1)
    rejected(StorageError, expires_during_write)
    assert graph.mutation_token() == before_graph
    rejected(StorageError, attempt.renew)
    rejected(StorageError, bound.last_verified_integrity)
    rejected(StorageError, lambda: active_service._command(view["mission_id"], "APPROVED", trigger="approve"))
    rejected(StorageError, lambda: active_service._absorb_planner_view(dict(view)))
    assert service._cursor(view["mission_id"]).state == "SPEC_READY"
    assert jobs.expire(graph.scope, graph.project) == 1
    expired = jobs.get(graph.scope, graph.project, "bound-attempt")
    rejected(StorageError, lambda: jobs.retry(graph.scope, graph.project, "bound-attempt", expected_version=expired["version"], reason="unsafe"))
    jobs.retry(graph.scope, graph.project, "bound-attempt", expected_version=expired["version"], reason="disposable proof",
               reconciliation={"safe_to_retry": True, "evidence": "No provider called in this fixture"})
    selected = jobs.get(graph.scope, graph.project, "bound-attempt")
    next_claim = jobs.claim(graph.scope, graph.project, "bound-attempt", expected_version=selected["version"])
    next_attempt = PlanningAttempt(graph.database, blobs, graph.scope, graph.project, "bound-attempt", next_claim["token"])
    assert not Planner(next_attempt.graph(), {}, set())._claim_planning_retry("bound-attempt", "fixture", {})
    rejected(StorageError, lambda: bound.put_node("Event", {}, {"creator": "fixture"}))
    jobs.finish(graph.scope, graph.project, "bound-attempt", next_claim["token"], result={"fixture": "done"})
    rejected(StorageError, next_attempt.renew)
    assert active_service.notifier.close() == []
