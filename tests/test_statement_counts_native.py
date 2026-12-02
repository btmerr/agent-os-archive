"""Statement-count regressions for the hot background reads (2026-10-08 sweep).

Live pg_stat_statements over 43 hours showed every Driver tick re-selecting
each engine's canary episode (1.24 M) and re-streaming every planning-schema
outcome (1.24 M cursors, 116 M rows), and per-row node fetches (5.73 M) from
watchdog and Brain loops, each in its own transaction. These tests count the
statements one call issues on a disposable cluster so the shapes cannot return.
The mission summary page joined the sweep on 2026-10-09 (route statement
budgets): its rows read their queue, admission, recovery and run-event facts
in sets inside the page snapshot.
"""

from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
from unittest import mock

import psycopg

from agentos.attention import Notifier
from agentos.engine_health import record_canary_event, record_planning_schema_event
from agentos.graph import GraphError
from agentos.service import MissionService
from agentos.storage import health_alerts, planning_probes
from agentos.storage.blobs import BlobStore
from agentos.storage.graph import GraphStore
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.workflow import ObservedEvent
from tests.native_case import NativeCase

ENGINES = ("claude", "codex", "grok", "kimi", "opencode", "muse")
TRANSACTION = "set_config('agentos.workspace_id'"


def neighbor_walk_head(graph, node_id):
    """The generic head walk the SQLite Graph.head_of took: the newest incoming
    ``supersedes`` source at each step, read one neighbor call at a time."""
    current = graph.require(node_id)
    for _ in range(64):
        newer = graph.neighbors(current.id, edge_type="supersedes", direction="in")
        if not newer:
            return current
        current = max((node for _, node in newer), key=lambda node: node.id)
    raise GraphError("graph.supersedes_cycle", node_id)


class Counter:
    """SQL text, fetched rows, and graph calls issued by this thread inside ``counted()``."""

    def __init__(self):
        self.statements, self.gets, self.batches, self.scans = [], 0, 0, 0
        self.rows = 0

    def matching(self, fragment):
        return sum(fragment in text for text in self.statements)

    @property
    def transactions(self):
        return self.matching(TRANSACTION)


@contextmanager
def counted():
    counter, owner = Counter(), threading.get_ident()
    originals = {cls: cls.execute for cls in (psycopg.Cursor, psycopg.ServerCursor)}
    get, get_many, scan = GraphStore.get, getattr(GraphStore, "get_many", None), GraphStore.iter_events

    def wrap(cls):
        def execute(self, query, *args, **kwargs):
            if threading.get_ident() == owner:
                counter.statements.append(str(query))
            return originals[cls](self, query, *args, **kwargs)
        return execute

    def wrap_rows(original):
        def call(self, *args, **kwargs):
            rows = original(self, *args, **kwargs)
            if threading.get_ident() == owner:
                counter.rows += len(rows) if isinstance(rows, list) else (rows is not None)
            return rows
        return call

    def counting(original, field):
        def call(self, *args, **kwargs):
            if threading.get_ident() == owner:
                setattr(counter, field, getattr(counter, field) + 1)
            return original(self, *args, **kwargs)
        return call

    with ExitStack() as stack:
        for target, name, replacement in (
                (psycopg.Cursor, "execute", wrap(psycopg.Cursor)),
                (psycopg.ServerCursor, "execute", wrap(psycopg.ServerCursor)),
                (psycopg.Cursor, "fetchall", wrap_rows(psycopg.Cursor.fetchall)),
                (psycopg.Cursor, "fetchone", wrap_rows(psycopg.Cursor.fetchone)),
                (psycopg.ServerCursor, "fetchmany", wrap_rows(psycopg.ServerCursor.fetchmany)),
                (GraphStore, "get", counting(get, "gets")),
                (GraphStore, "get_many", counting(get_many, "batches")),
                (GraphStore, "iter_events", counting(scan, "scans"))):
            if getattr(target, name, None) is not None:
                stack.enter_context(mock.patch.object(target, name, replacement))
        yield counter


class StatementCountsNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        root = Path(self.enterContext(TemporaryDirectory(prefix="statement-counts-")))
        self.persistence = persistence = PostgresServicePersistence(self.graph, notification_channels=[],
            host=self.identities.host(self.scope.workspace, "statement counts"))
        self.service = MissionService(self.graph, state_root=root, persistence=persistence,
                                      engines={}, oracle_transports={})
        self.addCleanup(self.service.notifier.close)

    def decisions(self, count):
        return [self.graph.put_node("Decision", {"title": f"Open {index}", "options": ["acknowledge"]},
                                    {"creator": "fixture"}) for index in range(count)]

    def ticking_service(self):
        service, now = self.service, time.time()
        for index in range(3):
            for engine in ENGINES:
                record_canary_event(self.graph, {"engine": engine, "passed": True, "latency_ms": 1,
                                                 "observed_at": now - 10 + index})
        for index in range(6):
            record_planning_schema_event(self.graph, ENGINES[index % 3], passed=bool(index % 2), observed_at=now + index)
        later = now + 20000
        channel = mock.Mock(channel_id="statement-counts", background_delivery=False)
        channel.deliver_notification.return_value = {"ok": True}
        service.notifier = Notifier(self.graph, channels=[channel], now=lambda: later)
        self.addCleanup(service.notifier.close)
        service.engines = {engine: mock.Mock() for engine in ENGINES}
        service.transports = {engine: mock.Mock() for engine in ENGINES}
        service.engine_capabilities = mock.Mock(return_value={})
        self.enterContext(mock.patch("agentos.service.refresh_stale_async"))
        return service, later

    def test_steady_watchdog_tick_does_not_scale_with_overdue_decisions(self):
        service, later = self.ticking_service()
        self.decisions(2)
        service.watchdog(now=later)  # records the first warnings
        with counted() as few:
            service.watchdog(now=later)
        self.decisions(6)
        service.watchdog(now=later)
        with counted() as many:
            service.watchdog(now=later)
        for tick in (few, many):
            self.assertEqual(tick.gets, 0, "per-row node fetches returned to the watchdog")
            self.assertEqual(tick.scans, 0, "planning outcomes were streamed again")
            self.assertEqual(tick.matching("WITH observations AS"), 0, "canary episodes were selected again")
        self.assertEqual(many.transactions, few.transactions)
        self.assertEqual(many.batches, few.batches)
        # Already-sent warnings: two indexed checks per card, nothing else.
        self.assertEqual(len(many.statements) - len(few.statements), 2 * 6)

    def test_canary_episode_is_reused_until_a_canary_is_recorded(self):
        graph, service = self.graph, self.service
        for passed in (True, False):
            graph.put_node("Event", {"kind": "engine.canary", "engine": "claude", "passed": passed,
                                     "failure_kind": "nonzero_exit", "error": "fixture"}, {"creator": "fixture"})
        with counted() as first:
            episode = health_alerts.current_all(service, ENGINES)
        self.assertIsNotNone(episode["claude"])
        self.assertTrue(all(episode[engine] is None for engine in ENGINES[1:]))
        self.assertEqual((first.transactions, first.matching("WITH observations AS")), (1, len(ENGINES)))
        with counted() as again:
            self.assertEqual(health_alerts.current_all(service, ENGINES), episode)
        self.assertEqual((again.transactions, again.matching("WITH observations AS")), (1, 0))
        self.assertLessEqual(len(again.statements), 8)
        graph.put_node("Event", {"kind": "engine.canary", "engine": "claude", "passed": True}, {"creator": "fixture"})
        with counted() as recovered:
            self.assertIsNone(health_alerts.current(service, "claude"))
        self.assertEqual(recovered.matching("WITH observations AS"), 1)

    def test_planning_outcomes_stream_once_per_recorded_outcome(self):
        service, persistence = self.service, self.persistence
        service.transports = {engine: object() for engine in ENGINES}
        record_planning_schema_event(self.graph, "codex", passed=False, observed_at=100.0)
        with counted() as first:
            self.assertEqual(planning_probes.schedule(persistence, service, 200000.0, {}), [])
        with counted() as again:
            self.assertEqual(planning_probes.schedule(persistence, service, 200000.0, {}), [])
        self.assertEqual((first.scans, first.transactions), (1, 1))
        self.assertEqual((again.scans, again.transactions), (0, 1))
        record_planning_schema_event(self.graph, "codex", passed=False, observed_at=101.0)
        with self.graph.database.read_snapshot(self.scope) as conn:
            table = planning_probes.latest(GraphStore(conn, self.scope, self.project, project_only=True))
        self.assertEqual(table["codex"]["consecutive_failures"], 2)

    def test_get_many_is_one_project_scoped_statement(self):
        mine = self.decisions(3)
        other = ProjectGraph(self.database, self.scope, self.private).put_node(
            "Decision", {"title": "private"}, {"creator": "fixture"})
        with counted() as read:
            found = self.graph.get_many([node.id for node in mine] + [other.id, "missing", mine[0].id])
        self.assertEqual(found, {node.id: node for node in mine})
        self.assertEqual((read.transactions, read.matching("id=ANY(")), (1, 1))
        self.assertEqual(self.graph.get_many([]), {})

    def test_head_of_walks_in_one_snapshot_like_the_graph_walk(self):
        graph = self.graph
        idea = lambda text: graph.put_node("Idea", {"text": text}, {"creator": "fixture"})
        root, older, newer = idea("root"), idea("older branch"), idea("newer branch")
        graph.put_edge(older.id, root.id, "supersedes")
        graph.put_edge(newer.id, root.id, "supersedes")
        head = idea("head")
        graph.put_edge(head.id, newer.id, "supersedes")
        with counted() as walk:
            self.assertEqual(graph.head_of(root.id), head)
        # One node read, then one indexed step per revision (the last finds none).
        self.assertEqual((walk.transactions, walk.gets, walk.matching("e.type='supersedes'")), (1, 1, 3))
        self.assertEqual(graph.head_of(root.id), neighbor_walk_head(graph, root.id))
        self.assertEqual(graph.head_of(head.id), head)
        with self.assertRaises(GraphError) as missing:
            graph.head_of("missing")
        self.assertEqual(missing.exception.code, "graph.node_not_found")

    def test_board_decisions_read_their_nodes_in_two_batches(self):
        service = self.service
        missions = [self.mission(f"board-{index}") for index in range(3)]
        cards = [self.graph.put_node("Decision", {"title": f"card {index}", "options": ["yes"],
                                                  "target": {"mission_id": mission.id}}, {"creator": "fixture"})
                 for index, mission in enumerate(missions)]
        entries = [{"decision_id": card.id, "title": card.payload["title"], "options": ["yes"]} for card in cards]
        with mock.patch.object(service, "open_decisions", return_value=entries), \
                mock.patch("agentos.service.decision_in_repository", return_value=(None, True)), counted() as board:
            rows = service._operator_board_decisions("/fixture", set())
        self.assertEqual([row["mission_id"] for row in rows], [mission.id for mission in missions])
        self.assertEqual((board.gets, board.batches), (0, 2))

    def answered_cards(self, count, options=("yes",)):
        with self.graph.transaction() as tx:
            for index in range(count):
                card = tx.put_node("Decision", {"title": f"Answered {index}", "options": list(options)},
                                   {"creator": "fixture"})
                answer = tx.put_node("Answer", {"choice": options[0]}, {"creator": "fixture"})
                tx.put_edge(answer.id, card.id, "answers")

    def open_ids(self):
        return [card["decision_id"] for card in self.service.open_decisions()]

    def test_old_unanswered_card_stays_open_behind_newer_answered_cards(self):
        old = self.graph.put_node("Decision", {"title": "Old card", "options": ["yes", "no"]},
                                  {"creator": "fixture"})
        self.answered_cards(150)
        self.assertEqual(self.open_ids(), [old.id])

    def test_answered_optionless_and_ceiling_cards_stay_closed_at_any_age(self):
        creator = {"creator": "fixture"}

        def excluded():
            with self.graph.transaction() as tx:
                card = tx.put_node("Decision", {"title": "Answered", "options": ["yes"]}, creator)
                tx.put_edge(tx.put_node("Answer", {"choice": "yes"}, creator).id, card.id, "answers")
                for options in (None, [], [1, {}], [""], ["\t"], "approve"):
                    tx.put_node("Decision", {"title": "History", "options": options}, creator)
                tx.put_node("Decision", {"kind": "ceiling_amendment", "title": "Ceiling",
                                         "options": ["approve"]}, creator)

        excluded()
        old = self.graph.put_node("Decision", {"title": "Old open", "options": ["yes"]}, creator)
        with self.graph.transaction() as tx:
            for index in range(150):
                tx.put_node("Decision", {"title": f"Receipt {index}"}, creator)
        excluded()
        recent = self.graph.put_node("Decision", {"title": "Recent open", "options": ["yes"]}, creator)
        self.assertEqual(self.open_ids(), [recent.id, old.id])

    def test_decision_candidates_is_one_complete_newest_first_statement(self):
        from agentos.storage import node_reads
        creator = {"creator": "fixture"}
        with self.graph.transaction() as tx:
            wanted = []
            for index in range(node_reads.LARGE_DECISION_BACKLOG + 1):
                wanted.append(tx.put_node("Decision", {"title": f"Open {index}", "options": ["yes"]}, creator).id)
                if index % 50 == 0:
                    tx.put_node("Decision", {"title": f"History {index}", "options": []}, creator)
                    tx.put_node("Decision", {"kind": "ceiling_amendment", "options": ["approve"]}, creator)
        self.answered_cards(3)
        with counted() as read, self.assertLogs(node_reads.__name__, "WARNING") as logged:
            candidates = node_reads.decision_candidates(self.graph)
        self.assertEqual([node.id for node in candidates], wanted[::-1])
        self.assertEqual((read.transactions, read.matching("type='Decision'")), (1, 1))
        self.assertEqual(read.matching("graph_nodes"), 1)
        # The answer test runs before any document is opened (655 ms -> 98 ms live).
        self.assertEqual(read.matching("WITH unanswered AS MATERIALIZED"), 1)
        self.assertEqual(len(logged.records), 1)
        self.assertIn(f"count={len(wanted)}", logged.output[0])
        self.graph.put_edge(self.graph.put_node("Answer", {"choice": "yes"}, creator).id, wanted[0], "answers")
        with self.assertNoLogs(node_reads.__name__, "WARNING"):
            self.assertEqual([node.id for node in node_reads.decision_candidates(self.graph)], wanted[:0:-1])

    def test_named_goal_targets_are_one_batched_read(self):
        from agentos.brain_autopilot import named_goal_target_nodes
        ideas = [self.graph.put_node("Idea", {"text": str(index)}, {"creator": "fixture"}) for index in range(4)]
        brain = SimpleNamespace(graph=self.graph, _node_in_repository=lambda node: True,
                                _named_goal_target_ids=lambda intent: [idea.id for idea in ideas] + ["missing"])
        with counted() as read:
            self.assertEqual(named_goal_target_nodes(brain, None), ideas)
        self.assertEqual((read.gets, read.batches, read.transactions), (0, 1, 1))


