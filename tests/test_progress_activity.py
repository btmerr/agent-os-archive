"""The worker's plain-language activity log (Progress R7).

Fixtures write graph nodes in the shapes production writes them, tick the
tailer, and read the private store directly. The read API is exercised through
the server's GET route table with a fake request, rows written through
ActivityStore, and a patched sleep and clock.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from urllib.parse import urlsplit

from agentos import progress_activity, server, transitions, worker as worker_module
from agentos.ids import ulid_time_prefix
from agentos.progress_activity import ActivityStore, ActivityTailer, KINDS, watchdog_rows
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.support import load_scaled, wait_until

ROOT = Path(__file__).resolve().parents[1]
MISSION_GOAL = "Let a person add a note on an iPad Canvas"
COMMIT = "3c847652ede4f8fb75db1f6c267458c7521ae483"
LIFECYCLE_LABELS = sorted(transitions.STATES | {"SUPERSEDED"})
DOTTED_KIND = re.compile(r"[a-z_]+\.[a-z_]+")


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class Case(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.mission = self.graph.put_node("Mission", {"goal": MISSION_GOAL}, {"creator": "brian"})

    def tailer(self, **options):
        tailer = ActivityTailer(self.graph, self.root, **options)
        self.addCleanup(tailer.close)
        return tailer

    def rows(self):
        with sqlite3.connect(self.root / "progress" / "activity.sqlite3") as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute("SELECT * FROM activity ORDER BY rowid")]

    def only_row(self, node):
        self.tailer().tick()
        rows = self.rows()
        self.assertEqual([row["id"] for row in rows], [node.id], rows)
        row = rows[0]
        for field in ("at", "kind", "tone", "actor", "subject_type", "subject_id"):
            self.assertTrue(row[field], field)
        self.assertIn(row["tone"], progress_activity.TONES)
        self.assertLessEqual(len(row["text"]), 200)
        return row

    def event(self, payload, creator="agentos"):
        return self.graph.put_node("Event", payload, {"creator": creator})

    def transition(self, prior, state, actor="agentos"):
        return self.event({"kind": "workflow.transition", "mission": self.mission.id, "at": "2026-11-07T10:00:00.000Z",
                           "prior_state": prior, "state": state, "trigger": "fixture", "actor": actor})

    def decision(self, **payload):
        node = self.graph.put_node("Decision", {"kind": "approval", "title": "Approve the Canvas note Build",
                                                "options": ["approve", "revise"], **payload}, {"creator": "agentos"})
        self.graph.put_edge(node.id, self.mission.id, "decides")
        return node

    def answer(self, decision, payload, provenance):
        node = self.graph.put_node("Answer", payload, provenance)
        self.graph.put_edge(node.id, decision.id, "answers")
        return node

    def idea(self, payload, *, prior=None, creator="brian"):
        node = self.graph.put_node("Idea", {"repository_root": "/repo", **payload}, {"creator": creator})
        if prior is not None:
            self.graph.put_edge(node.id, prior.id, "supersedes")
        return node

    def brain(self, action, target, **payload):
        return self.event({"kind": "operator_brain.action", "repo_root": "/repo", "action": action,
                           "target": target, "status": "success", **payload}, creator="operator-brain")


class FactKindFixtureTest(Case):
    """One fixture per fact kind, each asserting the exact row text."""

    def test_build_state_names_each_of_the_six_product_states(self):
        cases = (
            ("SPEC_READY", "APPROVED", "building", "neutral", "is building"),
            ("RUNNING", "RECOVERY_REQUIRED", "couldnt_finish", "failure", "couldn’t finish"),
            ("REVIEWING", "DRAFT_READY", "ready_to_review", "good", "is ready to review"),
            ("DRAFT_READY", "MERGED", "finished", "good", "finished"),
            ("RUNNING", "CANCELLED", "stopped", "neutral", "stopped"),
            (None, "SPEC_READY", "needs_you", "attention", "needs you"),
        )
        self.assertEqual({case[2] for case in cases}, set(progress_activity.product_core.BUILD_STATE_LABELS))
        for prior, state, _key, tone, words in cases:
            with self.subTest(state=state):
                self.setUp()
                node = self.transition(prior, state, actor="brian")
                row = self.only_row(node)
                self.assertEqual(row["text"], f"Build “{MISSION_GOAL}” {words}.")
                self.assertEqual((row["kind"], row["tone"], row["actor"]), ("build.state", tone, "brian"))
                self.assertEqual((row["subject_type"], row["subject_id"], row["build_id"]),
                                 ("build", self.mission.id, self.mission.id))
                self.assertEqual(row["at"], "2026-11-07T10:00:00.000Z")

    def test_question_opened(self):
        node = self.decision()
        row = self.only_row(node)
        self.assertEqual(row["text"], "New question: Approve the Canvas note Build.")
        self.assertEqual((row["kind"], row["tone"], row["actor"]), ("question.opened", "attention", "agentos"))
        self.assertEqual((row["subject_type"], row["subject_id"], row["build_id"]),
                         ("question", node.id, self.mission.id))

    def test_question_answered_names_who_device_choice_and_note(self):
        decision = self.decision(option_labels={"approve": "Approve"})
        self.tailer().tick()
        cases = (
            ({"choice": "approve", "approver": "brian", "note": "Ship it before the demo"},
             {"creator": "brian", "channel": "native"},
             "brian answered “Approve the Canvas note Build” on the owner’s device: Approve. "
             "Note: Ship it before the demo."),
            ({"choice": "revise", "approver": "brian"}, {"creator": "brian", "channel": "browser"},
             "brian answered “Approve the Canvas note Build” in the browser: Revise."),
        )
        for payload, provenance, text in cases:
            with self.subTest(channel=provenance["channel"]):
                node = self.answer(decision, payload, provenance)
                self.tailer().tick()
                row = next(row for row in self.rows() if row["id"] == node.id)
                self.assertEqual(row["text"], text)
                self.assertEqual((row["kind"], row["tone"], row["actor"]), ("question.answered", "neutral", "brian"))
                self.assertEqual((row["subject_type"], row["subject_id"], row["build_id"]),
                                 ("question", decision.id, self.mission.id))

    def test_question_withdrawn(self):
        decision = self.decision()
        node = self.answer(decision, {"choice": "withdrawn", "reason": "withdrawn: episode_advanced",
                                      "approver": "agentos"}, {"creator": "agentos"})
        self.tailer().tick()
        row = next(row for row in self.rows() if row["id"] == node.id)
        self.assertEqual(row["text"], "Question withdrawn: “Approve the Canvas note Build”.")
        self.assertEqual((row["kind"], row["tone"], row["actor"]), ("question.withdrawn", "neutral", "agentos"))
        self.assertEqual((row["subject_type"], row["subject_id"]), ("question", decision.id))

    def test_project_queued(self):
        node = self.idea({"text": "Progress, one operator place\n\nThe brief.", "tags": ["project"],
                          "status": "queued"})
        row = self.only_row(node)
        self.assertEqual(row["text"], "Project queued: Progress, one operator place.")
        self.assertEqual((row["kind"], row["tone"], row["actor"]), ("project.queued", "neutral", "brian"))
        self.assertEqual((row["subject_type"], row["subject_id"], row["project_id"]), ("project", node.id, node.id))

    def child(self, project, **payload):
        return self.idea({"text": "Plain-language activity feed", "tags": ["project-child", project.id],
                          "status": "queued", "parent_project": project.id,
                          "requirements": [{"id": "R7", "text": "Activity log"}, {"id": "R8", "text": "Read API"}],
                          **payload}, creator="agentos")

    def test_requirement_delivered(self):
        project = self.idea({"text": "Progress", "tags": ["project"], "status": "queued"})
        before = self.child(project)
        self.tailer().tick()
        node = self.idea({**before.payload, "delivered_requirements": ["R7"], "open_requirements": ["R8"],
                          "delivery_source_mission": self.mission.id}, prior=before, creator="agentos")
        self.tailer().tick()
        rows = [row for row in self.rows() if row["id"] == node.id]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["text"], "Requirement R7 delivered for “Plain-language activity feed”.")
        self.assertEqual((row["kind"], row["tone"], row["actor"]), ("requirement.delivered", "good", "agentos"))
        self.assertEqual((row["subject_type"], row["subject_id"], row["project_id"], row["build_id"]),
                         ("project", project.id, project.id, self.mission.id))

    def test_requirement_deferred(self):
        project = self.idea({"text": "Progress", "tags": ["project"], "status": "queued"})
        before = self.child(project)
        self.tailer().tick()
        node = self.idea({**before.payload, "deferred_requirements": [
            {"id": "R8", "reason": "The read API waits for the snapshot", "by": "brian"}]},
            prior=before)
        self.tailer().tick()
        row = next(row for row in self.rows() if row["id"] == node.id)
        self.assertEqual(row["text"], "Requirement R8 deferred for “Plain-language activity feed”: "
                                      "The read API waits for the snapshot.")
        self.assertEqual((row["kind"], row["tone"], row["actor"]), ("requirement.deferred", "attention", "brian"))
        self.assertEqual((row["subject_type"], row["subject_id"], row["project_id"]),
                         ("project", project.id, project.id))

    def test_project_closed(self):
        root = self.idea({"text": "Progress", "tags": ["project"], "status": "queued"})
        planned = self.idea({**root.payload, "status": "project"}, prior=root)
        self.tailer().tick()
        node = self.idea({**planned.payload, "status": "retired", "retirement_reason":
                          "Delivered: all 7 child Ideas retired; 25 requirements delivered, 0 deferred, "
                          "0 without a delivery record."}, prior=planned, creator="agentos")
        self.tailer().tick()
        row = next(row for row in self.rows() if row["id"] == node.id)
        self.assertEqual(row["text"], "Project closed: Progress. Every requirement was delivered or deferred.")
        self.assertEqual((row["kind"], row["tone"], row["actor"]), ("project.closed", "good", "agentos"))
        self.assertEqual((row["subject_type"], row["subject_id"], row["project_id"]), ("project", root.id, root.id))

    def test_brain_planned(self):
        idea = self.idea({"text": "Write the activity log", "tags": [], "status": "queued"})
        self.tailer().tick()
        node = self.brain("plan_queued", {"idea_id": idea.id, "engine": "claude"})
        self.tailer().tick()
        row = next(row for row in self.rows() if row["id"] == node.id)
        self.assertEqual(row["text"], "The Brain started planning “Write the activity log”.")
        self.assertEqual((row["kind"], row["tone"], row["actor"]), ("brain.planned", "neutral", "operator-brain"))
        self.assertEqual((row["subject_type"], row["subject_id"]), ("project", idea.id))

    def assert_brain_build(self, action, kind, tone, text, **payload):
        node = self.brain(action, {"mission_id": self.mission.id}, **payload)
        row = self.only_row(node)
        self.assertEqual(row["text"], text)
        self.assertEqual((row["kind"], row["tone"], row["actor"]), (kind, tone, "operator-brain"))
        self.assertEqual((row["subject_type"], row["subject_id"], row["build_id"]),
                         ("build", self.mission.id, self.mission.id))

    def test_brain_retried(self):
        self.assert_brain_build("retry_pipeline", "brain.retried", "neutral",
                                f"The Brain retried Build “{MISSION_GOAL}”.")

    def test_brain_corrected(self):
        node = self.brain("reply", {"conversation_id": "conversation", "message": "Record R1..R3."},
                          mission_id=self.mission.id)
        row = self.only_row(node)
        self.assertEqual(row["text"], f"The Brain sent a correction for Build “{MISSION_GOAL}”.")
        self.assertEqual((row["kind"], row["subject_type"], row["subject_id"]),
                         ("brain.corrected", "build", self.mission.id))

    def test_brain_landed(self):
        self.assert_brain_build("land", "brain.landed", "good", f"The Brain landed Build “{MISSION_GOAL}”.")

    def test_brain_cancelled(self):
        self.assert_brain_build("cancel", "brain.cancelled", "neutral", f"The Brain cancelled Build “{MISSION_GOAL}”.")

    def test_deploy_succeeded(self):
        node = self.graph.put_node("Receipt", {"effect": "deploy", "run": "run", "merge_commit": COMMIT,
                                               "deployed_commit": COMMIT, "candidate_sha": COMMIT, "health": {}},
                                   {"creator": "agentos", "mission": self.mission.id})
        row = self.only_row(node)
        self.assertEqual(row["text"], f"Deployed 3c847652 with Build “{MISSION_GOAL}”.")
        self.assertEqual((row["kind"], row["tone"], row["actor"]), ("deploy.succeeded", "good", "agentos"))
        self.assertEqual((row["subject_type"], row["subject_id"], row["build_id"]),
                         ("commit", COMMIT, self.mission.id))

    def test_release_failed(self):
        node = self.event({"kind": "main.red", "run": "triage", "candidate": COMMIT, "status": "complete",
                           "module": "tests.test_worker", "first_bad": "ddb50b6b1aaa", "probes": []})
        row = self.only_row(node)
        self.assertEqual(row["text"], "Release candidate 3c847652 failed its checks. The first bad commit is ddb50b6b.")
        self.assertEqual((row["kind"], row["tone"], row["subject_type"], row["subject_id"]),
                         ("release.failed", "failure", "commit", COMMIT))

    def test_watchdog_and_end_to_end_kinds(self):
        rows = self.watchdog_sequence()
        self.assertEqual([(row["kind"], row["text"]) for row in rows], [
            ("watchdog.tripped", "Watchdog tripped: worker heartbeat is 412s old."),
            ("e2e.passed", "End-to-end check passed in 7.5 min."),
            ("watchdog.cleared", "Watchdog cleared: the worker heartbeat is healthy again."),
            ("e2e.failed", "End-to-end check failed: planning failed twice."),
        ])
        for row in rows:
            self.assertEqual(row["id"], row["id"].upper())
            self.assertEqual(len(row["id"]), 26)
            self.assertTrue(row["at"] and row["actor"] and row["tone"])
            self.assertEqual((row["subject_type"], row["subject_id"]), ("commit", COMMIT))

    def watchdog_sequence(self):
        WatchdogStatusTest.write_deploy(self.root)
        tailer = self.tailer()
        for at, heartbeat, recent in (
                (100.0, "worker heartbeat is 412s old", [{"outcome": "passed", "minutes": 7.5}]),
                (220.0, None, [{"outcome": "passed", "minutes": 7.5}]),
                (340.0, None, [{"outcome": "passed"}, {"outcome": "failed", "reason": "planning failed twice"}])):
            WatchdogStatusTest.write_status(self.root, at, {"worker_heartbeat": heartbeat}, recent)
            tailer.tick()
        return self.rows()

    def test_every_kind_has_a_fixture_and_a_rule(self):
        rules = {kind for entries in progress_activity.RULES.values() for kind, _ in entries}
        self.assertEqual(len(KINDS), 19)
        self.assertEqual(rules | {"watchdog.tripped", "watchdog.cleared", "e2e.passed", "e2e.failed"}, set(KINDS))


class UnruledFactTest(Case):
    def test_facts_with_no_rule_produce_no_rows(self):
        self.event({"kind": "run.usage", "tokens": 12})
        self.transition("RUNNING", "VERIFYING")
        self.transition("VERIFYING", "REVIEWING")
        self.graph.put_node("Decision", {"kind": "epoch_genesis", "title": "Epoch"}, {"creator": "agentos"})
        self.graph.put_node("Memory", {"kind": "failure", "statement": "x"}, {"creator": "agentos"})
        self.graph.put_node("Receipt", {"effect": "merge", "sha": COMMIT}, {"creator": "agentos"})
        self.brain("approve", {"mission_id": self.mission.id})
        self.event({"kind": "operator_brain.action", "action": "land", "status": "failure",
                    "target": {"mission_id": self.mission.id}})
        self.brain("reply", {"conversation_id": "conversation", "message": "Planning answer."})
        self.idea({"text": "A plain Idea", "tags": [], "status": "queued"})
        self.idea({"text": "A child", "tags": ["project-child"], "status": "queued", "parent_project": "P"})
        summary = self.tailer().tick()
        self.assertEqual((summary["read"], summary["written"]), (12, 0))
        self.assertEqual(self.rows(), [])

    def test_no_row_text_shows_a_lifecycle_label_or_event_kind(self):
        written, insert = [], ActivityStore._insert

        def spy(store, rows, source):
            written.extend(rows)
            return insert(store, rows, source)
        fixtures = FactKindFixtureTest
        # Each fixture case runs on the native fixture's class database.
        fixtures.setUpClass()
        self.addCleanup(fixtures.tearDownClass)
        with mock.patch.object(ActivityStore, "_insert", spy):
            for name in sorted(dir(fixtures)):
                if not name.startswith("test_"):
                    continue
                case = fixtures(name)
                case.setUp()
                try:
                    getattr(case, name)()
                finally:
                    case.doCleanups()
        self.assertEqual({row["kind"] for row in written}, set(KINDS))
        texts = [row["text"] for row in written]
        for text in texts:
            with self.subTest(text=text):
                self.assertFalse([label for label in LIFECYCLE_LABELS if label in text])
                self.assertIsNone(DOTTED_KIND.search(text))
                self.assertNotIn("_", text)


class ResumeTest(Case):
    def facts(self, count):
        return [self.decision(title=f"Question {index}").id for index in range(count)]

    def test_stopped_after_a_partial_batch_resumes_without_duplicates_in_ulid_order(self):
        expected = self.facts(450)
        first = self.tailer()
        # The batch holds the fixture Mission, which has no rule.
        self.assertEqual(first.tick()["written"], 199)
        first.close()
        # A second tick dies after writing rows but before its position commits.
        second = self.tailer()
        with mock.patch.object(ActivityStore, "_save_position", side_effect=OSError("disk gone")):
            with self.assertRaises(OSError):
                second.tick()
        second.close()
        self.assertEqual(len(self.rows()), 199)
        third = self.tailer()
        while third.tick()["written"]:
            pass
        ids = [row["id"] for row in self.rows()]
        self.assertEqual(ids, expected)
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(third.tick()["written"], 0)
        self.assertEqual([row["id"] for row in self.rows()], expected)

    def test_each_tick_reads_at_most_one_batch_after_the_position(self):
        self.facts(250)
        tailer = self.tailer()
        self.assertEqual(tailer.tick()["read"], 200)
        self.assertEqual(tailer.tick()["read"], 51)
        self.assertEqual(len(self.rows()), 250)

    def test_overlap_reread_picks_up_a_late_commit_once(self):
        self.facts(3)
        tailer = self.tailer()
        position = tailer.tick()["position"]
        late_ms = progress_activity._ulid_ms(position) - 1000
        late = self.graph.put_node("Decision", {"kind": "approval", "title": "Late question", "options": ["ok"]},
                                   {"creator": "agentos"}, node_id=ulid_time_prefix(late_ms) + "Z" * 16)
        self.assertLess(late.id, position)
        tailer.tick()
        self.tailer().tick()
        ids = [row["id"] for row in self.rows()]
        self.assertEqual(ids.count(late.id), 1)
        self.assertEqual(len(ids), 4)

    def test_a_lowercase_run_id_neither_becomes_nor_breaks_the_position(self):
        # Run ids are lowercase ULIDs and sort after every uppercase id; one became
        # the position and every later tick raised in _ulid_ms (2026-11-07).
        self.facts(2)
        run_id = ulid_time_prefix(int(time.time() * 1000) - 5000).lower() + "abcdefghjkmnpqrs"
        self.graph.put_node("Run", {"engine": "claude"}, {"creator": "agentos"}, node_id=run_id)
        tailer = self.tailer()
        position = tailer.tick()["position"]
        self.assertEqual(position, position.upper())
        later = self.facts(1)
        tailer.tick()
        self.assertIn(later[0], [row["id"] for row in self.rows()])
        # A position the old code saved from a Run id resumes at the same instant.
        tailer.store.save(tailer.source, [], run_id)
        after = self.facts(1)
        position = tailer.tick()["position"]
        self.assertEqual(position, position.upper())
        self.assertEqual([row["id"] for row in self.rows()].count(after[0]), 1)

    def test_answer_waits_for_its_decision_edge(self):
        decision = self.decision()
        answer = self.graph.put_node("Answer", {"choice": "approve", "approver": "brian"},
                                     {"creator": "brian", "channel": "browser"})
        tailer = self.tailer()
        tailer.tick()
        self.assertEqual([row["kind"] for row in self.rows()], ["question.opened"])
        self.graph.put_edge(answer.id, decision.id, "answers")
        tailer.tick()
        row = self.rows()[-1]
        self.assertEqual(row["text"], "brian answered “Approve the Canvas note Build” in the browser: Approve.")

    def test_store_is_private_wal_and_indexed_for_filters(self):
        self.tailer().tick()
        path = self.root / "progress" / "activity.sqlite3"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        with sqlite3.connect(path) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            indexes = {row[1]: [column[2] for column in conn.execute(f"PRAGMA index_info({row[1]})")]
                       for row in conn.execute("PRAGMA index_list(activity)")}
        self.assertEqual(indexes["activity_project"], ["project_id", "id"])
        self.assertEqual(indexes["activity_build"], ["build_id", "id"])


class WatchdogStatusTest(Case):
    @staticmethod
    def write_status(root, at, findings, recent=()):
        directory = root / "infra-watchdog"
        directory.mkdir(exist_ok=True)
        (directory / "status.json").write_text(json.dumps({
            "schema": "agentos.infra-watchdog-status.v1", "at": at, "findings": findings,
            "context": {"e2e_check": {"status": "idle", "recent": list(recent)}}}))

    @staticmethod
    def write_deploy(root):
        (root / "continuous-deploy.json").write_text(json.dumps({"deployed_commit": COMMIT}))

    def kinds(self):
        return [row["kind"] for row in self.rows()]

    def test_successive_status_files_give_one_row_per_change(self):
        self.write_deploy(self.root)
        tailer = self.tailer()
        steps = (
            (10.0, {"low_disk": None}, [], []),
            (20.0, {"low_disk": "state root has 1.2 GiB free"}, [], ["watchdog.tripped"]),
            (30.0, {"low_disk": "state root has 1.1 GiB free"}, [], []),
            (40.0, {"low_disk": None}, [], ["watchdog.cleared"]),
            (50.0, {"low_disk": None}, [{"outcome": "passed"}], ["e2e.passed"]),
            (60.0, {"low_disk": None}, [{"outcome": "passed"}, {"outcome": "passed"}], []),
            (70.0, {"low_disk": None}, [{"outcome": "passed"}, {"outcome": "skipped"}], []),
            (80.0, {}, [{"outcome": "failed", "reason": "timed out"}], ["e2e.failed"]),
            (90.0, {}, [{"outcome": "failed", "reason": "timed out"}], []),
        )
        seen = []
        for at, findings, recent, added in steps:
            with self.subTest(at=at):
                self.write_status(self.root, at, findings, recent)
                tailer.tick()
                tailer.tick()
                seen += added
                self.assertEqual(self.kinds(), seen)
        self.assertEqual(self.rows()[0]["text"], "Watchdog tripped: state root has 1.2 GiB free.")
        self.assertEqual(self.rows()[1]["text"], "Watchdog cleared: disk space is healthy again.")

    def test_absent_finding_neither_trips_nor_clears_and_restart_keeps_state(self):
        self.write_status(self.root, 10.0, {"stalled_build": "Build stalled 3 h"})
        self.tailer().tick()
        self.write_status(self.root, 20.0, {})
        self.tailer().tick()
        self.assertEqual(self.kinds(), ["watchdog.tripped"])
        self.write_status(self.root, 30.0, {"stalled_build": None})
        self.tailer().tick()
        self.assertEqual(self.kinds(), ["watchdog.tripped", "watchdog.cleared"])

    def test_verification_overrun_names_its_build(self):
        rows, _ = watchdog_rows(None, {"at": 5.0, "findings": {
            f"verification_overrun.{self.mission.id}": "verification ran 2 h over its budget"}}, commit=COMMIT)
        self.assertEqual([(row["kind"], row["subject"], row["build_id"]) for row in rows], [
            ("watchdog.tripped", {"type": "build", "id": self.mission.id}, self.mission.id)])

    def test_unreadable_status_writes_nothing(self):
        (self.root / "infra-watchdog").mkdir()
        (self.root / "infra-watchdog" / "status.json").write_text("{not json")
        self.assertEqual(self.tailer().tick()["watchdog"], 0)
        self.assertEqual(self.rows(), [])


class WorkerTickTest(unittest.TestCase):
    def test_worker_ticks_the_tailer_each_heartbeat_and_survives_its_errors(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        service = mock.Mock()
        service.state_root = Path(directory.name)
        service.run_startup_canaries.side_effect = lambda: setattr(service, "startup_canaries_ready", True)
        service.reconcile.return_value = []
        service.list_missions.return_value = []
        tailer = mock.Mock()
        tailer.tick.side_effect = RuntimeError("store unavailable")
        beats, stop, errors = [], threading.Event(), []
        self.enterContext(mock.patch("agentos.server.Driver"))
        self.enterContext(mock.patch("agentos.follow_through.start", return_value=None))
        self.enterContext(mock.patch.object(ActivityTailer, "for_service", return_value=tailer))

        def run():
            try:
                worker_module._run_worker(service, stop_event=stop, parent_watch=False, heartbeat_interval=.01,
                                          heartbeat=lambda **values: beats.append(values) or values,
                                          canaries=lambda bound: setattr(bound, "startup_canaries_ready", True))
            except BaseException as exc:
                errors.append(exc)
        with self.assertLogs("agentos.worker", "ERROR") as logged:
            thread = threading.Thread(target=run)
            thread.start()
            try:
                wait_until(lambda: tailer.tick.call_count >= 3 or errors, describe="tailer ticks")
            finally:
                stop.set()
                thread.join(load_scaled(5))
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        steady = [beat for beat in beats if beat.get("startup_complete") is True and "verifying_reviewing" in beat]
        self.assertGreaterEqual(len(steady), tailer.tick.call_count - 1)
        self.assertLessEqual(tailer.tick.call_count, len(steady) + 1)
        self.assertIn("Progress activity tick failed", logged.output[0])
        tailer.close.assert_called_once_with()

    def test_serving_process_uses_only_the_read_entry_points(self):
        source = (ROOT / "agentos" / "server.py").read_text(encoding="utf-8")
        for name in ("ActivityTailer", "ActivityStore", "_tick_activity"):
            self.assertNotIn(name, source)
        # server.py has unrelated ticks (the heap monitor, the Driver heartbeat);
        # what it may never name is anything from this module but the read API.
        tree = ast.parse(source)
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        taken = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("progress_activity"):
                taken.update(alias.name for alias in node.names)
            elif isinstance(node, ast.alias) and node.name.endswith("progress_activity"):
                self.assertIsNone(node.asname)
            elif isinstance(node, ast.Name) and node.id == "progress_activity":
                parent = parents[node]
                self.assertIsInstance(parent, ast.Attribute, ast.dump(parent))
                taken.add(parent.attr)
        self.assertEqual(taken, {"http_get"})
        self.assertFalse(taken & {"ActivityTailer", "ActivityStore", "tick"})
        worker = (ROOT / "agentos" / "worker.py").read_text(encoding="utf-8")
        self.assertEqual([line.strip() for line in worker.splitlines()].count("_tick_activity(activity)"), 1)


AGENT_ROUTE = server.AGENT_API_PREFIX + "/progress/activity"
BROWSER_ROUTE = "/api/v1/progress/activity"
START_MS = 1_790_000_000_000


class FakeRequest:
    command = "GET"

    def __init__(self):
        self.sent = []

    def _send_json(self, body, status=200):
        self.sent.append((status, json.loads(json.dumps(body))))


class FakeClock:
    """Stands in for the module's ``time``: sleeping advances the clock."""

    def __init__(self, on_sleep=None):
        self.now, self.slept, self.on_sleep = 1000.0, [], on_sleep
        self.time = time.time

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds
        if self.on_sleep is not None:
            self.on_sleep(self)


