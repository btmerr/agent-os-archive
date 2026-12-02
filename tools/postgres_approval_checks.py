"""Actual service approval checks against a disposable Git repository."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from agentos.mission import MissionError
from agentos.service import MissionService, ServiceError
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.identity import IdentityAdmin
from agentos.workflow import WorkflowError
from tests.factories import ScriptedOracleTransport
from tests.support import git
from tests.test_planning_interview import proposal
from tools.postgres_core_proof import rejected


def exercise_approval(service, reading, root, *, admin):
    import psycopg
    repository = root / "approval-repo"
    (repository / "tests").mkdir(parents=True)
    (repository / "app.py").write_text("def admin_help():\n    return 'Admin help'\n")
    (repository / "tests/__init__.py").write_text("")
    (repository / "tests/test_admin.py").write_text(
        "import unittest\nfrom app import admin_help\nclass AdminTest(unittest.TestCase):\n"
        "    def test_help(self):\n        self.assertEqual(admin_help(), 'Admin help')\n")
    git(repository, "init", "-q", "-b", "main")
    git(repository, "add", "-A")
    git(repository, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "seed")
    parsed = proposal()
    parsed["mission"]["writable_paths"] = ["app.py"]
    parsed["mission"]["verification_commands"] = [["python3", "-m", "unittest", "tests.test_admin", "-v"]]
    graph = service.graph
    transport = ScriptedOracleTransport([parsed])
    public = MissionService(graph, state_root=root, oracle_transports={"stub": transport}, engines={"stub": object()},
        persistence=PostgresServicePersistence(graph, host=service.registry.host, notification_channels=[]))
    # Other proof cases deliberately recorded schema failures for this engine.
    from agentos.engine_health import record_planning_schema_event
    record_planning_schema_event(graph, "stub", passed=True)
    view = public.new_idea(idea_text="Add offline admin help", repo_root=str(repository), engine="stub")
    mission = graph.require(view["mission_id"])
    IdentityAdmin(admin).bind_checkout(graph.scope.workspace, service.registry.host, mission.payload["repository"]["root"], graph.project)
    base = mission.payload["repository"]["base_commit"]
    def approve(digest=view["mission_digest"], base_commit=base):
        return public.approve(mission_id=mission.id, digest=digest, base_commit=base_commit)
    before = graph.mutation_token()
    rejected(MissionError, lambda: approve(digest="wrong"))
    rejected(MissionError, lambda: approve(base_commit="wrong"))
    assert graph.mutation_token() == before
    with patch("agentos.brain_delegation.preflight_verification", return_value=[
            {"code": "fixture_preflight_block", "severity": "blocking", "message": "fixture preflight refusal"}]):
        rejected(ServiceError, approve)
    assert graph.mutation_token() == before
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.approve(
        mission_id=mission.id, digest=view["mission_digest"], base_commit=base))
    assert graph.mutation_token() == before
    with patch("agentos.storage.workflow.append", side_effect=RuntimeError("approval journal unavailable")):
        rejected(RuntimeError, approve)
    assert graph.mutation_token() == before
    assert public._cursor(mission.id).state == "SPEC_READY"
    assert graph.neighbors(view["decision_id"], edge_type="answers", direction="in") == []
    def race():
        try:
            return approve()
        except (WorkflowError, ServiceError):
            return None
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: race(), range(2)))
    assert len([result for result in results if result]) == 1
    approved = next(result for result in results if result)
    assert approved["admission"]["status"] == "immediate", approved["admission"]
    assert public._cursor(mission.id).state == "APPROVED"
    answers = graph.neighbors(view["decision_id"], edge_type="answers", direction="in")
    assert len(answers) == 1 and answers[0][1].payload["digest"] == view["mission_digest"]
    assert len(graph.produced_events(mission.id, kind="workflow.transition")) == 1
    assert graph.memory_for_source(view["decision_id"], kind="decision") is not None
    assert not graph.neighbors(mission.id, edge_type="executed_as", direction="out")
    before = graph.mutation_token()
    for caller in (public, reading):
        inspected = caller.show(mission.id)
        assert inspected["state"] == "APPROVED"
    assert graph.mutation_token() == before
    old_engine_slots, old_repo_slots = public.engine_slots, public.repo_slots
    try:
        public.engine_slots, public.repo_slots = {"stub": 3}, {"default": 4}
        preview = public._admission_assessment(mission.id, dict(mission.payload), "stub", persist=False)
        assert preview.evidence_payload["engine_caps"] == {"stub": 3}, (preview.blocker, preview.evidence_payload)
        assert preview.evidence_payload["repository_cap"] == 4
        assert preview.evidence_payload["repository_occupancy"] == 0
        assert preview.evidence_payload["eligible_placements"] == [{"engine": "stub", "host": "local"}]
        assert preview.blocker is None
    finally:
        public.engine_slots, public.repo_slots = old_engine_slots, old_repo_slots
    assert graph.mutation_token() == before
    assert public.notifier.close() == []
    return dict(mission.payload)
