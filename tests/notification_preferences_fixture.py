"""Serve the native notification preferences proof: python3 -B -m tests.notification_preferences_fixture.

Only 127.0.0.1:8767 is served. No live configuration or credentials are read:
policy lives in a disposable state root that every reset replaces. The
preferences route is the real attention.notification_preferences_projection,
and notify.* writes go through agentos.policy's own validation, so a refused
value carries the same error code and status the server would send.
"""

import io
import json
import os
import re
import shutil
import signal
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import unquote, urlsplit

from agentos import attention, policy
from agentos.paths import STATE_ROOT_ENV
from agentos.server import _policy_error_status
from tools import verify_work_browser as fixture

NOTIFY_KEYS = frozenset({
    "notify.quiet_hours", "notify.quiet_hours_timezone",
    "notify.digest_max_count", "notify.digest_max_age_seconds",
})


class Runtime(fixture.FixtureRuntime):
    def reset_notifications(self):
        """Point policy at a fresh, empty state root; drop the previous one."""
        self.discard_state_root()
        self.state_root = Path(tempfile.mkdtemp(prefix="agentos-notify-fixture-"))
        os.environ[STATE_ROOT_ENV] = str(self.state_root)
        policy.reset_store()
        self.notifier = attention.Notifier(None, channels=[])

    def discard_state_root(self):
        root = getattr(self, "state_root", None)
        if root is not None:
            policy.reset_store()
            shutil.rmtree(root, ignore_errors=True)

    def preferences(self):
        return attention.notification_preferences_projection(
            self.notifier, self.state_root / "operational.db", time.time())


class Handler(fixture.Handler):
    def do_GET(self):
        if urlsplit(self.path).path == "/api/agent/v1/notifications/preferences":
            return self._json(self.runtime.preferences())
        return super().do_GET()

    def do_POST(self):
        route = urlsplit(self.path).path
        if route == "/api/v1/notification-fixture/reset":
            self.runtime.reset_notifications()
            return self._json({"reset": True})
        match = re.fullmatch(r"/api/agent/v1/policy/([^/]+)", route)
        if match and unquote(match.group(1)) in NOTIFY_KEYS:
            key = unquote(match.group(1))
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            except json.JSONDecodeError:
                return self._json({"error": "invalid_request"}, 400)
            if "value" not in body:
                return self._json({"error": "invalid_request", "detail": "value is required"}, 400)
            try:
                value = policy.set_value(key, body["value"], "fixture-owner")
            except policy.PolicyError as error:
                return self._json({"error": error.code, "detail": error.detail or ""},
                                  _policy_error_status(error))
            return self._json({"key": key, "value": value})
        return super().do_POST()


class NotificationPreferencesFixtureTests(unittest.TestCase):
    def setUp(self):
        self.environment = mock.patch.dict(os.environ)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.runtime = Runtime(fixture.FixtureConfig())
        self.runtime.reset_notifications()
        self.addCleanup(self.runtime.discard_state_root)

    def request(self, method, path, body=None):
        # Exercise the actual HTTP route methods without opening a socket.
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(runtime=self.runtime)
        handler.path = path
        encoded = json.dumps(body).encode() if body is not None else b""
        handler.rfile = io.BytesIO(encoded)
        handler.headers = {"Content-Length": str(len(encoded))}
        responses = []
        handler._json = lambda value, status=200: responses.append((status, value))
        getattr(handler, "do_" + method)()
        self.assertEqual(len(responses), 1)
        return responses[0]

    def test_preferences_route_serves_live_projection_shape(self):
        status, preferences = self.request("GET", "/api/agent/v1/notifications/preferences")
        self.assertEqual(status, 200)

        def key_paths(value, prefix=()):
            return {prefix + (key,) for key in value} | {
                path for key, child in value.items() if isinstance(child, dict)
                for path in key_paths(child, prefix + (key,))}

        live = attention.notification_preferences_projection(
            self.runtime.notifier, self.runtime.state_root / "operational.db", time.time())
        self.assertEqual(key_paths(preferences), key_paths(live))
        self.assertEqual(set(preferences), {"quiet_hours", "summaries", "delivery", "events"})
        self.assertEqual(set(preferences["events"]), {"BLOCKED", "NEEDS-YOU", "FYI"})
        self.assertEqual(set(preferences["quiet_hours"]),
                         {"window", "timezone", "active", "next_boundary_at"})
        self.assertEqual(set(preferences["summaries"]), {"max_count", "max_age_seconds"})
        self.assertEqual(set(preferences["delivery"]), {"web_queue", "push_devices"})

    def test_save_and_refuse_use_policy_validation(self):
        for key, value in (("notify.quiet_hours", "22:00-07:00"),
                           ("notify.quiet_hours_timezone", "America/New_York")):
            status, saved = self.request("POST", "/api/agent/v1/policy/" + key, {"value": value})
            self.assertEqual((status, saved), (200, {"key": key, "value": value}))
        _, preferences = self.request("GET", "/api/agent/v1/notifications/preferences")
        self.assertEqual(preferences["quiet_hours"]["window"], "22:00-07:00")
        self.assertEqual(preferences["quiet_hours"]["timezone"], "America/New_York")
        with self.assertRaises(policy.PolicyError) as refused:
            policy.set_value("notify.quiet_hours", "25:00-07:00", "fixture-owner")
        status, error = self.request("POST", "/api/agent/v1/policy/notify.quiet_hours",
                                     {"value": "25:00-07:00"})
        self.assertEqual(status, 400)
        self.assertEqual(error["error"], "policy.quiet_hours_value")
        self.assertEqual(error["error"], refused.exception.code)
        _, after = self.request("GET", "/api/agent/v1/notifications/preferences")
        self.assertEqual(after["quiet_hours"]["window"], "22:00-07:00")
        self.assertEqual(after["quiet_hours"]["timezone"], "America/New_York")


def main():
    config = fixture.FixtureConfig()
    runtime = Runtime(config)
    runtime.reset_notifications()
    server = fixture.FixtureServer(("127.0.0.1", 8767), Handler, config, runtime)

    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    print("Disposable notification preferences fixture ready on 8767", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.discard_state_root()


if __name__ == "__main__":
    main()