@contextmanager
def unbatched():
    """The same projections with every request-scoped fact read one at a time."""
    from agentos.storage import read_batch

    @contextmanager
    def inert(graph):
        yield read_batch.Facts(graph)
    with mock.patch.object(read_batch, "batch", inert):
        yield


class OpenDecisionReadsNativeTest(NativeCase):
    """GET decisions and GET brain/status read each open card's facts in sets."""

    def setUp(self):
        super().setUp()
        from agentos.storage.service_jobs import ServiceJobs
        from tools.postgres_http_context_proof import inert_brain
        root = Path(self.enterContext(TemporaryDirectory(prefix="open-decision-reads-"))).resolve()
        self.repository = root / "repository"
        self.repository.mkdir()
        self.service = MissionService(self.graph, state_root=root / "state", engines={}, oracle_transports={},
            persistence=PostgresServicePersistence(self.graph, notification_channels=[], blobs=BlobStore(root / "blobs"),
                host=self.identities.host(self.scope.workspace, "open decision reads")))
        self.addCleanup(self.service.notifier.close)
        self.jobs = ServiceJobs(self.service)
        self.addCleanup(self.jobs.close)
        self.runtime = inert_brain(self.service, self.jobs, self.repository)
        self.cards = 0

    def add_cards(self, count):
        """Mission cards with runs, revised usage and queue entries; Idea, answered and merge cards."""
        graph, creator, root = self.graph, {"creator": "fixture"}, str(self.repository)
        for _ in range(count):
            index, self.cards = self.cards, self.cards + 1
            mission = self.mission(f"card-{index}", payload={"repository": {"root": root}})
            if index % 2:
                self.advance(mission.id, ("APPROVED", "approve"))
                graph.enter_queue(mission.id, "2026-10-08T12:00:00+00:00")
            run = graph.put_node("Run", {"engine": "codex"}, creator)
            graph.put_edge(mission.id, run.id, "executed_as")
            usage = graph.put_node("Event", {"kind": "run.usage", "engine": "codex", "tokens": 10 + index,
                                             "cost_usd": 0.25}, creator)
            graph.put_edge(run.id, usage.id, "produced")
            if index % 3 == 0:
                revised = graph.put_node("Event", {"kind": "run.usage", "engine": "codex", "tokens": 20 + index,
                                                   "cost_usd": 0.5}, creator)
                graph.put_edge(revised.id, usage.id, "supersedes")
            options = ["approve", "reject"] if index % 4 == 0 else ["yes", "no"]
            card = graph.put_node("Decision", {"title": f"Card {index}", "options": options,
                                               "target": {"mission_id": mission.id}}, creator)
            graph.put_edge(card.id, mission.id, "decides")
        idea = graph.put_node("Idea", {"text": "Idea card", "repository": {"root": root}}, creator)
        card = graph.put_node("Decision", {"title": "Idea card", "options": ["yes"], "idea_id": idea.id}, creator)
        graph.put_edge(card.id, idea.id, "decides")
        answered = graph.put_node("Decision", {"title": "Answered", "options": ["yes"]}, creator)
        answer = graph.put_node("Answer", {"choice": "yes"}, creator)
        graph.put_edge(answer.id, answered.id, "answers")
        blocked = self.mission(f"blocked-{self.cards}", payload={"repository": {"root": root}})
        card = graph.put_node("Decision", {"kind": "auto_merge_blocked", "title": "Auto-merge blocked: fixture",
                                           "options": ["retry"]}, creator)
        graph.put_edge(card.id, blocked.id, "decides")

    def status(self):
        from agentos.storage.http_brain import ScopedBrain
        return ScopedBrain(self.runtime, self.service, self.jobs).status()

    def projections(self):
        return (self.service.open_decisions(), self.service.repository_open_decisions(str(self.repository)),
                self.status())

    def test_batched_projections_match_one_at_a_time_reads(self):
        import json
        self.add_cards(6)
        # wait_age_seconds reads datetime.now(), not time.time(); pin it too or the
        # two reads differ by one second across a boundary (deploy gate, 2026-10-08).
        with mock.patch("time.time", return_value=1_791_500_000.0), \
                mock.patch("agentos.admission.wait_age_seconds", return_value=60), \
                mock.patch("agentos.service.wait_age_seconds", return_value=60):
            batched = self.projections()
            with unbatched():
                plain = self.projections()
        self.assertEqual(len(batched[0]), 8)
        self.assertEqual(json.dumps(batched, default=str), json.dumps(plain, default=str))

    def test_open_decision_reads_do_not_grow_with_cards(self):
        self.add_cards(2)
        self.projections()  # process-wide engine caches hydrate once
        with counted() as few_cards:
            self.service.open_decisions()
        with counted() as few_status:
            self.status()
        self.add_cards(6)
        with counted() as many_cards:
            self.service.open_decisions()
        with counted() as many_status:
            self.status()
        for few, many in ((few_cards, many_cards), (few_status, many_status)):
            self.assertEqual(len(many.statements), len(few.statements))
            self.assertEqual(many.gets, 0)
        self.assertLessEqual(len(many_cards.statements), 40)
        self.assertLessEqual(len(many_status.statements), 150)


