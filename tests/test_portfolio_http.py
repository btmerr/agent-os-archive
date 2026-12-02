"""Disposable HTTP proof; no engines, Brain, or production state."""

from http.server import ThreadingHTTPServer
import json
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from agentos.principals import READ_ONLY_SCOPE
from agentos.server import make_handler
from agentos.storage.bearer import CredentialAdmin
from agentos.storage.database import StorageError
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime import http_authority
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


BROWSER_LOGIN = "fixture@github"
BROWSER = {"Tailscale-User-Login": BROWSER_LOGIN}


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class PortfolioHTTPTests(NativeGraphCase):
    def setUp(self):
        super().setUp()
        root = self.root
        # Native browser authority needs the host's one linked owner login.
        self.graph.runtime_config = {"browser_login": BROWSER_LOGIN}
        service = SimpleNamespace(graph=self.graph, state_root=root, known_repositories=lambda: [],
                                  notifier=Mock(**{"close.return_value": False}), startup_canaries_ready=True)
        # The portfolio route reads the graph only; it starts no job.
        self.jobs = Mock()
        # Credential hashes are unique across the shared cluster.
        self.token = f"disposable-portfolio-proof-token-{self.id()}"
        workspace = self.scope.workspace
        person = self.identities.person(workspace, "portfolio-fixture")
        principal = self.identities.principal(workspace, person, provider="legacy-agent-api",
                                              subject="portfolio-fixture")
        self.identities.membership(workspace, self.project, principal, "reader")
        CredentialAdmin(self.admin, workspace).enroll("portfolio-fixture", self.token, scope=READ_ONLY_SCOPE)

        def compose(base, scope, project):
            # As agentos.storage.http_service.compose does, the request's
            # graph keeps the host's runtime configuration.
            graph = ProjectGraph(self.database, scope, project)
            graph.runtime_config = dict(base.graph.runtime_config)
            return SimpleNamespace(graph=graph, state_root=root,
                                   known_repositories=lambda: [],
                                   notifier=Mock(**{"close.return_value": False}), startup_canaries_ready=True), self.jobs

        self.enterContext(patch("agentos.storage.http_contexts.compose", side_effect=compose))
        with patch("agentos.server._served_build", return_value={}):
            handler = make_handler(service, self.jobs, ts_identity=BROWSER_LOGIN, **http_authority(self.graph))
        self.addCleanup(handler.close_contexts)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def get(self, path, *, headers=None):
        request = Request(f"http://127.0.0.1:{self.server.server_port}{path}", headers=headers or {})
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, json.load(response)

    def journal_position(self):
        # Every native graph or workflow write advances the workspace journal.
        return self.admin.execute("SELECT position FROM agentos.journal_heads WHERE workspace_id=%s",
                                  (self.scope.workspace,)).fetchone()[0]

    def test_browser_and_read_only_bearer_share_truth_without_writes(self):
        self.mission("m-active")
        self.advance("m-active", ("APPROVED", "approve"), ("RUNNING", "launch"))
        before = self.journal_position()
        browser_status, browser = self.get("/api/v1/portfolio", headers=BROWSER)
        status, native = self.get("/api/agent/v1/portfolio", headers={"Authorization": "Bearer " + self.token})
        self.assertEqual((200, 200), (browser_status, status))
        self.assertTrue(browser["available"] and native["available"])
        self.assertEqual(browser["value"]["active"], native["value"]["active"])
        self.assertEqual(["m-active"], [item["mission_id"] for item in native["value"]["active"]["items"]])
        self.assertNotIn("database", native["value"]["source"])
        self.assertEqual(before, self.journal_position())

    def test_authentication_and_query_bounds(self):
        # On the native backend a request with no bearer meets the identity
        # gate first (403); an unknown bearer is unauthorized (401).
        self.assertEqual((403, {"error": "identity_required", "detail": ""}), self.get("/api/agent/v1/portfolio"))
        self.assertEqual(401, self.get("/api/agent/v1/portfolio", headers={"Authorization": "Bearer wrong"})[0])
        self.assertEqual(403, self.get("/api/v1/portfolio", headers={"Tailscale-User-Login": "someone-else"})[0])
        for query in ("days=0", "days=bad", "limit=501", "limit=-1"):
            with self.subTest(query=query):
                self.assertEqual(400, self.get("/api/v1/portfolio?" + query, headers=BROWSER)[0])

    def test_failed_read_is_unavailable_not_zero_work(self):
        with patch("agentos.storage.portfolio_report.resource", side_effect=StorageError("private SQL detail")):
            status, result = self.get("/api/v1/portfolio", headers=BROWSER)
        self.assertEqual(503, status)
        self.assertFalse(result["available"])
        self.assertIsNone(result["value"])
        self.assertNotIn("private SQL detail", json.dumps(result))
