"""Shared native factories: import safety and disposable PostgreSQL behavior."""

import inspect
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests import factories
from tests.native_case import NativeCase


class FactoriesImportTest(unittest.TestCase):
    def test_fresh_import_does_not_load_psycopg(self):
        completed = subprocess.run(
            [sys.executable, "-B", "-c",
             "import sys; import tests.factories; "
             "assert not any(name == 'psycopg' or name.startswith('psycopg.') "
             "for name in sys.modules), 'factories imported psycopg'"],
            cwd=Path(__file__).resolve().parents[1], capture_output=True,
            text=True, timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

    def test_helper_signatures_are_preserved(self):
        signatures = {
            "make_service": "(graph, state_root, **overrides) -> 'MissionService'",
            "insert_mission_row": "(graph, mission_id, state, *, run_id=None, updated_at='now') -> 'None'",
            "settle_planning_job": "(graph, job_id, mission_id, *, status='done', idea_id=None)",
            "transition_event_row": "(mid, seq, state, trigger, *, prior='RUNNING', input_kind='command', blocked=None, epoch=1)",
        }
        for name, expected in signatures.items():
            with self.subTest(helper=name):
                self.assertEqual(str(inspect.signature(getattr(factories, name))), expected)
        self.assertTrue(issubclass(factories.NativeGraphCase, NativeCase))


class NativeGraphResourcesTest(factories.NativeGraphCase):
    def test_fixture_and_service(self):
        from agentos.service import MissionService
        from agentos.storage.project_graph import ProjectGraph
        from agentos.storage.workflow import WorkflowStore

        self.assertIsInstance(self.graph, ProjectGraph)
        self.assertIsInstance(self.workflow, WorkflowStore)
        self.assertIs(self.workflow.database, self.graph.database)
        self.assertIsInstance(self.tmp, tempfile.TemporaryDirectory)
        self.assertEqual(self.root, Path(self.tmp.name))
        self.assertTrue(self.root.is_dir())
        service = self.make_service()
        self.assertIsInstance(service, MissionService)
        self.assertIs(service.graph, self.graph)
        self.assertEqual(service.state_root, self.root / "state")
        self.assertEqual(service.engines, {})
        self.assertEqual(service.transports, {})
        self.assertEqual(service.notifier.channels, [])
        self.assertEqual(self.graph.blobs.root, self.root / "blobs")
        with self.admin.transaction():
            host = self.admin.execute(
                "SELECT workspace_id FROM agentos.hosts WHERE id=%s",
                (service.registry.host,)).fetchone()
        self.assertEqual(host[0], self.scope.workspace)

    def test_service_overrides(self):
        engine, transport = object(), object()
        service = self.make_service(engines={"stub": engine}, oracle_transports={"stub": transport})
        self.assertIs(service.engines["stub"], engine)
        self.assertIs(service.transports["stub"], transport)

    def test_cleanup_removes_root_and_closes_notifier(self):
        from agentos.attention import Notifier

        fixture = type(self)("test_fixture_and_service")
        with patch.object(Notifier, "close", autospec=True, side_effect=Notifier.close) as close:
            try:
                fixture.setUp()
                service = fixture.make_service()
                root = fixture.root
            finally:
                fixture.doCleanups()
            close.assert_called_once_with(service.notifier)
        self.assertFalse(root.exists())


class NativeGraphHelpersTest(factories.NativeGraphCase):
    def test_insert_mission_row(self):
        for state, version in (("SPEC_READY", 0), ("APPROVED", 1)):
            with self.subTest(state=state):
                mission_id = f"m-{state}"
                self.insert_mission_row(mission_id, state)
                row, = self.graph.mission_rows(mission_id=mission_id)
                self.assertEqual(row["state"], state)
                self.assertEqual(row["workflow_version"], version)
                self.assertEqual(self.graph.require(mission_id).type, "Mission")
                events = self.graph.produced_events(mission_id, kind="workflow.transition")
                self.assertEqual(len(events), version)

    def test_insert_rejects_unsupported_state_without_creating_mission(self):
        with self.assertRaisesRegex(ValueError, "RUNNING"):
            self.insert_mission_row("m-invalid", "RUNNING")
        self.assertIsNone(self.workflow.get(self.scope, self.project, "m-invalid"))

    def test_settle_planning_job(self):
        from agentos.storage.blobs import BlobStore
        from agentos.storage.jobs import JobStore

        blobs = BlobStore(self.root / "blobs")
        jobs = JobStore(self.database, blobs)
        for status, idea_id in (("done", "idea-1"), ("done", None), ("queued", "idea-2")):
            with self.subTest(status=status, idea_id=idea_id):
                job_id = f"job-{status}-{idea_id}"
                self.settle_planning_job(job_id, "m-1", status=status, idea_id=idea_id)
                job = jobs.get(self.scope, self.project, job_id)
                self.assertEqual(job["kind"], "plan_queued_idea")
                self.assertEqual(job["status"], status)
                self.assertEqual(blobs.read_json(job["request_ref"]),
                                 {"idea_id": idea_id} if idea_id else {})
                attempt, = job["attempts"]
                self.assertEqual(attempt["status"], status)
                if status == "queued":
                    self.assertIsNone(job["result_ref"])
                    self.assertIsNone(attempt["started_at"])
                else:
                    self.assertEqual(blobs.read_json(job["result_ref"]),
                                     {"state": "SPEC_READY", "mission_id": "m-1"})
                    self.assertIsNotNone(attempt["started_at"])
                    self.assertIsNotNone(attempt["finished_at"])

    def test_settle_rejects_unsupported_status(self):
        with self.assertRaisesRegex(ValueError, "running"):
            self.settle_planning_job("job-invalid", "m-1", status="running")

    def test_transition_event_row_records_real_workflow_event(self):
        self.insert_mission_row("m-1", "SPEC_READY")
        row = self.transition_event_row("m-1", "APPROVED", "approve")
        self.assertEqual(set(row), set(factories.transition_event_row("m-1", 1, "APPROVED", "approve")))
        event = self.graph.require(row["event_id"])
        self.assertEqual(event.type, "Event")
        self.assertEqual(event.payload["kind"], "workflow.transition")
        self.assertEqual(row["mission_id"], "m-1")
        self.assertEqual(row["event_kind"], "workflow.transition")
        self.assertEqual((row["state"], row["trigger"]), ("APPROVED", "approve"))
        self.assertEqual(row["created_at"], event.payload["at"])
        payload = json.loads(row["payload_json"])
        self.assertEqual(payload, dict(event.payload))
        self.assertEqual((payload["state"], payload["prior_state"], payload["trigger"]),
                         ("APPROVED", "SPEC_READY", "approve"))
        self.assertEqual(payload["input_kind"], "command")
        self.assertEqual(self.graph.produced_events("m-1", kind="workflow.transition"), [event])
        current = self.workflow.get(self.scope, self.project, "m-1")
        self.assertEqual((current["state"], current["version"]), ("APPROVED", 1))


if __name__ == "__main__":
    unittest.main()
