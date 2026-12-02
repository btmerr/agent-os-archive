"""Hermetic lane for loopback HTTP availability + security hardening.

Covers security headers, long-poll admission bounds, external-link allowlist,
and webhook body read deadlines. No runner.process, no live engines. The
graph, the bearer credential and the browser owner link live in a disposable
PostgreSQL workspace (tests/native_case.py).
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos.server import (
    CONTENT_SECURITY_POLICY,
    SOCKET_TIMEOUT_SECONDS,
    TS_LOGIN_HEADER,
    _safe_external_href,
    make_handler,
)
from agentos import server as server_module
from agentos.storage.bearer import CredentialAdmin
from agentos.storage.database import StorageError
from agentos.storage.runtime import http_authority
from agentos.storage.service_jobs import ServiceJobs
from tests.factories import NativeGraphCase
from tests.native_case import NativeCase, refuse_sqlite_graph

BROWSER_LOGIN = "hardening@example.test"


REQUIRED_SECURITY_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


def _header(headers: dict, name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


class _RecordingReplay:
    """Pass through to the native replay store, recording each reservation step."""

    def __init__(self, replay):
        self.replay, self.calls = replay, []
        self.validate_key = replay.validate_key

    def begin(self, *args, **kwargs):
        decision = self.replay.begin(*args, **kwargs)
        self.calls.append(("begin", decision.action))
        return decision

    def complete(self, *args, **kwargs):
        self.calls.append(("complete", args[4]))
        return self.replay.complete(*args, **kwargs)


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class SafeExternalHrefTest(unittest.TestCase):
    def test_https_passes_javascript_rejected(self):
        self.assertEqual(
            _safe_external_href("https://github.com/btmerr/agent-os-v1/pull/1"),
            "https://github.com/btmerr/agent-os-v1/pull/1")
        self.assertEqual(
            _safe_external_href("http://example.test/pr/2"),
            "http://example.test/pr/2")
        self.assertEqual(_safe_external_href("javascript:alert(1)"), "")
        self.assertEqual(_safe_external_href("data:text/html,hi"), "")
        self.assertEqual(_safe_external_href("file:///etc/passwd"), "")
        self.assertEqual(_safe_external_href("//evil.example/path"), "")
        self.assertEqual(_safe_external_href("/relative/path"), "")
        self.assertEqual(_safe_external_href(""), "")
        self.assertEqual(_safe_external_href(None), "")


class HttpHardeningServerTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.jobs = ServiceJobs(self.service)
        self.addCleanup(self.jobs.close)
        # The native browser owner is the one login the host links explicitly.
        self.graph.runtime_config = {"browser_login": BROWSER_LOGIN}
        # The agent's bearer credential belongs to an enrolled principal
        # with a project membership.
        workspace = self.scope.workspace
        person = self.identities.person(workspace, "hardening-agent")
        principal = self.identities.principal(
            workspace, person, provider="legacy-agent-api", subject="hardening-agent")
        self.identities.membership(workspace, self.project, principal, "owner")
        # Credential hashes are unique across the shared cluster.
        self.token = f"http-hardening-{self.id()}"
        CredentialAdmin(self.admin, workspace).enroll("hardening-agent", self.token)
        self.authority = http_authority(self.graph)
        self.replay = _RecordingReplay(self.authority["request_replay"])
        handler = make_handler(
            self.service, self.jobs, ts_identity=BROWSER_LOGIN,
            principal_store=self.authority["principal_store"],
            request_replay=self.replay)
        self.addCleanup(handler.close_contexts)
        try:
            self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        except PermissionError:
            raise unittest.SkipTest("sandbox forbids loopback listener") from None
        self.addCleanup(self.server.server_close)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)

    def _request(self, path: str, *, headers: dict | None = None,
                 method: str = "GET", data: bytes | None = None,
                 timeout: float = 10.0):
        # Without a bearer credential, the request is the linked browser owner's.
        headers = headers or {TS_LOGIN_HEADER: BROWSER_LOGIN}
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            method=method, data=data, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return (response.status, dict(response.headers),
                        response.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, dict(error.headers), error.read()

    def _assert_security_headers(self, headers: dict) -> None:
        for name, expected in REQUIRED_SECURITY_HEADERS.items():
            actual = _header(headers, name)
            self.assertIsNotNone(actual, f"missing security header {name}")
            self.assertEqual(actual, expected, f"header {name} mismatch")

    def test_security_headers_on_static_api_and_error(self):
        status, headers, body = self._request("/style.css")
        self.assertEqual(status, 200)
        self.assertTrue(body, "stylesheet payload present")
        self._assert_security_headers(headers)

        status, headers, _ = self._request("/api/v1/readiness")
        self.assertIn(status, (200, 503))
        self._assert_security_headers(headers)

        status, headers, body = self._request("/api/v1/does-not-exist")
        self.assertEqual(status, 404)
        self._assert_security_headers(headers)
        self.assertIn(b"not_found", body)

    def test_csp_permits_inline_script_pages(self):
        """The settings and cockpit entry surfaces keep their CSP contract."""
        for route in ("/settings", "/brain"):
            with self.subTest(route=route):
                status, headers, body = self._request(route)
                self.assertEqual(status, 200)
                csp = _header(headers, "Content-Security-Policy") or ""
                self.assertIn("'unsafe-inline'", csp)
                self.assertIn("script-src", csp)
                # Pages ship their scripts inline; a policy without
                # 'unsafe-inline' would fail the cockpit. Assert the body
                # still has the script tags the policy must allow.
                self.assertIn(b"<script", body.lower())
                self._assert_security_headers(headers)

    def test_handler_requires_native_request_replay(self):
        with self.assertRaises(StorageError) as raised:
            make_handler(
                self.service, self.jobs, ts_identity=BROWSER_LOGIN,
                principal_store=self.authority["principal_store"])
        self.assertEqual(str(raised.exception), "storage.native_http_authority_required")
        self.assertEqual(
            list(self.service.state_root.rglob("agent-api-idempotency.sqlite3")), [])
        self.assertFalse(hasattr(server_module, "RequestIdempotency"))

    def test_agent_post_replays_through_the_passed_store(self):
        body = b"{}"
        headers = {"Authorization": f"Bearer {self.token}",
                   "Content-Type": "application/json",
                   "Idempotency-Key": "hardening-replay-once"}
        route = "/api/agent/v1/notifications/preferences"
        first = self._request(route, method="POST", data=body, headers=headers)
        second = self._request(route, method="POST", data=body, headers=headers)
        self.assertEqual(first[0], 200, first[2])
        self.assertEqual(second[0], 200)
        self.assertEqual(second[2], first[2])
        self.assertEqual(self.replay.calls, [
            ("begin", "execute"), ("complete", 200), ("begin", "replay")])

    def test_long_poll_admission_over_bound_returns_empty_immediately(self):
        # Hold the single admitted slot in the wait loop, then prove the next
        # poller is rejected with an immediate empty batch.
        release = threading.Event()
        entered_flag = threading.Event()
        holder_done = threading.Event()

        def hold_one() -> None:
            origin = time.monotonic()

            def fake_monotonic() -> float:
                # Freeze the long-poll deadline until the test releases us,
                # then jump past it so the holder exits cleanly.
                if not release.is_set():
                    return origin
                return origin + 1000.0

            def sleeper(_seconds: float) -> None:
                entered_flag.set()
                release.wait(timeout=30)

            try:
                with mock.patch("agentos.server.time.monotonic",
                                side_effect=fake_monotonic), \
                        mock.patch("agentos.server.time.sleep",
                                   side_effect=sleeper), \
                        mock.patch(
                            "agentos.server.EVENT_LONG_POLL_MAX_CONCURRENT",
                            1):
                    self._request(
                        "/api/agent/v1/events"
                        "?since=01ZZZZZZZZZZZZZZZZZZZZZZZZ",
                        headers={"Authorization": f"Bearer {self.token}"},
                        timeout=15.0)
            finally:
                holder_done.set()

        holder = threading.Thread(target=hold_one, daemon=True)
        try:
            with mock.patch(
                    "agentos.server.EVENT_LONG_POLL_MAX_CONCURRENT", 1):
                holder.start()
                self.assertTrue(
                    entered_flag.wait(timeout=5),
                    "holder never entered the long-poll wait loop")

                started = time.monotonic()
                status, headers, body = self._request(
                    "/api/agent/v1/events"
                    "?since=01YYYYYYYYYYYYYYYYYYYYYYYY",
                    headers={"Authorization": f"Bearer {self.token}"},
                    timeout=5.0)
                elapsed = time.monotonic() - started
                self.assertEqual(status, 200)
                self._assert_security_headers(headers)
                page = json.loads(body)
                self.assertEqual(page["events"], [])
                self.assertEqual(
                    page["pagination"]["next_cursor"],
                    "01YYYYYYYYYYYYYYYYYYYYYYYY")
                self.assertEqual(page["pagination"]["returned"], 0)
                # Immediate: must not wait out the long-poll window.
                self.assertLess(elapsed, 2.0)
        finally:
            release.set()
            holder.join(timeout=5)
            self.assertTrue(holder_done.wait(timeout=1))
            # Do not leave a residual admission count for sibling tests.
            from agentos import server as server_mod
            with server_mod._event_long_poll_lock:
                server_mod._event_long_poll_active = 0


class WebhookBodyDeadlineTest(NativeCase):
    """Stalled webhook body reads must error within the socket deadline."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        service = SimpleNamespace(graph=self.graph, state_root=root)
        self.enterContext(mock.patch.dict(
            os.environ, {"AGENTOS_GITHUB_WEBHOOK_SECRET": "webhook-secret"}))
        # No job runner: the webhook route never reaches one, and a native
        # job runner needs a full service.
        self.handler_cls = make_handler(
            service, mock.Mock(), ts_identity="owner@example",
            **http_authority(self.graph))
        self.addCleanup(self.handler_cls.close_contexts)

    def test_stalled_webhook_body_errors_within_socket_deadline(self):
        # Socketpair fixture: claim Content-Length but never finish the body.
        server_sock, client_sock = socket.socketpair()
        self.addCleanup(server_sock.close)
        self.addCleanup(client_sock.close)

        short_timeout = 0.4
        request_head = (
            b"POST /api/v1/github/webhook HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: 64\r\n"
            b"X-GitHub-Event: pull_request\r\n"
            b"X-GitHub-Delivery: deadline-1\r\n"
            # Well formed, so the handler goes on to read the body.
            b"X-Hub-Signature-256: sha256=" + b"0" * 64 + b"\r\n"
            b"Connection: close\r\n"
            b"\r\n"
            # Partial body only — short of Content-Length: 64.
            b'{"partial":'
        )

        class _Server:
            def __init__(self, handler_cls):
                self.RequestHandlerClass = handler_cls

        # BaseHTTPRequestHandler runs handle() inside __init__, so feed the
        # partial request just before construction and stall afterward.
        client_sock.sendall(request_head)
        started = time.monotonic()
        with mock.patch(
                "agentos.server.SOCKET_TIMEOUT_SECONDS", short_timeout):
            # Construction drives setup → handle → finish on this thread.
            self.handler_cls(
                server_sock, ("127.0.0.1", 9), _Server(self.handler_cls))
        elapsed = time.monotonic() - started

        # Bounded: must not hang anywhere near the production timeout budget.
        self.assertLess(elapsed, SOCKET_TIMEOUT_SECONDS)
        self.assertGreaterEqual(elapsed, short_timeout * 0.5)

        client_sock.settimeout(1.0)
        chunks: list[bytes] = []
        try:
            while True:
                piece = client_sock.recv(65536)
                if not piece:
                    break
                chunks.append(piece)
        except (TimeoutError, socket.timeout, OSError):
            pass
        raw = b"".join(chunks)
        self.assertTrue(raw, "handler must respond when the body stalls")
        self.assertTrue(
            raw.startswith(b"HTTP/1.1 400")
            or b"github_webhook_body_invalid" in raw,
            raw[:300])
        # Error responses carry the same security headers as every other path.
        self.assertIn(b"Content-Security-Policy:", raw)
        self.assertIn(b"X-Content-Type-Options: nosniff", raw)
        self.assertIn(b"Referrer-Policy: no-referrer", raw)
        self.assertIn(b"X-Frame-Options: DENY", raw)


if __name__ == "__main__":
    unittest.main()
