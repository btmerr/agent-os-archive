"""Smoke coverage for the zero-token development cockpit harness."""

import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from tests.native_case import refuse_sqlite_graph
from tools.dev_cockpit import (
    DEV_BROWSER_LOGIN, DevLoginGateway, construct_harness, seed_harness,
)


def setUpModule():
    # The cockpit runs on the native store; a SQLite Graph here is a defect.
    unittest.addModuleCleanup(refuse_sqlite_graph())


class DevCockpitHarnessTests(unittest.TestCase):
    def test_seed_exposes_near_duplicate_approval_decision(self):
        harness = construct_harness()
        self.addCleanup(harness.close)

        seeded = seed_harness(harness)

        decision_id = seeded["similar"]["decision_id"]
        self.assertIn(
            decision_id,
            {decision["decision_id"]
             for decision in harness.service.open_decisions()},
        )
        self.assertFalse((harness.root / "state" / "graph.sqlite3").exists())
        capability = harness.service.engine_capabilities()["codex"]
        self.assertTrue(capability["eligibility"]["automatic_routing"])
        self.assertTrue(capability["eligibility"]["admission"])

    def test_browser_reads_the_native_store_through_the_dev_login(self):
        harness = construct_harness()
        self.addCleanup(harness.close)
        harness.service.new_idea(
            idea_text="greet new users when they open the repo",
            repo_root=harness.repo.as_posix(), engine="codex")

        # The native server refuses an unlinked loopback browser; the dev
        # gateway supplies the disposable graph's linked login.
        self.assertEqual(self._get(harness, None, "/api/v1/missions")[0], 403)
        status, body = self._get(harness, DevLoginGateway(), "/api/v1/missions")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["pagination"]["total"], 1)

    def _get(self, harness, gateway, route):
        from agentos.server import make_handler
        from agentos.storage.runtime import http_authority
        from agentos.storage.service_jobs import ServiceJobs

        jobs = ServiceJobs(harness.service)
        handler = make_handler(
            harness.service, jobs, ts_identity=DEV_BROWSER_LOGIN,
            auth_gateway=gateway, **http_authority(harness.service.graph))
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}{route}"
            try:
                with urllib.request.urlopen(url, timeout=60) as response:
                    return response.status, response.read()
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, error.read()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
            jobs.close()
            if hasattr(handler, "close_contexts"):
                handler.close_contexts()


if __name__ == "__main__":
    unittest.main()
