"""Hermetic HTTP tests for the policy registry surface (M3).

ThreadingHTTPServer on a disposable PostgreSQL project and a temporary state
root, never the live ~/.local/state/agent-os-v1 tree. Covers web + agent GET
shape, POST happy path with Event provenance, unknown key, safety-floor
rejection, CSRF on web, and an enrolled bearer on agent.
"""

from __future__ import annotations

from contextlib import ExitStack
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos import approval_binding
from agentos.mission import mission_digest
from agentos import policy as policy_mod
from agentos.policy_requeue import requeue
from agentos.policy import (
    ERR_TRANSACTION_FAILED,
    EVENT_KIND,
    PolicyError,
    PolicyStore,
    REGISTRY,
    reset_store,
)
from agentos.server import TS_LOGIN_HEADER, make_handler, policy_projection
from agentos.service import RESPIN_CHAIN_LIMIT, _same_work
from agentos.storage.bearer import CredentialAdmin
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime import http_authority
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.service_jobs import ServiceJobs
from tests.factories import make_service
from tests.native_case import NativeCase, refuse_sqlite_graph
from tools.postgres_rehearsal import scoped_identity

try:
    from tests.test_service_loop import StubEngine, StubOracle, _git, proposal
except ModuleNotFoundError:  # unittest discovery adds tests/ to sys.path
    from test_service_loop import StubEngine, StubOracle, _git, proposal

try:
    from tests.test_service_loop import APPROVE_REVIEW
except ModuleNotFoundError:
    from test_service_loop import APPROVE_REVIEW

BROWSER_LOGIN = "brian@github"
AGENT_TOKEN = "policy-test-token"
AGENT_SUBJECT = "policy-agent"


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class PolicyProjectionTest(NativeCase):
    def test_latest_change_per_key_without_broad_graph_reads(self):
        first = "notify.digest_max_count"
        second = "driver.poll_seconds"
        unchanged = "safety.kernel_sandbox"
        expected = {}
        for actor, changes in (
                ("older", ((first, 5), (second, 6))),
                ("newest", ((second, 7), (first, 8)))):
            for key, old in changes:
                node = self.graph.put_node("Event", {
                    "kind": EVENT_KIND, "key": key,
                    "actor": f"{actor}:{key}", "old": old,
                }, {"creator": "test"})
                expected[key] = {
                    "actor": f"{actor}:{key}", "at": node.created_at,
                    "old": old,
                }
        with tempfile.TemporaryDirectory() as temporary:
            store = PolicyStore(Path(temporary) / "policy.json")
            with mock.patch("agentos.server.policy_api._store", return_value=store), \
                 mock.patch.object(self.graph, "iter_type", side_effect=AssertionError("broad read")), \
                 mock.patch.object(self.graph, "nodes_of_type", side_effect=AssertionError("broad read")):
                actual = policy_projection(SimpleNamespace(graph=self.graph))
        for key in (first, second):
            self.assertEqual(actual[key]["last_changed"], expected[key])
        self.assertIsNone(actual[unchanged]["last_changed"])


