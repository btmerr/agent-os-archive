"""Per-person notification preferences through real HTTP handlers, without sockets.

Policy and operational data live in a disposable state root. The graph, the
bearer credentials and the browser owner link live in a disposable PostgreSQL
workspace (tests/native_case.py), so each request is authenticated and scoped
by the native HTTP authority. A browser saves under its linked owner principal.
"""

from contextlib import closing
from datetime import datetime
import io
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest import mock
from unittest.mock import patch

from agentos import attention, policy, push, server
from agentos.principals import READ_ONLY_SCOPE
from agentos.server import make_handler
from agentos.storage.bearer import CredentialAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime import http_authority
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


AGENT_ROUTE = "/api/agent/v1/notifications/preferences"
BROWSER_LOGIN = "owner@example.test"
BROWSER_ROUTE = "/api/v1/notifications/preferences"
FIELDS = ("quiet_hours", "quiet_hours_timezone", "digest_max_count", "digest_max_age_seconds")
NOW = datetime.fromisoformat("2026-07-02T06:00:00+00:00").timestamp()


class BufferedConnection:
    def __init__(self, method, route, headers, body):
        data = json.dumps(body).encode() if body is not None else b""
        head = (f"{method} {route} HTTP/1.0\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(data)}\r\n"
                + "".join(f"{key}: {value}\r\n" for key, value in headers.items()) + "\r\n")
        self.input = io.BytesIO(head.encode() + data)
        self.output = io.BytesIO()

    def makefile(self, *_args):
        return self.input

    def sendall(self, data):
        self.output.write(data)


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class NotificationPreferencesTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        # Policy writes record their audit in the state root's graph: this
        # disposable project. It also sets AGENTOS_STATE_ROOT for the test.
        self.root = self.configure_native_state()
        self.operational = self.root / "operational.db"
        self.store = policy.PolicyStore(self.root / "policy.json")
        store_patch = patch("agentos.policy._store", return_value=self.store)
        store_patch.start()
        self.addCleanup(store_patch.stop)
        # The host configuration links one browser owner: the workspace owner principal.
        self.graph.runtime_config = {"browser_login": BROWSER_LOGIN}
        self.notifier = attention.Notifier(self.graph, channels=[])
        self.addCleanup(self.notifier.close)
        self.service = SimpleNamespace(graph=self.graph, state_root=self.root, notifier=self.notifier,
                                       startup_canaries_ready=True)
        self.tokens = self.enroll(self.scope.workspace, self.project)

        def compose(_base, scope, project):
            graph = ProjectGraph(self.database, scope, project)
            graph.runtime_config = {"browser_login": BROWSER_LOGIN}
            service = SimpleNamespace(graph=graph, state_root=self.root, notifier=self.notifier)
            return service, mock.Mock()

        self.enterContext(mock.patch("agentos.storage.http_contexts.compose", side_effect=compose))
        self.enterContext(mock.patch.multiple(server, GitHubWebhookReceiver=mock.DEFAULT,
                                              RepositoryRegistry=mock.DEFAULT))
        self.handler = self.make_handler(self.service, ts_identity=BROWSER_LOGIN)
        self.owner = str(self.scope.principal)

    def enroll(self, workspace, project, *, suffix=""):
        """Bearer tokens for enrolled legacy-agent principals with project memberships."""
        credentials, tokens = CredentialAdmin(self.admin, workspace), {}
        for name, scope, role in (("alice", "full", "owner"), ("bob", "full", "owner"),
                                  ("newcomer", "full", "owner"), ("reader", READ_ONLY_SCOPE, "reader")):
            person = self.identities.person(workspace, name)
            principal = self.identities.principal(workspace, person, provider="legacy-agent-api", subject=name)
            self.identities.membership(workspace, project, principal, role)
            # Credential hashes are unique across the shared cluster.
            tokens[name] = f"preferences-{name}-{self.id()}{suffix}"
            credentials.enroll(name, tokens[name], scope=scope)
        # Only alice's credential carries the owner flag, for her browser write.
        credentials.set_owner("alice", True)
        return tokens

    def make_handler(self, service, *, ts_identity):
        handler = make_handler(service, mock.Mock(), ts_identity=ts_identity, _build_identity={},
                               **http_authority(service.graph))
        self.addCleanup(handler.close_contexts)
        return handler

    def call(self, method="GET", *, person=None, body=None, browser=False, headers=None, handler=None):
        request_headers = {}
        if browser:
            request_headers.update({"Tailscale-User-Login": BROWSER_LOGIN,
                                    "Cookie": "agentos_csrf=preferences", "X-Agentos-Csrf": "preferences"})
        if person:
            request_headers["Authorization"] = f"Bearer {self.tokens[person]}"
        request_headers.update(headers or {})
        connection = BufferedConnection(method, BROWSER_ROUTE if browser else AGENT_ROUTE, request_headers, body)
        with patch("agentos.server.time.time", return_value=NOW):
            (handler or self.handler)(connection, ("127.0.0.1", 12345), None)
        response_headers, payload = connection.output.getvalue().split(b"\r\n\r\n", 1)
        self.assertIn(b"Content-Type: application/json", response_headers)
        return int(response_headers.split()[1]), json.loads(payload)

    def preferences(self, **kwargs):
        status, result = self.call(**kwargs)
        self.assertEqual(status, 200, result)
        return result

    def saved_rows(self):
        with closing(sqlite3.connect(self.operational)) as connection:
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'notification_preferences'").fetchone()
            return connection.execute(
                "SELECT * FROM notification_preferences ORDER BY workspace, person").fetchall() if exists else []

    def assert_values(self, result, values, source="person"):
        self.assertEqual(result["quiet_hours"]["window"], values["quiet_hours"])
        self.assertEqual(result["quiet_hours"]["timezone"], values["quiet_hours_timezone"])
        self.assertEqual(result["summaries"], {"max_count": values["digest_max_count"],
                                               "max_age_seconds": values["digest_max_age_seconds"]})
        self.assertEqual(result["sources"], dict.fromkeys(FIELDS, source))

    def test_principals_and_browser_save_only_their_own_preferences(self):
        alice = dict(zip(FIELDS, ("22:00-07:00", "America/New_York", 8, 900)))
        bob = dict(zip(FIELDS, ("08:00-12:00", "Asia/Tokyo", 12, 1200)))
        original_browser = self.preferences(browser=True)
        saved = {}
        for person, values in (("alice", alice), ("bob", bob)):
            result = self.preferences(method="POST", person=person, body={**values, "actor": "someone-else"})
            self.assert_values(result, values)
            saved[person] = result
        self.assertEqual(self.preferences(browser=True), original_browser)
        browser = dict(zip(FIELDS, ("01:00-03:00", "Europe/London", 2, 60)))
        self.assert_values(self.preferences(method="POST", browser=True, body=browser), browser)
        self.assert_values(self.preferences(browser=True), browser)
        for person, values in (("alice", alice), ("bob", bob)):
            result = self.preferences(person=person)
            self.assert_values(result, values)
            self.assertEqual(result, saved[person])
        self.assertEqual({row[1] for row in self.saved_rows()}, {"alice", "bob", self.owner})
        self.assertEqual(self.store.overrides(), {})

    def test_unsaved_person_inherits_policy_and_workspace_isolation(self):
        installation = dict(zip(FIELDS, ("21:00-06:00", "Europe/Paris", 17, 1800)))
        for field, value in installation.items():
            self.store.set_value(f"notify.{field}", value, "fixture")
        self.assert_values(self.preferences(person="newcomer"), installation, "installation")
        # A second workspace with its own alice, served by its own handler.
        from tools.postgres_rehearsal import scoped_identity
        second_scope, _reader, second_project, _private = scoped_identity(self.admin, self.id() + ":second")
        second_graph = ProjectGraph(self.database, second_scope, second_project)
        second_graph.runtime_config = {"browser_login": BROWSER_LOGIN}
        second_tokens = self.enroll(second_scope.workspace, second_project, suffix=":second")
        second = self.make_handler(SimpleNamespace(graph=second_graph, state_root=self.root,
                                                   notifier=self.notifier, startup_canaries_ready=True),
                                   ts_identity=BROWSER_LOGIN)
        personal = dict(zip(FIELDS, ("23:00-08:00", "UTC", 3, 100)))
        self.assert_values(self.preferences(method="POST", person="alice", body=personal), personal)
        status, result = self.call(handler=second, headers={"Authorization": f"Bearer {second_tokens['alice']}"})
        self.assertEqual(status, 200, result)
        self.assert_values(result, installation, "installation")
        self.assert_values(self.preferences(person="alice"), personal)
        self.assert_values(self.preferences(person="bob"), installation, "installation")

    def test_partial_updates_inherit_each_unsaved_field_and_keep_empty_and_zero(self):
        self.preferences(method="POST", person="alice", body={"quiet_hours": ""})
        self.store.set_value("notify.quiet_hours", "22:00-07:00", "fixture")
        self.store.set_value("notify.digest_max_count", 19, "fixture")
        result = self.preferences(method="POST", person="alice", body={"digest_max_age_seconds": 0})
        self.assertEqual(result["quiet_hours"], {"window": "", "timezone": "UTC", "active": False,
                                                 "next_boundary_at": None})
        self.assertEqual(result["summaries"], {"max_count": 19, "max_age_seconds": 0})
        self.assertEqual(result["sources"], {"quiet_hours": "person", "quiet_hours_timezone": "installation",
                                            "digest_max_count": "installation", "digest_max_age_seconds": "person"})
        self.assertEqual(len(self.saved_rows()), 1)

    def test_invalid_posts_return_policy_refusals_and_store_nothing(self):
        invalid = (("quiet_hours", "25:00-07:00", "policy.quiet_hours_value"),
                   ("quiet_hours_timezone", "Unknown/Nowhere", "policy.quiet_hours_value"),
                   ("digest_max_count", "many", "policy.type_mismatch"),
                   ("digest_max_count", 2.5, "policy.type_mismatch"),
                   ("digest_max_count", True, "policy.type_mismatch"),
                   ("digest_max_age_seconds", None, "policy.type_mismatch"))
        for browser in (False, True):
            for field, value, code in invalid:
                with self.subTest(browser=browser, field=field, value=value):
                    status, refusal = self.call("POST", browser=browser, person=None if browser else "alice",
                                                body={"quiet_hours": "20:00-06:00", field: value})
                    self.assertEqual((status, refusal), (400, {"error": code, "detail": f"notify.{field}"}))
                    self.assertEqual(self.saved_rows(), [])
        self.preferences(method="POST", person="alice", body={"digest_max_count": 7})
        before = self.saved_rows()
        self.assertEqual(self.call("POST", person="alice", body={"digest_max_count": 10,
                                                                "quiet_hours": "25:00-07:00"})[0], 400)
        self.assertEqual(self.saved_rows(), before)

    def test_policy_numeric_bounds_and_unknown_fields(self):
        result = self.preferences(method="POST", person="alice",
                                  body={"digest_max_count": 200, "digest_max_age_seconds": -1})
        self.assertEqual(result["summaries"], {"max_count": 100, "max_age_seconds": 0})
        result = self.preferences(method="POST", person="alice",
                                  body={"digest_max_count": -1, "digest_max_age_seconds": 999999})
        self.assertEqual(result["summaries"], {"max_count": 1, "max_age_seconds": 86400})
        before = self.saved_rows()
        status, refusal = self.call("POST", person="alice", body={"person": "bob", "digest_max_count": 5})
        self.assertEqual((status, refusal["error"]), (400, "policy.unknown_key"))
        self.assertEqual(self.saved_rows(), before)

    def test_authentication_scope_csrf_and_browser_owner_checks(self):
        for method in ("GET", "POST"):
            # Without a bearer token the native browser sign-in check refuses
            # the request as identity_required (403).
            self.assertEqual(self.call(method, body={}), (403, {"error": "identity_required", "detail": ""}))
            self.assertEqual(self.call(method, body={}, headers={"Authorization": "Bearer invalid"})[0], 401)
        self.assertEqual(self.call("GET", person="reader")[0], 200)
        self.assertEqual(self.call("POST", person="reader", body={"digest_max_count": 4})[0], 403)
        for headers in ({"Cookie": ""}, {"X-Agentos-Csrf": "mismatch"},
                        {"Tailscale-User-Login": "someone-else"}):
            self.assertEqual(self.call("POST", browser=True, body={"digest_max_count": 4}, headers=headers)[0], 403)
        with patch("agentos.storage.http_authority.ProjectPrincipals.is_owner", return_value=False):
            self.assertEqual(self.call("POST", browser=True, body={"digest_max_count": 4})[0], 403)
        self.assertEqual(self.saved_rows(), [])

    def test_browser_bearer_uses_the_credential_person_and_unlinked_local_browser_is_refused(self):
        self.preferences(method="POST", browser=True, person="alice", body={"digest_max_count": 9})
        self.assertEqual(self.preferences(person="alice")["summaries"]["max_count"], 9)
        self.assertEqual(self.preferences(browser=True)["sources"]["digest_max_count"], "installation")
        self.assertEqual(self.call("POST", browser=True, person="reader", body={"digest_max_count": 4})[0], 403)
        # A local browser without the host's linked sign-in has no person to
        # save under: the native authority grants no ambient loopback access.
        local = self.make_handler(self.service, ts_identity=None)
        for method in ("POST", "GET"):
            self.assertEqual(self.call(method, browser=True, body={"digest_max_count": 6},
                                       headers={"Tailscale-User-Login": ""}, handler=local),
                             (403, {"error": "identity_required", "detail": ""}))
        self.assertEqual({row[1] for row in self.saved_rows()}, {"alice"})

    def test_reused_connection_does_not_reuse_the_previous_person(self):
        calls = [("GET", {"Authorization": f"Bearer {self.tokens['alice']}"}, None, False),
                 ("POST", {"Authorization": f"Bearer {self.tokens['bob']}"}, {"digest_max_count": 9}, False),
                 ("GET", {"Tailscale-User-Login": BROWSER_LOGIN}, None, True),
                 ("POST", {"Tailscale-User-Login": BROWSER_LOGIN, "Cookie": "agentos_csrf=preferences",
                           "X-Agentos-Csrf": "preferences", "Connection": "close"}, {"digest_max_count": 3}, True)]
        connection = BufferedConnection("GET", AGENT_ROUTE, {}, None)
        requests = []
        for method, headers, body, browser in calls:
            request = BufferedConnection(method, BROWSER_ROUTE if browser else AGENT_ROUTE, headers, body)
            requests.append(request.input.getvalue().replace(b"HTTP/1.0", b"HTTP/1.1", 1))
        connection.input = io.BytesIO(b"".join(requests))
        self.handler(connection, ("127.0.0.1", 12345), None)
        remaining, responses = connection.output.getvalue(), []
        while remaining:
            head, remaining = remaining.split(b"\r\n\r\n", 1)
            length = int(next(line.split(b":", 1)[1] for line in head.split(b"\r\n")
                              if line.lower().startswith(b"content-length:")))
            self.assertEqual(int(head.split()[1]), 200)
            responses.append(json.loads(remaining[:length]))
            remaining = remaining[length:]
        self.assertEqual(len(responses), 4)
        self.assertEqual(responses[2]["sources"], dict.fromkeys(FIELDS, "installation"))
        self.assertEqual({row[1] for row in self.saved_rows()}, {"bob", self.owner})
        self.assertEqual(self.preferences(person="bob")["summaries"]["max_count"], 9)
        self.assertEqual(responses[3]["summaries"]["max_count"], 3)

    def test_quiet_status_uses_personal_timezone_and_preserves_projection_shape(self):
        base = attention.notification_preferences_projection(self.notifier, self.operational, NOW)
        result = self.preferences(method="POST", person="alice",
                                  body={"quiet_hours": "22:00-07:00", "quiet_hours_timezone": "America/New_York"})
        boundary = datetime.fromisoformat("2026-07-02T11:00:00+00:00").timestamp()
        self.assertEqual(result["quiet_hours"], {"window": "22:00-07:00", "timezone": "America/New_York",
                                                 "active": True, "next_boundary_at": boundary})
        self.assertEqual(set(result) - {"sources"}, set(base))
        for key in base:
            self.assertEqual(set(result[key]), set(base[key]))
        self.assertEqual(result["delivery"], base["delivery"])
        self.assertEqual(result["events"], base["events"])
        # A fresh opener reads persisted values, rather than a handler cache.
        values, sources = push.effective_notification_preferences(
            self.operational, str(self.scope.workspace), "alice")
        self.assertEqual((values["quiet_hours"], sources["quiet_hours"]), ("22:00-07:00", "person"))


if __name__ == "__main__":
    unittest.main()
