"""Graph-native queue, deferred planning, and Markdown cutover."""

import tempfile
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace

from agentos.backlog import cutover_text, import_backlog, parse_backlog
from agentos.graph import GraphError
from agentos.storage.project_graph import ProjectGraph
from agentos.idea_queue import IdeaQueue
from agentos.oracle.jobs import Jobs
from agentos.service import MissionService, ServiceError
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.test_service_loop import StubEngine, StubOracle, _git, proposal


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def claim_terminal_idea(graph, queue, text, repo, owner="sam"):
    original = queue.queue(text, repo, owner)
    head, _ = queue.resolve_lifecycle(original["id"])
    planning = graph.put_node(
        "Idea", {**dict(head.payload), "status": "planning"},
        {"creator": "agentos"})
    graph.put_edge(planning.id, head.id, "supersedes")
    mission = graph.put_node(
        "Mission", {"idea_id": original["id"], "goal": text},
        {"creator": "test"})
    conversation = graph.put_node(
        "Conversation", {"status": "done"}, {"creator": "test"})
    graph.put_edge(conversation.id, original["id"], "derived_from")
    graph.put_edge(conversation.id, mission.id, "proposes")
    return original, mission


class IdeaQueueFixture(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.mission_rows = {}
        self.queue = self.make_idea_queue(mission_row=self.mission_rows.get,
                                          recovery_check=lambda identity: True)


class IdeaQueueTest(IdeaQueueFixture):
    """Exercise the queue without constructing a service or any engines."""

    def test_revision_and_retirement_preserve_history(self):
        original = self.queue.queue("original", "/not/a/checkout", "sam")
        root, revision = self.queue.append_revision(
            original["id"], expected_digest=original["digest"],
            payload={**original["payload"], "text": "revised"}, actor="brian")
        self.assertEqual(root.id, original["id"])
        self.assertEqual(self.queue.raw_queued()[0]["id"], revision.id)
        retired = self.queue.retire(original["id"], "already delivered")
        self.assertEqual(retired["payload"]["text"], "revised")
        self.assertEqual(retired["payload"]["status"], "retired")
        self.assertEqual(self.queue.queued(), [])
        root, head, ids = self.queue.lifecycle(original["id"])
        self.assertEqual((root.id, head.id), (original["id"], retired["id"]))
        self.assertEqual(ids, {original["id"], revision.id, retired["id"]})
        self.assertEqual(self.graph.require(root.id).digest, original["digest"])
        self.assertTrue(self.graph.verify_integrity()["healthy"])

    def test_rejected_revisions_append_nothing(self):
        original = self.queue.queue("original", "/repo", "sam")
        _, revision = self.queue.append_revision(
            original["id"], expected_digest=original["digest"],
            payload={**original["payload"], "text": "first edit"})
        for digest, payload, code in (
            (original["digest"], original["payload"], "work.revision_conflict"),
            (revision.digest, {**revision.payload, "repository_root": "/other"},
             "work.repository_immutable"),
        ):
            with self.subTest(code=code):
                before = self.graph.mutation_token()
                with self.assertRaises(ServiceError) as raised:
                    self.queue.append_revision(
                        original["id"], expected_digest=digest, payload=payload)
                self.assertEqual(raised.exception.code, code)
                self.assertEqual(self.graph.mutation_token(), before)

    def test_invalid_planning_registry_blocks_retirement(self):
        idea = self.queue.queue("claimed", "/repo", "sam")
        self.settle_planning_job("job-without-attempts", None, status="queued",
                                 idea_id=idea["id"])
        # The native job store records an attempt with every accepted job, so
        # an unclaimed job is the uncertain claim retirement must not clear.
        self.assertEqual(self.queue.active_planning_job(idea["id"]),
                         {"id": "job-without-attempts", "status": "queued"})
        before = self.graph.mutation_token()
        with self.assertRaises(ServiceError) as raised:
            self.queue.retire(idea["id"], "must not clear an uncertain claim")
        self.assertEqual(raised.exception.code, "idea.planning_active")
        self.assertEqual(self.graph.mutation_token(), before)

    def test_plannability_uses_current_mission_state(self):
        idea = self.queue.queue("claimed", "/repo", "sam")
        conversation = self.graph.put_node("Conversation", {}, {"creator": "test"})
        mission = self.graph.put_node("Mission", {}, {"creator": "test"})
        self.graph.put_edge(conversation.id, idea["id"], "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        self.mission_rows[mission.id] = {"state": "RUNNING"}
        with self.assertRaises(ServiceError) as raised:
            self.queue.assert_plannable(idea["id"])
        self.assertEqual(raised.exception.code, "queued_idea.already_planned")
        self.mission_rows[mission.id] = {"state": "CANCELLED"}
        self.assertEqual(self.queue.assert_plannable(idea["id"]).id, idea["id"])


class DeliveryRequeueClaimTest(IdeaQueueFixture):
    """A recorded delivery ends the claim of turns that proposed nothing."""

    def _turn(self, idea_id):
        turn = self.graph.put_node("Conversation", {}, {"creator": "oracle"})
        self.graph.put_edge(turn.id, idea_id, "derived_from")
        return turn

    def test_turn_without_a_build_before_delivery_holds_no_claim(self):
        # 2026-11-10: a reply turn that proposed nothing stayed the newest
        # turn after a merge. The remaining scope could not be planned.
        idea = self.graph.put_node(
            "Idea", {"text": "two parts", "status": "planning"}, {"creator": "sam"})
        self._turn(idea.id)
        self.assertTrue(self.queue.has_live_mission_claim({idea.id}))
        requeued = self.graph.put_node(
            "Idea", {"text": "two parts", "status": "queued"},
            {"creator": "agentos", "delivered_from": idea.id})
        self.graph.put_edge(requeued.id, idea.id, "supersedes")
        lifecycle = {idea.id, requeued.id}
        self.assertFalse(self.queue.has_live_mission_claim(lifecycle))
        self.assertEqual(self.queue.assert_plannable(requeued.id).id, requeued.id)

    def test_turn_after_delivery_still_holds_its_claim(self):
        idea = self.graph.put_node(
            "Idea", {"text": "two parts", "status": "planning"}, {"creator": "sam"})
        requeued = self.graph.put_node(
            "Idea", {"text": "two parts", "status": "queued"},
            {"creator": "agentos", "delivered_from": idea.id})
        self.graph.put_edge(requeued.id, idea.id, "supersedes")
        self._turn(requeued.id)
        self.assertTrue(
            self.queue.has_live_mission_claim({idea.id, requeued.id}))


class SettleTerminalMissionTest(IdeaQueueFixture):

    def _claim(self, text="do the thing", *, owner="sam", repo="/repo"):
        original, mission = claim_terminal_idea(self.graph, self.queue, text, repo, owner)
        self.mission_rows[mission.id] = {
            "state": "FAILED", "blocked_reason": "verification failed"}
        return original, mission

    def _settle(self, mission, *, state="FAILED", exhausted=True,
                reason="verification failed"):
        self.queue._recovery_check = lambda identity: exhausted
        return self.queue.settle_terminal_mission(
            mission.id, expected_state=state,
            blocked_reason=reason)

    def test_requeues_planning_head_with_failure_reason_and_evidence(self):
        original, mission = self._claim()
        before = {node.id for node in self.graph.nodes_of_type("Idea", limit=100)}
        self.mission_rows[mission.id]["blocked_reason"] = "verification failed: gate red"
        result = self._settle(mission, reason="verification failed: gate red")

        self.assertEqual(result["settled"], "queued")
        self.assertEqual(result["mission_id"], mission.id)
        head, _ = self.queue.resolve_lifecycle(original["id"])
        self.assertEqual(head.payload["status"], "queued")
        self.assertEqual(
            head.payload["settlement_reason"], "verification failed: gate red")
        self.assertEqual(head.payload["settlement_source_mission"], mission.id)
        self.assertEqual(self.graph.require(original["id"]).payload["status"],
                         "queued")
        self.assertEqual(self.graph.require(mission.id).type, "Mission")
        after = {node.id for node in self.graph.nodes_of_type("Idea", limit=100)}
        self.assertEqual(len(after - before), 1)

    def test_settlement_is_idempotent_and_startup_reconcile_safe(self):
        original, mission = self._claim()
        first = self._settle(mission)
        self.assertEqual(first["settled"], "queued")
        self.assertIsNone(self._settle(mission))
        self.assertIsNone(self._settle(mission))
        ids = {node.id for node in self.graph.nodes_of_type("Idea", limit=100)}
        self.assertEqual(len(ids), 3)

    def test_cancelled_mission_settles_the_same_way(self):
        original, mission = self._claim()
        self.mission_rows[mission.id] = {"state": "CANCELLED",
                                         "blocked_reason": "cancelled by operator"}
        result = self._settle(mission, state="CANCELLED",
                              reason="cancelled by operator")
        self.assertEqual(result["settled"], "queued")

    def test_retires_only_when_a_newer_owner_queued_idea_already_merged(self):
        original, mission = self._claim(text="ship the widget")
        replacement, replacement_mission = self._claim_matching_submission(
            "ship the widget", state="MERGED")

        result = self._settle(mission)

        self.assertEqual(result["settled"], "retired")
        self.assertEqual(result["replacement_id"], replacement["id"])
        head, _ = self.queue.resolve_lifecycle(original["id"])
        self.assertEqual(head.payload["status"], "retired")
        self.assertEqual(head.payload["retirement_reason"], "mission_failed")

    def test_unmerged_replacement_does_not_retire(self):
        original, mission = self._claim(text="ship the widget")
        self._claim_matching_submission("ship the widget", state="FAILED")

        result = self._settle(mission)

        self.assertEqual(result["settled"], "queued")

    def test_replacement_from_another_repository_does_not_retire(self):
        original, mission = self._claim(text="ship the widget", repo="/repo")
        self._claim_matching_submission(
            "ship the widget", state="MERGED", repo="/other-repo")

        result = self._settle(mission)

        self.assertEqual(result["settled"], "queued")

    def _claim_matching_submission(self, text, *, state, repo="/repo",
                                   owner="sam"):
        idea = self.queue.queue(text, repo, owner)
        conversation = self.graph.put_node(
            "Conversation", {"status": "done"}, {"creator": "test"})
        mission = self.graph.put_node(
            "Mission", {"idea_id": idea["id"], "goal": text, "repository_root": repo},
            {"creator": "test"})
        self.graph.put_edge(conversation.id, idea["id"], "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        self.mission_rows[mission.id] = {"state": state}
        return idea, mission

    def test_remaining_recovery_action_blocks_settlement(self):
        original, mission = self._claim()
        self.assertIsNone(self._settle(mission, exhausted=False))
        head, _ = self.queue.resolve_lifecycle(original["id"])
        self.assertEqual(head.payload["status"], "planning")

    def test_direct_mission_successor_blocks_settlement(self):
        original, mission = self._claim()
        successor = self.graph.put_node(
            "Mission", {"goal": "revised"}, {"creator": "test"})
        self.graph.put_edge(successor.id, mission.id, "supersedes")
        self.assertIsNone(self._settle(mission))

    def test_cancelled_with_a_successor_is_protected(self):
        original, mission = self._claim()
        successor = self.graph.put_node(
            "Mission", {"goal": "revised"}, {"creator": "test"})
        self.graph.put_edge(successor.id, mission.id, "supersedes")
        self.assertIsNone(self._settle(mission, state="CANCELLED"))

    def test_cancelled_successor_does_not_block_settlement(self):
        # 2026-11-10: a Build cancelled for a successor that was itself
        # cancelled left its Idea in planning; no pass could settle it.
        original, mission = self._claim()
        successor = self.graph.put_node(
            "Mission", {"goal": "revised"}, {"creator": "test"})
        self.graph.put_edge(successor.id, mission.id, "supersedes")
        self.mission_rows[mission.id] = {"state": "CANCELLED"}
        self.mission_rows[successor.id] = {"state": "CANCELLED"}
        result = self._settle(mission, state="CANCELLED")
        self.assertEqual(result["settled"], "queued")

    def test_failed_successor_blocks_only_while_recovery_remains(self):
        original, mission = self._claim()
        successor = self.graph.put_node(
            "Mission", {"goal": "revised"}, {"creator": "test"})
        self.graph.put_edge(successor.id, mission.id, "supersedes")
        self.mission_rows[successor.id] = {"state": "FAILED"}
        self.queue._recovery_check = lambda identity: identity == mission.id
        self.assertIsNone(self.queue.settle_terminal_mission(
            mission.id, expected_state="FAILED",
            blocked_reason="verification failed"))
        self.assertEqual(self._settle(mission)["settled"], "queued")

    def test_live_successor_through_an_intermediate_mission_blocks(self):
        original, mission = self._claim()
        intermediate = self.graph.put_node(
            "Mission", {"goal": "intermediate"}, {"creator": "test"})
        self.graph.put_edge(intermediate.id, mission.id, "supersedes")
        live = self.graph.put_node(
            "Mission", {"goal": "still running"}, {"creator": "test"})
        self.graph.put_edge(live.id, intermediate.id, "supersedes")
        self.mission_rows[intermediate.id] = {"state": "FAILED"}
        self.mission_rows[live.id] = {"state": "RUNNING"}
        self.assertIsNone(self._settle(mission))

    def test_pending_planning_reply_blocks_settlement(self):
        original, mission = self._claim()
        reply = self.graph.put_node(
            "Conversation", {"status": "active"}, {"creator": "test"})
        self.graph.put_edge(reply.id, original["id"], "derived_from")
        self.assertIsNone(self._settle(mission))

    def test_active_planning_job_blocks_settlement(self):
        original, mission = self._claim()
        self.settle_planning_job("job-1", None, status="queued", idea_id=original["id"])
        before = self.graph.mutation_token()
        self.assertIsNone(self._settle(mission))
        self.assertEqual(self.graph.mutation_token(), before)

    def test_stale_head_at_write_time_makes_no_revision(self):
        original, mission = self._claim()
        real_resolve = self.queue.resolve_lifecycle
        calls = []

        def racing_resolve(idea_id):
            calls.append(idea_id)
            if len(calls) == 2:
                head, _ = real_resolve(idea_id)
                moved = self.graph.put_node(
                    "Idea", dict(head.payload), {"creator": "concurrent"})
                self.graph.put_edge(moved.id, head.id, "supersedes")
            return real_resolve(idea_id)

        with mock.patch.object(
                self.queue, "resolve_lifecycle", side_effect=racing_resolve):
            result = self._settle(mission)
        self.assertIsNone(result)
        heads = [node for node in self.graph.nodes_of_type("Idea", limit=100)
                if not self.graph.neighbors(
                    node.id, edge_type="supersedes", direction="in")]
        self.assertEqual(len(heads), 1)
        self.assertNotIn(
            "settlement_source_mission", heads[0].payload)

    def test_retire_refuses_a_family_with_a_live_mission(self):
        original, mission = self._claim()
        self.mission_rows[mission.id] = {"state": "RUNNING"}
        before = self.graph.mutation_token()
        with self.assertRaises(ServiceError) as raised:
            self.queue.retire(original["id"], "no longer needed")
        self.assertEqual(raised.exception.code, "idea.mission_active")
        self.assertEqual(self.graph.mutation_token(), before)

    def test_retire_refuses_a_family_with_a_live_transitive_successor(self):
        original, mission = self._claim()
        self.mission_rows[mission.id] = {"state": "FAILED"}
        successor = self.graph.put_node(
            "Mission", {"goal": "revised"}, {"creator": "test"})
        self.graph.put_edge(successor.id, mission.id, "supersedes")
        self.mission_rows[successor.id] = {"state": "RUNNING"}
        with self.assertRaises(ServiceError) as raised:
            self.queue.retire(original["id"], "no longer needed")
        self.assertEqual(raised.exception.code, "idea.mission_active")

    def test_retire_still_succeeds_for_an_eligible_inactive_family(self):
        original, mission = self._claim()
        self.mission_rows[mission.id] = {"state": "FAILED"}
        retired = self.queue.retire(original["id"], "no longer needed")
        self.assertEqual(retired["payload"]["status"], "retired")


class NativeIdeaFixture(ProjectGraph):
    """Real PostgreSQL guards, cursors and savepoints in a disposable database."""
    def __init__(self):
        from contextlib import ExitStack
        from psycopg.conninfo import make_conninfo
        from agentos.storage.database import Database
        from agentos.storage.graph import GraphStore
        from agentos.storage.blobs import BlobStore
        from tests.native_case import native_database
        from tools.postgres_rehearsal import scoped_identity
        self.resources = ExitStack()
        try:
            dsn, admin = self.resources.enter_context(native_database())
            scope, _, project, self.private = scoped_identity(admin, 'settlement fixture')
            database = Database(make_conninfo(dsn, user='aos_runtime'))
            self.resources.callback(database.close)
            root = Path(self.resources.enter_context(tempfile.TemporaryDirectory(prefix='settlement-blobs-')))
            super().__init__(database, scope, project, blobs=BlobStore(root))
            self.conn = self.resources.enter_context(database.transaction(scope))
            self.tx = GraphStore(self.conn, scope, project, project_only=True)
            self._idea_recovery_check = lambda identity: True
        except BaseException:
            self.resources.close()
            raise

    @property
    def transaction_active(self):
        return self.database.transaction_active

    def close(self):
        self.resources.close()

    def state(self, identity, state):
        # Fault-injection fixtures need absent, stale and terminal projections;
        # actual writes/retirement still run through the runtime role and guards.
        from agentos.storage.workflow import creation_body, record_creation
        if state == 'absent':
            assert not self.conn.execute('SELECT 1 FROM missions WHERE workspace_id=%s AND id=%s',
                                         (self.scope.workspace, identity)).fetchone()
            return
        # PostgreSQL forbids NULL states. Exercise an unknown nonterminal
        # projection instead of weakening that constraint for this fixture.
        state = 'UNKNOWN' if state is None else state
        if not self.conn.execute('SELECT 1 FROM missions WHERE workspace_id=%s AND id=%s',
                                 (self.scope.workspace, identity)).fetchone():
            project = self.conn.execute('SELECT project_id FROM graph_nodes WHERE workspace_id=%s AND id=%s',
                                        (self.scope.workspace, identity)).fetchone()['project_id']
            body = creation_body(project, identity, 'fixture mission',
                                 {'conversation_id': None, 'decision_id': None})
            record_creation(self.conn, self.scope, project, body)
        self.conn.execute('UPDATE missions SET state=%s WHERE workspace_id=%s AND id=%s',
                          (state, self.scope.workspace, identity))

    def job(self, association, identity):
        from agentos.storage.jobs import JobStore
        JobStore(self.database, self.blobs).accept(self.scope, self.project,
            job_id='fixture-job', kind='fixture', request={association + '_id': identity})

    def token(self):
        return tuple(tuple(row.items()) for table in ('graph_heads', 'journal_heads')
                     for row in self.conn.execute(f'SELECT * FROM {table} WHERE workspace_id=%s',
                                                  (self.scope.workspace,)))


class SettlementGuardsTest(unittest.TestCase):
    def fixture(self):
        from agentos.storage import ideas
        # One disposable cluster at a time: these loops build a fixture per
        # case, and eleven live clusters exhausted macOS's 32 SysV shared
        # memory ids (initdb: "could not create shared memory segment").
        previous = getattr(self, "_native_fixture", None)
        if previous is not None:
            previous.close()
        graph = self._native_fixture = NativeIdeaFixture()
        self.addCleanup(graph.close)
        queue = ideas.settlement_queue(graph.tx, lambda identity: graph._idea_recovery_check(identity))
        settle = lambda mission, **options: ideas.settle_terminal_mission(graph, mission, **options)
        retire = lambda idea: ideas.retire(graph, idea, "done", actor="owner")
        state, token = graph.state, graph.token
        def claim(text="Title\nFull request", *, owner="sam", repo="/repo", project=None, status="FAILED", previous=None):
            target = ProjectGraph(graph.database, graph.scope, graph.private) if project == 'foreign' else graph
            idea = target.put_node("Idea", {"text": text, "repository_root": repo,
                "project_id": project, "status": "queued"}, {"creator": owner})
            if previous:
                target.put_edge(idea.id, previous.id, "supersedes")
            head = target.put_node("Idea", {**idea.payload, "status": "planning"}, {"creator": "agentos"})
            target.put_edge(head.id, idea.id, "supersedes")
            mission = target.put_node("Mission", {"idea_id": idea.id, "repository_root": repo, "project_id": project}, {"creator": "test"})
            conversation = target.put_node("Conversation", {"status": "done"}, {"creator": "test"})
            target.put_edge(conversation.id, idea.id, "derived_from")
            target.put_edge(conversation.id, mission.id, "proposes")
            state(mission.id, status)
            return idea, head, mission
        return graph, queue, settle, retire, state, token, claim

    def test_native_failure_origins_skip_events_derived_from_a_build(self):
        from agentos import intent_trace
        from agentos.storage.idea_queue_reads import FailureOrigins
        graph, _, _, _, _, _, claim = self.fixture()
        idea, _, mission = claim()
        previous = mission
        for index in range(20):
            event = graph.put_node("Event", {"kind": "history", "index": index}, {"creator": "test"})
            graph.put_edge(event.id, previous.id, "derived_from")
            previous = event
        origins = FailureOrigins(graph, [graph.require(mission.id)])
        self.assertEqual({node.type for node in origins.nodes.values()} - {"Idea", "Conversation", "Mission"}, set())
        self.assertEqual(intent_trace.resolve_origin_idea(origins, graph.require(mission.id)).id, idea.id)

    def test_open_requirements_return_a_merged_idea_to_the_queue_on_both_stores(self):
        from agentos.storage import ideas
        coverage = {"requirements": [{"id": "R1", "text": "lists"}, {"id": "R2", "text": "shows"}],
                    "delivered": ["R1"], "open": ["R2"], "covers": ["R1"]}
        graph, _, _, _, _, _, claim = self.fixture()
        idea, head, mission = claim(status="MERGED")
        requeued = ideas.requeue_delivered(graph, idea.id, mission.id, coverage)
        self.assertEqual(requeued["payload"]["status"], "queued")
        self.assertEqual(requeued["payload"]["delivered_requirements"], ["R1"])
        self.assertEqual(requeued["payload"]["open_requirements"], ["R2"])
        self.assertEqual(requeued["payload"]["delivery_source_mission"], mission.id)
        self.assertEqual([node.id for _, node in graph.neighbors(
            requeued["id"], edge_type="supersedes", direction="out")], [head.id])

    def test_native_grooming_never_retires_an_idea_with_open_requirements(self):
        from agentos.errors import ServiceError
        from agentos.storage import ideas
        graph, _, _, _, _, _, _ = self.fixture()
        idea = graph.put_node("Idea", {
            "text": "Ship", "repository_root": "/repo", "status": "queued",
            "requirements": [{"id": "R1", "text": "lists"}]}, {"creator": "owner"})
        with self.assertRaises(ServiceError) as caught:
            with graph.transaction() as tx:
                ideas.retire_current(tx, idea.id, "matched", actor="agentos", expected_head=idea.id)
        self.assertEqual(caught.exception.code, "idea.requirements_open")

    def test_deferring_requirements_works_on_both_stores(self):
        from agentos.storage import ideas
        graph, _, _, _, _, _, _ = self.fixture()
        idea = graph.put_node("Idea", {
            "text": "Ship", "repository_root": "/repo", "status": "queued",
            "requirements": [{"id": "R1", "text": "lists"}, {"id": "R2", "text": "shows"}]},
            {"creator": "owner"})
        defer = lambda *args: ideas.defer_requirements(graph, *args)
        first = defer(idea.id, ["R2"], "needs a phone", "brain")
        self.assertEqual((first["retired"], first["open"]), (False, ["R1"]))
        last = defer(first["idea_id"], ["R1"], "out of scope", "brain")
        self.assertTrue(last["retired"])

    def test_native_project_is_written_whole_and_reports_progress(self):
        from types import SimpleNamespace
        from agentos import project_plan
        graph, _, _, _, _, _, _ = self.fixture()
        queue = IdeaQueue(graph, mission_row=lambda identity: None)
        service = SimpleNamespace(graph=graph, idea_queue=queue,
                                  retire_idea=lambda idea_id, reason, actor: queue.retire(idea_id, reason, actor=actor))
        result = project_plan.queue_project(
            service, brief="Item list", repo_root="/repo", actor="owner",
            requirements=["lists", "shows"],
            groups=[{"title": "Core", "requirements": ["R1"]},
                    {"title": "Screens", "requirements": ["R2"], "depends_on": [0]}])
        head = queue.lifecycle(result["project_id"])[1]
        self.assertEqual((head.payload["status"], len(head.payload["children"])), ("project", 2))
        child = graph.require(result["children"][1]["idea_id"])
        self.assertEqual(child.payload["parent_project"], result["project_id"])
        self.assertEqual(project_plan.progress(service, result["project_id"])["counts"]["open"], 2)

    def test_native_settlement_cache_is_local_and_observes_appends(self):
        from agentos.storage.ideas import settlement_queue
        graph, queue, _, _, _, _, claim = self.fixture()
        idea, _, _ = claim()
        metrics, statements = graph.database.query_metrics, []
        original = metrics.label
        with mock.patch.object(metrics, 'label', side_effect=lambda sql: statements.append(str(sql)) or original(sql)):
            pairs = queue.graph.neighbors(idea.id, edge_type='derived_from', direction='in')
            self.assertTrue(pairs and statements)
            pairs.clear()
            statements.clear()
            self.assertEqual(len(queue.graph.neighbors(idea.id, edge_type='derived_from', direction='in')), 1)
            self.assertEqual(statements, [])
            other = queue.graph.put_node('Conversation', {}, {'creator': 'fixture'})
            queue.graph.put_edge(other.id, idea.id, 'derived_from')
            statements.clear()
            self.assertEqual(len(queue.graph.neighbors(idea.id, edge_type='derived_from', direction='in')), 2)
            self.assertTrue(statements)
            self.assertIsNone(queue.graph.get('later-node'))
            queue.graph.put_node('Idea', {}, {'creator': 'fixture'}, node_id='later-node')
            self.assertEqual(queue.graph.require('later-node').id, 'later-node')
            statements.clear()
            fresh = settlement_queue(graph.tx)
            self.assertEqual(len(fresh.graph.neighbors(idea.id, edge_type='derived_from', direction='in')), 2)
            self.assertTrue(statements)

    def test_replacement_evidence_on_both_paths(self):
        for case in ("text", "family", "unmerged", "older", "owner", "repo", "project", "body", "mission_repo"):
            with self.subTest(case=case):
                graph, queue, settle, _, state, _, claim = self.fixture()
                if case == "older":
                    claim(status="MERGED")
                idea, head, mission = claim()
                if case != "older":
                    options = {"status": "MERGED"}
                    options.update({"unmerged": {"status": "FAILED"}, "owner": {"owner": "someone"},
                        "repo": {"repo": "/other"}, "project": {"project": "foreign"},
                        "body": {"text": "Title\nDifferent request"},
                        "family": {"text": "Revised request", "previous": head}}.get(case, {}))
                    replacement, _, replacement_mission = claim(**options)
                    if case == "mission_repo":
                        state(replacement_mission.id, "FAILED")
                        foreign = graph.put_node("Mission", {"repository_root": "/other"}, {"creator": "test"})
                        graph.put_edge(foreign.id, replacement_mission.id, "supersedes")
                        state(foreign.id, "MERGED")
                result = settle(mission.id, expected_state="FAILED", blocked_reason="failed")
                self.assertEqual(result["settled"], "retired" if case in {"text", "family"} else "queued")
                if result["settled"] == "retired":
                    self.assertEqual(queue.resolve_lifecycle(idea.id)[0].payload["retirement_reason"], "mission_failed")

    def test_stale_facts_and_retirement_guards_on_both_paths(self):
        for case in ("head", "digest", "state", "recovery", "successor", "transitive", "reply", "missing", "job", "conversation_job", "cancelled_successor"):
            with self.subTest(case=case):
                graph, queue, settle, retire, state, token, claim = self.fixture()
                idea, head, mission = claim()
                expected = dict(expected_head=head.id, expected_digest=head.digest, expected_state="FAILED", blocked_reason="failed")
                if case == "head":
                    moved = graph.put_node("Idea", dict(head.payload), {"creator": "test"})
                    graph.put_edge(moved.id, head.id, "supersedes")
                elif case == "digest":
                    expected["expected_digest"] = "changed"
                elif case in {"state", "missing"}:
                    state(mission.id, "RUNNING" if case == "state" else None)
                elif case == "recovery":
                    graph._idea_recovery_check = lambda identity: False
                elif case in {"successor", "transitive", "cancelled_successor"}:
                    if case == "cancelled_successor":
                        state(mission.id, "CANCELLED")
                        expected["expected_state"] = "CANCELLED"
                    successor = graph.put_node("Mission", {}, {"creator": "test"})
                    graph.put_edge(successor.id, mission.id, "supersedes")
                    state(successor.id, "FAILED" if case == "transitive" else "RUNNING")
                    if case == "transitive":
                        live = graph.put_node("Mission", {}, {"creator": "test"})
                        graph.put_edge(live.id, successor.id, "supersedes")
                        state(live.id, "RUNNING")
                elif case == "reply":
                    reply = graph.put_node("Conversation", {"status": "active"}, {"creator": "test"})
                    graph.put_edge(reply.id, idea.id, "derived_from")
                else:
                    association, identity = "idea", idea.id
                    if case == "conversation_job":
                        association = "conversation"
                        identity = graph.neighbors(mission.id, edge_type="proposes", direction="in")[0][1].id
                    graph.job(association, identity)
                before = token()
                self.assertIsNone(settle(mission.id, **expected))
                self.assertEqual(token(), before)
                if case in {"state", "missing", "recovery", "successor", "transitive", "job", "conversation_job", "cancelled_successor"}:
                    with self.assertRaises(ServiceError):
                        retire(idea.id)
                    self.assertEqual(token(), before)

    def test_atomic_rollback_and_inactive_retirement(self):
        from agentos.storage.graph import GraphStore
        graph, queue, settle, retire, _, token, claim = self.fixture()
        idea, head, mission = claim()
        before = token()
        with mock.patch.object(GraphStore, "put_edge", side_effect=RuntimeError("edge write failed")):
            with self.assertRaisesRegex(RuntimeError, "edge write failed"):
                settle(mission.id, expected_state="FAILED", blocked_reason="failed")
        self.assertEqual(token(), before)
        self.assertEqual(queue.resolve_lifecycle(idea.id)[0].id, head.id)
        self.assertEqual(retire(idea.id)["payload"]["status"], "retired")


    def test_retirement_accepts_unbound_absent_and_settled_missions(self):
        for status in ("unbound", "absent", "MERGED", "CANCELLED", "FAILED"):
            with self.subTest(status=status):
                graph, queue, settle, retire, _, _, claim = self.fixture()
                if status == "unbound":
                    idea = graph.put_node("Idea", {"status": "queued"}, {"creator": "sam"})
                else:
                    idea, _, mission = claim(status=status)
                    if status == "absent":
                        # No live claim is different from positive recovery
                        # exhaustion: only ordinary retirement may proceed.
                        self.assertIsNone(settle(mission.id, expected_state="FAILED", blocked_reason="failed"))
                retired = retire(idea.id)
                self.assertEqual(queue.resolve_lifecycle(idea.id)[0].id, retired["id"])

    def test_absent_intermediate_binding_does_not_hide_live_successor(self):
        graph, _, _, retire, state, token, claim = self.fixture()
        idea, _, mission = claim(status="absent")
        middle = graph.put_node("Mission", {}, {"creator": "test"})
        live = graph.put_node("Mission", {}, {"creator": "test"})
        graph.put_edge(middle.id, mission.id, "supersedes")
        graph.put_edge(live.id, middle.id, "supersedes")
        state(live.id, "RUNNING")
        before = token()
        with self.assertRaisesRegex(ServiceError, "idea.mission_active"):
            retire(idea.id)
        self.assertEqual(token(), before)

    def test_retirement_rolls_back_standalone_and_caller_owned_transactions(self):
        from agentos.storage.graph import GraphStore
        from agentos.storage.ideas import retire_current
        for caller_owned in (False, True):
            with self.subTest(caller_owned=caller_owned):
                graph, queue, _, retire, _, token, claim = self.fixture()
                idea, head, _ = claim(status="MERGED")
                before = token()
                if caller_owned:
                    with self.assertRaisesRegex(RuntimeError, "caller rollback"):
                        with graph.transaction() as tx:
                            result = retire_current(tx, idea.id, "done", actor="owner")
                            self.assertEqual(result["payload"]["status"], "retired")
                            raise RuntimeError("caller rollback")
                else:
                    with mock.patch.object(GraphStore, "put_edge", side_effect=RuntimeError("edge write failed")):
                        with self.assertRaisesRegex(RuntimeError, "edge write failed"):
                            retire(idea.id)
                self.assertEqual(token(), before)
                self.assertEqual(queue.resolve_lifecycle(idea.id)[0].id, head.id)
                with graph.transaction() as tx:
                    result = retire_current(tx, idea.id, "done", actor="owner")
                self.assertEqual(queue.resolve_lifecycle(idea.id)[0].id, result["id"])


class BacklogTest(NativeGraphCase):
    """Queueing, retirement and the Markdown cutover through a native service.

    Planning a queued Idea runs only inside a claimed planning-job attempt on
    the native store; tests.test_planning_jobs covers claims, re-queues and
    the orphaned-claim reconciliation that the SQLite direct-planning path
    once owned here.
    """

    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        (self.repo / "README.md").write_text("test\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "init")
        self.oracle = StubOracle("stub", [proposal(), proposal()])
        self.service = self.make_service(
            oracle_transports={"stub": self.oracle},
            engines={"stub": StubEngine("true")})

    def _plan(self, idea_id):
        """Plan inside a stand-in claimed attempt; rejections precede any claim."""
        with mock.patch.object(self.graph, "_planning_attempt", SimpleNamespace(job_id="job-1")):
            return self.service.plan_queued_idea(idea_id, "stub", planning_job_id="job-1")

    def test_queue_and_list_are_append_only(self):
        raw = self.service.queue_idea(
            "  improve docs  ", self.repo.as_posix(), "sam",
            tags=[" docs ", "", "docs", "api"])
        self.assertEqual(len(self.oracle.prompts), 0)
        self.assertEqual(raw["payload"], {
            "text": "improve docs", "repository_root": self.repo.as_posix(),
            "tags": ["docs", "api"], "status": "queued"})
        self.assertEqual(len(self.graph.nodes_of_type("Conversation")), 0)

        before = len(self.graph.recent(limit=100))
        listed = self.service.queued_ideas()
        self.assertEqual(listed[0]["actor"], "sam")
        self.assertEqual(len(self.graph.recent(limit=100)), before)

    def test_queue_idea_response_carries_prior_art_but_payload_stays_lean(self):
        first = self.service.queue_idea(
            "harden the provenance scoreboard rendering",
            self.repo.as_posix(), "sam")
        self.assertEqual(first["prior_art"], [])
        self.assertEqual(first["prior_art_summary"], "")
        # a settled similar mission becomes memory for the next submit
        mission = self.mission("prior-art", goal="harden the provenance scoreboard rendering",
                               payload={"engine": "stub", "repository": {"root": self.repo.as_posix()}})
        self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"),
                     ("FAILED", "provider_failed", "verification failed"))
        second = self.service.queue_idea(
            "harden the provenance scoreboard rendering further",
            self.repo.as_posix(), "sam")
        self.assertTrue(second["prior_art"])
        self.assertEqual(second["prior_art"][0]["mission_id"], mission.id)
        self.assertTrue(second["prior_art_summary"])
        # the Idea artifact itself never carries memory
        stored = self.graph.require(second["id"])
        self.assertNotIn("prior_art", stored.payload)

    def test_stable_plan_rejections_do_not_call_oracle(self):
        # The native store names a missing node and a non-Idea lifecycle
        # with its own codes.
        with self.assertRaisesRegex(GraphError, "graph.node_missing"):
            self._plan("missing")
        wrong = self.graph.put_node("Answer", {"choice": "x"}, {"creator": "t"})
        with self.assertRaisesRegex(ServiceError, "idea.lifecycle_invalid"):
            self._plan(wrong.id)
        direct = self.graph.put_node("Idea", {"text": "x"}, {"creator": "t"})
        with self.assertRaisesRegex(ServiceError, "queued_idea.not_queued"):
            self._plan(direct.id)
        self.assertEqual(self.oracle.prompts, [])

    def test_retirement_is_append_only_and_removes_complete_lifecycle(self):
        original = self.service.queue_idea(
            "retire this", self.repo.as_posix(), "sam", tags=["done"])
        before_node = self.graph.require(original["id"])
        before_payload = dict(before_node.payload)
        before_digest = before_node.digest

        retired = self.service.retire_idea(
            original["id"], " delivered elsewhere ", actor="closer")

        self.assertEqual(retired["payload"], {
            **before_payload, "status": "retired",
            "retirement_reason": "delivered elsewhere"})
        self.assertEqual(retired["provenance"]["creator"], "closer")
        edge = self.graph.neighbors(
            retired["id"], edge_type="supersedes", direction="out")
        self.assertEqual([node.id for _, node in edge], [original["id"]])
        unchanged = self.graph.require(original["id"])
        self.assertEqual(dict(unchanged.payload), before_payload)
        self.assertEqual(unchanged.digest, before_digest)
        self.assertEqual(self.service.queued_ideas(), [])
        self.assertEqual(self.service.raw_queued_ideas(), [])
        with self.assertRaisesRegex(ServiceError, "idea.already_retired"):
            self.service.retire_idea(original["id"], "again")
        with self.assertRaisesRegex(ServiceError, "queued_idea.retired"):
            self._plan(original["id"])
        self.assertEqual(self.oracle.prompts, [])

    def test_retirement_records_structured_landed_evidence(self):
        """Evidence-based retirements carry machine-readable delivery proof
        so dependency checks can treat retired-as-landed as delivered."""
        original = self.service.queue_idea(
            "landed elsewhere", self.repo.as_posix(), "sam")

        retired = self.service.retire_idea(
            original["id"], "landed on origin/main", actor="groomer",
            evidence=["path agentos/auth.py"], authority_sha="a" * 40)

        self.assertEqual(
            retired["payload"]["retirement_evidence"],
            ["path agentos/auth.py"])
        self.assertEqual(
            retired["payload"]["retirement_authority_sha"], "a" * 40)

    def test_retirement_validation_and_active_job_are_non_mutating(self):
        original = self.service.queue_idea(
            "race safely", self.repo.as_posix(), "sam")
        wrong = self.graph.put_node("Answer", {"choice": "x"}, {"creator": "t"})
        before = len(self.graph.recent(limit=1000))
        for idea_id, reason, error, code in (
            (original["id"], "  ", ServiceError, "idea.retire.reason_required"),
            ("missing", "obsolete", GraphError, "graph.node_missing"),
            (wrong.id, "obsolete", ServiceError, "idea.lifecycle_invalid"),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(error, code):
                self.service.retire_idea(idea_id, reason)
        self.assertEqual(len(self.graph.recent(limit=1000)), before)

        jobs = Jobs(self.service)
        self.addCleanup(jobs.close)
        job_id = jobs.submit(
            kind="plan_queued_idea",
            request={"idea_id": original["id"], "engine": "stub"},
            meta={"idea_id": original["id"]}, launch=False)
        with self.assertRaisesRegex(ServiceError, "idea.planning_active"):
            self.service.retire_idea(original["id"], "obsolete")
        self.assertEqual(jobs.get(job_id)["status"], "queued")
        self.assertEqual(self.graph.neighbors(
            original["id"], edge_type="supersedes", direction="in"), [])

    def test_retire_resolves_failed_claim_and_delivered_lifecycle_head(self):
        original = self.service.queue_idea(
            "claimed", self.repo.as_posix(), "sam")
        claim = self.graph.put_node(
            "Idea", {**original["payload"], "status": "planning"},
            {"creator": "planner", "planning_job": "failed-job"})
        self.graph.put_edge(claim.id, original["id"], "supersedes")
        conversation = self.graph.put_node(
            "Conversation", {"state": "complete"}, {"creator": "oracle"})
        self.graph.put_edge(conversation.id, original["id"], "derived_from")

        retired = self.service.retire_idea(
            original["id"], "already delivered", actor="closer")
        superseded = self.graph.neighbors(
            retired["id"], edge_type="supersedes", direction="out")
        self.assertEqual(superseded[0][1].id, claim.id)

    def test_parser_import_idempotency_and_cutover(self):
        source = """# Backlog
intro
## A. History
- [x] old thing
      old continuation
## B. Near
- [ ] B1 first line
      wrapped line
prose ignored
- [ ] B2 second
## C. Mid
- [ ] C1 third
## D. Long
- [ ] D1 fourth
## Standing constraints
- [ ] not backlog
constraint prose
"""
        parsed = parse_backlog(source)
        self.assertEqual([entry["text"] for entry in parsed], [
            "B1 first line wrapped line", "B2 second", "C1 third", "D1 fourth"])
        path = self.repo / "BACKLOG.md"
        path.write_text(source)
        result = import_backlog(
            self.service, path, repo_root=self.repo.as_posix())
        self.assertEqual(result, {"imported": 4, "skipped": 0, "total": 4})
        reduced = path.read_text()
        self.assertIn("- [x] old thing\n      old continuation", reduced)
        self.assertIn("now lives in the append-only", reduced)
        self.assertNotIn("B1 first line", reduced)
        self.assertIn("Standing constraints", reduced)

        path.write_text(source)
        repeated = import_backlog(
            self.service, path, repo_root=self.repo.as_posix())
        self.assertEqual(repeated, {"imported": 0, "skipped": 4, "total": 4})

    def test_append_failure_leaves_document_intact(self):
        source = """## A. History
kept
## B. Near
- [ ] one
- [ ] two
## C. Mid
## D. Long
## Standing constraints
kept
"""
        path = self.repo / "BACKLOG.md"
        path.write_text(source)
        original = self.service.queue_idea
        calls = 0
        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("append failed")
            return original(*args, **kwargs)
        self.service.queue_idea = fail_second
        with self.assertRaisesRegex(RuntimeError, "append failed"):
            import_backlog(self.service, path, repo_root=self.repo.as_posix())
        self.assertEqual(path.read_text(), source)

    def test_cutover_publish_failure_leaves_document_intact(self):
        source = """## A. History
kept
## B. Near
- [ ] one
## C. Mid
## D. Long
## Standing constraints
kept
"""
        path = self.repo / "BACKLOG.md"
        path.write_text(source)
        with mock.patch("pathlib.Path.replace", side_effect=OSError("publish failed")):
            with self.assertRaisesRegex(OSError, "publish failed"):
                import_backlog(self.service, path, repo_root=self.repo.as_posix())
        self.assertEqual(path.read_text(), source)

    def test_cutover_rejects_unrecognized_document(self):
        with self.assertRaises(ValueError):
            cutover_text("# no sections\n")


#: Workflow steps from SPEC_READY to each Build state the settlement tests use.
#: The last step carries the Build's blocked reason.
SETTLEMENT_PATHS = {
    "FAILED": (("APPROVED", "approve"), ("RUNNING", "launch"), ("FAILED", "provider_failed")),
    "CANCELLED": (("CANCELLED", "cancel"),),
    "RUNNING": (("APPROVED", "approve"), ("RUNNING", "launch")),
}


class TerminalIdeaSettlementTest(NativeGraphCase):

    def setUp(self):
        super().setUp()
        self.service = self.make_service()

    def _mission(self, payload, *, state, blocked_reason, conversation=None, run=False):
        """A workflow mission moved to ``state``; ``run`` gives it a Run first."""
        from agentos.ids import ulid
        mission_id = ulid()
        self.workflow.create(self.scope, self.project, mission_id=mission_id, goal=payload["goal"],
                             key=mission_id, mission_payload=dict(payload),
                             conversation_id=conversation.id if conversation else None)
        run_id = None
        if run:
            run_id = self.graph.put_node("Run", {"mission_id": mission_id}, {"creator": "test"}).id
        *steps, (to_state, trigger) = SETTLEMENT_PATHS[state]
        last = (to_state, trigger) if state == "RUNNING" else (to_state, trigger, blocked_reason)
        self.advance(mission_id, *steps, last, run_id=run_id)
        return self.graph.require(mission_id)

    def _claim(self, text="ship it", *, state="FAILED",
               blocked_reason="verification failed", run=False):
        """claim_terminal_idea's lineage with a workflow mission the planning
        Conversation proposes, in ``state`` with ``blocked_reason``."""
        queue = self.service.idea_queue
        original = queue.queue(text, str(self.root), "sam")
        head, _ = queue.resolve_lifecycle(original["id"])
        planning = self.graph.put_node(
            "Idea", {**dict(head.payload), "status": "planning"}, {"creator": "agentos"})
        self.graph.put_edge(planning.id, head.id, "supersedes")
        conversation = self.graph.put_node("Conversation", {"status": "done"}, {"creator": "test"})
        self.graph.put_edge(conversation.id, original["id"], "derived_from")
        mission = self._mission({"idea_id": original["id"], "goal": text}, state=state,
                                blocked_reason=blocked_reason, conversation=conversation, run=run)
        return original, mission

    def test_cancelled_mission_settles_without_a_run_outcome(self):
        # 2026-10-25: three Builds cancelled mid-run never recorded a run
        # outcome, so their Ideas stayed in planning. A cancelled Build is
        # final; a failed one still waits for its run.
        idea, cancelled = self._claim(
            state="CANCELLED", blocked_reason="base moved: re-plan the Idea on current main", run=True)
        _, failed = self._claim("other work", blocked_reason="verification failed", run=True)
        self.assertFalse(self.service._idea_recovery_exhausted(failed.id))
        self.assertTrue(self.service._idea_recovery_exhausted(cancelled.id))
        self.assertEqual(self.service._settle_terminal_idea(cancelled.id)["settled"], "queued")
        head, _ = self.service.idea_queue.resolve_lifecycle(idea["id"])
        self.assertEqual(head.payload["status"], "queued")

    def test_exhausted_mission_settles_its_origin_idea(self):
        idea, mission = self._claim()
        result = self.service._settle_terminal_idea(mission.id)
        self.assertEqual(result["settled"], "queued")
        head, _ = self.service.idea_queue.resolve_lifecycle(idea["id"])
        self.assertEqual(head.payload["status"], "queued")
        row = self.service._mission_row(mission.id)
        self.assertTrue(self.service._idea_failure_settled(row))
        for changed in ({"run_id": "new-run"}, {"workflow_version": 99}, {"state": "RUNNING"}):
            self.assertFalse(self.service._idea_failure_settled({**row, **changed}))

    def test_a_remaining_recovery_action_blocks_settlement(self):
        idea, mission = self._claim(blocked_reason="launch failed: no slot")
        self.assertIsNone(self.service._settle_terminal_idea(mission.id))
        head, _ = self.service.idea_queue.resolve_lifecycle(idea["id"])
        self.assertEqual(head.payload["status"], "planning")

    def test_no_recommendation_is_not_exhaustion(self):
        from agentos.corrective_replan import load_contracts
        for reason in ("replan requested; waiting for revised reply", load_contracts()[0].failure_signature):
            idea, mission = self._claim(blocked_reason=reason)
            self.assertIsNone(self.service._recovery_eligibility(mission.id).recommended_action)
            if reason.startswith("replan"):
                self.assertIsNone(self.service._settle_terminal_idea(mission.id))
            else:
                payload = {**mission.payload, "writable_paths": ["src/tool.py"]}
                candidate = self._mission(payload, state="FAILED", blocked_reason=reason)
                self.assertFalse(self.service._idea_recovery_exhausted(candidate.id))
                # A workflow mission's Conversation is fixed when it is created,
                # so the same candidate is created again with its Conversation.
                conversation = self.graph.put_node("Conversation", {"turns": []}, {"creator": "test"})
                candidate = self._mission(payload, state="FAILED", blocked_reason=reason,
                                          conversation=conversation)
                self.assertFalse(self.service._idea_recovery_exhausted(candidate.id))
                from agentos.corrective_replan import ACTOR
                consumed = self.graph.put_node("Conversation", {"turns": [{"role": ACTOR, "text": load_contracts()[0].message}]}, {"creator": "test"})
                self.graph.put_edge(consumed.id, conversation.id, "supersedes")
                self.assertTrue(self.service._idea_recovery_exhausted(candidate.id))


    def test_native_policy_revalidation_and_pending_recovery(self):
        from agentos.storage.ideas import settle_terminal_mission, settlement_queue
        graph = NativeIdeaFixture()
        self.addCleanup(graph.close)
        service = MissionService.__new__(MissionService)
        service.graph = graph
        rows = {}
        service._maybe_mission_row = rows.get
        graph._idea_recovery_check = service._idea_recovery_exhausted
        idea = graph.put_node("Idea", {"text": "request", "repository_root": "/repo", "status": "planning"}, {"creator": "sam"})
        mission = graph.put_node("Mission", {"idea_id": idea.id}, {"creator": "test"})
        graph.state(mission.id, "FAILED")
        rows[mission.id] = {"state": "FAILED", "run_id": None, "blocked_reason": "failed"}
        self.assertTrue(service._idea_recovery_exhausted(mission.id))
        def recheck(identity):
            self.assertTrue(graph.transaction_active)
            rows[identity]["blocked_reason"] = "launch failed: new recovery available"
            return service._idea_recovery_exhausted(identity)
        before = graph.token()
        self.assertIsNone(settle_terminal_mission(graph, mission.id, expected_state="FAILED", blocked_reason="failed", recovery_check=recheck))
        self.assertEqual(graph.token(), before)
        rows[mission.id]["blocked_reason"] = "failed"
        receipt = graph.put_node("Receipt", {"effect": "restart_recovery"}, {"creator": "test"})
        graph.put_edge(receipt.id, mission.id, "receipt_of")
        self.assertFalse(service._idea_recovery_exhausted(mission.id))
        self.assertIsNone(settle_terminal_mission(graph, mission.id, expected_state="FAILED", blocked_reason="failed"))
        self.assertEqual(settlement_queue(graph.tx).resolve_lifecycle(idea.id)[0].id, idea.id)

    def test_an_already_settled_idea_takes_no_writer_lock(self):
        # Startup reconcile held the commit-order lock 2-25 s for each of up to
        # 1000 already-settled missions and timed out every writer (2026-10-14).
        from unittest import mock
        from agentos.storage.ideas import settle_terminal_mission
        graph = NativeIdeaFixture()
        self.addCleanup(graph.close)
        idea = graph.put_node("Idea", {"text": "request", "repository_root": "/repo", "status": "queued"}, {"creator": "sam"})
        mission = graph.put_node("Mission", {"idea_id": idea.id}, {"creator": "test"})
        graph.state(mission.id, "FAILED")
        recheck = mock.Mock(side_effect=AssertionError("the recovery check ran"))
        before = graph.token()
        with mock.patch.object(graph, "transaction", side_effect=AssertionError("a writer transaction opened")):
            self.assertIsNone(settle_terminal_mission(graph, mission.id, expected_state="FAILED",
                                                      blocked_reason="failed", recovery_check=recheck))
        self.assertEqual(graph.token(), before)

    def test_an_unsettleable_planning_idea_decides_without_the_writer_lock(self):
        # Deciding under the lock held it about 20 s per mission, 7-9 minutes
        # of every core startup (2026-10-15).
        from unittest import mock
        from agentos.storage.ideas import settle_terminal_mission
        graph = NativeIdeaFixture()
        self.addCleanup(graph.close)
        idea = graph.put_node("Idea", {"text": "request", "repository_root": "/repo", "status": "planning"}, {"creator": "sam"})
        mission = graph.put_node("Mission", {"idea_id": idea.id}, {"creator": "test"})
        graph.state(mission.id, "FAILED")
        recheck = mock.Mock(return_value=False)
        before = graph.token()
        with mock.patch.object(graph, "transaction", side_effect=AssertionError("a writer transaction opened")):
            self.assertIsNone(settle_terminal_mission(graph, mission.id, expected_state="FAILED",
                                                      blocked_reason="failed", recovery_check=recheck))
        self.assertEqual(graph.token(), before)

    def test_a_snapshot_check_that_must_write_is_decided_by_the_writer(self):
        from unittest import mock
        from agentos.idea_queue import IdeaQueue
        from agentos.storage.database import StorageError
        from agentos.storage.ideas import settle_terminal_mission
        graph = NativeIdeaFixture()
        self.addCleanup(graph.close)
        idea = graph.put_node("Idea", {"text": "request", "repository_root": "/repo", "status": "planning"}, {"creator": "sam"})
        mission = graph.put_node("Mission", {"idea_id": idea.id}, {"creator": "test"})
        graph.state(mission.id, "FAILED")
        decisions = [StorageError("storage.read_snapshot_write_forbidden"), None]
        with mock.patch.object(IdeaQueue, "_settlement_ready", side_effect=decisions) as ready:
            self.assertIsNone(settle_terminal_mission(graph, mission.id, expected_state="FAILED", blocked_reason="failed"))
        self.assertEqual(ready.call_count, 2)
        with mock.patch.object(IdeaQueue, "_settlement_ready", side_effect=StorageError("storage.other")):
            with self.assertRaisesRegex(StorageError, "storage.other"):
                settle_terminal_mission(graph, mission.id, expected_state="FAILED", blocked_reason="failed")

    def test_non_terminal_state_is_left_alone(self):
        idea, mission = self._claim(state="RUNNING")
        self.assertIsNone(self.service._settle_terminal_idea(mission.id))

    def test_set_state_settles_through_the_one_transition_path(self):
        mission = self.graph.put_node(
            "Mission", {"goal": "g"}, {"creator": "test"})
        result = SimpleNamespace(
            state="FAILED", mission_id=mission.id, effects=(), event_id=None)
        self.service.reducer = SimpleNamespace(
            apply=mock.Mock(return_value=result))
        self.service._run_effects = mock.Mock()
        self.service._withdraw_advanced_pipeline_recovery_decisions = mock.Mock()
        self.service._settle_terminal_idea = mock.Mock(return_value=None)

        self.service._set_state(mock.Mock(), mock.Mock())

        self.service._settle_terminal_idea.assert_called_once_with(mission.id)

    def test_set_state_does_not_settle_non_terminal_transitions(self):
        mission = self.graph.put_node(
            "Mission", {"goal": "g"}, {"creator": "test"})
        result = SimpleNamespace(
            state="RUNNING", mission_id=mission.id, effects=(), event_id=None)
        self.service.reducer = SimpleNamespace(
            apply=mock.Mock(return_value=result))
        self.service._run_effects = mock.Mock()
        self.service._withdraw_advanced_pipeline_recovery_decisions = mock.Mock()
        self.service._settle_terminal_idea = mock.Mock()

        self.service._set_state(mock.Mock(), mock.Mock())

        self.service._settle_terminal_idea.assert_not_called()

    def test_reconcile_idea_settlements_finds_eligible_historical_orphans(self):
        idea, mission = self._claim()
        stale = self.service.idea_queue.queue("unrelated", str(self.root), "sam")

        findings = self.service._reconcile_idea_settlements()

        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["mission"], mission.id)
        self.assertEqual(findings[0]["settled"], "queued")
        head, _ = self.service.idea_queue.resolve_lifecycle(idea["id"])
        self.assertEqual(head.payload["status"], "queued")
        untouched, _ = self.service.idea_queue.resolve_lifecycle(stale["id"])
        self.assertEqual(untouched.id, stale["id"])

    def test_startup_reconciliation_visits_only_open_ideas(self):
        # The walk once started from the newest 1,000 terminal Builds: about
        # 20 minutes of graph walks after every core restart (2026-11-26).
        idea, mission = self._claim()
        retired, old = self._claim("long settled")
        self.service.idea_queue.retire(retired["id"], "done long ago", actor="test")
        visited = []
        settle = self.service._settle_terminal_idea
        with mock.patch.object(self.service, "_settle_terminal_idea",
                               side_effect=lambda identity, **kw: visited.append(identity) or settle(identity, **kw)):
            findings = self.service._reconcile_idea_settlements()
        self.assertEqual(visited, [mission.id])
        self.assertEqual([item["mission"] for item in findings], [mission.id])
        self.assertEqual(self.service.idea_queue.resolve_lifecycle(idea["id"])[0].payload["status"], "queued")

    def test_startup_reconciliation_offers_each_family_its_newest_ended_mission(self):
        # The newest ending settles the Idea as it happens; offering every
        # older one re-walked the family per mission after each restart.
        idea, older = self._claim()
        conversation = next(node for _, node in self.graph.neighbors(older.id, edge_type="proposes",
                                                                      direction="in"))
        newer = self._mission({"idea_id": idea["id"], "goal": "ship it again"}, state="FAILED",
                              blocked_reason="verification failed", conversation=conversation)
        self.assertGreater(newer.id, older.id)
        self.assertEqual(set(self.service.idea_queue._family_mission_states(
            self.service.idea_queue.lifecycle(idea["id"])[2], allow_branches=True)), {older.id, newer.id})
        visited = []
        settle = self.service._settle_terminal_idea
        with mock.patch.object(self.service, "_settle_terminal_idea",
                               side_effect=lambda identity, **kw: visited.append(identity) or settle(identity, **kw)):
            self.service._reconcile_idea_settlements()
        self.assertEqual(visited, [newer.id])

    def test_repeated_startup_reconciliation_settles_nothing_twice(self):
        self._claim()
        first = self.service._reconcile_idea_settlements()
        self.assertEqual(len(first), 1)
        second = self.service._reconcile_idea_settlements()
        self.assertEqual(second, [])


if __name__ == "__main__":
    unittest.main()
