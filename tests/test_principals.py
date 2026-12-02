"""Authenticated Agent API principal storage and provenance binding."""

from __future__ import annotations

from contextlib import closing, redirect_stdout
from copy import copy
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from agentos.oracle.jobs import Jobs
from agentos.principals import PrincipalError, PrincipalStore
from agentos.server import make_handler
from agentos.storage.bearer import CredentialAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime import http_authority
from agentos.storage.service_jobs import ServiceJobs
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class PrincipalStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "operational.db"
        self.now = 1_800_000_000.0
        self.store = PrincipalStore(self.path, clock=lambda: self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def test_enroll_resolve_scope_and_digest_only_storage(self):
        token = "enrollment-secret-token"
        enrolled = self.store.enroll(
            "reader", token, scope="read-only",
            expires_at=self.now + 60)
        self.assertEqual(enrolled.principal_id, "reader")
        self.assertEqual(
            self.store.resolve(token).principal_id, "reader")
        with self.assertRaises(PrincipalError) as denied:
            self.store.resolve(token, required_scope="full")
        self.assertEqual(denied.exception.code, "insufficient_scope")

        raw = self.path.read_bytes()
        self.assertNotIn(token.encode(), raw)
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute(
                "SELECT token_hash, scope, expires_at FROM agent_principals"
            ).fetchone()
        self.assertEqual(len(row[0]), 64)
        self.assertEqual(row[1], "read-only")
        self.assertIsNotNone(row[2])

    def test_expiry_rotation_and_revocation_are_distinct(self):
        expired = "expired-principal-token"
        self.store.enroll("expired", expired, expires_at=self.now - 1)
        with self.assertRaises(PrincipalError) as failure:
            self.store.resolve(expired)
        self.assertEqual(failure.exception.code, "credential_expired")

        original = "rotation-original-token"
        replacement = "rotation-replaced-token"
        before = self.store.enroll("rotating", original)
        self.now += 5
        rotated, returned = self.store.rotate(
            "rotating", token=replacement, expires_at=self.now + 120)
        self.assertEqual(returned, replacement)
        self.assertNotEqual(rotated.rotated_at, before.rotated_at)
        with self.assertRaises(PrincipalError) as old:
            self.store.resolve(original)
        self.assertEqual(old.exception.code, "unauthorized")
        self.assertEqual(self.store.resolve(replacement).principal_id, "rotating")

        self.store.revoke("rotating")
        with self.assertRaises(PrincipalError) as revoked:
            self.store.resolve(replacement)
        self.assertEqual(revoked.exception.code, "credential_revoked")

    def test_legacy_enrollment_is_idempotent_after_rotation_or_revocation(self):
        legacy_path = Path(self.tmp.name) / "agent-token"
        legacy_path.write_text("legacy-original-token\n", encoding="utf-8")
        principal = self.store.enroll_legacy(token_path=legacy_path)
        self.assertEqual(principal.principal_id, "legacy-agent")
        self.store.rotate("legacy-agent", token="legacy-rotated-token")
        legacy_path.write_text("different-legacy-token\n", encoding="utf-8")
        self.store.enroll_legacy(token_path=legacy_path)
        self.assertEqual(
            self.store.resolve("legacy-rotated-token").principal_id,
            "legacy-agent")
        with self.assertRaises(PrincipalError):
            self.store.resolve("different-legacy-token")
        self.store.revoke("legacy-agent")
        self.store.enroll_legacy(token_path=legacy_path)
        with self.assertRaises(PrincipalError) as revoked:
            self.store.resolve("legacy-rotated-token")
        self.assertEqual(revoked.exception.code, "credential_revoked")

    def test_legacy_enrollment_accepts_preexisting_short_token(self):
        legacy_path = Path(self.tmp.name) / "agent-token"
        legacy_path.write_text("short\n", encoding="utf-8")
        principal = self.store.enroll_legacy(token_path=legacy_path)
        self.assertEqual(principal.principal_id, "legacy-agent")
        self.assertEqual(self.store.resolve("short"), principal)
        with self.assertRaises(PrincipalError) as rejected:
            self.store.enroll("new-principal", "short")
        self.assertEqual(rejected.exception.code, "principal_token_invalid")


class AgentPrincipalAPITest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.state = self.root / "state"
        self.state.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.legacy_token = "legacy-agent-token-value-" + self.id()
        self.named_token = "named-principal-token-value-" + self.id()
        self.expired_token = "expired-principal-token-value-" + self.id()
        self.revoked_token = "revoked-principal-token-value-" + self.id()
        self.reader_token = "reader-principal-token-value-" + self.id()
        (self.state / "agent-token").write_text(
            self.legacy_token + "\n", encoding="utf-8")

        # Keep mutation doubles shared across authenticated request contexts;
        # graphs, credentials, replay and accepted jobs use native storage.
        native_service = self.make_service()
        self.service = mock.Mock(unsafe=True)
        self.service.graph = self.graph
        self.service.state_root = self.state
        self.service._native_reconcile = native_service._native_reconcile
        self.service.notifier.close.return_value = False
        self.service.known_repositories.return_value = []
        self.service.role_presets.return_value = []
        self.service.check_engine_mix.return_value = None
        self.service.assert_idea_plannable.return_value = None
        self.service.submit_spec.return_value = {"route": "specs"}
        self.service.queue_idea.return_value = {"route": "backlog"}
        self.service.record_memory.return_value = {"route": "memories"}
        self.service.retire_idea.return_value = {"route": "retire"}
        self.service.approve.return_value = {"route": "approve"}
        self.service.answer_decision.return_value = {"route": "answer"}

        host = native_service._native_reconcile.__self__.registry.host
        self.identities.bind_checkout(self.scope.workspace, host, str(self.repo), self.project)
        self.store = CredentialAdmin(self.admin, self.scope.workspace)
        self.principal_ids = {}
        for subject, token, scope in (
            ("legacy-agent", self.legacy_token, "full"),
            ("automation", self.named_token, "full"),
            ("expired", self.expired_token, "full"),
            ("revoked", self.revoked_token, "full"),
            ("reader", self.reader_token, "read-only"),
        ):
            person = self.identities.person(self.scope.workspace, subject)
            identity = self.identities.principal(
                self.scope.workspace, person, provider="legacy-agent-api", subject=subject)
            self.principal_ids[subject] = identity
            self.identities.membership(
                self.scope.workspace, self.project, identity,
                "reader" if scope == "read-only" else "owner")
            self.store.enroll(subject, token, scope=scope, **(
                {"expires_at": datetime(2000, 1, 1, tzinfo=timezone.utc)}
                if subject == "expired" else {}))
        # Native lifecycle checks require visibility of the entire workspace.
        self.identities.membership(self.scope.workspace, self.private,
            self.principal_ids["automation"], "owner")
        self.store.revoke("revoked")
        self.graph.put_node("Idea", {"text": "queued", "status": "queued",
            "repository_root": str(self.repo)}, {"creator": "automation"}, node_id="idea-1")

        def compose(_base, scope, project):
            service = copy(self.service)
            service.graph = ProjectGraph(self.database, scope, project)
            # Decision-kind reads remain a test double in _open_card.
            service.graph.require = lambda *a, **kw: self.graph.require(*a, **kw)
            return service, Jobs(service)

        self.enterContext(mock.patch("agentos.storage.http_contexts.compose", side_effect=compose))
        self.enterContext(mock.patch.object(ServiceJobs, "launch"))
        self.jobs = Jobs(self.service)
        self.addCleanup(self.jobs.close)
        self.handler = make_handler(
            self.service, self.jobs, ts_identity=None, **http_authority(self.graph))
        self.addCleanup(self.handler.close_contexts)

    def _request(self, path, *, token=None, method="GET", body=None, key=None):
        headers = {}
        if key is not None:
            headers["Idempotency-Key"] = key
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        raw_body = json.dumps(body).encode() if body is not None else b""
        if body is not None:
            headers["Content-Length"] = str(len(raw_body))
            headers["Content-Type"] = "application/json"
        request = self.handler.__new__(self.handler)
        request.path = path
        request.command = method
        request.request_version = "HTTP/1.1"
        request.requestline = f"{method} {path} HTTP/1.1"
        request.client_address = ("127.0.0.1", 12345)
        request.headers = headers
        request.rfile = io.BytesIO(raw_body)
        request.wfile = io.BytesIO()
        request.close_connection = True
        getattr(request, f"do_{method}")()
        raw_response = request.wfile.getvalue()
        head, _, payload = raw_response.partition(b"\r\n\r\n")
        status = int(head.split(b"\r\n", 1)[0].split()[1])
        return status, json.loads(payload)

    def _post(self, path, body, *, token=None):
        return self._request(
            path, token=token or self.named_token, method="POST", body=body)

    def _last_job_request(self) -> dict:
        with self.database.transaction(self.graph.scope) as connection:
            row = connection.execute(
                "SELECT request_ref FROM jobs WHERE workspace_id=%s AND project_id=%s "
                "ORDER BY accepted_at DESC LIMIT 1",
                (self.scope.workspace, self.project),
            ).fetchone()
        return self.jobs.blobs.read_json(row["request_ref"])

    def test_legacy_token_migrates_and_records_legacy_principal(self):
        def record(text, repo_root, actor, tags=None):
            node = self.graph.put_node(
                "Idea", {"text": text, "repository_root": repo_root,
                         "tags": tags or [], "status": "queued"},
                {"creator": actor})
            return {"id": node.id, "provenance": dict(node.provenance)}

        self.service.queue_idea.side_effect = record
        status, result = self._post(
            "/api/agent/v1/backlog",
            {"text": "legacy", "repo_root": str(self.repo),
             "actor": "spoofed-body"},
            token=self.legacy_token)
        self.assertEqual(status, 200)
        self.assertEqual(result["provenance"]["creator"], "legacy-agent")
        self.assertEqual(
            self.graph.require(result["id"]).provenance["creator"],
            "legacy-agent")

    def test_http_replay_uses_authenticated_principal_not_body_actor(self):
        self.service.queue_idea.side_effect = lambda text, repo_root, actor, tags=None: {"created_by": actor}
        self.addCleanup(setattr, self.service.queue_idea, "side_effect", None)
        body = {"text": "same request", "repo_root": str(self.repo), "actor": "spoofed"}
        route = "/api/agent/v1/backlog"
        first = self._request(route, token=self.named_token, method="POST", body=body, key="same-two-devices")
        second = self._request(route, token=self.legacy_token, method="POST", body=body, key="same-two-devices")
        repeated = self._request(route, token=self.named_token, method="POST", body=body, key="same-two-devices")
        self.assertEqual((200, {"created_by": "automation"}), first)
        self.assertEqual((200, {"created_by": "legacy-agent"}), second)
        self.assertEqual(first, repeated)
        self.assertEqual(2, self.service.queue_idea.call_count)
        denied = self._request(route, token=self.revoked_token, method="POST", body=body, key="same-two-devices")
        self.assertEqual(403, denied[0])
        self.assertEqual(2, self.service.queue_idea.call_count)

    def _open_card(self):
        """The answer route reads the card's kind before it answers; give it one."""
        card = SimpleNamespace(payload={"kind": "spec_approval"})
        patch = mock.patch.object(self.graph, "require", return_value=card)
        patch.start()
        self.addCleanup(patch.stop)

    def test_body_answered_by_never_names_the_answering_principal(self):
        self._open_card()
        for key in ("answered_by", "approver", "actor"):
            status, _ = self._post("/api/agent/v1/decisions/decision-1/answer", {
                "choice": "approve", key: "spoofed-owner"})
            self.assertEqual(status, 200)
            self.assertEqual(
                self.service.answer_decision.call_args.kwargs["approver"],
                "automation", key)

    def test_body_actor_is_discarded_across_actor_aware_mutations(self):
        spoofed = "body-controlled-actor"

        status, _ = self._post("/api/agent/v1/specs", {
            "spec": {"goal": "x"}, "repo_root": str(self.repo),
            "actor": spoofed, "origin_idea": "idea-queued"})
        self.assertEqual(status, 200)
        self.assertEqual(
            self.service.submit_spec.call_args.kwargs["actor"], "automation")
        self.assertEqual(
            self.service.submit_spec.call_args.kwargs["origin_idea"],
            "idea-queued")

        status, _ = self._post("/api/agent/v1/backlog", {
            "text": "x", "repo_root": str(self.repo), "actor": spoofed})
        self.assertEqual(status, 200)
        self.assertEqual(self.service.queue_idea.call_args.args[2], "automation")

        status, _ = self._post("/api/agent/v1/memories", {
            "statement": "x", "repo_root": str(self.repo), "actor": spoofed})
        self.assertEqual(status, 200)
        self.assertEqual(
            self.service.record_memory.call_args.kwargs["actor"], "automation")

        status, _ = self._post("/api/agent/v1/backlog/idea-1/retire", {
            "reason": "done", "actor": spoofed})
        self.assertEqual(status, 200)
        self.assertEqual(
            self.service.retire_idea.call_args.kwargs["actor"], "automation")

        status, _ = self._post("/api/agent/v1/missions/mission-1/approve", {
            "digest": "d", "base_commit": "b", "actor": spoofed})
        self.assertEqual(status, 200)
        self.assertEqual(
            self.service.approve.call_args.kwargs["approver"], "automation")

        self._open_card()
        status, _ = self._post("/api/agent/v1/decisions/decision-1/answer", {
            "choice": "approve", "actor": spoofed, "channel": "browser"})
        self.assertEqual(status, 200)
        self.assertEqual(
            self.service.answer_decision.call_args.kwargs["approver"],
            "automation")
        self.assertTrue(
            self.service.answer_decision.call_args.kwargs["background_resume"],
            "a pipeline resume never runs inside the request")
        self.assertIsNone(
            self.service.answer_decision.call_args.kwargs["channel"],
            "a token that is not the owner's device records no channel")
        store = self.store
        store.set_owner("automation", True)
        try:
            status, _ = self._post(
                "/api/agent/v1/decisions/decision-1/answer",
                {"choice": "approve", "channel": "browser"})
            self.assertEqual(status, 200)
            self.assertEqual(
                self.service.answer_decision.call_args.kwargs["channel"],
                "native", "the owner's own device answers on the native "
                          "channel, whatever the body claims")
        finally:
            store.set_owner("automation", False)

        queued_routes = (
            ("/api/agent/v1/ideas", {
                "text": "x", "repo_root": str(self.repo),
                "engine": "codex", "actor": spoofed}),
            ("/api/agent/v1/backlog/idea-1/plan", {
                "engine": "codex", "actor": spoofed}),
            ("/api/agent/v1/conversations/conversation-1/reply", {
                "message": "x", "actor": spoofed}),
        )
        for route, body in queued_routes:
            with self.subTest(route=route):
                status, result = self._post(route, body)
                self.assertEqual(status, 200, result)
                self.assertEqual(
                    self._last_job_request()["actor"], str(self.principal_ids["automation"]))

        # The policy route checks open cards first; this test has none.
        self.service.open_decisions.return_value = []
        with (
            mock.patch("agentos.server.policy_api.set_value") as set_value,
            mock.patch("agentos.server.policy_projection",
                       return_value={"example": {"value": 1}}),
        ):
            status, _ = self._post("/api/agent/v1/policy/example", {
                "value": 1, "actor": spoofed})
        self.assertEqual(status, 200)
        self.assertEqual(set_value.call_args.args[2], "automation")

    def test_unknown_expired_revoked_and_read_only_errors_are_stable(self):
        cases = (
            ("unknown-principal-token", 401, "unauthorized"),
            (self.expired_token, 403, "credential_expired"),
            (self.revoked_token, 403, "credential_revoked"),
        )
        for token, expected_status, expected_code in cases:
            with self.subTest(code=expected_code):
                status, payload = self._request(
                    "/api/agent/v1/roles", token=token)
                self.assertEqual(status, expected_status)
                self.assertEqual(payload["error"], expected_code)

        status, payload = self._request(
            "/api/agent/v1/roles", token=self.reader_token)
        self.assertEqual((status, payload), (200, []))
        status, payload = self._post(
            "/api/agent/v1/backlog", {}, token=self.reader_token)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"], "insufficient_scope")


class PrincipalCLITest(unittest.TestCase):
    def test_create_list_and_revoke(self):
        from agentos import cli

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
                cli, "state_root", return_value=Path(directory)):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main([
                    "principal", "create", "ci", "--scope", "read-only"
                ]), 0)
            created = json.loads(output.getvalue())
            self.assertEqual(created["principal_id"], "ci")
            self.assertEqual(created["scope"], "read-only")
            self.assertGreaterEqual(len(created["token"]), 16)

            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main(["principal", "list"]), 0)
            listed = json.loads(output.getvalue())
            self.assertEqual([row["principal_id"] for row in listed], ["ci"])
            self.assertNotIn("token", listed[0])

            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main(["principal", "revoke", "ci"]), 0)
            self.assertIsNotNone(json.loads(output.getvalue())["revoked_at"])

    def test_owner_mark_is_explicit_persistent_and_migrates_old_stores(self):
        from agentos import cli

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "operational.db"
            legacy = sqlite3.connect(path)
            legacy.executescript(
                "CREATE TABLE agent_principals (principal_id TEXT PRIMARY KEY,"
                " token_hash TEXT NOT NULL UNIQUE, scope TEXT NOT NULL,"
                " expires_at TEXT, created_at TEXT NOT NULL,"
                " rotated_at TEXT NOT NULL, revoked_at TEXT);")
            legacy.execute(
                "INSERT INTO agent_principals VALUES ('phone', 'h', 'full',"
                " NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', NULL)")
            legacy.commit()
            legacy.close()
            store = PrincipalStore(path)
            self.assertFalse(store.get("phone").owner,
                             "an older store gains the column, unmarked")
            self.assertTrue(store.set_owner("phone", True).owner)
            self.assertTrue(PrincipalStore(path).get("phone").owner,
                            "the mark persists across reopen")
            racing = sqlite3.connect(path)
            with self.assertRaises(sqlite3.OperationalError):
                racing.execute("ALTER TABLE agent_principals "
                               "ADD COLUMN owner INTEGER NOT NULL DEFAULT 0")
            racing.close()
            self.assertTrue(PrincipalStore(path).get("phone").owner,
                            "a second opener finds the column and continues")
            self.assertFalse(store.set_owner("phone", False).owner)
            with self.assertRaises(PrincipalError) as caught:
                store.set_owner("nobody", True)
            self.assertEqual(caught.exception.code, "principal_not_found")
            with mock.patch.object(cli, "state_root",
                                   return_value=Path(directory)):
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(cli.main(["principal", "owner", "phone"]), 0)
                self.assertTrue(json.loads(output.getvalue())["owner"])
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(cli.main(
                        ["principal", "owner", "phone", "--clear"]), 0)
                self.assertFalse(json.loads(output.getvalue())["owner"])
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(cli.main(["principal", "list"]), 0)
                self.assertIn("owner", json.loads(output.getvalue())[0])

    def test_rotate_preserves_expiry_and_invalidates_the_old_token(self):
        from agentos import cli

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
                cli, "state_root", return_value=Path(directory)):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main([
                    "principal", "create", "automation", "--scope", "full",
                    "--expires-at", "2999-01-01T00:00:00+00:00",
                ]), 0)
            created = json.loads(output.getvalue())
            original_token = created["token"]

            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(
                    cli.main(["principal", "rotate", "automation"]), 0)
            rotated = json.loads(output.getvalue())
            self.assertEqual(rotated["principal_id"], "automation")
            self.assertEqual(rotated["scope"], "full")
            self.assertEqual(rotated["expires_at"], created["expires_at"])
            self.assertNotIn("token_hash", rotated)
            replacement_token = rotated["token"]
            self.assertNotEqual(replacement_token, original_token)
            self.assertGreaterEqual(len(replacement_token), 16)

            store = PrincipalStore(Path(directory) / "operational.db")
            with self.assertRaises(PrincipalError) as old:
                store.resolve(original_token)
            self.assertEqual(old.exception.code, "unauthorized")
            resolved = store.resolve(replacement_token)
            self.assertEqual(resolved.principal_id, "automation")
            self.assertEqual(resolved.scope, "full")

            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main(["principal", "list"]), 0)
            listed = json.loads(output.getvalue())
            self.assertEqual(len(listed), 1)
            self.assertNotIn("token", listed[0])
            self.assertNotIn("token_hash", listed[0])

    def test_rotate_accepts_a_new_timezone_qualified_expiry(self):
        from agentos import cli

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
                cli, "state_root", return_value=Path(directory)):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main([
                    "principal", "create", "automation", "--scope", "read-only",
                ]), 0)

            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main([
                    "principal", "rotate", "automation",
                    "--expires-at", "2030-06-01T00:00:00+00:00",
                ]), 0)
            rotated = json.loads(output.getvalue())
            self.assertEqual(rotated["expires_at"], "2030-06-01T00:00:00Z")
            self.assertEqual(rotated["scope"], "read-only")

    def test_rotate_refuses_unknown_and_revoked_principals(self):
        from agentos import cli

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
                cli, "state_root", return_value=Path(directory)):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(
                    cli.main(["principal", "rotate", "ghost"]), 1)
            payload = json.loads(output.getvalue())
            self.assertEqual(payload["error"], "principal_not_found")
            self.assertNotIn("token", payload)

            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(
                    cli.main(["principal", "create", "retiring"]), 0)
            created = json.loads(output.getvalue())

            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(
                    cli.main(["principal", "revoke", "retiring"]), 0)

            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(
                    cli.main(["principal", "rotate", "retiring"]), 1)
            payload = json.loads(output.getvalue())
            self.assertEqual(payload["error"], "principal_revoked")
            self.assertNotIn("token", payload)

            store = PrincipalStore(Path(directory) / "operational.db")
            with self.assertRaises(PrincipalError) as still_revoked:
                store.resolve(created["token"])
            self.assertEqual(still_revoked.exception.code, "credential_revoked")


class NativePrincipalRoutingTest(unittest.TestCase):
    def test_selected_native_store_never_creates_legacy_registry(self):
        import os
        from agentos import cli
        for command in (['list'], ['create', 'new'], ['rotate', 'old'],
                        ['owner', 'old'], ['revoke', 'old']):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'postgres.json').write_text('{}')
                output = io.StringIO()
                with mock.patch.dict(os.environ, {'AGENTOS_STATE_ROOT': directory}), \
                        redirect_stdout(output):
                    self.assertEqual(cli.main(['principal', *command]), 1)
                self.assertEqual(json.loads(output.getvalue())['error'],
                                 'native_administration_required')
                self.assertFalse((root / 'operational.db').exists())


if __name__ == "__main__":
    unittest.main()
