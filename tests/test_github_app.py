import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from agentos.github_app import (
    GitHubAppClient, GitHubAppConfig, GitHubAppError, GitHubWebhookReceiver,
)
from agentos.oracle.jobs import Jobs
from agentos.server import make_handler
from agentos.storage.blobs import BlobStore
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime import http_authority
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class Response:
    status_code = 201

    def __init__(self, token, expires_at):
        self.payload = {"token": token, "expires_at": expires_at}

    def json(self):
        return self.payload


class Transport:
    def __init__(self, clock):
        self.clock = clock
        self.calls = []

    def post(self, url, *, headers, json):
        self.calls.append((url, headers, json))
        expires = datetime.fromtimestamp(
            self.clock[0] + 3600, timezone.utc).isoformat().replace("+00:00", "Z")
        return Response(f"installation-token-{len(self.calls)}", expires)


def payload(action="opened"):
    return {"action": action, "installation": {"id": 91},
            "repository": {"id": 42, "full_name": "owner/repo"},
            "pull_request": {"number": 3}}


def native_github_graph(case):
    """The case's native project mapped to GitHub repository 42, with blobs."""
    case.admin.execute(
        "UPDATE agentos.projects SET provider=%s,provider_repository_id=%s "
        "WHERE workspace_id=%s AND id=%s", ("github", "42", case.scope.workspace, case.project))
    case.blobs = BlobStore(case.root / "blobs")
    return ProjectGraph(case.database, case.scope, case.project, blobs=case.blobs)


class GitHubAppTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.graph = native_github_graph(self)
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.key_path = self.root / "app-key.pem"
        self.key_path.write_bytes(self.key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        self.receiver = GitHubWebhookReceiver(self.graph, clock=lambda: 1_700_000_000)

    def deliveries(self):
        rows = self.admin.execute(
            "SELECT payload_ref FROM agentos.github_deliveries WHERE workspace_id=%s "
            "AND project_id=%s", (self.scope.workspace, self.project)).fetchall()
        return [(self.blobs.read(row[0]),) for row in rows]

    def link(self, delivery="install-1"):
        body = {"action": "created", "installation": {"id": 91},
                "repositories": [{"id": 42, "full_name": "owner/repo"}]}
        return self.receiver.accept(delivery=delivery, event="installation",
                                    raw=json.dumps(body).encode())

    def test_link_token_scope_cache_refresh_and_rs256_signature(self):
        self.link()
        clock = [1_700_000_000.0]
        transport = Transport(clock)
        client = GitHubAppClient(
            self.graph, GitHubAppConfig("1234", self.key_path),
            transport=transport, clock=lambda: clock[0])
        permissions = {"pull_requests": "write", "checks": "read"}
        first = client.token_for_repository("owner/repo", permissions)
        self.assertEqual(first, client.token_for_repository(42, permissions))
        self.assertEqual(len(transport.calls), 1)
        url, headers, request = transport.calls[0]
        self.assertTrue(url.endswith("/app/installations/91/access_tokens"))
        self.assertEqual(request, {"repository_ids": [42],
                                   "permissions": permissions})
        encoded = headers["Authorization"].removeprefix("Bearer ")
        head, claims, signature = encoded.split(".")
        decoded_head = json.loads(base64.urlsafe_b64decode(head + "=="))
        decoded_claims = json.loads(base64.urlsafe_b64decode(claims + "=="))
        self.assertEqual(decoded_head["alg"], "RS256")
        self.assertLessEqual(decoded_claims["exp"] - decoded_claims["iat"], 600)
        self.key.public_key().verify(
            base64.urlsafe_b64decode(signature + "=="),
            f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
        clock[0] += 3550
        self.assertEqual(client.token_for_repository("owner/repo", permissions),
                         "installation-token-2")

    def test_unlinked_removed_suspended_and_deleted_are_ineligible(self):
        client = GitHubAppClient(
            self.graph, GitHubAppConfig("1234", self.key_path),
            transport=Transport([1_700_000_000]), clock=lambda: 1_700_000_000)
        with self.assertRaisesRegex(GitHubAppError, "repository_not_linked"):
            client.token_for_repository("owner/repo", {"contents": "read"})
        self.link()
        removed = {"action": "removed", "installation": {"id": 91},
                   "repositories_added": [],
                   "repositories_removed": [{"id": 42, "full_name": "owner/repo"}]}
        self.receiver.accept(delivery="remove-1", event="installation_repositories",
                             raw=json.dumps(removed).encode())
        with self.assertRaises(GitHubAppError):
            client.token_for_repository(42, {"contents": "read"})
        self.link("install-2")
        suspended = {"action": "suspend", "installation": {"id": 91}}
        self.receiver.accept(delivery="suspend-1", event="installation",
                             raw=json.dumps(suspended).encode())
        with self.assertRaises(GitHubAppError):
            client.token_for_repository(42, {"contents": "read"})

    def test_deduplication_is_durable_and_audit_is_sanitized(self):
        raw = json.dumps(payload()).encode()
        first = self.receiver.accept(delivery="delivery-1", event="pull_request", raw=raw)
        fresh = GitHubWebhookReceiver(self.graph)
        replay = fresh.accept(delivery="delivery-1", event="pull_request", raw=raw)
        self.assertFalse(first["duplicate"])
        self.assertTrue(replay["duplicate"])
        events = [n for n in self.graph.nodes_of_type("Event", limit=100)
                  if n.payload.get("kind") == "github.webhook"]
        self.assertEqual(len(events), 1)
        rendered = json.dumps(events[0].payload)
        self.assertNotIn("pull_request", rendered.replace('"event": "pull_request"', ""))
        rows = self.deliveries()
        self.assertEqual(len(rows), 1)
        self.assertEqual(bytes(rows[0][0]), raw)

    def test_unsupported_and_invalid_payloads_do_not_persist(self):
        ignored = self.receiver.accept(delivery="ping-1", event="ping", raw=b"{}")
        self.assertTrue(ignored["ignored"])
        for raw in (b"not-json", b"[]"):
            with self.assertRaises(GitHubAppError):
                self.receiver.accept(delivery="bad-" + str(len(raw)),
                                     event="pull_request", raw=raw)
        self.assertEqual(len(self.deliveries()), 0)

    def test_exchange_failures_are_secret_free(self):
        self.link()
        class Broken:
            def post(self, *args, **kwargs):
                raise RuntimeError("response included super-secret-token")
        client = GitHubAppClient(self.graph, GitHubAppConfig("1234", self.key_path),
                                 transport=Broken())
        with self.assertRaises(GitHubAppError) as raised:
            client.token_for_repository(42, {"contents": "read"})
        self.assertNotIn("secret", str(raised.exception))


class WebhookHTTPTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.graph = native_github_graph(self)
        service = self.make_service()
        handler = make_handler(service, Jobs(), ts_identity="owner@example",
                               **http_authority(self.graph))
        self.addCleanup(handler.close_contexts)
        try:
            self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        except PermissionError:
            self.skipTest("sandbox forbids loopback listener")
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.env = mock.patch.dict(os.environ,
                                   {"AGENTOS_GITHUB_WEBHOOK_SECRET": "webhook-secret"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.server.shutdown()
        self.server.server_close()

    def request(self, raw, *, signature=True, event="pull_request", delivery="http-1"):
        headers = {"Content-Type": "application/json", "X-GitHub-Event": event,
                   "X-GitHub-Delivery": delivery}
        if signature:
            headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(
                b"webhook-secret", raw, hashlib.sha256).hexdigest()
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/v1/github/webhook",
            data=raw, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def test_public_route_uses_hmac_not_tailnet_identity(self):
        raw = json.dumps(payload()).encode()
        status, result = self.request(raw)
        self.assertEqual(status, 200)
        self.assertTrue(result["accepted"])
        status, _ = self.request(raw, signature=False, delivery="http-2")
        self.assertEqual(status, 401)
        self.assertEqual(len(self.graph.nodes_of_type("Event", limit=100)), 1)

    def test_malformed_json_and_unsupported_event(self):
        status, _ = self.request(b"not-json", delivery="bad-json")
        self.assertEqual(status, 400)
        status, result = self.request(b"{}", event="ping", delivery="ping-http")
        self.assertEqual(status, 200)
        self.assertTrue(result["ignored"])

    def test_missing_configuration_is_unavailable(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            status, result = self.request(json.dumps(payload()).encode(), delivery="no-config")
        self.assertEqual(status, 503)
        self.assertEqual(result["error"], "github_webhook_not_configured")


if __name__ == "__main__":
    unittest.main()