class MissionPageReadsNativeTest(NativeCase):
    """GET missions reads each row's projection facts in sets, in one snapshot.

    The summary rows read the queue entry, admission assessment, successor
    and disposition edges, the run's produced/reviewed events and the node
    rows one Mission at a time; the page read batch covers the whole page
    with one statement per kind, so these tests pin the batched output to
    the one-at-a-time output and the flat statement count. Rows whose
    projections never read events — RUNNING above all — must not fetch them
    at all, so a busy run's history cannot widen the page read.
    """

    def setUp(self):
        super().setUp()
        root = Path(self.enterContext(TemporaryDirectory(prefix="mission-page-reads-"))).resolve()
        self.service = MissionService(self.graph, state_root=root, engines={}, oracle_transports={},
            persistence=PostgresServicePersistence(self.graph, notification_channels=[],
                host=self.identities.host(self.scope.workspace, "mission page reads")))
        self.addCleanup(self.service.notifier.close)
        self.cards = 0

    #: One of every state the page renders; index % len(STATES) picks a row's
    #: state, and (index // len(STATES)) % 2 alternates the disposition branch.
    STATES = ("SPEC_READY", "APPROVED", "RUNNING", "VERIFYING", "REVIEWING",
              "FAILED", "DRAFT_READY", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED")

    def add_missions(self, count, *, runs=True):
        """Missions in every reachable state, with runs, events, queue and recovery edges.

        With runs=False the launch records no run_id, which keeps the mutable
        process-registry liveness read out of a page: that read is deliberately
        per-row (it records live-process state, not snapshot facts).
        """
        graph, creator = self.graph, {"creator": "fixture"}
        for _ in range(count):
            index, self.cards = self.cards, self.cards + 1
            mission = self.mission(f"page-{index:03d}")
            state = self.STATES[index % len(self.STATES)]
            if state == "SPEC_READY":
                continue
            self.advance(mission.id, ("APPROVED", "approve"))
            if state == "APPROVED":
                if index % 2 == 0:
                    graph.enter_queue(mission.id, "2026-10-08T12:00:00+00:00")
                continue
            run = graph.put_node("Run", {"engine": "codex", "mission_id": mission.id}, creator)
            self.workflow.apply(graph.scope, graph.project, ObservedEvent(
                mission_id=mission.id, to_state="RUNNING", trigger="launch",
                expected_version=1, run_id=run.id if runs else None), key=f"{mission.id}:launch")
            for step in range(2):
                event = graph.put_node("Event", {"kind": "fixture.progress", "step": step}, creator)
                graph.put_edge(run.id, event.id, "produced")
            if state == "RUNNING":
                continue
            self.advance(mission.id, ("VERIFYING", "verify_begin"))
            if state == "VERIFYING":
                self._pipeline_events(run, resumed=False)
            elif state == "REVIEWING":
                self.advance(mission.id, ("REVIEWING", "review_begin"))
                self._pipeline_events(run, resumed=True)
            else:
                self.advance(mission.id, ("REVIEWING", "review_begin"))
                if state == "FAILED":
                    self.advance(mission.id, ("FAILED", "overseer_blocked",
                                              "overseer blocked: fixture review"))
                elif state == "RECOVERY_REQUIRED":
                    self.advance(mission.id, ("RECOVERY_REQUIRED", "overseer_blocked",
                                              "overseer blocked: fixture review"))
                elif state == "DRAFT_READY":
                    self.advance(mission.id, ("DRAFT_READY", "delivered"))
                    observed = graph.put_node("Event", {"kind": "delivery.pull_request_observed",
                        "readiness": "conflicting"}, creator)
                    graph.put_edge(run.id, observed.id, "produced")
                    if (index // len(self.STATES)) % 2 == 1:
                        # A newer clear observation outranks the conflict.
                        observed = graph.put_node("Event", {"kind": "delivery.pull_request_observed",
                            "readiness": "clear"}, creator)
                        graph.put_edge(run.id, observed.id, "produced")
                    continue
                else:  # RECOMPOSE_BLOCKED
                    self.advance(mission.id, ("DRAFT_READY", "delivered"),
                                 ("RECOMPOSE_BLOCKED", "verification_failed",
                                  "fixture recompose stayed red"))
                self._pipeline_events(run, resumed=False)
                decision = graph.put_node("Decision", {"kind": "fix_exhausted_disposition",
                    "failure_cause": "fixture failure", "severity": "light"}, creator)
                graph.put_edge(decision.id, mission.id, "decides")
                if (index // len(self.STATES)) % 2 == 0:
                    answer = graph.put_node("Answer", {"choice": "replan"}, creator)
                    graph.put_edge(answer.id, decision.id, "answers")
                else:
                    successor = self.mission(f"page-{index:03d}-successor")
                    graph.put_edge(successor.id, mission.id, "supersedes")
                review = graph.put_node("Review", {"approve": True, "head_commit": "f" * 40}, creator)
                graph.put_edge(run.id, review.id, "reviewed_by")

    def _pipeline_events(self, run, *, resumed):
        """An interrupted journal-write event (and optionally its resume) on a run."""
        graph, creator = self.graph, {"creator": "fixture"}
        interrupted = graph.put_node("Event",
            {"kind": "pipeline.journal_write_interrupted",
             "recovery": {"stage": "review_persistence", "outcome": "interrupted"}}, creator)
        graph.put_edge(run.id, interrupted.id, "produced")
        if resumed:
            resumed_node = graph.put_node("Event", {"kind": "recovery.pipeline_resumed"}, creator)
            graph.put_edge(run.id, resumed_node.id, "produced")

    def compact_page(self, **page):
        from agentos.server import compact_mission_page
        return compact_mission_page(self.service.mission_summary_page(**page))

    def test_batched_page_matches_one_at_a_time_reads(self):
        import json
        self.add_missions(27)
        # wait_age_seconds reads datetime.now(), not time.time(); pin both or
        # the two reads differ by one second across a boundary (deploy gate,
        # 2026-10-08). The integrity envelope ages between any two calls, so
        # the comparison covers the mission rows and the pagination block,
        # which is what the batching change touches.
        with mock.patch("time.time", return_value=1_791_500_000.0), \
                mock.patch("agentos.admission.wait_age_seconds", return_value=60), \
                mock.patch("agentos.service.wait_age_seconds", return_value=60):
            batched_full = self.service.mission_summary_page(limit=30)
            batched = self.compact_page(limit=30)
            with unbatched():
                plain_full = self.service.mission_summary_page(limit=30)
                plain = self.compact_page(limit=30)
        # 27 cycled missions plus one successor Mission for each superseded
        # disposition decision in cycle 1, spanning every workflow state.
        self.assertEqual(len(batched["missions"]), 30)
        self.assertEqual({row["state"] for row in batched["missions"]},
                         set(self.STATES))
        for page in (batched, plain, batched_full, plain_full):
            page.pop("integrity")
        self.assertEqual(json.dumps(batched, default=str), json.dumps(plain, default=str))
        self.assertEqual(json.dumps(batched_full, default=str), json.dumps(plain_full, default=str))

    def test_running_runs_read_no_events(self):
        """A RUNNING run's event history never enters the page read.

        The RUNNING row's event count comes from the SQL count in facts();
        the batch must not fetch the run's produced events. Fetched rows are
        counted, not timed: 800 events added to the running run change
        nothing the page reads.
        """
        graph, creator = self.graph, {"creator": "fixture"}
        mission = self.mission("page-running")
        self.advance(mission.id, ("APPROVED", "approve"))
        run = graph.put_node("Run", {"engine": "codex", "mission_id": mission.id}, creator)
        self.workflow.apply(graph.scope, graph.project, ObservedEvent(
            mission_id=mission.id, to_state="RUNNING", trigger="launch",
            expected_version=1, run_id=run.id), key=f"{mission.id}:launch")
        event = graph.put_node("Event", {"kind": "fixture.progress", "step": 0}, creator)
        graph.put_edge(run.id, event.id, "produced")
        self.compact_page(limit=10)  # process-wide engine caches hydrate once
        with counted() as few:
            self.compact_page(limit=10)
        for step in range(800):
            event = graph.put_node("Event", {"kind": "fixture.progress", "step": step + 1}, creator)
            graph.put_edge(run.id, event.id, "produced")
        with counted() as many:
            page = self.compact_page(limit=10)
        self.assertEqual([row["mission_id"] for row in page["missions"]], [mission.id])
        self.assertEqual(many.rows, few.rows)

    def test_failed_rows_add_only_the_live_registry_read_per_row(self):
        """With runs, each failed-class row adds only the live registry liveness read.

        That read runs as a nested savepoint inside the page snapshot. It
        stays per-row because batching it needs a registry method that keeps
        its worker-fence and reconciliation refusals. This pins the per-row
        limit: one more full cycle adds three failed-class rows (FAILED,
        RECOVERY_REQUIRED, RECOMPOSE_BLOCKED) and nothing else per row.
        """
        self.add_missions(9)
        self.compact_page(limit=30)  # process-wide engine caches hydrate once
        with counted() as few:
            self.compact_page(limit=30)
        self.add_missions(9)
        with counted() as many:
            page = self.compact_page(limit=30)
        self.assertEqual(len(page["missions"]), 21)
        self.assertEqual(len(many.statements) - len(few.statements), 9)

    def test_mission_page_reads_do_not_grow_with_rows(self):
        self.add_missions(9, runs=False)
        self.compact_page(limit=20)  # process-wide engine caches hydrate once
        with counted() as few:
            self.compact_page(limit=20)
        self.add_missions(18, runs=False)
        with counted() as many:
            page = self.compact_page(limit=20)
        self.assertEqual(len(page["missions"]), 20)
        self.assertEqual(len(many.statements), len(few.statements))
        self.assertEqual((few.gets, many.gets), (0, 0))

    def test_missing_run_anchor_still_refused(self):
        """A row whose run anchor does not exist keeps the graph.node_missing refusal.

        The per-row ``neighbors`` read raises ``graph.node_missing`` for an
        absent anchor; the page batch must record no fact for a missing
        anchor (as ``project_neighbors_many`` does), or that refusal silently
        becomes an empty list. The workflow store validates run_id, so the
        dangling row is written directly, the shape a restore bug could leave.
        """
        mission = self.mission("page-dangling-run")
        self.advance(mission.id, ("APPROVED", "approve"))
        run = self.graph.put_node("Run", {"engine": "codex", "mission_id": mission.id},
                                  {"creator": "fixture"})
        self.workflow.apply(self.graph.scope, self.graph.project, ObservedEvent(
            mission_id=mission.id, to_state="RUNNING", trigger="launch",
            expected_version=1, run_id=run.id), key=f"{mission.id}:launch")
        self.advance(mission.id, ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
                     ("DRAFT_READY", "delivered"))
        with self.database.transaction(self.scope) as conn:
            conn.execute("UPDATE missions SET run_id=%s WHERE workspace_id=%s AND project_id=%s AND id=%s",
                         ("run-never-written", self.scope.workspace, self.project, mission.id))
        with self.assertRaises(GraphError) as caught:
            self.service.mission_summary_page(limit=10)
        self.assertEqual(caught.exception.code, "graph.node_missing")
        self.assertEqual(caught.exception.detail, "run-never-written")


def plan_nodes(plan):
    yield plan
    for child in plan.get("Plans", ()):
        yield from plan_nodes(child)


class GroomResultReuseNativeTest(NativeCase):
    """The grooming read is repeated only when something the matcher reads changed.

    2026-11-13: every five-minute sweep read the whole graph again, about 30 s
    of disk reads on the idle core, and other queries waited on the disk past
    their 5 s limit (95 statement timeouts in 20 hours, no Build running).
    """

    creator = {"creator": "fixture"}

    def setUp(self):
        super().setUp()
        from agentos.storage import groom_reads
        groom_reads._RESULTS.clear()
        groom_reads._SEEN.clear()
        # The fixture's nodes are new; the settling rule has its own test.
        settle = mock.patch.object(groom_reads, "SETTLE_SECONDS", 0.0)
        settle.start()
        self.addCleanup(settle.stop)
        self.idea = self.node("Idea", text="Document the fixture", status="queued", repository_root="/fixture")
        self.run, self.pull = self.node("Run", engine="codex"), self.node("PullRequest", number=1)
        self.graph.put_edge(self.run.id, self.pull.id, "delivered_as")

    def node(self, type, **payload):
        return self.graph.put_node(type, payload, self.creator)

    def groom(self):
        """(result, number of whole-table reads the pass made)."""
        from agentos.storage import groom_reads
        with mock.patch.object(groom_reads, "complete_rows", wraps=groom_reads.complete_rows) as reads:
            result = groom_reads.load(self.graph, canonical_repository_identity=lambda root: root)
        return result, reads.call_count

    def test_a_pass_with_nothing_new_for_the_matcher_reads_no_table(self):
        first, reads = self.groom()
        self.assertGreater(reads, 0)
        # What a sweep itself writes, and what a running system appends all the time.
        receipt = self.node("Receipt", effect="queue_groom", summary={})
        self.graph.put_edge(receipt.id, self.run.id, "receipt_of")
        event = self.node("Event", kind="fixture.progress")
        self.graph.put_edge(self.run.id, event.id, "produced")
        self.node("Decision", title="Infra watchdog: fixture", options=["acknowledge"])
        # derived_from edges the matcher does not read (290 of the last 400 edges on the core).
        memory = self.node("Memory", text="fixture")
        self.graph.put_edge(memory.id, receipt.id, "derived_from")
        self.graph.put_edge(event.id, self.idea.id, "derived_from")
        again, reads = self.groom()
        self.assertEqual(reads, 0)
        self.assertEqual(again, first)
        again[0].append("changed by the caller")
        self.assertEqual(self.groom()[0], first, "a caller cannot change the stored result")

    def test_each_input_of_the_matcher_makes_the_next_pass_read_again(self):
        from agentos import queue_groom
        self.groom()
        changes = (
            lambda: self.node("Idea", text="Another fixture", status="queued", repository_root="/fixture"),
            lambda: self.node("Conversation", turns=[]),
            lambda: self.node("Mission", goal="fixture"),
            lambda: self.node("Run", engine="claude"),
            lambda: self.node("PullRequest", number=2),
            lambda: self.node("Receipt", effect="merge", sha="a" * 40),
            lambda: self.node("Decision", kind=queue_groom.RETIREMENT_BATCH_KIND, title="batch", candidates=[]),
            lambda: self.graph.put_edge(self.node("Mission", goal="successor").id,
                                        self.node("Mission", goal="predecessor").id, "supersedes"),
        )
        for index, change in enumerate(changes):
            with self.subTest(change=index):
                change()
                self.assertGreater(self.groom()[1], 0)
                self.assertEqual(self.groom()[1], 0)
        merge = self.node("Receipt", effect="merge", sha="b" * 40)
        self.groom()
        self.graph.put_edge(merge.id, self.pull.id, "receipt_of")
        self.assertGreater(self.groom()[1], 0, "a merge Receipt's own edge is an input")

    def test_a_changed_pass_reads_only_new_nodes_and_edges(self):
        # 2026-11-25: almost every pass on a busy core saw a new Run or
        # Conversation and read every projection and edge again (6 s a pass).
        from agentos.storage import groom_reads
        self.groom()
        conversation = self.node("Conversation", status="planned", turns=["t" * 1000])
        self.graph.put_edge(conversation.id, self.idea.id, "derived_from")
        with mock.patch.object(groom_reads, "_projected", wraps=groom_reads._projected) as projected, \
                mock.patch.object(groom_reads, "_edges", wraps=groom_reads._edges) as edges:
            incremental, _ = self.groom()
        self.assertEqual(projected.call_args.args[2], [conversation.id])
        after, through = edges.call_args.args[2:]
        self.assertGreater(after, 0)
        self.assertEqual(through - after, 1)
        groom_reads._RESULTS.clear()
        groom_reads._SEEN.clear()
        complete, _ = self.groom()
        self.assertEqual(incremental, complete)

    def test_a_stored_result_is_still_refused_over_the_size_limit(self):
        # The release check caught this on 2026-11-13: a pass that reused its
        # result skipped the refusal that tools/postgres_groom_sweep_proof.py pins.
        from agentos.storage import groom_reads
        from agentos.storage.database import StorageError
        self.groom()
        with mock.patch.object(groom_reads, "observation_budget", return_value=0):
            with self.assertRaises(StorageError) as caught:
                self.groom()
        self.assertEqual(str(caught.exception), "storage.groom_observation_limit")
        self.assertEqual(self.groom()[1], 0, "the stored result is still good under the real limit")

    def test_a_result_read_while_a_new_node_may_still_get_its_edges_is_not_stored(self):
        from agentos.storage import groom_reads
        with mock.patch.object(groom_reads, "SETTLE_SECONDS", 120.0):
            self.assertGreater(self.groom()[1], 0)
            self.assertGreater(self.groom()[1], 0, "the fixture's nodes are seconds old")
            later = time.time() + 121
            with mock.patch.object(groom_reads.time, "time", return_value=later):
                self.assertGreater(self.groom()[1], 0)
                self.assertEqual(self.groom()[1], 0)
            import json
            key = json.dumps([[self.idea.id, None], [], [], None, []])
            self.assertFalse(groom_reads.settled(key, now=time.time()))
            self.assertTrue(groom_reads.settled(key, now=time.time() + 121))
            self.assertTrue(groom_reads.settled(json.dumps([[None], [], [], None, []])))
            # Run ids are lower case on the core; the newest node decides, not string order.
            old_run = "01m76mp5z60bfwmvxyw11ar437"
            self.assertTrue(groom_reads.settled(json.dumps([["01M76XW8EKSH634CPTY6TBH3QW", old_run], [], [], None, []]),
                                                now=time.time()))
            new_run = self.idea.id.lower()
            self.assertFalse(groom_reads.settled(json.dumps([["01M76XW8EKSH634CPTY6TBH3QW", new_run], [], [], None, []]),
                                                 now=time.time()))
            self.assertFalse(groom_reads.settled(json.dumps([["not-a-ulid"], [], [], None, []])))

    def test_a_stored_result_is_read_again_after_its_time_limit(self):
        from agentos.storage import groom_reads
        self.groom()
        later = time.monotonic() + groom_reads.RESULT_SECONDS + 1
        with mock.patch.object(groom_reads.time, "monotonic", return_value=later):
            self.assertGreater(self.groom()[1], 0)

    def test_the_key_is_read_through_indexes_as_the_runtime_role(self):
        from agentos.storage import groom_reads
        ran = []
        recording = SimpleNamespace(execute=lambda query, params: ran.append((query, params)) or
                                    SimpleNamespace(fetchone=lambda: {"nodes": [], "receipts": [], "decisions": [],
                                                                      "links": None, "receipt_links": []}))
        groom_reads.inputs_key(recording, self.graph)
        (query, params), = ran
        with self.database.read_snapshot(self.scope) as conn:
            # With sequential scans priced out, one remains only where row
            # security leaves no index usable for that part of the key.
            conn.execute("SET LOCAL enable_seqscan=off")
            plan = conn.execute("EXPLAIN (FORMAT JSON) " + query, params).fetchone()["QUERY PLAN"]
        scans = [node for node in plan_nodes(plan[0]["Plan"]) if node.get("Relation Name") in ("graph_nodes", "graph_edges")]
        self.assertTrue(scans)
        self.assertEqual([node["Node Type"] for node in scans if node["Node Type"] == "Seq Scan"], [], scans)


class ProjectEdgeGuardNativeTest(NativeCase):
    """Cross-project edge guards; the workspace form reads flagged edges only.

    Every queue-groom read checked all 1.35 M asserted workspace edges for
    one that crosses the project. Schema version 34 flags such edges as they
    are written (graph_edges.query_foreign), and the shared guard in
    agentos.storage.ideas reads only those, with the original predicate.
    """

    creator = {"creator": "fixture"}

    def node(self, type, **payload):
        return self.graph.put_node(type, payload, self.creator)

    def foreign_edge(self, src, dst, type):
        """An edge between this project's nodes, written for the private project."""
        with self.database.transaction(self.scope) as conn:
            return GraphStore(conn, self.scope, self.private).put_edge(src, dst, type)

    def flagged(self):
        return {row[0] for row in self.admin.execute("SELECT id FROM agentos.graph_edges "
                "WHERE workspace_id=%s AND query_foreign", (self.scope.workspace,)).fetchall()}

    def groom(self):
        from agentos.storage import groom_reads
        return groom_reads.load(self.graph, canonical_repository_identity=lambda root: root)

    def assert_refused(self, code, read, *args):
        from agentos.storage.database import StorageError
        with self.assertRaises(StorageError) as caught:
            read(*args)
        self.assertEqual(str(caught.exception), code)

    def test_cross_project_edges_still_raise_each_guard_code(self):
        from agentos.storage.delivery_settlement import related
        from agentos.storage.ideas import decision_targets
        run, pull, other = self.node("Run", engine="codex"), self.node("PullRequest", number=1), self.node("PullRequest", number=2)
        decision, answer = self.node("Decision", title="card", options=["yes"]), self.node("Answer", choice="yes")
        event = self.node("Event", kind="fixture.progress")
        clean = self.graph.put_edge(run.id, pull.id, "delivered_as")
        self.groom()
        with self.graph.transaction() as tx:
            self.assertEqual(decision_targets(tx, decision.id, "answers", "in"), [])
            self.assertEqual(related(tx, run.id, "produced"), [])
            self.assertEqual([node.id for node in related(tx, run.id, "delivered_as")], [pull.id])
        crossing = [self.foreign_edge(answer.id, decision.id, "answers"), self.foreign_edge(run.id, event.id, "produced")]
        self.groom()  # neither type is one the matcher reads
        with self.graph.transaction() as tx:
            self.assert_refused("storage.groom_decision_project_mismatch", decision_targets, tx, decision.id, "answers", "in")
        with self.graph.transaction() as tx:
            self.assert_refused("storage.delivery_project_mismatch", related, tx, run.id, "produced")
        crossing.append(self.foreign_edge(run.id, other.id, "delivered_as"))
        self.assert_refused("storage.groom_observation_project_mismatch", self.groom)
        self.assertEqual(self.flagged(), {edge.id for edge in crossing})
        self.assertNotIn(clean.id, self.flagged())

    def clean_edges(self, count):
        with self.graph.transaction() as tx:
            run = tx.put_node("Run", {"engine": "codex"}, self.creator)
            for index in range(count):
                tx.put_edge(run.id, tx.put_node("PullRequest", {"number": index}, self.creator).id, "delivered_as")

    def guard_scans(self):
        """graph_edges plan nodes of the guard groom_reads.load ran, analyzed as the runtime role."""
        from agentos.storage import groom_reads, ideas
        with mock.patch.object(groom_reads, "require_project_edges", wraps=ideas.require_project_edges) as guard:
            self.groom()
        (_, scope, project, code), options = guard.call_args
        ran = []
        recording = SimpleNamespace(execute=lambda query, params: ran.append((query, params)) or
                                    SimpleNamespace(fetchone=lambda: None))
        ideas.require_project_edges(recording, scope, project, code, **options)
        (query, params), = ran
        self.assertIn("query_foreign", query)
        with self.database.read_snapshot(self.scope) as conn:
            plan = conn.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + query, params).fetchone()["QUERY PLAN"]
        return list(plan_nodes(plan[0]["Plan"]))

    def test_workspace_guard_reads_do_not_grow_with_clean_edges(self):
        # One flagged edge that does not touch this project: the guard reads it
        # and nothing else, however many clean edges the workspace holds.
        third = self.identities.project(self.scope.workspace, "third")
        self.identities.membership(self.scope.workspace, third, self.scope.principal, "owner")
        elsewhere = ProjectGraph(self.database, self.scope, self.private)
        run, pull = (elsewhere.put_node(type, {}, self.creator) for type in ("Run", "PullRequest"))
        with self.database.transaction(self.scope) as conn:
            flagged = GraphStore(conn, self.scope, third).put_edge(run.id, pull.id, "delivered_as")
        self.assertEqual(self.flagged(), {flagged.id})
        self.clean_edges(10)
        measured = {}
        for total in (10, 400):
            if total > 10:
                self.clean_edges(total - 10)
            # Both stale statistics and fresh statistics must use the partial index.
            for analyzed in (False, True):
                with self.subTest(clean=total, analyzed=analyzed):
                    if analyzed:
                        self.admin.execute("ANALYZE agentos.graph_edges")
                    nodes = self.guard_scans()
                    self.assertTrue(any(node.get("Index Name") == "graph_foreign_edges" for node in nodes))
                    scans = [node for node in nodes if node.get("Relation Name") == "graph_edges"]
                    self.assertTrue(scans)
                    self.assertFalse(any(node["Node Type"] == "Seq Scan" for node in scans), scans)
                    measured[total, analyzed] = sum(
                        node["Actual Rows"] * node["Actual Loops"] + node.get("Rows Removed by Filter", 0)
                        + node.get("Rows Removed by Index Recheck", 0) for node in scans)
        self.assertEqual(self.admin.execute("SELECT count(*) FROM agentos.graph_edges WHERE workspace_id=%s "
                                            "AND project_id=%s", (self.scope.workspace, self.project)).fetchone()[0], 400)
        self.assertEqual(set(measured.values()), {1}, measured)

    def test_version_34_rerun_reports_an_edge_whose_flag_was_cleared(self):
        from agentos.storage import schema
        run, pull, other = self.node("Run", engine="codex"), self.node("PullRequest", number=1), self.node("PullRequest", number=2)
        self.graph.put_edge(run.id, pull.id, "delivered_as")
        foreign = self.foreign_edge(run.id, other.id, "delivered_as")
        self.assertEqual(self.flagged(), {foreign.id})
        with self.admin.transaction():
            self.admin.execute("ALTER TABLE agentos.graph_edges DISABLE TRIGGER graph_work_edge")
            self.admin.execute("UPDATE agentos.graph_edges SET query_foreign=false WHERE workspace_id=%s",
                               (self.scope.workspace,))
            self.admin.execute("ALTER TABLE agentos.graph_edges ENABLE TRIGGER graph_work_edge")
        self.assertEqual(self.flagged(), set())
        self.groom()  # the guard reads flagged edges only
        with self.admin.transaction():
            self.admin.execute("DELETE FROM agentos.schema_versions WHERE version=34")
            schema.install(self.admin, runtime_role="aos_runtime")
            schema._upgrade_v34(self.admin)
        self.assertEqual(self.admin.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version")
                         .fetchall(), schema.expected_versions())
        self.assertEqual(self.flagged(), {foreign.id})
        self.assert_refused("storage.groom_observation_project_mismatch", self.groom)

    def test_moving_an_endpoint_to_another_project_reports_its_edges(self):
        run, pull = self.node("Run", engine="codex"), self.node("PullRequest", number=1)
        edge = self.graph.put_edge(run.id, pull.id, "delivered_as")
        self.groom()
        move = "UPDATE agentos.graph_nodes SET project_id=%s WHERE workspace_id=%s AND id=%s"
        self.admin.execute(move, (self.private, self.scope.workspace, pull.id))
        self.assertEqual(self.flagged(), {edge.id})
        self.assert_refused("storage.groom_observation_project_mismatch", self.groom)
        self.admin.execute(move, (self.project, self.scope.workspace, pull.id))
        self.assertEqual(self.flagged(), set())
        self.groom()


class RepositoryRootsNativeTest(NativeCase):
    """Known repository roots read Mission roots from missions rows, with the same result."""

    def test_indexed_roots_match_the_decoded_read(self):
        from agentos.storage import query_documents, repository_reads
        creator = {"creator": "fixture"}
        for index, root in enumerate(("/fixture/a", "/fixture/b", "/fixture/a", "")):
            self.mission(f"mission-{index}", payload={"repository": {"root": root, "slug": f"owner/{index}"}})
        # A Mission node without a missions row still counts, read from its document.
        self.graph.put_node("Mission", {"goal": "graph only", "repository": {"root": "/fixture/c", "slug": "owner/c"}},
                            creator)
        older = self.graph.put_node("Idea", {"text": "old", "repository_root": "/fixture/d"}, creator)
        newer = self.graph.put_node("Idea", {"text": "new", "repository_root": "/fixture/e"}, creator)
        self.graph.put_edge(newer.id, older.id, "supersedes")
        self.graph.put_node("Idea", {"text": "shared", "repository_root": "/fixture/a"}, creator)
        with mock.patch("agentos.repo_identity.root_is_reachable_git", return_value=True):
            indexed = repository_reads.known(self.graph)
            with mock.patch.object(query_documents, "available", return_value=False):
                decoded = repository_reads.known(self.graph)
        self.assertEqual(indexed, decoded)
        self.assertEqual({row["root"] for row in indexed}, {"/fixture/a", "/fixture/b", "/fixture/c", "/fixture/e"})
        self.assertEqual({row["root"]: row["slug"] for row in indexed}["/fixture/a"], "owner/2")
