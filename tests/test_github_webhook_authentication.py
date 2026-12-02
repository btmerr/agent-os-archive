"""GitHub webhook ingress authenticates before any event processing.

Requests enter through the real POST route table for the public webhook
route with in-memory headers and body streams, so no listener is needed.
Storage is a recording stub of storage.github_runtime.accept: neither
PostgreSQL nor psycopg is required.
"""

from email.message import Message
import hashlib
import hmac
import io
import json
import os
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlsplit

from agentos.github_app import (
    WEBHOOK_REFUSAL_LIMIT, WEBHOOK_SECRET_ENV, GitHubWebhookReceiver,
)
from agentos.server import _AUTH_WEBHOOK, _dispatch_post_route


SECRET = "configured-webhook-secret"
ROUTE = "/api/v1/github/webhook"
BODY_SENTINEL = "body-sentinel-7f3a"


def payload() -> dict:
    return {"action": "opened", "installation": {"id": 91},
            "repository": {"id": 42, "full_name": "owner/repo"},
            "note": BODY_SENTINEL}


def sign(raw: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


class StubGraph:
    """Storage seam: records every event-processing effect in memory."""

    def __init__(self) -> None:
        self.effects: list[tuple[str, str]] = []


def record_accept(graph, *, delivery, event, raw, payload, normalized, received_at):
    """In-memory stand-in for storage.github_runtime.accept."""
    graph.effects.append(("transaction", "begin"))
    graph.effects.append(("put_node", "Event"))
    return {"accepted": True, "ignored": False, "duplicate": False, "event_id": "event-1"}


class WebhookRequest:
    """The request surface the webhook route reads and answers through."""

    route_deps = None

    def __init__(self, raw: bytes, headers: dict[str, str]) -> None:
        self.command = "POST"
        self.path = ROUTE
        self.headers = Message()
        for name, value in headers.items():
            self.headers[name] = value
        self.rfile = io.BytesIO(raw)
        self.close_connection = False
        self.responses: list[tuple[int, dict]] = []

    def _deny(self, status, code: str) -> None:
        self.responses.append((int(status), {"error": code}))

    def _send_json(self, value: object, status: int = 200) -> None:
        self.responses.append((status, value))


class WebhookAuthenticationTest(unittest.TestCase):
    def setUp(self):
        self.graph = StubGraph()
        self.receiver = GitHubWebhookReceiver(self.graph, clock=lambda: 1_700_000_000)
        self.request_type = type("Request", (WebhookRequest,), {
            "route_deps": SimpleNamespace(github_webhooks=self.receiver)})
        accept = mock.patch.object(
            GitHubWebhookReceiver, "accept", autospec=True,
            side_effect=GitHubWebhookReceiver.accept)
        self.accept = accept.start()
        self.addCleanup(accept.stop)
        storage = mock.patch("agentos.storage.github_runtime.accept",
                             side_effect=record_accept)
        self.storage_accept = storage.start()
        self.addCleanup(storage.stop)
        environment = mock.patch.dict(os.environ, {WEBHOOK_SECRET_ENV: SECRET})
        environment.start()
        self.addCleanup(environment.stop)

    def post(self, raw: bytes, signature: str | None, *,
             delivery: str = "delivery-1", event: str = "pull_request"):
        headers = {"Content-Type": "application/json", "Content-Length": str(len(raw)),
                   "X-GitHub-Delivery": delivery, "X-GitHub-Event": event}
        if signature is not None:
            headers["X-Hub-Signature-256"] = signature
        request = self.request_type(raw, headers)
        handled = _dispatch_post_route(request, None, urlsplit(ROUTE), _AUTH_WEBHOOK)
        self.assertTrue(handled)
        self.assertEqual(len(request.responses), 1)
        return request

    def assert_refused(self, request, status: int, error: str, reason: str) -> None:
        self.assertEqual(request.responses, [(status, {"error": error})])
        self.accept.assert_not_called()
        self.storage_accept.assert_not_called()
        self.assertEqual(self.graph.effects, [])
        self.assertEqual(self.receiver.refusals()[-1]["reason"], reason)

    def assert_body_unread(self, request) -> None:
        self.assertEqual(request.rfile.tell(), 0)
        self.assertTrue(request.close_connection)

    def test_valid_signature_reaches_normal_processing(self):
        raw = json.dumps(payload()).encode()
        request = self.post(raw, sign(raw))
        status, result = request.responses[0]
        self.assertEqual(status, 200)
        self.assertEqual(result, {"accepted": True, "ignored": False,
                                  "duplicate": False, "event_id": "event-1"})
        self.accept.assert_called_once_with(
            self.receiver, delivery="delivery-1", event="pull_request", raw=raw)
        self.storage_accept.assert_called_once_with(
            self.graph, delivery="delivery-1", event="pull_request", raw=raw,
            payload=payload(), normalized={
                "action": "opened", "installation_id": 91, "repository_id": 42,
                "repository_full_name": "owner/repo"},
            received_at="2023-11-14T22:13:20Z")
        self.assertIn(("put_node", "Event"), self.graph.effects)
        self.assertFalse(request.close_connection)
        self.assertEqual(self.receiver.refusals(), [])

    def test_uppercase_hex_signature_is_valid(self):
        raw = b"{}"
        request = self.post(raw, sign(raw).upper().replace("SHA256=", "sha256="),
                            event="ping")
        self.assertEqual(request.responses[0][0], 200)
        self.assertTrue(request.responses[0][1]["ignored"])
        self.accept.assert_called_once()
        self.storage_accept.assert_not_called()

    def test_missing_signature_is_refused_before_body_read(self):
        raw = json.dumps(payload()).encode()
        for supplied in (None, ""):
            with self.subTest(supplied=supplied):
                request = self.post(raw, supplied)
                self.assert_refused(request, 401, "github_webhook_signature_invalid",
                                    "signature_missing")
                self.assert_body_unread(request)

    def test_malformed_signature_is_refused_before_body_read(self):
        raw = json.dumps(payload()).encode()
        digest = sign(raw).removeprefix("sha256=")
        for supplied in ("sha256=not-hex", "sha1=" + digest[:40], digest,
                         "sha256=" + digest[:-1], "sha256=" + digest + "0",
                         " sha256=" + digest):
            with self.subTest(supplied=supplied):
                request = self.post(raw, supplied)
                self.assert_refused(request, 401, "github_webhook_signature_invalid",
                                    "signature_malformed")
                self.assert_body_unread(request)

    def test_wrong_secret_is_refused(self):
        raw = json.dumps(payload()).encode()
        request = self.post(raw, sign(raw, "some-other-secret"))
        self.assert_refused(request, 401, "github_webhook_signature_invalid",
                            "signature_mismatch")
        self.assertEqual(request.rfile.tell(), len(raw))
        self.assertFalse(request.close_connection)

    def test_tampered_body_is_refused(self):
        original = json.dumps(payload()).encode()
        tampered = original.replace(b'"opened"', b'"closed"')
        self.assertNotEqual(original, tampered)
        request = self.post(tampered, sign(original))
        self.assert_refused(request, 401, "github_webhook_signature_invalid",
                            "signature_mismatch")

    def test_unavailable_secret_fails_closed(self):
        raw = json.dumps(payload()).encode()
        for configured in ("", None):
            with self.subTest(configured=configured), mock.patch.dict(os.environ):
                if configured is None:
                    os.environ.pop(WEBHOOK_SECRET_ENV, None)
                else:
                    os.environ[WEBHOOK_SECRET_ENV] = configured
                request = self.post(raw, sign(raw, ""))
                self.assert_refused(request, 503, "github_webhook_not_configured",
                                    "secret_unavailable")
                self.assert_body_unread(request)

    def test_refusal_records_are_bounded_and_secret_free(self):
        raw = json.dumps(payload()).encode()
        wrong = sign(raw, "some-other-secret")
        for index in range(WEBHOOK_REFUSAL_LIMIT + 5):
            self.post(raw, wrong, delivery=f"refused-{index}")
        self.post(raw, None, delivery="bad delivery id " + "x" * 500, event="Not An Event")
        records = self.receiver.refusals()
        self.assertEqual(len(records), WEBHOOK_REFUSAL_LIMIT)
        self.assertEqual(records[0]["delivery"], "refused-6")
        self.assertEqual(records[-1], {"reason": "signature_missing", "delivery": None,
                                       "event": None,
                                       "refused_at": "2023-11-14T22:13:20Z"})
        self.assertEqual(records[-2], {"reason": "signature_mismatch",
                                       "delivery": f"refused-{WEBHOOK_REFUSAL_LIMIT + 4}",
                                       "event": "pull_request",
                                       "refused_at": "2023-11-14T22:13:20Z"})
        rendered = json.dumps(records)
        for retained in (SECRET, wrong, wrong.removeprefix("sha256="),
                         BODY_SENTINEL, raw.decode()):
            self.assertNotIn(retained, rendered)
        self.accept.assert_not_called()
        self.storage_accept.assert_not_called()
        self.assertEqual(self.graph.effects, [])

    def test_refusal_records_are_copies(self):
        self.post(b"{}", None)
        self.receiver.refusals()[0]["reason"] = "edited"
        self.assertEqual(self.receiver.refusals()[0]["reason"], "signature_missing")


if __name__ == "__main__":
    unittest.main()