class PolicyApiTest(NativeCase):
    """The tests share one project and one server, as they shared one
    SQLite graph before."""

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
        root = Path(cls._resources.enter_context(
            tempfile.TemporaryDirectory())).resolve()
        cls.state = root / "state"
        cls.state.mkdir()
        cls.repo = root / "repo"
        cls.repo.mkdir()
        _git(cls.repo, "init", "-b", "main")
        (cls.repo / "README.md").write_text("hi\n")
        _git(cls.repo, "add", "-A")
        _git(cls.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "init")

        cls._resources.enter_context(
            mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(cls.state)}))
        reset_store()
        cls._resources.callback(reset_store)

        cls.scope, _reader, cls.project, _private = scoped_identity(
            cls.admin, cls.__qualname__)
        database = Database(cls.runtime_dsn)
        cls._resources.callback(database.close)
        cls.graph = ProjectGraph(database, cls.scope, cls.project)
        identities = IdentityAdmin(cls.admin)
        persistence = PostgresServicePersistence(
            cls.graph, blobs=BlobStore(root / "blobs"),
            host=identities.host(cls.scope.workspace, "policy HTTP fixture"),
            notification_channels=[])
        cls._resources.callback(persistence.notifier.close)
        cls.service = make_service(
            cls.graph, cls.state, persistence=persistence,
            oracle_transports={
                "stub": StubOracle("stub", [proposal() for _ in range(8)]),
                "reviewer": StubOracle("reviewer", [APPROVE_REVIEW]),
            },
            engines={"stub": StubEngine("true")},
        )
        identities.bind_checkout(
            cls.scope.workspace, cls.service.registry.host,
            cls.repo.as_posix(), cls.project)
        # The native Agent API resolves only an enrolled principal; it is
        # the actor of an agent policy change, whatever the body says.
        cls.agent = identities.principal(
            cls.scope.workspace,
            identities.person(cls.scope.workspace, "policy agent"),
            provider="legacy-agent-api", subject=AGENT_SUBJECT)
        identities.membership(cls.scope.workspace, cls.project, cls.agent, "writer")
        CredentialAdmin(cls.admin, cls.scope.workspace).enroll(
            AGENT_SUBJECT, AGENT_TOKEN)
        cls.jobs = ServiceJobs(cls.service)
        cls._resources.callback(cls.jobs.close)
        # The native browser owner is the one login the host links explicitly.
        cls.graph.runtime_config = {"browser_login": BROWSER_LOGIN}
        handler = make_handler(cls.service, cls.jobs, ts_identity=BROWSER_LOGIN,
                               **http_authority(cls.graph))
        cls._resources.callback(handler.close_contexts)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls._resources.callback(cls.server.server_close)
        cls.port = cls.server.server_address[1]
        cls.server_thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        cls._resources.callback(cls.server_thread.join, 10)
        cls._resources.callback(cls.server.shutdown)

    @classmethod
    def tearDownClass(cls):
        resources = getattr(cls, "_resources", None)
        if resources is not None:
            resources.close()
        super().tearDownClass()

    def setUp(self):
        # NativeCase.setUp would provision a fresh project the server never sees.
        pass

    def _request(self, path, *, method="GET", body=None, headers=None, login=True):
        headers = dict(headers or {})
        if login and "Authorization" not in headers:
            # The native browser owner always arrives with the linked login.
            headers.setdefault(TS_LOGIN_HEADER, BROWSER_LOGIN)
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            try:
                return error.code, dict(error.headers), error.read()
            finally:
                error.close()

    def _csrf(self, token="policy-csrf"):
        return {"Cookie": f"agentos_csrf={token}",
                "X-Agentos-Csrf": token,
                "Content-Type": "application/json"}

    def _agent(self, **extra):
        return {"Authorization": f"Bearer {AGENT_TOKEN}",
                "Content-Type": "application/json", **extra}

    def test_get_shape_web_and_agent(self):
        for path in ("/api/v1/policy", "/api/agent/v1/policy"):
            headers = self._agent() if path.startswith("/api/agent/") else {}
            status, _, raw = self._request(path, headers=headers)
            self.assertEqual(status, 200, path)
            body = json.loads(raw)
            self.assertEqual(set(body), set(REGISTRY))
            for retired in (
                "fix.max_auto_runs",
                "fix.severity_continuation",
                "fix.continuation_auto_for_light_blockers",
            ):
                self.assertNotIn(retired, body)
            sample = body["notify.digest_max_count"]
            for field in (
                "value", "default", "type", "bounds", "category",
                "description", "risk_note", "requires_restart",
                "safety_floor", "modified", "last_changed",
            ):
                self.assertIn(field, sample, field)
            # Defaults and type metadata are stable even if other tests
            # mutate the live override store on this shared server.
            self.assertEqual(sample["default"], 5)
            self.assertEqual(sample["type"], "int")
            self.assertEqual(sample["bounds"], [1, 100])
            self.assertIsInstance(sample["value"], int)
            self.assertIsInstance(sample["modified"], bool)
            self.assertIn(type(sample["last_changed"]).__name__,
                          ("NoneType", "dict"))
            # Safety floor is present, true, and not toggleable via POST.
            floor = body["safety.kernel_sandbox"]
            self.assertIs(floor["safety_floor"], True)
            self.assertIs(floor["value"], True)
            self.assertIs(floor["default"], True)
            self.assertIs(floor["modified"], False)
            self.assertIsNone(floor["last_changed"])
            # Enum bounds serialize as a sorted string list.
            enum = body["verify.scope"]
            self.assertEqual(enum["type"], "enum")
            self.assertEqual(sorted(enum["bounds"]), ["full", "relevant"])

    def test_rejected_file_override_is_visible_in_existing_risk_note(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "policy.json"
            path.write_text(json.dumps({
                "version": 1,
                "values": {"scope.writable_path_enforcement": False},
            }))
            store = PolicyStore(path)
            with mock.patch(
                    "agentos.server.policy_api._store", return_value=store):
                entry = policy_projection(self.service)[
                    "scope.writable_path_enforcement"]
                store.set_value(
                    "driver.poll_seconds", 7, "test", graph=self.graph)
                cleared = policy_projection(self.service)[
                    "scope.writable_path_enforcement"]
        self.assertIs(entry["value"], True)
        self.assertIn(
            "policy.safety_floor:scope.writable_path_enforcement",
            entry["risk_note"],
        )
        self.assertNotIn("Rejected override:", cleared["risk_note"])

    def test_web_post_happy_path_and_provenance(self):
        # Read current value so this stays correct even if re-run.
        status, _, raw = self._request("/api/v1/policy")
        self.assertEqual(status, 200)
        before = json.loads(raw)["notify.digest_max_count"]
        old_value = before["value"]
        new_value = 11 if old_value != 11 else 12

        status, _, raw = self._request(
            "/api/v1/policy/notify.digest_max_count",
            method="POST",
            body={"value": new_value},
            headers={**self._csrf(), TS_LOGIN_HEADER: BROWSER_LOGIN},
        )
        self.assertEqual(status, 200)
        entry = json.loads(raw)
        self.assertEqual(entry["value"], new_value)
        self.assertIs(entry["modified"], True)
        self.assertIsNotNone(entry["last_changed"])
        self.assertEqual(entry["last_changed"]["actor"], "brian@github")
        self.assertEqual(entry["last_changed"]["old"], old_value)
        self.assertTrue(entry["last_changed"]["at"])

        status, _, raw = self._request("/api/v1/policy")
        self.assertEqual(status, 200)
        again = json.loads(raw)["notify.digest_max_count"]
        self.assertEqual(again["value"], new_value)
        self.assertEqual(again["last_changed"]["actor"], "brian@github")
        self.assertEqual(again["last_changed"]["old"], old_value)

        events = [
            n for n in self.graph.nodes_of_type("Event", limit=100)
            if n.payload.get("kind") == EVENT_KIND
            and n.payload.get("key") == "notify.digest_max_count"
        ]
        self.assertGreaterEqual(len(events), 1)
        # Newest first.
        self.assertEqual(events[0].payload["new"], new_value)
        self.assertEqual(events[0].payload["actor"], "brian@github")

    def test_web_post_without_linked_login_changes_nothing(self):
        # The native server has no anonymous loopback "web" actor: a browser
        # change without the linked login is refused and records nothing.
        before = policy_mod.get_bool("github.automerge")
        status, _, raw = self._request(
            "/api/v1/policy/github.automerge",
            method="POST",
            body={"value": not before},
            headers=self._csrf("csrf-web-actor"),
            login=False,
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(raw)["error"], "identity_required")
        self.assertIs(policy_mod.get_bool("github.automerge"), before)

    def test_web_post_unknown_key_and_safety_floor(self):
        status, _, raw = self._request(
            "/api/v1/policy/not.a.real.key",
            method="POST",
            body={"value": 1},
            headers=self._csrf("csrf-unk"),
        )
        self.assertEqual(status, 400)
        err = json.loads(raw)
        self.assertEqual(err["error"], "policy.unknown_key")

        status, _, raw = self._request(
            "/api/v1/policy/safety.kernel_sandbox",
            method="POST",
            body={"value": False},
            headers=self._csrf("csrf-floor"),
        )
        self.assertEqual(status, 403)
        err = json.loads(raw)
        self.assertEqual(err["error"], "policy.safety_floor")
        # Value unchanged.
        status, _, raw = self._request("/api/v1/policy")
        self.assertIs(json.loads(raw)["safety.kernel_sandbox"]["value"], True)

    def test_web_post_constitutional_key(self):
        status, _, raw = self._request(
            "/api/v1/policy/scope.writable_path_enforcement",
            method="POST",
            body={"value": False},
            headers=self._csrf("csrf-constitutional"),
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(raw), {
            "error": "policy.safety_floor",
            "detail": "scope.writable_path_enforcement",
        })

    def test_web_csrf_required(self):
        status, _, raw = self._request(
            "/api/v1/policy/driver.poll_seconds",
            method="POST",
            body={"value": 6},
        )
        self.assertEqual(status, 403)
        self.assertIn(b"csrf_required", raw)

        # Mismatched cookie/header also denied.
        status, _, raw = self._request(
            "/api/v1/policy/driver.poll_seconds",
            method="POST",
            body={"value": 6},
            headers={"Cookie": "agentos_csrf=aaa",
                     "X-Agentos-Csrf": "bbb",
                     "Content-Type": "application/json"},
        )
        self.assertEqual(status, 403)
        self.assertIn(b"csrf_required", raw)

    def test_agent_post_happy_path_and_auth(self):
        route = "/api/agent/v1/policy/notify.digest_max_count"
        # Bearer required.
        status, _, raw = self._request(
            route, method="POST", body={"value": 9})
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(raw)["error"], "unauthorized")

        status, _, raw = self._request(
            "/api/agent/v1/policy", headers=self._agent())
        self.assertEqual(status, 200)
        old_value = json.loads(raw)["notify.digest_max_count"]["value"]
        new_value = 9 if old_value != 9 else 8

        status, _, raw = self._request(
            route, method="POST",
            body={"value": new_value, "actor": "shepherd"},
            headers=self._agent(),
        )
        self.assertEqual(status, 200)
        entry = json.loads(raw)
        self.assertEqual(entry["value"], new_value)
        # The authenticated principal, never the caller-supplied actor.
        self.assertEqual(entry["last_changed"]["actor"], AGENT_SUBJECT)
        self.assertEqual(entry["last_changed"]["old"], old_value)

        # With no actor in the body, the actor is still the principal.
        status, _, raw = self._request(
            "/api/agent/v1/policy/jobs.history_retention_days",
            method="POST",
            body={"value": 14},
            headers=self._agent(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["last_changed"]["actor"], AGENT_SUBJECT)
        self.assertEqual(json.loads(raw)["value"], 14)

        status, _, raw = self._request(
            "/api/agent/v1/policy", headers=self._agent())
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body["notify.digest_max_count"]["value"], new_value)
        self.assertEqual(body["jobs.history_retention_days"]["value"], 14)

    def test_agent_post_that_would_void_open_cards_needs_confirmation(self):
        route = "/api/agent/v1/policy/jobs.history_retention_days"
        with mock.patch("agentos.approval_binding.voided_by_policy_change", return_value=["card-1"]):
            status, _, raw = self._request(route, method="POST", body={"value": 15}, headers=self._agent())
            self.assertEqual(status, 409)
            self.assertEqual(json.loads(raw)["error"], "policy.voids_open_cards")
            self.assertEqual(json.loads(raw)["detail"]["cards"], ["card-1"])
            self.assertEqual(json.loads(raw)["detail"]["missions"], [])
            status, _, raw = self._request(route, method="POST", body={"value": 15, "void_open_cards": True},
                                           headers=self._agent())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["value"], 15)

    def _retire_open_missions(self):
        """Cancel what a test left awaiting approval or launch, so a later
        authorizing change on this shared server voids nothing."""
        for row in self.graph.mission_rows(limit=100):
            if row["state"] in ("SPEC_READY", "APPROVED"):
                self.service.cancel(row["mission_id"])

    def _approved_mission(self):
        self.addCleanup(self._retire_open_missions)
        view = self.service.new_idea(
            idea_text="add greeting", repo_root=str(self.repo), engine="stub")
        approved = self.service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])
        self.assertEqual(approved["state"], "APPROVED")
        self.assertIsNone(self.service._mission_row(view["mission_id"])["run_id"])
        return view

    def _ttl_change(self):
        key = "approval.card_ttl_hours"
        old = policy_mod.get_int(key)
        return key, old, old + 1 if old < 720 else old - 1

    def _missions(self):
        return {node.id for node in self.graph.iter_type("Mission")}

    def _assert_requeued(self, view, pair):
        original_id = view["mission_id"]
        self.assertEqual(pair["mission_id"], original_id)
        successor_id = pair["successor_id"]
        self.assertEqual(self.service._mission_row(original_id)["state"], "CANCELLED")
        row = self.service._mission_row(successor_id)
        self.assertEqual(row["state"], "SPEC_READY")
        successor = self.graph.require(successor_id)
        self.assertEqual(mission_digest(dict(successor.payload)), view["mission_digest"])
        self.assertEqual(successor.payload["repository"]["base_commit"],
                         view["mission"]["repository"]["base_commit"])
        proposers = lambda mission: [node.id for _, node in self.graph.neighbors(
            mission, edge_type="proposes", direction="in")]
        # A new revision of the original's conversation proposes the copy.
        self.assertEqual(proposers(original_id), [view["conversation_id"]])
        [revision] = proposers(successor_id)
        self.assertNotEqual(revision, view["conversation_id"])
        self.assertEqual([node.id for _, node in self.graph.neighbors(
            revision, edge_type="supersedes")], [view["conversation_id"]])
        self.assertEqual(row["conversation_id"], revision)
        self.assertEqual([node.id for _, node in self.graph.neighbors(
            successor_id, edge_type="supersedes", direction="out")], [original_id])
        cards = [node for _, node in self.graph.neighbors(
            successor_id, edge_type="decides", direction="in") if node.type == "Decision"]
        self.assertEqual([card.id for card in cards], [row["decision_id"]])
        card = cards[0]
        self.assertEqual(self.graph.neighbors(card.id, edge_type="answers", direction="in"), [])
        binding = approval_binding.binding_of(card)
        self.assertEqual(binding["policy_digest"], policy_mod.version()["digest"])
        self.assertEqual(binding["action_digest"], view["mission_digest"])
        self.assertIn("approval.card_ttl_hours", card.payload["why_now"])
        self.assertIn(card.id, [entry["decision_id"] for entry in self.service.open_decisions()])
        return successor

    def test_agent_policy_change_requeues_approved_unstarted_mission(self):
        view = self._approved_mission()
        self.assertEqual(self.service.open_decisions(), [])

        status, _, raw = self._request(
            "/api/agent/v1/policy/jobs.history_retention_days", method="POST",
            body={"value": 16}, headers=self._agent())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["value"], 16)
        self.assertNotIn("requeued", json.loads(raw))

        key, old, new = self._ttl_change()
        route = f"/api/agent/v1/policy/{key}"
        status, _, raw = self._request(
            route, method="POST", body={"value": new}, headers=self._agent())
        self.assertEqual(status, 409)
        refusal = json.loads(raw)
        self.assertEqual(refusal["error"], "policy.voids_open_cards")
        self.assertEqual(refusal["detail"]["cards"], [])
        self.assertEqual(refusal["detail"]["missions"], [view["mission_id"]])
        self.assertIn("void_open_cards true", refusal["detail"]["remedy"])
        self.assertEqual(policy_mod.get_int(key), old)

        before = self._missions()
        status, _, raw = self._request(
            route, method="POST", body={"value": new, "void_open_cards": True},
            headers=self._agent())
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["value"], new)
        self.assertEqual(len(result["requeued"]), 1)
        successor = self._assert_requeued(view, result["requeued"][0])
        self.assertEqual(self._missions() - before, {successor.id})

        # Repeating the forced change copies nothing again.
        status, _, raw = self._request(
            route, method="POST", body={"value": new, "void_open_cards": True},
            headers=self._agent())
        self.assertEqual(status, 200)
        self.assertNotIn("requeued", json.loads(raw))
        self.assertEqual(self._missions() - before, {successor.id})

        approved = self.service.approve(
            mission_id=successor.id, digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])
        self.assertEqual(approved["state"], "APPROVED")
        answer = approval_binding.require_launch(
            self.graph, successor.id, dict(successor.payload),
            find=self.service._delivery_approval)
        self.assertEqual(answer.payload["digest"], view["mission_digest"])

    def test_browser_policy_change_requeues_approved_unstarted_mission(self):
        view = self._approved_mission()
        key, _, new = self._ttl_change()
        before = self._missions()
        status, _, raw = self._request(
            f"/api/v1/policy/{key}", method="POST", body={"value": new},
            headers=self._csrf("csrf-requeue"))
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["value"], new)
        self.assertEqual(len(result["requeued"]), 1)
        successor = self._assert_requeued(view, result["requeued"][0])
        self.assertEqual(self._missions() - before, {successor.id})

    def test_policy_change_that_strands_nothing_requeues_nothing(self):
        self.addCleanup(self._retire_open_missions)
        key, _, new = self._ttl_change()
        before = self._missions()
        status, _, raw = self._request(
            f"/api/v1/policy/{key}", method="POST", body={"value": new},
            headers=self._csrf("csrf-requeue-none"))
        self.assertEqual(status, 200)
        self.assertNotIn("requeued", json.loads(raw))
        _, _, new = self._ttl_change()
        status, _, raw = self._request(
            f"/api/agent/v1/policy/{key}", method="POST",
            body={"value": new, "void_open_cards": True}, headers=self._agent())
        self.assertEqual(status, 200)
        self.assertNotIn("requeued", json.loads(raw))
        self.assertEqual(self._missions(), before)

    def test_policy_change_requeues_at_respin_chain_limit_on_both_routes(self):
        for agent in (True, False):
            with self.subTest(agent=agent):
                view = self._approved_mission()
                original = self.graph.require(view["mission_id"])
                newer = original
                for _ in range(RESPIN_CHAIN_LIMIT - 1):
                    prior = self.graph.put_node(
                        "Mission", dict(original.payload), {"creator": "test"})
                    self.graph.put_edge(newer.id, prior.id, "supersedes")
                    newer = prior
                self.assertEqual(len(self.service._same_work_chain(
                    _same_work(original.payload), original.id)), RESPIN_CHAIN_LIMIT)
                key, _, new = self._ttl_change()
                before = self._missions()
                prefix = "/api/agent/v1" if agent else "/api/v1"
                body = {"value": new, "void_open_cards": True} if agent else {"value": new}
                headers = self._agent() if agent else self._csrf("csrf-requeue-limit")
                status, _, raw = self._request(
                    f"{prefix}/policy/{key}", method="POST", body=body, headers=headers)
                self.assertEqual(status, 200, raw)
                result = json.loads(raw)
                self.assertEqual(len(result["requeued"]), 1)
                successor = self._assert_requeued(view, result["requeued"][0])
                self.assertEqual(self._missions() - before, {successor.id})
                self._retire_open_missions()

    def test_requeue_skips_a_mission_that_moved_on(self):
        started = self._approved_mission()
        left = self._approved_mission()
        self.service.cancel(left["mission_id"])
        key, _, new = self._ttl_change()
        policy_mod._store().set_value(key, new, "test", graph=self.graph)
        before = self._missions()
        row_of = self.service._maybe_mission_row

        def with_run(mission_id):
            row = row_of(mission_id)
            return {**row, "run_id": "run-1"} if mission_id == started["mission_id"] else row

        with mock.patch.object(self.service, "_maybe_mission_row", side_effect=with_run):
            requeued = requeue(self.service, [started["mission_id"], left["mission_id"]],
                               policy_key=key, actor="test")
        self.assertEqual(requeued, [])
        self.assertEqual(self._missions(), before)
        self.assertEqual(self.service._mission_row(started["mission_id"])["state"], "APPROVED")
        self.assertEqual(self.service._mission_row(left["mission_id"])["state"], "CANCELLED")

    def test_agent_unknown_and_safety_floor(self):
        status, _, raw = self._request(
            "/api/agent/v1/policy/totally.missing",
            method="POST",
            body={"value": 1},
            headers=self._agent(),
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw)["error"], "policy.unknown_key")

        status, _, raw = self._request(
            "/api/agent/v1/policy/safety.agent_token",
            method="POST",
            body={"value": False, "actor": "attacker"},
            headers=self._agent(),
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(raw)["error"], "policy.safety_floor")

    def test_agent_type_mismatch(self):
        status, _, raw = self._request(
            "/api/agent/v1/policy/notify.digest_max_count",
            method="POST",
            body={"value": "not-an-int"},
            headers=self._agent(),
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw)["error"], "policy.type_mismatch")

    def test_transaction_failure_is_stable_on_both_write_routes(self):
        failure = PolicyError(ERR_TRANSACTION_FAILED, "GraphError")
        with mock.patch(
                "agentos.server.policy_api.set_value", side_effect=failure):
            status, _, raw = self._request(
                "/api/v1/policy/driver.poll_seconds",
                method="POST", body={"value": 6},
                headers=self._csrf("csrf-transaction-failure"),
            )
            self.assertEqual(status, 500)
            self.assertEqual(json.loads(raw), {
                "error": ERR_TRANSACTION_FAILED,
                "detail": "GraphError",
            })

            status, _, raw = self._request(
                "/api/agent/v1/policy/driver.poll_seconds",
                method="POST", body={"value": 6}, headers=self._agent(),
            )
            self.assertEqual(status, 500)
            self.assertEqual(json.loads(raw), {
                "error": ERR_TRANSACTION_FAILED,
                "detail": "GraphError",
            })

    def test_agent_get_requires_bearer(self):
        status, _, raw = self._request("/api/agent/v1/policy")
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(raw)["error"], "unauthorized")

    def test_refused_bearer_is_401_on_agent_routes_and_403_elsewhere(self):
        wrong = {"Authorization": "Bearer wrong", "Content-Type": "application/json"}
        status, _, raw = self._request(
            "/api/agent/v1/policy/driver.poll_seconds", method="POST",
            body={"value": 6}, headers=wrong)
        self.assertEqual((status, json.loads(raw)["error"]), (401, "unauthorized"))
        # The native server answers 401 only on /api/agent/v1 routes; a
        # refused bearer on a browser route is 403 (storage/http_contexts.py).
        status, _, raw = self._request(
            "/api/v1/policy/driver.poll_seconds", method="POST",
            body={"value": 6}, headers=wrong)
        self.assertEqual((status, json.loads(raw)["error"]), (403, "unauthorized"))


if __name__ == "__main__":
    unittest.main()