def row_id(index):
    return ulid_time_prefix(START_MS + index) + "0" * 16


class ActivityRouteTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.service = types.SimpleNamespace(state_root=self.root)
        self.count = 0
        self.clock = FakeClock()
        self.enterContext(mock.patch.object(progress_activity, "time", self.clock))

    def append(self, count=1, **ids):
        store = ActivityStore(self.root)
        try:
            rows = []
            for _ in range(count):
                self.count += 1
                rows.append({"id": row_id(self.count), "at": "2026-11-08T10:00:00.000Z", "kind": "build.state",
                             "tone": "good", "text": f"Build “Row {self.count}” finished.", "actor": "agentos",
                             "subject": {"type": "build", "id": ids.get("build_id") or "B"}, **ids})
            store.save("local", rows, rows[-1]["id"])
        finally:
            store.close()
        return [row["id"] for row in rows]

    def get(self, query="", *, agent=True):
        request = FakeRequest()
        path, auth = (AGENT_ROUTE, server._AUTH_AGENT) if agent else (BROWSER_ROUTE, server._AUTH_BROWSER)
        before = server._event_long_poll_active
        handled = server._dispatch_get_route(request, self.service, urlsplit(f"{path}?{query}"), auth)
        self.assertTrue(handled)
        self.assertEqual(server._event_long_poll_active, before)
        self.assertEqual(len(request.sent), 1)
        return request.sent[0]

    def page(self, query="", **options):
        status, body = self.get(query, **options)
        self.assertEqual(status, 200, body)
        return body

    def ids(self, body):
        return [row["id"] for row in body["activity"]]

    def test_both_routes_share_one_handler_and_answer_the_same_body(self):
        handlers = {pattern: handler for _method, pattern, handler, _auth in server._GET_ROUTES
                    if pattern in (AGENT_ROUTE, BROWSER_ROUTE)}
        self.assertEqual(set(handlers), {AGENT_ROUTE, BROWSER_ROUTE})
        self.assertEqual(len(set(handlers.values())), 1)
        auths = {pattern: auth for _method, pattern, _handler, auth in server._GET_ROUTES
                 if pattern in (AGENT_ROUTE, BROWSER_ROUTE)}
        self.assertEqual(auths, {AGENT_ROUTE: server._AUTH_AGENT, BROWSER_ROUTE: server._AUTH_BROWSER})
        ids = self.append(4)
        for query in ("limit=2", f"before={ids[2]}", f"since={ids[0]}&limit=2"):
            with self.subTest(query=query):
                self.assertEqual(self.page(query), self.page(query, agent=False))

    def test_before_reads_newest_first_and_since_oldest_first(self):
        ids = self.append(5)
        body = self.page("limit=2")
        self.assertEqual(self.ids(body), [ids[4], ids[3]])
        self.assertEqual(body["pagination"], {"limit": 2, "returned": 2, "has_more": True,
                                              "next_cursor": ids[3], "order": "newest_first"})
        body = self.page(f"before={ids[3]}&limit=5")
        self.assertEqual(self.ids(body), [ids[2], ids[1], ids[0]])
        self.assertEqual(body["pagination"], {"limit": 5, "returned": 3, "has_more": False,
                                              "next_cursor": None, "order": "newest_first"})
        body = self.page(f"since={ids[1]}&limit=2")
        self.assertEqual(self.ids(body), [ids[2], ids[3]])
        self.assertEqual(body["pagination"], {"limit": 2, "returned": 2, "has_more": True,
                                              "next_cursor": ids[3], "order": "oldest_first"})
        self.assertEqual(self.clock.slept, [])
        row = body["activity"][0]
        self.assertEqual(row, {"id": ids[2], "at": "2026-11-08T10:00:00.000Z", "kind": "build.state",
                               "tone": "good", "text": "Build “Row 3” finished.", "actor": "agentos",
                               "subject": {"type": "build", "id": "B"}, "project_id": None, "build_id": None})

    def test_project_and_build_filters_narrow_the_rows(self):
        plain = self.append(2)
        project = self.append(2, project_id="P1")
        build = self.append(1, project_id="P1", build_id="M1")
        other = self.append(2, build_id="M2")
        self.assertEqual(self.ids(self.page("project_id=P1")), (project + build)[::-1])
        self.assertEqual(self.ids(self.page("build_id=M2")), other[::-1])
        self.assertEqual(self.ids(self.page("project_id=P1&build_id=M1")), build)
        self.assertEqual(self.ids(self.page(f"project_id=P1&since={plain[0]}")), project + build)
        self.assertEqual(self.page("project_id=nobody")["activity"], [])

    def test_bad_queries_answer_400(self):
        ids = self.append(2)
        for query, code in (("limit=0", "invalid_limit"), ("limit=51", "invalid_limit"),
                            ("limit=ten", "invalid_limit"), ("limit=", "invalid_limit"),
                            ("before=not-a-cursor", "invalid_cursor"), (f"since={ids[0].lower()}", "invalid_cursor"),
                            ("before=", "invalid_cursor"), (f"before={ids[1]}&since={ids[0]}", "invalid_cursor"),
                            ("project_id=", "invalid_filter"), ("build_id=" + "x" * 201, "invalid_filter")):
            for agent in (True, False):
                with self.subTest(query=query, agent=agent):
                    status, body = self.get(query, agent=agent)
                    self.assertEqual(status, 400)
                    self.assertEqual(body["error"], f"progress_activity.{code}")
        self.assertEqual(self.page("limit=1")["pagination"]["limit"], 1)
        self.assertEqual(self.page("limit=50")["pagination"]["limit"], 50)

    def test_paging_while_rows_arrive_sees_every_row_once_each_way(self):
        older = self.append(7)
        first = self.page("limit=3")
        seen_back, cursor, newer = self.ids(first), first["pagination"]["next_cursor"], []
        while cursor is not None:
            newer += self.append(1)
            body = self.page(f"before={cursor}&limit=3")
            seen_back += self.ids(body)
            cursor = body["pagination"]["next_cursor"]
        self.assertEqual(seen_back, older[::-1])
        seen_forward, cursor = [], "0" * 26
        while True:
            body = self.page(f"since={cursor}&limit=3")
            if not body["activity"]:
                self.assertEqual(body["pagination"]["next_cursor"], cursor)
                break
            seen_forward += self.ids(body)
            cursor = body["pagination"]["next_cursor"]
            if len(seen_forward) < 9:
                newer += self.append(1)
        self.assertEqual(seen_forward, older + newer)
        self.assertEqual(len(set(seen_forward)), len(seen_forward))
        self.assertEqual(len(newer), 4)

    def test_since_with_no_newer_rows_waits_then_returns_the_same_cursor(self):
        ids = self.append(2)
        prior = server._event_long_poll_active
        inside = []
        self.clock.on_sleep = lambda _clock: inside.append(server._event_long_poll_active)
        body = self.page(f"since={ids[1]}&limit=5")
        self.assertEqual(body, {"activity": [], "pagination": {
            "limit": 5, "returned": 0, "has_more": False, "next_cursor": ids[1], "order": "oldest_first"}})
        self.assertAlmostEqual(sum(self.clock.slept), server.EVENT_LONG_POLL_SECONDS)
        self.assertEqual(server.EVENT_LONG_POLL_SECONDS, 25.0)
        self.assertEqual(set(inside), {prior + 1})
        self.assertEqual(server._event_long_poll_active, prior)

    def test_a_row_written_during_the_wait_ends_it(self):
        ids = self.append(1)
        arrived = []
        self.clock.on_sleep = lambda clock: len(clock.slept) == 3 and arrived.extend(self.append(1))
        body = self.page(f"since={ids[0]}")
        self.assertEqual(self.ids(body), arrived)
        self.assertEqual(body["pagination"]["next_cursor"], arrived[0])
        self.assertEqual(len(self.clock.slept), 3)

    def test_over_the_waiter_cap_answers_the_empty_page_at_once(self):
        ids = self.append(1)
        with mock.patch.object(server, "_event_long_poll_active", server.EVENT_LONG_POLL_MAX_CONCURRENT):
            self.assertEqual(server.EVENT_LONG_POLL_MAX_CONCURRENT, 32)
            body = self.page(f"since={ids[0]}")
            self.assertEqual(server._event_long_poll_active, 32)
            more = self.append(1)
            self.assertEqual(self.ids(self.page(f"since={ids[0]}")), more)
        self.assertEqual(body["activity"], [])
        self.assertEqual(body["pagination"]["next_cursor"], ids[0])
        self.assertEqual(self.clock.slept, [])

    def test_a_page_is_one_statement_at_any_store_size(self):
        def statements(query):
            executed, connect = [], sqlite3.connect

            def traced(*args, **kwargs):
                conn = connect(*args, **kwargs)
                conn.set_trace_callback(executed.append)
                return conn
            with mock.patch.object(progress_activity.sqlite3, "connect", side_effect=traced):
                self.assertTrue(self.page(query)["activity"])
            return executed

        counts = {}
        for size in (40, 400):
            self.append(size - self.count - size // 2)
            self.append(size // 2, project_id="P")
            middle = row_id(size // 2)
            counts[size] = {name: statements(query) for name, query in (
                ("before", f"before={middle}&limit=10"), ("since", f"since={middle}&limit=10"),
                ("project", "project_id=P&limit=10"))}
        for name in ("before", "since", "project"):
            with self.subTest(read=name):
                self.assertEqual(len(counts[40][name]), len(counts[400][name]))
                self.assertEqual(len(counts[400][name]), 1, counts[400][name])
                self.assertTrue(counts[400][name][0].startswith("SELECT"))
                self.assertIn("LIMIT", counts[400][name][0])

    def test_a_missing_store_is_an_empty_page_and_is_never_created(self):
        for query in ("", f"before={row_id(1)}", "project_id=P"):
            with self.subTest(query=query):
                self.assertEqual(self.page(query)["activity"], [])
        body = self.page(f"since={row_id(1)}")
        self.assertEqual(body["pagination"]["next_cursor"], row_id(1))
        self.assertFalse((self.root / "progress").exists())

    def test_reading_never_changes_the_store(self):
        self.append(3)
        path = self.root / "progress" / "activity.sqlite3"
        before = path.read_bytes()
        self.page()
        self.page(f"since={row_id(1)}")
        self.assertEqual(path.read_bytes(), before)
        conn = sqlite3.connect(path)
        try:
            self.assertEqual(conn.execute("SELECT count(*) FROM activity").fetchone()[0], 3)
        finally:
            conn.close()

    def test_an_unreadable_store_answers_503(self):
        (self.root / "progress").mkdir()
        (self.root / "progress" / "activity.sqlite3").write_bytes(b"not a database" * 100)
        status, body = self.get()
        self.assertEqual((status, body["error"]), (503, "progress_activity.unavailable"))


if __name__ == "__main__":
    unittest.main()
