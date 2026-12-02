"""Executed HTTP contract tests for the bounded browser cockpit transport."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agentos.server import TS_LOGIN_HEADER, compact_cockpit_decision, make_handler
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime import http_authority
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.service_jobs import ServiceJobs
from tests.factories import make_service
from tests.native_case import NativeCase
from tools.postgres_rehearsal import scoped_identity

LOGIN = "cockpit-owner@example.test"


class CompactCockpitDecisionTest(unittest.TestCase):
    def test_snapshot_decision_rows_stay_card_answerable(self):
        """Compact decision rows must keep the recovery hint: a
        fix_exhausted card without its recorded action is a dead end."""
        row = compact_cockpit_decision({
            "decision_id": "d1", "kind": "fix_exhausted_disposition",
            "title": "t", "options": ["continue", "park", "replan"],
            "option_labels": {"continue": "Continue once"},
            "recovery_hint": {"recommended_action": "retry_pipeline",
                              "reason": "r" * 400},
        })
        self.assertEqual(row["recovery_hint"]["recommended_action"],
                         "retry_pipeline")
        self.assertLessEqual(len(row["recovery_hint"]["reason"]), 241)
        self.assertEqual(row["option_labels"], {"continue": "Continue once"})
        self.assertIsNone(compact_cockpit_decision({})["recovery_hint"])


class CockpitTransportHTTPTest(NativeCase):
    """One native project and one loopback server for the class. Every
    request carries the browser login the host links."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            cls._serve()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def _serve(cls):
        cls._resources = ExitStack()
        cls.state = Path(cls._resources.enter_context(
            tempfile.TemporaryDirectory())).resolve()
        cls.scope, _reader, cls.project, _private = scoped_identity(
            cls.admin, cls.__qualname__)
        identities = IdentityAdmin(cls.admin)
        database = Database(cls.runtime_dsn)
        cls._resources.callback(database.close)
        cls.graph = ProjectGraph(database, cls.scope, cls.project)
        persistence = PostgresServicePersistence(
            cls.graph, blobs=BlobStore(cls.state / "blobs"),
            host=identities.host(cls.scope.workspace, "cockpit HTTP fixture"),
            notification_channels=[])
        cls._resources.callback(persistence.notifier.close)
        cls.service = make_service(cls.graph, cls.state, persistence=persistence)
        cls.heavy_marker = "DECISION-PROHIBITED-MARKER"
        with cls.graph.transaction() as tx:
            for index in range(300):
                tx.put_node(
                    "Conversation",
                    {"topic": f"planning thread {index}", "status": "open",
                     "repository": {"root": "/tmp/example"},
                     "summary": f"long-running planning context {index} " + "x" * 160},
                    {"creator": "fixture-saturation"},
                )
                tx.put_node(
                    "Decision",
                    {"title": f"open decision {index}",
                     "why_now": "saturation fixture " + "y" * 120,
                     "options": ["approve", "revise", "discard"],
                     "status": "open",
                     "evidence_pack": {
                         "diagnostic": f"heavy diagnostic {index} " + "h" * 500,
                         "routing": {"reason": "r" * 300},
                     },
                     "changed_files": [f"path/{index}/" + "f" * 120],
                     "original_limits": {"max_diff_lines": 1200},
                     "proposed_limits": {"max_diff_lines": 2400}},
                    {"creator": "fixture-saturation"},
                )
                tx.put_node(
                    "Idea",
                    {"text": f"queued idea {index} " + "z" * 140,
                     "repository_root": "/tmp/example", "status": "queued"},
                    {"creator": "fixture-saturation"},
                )
        cls.graph.put_node(
            "Idea",
            {"text": "Ship bounded cockpit transport",
             "repository_root": "/tmp/example", "status": "queued",
             "tags": ["transport"],
             "planning_payload": "BACKLOG-PROHIBITED-MARKER",
             "engine_mix": {"execution": "BACKLOG-PROHIBITED-MARKER"}},
            {"creator": "fixture"},
        )
        cls.decision = cls.graph.put_node(
            "Decision",
            {
                "kind": "delivery_recovery",
                "title": "T" * 220,
                "why_now": "W" * 260,
                "options": ["approve", "reject"],
                "default": "D" * 150,
                "consequence_if_ignored": "C" * 210,
                "evidence_pack": {"diagnostic": cls.heavy_marker},
                "diagnostic": cls.heavy_marker,
                "changed_files": [cls.heavy_marker],
                "original_limits": {"marker": cls.heavy_marker},
                "proposed_limits": {"marker": cls.heavy_marker},
                "rationale": cls.heavy_marker,
                "routing": {"marker": cls.heavy_marker},
                "cost_data": {"marker": cls.heavy_marker},
            },
            {"creator": "fixture"},
        )
        cls.jobs = ServiceJobs(cls.service)
        cls._resources.callback(cls.jobs.close)
        # The native browser owner is the one login the host links explicitly.
        cls.graph.runtime_config = {"browser_login": LOGIN}
        handler = make_handler(cls.service, cls.jobs, ts_identity=LOGIN,
                               **http_authority(cls.graph))
        cls._resources.callback(handler.close_contexts)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.server.daemon_threads = True
        cls._resources.callback(cls.server.server_close)
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls._resources.callback(cls.thread.join, 5)
        cls._resources.callback(cls.server.shutdown)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        resources = getattr(cls, "_resources", None)
        if resources is not None:
            resources.close()
        super().tearDownClass()

    def setUp(self):
        # NativeCase.setUp would provision a fresh project the server never sees.
        pass

    def grow(self, count, creator, summary):
        """Irrelevant history the cockpit snapshot must not carry."""
        with self.graph.transaction() as tx:
            for index in range(count):
                tx.put_node(
                    "Memory",
                    {"kind": "irrelevant-history", "summary": f"{summary} {index}",
                     "detail": "not a cockpit snapshot member"},
                    {"creator": creator},
                )

    def served_services(self):
        """The base service and every service composed for a request."""
        self.request("/api/v1/cockpit/fleet")
        contexts = self.server.RequestHandlerClass.request_contexts.contexts
        return [self.service, *(service for service, _, _ in contexts.values())]

    def request(self, path, *, timeout=10):
        started = time.monotonic()
        request = urllib.request.Request(self.base + path, headers={TS_LOGIN_HEADER: LOGIN})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            return (
                response.status, dict(response.headers), body,
                json.loads(body), time.monotonic() - started,
            )

    def test_compact_rows_are_exact_bounded_and_detail_is_authoritative(self):
        _, _, raw, snapshot, _ = self.request("/api/v1/cockpit/snapshot")
        decision = next(
            row for row in snapshot["resources"]["decisions"]["value"]
            if row["decision_id"] == self.decision.id)
        self.assertEqual(set(decision), {
            "decision_id", "kind", "title", "why_now", "options", "recovery_hint",
            "option_effects", "option_labels", "default", "consequence_if_ignored",
            "mission_id", "mission_goal", "pr_number", "pr_url", "created_at",
        })
        self.assertLessEqual(len(decision["title"]), 160)
        self.assertLessEqual(len(decision["why_now"]), 200)
        self.assertLessEqual(len(decision["default"]), 120)
        self.assertLessEqual(len(decision["consequence_if_ignored"]), 160)
        self.assertTrue(decision["options"], "compact row must be answerable")
        self.assertNotIn(self.heavy_marker.encode(), raw)

        status, _, detail_raw, detail, _ = self.request(
            f"/api/v1/decisions/{self.decision.id}")
        self.assertEqual(status, 200)
        self.assertIn(self.heavy_marker.encode(), detail_raw)
        self.assertEqual(detail["decision_id"], self.decision.id)

        backlog = snapshot["resources"]["backlog"]["value"]
        row = next(item for item in backlog
                   if item["text"].startswith("Ship bounded"))
        self.assertEqual(set(row), {
            "idea_id", "text", "status", "repository_root", "tags",
            "created_at",
        })
        self.assertLessEqual(len(row["text"]), 200)
        self.assertLessEqual(len(row["repository_root"]), 120)
        self.assertNotIn(b"BACKLOG-PROHIBITED-MARKER", raw)

    def test_fleet_findings_surface_degraded_compact_health(self):
        """Success criterion 5: real findings, never invented ones."""
        healthy_status, _, _, healthy_fleet, _ = self.request(
            "/api/v1/cockpit/fleet")
        self.assertEqual(healthy_status, 200)
        self.assertEqual(
            [f for f in healthy_fleet["doctor"]["findings"]
             if f["code"] == "engine.unavailable"
             and "stub-degraded" in f["detail"]],
            [], "the not-yet-configured stub must have no finding")

        class UnavailableAdapter:
            name = "stub-degraded"

            def environment(self):  # pragma: no cover - never spawned
                return {}

        # Each request runs on the service the native server composed for
        # the project, so every served service gets the unavailable engine.
        served = self.served_services()
        original_modes = [service._engine_inventory_explicit for service in served]
        for service in served:
            service.engines["stub-degraded"] = UnavailableAdapter()
            service._engine_inventory_explicit = True
        try:
            status, _, _, fleet, _ = self.request("/api/v1/cockpit/fleet")
            self.assertEqual(status, 200)
            degraded = [f for f in fleet["doctor"]["findings"]
                        if f["code"] == "engine.unavailable"
                        and "stub-degraded" in f["detail"]]
            self.assertEqual(len(degraded), 1, fleet["doctor"]["findings"])
            self.assertTrue(degraded[0]["detail"].split(":", 1)[1].strip(),
                            "the finding must carry an actionable reason")
            snap_status, _, _, snapshot, _ = self.request(
                "/api/v1/cockpit/snapshot")
            self.assertEqual(snap_status, 200)
            snap_findings = [
                f for f in snapshot["resources"]["fleet"]["value"]["doctor"]
                ["findings"] if f["code"] == "engine.unavailable"
                and "stub-degraded" in f["detail"]]
            self.assertEqual(len(snap_findings), 1)
        finally:
            for service, mode in zip(served, original_modes):
                service.engines.pop("stub-degraded", None)
                service._engine_inventory_explicit = mode

    def test_snapshot_is_bounded_and_lifetime_independent(self):
        status, headers, before, first, _ = self.request(
            "/api/v1/cockpit/snapshot")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertLessEqual(len(before), 96 * 1024)
        self.assertEqual(
            set(first["resources"]),
            {"director", "jobs", "backlog", "conversations", "decisions",
             "missions", "activity", "fleet"},
        )
        for resource in first["resources"].values():
            self.assertEqual(
                set(resource),
                {"value", "observed_at", "available", "stale", "error",
                 "bounds"},
            )

        self.grow(10_000, "fixture-growth", "old")

        status, _, after, second, _ = self.request(
            "/api/v1/cockpit/snapshot")
        self.assertEqual(status, 200)
        self.assertLessEqual(len(after), 96 * 1024)
        self.assertLessEqual(
            abs(len(after) - len(before)),
            max(1, round(len(before) * 0.05)),
        )
        self.assertEqual(
            second["resources"]["backlog"]["value"],
            first["resources"]["backlog"]["value"],
        )

    def test_changes_waits_then_invalidates_from_current_state(self):
        _, _, _, snapshot, _ = self.request("/api/v1/cockpit/snapshot")
        cursor = snapshot["cursor"]
        _, _, _, unchanged, elapsed = self.request(
            f"/api/v1/cockpit/changes?cursor={cursor}&wait=0.2")
        self.assertGreaterEqual(elapsed, 0.15)
        self.assertTrue(unchanged["timed_out"])
        self.assertEqual(unchanged["invalidated"], [])

        result = {}

        def wait_for_change():
            result["response"] = self.request(
                f"/api/v1/cockpit/changes?cursor={cursor}&wait=2")

        waiter = threading.Thread(target=wait_for_change)
        waiter.start()
        time.sleep(0.15)
        self.graph.put_node(
            "Memory", {"kind": "cursor-fixture", "summary": "changed"},
            {"creator": "fixture"},
        )
        waiter.join(timeout=4)
        self.assertFalse(waiter.is_alive())
        status, _, _, changed, elapsed = result["response"]
        self.assertEqual(status, 200)
        self.assertLess(elapsed, 2)
        self.assertNotEqual(changed["cursor"], cursor)
        self.assertFalse(changed["timed_out"])
        self.assertEqual(
            {row["resource"] for row in changed["invalidated"]},
            {"director", "jobs", "backlog", "conversations", "decisions",
             "missions", "activity", "fleet"},
        )

    def test_resource_failure_retains_last_success(self):
        _, _, _, first, _ = self.request("/api/v1/cockpit/snapshot")

        def fail_activity(_service, *, limit=25):
            raise RuntimeError("fixture activity failure")

        # Requests run on a service the native server composes, so the
        # failure is patched on the class.
        with mock.patch.object(MissionService, "cockpit_activity", fail_activity):
            self.graph.put_node(
                "Memory", {"kind": "failure-invalidation",
                           "summary": "force a fresh snapshot"},
                {"creator": "fixture"},
            )
            status, _, _, failed, _ = self.request(
                "/api/v1/cockpit/snapshot")
        self.assertEqual(status, 200)
        activity = failed["resources"]["activity"]
        self.assertTrue(activity["available"])
        self.assertTrue(activity["stale"])
        self.assertEqual(
            activity["observed_at"],
            first["resources"]["activity"]["observed_at"],
        )
        self.assertEqual(
            activity["value"], first["resources"]["activity"]["value"])
        self.assertEqual(
            failed["resources"]["backlog"]["error"], None)


if __name__ == "__main__":
    unittest.main()
