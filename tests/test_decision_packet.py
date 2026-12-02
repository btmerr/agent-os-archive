"""Risk-aware decision packets (roadmap E10, first slice)."""

from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from urllib.parse import urlsplit
import ast
import builtins
import collections
import contextlib
import copy
import functools
import hashlib
import importlib
import inspect
import io
import itertools
import json
import subprocess
import textwrap
import unittest
from unittest import mock

from agentos import decision_packet, governance_config, impact_map
from agentos.approval_binding import BINDING_FIELD
from agentos.mission import mission_digest
from tests import factories
from tests.native_case import NativeCase, refuse_sqlite_graph

NOW = datetime(2026, 10, 29, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def card(**overrides):
    row = {"decision_id": "d-1", "kind": "mission_approval", "mission_id": "m-1", "mission_digest": "sha256:m",
           "base_commit": "b" * 40, "options": ["approve"], "consequence_if_ignored": "nothing runs",
           BINDING_FIELD: {"expires_at": (NOW + timedelta(hours=2)).isoformat().replace("+00:00", "Z")}}
    row.update(overrides)
    return row


def mission(**overrides):
    payload = {"repository": {"slug": "acme/widget", "base_commit": "b" * 40},
               "writable_paths": ["src/widget.py"], "network": False, "engine": "codex",
               "limits": {"max_files": 3, "max_diff_lines": 200}}
    payload.update(overrides)
    return payload


class PacketTest(unittest.TestCase):
    def flags(self, **overrides):
        return [row["flag"] for row in decision_packet.packet(card(), mission(**overrides), now=NOW)["risk_flags"]]

    def test_a_plain_change_has_no_flags_and_states_every_section(self):
        value = decision_packet.packet(card(), mission(), now=NOW)
        self.assertEqual(value["risk_flags"], [])
        self.assertEqual(value["action"], {"mission_id": "m-1", "mission_digest": "sha256:m", "base_commit": "b" * 40})
        self.assertEqual(value["affected"]["repository"], "acme/widget")
        self.assertEqual(value["rule"]["lane"], "fast")
        self.assertTrue(value["expiry"]["answerable"])
        self.assertIn("new approval", value["recovery"])
        self.assertEqual(value["code_map"], {"available": False, "reason": "repository checkout not on disk"})

    def test_product_intent_lists_all_proof_types_without_changing_other_sections(self):
        payload = mission(
            success_criteria=["Browser interaction", "Command behavior", "Review behavior"],
            criteria_coverage=[["Command behavior"]],
            criterion_obligations=[{"criterion": "Browser interaction", "proof_type": "browser"}])
        value = decision_packet.packet(card(), payload, now=NOW)
        section = value.pop("product_intent")
        self.assertEqual(section["requirements"], [
            {"criterion": "Browser interaction", "proof_type": "browser",
             "acceptance": "unobserved", "head_commit": None},
            {"criterion": "Command behavior", "proof_type": "command"},
            {"criterion": "Review behavior", "proof_type": "review"}])
        self.assertEqual(section, decision_packet.product_intent(payload))
        baseline = decision_packet.packet(card(), mission(), now=NOW)
        self.assertEqual(baseline.pop("product_intent"), {
            "requirements": [], "omissions": [], "dropped_requirements": [], "reference_images": []})
        self.assertEqual(value, baseline)


    def test_ui_paths_name_missing_behavior_and_error_states(self):
        paths = ["agentos/web/view.py", "apps/ios/Model.txt", "view.html", "theme.css",
                 "client.js", "View.swift"]
        for path in paths:
            with self.subTest(path=path):
                payload = mission(writable_paths=[path], success_criteria=["Looks good"])
                section = decision_packet.packet(card(), payload, now=NOW)["product_intent"]
                self.assertEqual(section["omissions"], ["ui_behavior_unproved", "error_state_unstated"])
        self.assertEqual(decision_packet.product_intent(mission(success_criteria=["Looks good"]))["omissions"], [])


    def test_ui_omissions_use_declared_proof_and_case_insensitive_state_text(self):
        for proof in ("browser", "command", "review"):
            for state in ("ERROR", "Empty", "Failure", "Invalid", "Offline"):
                with self.subTest(proof=proof, state=state):
                    criterion = f"Shows {state} state"
                    payload = mission(writable_paths=["agentos/web/app.js"], success_criteria=[criterion],
                                      criterion_obligations=[{"criterion": criterion, "proof_type": proof}])
                    section = decision_packet.product_intent(payload)
                    self.assertEqual(section["omissions"], ["ui_behavior_unproved"] if proof == "review" else [])
        payload = mission(writable_paths=["view.html"], success_criteria=["Updates on click"],
                          criteria_coverage=[["Updates on click"]])
        self.assertEqual(decision_packet.product_intent(payload)["omissions"], ["error_state_unstated"])


    def test_reference_images_never_supply_browser_acceptance_or_mutate_inputs(self):
        import copy
        paths = [f"prototype.{extension}" for extension in ("png", "jpg", "jpeg", "webp", "gif", "PNG")]
        payload = mission(writable_paths=[*paths, "notes.txt"], success_criteria=["Can click"],
                          criterion_obligations=[{"criterion": "Can click", "proof_type": "browser"}])
        previous = mission(success_criteria=["Can click", "Must keep exact text."])
        observations = [{"passed": True, "checks": [{"criterion": "Can click", "passed": True}]}]
        before = copy.deepcopy((payload, observations, previous))
        section = decision_packet.product_intent(payload, observations, previous)
        self.assertEqual(section["reference_images"], [{"path": path, "counts_as_evidence": False} for path in paths])
        self.assertEqual(section["requirements"][0]["acceptance"], "unobserved")
        self.assertEqual(section["dropped_requirements"], ["Must keep exact text."])
        self.assertEqual((payload, observations, previous), before)


    def test_checkout_carries_the_bound_mission_trace_without_changing_existing_sections(self):
        payload = mission(
            writable_paths=["agentos/decision_packet.py"],
            success_criteria=["Packet carries trace", "Reviewer confirms"],
            verification_commands=[["python3", "-m", "unittest", "tests.test_decision_packet"]],
            criteria_coverage=[["Packet carries trace"]])
        without_checkout = decision_packet.packet(card(), payload, now=NOW)
        payload["repository"]["root"] = str(ROOT)
        value = decision_packet.packet(card(), payload, now=NOW)
        trace = value.pop("code_map")
        without_checkout.pop("code_map")
        self.assertEqual(value, without_checkout)
        self.assertEqual(trace, impact_map.trace(ROOT, payload))
        self.assertEqual([row["criterion"] for row in trace["criteria"]], payload["success_criteria"])
        self.assertEqual(trace["criteria"][0]["tests"], ["test_decision_packet"])
        self.assertEqual(trace["criteria"][1]["commands"], [])

    def test_missing_or_non_checkout_roots_explain_unavailability(self):
        for root in (str(ROOT / "missing-checkout"), str(ROOT / "docs"), str(ROOT / "AGENTS.md")):
            with self.subTest(root=root):
                value = decision_packet.packet(card(), mission(repository={"root": root}), now=NOW)
                self.assertEqual(value["code_map"],
                                 {"available": False, "reason": "repository checkout not on disk"})
        self.assertEqual(decision_packet.packet(card(), None, now=NOW)["code_map"],
                         {"available": False, "reason": "repository checkout not on disk"})

    def test_seeded_unsafe_changes_are_flagged_without_a_transcript(self):
        cases = ((dict(writable_paths=[".claude/settings.json"]), "agent_instructions"),
                 (dict(writable_paths=["agentos/service.py"]), "enforcement_core"),
                 (dict(writable_paths=["deploy/prod.pem"]), "credential_path"),
                 (dict(network=True), "network"),
                 (dict(limits={"max_files": 80, "max_diff_lines": 9000}), "large_change"),
                 (dict(writable_paths=[]), "unbounded_scope"))
        for overrides, flag in cases:
            with self.subTest(flag=flag):
                self.assertIn(flag, self.flags(**overrides))

    def test_guarded_paths_put_the_card_on_the_guarded_lane(self):
        value = decision_packet.packet(card(), mission(writable_paths=["AGENTS.md", "src/x.py"]), now=NOW)
        self.assertEqual((value["rule"]["lane"], value["rule"]["guarded_paths_matched"]), ("guarded", ["AGENTS.md"]))

    def test_a_stale_card_is_not_answerable(self):
        stale = card(**{BINDING_FIELD: {"expires_at": "2026-10-28T00:00:00.000Z"}})
        self.assertFalse(decision_packet.packet(stale, mission(), now=NOW)["expiry"]["answerable"])
        self.assertFalse(decision_packet.packet(card(**{BINDING_FIELD: {}}), mission(), now=NOW)["expiry"]["answerable"])

    def test_governance_shows_current_digests_and_each_binding_status(self):
        current = governance_config.snapshot()
        recorded = {"components": {**current["components"], "mcp_tools": "old-tools",
                                   "removed": "old-component"}, "digest": "sha256:old"}
        recorded["components"].pop("model_adapters")
        bound_card = card()
        bound_card[BINDING_FIELD]["governance"] = recorded
        with mock.patch.object(governance_config, "snapshot", return_value=current):
            section = decision_packet.packet(bound_card, mission(), now=NOW)["governance"]
        self.assertEqual(section["components"], current["components"])
        self.assertEqual(section["digest"], current["digest"])
        expected = {
            name: {"recorded": digest, "current": digest, "status": "unchanged"}
            for name, digest in current["components"].items()}
        expected["mcp_tools"] = {"recorded": "old-tools", "current": current["components"]["mcp_tools"],
                                 "status": "changed"}
        expected["model_adapters"] = {"recorded": None, "current": current["components"]["model_adapters"],
                                      "status": "unbound"}
        expected["removed"] = {"recorded": "old-component", "current": None, "status": "changed"}
        self.assertEqual(section["report"], expected)
        self.assertEqual(list(section["report"]), sorted(expected))

    def test_governance_without_a_recorded_snapshot_is_unbound(self):
        current = governance_config.snapshot()
        for row in (card(), card(**{BINDING_FIELD: {}}), card(**{BINDING_FIELD: {
                "governance": {"components": {}, "digest": "sha256:empty"}}})):
            with self.subTest(binding=row[BINDING_FIELD]):
                section = decision_packet.packet(row, None, now=NOW)["governance"]
                self.assertEqual(section["components"], current["components"])
                self.assertEqual(section["digest"], current["digest"])
                self.assertEqual(section["report"], {
                    name: {"recorded": None, "current": digest, "status": "unbound"}
                    for name, digest in current["components"].items()})


class BuildCase(factories.NativeGraphCase):
    """A MissionService on a disposable PostgreSQL project; Builds through the workflow store."""

    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.addCleanup(self.service.notifier.close)
        self.builds = 0

    def put_build(self, payload):
        """A Build at SPEC_READY whose Mission payload is ``payload``."""
        self.builds += 1
        return NativeCase.mission(self, f"build-{self.builds:03d}", goal=payload.get("goal", "useful work"),
                                  payload=payload)


class NotificationTargetTest(BuildCase):
    """Exercise the real browser identity gate, the Agent API bearer gate
    and HTTP bytes without sockets."""

    # Each test enrolls its own token: a token hash is unique across workspaces.
    OWN_TOKEN = object()
    SWIFT_TESTS = ROOT / "apps" / "ios" / "AgentOSContractTests" / "ContractDecodeTests.swift"

    def setUp(self):
        super().setUp()
        from agentos import server
        from agentos.storage.bearer import CredentialAdmin, PostgresPrincipalStore
        from agentos.storage.replay import RequestReplay
        from agentos.storage.service_jobs import ServiceJobs
        # The agent bearer is an explicitly enrolled owner of this project, and
        # the browser owner the host's configured Tailscale login.
        workspace = self.scope.workspace
        agent = self.identities.principal(workspace, self.identities.person(workspace, "agent"),
                                          provider="legacy-agent-api", subject="notification-agent")
        self.identities.membership(workspace, self.project, agent, "owner")
        issuer = CredentialAdmin(self.admin, workspace)
        self.token = f"notification-target-token-{self.scope.workspace}"
        issuer.enroll("notification-agent", self.token)
        issuer.set_owner("notification-agent", True)
        self.graph.runtime_config = {"browser_login": "owner@example.invalid"}
        replay = RequestReplay(self.database, lambda subject: self.database.resolve_verified_identity(
            workspace, provider="legacy-agent-api", subject=subject))
        jobs = ServiceJobs(self.service)
        self.addCleanup(jobs.close)
        self.handler = server.make_handler(
            self.service, jobs, ts_identity="owner@example.invalid", _build_identity={},
            principal_store=PostgresPrincipalStore(self.database, workspace), request_replay=replay)
        self.addCleanup(self.handler.close_contexts)
        self.build = self.put_build(mission())
        # Payload IDs are deliberately stale: the decides edge is authoritative.
        self.decision = self.graph.put_node("Decision", card(), {"creator": "fixture"})
        self.graph.put_edge(self.decision.id, self.build.id, "decides")

    def get_raw(self, kind, identity, *, login="owner@example.invalid", now=NOW,
                agent=False, token=OWN_TOKEN):
        """GET the browser route, or with ``agent`` its bearer twin; (status, body bytes)."""
        from agentos import server
        request = self.handler.__new__(self.handler)
        prefix = server.AGENT_API_PREFIX if agent else "/api/v1"
        request.path = f"{prefix}/notification-targets/{kind}/{identity}"
        request.command, request.request_version = "GET", "HTTP/1.1"
        request.requestline = f"GET {request.path} HTTP/1.1"
        # The configured browser login arrives through the local Tailscale proxy.
        request.client_address = ("127.0.0.1", 12345)
        request.headers = {} if login is None else {server.TS_LOGIN_HEADER: login}
        if token is self.OWN_TOKEN:
            token = self.token
        if agent and token is not None:
            request.headers["Authorization"] = f"Bearer {token}"
        request.rfile, request.wfile = io.BytesIO(), io.BytesIO()
        request.close_connection = True
        # Each request reads through a graph of its own, so the guard is on the class.
        from agentos.storage.project_graph import ProjectGraph
        with mock.patch.object(ProjectGraph, "put_node", side_effect=AssertionError("GET wrote a node")), \
                mock.patch.object(ProjectGraph, "put_edge", side_effect=AssertionError("GET wrote an edge")), \
                mock.patch.object(decision_packet, "datetime") as clock:
            clock.now.return_value = now
            request.do_GET()
        headers, _, body = request.wfile.getvalue().partition(b"\r\n\r\n")
        return int(headers.split(b"\r\n", 1)[0].split()[1]), body

    def get_target(self, kind, identity, **options):
        status, body = self.get_raw(kind, identity, **options)
        return status, json.loads(body)

    def answer(self, decision, payload, provenance):
        node = self.graph.put_node("Answer", payload, provenance)
        self.graph.put_edge(node.id, decision.id, "answers")
        return node

    def swift_payloads(self):
        """The inline NotificationTarget payloads ContractDecodeTests.swift decodes, by state."""
        source = self.SWIFT_TESTS.read_text(encoding="utf-8")
        payloads = {}
        for state in ("Open", "Answered", "Expired"):
            start = source.index(f"private let notificationTarget{state}JSON = \"\"\"\n")
            start = source.index("\n", start) + 1
            payloads[state.lower()] = json.loads(source[start:source.index('"""', start)])
        return payloads

    def post_answer(self, decision_id, choice):
        """POST the browser answer route through the real CSRF gate and error mapping."""
        from agentos import server
        request = self.handler.__new__(self.handler)
        request.path = f"/api/v1/decisions/{decision_id}/answer"
        request.command, request.request_version = "POST", "HTTP/1.1"
        request.requestline = f"POST {request.path} HTTP/1.1"
        request.client_address = ("127.0.0.1", 12345)
        body = json.dumps({"choice": choice}).encode()
        request.headers = {server.TS_LOGIN_HEADER: "owner@example.invalid",
                           "Cookie": f"{server.CSRF_COOKIE}=token", server.CSRF_HEADER: "token",
                           "Content-Length": str(len(body)), "Content-Type": "application/json"}
        request.rfile, request.wfile = io.BytesIO(body), io.BytesIO()
        request.close_connection = True
        request.do_POST()
        headers, _, raw = request.wfile.getvalue().partition(b"\r\n\r\n")
        return int(headers.split(b"\r\n", 1)[0].split()[1]), json.loads(raw)

    def answers(self, decision):
        return [node for _, node in self.graph.neighbors(decision.id, edge_type="answers", direction="in")]

    def test_current_decision_and_build_routes(self):
        self.assertEqual(self.get_target("decision", self.decision.id), (200, {
            "build_id": self.build.id, "decision_id": self.decision.id, "open": True,
            "route": f"/work#/builds/{self.build.id}/decision/{self.decision.id}",
            "state": "open", "answer": None, "expiry": None}))
        self.assertEqual(self.get_target("build", self.build.id), (200, {
            "build_id": self.build.id, "decision_id": None, "open": False,
            "route": f"/work#/builds/{self.build.id}", "state": None, "answer": None, "expiry": None}))

    def test_answered_target_names_the_first_answer_approver_channel_and_time(self):
        first = self.graph.put_node("Answer", {"choice": "approve", "approver": "Alice"},
                                    {"creator": "fallback", "channel": "ios"})
        later = self.graph.put_node("Answer", {"choice": "discard", "approver": "Bob"},
                                    {"creator": "Bob", "channel": "browser"})
        for answer in (later, first):
            self.graph.put_edge(answer.id, self.decision.id, "answers")
        status, target = self.get_target("decision", self.decision.id)
        self.assertEqual(status, 200)
        self.assertEqual((target["open"], target["state"], target["expiry"]), (False, "answered", None))
        self.assertEqual(target["answer"], {"choice": "approve", "approver": "Alice", "channel": "ios",
                                            "answered_at": first.created_at})
        self.assertEqual(target["route"], f"/work#/builds/{self.build.id}/decision/{self.decision.id}")

    def test_expired_target_names_the_passed_deadline_without_writing(self):
        deadline = self.decision.payload[BINDING_FIELD]["expires_at"]
        expired = {"state": "expired", "answer": None,
                   "expiry": {"expires_at": deadline, "withdrawn_at": None, "reason": "expires_at_passed"}}
        for now in (NOW + timedelta(hours=2, seconds=1), NOW + timedelta(days=30)):
            with self.subTest(now=now):
                status, target = self.get_target("decision", self.decision.id, now=now)
                self.assertEqual(status, 200)
                self.assertEqual({key: target[key] for key in expired}, expired)
                self.assertTrue(target["open"])
        self.assertEqual(self.get_target("decision", self.decision.id,
                                         now=NOW + timedelta(hours=2))[1]["state"], "open")
        self.assertEqual(self.answers(self.decision), [])

    def test_withdrawn_target_is_expired_with_agent_os_time_and_reason(self):
        withdrawal = self.graph.put_node("Answer", {"choice": "withdrawn", "reason": "superseded_by_revision",
                                                    "approver": "agentos"}, {"creator": "agentos"})
        self.graph.put_edge(withdrawal.id, self.decision.id, "answers")
        status, target = self.get_target("decision", self.decision.id)
        self.assertEqual(status, 200)
        self.assertEqual((target["open"], target["state"], target["answer"]), (False, "expired", None))
        self.assertEqual(target["expiry"], {"expires_at": self.decision.payload[BINDING_FIELD]["expires_at"],
                                            "withdrawn_at": withdrawal.created_at,
                                            "reason": "superseded_by_revision"})

    def test_unbound_unanswered_target_stays_open_at_any_time(self):
        unbound = self.graph.put_node("Decision", card(**{BINDING_FIELD: None}), {"creator": "fixture"})
        self.graph.put_edge(unbound.id, self.build.id, "decides")
        status, target = self.get_target("decision", unbound.id, now=NOW + timedelta(days=365))
        self.assertEqual((status, target["state"], target["expiry"]), (200, "open", None))

    def test_replayed_answer_is_refused_and_the_decision_keeps_one_answer(self):
        decision = self.graph.put_node("Decision", {
            "kind": "operator_attention", "question": "Acknowledge?", "options": ["acknowledge"],
            "mission_id": self.build.id}, {"creator": "fixture"})
        self.graph.put_edge(decision.id, self.build.id, "decides")
        status, first = self.post_answer(decision.id, "acknowledge")
        self.assertEqual(status, 200, first)
        recorded = self.answers(decision)
        self.assertEqual(len(recorded), 1)
        status, replay = self.post_answer(decision.id, "acknowledge")
        self.assertEqual((status, replay["error"]), (409, "decision.already_answered"))
        self.assertEqual(self.answers(decision), recorded)
        target = self.get_target("decision", decision.id)[1]
        self.assertEqual((target["state"], target["answer"]["answered_at"]),
                         ("answered", recorded[0].created_at))

    def test_unknown_wrong_type_and_unbound_targets_have_named_refusals(self):
        orphan = self.graph.put_node("Decision", card(mission_id=self.build.id), {"creator": "fixture"})
        for kind, identity, code in (
                ("decision", "missing", "notification_target.unknown"),
                ("build", "missing", "notification_target.unknown"),
                ("decision", self.build.id, "notification_target.unknown"),
                ("build", self.decision.id, "notification_target.unknown"),
                ("decision", orphan.id, "notification_target.unbound")):
            with self.subTest(kind=kind, identity=identity):
                status, refusal = self.get_target(kind, identity)
                self.assertEqual((status, refusal["error"]), (404, code))
                self.assertTrue(refusal["detail"])

    def test_identity_is_required_before_resolving_either_kind(self):
        for kind, identity in (("decision", self.decision.id), ("build", self.build.id)):
            for login in (None, "someone-else@example.invalid"):
                with self.subTest(kind=kind, login=login), mock.patch.object(
                        decision_packet, "notification_target", side_effect=AssertionError("unauthenticated read")):
                    self.assertEqual(self.get_target(kind, identity, login=login),
                                     (403, {"error": "identity_required", "detail": ""}))

    def test_agent_route_returns_the_browser_bytes_for_every_state_and_a_build(self):
        answered = self.graph.put_node("Decision", card(), {"creator": "fixture"})
        self.graph.put_edge(answered.id, self.build.id, "decides")
        self.answer(answered, {"choice": "approve", "approver": "Alice"},
                    {"creator": "fallback", "channel": "ios"})
        withdrawn = self.graph.put_node("Decision", card(), {"creator": "fixture"})
        self.graph.put_edge(withdrawn.id, self.build.id, "decides")
        self.answer(withdrawn, {"choice": "withdrawn", "reason": "superseded_by_revision",
                                "approver": "agentos"}, {"creator": "agentos"})
        for name, kind, identity, now, state in (
                ("open", "decision", self.decision.id, NOW, "open"),
                ("answered", "decision", answered.id, NOW, "answered"),
                ("expired", "decision", self.decision.id, NOW + timedelta(hours=3), "expired"),
                ("withdrawn", "decision", withdrawn.id, NOW, "expired"),
                ("build", "build", self.build.id, NOW, None)):
            with self.subTest(name=name):
                browser = self.get_raw(kind, identity, now=now)
                agent = self.get_raw(kind, identity, now=now, agent=True)
                self.assertEqual(agent, browser)
                status, target = agent[0], json.loads(agent[1])
                self.assertEqual((status, target["state"]), (200, state))
        answer = json.loads(self.get_raw("decision", answered.id, agent=True)[1])["answer"]
        self.assertEqual((answer["approver"], answer["channel"]), ("Alice", "ios"))
        self.assertTrue(answer["answered_at"])

    def test_agent_route_refuses_a_missing_or_wrong_token_before_resolving(self):
        for kind, identity in (("decision", self.decision.id), ("build", self.build.id)):
            for token in (None, "", "wrong-token"):
                with self.subTest(kind=kind, token=token), mock.patch.object(
                        decision_packet, "notification_target", side_effect=AssertionError("unauthenticated read")):
                    status, refusal = self.get_target(kind, identity, agent=True, token=token)
                    self.assertEqual((status, refusal["error"]), (401, "unauthorized"))
        # On the native store the enrolled bearer is the identity: no browser
        # login is needed beside it, and the browser route still refuses one.
        status, target = self.get_target("decision", self.decision.id, agent=True, login=None)
        self.assertEqual((status, target["state"]), (200, "open"))
        self.assertEqual(self.get_target("decision", self.decision.id, login=None),
                         (403, {"error": "identity_required", "detail": ""}))

    def test_agent_route_names_the_same_refusals_as_the_browser(self):
        orphan = self.graph.put_node("Decision", card(mission_id=self.build.id), {"creator": "fixture"})
        for kind, identity, code in (
                ("decision", "missing", "notification_target.unknown"),
                ("build", "missing", "notification_target.unknown"),
                ("decision", self.build.id, "notification_target.unknown"),
                ("build", self.decision.id, "notification_target.unknown"),
                ("decision", orphan.id, "notification_target.unbound")):
            with self.subTest(kind=kind, identity=identity):
                agent = self.get_raw(kind, identity, agent=True)
                self.assertEqual(agent, self.get_raw(kind, identity))
                self.assertEqual((agent[0], json.loads(agent[1])["error"]), (404, code))

    def test_swift_inline_payloads_have_the_keys_of_a_live_response_per_state(self):
        def shape(value):
            # Keys, recursively into nested objects such as answer and expiry.
            return {key: shape(item) for key, item in value.items()} if isinstance(value, dict) else None

        live = {"open": self.get_target("decision", self.decision.id, agent=True),
                "expired": self.get_target("decision", self.decision.id, agent=True,
                                           now=NOW + timedelta(hours=3))}
        self.answer(self.decision, {"choice": "approve", "approver": "Alice"},
                    {"creator": "fallback", "channel": "ios"})
        live["answered"] = self.get_target("decision", self.decision.id, agent=True)
        payloads = self.swift_payloads()
        self.assertEqual(set(payloads), set(live))
        for state, (status, target) in live.items():
            with self.subTest(state=state):
                self.assertEqual((status, target["state"]), (200, state))
                self.assertEqual(payloads[state]["state"], state)
                self.assertEqual(shape(payloads[state]), shape(target))

    def test_answer_after_notification_changes_only_its_state_on_a_fresh_check(self):
        status, before = self.get_target("decision", self.decision.id)
        self.assertEqual(status, 200)
        self.assertTrue(before["open"])
        answer = self.graph.put_node("Answer", {"choice": "approve"}, {"creator": "owner"})
        self.graph.put_edge(answer.id, self.decision.id, "answers")
        self.assertEqual(self.get_target("decision", self.decision.id), (200, {
            **before, "open": False, "state": "answered", "answer": {
                "choice": "approve", "approver": "owner", "channel": None, "answered_at": answer.created_at}}))


def closed_decision_source(controller):
    """The shipped closed-state helpers and answer handler, read from work.js."""
    return controller[controller.index("const CLOSED_DECISION_STATES = {"):
                      controller.index("async function loadBuildDetail(")]


CLOSED_DOUBLE = r'''
const assert = require('node:assert/strict');
const escapeHTML = value => String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
Object.defineProperty(globalThis, 'navigator', {value: {onLine: true}, configurable: true, writable: true});
const location = {hash: ''}, document = {title: '', createTextNode: text => text};
const announcement = {textContent: ''};
let routeVersion = 0, restoreExpandedHome = true, restoreExpandedBuilds = true;
let olderBuildsState = 'ready', calls = [], replacements = [], loads = [];
const history = {replaceState(_state, _title, url) {
  replacements.push(url); location.hash = url.slice(url.indexOf('#'));
}};
const loadBuildDetail = async (...args) => {loads.push(args);};
const announceStartResult = () => {}, csrfToken = () => 'csrf';
let response = {status: 200, payload: {}};
const fetch = async (path, options = {}) => {
  calls.push([options.method || 'GET', path]);
  if (response === 'network') throw new TypeError('Failed to fetch');
  return {ok: response.status === 200, status: response.status, json: async () => response.payload};
};
class Button {
  constructor(choice) { this.dataset = {decisionChoice: choice}; this.disabled = false; this.attrs = {}; }
  setAttribute(key, value) { this.attrs[key] = value; }
}
const section = {html: '', insertAdjacentHTML(_where, html) { this.html = html + this.html; }};
let buttons = [];
const main = {innerHTML: '',
  querySelectorAll: selector => selector === '[data-decision-choice]' ? buttons : [],
  querySelector: selector => selector === '.build-action' ? section : null};
const build = {current_action: {decision_id: 'd/1', options: ['approve', 'discard']}};
const posts = () => calls.filter(([method]) => method === 'POST');
const noEnabledAnswer = html => !/<button|data-decision-choice/.test(html);
async function openTarget(payload, status = 200) {
  response = payload === 'network' ? payload : {status, payload};
  calls = []; replacements = []; loads = [];
  location.hash = '#/open/decision/d';
  await route();
  assert.deepEqual(replacements, []);
  assert.deepEqual(loads, []);
  assert.ok(noEnabledAnswer(main.innerHTML), main.innerHTML);
  return main.innerHTML;
}
async function clickRefused(reply) {
  response = reply; calls = []; loads = []; section.html = ''; announcement.textContent = '';
  buttons = [new Button('approve'), new Button('discard')];
  await answerBuildDecision(buttons[0], build, 'build', routeVersion);
  // A browser never fires click on a disabled control; the handler refuses it too.
  for (const button of buttons) await answerBuildDecision(button, build, 'build', routeVersion);
  assert.ok(buttons.every(button => button.disabled && button.attrs['aria-disabled'] === 'true'));
  assert.deepEqual(loads, [], 'a closed decision is not reloaded');
  assert.equal(calls.length, posts().length, 'nothing but the one answer is sent');
  return {html: section.html, said: announcement.textContent, posts: posts().length};
}
'''


class ClosedDecisionWebTest(unittest.TestCase):
    """Run the shipped /work closed-state code in node with socket-free doubles."""

    def run_node(self, scenario):
        api = (ROOT / "agentos/web/work-api.js").read_text().replace("export ", "")
        controller = (ROOT / "agentos/web/work.js").read_text()
        source = api + "\n" + closed_decision_source(controller) + "\n" + controller[
            controller.index("async function openNotificationTarget("):
            controller.index('dialog?.addEventListener("cancel"')]
        result = subprocess.run(
            ["node", "-e", source + CLOSED_DOUBLE + "(async () => {\n" + scenario
             + "\nconsole.log('closed decision assertions passed');\n})()"
               ".catch(error => {console.error(error); process.exitCode = 1;});"],
            capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("assertions passed", result.stdout)

    def test_opening_an_answered_target_names_who_and_when(self):
        self.run_node(r'''
const html = await openTarget({route: '/work#/builds/b/decision/d', build_id: 'b/1', open: false,
  state: 'answered', answer: {choice: 'approve', approver: 'Alice', channel: 'ios',
  answered_at: '2026-10-31T12:00:00Z'}, expiry: null});
assert.ok(html.includes('data-closed-state="answered"'));
for (const fact of ['This decision was already answered', 'Alice', 'ios', '2026-10-31T12:00:00Z',
                    'cannot be answered here', 'href="/work#/builds/b%2F1"', 'href="/work"'])
  assert.ok(html.includes(fact), fact);
assert.deepEqual(calls, [['GET', '/api/v1/notification-targets/decision/d']]);
''')

    def test_opening_an_expired_target_names_its_deadline_or_withdrawal(self):
        self.run_node(r'''
let html = await openTarget({route: '/work#/builds/b/decision/d', build_id: 'b', open: true,
  state: 'expired', answer: null, expiry: {expires_at: '2026-10-29T02:00:00Z', withdrawn_at: null,
  reason: 'expires_at_passed'}});
assert.ok(html.includes('data-closed-state="expired"'));
assert.ok(html.includes('This decision expired'));
assert.ok(html.includes('Its answer window closed at 2026-10-29T02:00:00Z.'));
html = await openTarget({route: '/work#/builds/b/decision/d', build_id: 'b', open: false,
  state: 'expired', answer: null, expiry: {expires_at: null, withdrawn_at: '2026-10-30T08:00:00Z',
  reason: 'superseded_by_revision'}});
assert.ok(html.includes('Agent OS withdrew it at 2026-10-30T08:00:00Z: superseded by revision.'));
''')

    def test_opening_an_access_revoked_target_names_the_revocation(self):
        self.run_node(r'''
for (const [status, code] of [[403, 'project_forbidden'], [401, 'unauthorized']]) {
  const html = await openTarget({error: code, detail: 'revoked'}, status);
  assert.ok(html.includes('data-closed-state="revoked"'), code);
  assert.ok(html.includes('Your access to this decision was revoked'), code);
  assert.ok(html.includes('can no longer answer for this project'), code);
  assert.equal(calls.length, 1);
}
// Sign-in is still asked for by name, not shown as a revocation.
const signIn = await openTarget({error: 'identity_required'}, 403);
assert.ok(signIn.includes('Sign-in required') && !signIn.includes('data-closed-state'));
''')

    def test_opening_a_target_offline_names_the_offline_state(self):
        self.run_node(r'''
navigator.onLine = false;
let html = await openTarget({route: '/work#/builds/b/decision/d', state: 'open'});
assert.ok(html.includes('data-closed-state="offline"') && html.includes('This browser is offline'));
assert.deepEqual(calls, [], 'an offline browser sends no request');
navigator.onLine = true;
html = await openTarget('network');
assert.ok(html.includes('data-closed-state="offline"') && html.includes('Nothing was sent'));
assert.equal(calls.length, 1);
''')

    def test_an_open_target_still_routes_to_its_build_decision(self):
        self.run_node(r'''
response = {status: 200, payload: {route: '/work#/builds/b/decision/d', build_id: 'b', open: true,
  state: 'open', answer: null, expiry: null}};
location.hash = '#/open/decision/d';
await route();
assert.deepEqual(replacements, ['/work#/builds/b/decision/d']);
assert.deepEqual(loads.map(args => [args[0], args[2]]), [['b', 'd']]);
''')

    def test_an_already_answered_click_closes_every_answer_without_resending(self):
        self.run_node(r'''
const result = await clickRefused({status: 409, payload: {error: 'decision.already_answered', detail: 'd/1'}});
assert.equal(result.posts, 1);
assert.deepEqual(posts()[0], ['POST', '/api/v1/decisions/d%2F1/answer']);
assert.ok(result.html.includes('data-closed-state="answered"'));
assert.ok(result.said.includes('This decision was already answered'));
assert.ok(noEnabledAnswer(result.html));
''')

    def test_an_expired_click_closes_every_answer_without_resending(self):
        self.run_node(r'''
const result = await clickRefused({status: 409, payload: {error: 'approval.expired', detail: '{}'}});
assert.equal(result.posts, 1);
assert.ok(result.html.includes('data-closed-state="expired"') && result.said.includes('This decision expired'));
''')

    def test_an_access_revoked_click_closes_every_answer_without_resending(self):
        self.run_node(r'''
for (const [status, code] of [[403, 'project_forbidden'], [401, 'unauthorized']]) {
  const result = await clickRefused({status, payload: {error: code, detail: 'revoked'}});
  assert.equal(result.posts, 1, code);
  assert.ok(result.html.includes('data-closed-state="revoked"'), code);
  assert.ok(result.said.includes('Your access to this decision was revoked'), code);
}
''')

    def test_an_offline_click_closes_every_answer_and_sends_nothing_more(self):
        self.run_node(r'''
navigator.onLine = false;
let result = await clickRefused({status: 200, payload: {}});
assert.equal(result.posts, 0, 'an offline click sends nothing');
assert.ok(result.html.includes('data-closed-state="offline"') && result.said.includes('Nothing was sent'));
navigator.onLine = true;
result = await clickRefused('network');
assert.equal(result.posts, 1, 'a failed send is never resent');
assert.ok(result.html.includes('data-closed-state="offline"'));
''')

    def test_other_answer_failures_keep_the_existing_reload(self):
        self.run_node(r'''
response = {status: 409, payload: {error: 'decision.invalid_choice', detail: 'nope'}};
buttons = [new Button('approve'), new Button('discard')];
await answerBuildDecision(buttons[1], build, 'build', routeVersion);
assert.equal(loads.length, 1);
assert.equal(section.html, '');
assert.ok(announcement.textContent.includes('may already be recorded'));
''')


class NotificationTargetWebTest(unittest.TestCase):
    def test_open_routes_recheck_replace_and_render_named_refusals(self):
        api = (ROOT / "agentos/web/work-api.js").read_text().replace("export ", "")
        controller = (ROOT / "agentos/web/work.js").read_text()
        # Execute the shipped API and routing functions with a socket-free DOM
        # and transport. Build loading is a boundary double after resolution.
        source = api + "\n" + controller[
            controller.index("async function openNotificationTarget("):
            controller.index('dialog?.addEventListener("cancel"')]
        source += "\n" + controller[controller.index("function attentionMarkup("):
                                      controller.index("function autopilotFor(")]
        source += "\n" + closed_decision_source(controller)
        driver = r'''
const assert = require('node:assert/strict');
const main = {innerHTML: ''}, document = {}, location = {hash: ''};
const escapeHTML = value => String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
let routeVersion = 0, restoreExpandedHome = true, restoreExpandedBuilds = true;
let olderBuildsState = 'ready', calls = [], replacements = [], loads = [];
const history = {replaceState(_state, _title, url) {
  replacements.push(url); location.hash = url.slice(url.indexOf('#'));
}};
const loadBuildDetail = async (...args) => {loads.push(args);};
let response = {status: 200, payload: {route: '/work#/builds/current/decision/d', open: true}};
const fetch = async (path, options) => {
  assert.equal(options.cache, 'no-store');
  calls.push(path);
  return {ok: response.status === 200, status: response.status, json: async () => response.payload};
};
const LEGAL_ATTENTION_VERBS = ['Review', 'Revise', 'Defer', 'Resume', 'View result'];
(async () => {
  for (let i = 0; i < 2; i++) {
    location.hash = '#/open/decision/d';
    await route();
    response.payload.open = false;
  }
  assert.deepEqual(calls, Array(2).fill('/api/v1/notification-targets/decision/d'));
  assert.deepEqual(replacements, Array(2).fill('/work#/builds/current/decision/d'));
  assert.deepEqual(loads.map(args => [args[0], args[2]]), [['current', 'd'], ['current', 'd']]);
  response.payload = {route: '/work#/builds/current'};
  location.hash = '#/open/build/old%2Fid';
  await route();
  assert.equal(calls.at(-1), '/api/v1/notification-targets/build/old%2Fid');
  assert.equal(location.hash, '#/builds/current');
  for (const [status, code, message] of [
    [404, 'notification_target.unknown', 'Unknown notification target'],
    [404, 'notification_target.unbound', 'no Build'],
    [403, 'identity_required', 'Sign-in required'],
  ]) {
    response = {status, payload: {error: code, detail: 'refused'}};
    await assert.rejects(getNotificationTarget('decision', 'd'), error => (
      error instanceof WorkAPIError && error.status === status && error.code === code));
    location.hash = '#/open/decision/d';
    const priorReplacements = replacements.length;
    await route();
    assert.equal(replacements.length, priorReplacements);
    assert.ok(main.innerHTML.includes('class="work-state"'));
    assert.ok(main.innerHTML.includes(message));
    assert.ok(main.innerHTML.includes(code));
    assert.ok(main.innerHTML.includes('href="/work"'));
  }
  // A late resolution must never navigate away from a newer user route.
  let release;
  response = {status: 200, payload: new Promise(resolve => {release = resolve;})};
  location.hash = '#/open/build/slow';
  const pending = route();
  location.hash = '#/work/elsewhere'; routeVersion++;
  release({route: '/work#/builds/slow'});
  await pending;
  assert.equal(location.hash, '#/work/elsewhere');
  const html = attentionMarkup({attention: {contract_version: 2, build_id: 'build-current/id',
    episode_id: 'episode', action: 'Review', controls: ['Review']}});
  assert.ok(html.includes('href="#/open/build/current%2Fid"'));
  console.log('notification routing and refusal assertions passed');
})().catch(error => {console.error(error); process.exitCode = 1;});
'''
        result = subprocess.run(["node", "-e", source + driver], capture_output=True,
                                text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("assertions passed", result.stdout)


class DecisionNodePacketTest(BuildCase):
    def open_card(self, *, mission_payload=None, **overrides):
        bound = self.put_build(mission_payload or mission())
        decision = self.graph.put_node("Decision", card(**overrides), {"creator": "fixture"})
        self.graph.put_edge(decision.id, bound.id, "decides")
        row = next(row for row in self.service.open_decisions() if row["decision_id"] == decision.id)
        return decision, row

    def browser_detail(self, decision_id):
        from agentos import server
        request = SimpleNamespace(command="GET", _send_json=mock.Mock())
        self.assertTrue(server._dispatch_get_route(
            request, self.service, urlsplit(f"/api/v1/decisions/{decision_id}"), server._AUTH_BROWSER))
        call = request._send_json.call_args
        return call.kwargs.get("status", 200), call.args[0]

    def test_browser_open_card_adds_authoritative_packet_and_unknown_stays_404(self):
        node, row = self.open_card(mission_payload=mission(writable_paths=["AGENTS.md", ".env"]))
        with mock.patch.object(decision_packet, "datetime") as clock:
            clock.now.return_value = NOW
            status, detail = self.browser_detail(node.id)
        self.assertEqual(status, 200)
        self.assertTrue(detail.pop("open"))
        value = detail.pop("packet")
        self.assertEqual(detail, row)
        self.assertEqual(value, decision_packet.build_packet(self.graph, row, now=NOW))
        self.assertTrue(value["expiry"]["answerable"])
        self.assertEqual(value["rule"]["lane"], "guarded")
        self.assertIn("credential_path", [flag["flag"] for flag in value["risk_flags"]])
        status, missing = self.browser_detail("unknown")
        self.assertEqual((status, missing["error"]), (404, "decision_detail_unavailable"))
        self.assertIsNone(decision_packet.settlement(self.graph, node.id))

    def test_browser_answered_card_reads_winner_and_canonical_build_delivery(self):
        running = [("APPROVED", "approve"), ("RUNNING", "launch")]
        delivered = running + [("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"),
                               ("DRAFT_READY", "delivered")]
        walks = {"MERGED": delivered + [("MERGED", "merge_finalized")], "DRAFT_READY": delivered,
                 "FAILED": running + [("FAILED", "provider_failed")], "CANCELLED": [("CANCELLED", "cancel")],
                 "RUNNING": running}
        cases = {"MERGED": "merged", "DRAFT_READY": "delivered not merged",
                 "FAILED": "not delivered", "CANCELLED": "not delivered", "RUNNING": "in progress"}
        for state, label in cases.items():
            with self.subTest(state=state):
                node, row = self.open_card()
                self.advance(row["mission_id"], *walks[state])
                answer = self.graph.put_node("Answer", {"choice": "approve", "approver": "Alice"},
                                             {"creator": "fallback", "channel": "ios"})
                self.graph.put_edge(answer.id, node.id, "answers")
                status, detail = self.browser_detail(node.id)
                self.assertEqual(status, 200)
                self.assertFalse(detail["open"])
                self.assertEqual(detail["settlement"], {
                    "choice": "approve", "approver": "Alice", "channel": "ios",
                    "created_at": answer.created_at, "note": None, "mission_id": row["mission_id"],
                    "mission_state": state, "delivery_label": label})

    def test_settlement_uses_earliest_answer_and_creator_fallback_without_a_build(self):
        node = self.graph.put_node("Decision", {"options": ["approve", "discard"]}, {"creator": "fixture"})
        first = self.graph.put_node("Answer", {"choice": "discard"}, {"creator": "Bob", "channel": "browser"})
        later = self.graph.put_node("Answer", {"choice": "approve", "approver": "Alice"},
                                    {"creator": "Alice", "channel": "ios"})
        for answer in (later, first):
            self.graph.put_edge(answer.id, node.id, "answers")
        status, detail = self.browser_detail(node.id)
        self.assertEqual(status, 200)
        self.assertEqual(detail["settlement"], {
            "choice": "discard", "approver": "Bob", "channel": "browser",
            "created_at": first.created_at, "note": None, "mission_id": None,
            "mission_state": None, "delivery_label": "in progress"})

    def test_two_racing_answers_record_one_winner_and_settle_that_answer(self):
        from agentos import approval_binding, brain_trust
        from agentos.brain_trust import MissionGradeError
        node, _ = self.open_card(**{BINDING_FIELD: approval_binding.issue("sha256:m")})
        barrier = Barrier(2)

        def answer(choice, approver, channel):
            barrier.wait(timeout=5)
            try:
                return brain_trust.record_decision_answer(self.graph, node, choice, approver, channel)
            except MissionGradeError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(answer, "approve", "Alice", "ios"),
                       executor.submit(answer, "discard", "Bob", "browser")]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual(results.count("decision.already_answered"), 1)
        answers = [value for _, value in self.graph.neighbors(node.id, edge_type="answers", direction="in")]
        self.assertEqual(len(answers), 1)
        winner = answers[0]
        self.assertIn(winner, results)
        settled = self.browser_detail(node.id)[1]["settlement"]
        self.assertEqual(settled["choice"], winner.payload["choice"])
        self.assertEqual(settled["approver"], winner.payload["approver"])
        self.assertEqual(settled["channel"], winner.provenance["channel"])
        self.assertEqual(settled["created_at"], winner.created_at)

    def browser_event(self, bound, *, node_type="Event", edge_type="produced", **overrides):
        from agentos.criterion_browser import KIND
        payload = {"kind": KIND, "mission_digest": mission_digest(dict(bound.payload)),
                   "head_commit": "c" * 40, "checks": [{"criterion": "Can click", "passed": True}]}
        payload.update(overrides)
        event = self.graph.put_node(node_type, payload, {"creator": "agentos"})
        self.graph.put_edge(bound.id, event.id, edge_type)
        return event


    def test_only_bound_produced_browser_events_set_acceptance(self):
        payload = mission(writable_paths=["prototype.png"], success_criteria=["Can click", "Other behavior"],
                          criterion_obligations=[{"criterion": text, "proof_type": "browser"}
                                                 for text in ("Can click", "Other behavior")])
        _decision, row = self.open_card(mission_payload=payload)
        bound = self.graph.require(row["mission_id"])
        def requirements():
            return decision_packet.build_packet(self.graph, row, now=NOW)["product_intent"]["requirements"]
        self.assertEqual([r["acceptance"] for r in requirements()], ["unobserved", "unobserved"])
        for changes in ({"mission_digest": "wrong"}, {"kind": "review.passed"},
                        {"node_type": "Evidence"}, {"edge_type": "reviewed_by"},
                        {"checks": [{"criterion": "Can click", "passed": "true"}]}):
            with self.subTest(changes=changes):
                self.browser_event(bound, **changes)
                self.assertEqual(requirements()[0]["acceptance"], "unobserved")
        foreign = self.put_build(mission(goal="Another mission"))
        self.browser_event(foreign, mission_digest=mission_digest(payload))
        self.assertEqual(requirements()[0]["acceptance"], "unobserved")
        self.browser_event(bound, checks=[{"criterion": "Can click", "passed": False}])
        self.assertEqual(requirements()[0], {"criterion": "Can click", "proof_type": "browser",
                                             "acceptance": "failed", "head_commit": "c" * 40})
        self.browser_event(bound, head_commit="d" * 40)
        self.assertEqual(requirements()[0], {"criterion": "Can click", "proof_type": "browser",
                                             "acceptance": "passed", "head_commit": "d" * 40})
        self.browser_event(bound, head_commit="e" * 40, checks=[{"criterion": "Can click", "passed": False}])
        self.assertEqual(requirements()[0]["acceptance"], "failed")
        self.assertEqual(requirements()[0]["head_commit"], "e" * 40)
        self.assertEqual(requirements()[1]["acceptance"], "unobserved")


    def conversation(self, parent=None, proposed=None):
        node = self.graph.put_node("Conversation", {"text": "Planning revision"}, {"creator": "fixture"})
        if parent is not None:
            self.graph.put_edge(node.id, parent.id, "supersedes")
        if proposed is not None:
            self.graph.put_edge(node.id, proposed.id, "proposes")
        return node


    def test_dropped_requirements_come_from_nearest_earlier_conversation_proposal(self):
        _decision, row = self.open_card(mission_payload=mission(success_criteria=["Kept", "Added"]))
        current = self.graph.require(row["mission_id"])
        oldest = self.put_build(mission(success_criteria=["Older only"]))
        prior = self.put_build(mission(success_criteria=["Kept", "Dropped exactly."]))
        first = self.conversation(proposed=oldest)
        second = self.conversation(first, prior)
        intermediate = self.conversation(second)
        latest = self.conversation(intermediate, current)
        # A Mission supersedes edge and an unrelated conversation cannot supply the prior proposal.
        self.graph.put_edge(current.id, oldest.id, "supersedes")
        self.conversation(proposed=oldest)
        value = decision_packet.build_packet(self.graph, row, now=NOW)
        self.assertEqual(value["product_intent"]["dropped_requirements"], ["Dropped exactly."])
        baseline = decision_packet.packet(card(), dict(current.payload), now=NOW)
        self.assertEqual(value["product_intent"]["requirements"], baseline["product_intent"]["requirements"])
        self.graph.put_edge(first.id, latest.id, "supersedes")
        self.assertEqual(decision_packet.build_packet(self.graph, row, now=NOW)["product_intent"], value["product_intent"])


    def test_previous_proposal_walk_is_bounded_and_handles_absence_or_cycles(self):
        _decision, row = self.open_card()
        current = self.graph.require(row["mission_id"])
        self.assertEqual(decision_packet.build_packet(self.graph, row)["product_intent"]["dropped_requirements"], [])
        prior = self.put_build(mission(success_criteria=["At the boundary"]))
        first = self.conversation(proposed=prior)
        head = first
        for _ in range(49):
            head = self.conversation(head)
        self.conversation(head, current)
        self.assertEqual(decision_packet.build_packet(self.graph, row)["product_intent"]["dropped_requirements"], ["At the boundary"])
        # A different bound mission is 51 parents away from this proposal.
        other = self.put_build(mission(goal="Beyond boundary"))
        extra = self.conversation(head)
        self.conversation(extra, other)
        self.assertIsNone(decision_packet._previous_proposal(self.graph, other.id))
        cycle = self.conversation(proposed=other)
        self.graph.put_edge(cycle.id, cycle.id, "supersedes")
        self.assertIsNone(decision_packet._previous_proposal(self.graph, other.id))


    def test_open_projection_reads_binding_digest_base_and_evidence_from_node(self):
        readiness = {"ready": True, "evidence": ["spec checked"]}
        for deadline, answerable in ((NOW + timedelta(hours=1), True), (NOW, False),
                                     (NOW - timedelta(seconds=1), False)):
            with self.subTest(deadline=deadline):
                node, row = self.open_card(
                    mission_digest="sha256:node", base_commit="c" * 40, spec_readiness=readiness,
                    **{BINDING_FIELD: {"expires_at": deadline.isoformat()}})
                self.assertNotIn(BINDING_FIELD, row)
                row.update(mission_digest="sha256:stale-row", base_commit="wrong", spec_readiness={})
                value = decision_packet.build_packet(self.graph, row, now=NOW)
                self.assertEqual(value["expiry"], {"expires_at": node.payload[BINDING_FIELD]["expires_at"],
                                                   "answerable": answerable})
                self.assertEqual(value["action"]["mission_digest"], "sha256:node")
                self.assertEqual(value["action"]["base_commit"], "c" * 40)
                self.assertEqual(value["evidence"]["spec_readiness"], readiness)
                self.assertEqual(value["remember"]["active_grants"], [])
                self.assertIsNone(value["remember"]["offered_rule"])

    def test_packet_route_uses_node_builder_and_refuses_closed_cards(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from urllib.parse import urlsplit
        from agentos import server
        deadline = datetime.now(timezone.utc) + timedelta(hours=1)
        node, _row = self.open_card(**{BINDING_FIELD: {"expires_at": deadline.isoformat()}})
        path = f"/api/agent/v1/decisions/{node.id}/packet"
        request = SimpleNamespace(command="GET", _send_json=Mock())
        self.assertTrue(server._dispatch_get_route(request, self.service, urlsplit(path), server._AUTH_AGENT))
        self.assertTrue(request._send_json.call_args.args[0]["expiry"]["answerable"])
        answer = self.graph.put_node("Answer", {"choice": "approve"}, {"creator": "fixture"})
        self.graph.put_edge(answer.id, node.id, "answers")
        server._dispatch_get_route(request, self.service, urlsplit(path), server._AUTH_AGENT)
        self.assertEqual(request._send_json.call_args.kwargs["status"], 404)

    def test_remember_shows_node_offer_and_only_active_rules_for_the_repository(self):
        from agentos import brain_trust
        from tests.test_brain_trust import RatificationGrantTest
        from unittest.mock import patch
        fixture = RatificationGrantTest()
        # A native test case needs its class-level cluster before setUp.
        RatificationGrantTest.setUpClass()
        self.addCleanup(RatificationGrantTest.tearDownClass)
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        goal, _origin, grant = fixture.make_grant()
        foreign_root = fixture.root / "other"
        foreign_root.mkdir()
        with patch.object(fixture, "identity", str(foreign_root)):
            fixture.make_grant()
        offered = fixture.card(fixture.action(goal=goal))
        row = {"decision_id": offered.id, "grant_offer": {"use_limit": 999}}
        value = decision_packet.build_packet(fixture.graph, row)["remember"]
        self.assertEqual(value["offered_rule"], {
            "action_class": "retry", "repository": fixture.identity,
            "scope": offered.payload["grant_offer"]["scope"],
            "use_limit": 10, "expiry_seconds": 3600})
        self.assertEqual([entry["grant_id"] for entry in value["active_grants"]], [grant.id])
        self.assertEqual(value["active_grants"][0]["revoke_route"],
                         f"/api/v1/brain/ratification-grants/{grant.id}/revoke")
        brain_trust.revoke_ratification_grant(fixture.graph, grant.id, "brian")
        self.assertEqual(decision_packet.build_packet(fixture.graph, row)["remember"]["active_grants"], [])


# -- Decision kind inventory --------------------------------------------------
# Every production put_node that may write a Decision is a creation site. A
# site's (kind, options) variants are read statically from its source by
# ProducerSource, through wrappers and payload builders, and must equal the
# variants its producer-faithful fixtures cover. A site whose kind cannot be
# read (it forwards or inherits a payload) is a DYNAMIC_WRITERS entry with a
# reason and a digest pin; anything else unresolved fails coverage.


class Unresolved(AssertionError):
    """A Decision field the inventory cannot read from production source."""


Static = collections.namedtuple("Static", "value")  # a module-level object a name denotes
MISSING = None  # an absent payload key; a present one is a (frame, expression) pair
FIELDS = ("kind", "options")
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_LIST_MUTATORS = {"append", "extend", "insert", "remove", "pop", "sort", "reverse", "clear"}
_DICT_MUTATORS = {"pop", "popitem", "setdefault", "clear"}


@functools.lru_cache(maxsize=None)
def source_functions(path):
    """Every function in one source file by dotted qualified name."""
    functions = {}

    def visit(node, prefix=""):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if not isinstance(child, ast.ClassDef):
                    functions[prefix + child.name] = child
                visit(child, prefix + child.name + ".")
            else:
                visit(child, prefix)
    visit(ast.parse((ROOT / path).read_text()))
    return functions


def source_digest(node):
    return hashlib.sha256(ast.dump(node, include_attributes=False).encode()).hexdigest()[:20]


def own_nodes(node):
    """The nodes of one function's own scope, without nested scopes."""
    stack = list(ast.iter_child_nodes(node))
    while stack:
        child = stack.pop()
        yield child
        if not isinstance(child, _SCOPES):
            stack.extend(ast.iter_child_nodes(child))


def _short(func):
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None


def _decision_call(node):
    if not (isinstance(node, ast.Call) and _short(node.func) == "put_node"):
        return False
    value = node.args[0] if node.args else next(
        (item.value for item in node.keywords if item.arg in {"type", "node_type"}), None)
    return not (isinstance(value, ast.Constant) and value.value != "Decision")


def _unique(values):
    seen = []
    for value in values:
        if value not in seen:
            seen.append(value)
    return seen


def _strings_of(value, where):
    if value is None or isinstance(value, str):
        return [value]
    if isinstance(value, (tuple, list)) and all(isinstance(item, str) for item in value):
        return [tuple(value)]
    raise Unresolved(f"{where}: {type(value).__name__} is not a string or an ordered string sequence")


def _site_of(function):
    function = inspect.unwrap(function)
    if not inspect.isfunction(function) or "<locals>" in function.__qualname__:
        raise Unresolved(f"{function!r} is not a module or class function")
    try:
        path = Path(inspect.getsourcefile(function)).resolve().relative_to(ROOT)
    except (TypeError, ValueError):
        raise Unresolved(f"{function!r} is not production source") from None
    return f"{path}:{function.__qualname__}"


class ProducerSource:
    """One production function read statically, failing closed.

    ``variants`` follows a Decision payload through local names, tuple items,
    conditionals, dict spreads and calls into other production functions,
    binding their arguments. ``strings`` reads a kind or an option list from
    literals and module constants; every alternative of every item must
    resolve. A forwarded parameter resolves only through CALLERS. Anything
    else raises Unresolved instead of being skipped.
    """

    def __init__(self, site, bindings=None):
        self.site = site
        self.path, self.name = site.split(":")
        self.node = source_functions(self.path).get(self.name)
        if self.node is None:
            raise Unresolved(f"{site}: function missing")
        self.module = importlib.import_module(self.path[:-3].replace("/", "."))
        self.bindings = bindings or {}
        self.entry = bindings is None  # an entry frame's parameters come from CALLERS
        self.shadow = frozenset()  # lambda parameters, which shadow the enclosing function's names

    @property
    def digest(self):
        return source_digest(self.node)

    def child(self, bindings, shadow=()):
        """This function with arguments bound: a callee's call, or a lambda inside it (``shadow``)."""
        frame = ProducerSource.__new__(ProducerSource)
        frame.__dict__.update(self.__dict__, bindings={**self.bindings, **bindings},
                              shadow=self.shadow | set(shadow), entry=self.entry and bool(shadow))
        return frame

    def decision_calls(self):
        return [node for node in own_nodes(self.node) if _decision_call(node)]

    # -- names ---------------------------------------------------------------
    def parameters(self):
        args = self.node.args
        return {item.arg for item in [*args.posonlyargs, *args.args, *args.kwonlyargs,
                                      *filter(None, (args.vararg, args.kwarg))]}

    def binders(self, name, before):
        """Local assignments of ``name`` ending before line ``before``; None when it is never assigned."""
        found = []
        for node in own_nodes(self.node):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    if isinstance(target, ast.Name) and target.id == name:
                        found.append((node, None))
                    elif isinstance(target, (ast.Tuple, ast.List)):
                        for index, item in enumerate(target.elts):
                            if isinstance(item, ast.Name) and item.id == name:
                                if any(isinstance(other, ast.Starred) for other in target.elts):
                                    raise Unresolved(f"{self.site}: starred unpacking binds {name}")
                                found.append((node, index))
                            elif any(isinstance(sub, ast.Name) and sub.id == name for sub in ast.walk(item)):
                                raise Unresolved(f"{self.site}: nested unpacking binds {name}")
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                found.extend((node, alias) for alias in node.names
                             if (alias.asname or alias.name.split(".")[0]) == name)
            elif isinstance(node, (ast.ExceptHandler, *_SCOPES[:3])) and node.name == name:
                raise Unresolved(f"{self.site}: {type(node).__name__} binds {name}")
            elif isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names:
                raise Unresolved(f"{self.site}: {name} is declared {type(node).__name__.lower()}")
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.With, ast.AsyncWith, ast.NamedExpr, ast.AugAssign)):
                targets = ([item.optional_vars for item in node.items]
                           if isinstance(node, (ast.With, ast.AsyncWith)) else [node.target])
                if any(isinstance(sub, ast.Name) and sub.id == name
                       for target in targets if target is not None for sub in ast.walk(target)):
                    raise Unresolved(f"{self.site}: {type(node).__name__} binds {name}")
        if not found:
            return None
        return [(node, extra) for node, extra in found if node.end_lineno < before]

    def imported(self, node, alias):
        if isinstance(node, ast.Import):
            return importlib.import_module(alias.name if alias.asname else alias.name.split(".")[0])
        package = self.module.__name__.rpartition(".")[0]
        for _ in range(node.level - 1):
            package = package.rpartition(".")[0]
        base = (package + ("." + node.module if node.module else "")) if node.level else node.module
        try:
            return importlib.import_module(base + "." + alias.name)
        except ImportError:
            return getattr(importlib.import_module(base), alias.name)

    def sources(self, name, line):
        """[(frame, expression, tuple index)] a name may hold, or the module-level object it names."""
        if name in self.shadow:
            return self.bound(name)
        local = self.binders(name, line)
        if local:
            values = []
            for node, extra in local:
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    return Static(self.imported(node, extra))
                if node.value is None:
                    raise Unresolved(f"{self.site}: {name} is annotated without a value")
                values.append((self, node.value, extra))
            if name not in self.parameters() or any(node in self.node.body for node, _ in local):
                return values
            # A parameter reassigned only on some paths still holds its argument on the others.
            return [*values, *self.bound(name)]
        if name in self.parameters():
            return self.bound(name)
        if local is not None:
            raise Unresolved(f"{self.site}: {name} is used before it is assigned")
        if name in vars(self.module):
            return Static(vars(self.module)[name])
        if hasattr(builtins, name):
            return Static(getattr(builtins, name))
        raise Unresolved(f"{self.site}: unknown name {name}")

    def bound(self, name):
        """A parameter's arguments: from the call being followed, else from CALLERS."""
        if self.entry and name not in self.shadow:
            if self.site not in CALLERS:
                raise Unresolved(f"{self.site}: forwarded parameter {name} has no declared callers")
            return [(frame, expr, None) for frame, expr in self.caller_arguments(name)]
        if self.bindings.get(name) is None:
            raise Unresolved(f"{self.site}: argument {name} is not statically bound")
        return [(frame, expr, None) for frame, expr in self.bindings[name]]

    def caller_arguments(self, name):
        found = []
        for caller_site in CALLERS[self.site]:
            caller = ProducerSource(caller_site)
            calls = caller.calls_to(self)
            if not calls:
                raise Unresolved(f"{caller_site} never calls {self.site}")
            for call in calls:
                bound = self.bind(call, caller, skip_first=self.is_method(call))
                if bound.get(name) is None:
                    raise Unresolved(f"{caller_site}: {name} is not bound statically")
                found.extend(bound[name])
        return found

    def calls_to(self, target):
        short = target.name.rpartition(".")[2]
        dotted = target.path[:-3].replace("/", ".") + "." + short
        names = {short} | {name for name, value in imported_names(self.path).items() if value == dotted}
        return [node for node in calls_in(self.node) if _short(node.func) in names]

    def is_method(self, call):
        return ("." in self.name and isinstance(call.func, ast.Attribute) and not any(
            isinstance(item, ast.Name) and item.id == "staticmethod" for item in self.node.decorator_list))

    def bind(self, call, caller, *, skip_first):
        """The callee's parameters as caller expressions; None where a call cannot bind statically."""
        args = self.node.args
        positional = [*args.posonlyargs, *args.args][1 if skip_first else 0:]
        bindings = {item.arg: None for item in [*positional, *args.kwonlyargs,
                                                 *filter(None, (args.vararg, args.kwarg))]}
        base = ProducerSource(self.site, {})
        defaults = dict(zip([item.arg for item in positional][::-1], args.defaults[::-1]))
        defaults.update({item.arg: value for item, value in zip(args.kwonlyargs, args.kw_defaults) if value})
        bindings.update({name: [(base, value)] for name, value in defaults.items()})
        starred = any(isinstance(item, ast.Starred) for item in call.args)
        for item, value in zip(positional, call.args):
            bindings[item.arg] = None if starred else [(caller, value)]
        if args.vararg:
            rest = ast.copy_location(ast.Tuple(elts=list(call.args[len(positional):]), ctx=ast.Load()), call)
            bindings[args.vararg.arg] = [(caller, rest)]
        for keyword in call.keywords:
            if keyword.arg is None:
                return dict.fromkeys(bindings)
            bindings[keyword.arg] = [(caller, keyword.value)]
        return bindings

    def obj(self, expr):
        """The module-level object a dotted name denotes."""
        if isinstance(expr, ast.Name):
            found = self.sources(expr.id, expr.lineno)
            if not isinstance(found, Static):
                raise Unresolved(f"{self.site}: {expr.id} is not a module-level object")
            return found.value
        if isinstance(expr, ast.Attribute) and hasattr(base := self.obj(expr.value), expr.attr):
            return getattr(base, expr.attr)
        raise Unresolved(f"{self.site}: {ast.unparse(expr)} is not a module-level dotted name")

    # -- calls ---------------------------------------------------------------
    def callees(self, call):
        """[(frame, returned expressions)] for every function a call may run."""
        func = call.func
        if isinstance(func, ast.Lambda):
            return [self.enter_lambda(self, func, call)]
        if isinstance(func, ast.Name):
            found = self.sources(func.id, func.lineno)
            if not isinstance(found, Static):
                if any(not isinstance(expr, ast.Lambda) or index is not None for _, expr, index in found):
                    raise Unresolved(f"{self.site}: {func.id} is not a statically known function")
                return [self.enter_lambda(frame, expr, call) for frame, expr, _ in found]
            targets = [(found.value, False)]
        elif (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and self.node.args.args
              and func.value.id in {"self", "cls"} and self.node.args.args[0].arg == func.value.id):
            owner = self.module
            for part in self.name.split(".")[:-1]:
                owner = getattr(owner, part)
            static = inspect.getattr_static(owner, func.attr, None)
            if not inspect.isfunction(static) and not isinstance(static, staticmethod):
                raise Unresolved(f"{self.site}: {ast.unparse(func)} is not a plain method")
            targets = [(static.__func__, False) if isinstance(static, staticmethod) else (static, True)]
        elif isinstance(func, ast.Subscript) and isinstance(table := self.obj(func.value), dict):
            targets = [(value, False) for value in table.values()]
        else:
            targets = [(self.obj(func), False)]
        frames = []
        for target, skip_first in targets:
            callee = ProducerSource(_site_of(target.__func__ if isinstance(target, staticmethod) else target))
            frames.append((callee.child(callee.bind(call, self, skip_first=skip_first)), callee.returns()))
        return frames

    def round_trip(self, expr):
        """json.loads(canonical_json(value)): the same keys and string lists as value."""
        from agentos.ids import canonical_json
        inner = expr.args[0] if isinstance(expr, ast.Call) and len(expr.args) == 1 else None
        try:
            return (isinstance(inner, ast.Call) and len(inner.args) == 1 and not expr.keywords
                    and not inner.keywords and self.obj(expr.func) is json.loads
                    and self.obj(inner.func) is canonical_json)
        except Unresolved:
            return False

    def enter_lambda(self, frame, lam, call):
        params = [item.arg for item in lam.args.args]
        if len(call.args) != len(params) or call.keywords:
            raise Unresolved(f"{self.site}: lambda call does not bind positionally")
        return frame.child({name: [(self, value)] for name, value in zip(params, call.args)}, params), [lam.body]

    def returns(self):
        values = [node.value for node in own_nodes(self.node) if isinstance(node, ast.Return)]
        if not values or any(value is None for value in values):
            raise Unresolved(f"{self.site}: a path returns no value")
        return values

    # -- payloads ------------------------------------------------------------
    def variants(self, expr, index=None, *, optional=False):
        """Each dict a payload expression may be, as {field: [MISSING or (frame, expression)]}."""
        if isinstance(expr, ast.Constant) and expr.value is None and optional and index is None:
            return []
        if isinstance(expr, ast.Name):
            found = self.sources(expr.id, expr.lineno)
            if isinstance(found, Static):
                raise Unresolved(f"{self.site}: {expr.id} is a module object, not a payload")
            shapes = [shape for frame, value, item in found
                      for shape in frame.variants(value, _index(item, index), optional=optional)]
            return self._mutated(expr, shapes)
        if self.round_trip(expr):
            return self.variants(expr.args[0].args[0], index, optional=optional)
        if isinstance(expr, ast.Call) and not (isinstance(expr.func, ast.Name) and expr.func.id == "dict"
                                                and self.sources("dict", expr.lineno) == Static(dict)):
            return [shape for frame, values in self.callees(expr)
                    for value in values for shape in frame.variants(value, index, optional=optional)]
        if (isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Constant)
                and type(expr.slice.value) is int and index is None):
            return self.variants(expr.value, expr.slice.value, optional=optional)
        if isinstance(expr, ast.Tuple) and index is not None:
            if any(isinstance(item, ast.Starred) for item in expr.elts):
                raise Unresolved(f"{self.site}: starred tuple item")
            return self.variants(expr.elts[index], optional=optional)
        if isinstance(expr, ast.IfExp):
            return [*self.variants(expr.body, index, optional=optional),
                    *self.variants(expr.orelse, index, optional=optional)]
        if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
            last = len(expr.values) - 1
            return [shape for position, value in enumerate(expr.values)
                    for shape in self.variants(value, index, optional=optional or position < last)]
        if index is not None:
            raise Unresolved(f"{self.site}: item {index} of {ast.unparse(expr)[:60]}")
        if isinstance(expr, (ast.Dict, ast.Call)):
            return [{key: self.display_field(expr, key) for key in FIELDS}]
        if isinstance(expr, ast.DictComp):
            return [{key: self.comprehension_field(expr, key) for key in FIELDS}]
        raise Unresolved(f"{self.site}: payload {ast.unparse(expr)[:80]}")

    def display_field(self, expr, key):
        """A key's value in a dict display or dict(...) call, applying spreads in order."""
        if isinstance(expr, ast.Call):
            if expr.args:
                raise Unresolved(f"{self.site}: positional dict() argument")
            items = [(None if item.arg is None else ast.Constant(item.arg), item.value) for item in expr.keywords]
        else:
            items = list(zip(expr.keys, expr.values))
        values = [MISSING]
        for name, value in items:
            if name is None:
                spread = [found for shape in self.variants(value, optional=True) for found in shape[key]]
                values = [item for found in spread for item in (values if found is MISSING else [found])]
            elif key in (names := self.strings(name)):
                values = [(self, value)] if len(names) == 1 else [*values, (self, value)]
        return values

    def comprehension_field(self, expr, key):
        generator = expr.generators[0] if len(expr.generators) == 1 else None
        if (generator is None or not isinstance(generator.target, ast.Name)
                or not isinstance(expr.key, ast.Name) or expr.key.id != generator.target.id):
            raise Unresolved(f"{self.site}: dict comprehension keys are not one static sequence")
        keys = self.strings(generator.iter)
        if any(not isinstance(item, tuple) or key in item for item in keys):
            raise Unresolved(f"{self.site}: a dict comprehension may write {key}")
        return [MISSING]

    def _writes(self, expr):
        """Statements before ``expr`` that write into the local container it names."""
        for node in own_nodes(self.node):
            if getattr(node, "end_lineno", expr.lineno) >= expr.lineno:
                continue
            if isinstance(node, (ast.Assign, ast.AugAssign, ast.Delete)):
                for target in node.targets if not isinstance(node, ast.AugAssign) else [node.target]:
                    if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) \
                            and target.value.id == expr.id:
                        yield node, target
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and isinstance(node.func.value, ast.Name) and node.func.value.id == expr.id):
                yield node, node.func.attr

    def _mutated(self, expr, shapes):
        """Apply a local dict's earlier key writes; a write to an unknown key fails closed."""
        for node, target in self._writes(expr):
            if isinstance(target, ast.Subscript):
                if not isinstance(node, ast.Assign):
                    raise Unresolved(f"{self.site}: a {expr.id} key is deleted or updated in place")
                writes = [(name, node.value) for name in self.strings(target.slice)]
            elif target in _DICT_MUTATORS or (target == "update" and (
                    node.args or any(item.arg is None for item in node.keywords))):
                raise Unresolved(f"{self.site}: {expr.id}.{target} may change any key")
            else:
                writes = [(item.arg, item.value) for item in node.keywords] if target == "update" else []
            for name, value in writes:
                for shape in shapes:
                    if name in shape:
                        shape[name] = [*shape[name], (self, value)]
        return shapes

    # -- strings -------------------------------------------------------------
    def strings(self, expr, index=None):
        """Every string or ordered string tuple an expression may be; any unresolved part raises."""
        if isinstance(expr, ast.Constant) and index is None:
            return _strings_of(expr.value, self.site)
        if isinstance(expr, (ast.List, ast.Tuple)) and index is None:
            parts = []
            for item in expr.elts:
                found = self.strings(item.value if isinstance(item, ast.Starred) else item)
                if any(isinstance(value, tuple) != isinstance(item, ast.Starred) or value is None
                       for value in found):
                    raise Unresolved(f"{self.site}: list item {ast.unparse(item)} is not a string")
                parts.append(found if isinstance(item, ast.Starred) else [(value,) for value in found])
            return _unique(tuple(itertools.chain.from_iterable(choice)) for choice in itertools.product(*parts))
        if isinstance(expr, ast.Tuple):
            return self.strings(expr.elts[index])
        if isinstance(expr, ast.Name):
            found = self.sources(expr.id, expr.lineno)
            if isinstance(found, Static):
                if index is not None:
                    raise Unresolved(f"{self.site}: item {index} of {expr.id}")
                return _strings_of(found.value, f"{self.site}: {expr.id}")
            if any(target in _LIST_MUTATORS or not isinstance(target, str) for _, target in self._writes(expr)):
                raise Unresolved(f"{self.site}: {expr.id} is changed in place")
            return _unique(value for frame, item_expr, item in found
                           for value in frame.strings(item_expr, _index(item, index)))
        if isinstance(expr, ast.Attribute) and index is None:
            return _strings_of(self.obj(expr), f"{self.site}: {ast.unparse(expr)}")
        if isinstance(expr, ast.Call):
            if (isinstance(expr.func, ast.Name) and expr.func.id in {"list", "tuple"} and index is None
                    and self.sources(expr.func.id, expr.lineno) in {Static(list), Static(tuple)}):
                found = self.strings(expr.args[0]) if len(expr.args) == 1 and not expr.keywords else [None]
                if any(not isinstance(value, tuple) for value in found):
                    raise Unresolved(f"{self.site}: {ast.unparse(expr)[:60]} is not a string sequence")
                return found
            return _unique(value for frame, values in self.callees(expr)
                           for item in values for value in frame.strings(item, index))
        if (isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Constant)
                and type(expr.slice.value) is int and index is None):
            return self.strings(expr.value, expr.slice.value)
        if isinstance(expr, ast.IfExp):
            return _unique([*self.strings(expr.body, index), *self.strings(expr.orelse, index)])
        if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
            found = []
            for value in expr.values:
                alternatives = self.strings(value, index)
                found.extend(item for item in alternatives if item)
                if all(alternatives):
                    return _unique(found)
            return _unique([*found, *(item for item in alternatives if not item)])
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add) and index is None:
            pairs = list(itertools.product(self.strings(expr.left), self.strings(expr.right)))
            if any(type(left) is not type(right) or left is None for left, right in pairs):
                raise Unresolved(f"{self.site}: {ast.unparse(expr)[:60]} mixes value types")
            return _unique(left + right for left, right in pairs)
        raise Unresolved(f"{self.site}: {ast.unparse(expr)[:80]} is not a static string")

    def decision_variants(self):
        """{(kind, options)} for every Decision this function writes."""
        calls = self.decision_calls()
        if not calls:
            raise Unresolved(f"{self.site}: writes no Decision")
        if any(not (call.args and isinstance(call.args[0], ast.Constant)) for call in calls):
            raise Unresolved(f"{self.site}: writes a node type its caller chooses")
        payloads = [call.args[1] if len(call.args) > 1 else next(
            (item.value for item in call.keywords if item.arg == "payload"), None) for call in calls]
        if None in payloads:
            raise Unresolved(f"{self.site}: a Decision payload is not an argument")
        return variant_set(shape for payload in payloads for shape in self.variants(payload))


def _index(item, index):
    if item is not None and index is not None:
        raise Unresolved("nested tuple items")
    return item if item is not None else index


def variant_set(shapes):
    found = set()
    for shape in shapes:
        values = [_unique(value for item in shape[key]
                          for value in ([None] if item is MISSING else item[0].strings(item[1])))
                  for key in FIELDS]
        found.update(itertools.product(*values))
    return found


def calls_in(node):
    """Calls in one function, including its lambdas but not its nested functions."""
    stack = list(ast.iter_child_nodes(node))
    while stack:
        child = stack.pop()
        if isinstance(child, ast.Call):
            yield child
        if not isinstance(child, _SCOPES[:3]):
            stack.extend(ast.iter_child_nodes(child))


@functools.lru_cache(maxsize=None)
def imported_names(path):
    """{local name: dotted target} for every import anywhere in one file."""
    package = path[:-3].replace("/", ".").rpartition(".")[0]
    names = {}
    for node in ast.walk(ast.parse((ROOT / path).read_text())):
        if isinstance(node, ast.ImportFrom):
            base = package
            for _ in range(node.level - 1):
                base = base.rpartition(".")[0]
            module = (base + ("." + node.module if node.module else "")) if node.level else node.module
            names.update({alias.asname or alias.name: f"{module}.{alias.name}" for alias in node.names})
        elif isinstance(node, ast.Import):
            names.update({alias.asname or alias.name: alias.name for alias in node.names})
    return names


def production_paths():
    """Production Python sources; tools that only seed disposable proof fixtures are listed out."""
    paths = sorted(str(path.relative_to(ROOT)) for path in [*(ROOT / "agentos").rglob("*.py"),
                                                           *(ROOT / "tools").rglob("*.py")])
    return [path for path in paths if not (path.startswith("tools/") and Path(path).stem in PROOF_WRITER_MODULES)]


@functools.lru_cache(maxsize=None)
def call_index():
    """{called name: [(file, function, call target)]} over every production function."""
    index = collections.defaultdict(list)
    for source in production_paths():
        for qualname, function in source_functions(source).items():
            for call in calls_in(function):
                index[_short(call.func)].append((source, qualname, call.func))
    return index


def discovered_callers(target_site):
    """Every production function whose calls may reach ``target_site`` by name."""
    path, name = target_site.split(":")
    short, module = name.rpartition(".")[2], path[:-3].replace("/", ".")
    dotted = f"{module}.{short}"
    names = {short} | {local for source in production_paths()
                       for local, value in imported_names(source).items() if value == dotted}
    found = set()
    for source, qualname, func in (entry for called in names for entry in call_index().get(called, ())):
        imports = imported_names(source)
        if "." in name:
            hit = isinstance(func, ast.Attribute) and func.attr == short
        elif isinstance(func, ast.Name):
            hit = (func.id == short and source == path) or imports.get(func.id) == dotted
        else:
            hit = (isinstance(func, ast.Attribute) and func.attr == short and isinstance(func.value, ast.Name)
                   and imports.get(func.value.id) == module)
        if hit:
            found.add(f"{source}:{qualname}")
    return found


#: Wrapper -> the production functions that call it. A wrapper's forwarded
#: parameters resolve only through these calls; discovered_callers must agree.
CALLERS = {
    "agentos/brain.py:OperatorBrain._escalate_locked": ("agentos/brain.py:OperatorBrain._escalate",),
    "agentos/brain.py:OperatorBrain._escalate": (
        "agentos/brain.py:OperatorBrain._dispatch_board_proposal_locked",
        "agentos/brain.py:OperatorBrain._dispatch_conversation_proposal",
        "agentos/brain_delegation.py:derived_budget_stop", "agentos/brain_delegation.py:replay_deferred_proposals"),
    "agentos/brain.py:OperatorBrain._dispatch_board_proposal_locked": (
        "agentos/brain.py:OperatorBrain._dispatch_board_proposal",),
    "agentos/brain.py:OperatorBrain._dispatch_board_proposal": (
        "agentos/brain.py:OperatorBrain._dispatch_gate_diagnosis",
        "agentos/brain.py:OperatorBrain._dispatch_recovery_diagnoses", "agentos/brain.py:OperatorBrain.step"),
    "agentos/oracle/planner.py:Planner._record_approval_decision": ("agentos/oracle/planner.py:Planner._advance",),
    "agentos/storage/groom_offers.py:suggest_batch": ("agentos/service.py:MissionService._raise_retirement_batch",),
    "agentos/storage/delivery_gates.py:blockage": ("agentos/service.py:MissionService._record_merge_blockage",),
    "agentos/storage/delivery_recompose.py:park": ("agentos/storage/delivery_recompose.py:record",),
    "agentos/storage/delivery_recompose.py:record": ("agentos/service.py:MissionService._record_recompose_blockage",),
    "agentos/storage/engine_reroute.py:successor": ("agentos/service.py:MissionService._reroute_successor",),
    "agentos/storage/system_health_cards.py:retain": ("agentos/system_health.py:raise_card",),
}
#: Tools that only seed disposable proof fixtures, not production Decisions.
#: The list is explicit so a new operational writer under tools/ fails coverage.
PROOF_WRITER_MODULES = frozenset((
    "postgres_action_proof postgres_background_tick_proof postgres_brain_checks postgres_brain_recovery_proof "
    "postgres_candidate_checks postgres_cockpit_proof postgres_delegation_proof postgres_delivery_gate_cases "
    "postgres_delivery_merge_cases postgres_delivery_recompose_cases postgres_delivery_settlement_proof "
    "postgres_digest_proof postgres_fast_delivery_checks postgres_groom_batch_offer_checks "
    "postgres_groom_reconcile_checks postgres_groom_sweep_proof postgres_http_context_proof "
    "postgres_maintenance_proof postgres_notification_proof postgres_pipeline_choices_proof postgres_pipeline_recovery_browser_proof "
    "postgres_planning_checks postgres_query_performance_proof postgres_rehearsal postgres_reroute_checks "
    "postgres_retirement_batch_checks postgres_retirement_proof postgres_run_retry_proof "
    "postgres_service_reads_proof postgres_transition_proof postgres_unpark_proof postgres_watchdog_proof "
    "verify_ios_contract").split())

#: Writers whose kind is not theirs to choose, each pinned to the audited source.
DYNAMIC_WRITERS = {
    "agentos/storage/project_graph.py:ProjectGraph.put_node": (
        "0ecd97c878d7521945be", "Forwards its caller's node type and payload to the native graph store; every "
        "caller that writes a Decision through it is itself an inventoried creation site."),
    "agentos/service.py:MissionService.record_obligation_checkpoint": (
        "5f0c36e7965dd4a60143", "Refuses any record_type other than Evidence or Receipt before writing, so "
        "this caller-chosen node type can never be a Decision."),
    "agentos/policy_requeue.py:requeue": (
        "50b2f66c889b1f2caf64", "Inherits kind, options and copy unchanged from the voided approval card of the "
        "unchanged mission it re-queues, whichever approval writer issued that card; only why_now and the "
        "approval binding are replaced."),
}

#: Creation site -> the producer-faithful fixtures that cover its variants.
CREATION_SITES = {
    "agentos/questions.py:raise_question": ("owner-question-",),
    "agentos/block_remedy.py:offer": ("remedy",),
    "agentos/harness_proposals.py:request_owner_approval": ("harness-safety",),
    "agentos/brain.py:OperatorBrain._handle_dependency_unmet": ("dependency",),
    "agentos/brain.py:OperatorBrain._raise_transport_attention_decision": ("transport",),
    "agentos/brain.py:OperatorBrain._escalate_locked": ("authorization-",),
    "agentos/brain_autopilot.py:_raise_owner_question": ("question",),
    "agentos/brain_delegation.py:_create_decision": ("delegation-",),
    "agentos/brain_delegation.py:open_goal_ratification": ("goal-ratification",),
    "agentos/brain_delegation.py:_action_ratification": ("ratification-",),
    "agentos/brain_maintenance.py:owner_command": ("maintenance",),
    "agentos/brain_trust.py:_create_ratification_grant": ("grant-receipt",),
    "agentos/delegations.py:_open_decision": ("recommendation-",),
    "agentos/connector_devices.py:issue_pairing_challenge": ("pairing",),
    "agentos/storage/connector_pairing.py:issue": ("pairing-native",),
    "agentos/delivery.py:DeliveryCoordinator._pipeline_recovery_decision": ("pipeline-",),
    "agentos/storage/pipeline_choices.py:offer": ("pipeline-",),
    "agentos/storage/deferrals.py:offer": ("quota-",),
    "agentos/recompose_recovery.py:retry_native_composition": ("recovery-merge",),
    "agentos/storage/delivery_recovery_cards.py:offer": ("recovery-",),
    "agentos/storage/delivery_decisions.py:offer_mismatch": ("mismatch-",),
    "agentos/oracle/planner.py:Planner._record_approval_decision": ("approval",),
    "agentos/storage/engine_reroute.py:successor": ("rerouted-approval",),
    "agentos/service.py:MissionService._maybe_offer_engine_reroute": ("reroute", "reroute-paid"),
    "agentos/storage/groom_offers.py:suggest": ("retirement",),
    "agentos/storage/groom_offers.py:suggest_batch": ("retirement-batch",),
    "agentos/storage/delivery_gates.py:blockage": ("gate-blocked",),
    "agentos/storage/delivery_recompose.py:park": ("recompose-blocked",),
    "agentos/service.py:MissionService._checkpoint_review": ("checkpoint",),
    "agentos/service.py:MissionService._check_wedged_idle": ("wedged",),
    "agentos/service.py:MissionService._request_envelope_amendment": ("envelope",),
    "agentos/service.py:MissionService._verify_and_review_inner": ("deliver",),
    "agentos/service.py:MissionService._unpark_recovery_decision": ("unpark-",),
    "agentos/storage/unpark.py:offer": ("unpark-",),
    "agentos/storage/system_health_cards.py:retain": ("health-",),
}

#: Statically possible variants the producer cannot write, each with the reason.
UNREACHABLE = {
    ("agentos/brain_delegation.py:open_goal_ratification", (None, ("ratify", "reverse"))):
        "goal_ratification_batch returns an empty dict only when there are no effects to judge, and "
        "open_goal_ratification returns before writing a card when the batch has no effects.",
}


def covers(entries, name):
    """A fixture name matches an entry exactly, or an entry ending in '-' as a prefix."""
    return any(name == entry or (entry.endswith("-") and name.startswith(entry)) for entry in entries)


#: Fields a kind may lack, each for its own reason. Risk tiers come from the
#: existing Mission classification (repository and write scope); nothing here
#: substitutes notification urgency for a missing risk tier.
FIELD_EXEMPTIONS = {
    "harness.safety_proposal": {
        "risk_tier": "Binds a harness proposal digest for a separate adoption operation, not a Mission "
                     "repository and writable-path scope; its safety components remain explicit."},
    "operator_brain.dependency_blocked": {
        "risk_tier": "Raised on an Idea the planner cannot plan yet; no Mission and so no write scope exists to classify."},
    "operator_brain.transport_degraded": {
        "risk_tier": "Reports a Brain model-transport outage; it authorizes no repository change to classify."},
    "operator_brain.planning_question": {
        "risk_tier": "Points at a planner question on an Idea whose Mission is not proposed yet, so no scope exists."},
    "operator_brain.authorization": {
        "risk_tier": "Binds an Operator action digest, not a decides edge to a Mission; its target may be an Idea, "
                     "conversation, Decision or browser session, which Mission scope risk cannot classify."},
    "operator_brain.goal_delegation": {
        "risk_tier": "Delegates action classes across a Goal's future Missions; each Mission is classified when proposed."},
    "operator_brain.maintenance_delegation": {
        "risk_tier": "Delegates authority over several Mission families at once; there is no single Mission scope."},
    "operator_brain.trust_ratification": {
        "risk_tier": "Judges an Operator action that already completed for trust graduation; no change is proposed."},
    "operator_brain.goal_ratification": {
        "risk_tier": "Judges a batch of completed delegated effects for trust; no change is proposed."},
    "delegation.policy_recommendation": {
        "risk_tier": "Withdraws one delegation or remembers one offered bounded ratification rule; no Mission scope exists."},
    "connector_device.pairing": {
        "risk_tier": "Pairs a connector device identity by key possession; it binds no repository write scope."},
    "queue_groom_retirement": {
        "risk_tier": "Retires a queued Idea on recorded delivery evidence; it executes no Mission."},
    "queue_groom_retirement_batch": {
        "risk_tier": "Retires a cohort of queued Ideas on recorded delivery evidence; it executes no Mission."},
    "deploy_gate_red": {
        "risk_tier": "Reports a red deploy gate on main; acknowledging authorizes no change to classify."},
    "worker_heartbeat_stale": {
        "risk_tier": "Reports worker-plane liveness only; acknowledging it authorizes no change to classify."},
    "operator_attention": {
        "risk_tier": "An infrastructure recovery action is a registered host operation, not a Mission write scope."},
    "operator_brain.ratification_grant": {
        "risk_tier": "Immutable receipt of an owner grant; it is not an answerable card.",
        "consequence": "Records a grant that already took effect; nothing waits on an answer.",
        "option_effects": "A grant receipt offers no options, so the card projection never lists it as open."},
}
EXEMPTABLE_FIELDS = {"risk_tier", "consequence", "option_effects"}

#: Kind-specific fragments each packet effect must carry, beyond recorded producer copy.
EFFECT_CUES = {
    None: {"approve": "exactly as scoped", "revise": "oracle", "discard": "no run starts",
           "cancel_run": "Stops the run", "let_finish": "continue to its budget",
           "deliver": "draft pull request", "abandon": "no pull request"},
    "auto_merge_blocked": {"acknowledge": "stays open and unmerged"},
    "wedged_idle": {"cancel_run": "keeps its approval", "let_finish": "nothing is cancelled"},
    "envelope_amendment": {"approve_amendment": "127.0.0.9", "reject_amendment": "Marks this Build failed"},
    "block_remedy": {"approve_remedy": "planning conversation", "reject": "stays blocked", "escalate": "Pages a person"},
    "operator_brain.dependency_blocked": {"acknowledge": "dependencies stay unmet"},
    "operator_brain.transport_degraded": {"acknowledge": "failing transport"},
    "operator_brain.planning_question": {"dismiss": "waits for your answer"},
    "operator_brain.authorization": {"authorize": "once", "reject": "records it as rejected"},
    "operator_brain.goal_delegation": {"authorize": "without a separate ask", "reject": "Keeps asking"},
    "operator_brain.maintenance_delegation": {"authorize": "Mission families", "reject": "current authority"},
    "operator_brain.trust_ratification": {"ratify": "trust graduation", "reverse": "Resets the trust streak",
                                          "grant": "no execution"},
    "operator_brain.goal_ratification": {"ratify": "passed audit", "reverse": "not undone"},
    "connector_device.pairing": {"approve": "signature", "reject": "stays unpaired"},
    "deploy_gate_red": {"acknowledge": "never re-gates"},
    "worker_heartbeat_stale": {"acknowledge": "fail-closed"},
    "operator_attention": {"acknowledge": "no recovery action runs", "approve_action": "block_remedy.reoffer"},
}


class RecordingGraph:
    """Captures node writes from a real producer; every other read finds nothing."""

    lock = contextlib.nullcontext()

    def __init__(self, *nodes):
        self.nodes = {node.id: node for node in nodes}
        self.written = []

    def put_node(self, node_type, payload, provenance=None, **_):
        node = SimpleNamespace(id=f"{node_type.lower()}-{len(self.written)}", type=node_type, payload=payload,
                               provenance=dict(provenance or {}), digest="sha256:recorded", created_at=NOW.isoformat())
        self.written.append(node)
        self.nodes[node.id] = node
        return node

    def put_edge(self, *_, **__):
        return None

    def require(self, node_id):
        return self.nodes[node_id]

    def get(self, node_id):
        return self.nodes.get(node_id)

    def iter_type(self, *_, **__):
        return iter(())

    def neighbors(self, *_, **__):
        return []

    @contextlib.contextmanager
    def transaction(self):
        yield self

    def decisions(self):
        return [dict(node.payload) for node in self.written if node.type == "Decision"]


def inline(site, env, *, local=None, omit=()):
    """Evaluate a producer's own Decision payload display with stubbed locals.

    Lifecycle methods cannot run just to project a card. This evaluates the
    exact expressions the producer records, against its module globals and
    the given locals; ``omit`` names database-backed fields left out.
    """
    source = ProducerSource(site)
    if local:
        displays = [node.value for node in own_nodes(source.node) if isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == local for target in node.targets)]
    else:
        displays = [call.args[1] for call in source.decision_calls()]
    if len(displays) != 1 or not isinstance(displays[0], (ast.Dict, ast.Call)):
        raise Unresolved(f"{site}: no single payload display")
    display, scope = displays[0], {**vars(source.module), **env}

    def run(expr):
        return eval(compile(ast.Expression(expr), source.path, "eval"), scope)
    items = ([(None if key is None else run(key), value) for key, value in zip(display.keys, display.values)]
             if isinstance(display, ast.Dict) else [(item.arg, item.value) for item in display.keywords])
    payload = {}
    for name, value in items:
        if name not in omit:
            payload.update(run(value)) if name is None else payload.__setitem__(name, run(value))
    return payload


Fixture = collections.namedtuple("Fixture", "facts mission", defaults=(None,))


def producer_fixtures():
    """Representative producer-faithful payloads for every creation-site variant."""
    from agentos import (block_remedy, brain, brain_delegation, brain_maintenance, brain_trust, delivery_cards,
                         harness_proposals, queue_groom_decisions, system_health)
    from agentos.brain import BRAIN_EPOCH
    from agentos.service import MissionService, decision_option_effects
    bound = SimpleNamespace(id="mission", payload=mission(goal="Repair widget"), digest="sha256:mission")
    run = SimpleNamespace(id="run")
    record = SimpleNamespace(head_commit="c" * 40, url="https://example.invalid/pr/7", number=7,
                             repository="acme/widget")
    pr = SimpleNamespace(id="pr", payload={"url": record.url, "number": 7, "repository": "acme/widget"})
    blocked = SimpleNamespace(graph=RecordingGraph(), _mission_goal_line=lambda _mission: "Repair widget",
                              _merge_receipt_detail=lambda _pr: {"conflicts": [], "diagnostic": ""})
    blocked._blockage_fields = functools.partial(MissionService._blockage_fields, blocked)
    fixtures = {}

    def add(name, facts, *, bound_mission=True):
        fixtures[name] = Fixture(facts, bound.payload if bound_mission else None)

    for name, stage in (("quota-resume", "operator_merge"), ("quota-defer", "merge")):
        hold = {"run_id": run.id, "stage": stage, "not_before": 700,
                "source": "native" if stage != "merge" else "imported", "delegated_by": "owner"}
        add(name, delivery_cards.quota_payload(
            bound, hold, episode=f"{run.id}:{stage}:700", observed_at=700))

    from agentos.questions import raise_question
    question_service = SimpleNamespace(
        graph=RecordingGraph(SimpleNamespace(id=bound.id, type="Mission", payload=bound.payload)),
        notifier=mock.Mock())
    for count, suggested in ((2, None), (3, None), (4, 3)):
        raise_question(question_service, {
            "title": "Which widget storage?", "context": "Widget exports need durable storage.",
            "blocks": {"mission_id": bound.id},
            "options": [{"label": f"Storage {index}",
                         "effect": f"Use storage {index} to retain all exported widgets.",
                         "suggested": index == suggested}
                        for index in range(1, count + 1)],
        }, actor="fixture-owner")
        add(f"owner-question-{count}", question_service.graph.decisions()[-1])

    safety = {"schema": harness_proposals.SCHEMA, "change": {"kind": "tool_config"},
              "expected_outcome": "Reduce failed tool calls", "affected_components": ["agentos/policy.py"],
              "held_out_set": [{"id": "regression", "split": "held_out"}],
              "cost_budget_usd": 1.0, "rollback_plan": "Restore the prior configuration"}
    add("harness-safety", harness_proposals.request_owner_approval(
        RecordingGraph(), safety, proposer="fixture-owner").payload, bound_mission=False)

    service, agent = "agentos/service.py:MissionService.", SimpleNamespace(repo_root="/fixture", actor="operator-brain")
    add("approval", inline("agentos/oracle/planner.py:Planner._advance", {
        "mission_payload": bound.payload, "parsed": {"text": "Repair the widget"}, "decision_preflight": []},
        local="decision_payload", omit=("evidence_pack",)))
    reroute = SimpleNamespace(_rerouted_payload=MissionService._rerouted_payload)
    add("rerouted-approval", MissionService._reroute_artifacts(
        reroute, dict(bound.payload), SimpleNamespace(payload={"blocked_engine": "codex"}), "claude", "brian")[1])
    # An empty capability never reaches the instance (C08 made this a method
    # that reads engine remediation only for an auth-shaped canary failure).
    add("reroute", MissionService._reroute_decision_payload(
        SimpleNamespace(), bound.payload, "one", "codex", "claude", "offline", 600, {}))
    # A paid or unknown-cost successor turns the offer into a consent request
    # (C08): options reroute_paid and keep_waiting.
    add("reroute-paid", MissionService._reroute_decision_payload(
        SimpleNamespace(_paid_switch_limit=lambda: 5.0), bound.payload, "one", "codex", "kimi", "offline", 600,
        {}, {"engine": "kimi", "route": "paid_api", "reason": "a paid API route"}))
    add("checkpoint", inline(service + "_checkpoint_review", {"threshold": 50, "concerns_text": "Edits docs only"},
                             omit=("stats",)))
    add("wedged", inline(service + "_check_wedged_idle", {"run": run, "why_now": "No output for 600s"}))
    add("deliver", inline(service + "_verify_and_review_inner", {"payload": bound.payload, "head": "c" * 40},
                          omit=("review_evidence", "drift")))
    add("envelope", inline(service + "_request_envelope_amendment", {
        "original": bound.payload, "denied": "127.0.0.9", "allocation": SimpleNamespace(base_commit="b" * 40),
        "head": "c" * 40, "mission_id": bound.id, "run": run}, local="decision_payload",
        omit=("original_envelope", "proposed_envelope", "effective_digest", "effective_mission", "stats")))
    add("gate-blocked", inline(service + "_record_merge_blockage", {
        "self": blocked, "pr": pr, "record": record, "why": "canonical gate blocked", "mission_id": bound.id,
        "result": {"blocker": "canonical_gate", "conflicts": ["src/widget.py"], "detail": "red"}}, local="payload"))
    add("recompose-blocked", inline(service + "_record_recompose_blockage", {
        "self": blocked, "pr": pr, "record": record, "why": "stayed red", "mission_id": bound.id,
        "gate": {"base": "d" * 40}, "disposition": "verification_failed"}, local="payload"))
    remedy = {"summary": "Narrow the scope", "findings": ["scope"]}
    add("remedy", inline("agentos/block_remedy.py:offer", {
        "mission_id": bound.id, "row": {"run_id": run.id, "state": "FAILED", "blocked_reason": "scope"},
        "key": "episode", "goal": "Repair widget", "remedy": remedy, "digest": block_remedy.remedy_digest(remedy),
        "proposed": SimpleNamespace(id="draft")}))
    add("dependency", inline("agentos/brain.py:OperatorBrain._handle_dependency_unmet", {
        "self": agent, "idea_id": "idea", "count": 3, "reasons": "needs API"}), bound_mission=False)
    add("transport", inline("agentos/brain.py:OperatorBrain._raise_transport_attention_decision", {
        "self": agent, "transport": "codex", "consecutive_failures": 3, "error_class": "timeout", "reset_note": "",
        "reset_at": None}), bound_mission=False)
    add("question", inline("agentos/brain_autopilot.py:_raise_owner_question", {
        "brain": agent, "idea": SimpleNamespace(id="idea"), "conversation": SimpleNamespace(id="conversation"),
        "text": "Repair widget", "round_no": 3, "batch": "Which API?"}), bound_mission=False)
    event_keys = ("trust_contract_version", "action_class", "trust_band", "repository_identity", "eligibility",
                  "trust_snapshot", "authorization_mode", "ask_first")
    decision_event = SimpleNamespace(id="decision-event", payload=dict.fromkeys(event_keys))
    targets = {"submit_idea": {"text": "Repair widget"}, "plan_queued": {"idea_id": "idea"},
               "reply": {"conversation_id": "conversation", "message": "Keep the scope."},
               "answer_decision": {"decision_id": "other", "choice": "defer"},
               "report_only": {"message": "The Build waits."}, "hold": {"idea_id": "idea", "until_mission_id": "m"},
               "browser_act": {"session_id": "session", "action": {"type": "click"}},
               "retry_planning": {"job_id": "job"}, "reconcile_planning": {"job_id": "job"}}
    for action in brain._ACTION_NAMES:
        for starts in ((False, True) if action in {"approve", "gate_spec"} else (False,)):
            proposal = {"action": action, "target": targets.get(action, {"mission_id": bound.id}),
                        "rationale": "Owner asked", "advance_after_approval": starts}
            add(f"authorization-{action}-{starts}", inline("agentos/brain.py:OperatorBrain._escalate_locked", {
                "self": agent, "proposal": proposal, "voice": "Owner asked", "fingerprint": "sha256:action",
                "state_digest": "sha256:state", "decision_event": decision_event, "extra_decision_fields": None,
                "BRAIN_EPOCH": BRAIN_EPOCH}), bound_mission=False)
    graph = mock.MagicMock()
    graph.put_node.side_effect = lambda node_type, payload, provenance: SimpleNamespace(id="decision", payload=payload)
    goal = SimpleNamespace(id="goal", digest="sha256:goal", payload={"statement": ""})
    with mock.patch.object(brain_delegation, "iter_select", return_value=[]):
        for scope in brain_delegation.SCOPE_KINDS:
            for mode in (brain_delegation.SUPERVISED, brain_delegation.AUTONOMOUS):
                node, _ = brain_delegation.create_decision(
                    graph, goal=goal, idea_ids=["idea"] if scope == brain_delegation.SCOPE_EXACT else [],
                    repo_root="/fixture", repository_identity="acme/widget", brain_epoch=1, actor="operator-brain",
                    scope_kind=scope, decision_mode=mode, protected_paths=True)
                add(f"delegation-{scope}-{mode}", dict(node.payload), bound_mission=False)
    batch = {"kind": brain_trust.GOAL_RATIFICATION_KIND, "repository_identity": "acme/widget",
             "action_classes": ["approve"], "effects": [{
                 "action_event_id": "event", "action_class": "approve", "mission_id": bound.id, "audit": True,
                 "terminal_state": "MERGED", "acceptance_signal": "passed"}]}
    add("goal-ratification", inline("agentos/brain_delegation.py:open_goal_ratification", {
        "batch": batch, "brain": agent}), bound_mission=False)
    action_event = SimpleNamespace(id="action-event", payload={
        **dict.fromkeys(event_keys), "status": "success", "trust_band": brain_trust.BAND_GRADUATING,
        "authorization_mode": "do_and_report", "eligibility": {"eligible": True}, "action": "retry_run",
        "target": {"mission_id": bound.id}})
    for window, scope in ((0, None), (900, {"repository_identity": "acme/widget", "action_class": "retry"})):
        recorder = SimpleNamespace(graph=RecordingGraph(), repo_root="/fixture", actor="operator-brain")
        with mock.patch.object(brain_delegation, "select_nodes", return_value=[]), \
                mock.patch.object(brain_delegation.policy_mod, "get_int", return_value=window), \
                mock.patch.object(brain_trust, "ratification_grant_scope", return_value=scope):
            brain_delegation._action_ratification(recorder, action_event)
        add(f"ratification-{bool(scope)}", recorder.graph.decisions()[0], bound_mission=False)
    maintenance = {"goal": SimpleNamespace(id="goal", digest="sha256:goal"), "BRAIN_EPOCH": BRAIN_EPOCH,
                   "brain": SimpleNamespace(repo_root="/fixture", _repository_identity=lambda: "acme/widget"),
                   "missions": [SimpleNamespace(id=bound.id, payload=mission(goal="Repair widget"))]}
    maintenance["payload"] = inline("agentos/brain_maintenance.py:owner_command", maintenance, local="payload")
    add("maintenance", inline("agentos/brain_maintenance.py:owner_command", {**maintenance, "details": "m: paths"}),
        bound_mission=False)
    offer = {"scope": {"action_class": "retry"}, "use_limit": 10, "expiry_seconds": 3600}
    add("grant-receipt", inline("agentos/brain_trust.py:_create_ratification_grant", {
        "offer": offer, "now": NOW, "expires_at": NOW, "decision": SimpleNamespace(id="card", digest="sha256:c",
        payload={}), "answer": SimpleNamespace(id="answer")}), bound_mission=False)
    recommendation = {"id": "sha256:recommendation", "repository_identity": "acme/widget", "action_class": "retry",
                      "evidence_ids": ["answer"], "reason": "2 owner rejections in the last 5 judgments."}
    for direction, change in (("tighter", {"effect": "revoke_remembered_rule", "delegation_id": "rule"}),
                              ("broader", {"effect": "remember_bounded_rule", "origin_decision_id": "card",
                                           "scope": offer["scope"], "use_limit": 10, "expiry_seconds": 3600})):
        add(f"recommendation-{direction}", inline("agentos/delegations.py:_open_decision", {
            "proposal": {**recommendation, "direction": direction}, "change": change, "actor": "brian"},
            omit=("approval_binding",)), bound_mission=False)
    add("pairing", inline("agentos/connector_devices.py:issue_pairing_challenge", {
        "identity": "device", "challenge": "{}", "expires_text": "2026-10-29T01:00:00.000Z"}), bound_mission=False)
    add("pairing-native", inline("agentos/storage/connector_pairing.py:issue", {
        "identity": "device", "challenge": "{}", "expires": "2026-10-29T01:00:00.000Z"}), bound_mission=False)
    for state in ("VERIFYING", "REVIEWING"):
        add(f"pipeline-{state}", delivery_cards.pipeline_payload(
            bound, {"state": state, "run_id": run.id}, episode="one", observed_at=0))
    for mode in ("merge", "recover"):
        add(f"recovery-{mode}", delivery_cards.recovery_payload(bound, run, record, mode=mode, live={}))
    for parked in (None, "RECOMPOSE_BLOCKED"):
        add(f"mismatch-{parked}", delivery_cards.mismatch_payload(
            bound, run, record, reviewed_head="c" * 40, observed_head="d" * 40, parked_state=parked))
    for action in ("retry_run", "retry_pipeline"):
        add(f"unpark-{action}", delivery_cards.unpark_payload(bound, {"blocked_reason": "fixes exhausted"}, action))
    finding = {"idea_id": "idea", "authority_sha": "a" * 40, "suggestion_key": "one",
               "evidence": [{"kind": "delivery", "pr": record.url}]}
    add("retirement", queue_groom_decisions.suggestion_payload(
        SimpleNamespace(id="idea", payload={"text": "Repair widget", "repository_root": "/fixture"}), finding,
        option_effects=decision_option_effects(["retire", "keep"]), observed_at=0), bound_mission=False)
    candidates = [{"idea_id": identity, "title": "Repair widget", "age": "2026-10-01", "evidence": finding["evidence"],
                   "match_type": "delivery", "outcome_fingerprint": identity, "proposed_retirement": "Delivered",
                   "authority_sha": "a" * 40} for identity in ("idea-1", "idea-2")]
    add("retirement-batch", queue_groom_decisions.batch_payload(
        "one", "/fixture", candidates, option_effects=decision_option_effects(["retire_all", "keep_all"]),
        observed_at=0), bound_mission=False)
    state_root = Path("/fixture-state")
    add("health-deploy", system_health.deploy_gate_card(state_root, "one", {
        "commit": "c" * 40, "failed_modules": ["packet"], "wedged_modules": [], "flake_rerun": False, "detail": "",
        "failed_at": 0}), bound_mission=False)
    add("health-heartbeat", system_health.heartbeat_card(state_root, "one", {"age_seconds": 60, "pid": 1}),
        bound_mission=False)
    for action in (None, {"name": "block_remedy.reoffer", "args": {"mission_id": bound.id},
                          "summary": "Offer the drafted remedy again as a fresh card."}):
        add(f"health-attention-{bool(action)}", system_health.attention_card(
            state_root, "one", {"recovery_action": action, "message": "Watchdog page"}), bound_mission=False)
    return fixtures


def fixture_variant(facts):
    return facts.get("kind"), tuple(facts["options"]) if "options" in facts else None


def project(facts, payload):
    """The real card projection and packet for one Decision, with database seams stubbed."""
    from agentos import brain_trust, service
    node = SimpleNamespace(id="decision", type="Decision", payload=facts, created_at=NOW.isoformat(),
                           provenance={"creator": "fixture"}, digest="sha256:decision")
    bound = SimpleNamespace(id="mission", type="Mission", payload=payload, digest="sha256:mission")
    nodes = {"decision": node, **({"mission": bound} if payload else {})}

    def neighbors(identity, *, edge_type, direction="out"):
        return ([(None, bound)] if payload and (identity, edge_type, direction) == ("decision", "decides", "out")
                else [])
    graph = SimpleNamespace(require=nodes.__getitem__, get=nodes.get, neighbors=neighbors)
    projection = service.MissionService.__new__(service.MissionService)
    projection.graph = graph
    projection._maybe_mission_row = mock.Mock(return_value=None)
    with mock.patch.object(service, "mission_usage", return_value=None), \
            mock.patch.object(brain_trust, "ratification_grants", return_value=[]):
        rows = projection._open_decisions([node])
        return (rows[0], decision_packet.build_packet(graph, rows[0], now=NOW)) if rows else (None, None)


def assert_risk_card(test, row, packet, kind, options):
    """Fail closed: a valid risk tier, a meaningful consequence and an effect for every option."""
    from agentos.routing import RISK_TIERS
    exempt = FIELD_EXEMPTIONS.get(kind, {})
    test.assertEqual(row["options"], list(options))
    tiers = {packet["risk"]["tier"], row.get("risk_tier")} - {None}
    if "risk_tier" in exempt:
        test.assertFalse(tiers, f"{kind}: stale risk_tier exemption")
    else:
        test.assertEqual(len(tiers), 1, f"{kind}: card and packet risk disagree or are missing")
        test.assertIn(next(iter(tiers)), RISK_TIERS)
    labels = {str(value).lower() for value in (row.get("option_labels") or {}).values()}
    consequence = packet["consequence"]["if_ignored"] or row.get("consequence_if_ignored")
    if "consequence" not in exempt:
        test.assertIsInstance(consequence, str, f"{kind}: no consequence if ignored")
        test.assertGreaterEqual(len(consequence.strip()), 10)
        test.assertNotIn(consequence.strip().lower(), labels | set(options))
    effects = packet["consequence"]["options"]
    if "option_effects" in exempt:
        return
    test.assertEqual(set(effects), set(options), f"{kind}: an offered option has no effect")
    for option in options:
        text = effects[option]
        test.assertIsInstance(text, str)
        test.assertGreaterEqual(len(text.split()), 6, f"{kind}/{option}: effect is not a description")
        test.assertNotIn(text.strip().rstrip(".").lower(), labels | {option, option.replace("_", " ")})
        test.assertFalse(text.startswith("Answers this decision with"), f"{kind}/{option}: generic effect")


def inventory_failures(frames, fixtures, *, sites=None, dynamic=None):
    """Every way the discovered writers and the inventory disagree."""
    sites = CREATION_SITES if sites is None else sites
    dynamic = DYNAMIC_WRITERS if dynamic is None else dynamic
    failures = [f"{site}: inventoried writer no longer exists" for site in (sites.keys() | dynamic.keys()) - frames.keys()]
    for site, frame in sorted(frames.items()):
        if site in dynamic:
            pin, reason = dynamic[site]
            if site in sites:
                failures.append(f"{site}: both dynamic and a creation site")
            if frame.digest != pin:
                failures.append(f"{site}: dynamic writer changed ({frame.digest}); re-audit what it forwards")
            if len(reason.split()) < 12:
                failures.append(f"{site}: dynamic writer reason is not specific")
            try:
                frame.decision_variants()
                failures.append(f"{site}: resolves statically; inventory its kinds instead")
            except Unresolved:
                pass
            continue
        if site not in sites:
            failures.append(f"{site}: Decision writer is not inventoried")
            continue
        try:
            found = frame.decision_variants()
        except Unresolved as error:
            failures.append(f"{site}: unresolved creation site: {error}")
            continue
        names = [name for name in fixtures if covers(sites[site], name)]
        covered = {fixture_variant(fixtures[name].facts) for name in names}
        unreachable = {variant for (where, variant) in UNREACHABLE if where == site}
        failures.extend(f"{site}: unreachable variant {variant} is not produced" for variant in unreachable - found)
        failures.extend(f"{site}: variant {variant} has no fixture"
                        for variant in sorted(found - covered - unreachable, key=str))
        failures.extend(f"{site}: fixture variant {variant} is not produced" for variant in sorted(covered - found, key=str))
    return failures


def production_writers():
    return {f"{path}:{name}": ProducerSource(f"{path}:{name}") for path in production_paths()
            for name, function in source_functions(path).items()
            if any(_decision_call(node) for node in own_nodes(function))}


def probe(text, module="agentos.block_remedy"):
    """A ProducerSource over a synthetic function, read with a real module's globals."""
    frame = ProducerSource.__new__(ProducerSource)
    frame.node = ast.parse(textwrap.dedent(text)).body[0]
    frame.path, frame.name, frame.site = "probe.py", frame.node.name, "probe.py:" + frame.node.name
    frame.module, frame.bindings, frame.entry, frame.shadow = importlib.import_module(module), {}, True, frozenset()
    return frame


class DecisionKindCoverageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = producer_fixtures()
        cls.writers = production_writers()

    def test_every_production_decision_writer_is_resolved_and_covered(self):
        self.assertEqual(inventory_failures(self.writers, self.fixtures), [])
        mapped = {name for entries in CREATION_SITES.values() for name in self.fixtures if covers(entries, name)}
        self.assertEqual(mapped, set(self.fixtures), "every fixture traces to a production writer")

    def test_harness_proposal_card_records_consent_without_claiming_a_mission_launch(self):
        fixture = self.fixtures["harness-safety"]
        self.assertIsNone(fixture.mission)
        row, packet = project(fixture.facts, fixture.mission)
        self.assertEqual(packet["risk"], {"tier": None, "source": None})
        effects = packet["consequence"]["options"]
        self.assertEqual(set(effects), {"approve", "reject"})
        self.assertEqual(effects, fixture.facts["option_effects"])
        self.assertIn("separate checked operation", effects["approve"])
        self.assertIn("cannot authorize adoption", effects["reject"])
        self.assertNotIn("mission", " ".join(effects.values()).lower())
        assert_risk_card(self, row, packet, fixture.facts["kind"], fixture.facts["options"])

    def test_callers_match_every_discovered_call_site(self):
        for site, callers in CALLERS.items():
            with self.subTest(site=site):
                self.assertEqual(discovered_callers(site), set(callers))

    def test_unresolved_option_inside_a_resolvable_list_fails(self):
        for options in ('["approve", extra]', '[*OPTIONS, extra]', '["approve"] if flag else ["approve", extra]',
                        '["approve", "reject"] + [extra]', '["approve"] if flag else list(extra)'):
            with self.subTest(options=options):
                frame = probe(f"""
                    def emit(graph, flag, extra):
                        graph.put_node("Decision", {{"kind": KIND, "options": {options}}})""")
                with self.assertRaises(Unresolved):
                    frame.strings(frame.decision_calls()[0].args[1].values[1])
                with self.assertRaises(Unresolved):
                    frame.decision_variants()
        frame = probe("""
            def emit(graph, options=None):
                if options is None:
                    options = ["approve"]
                graph.put_node("Decision", {"kind": KIND, "options": options})""")
        with self.assertRaises(Unresolved, msg="a conditionally replaced argument still reaches the card"):
            frame.decision_variants()
        frame = probe("""
            def emit(graph, flag):
                options = ["approve"]
                if flag:
                    options = [*options, "grant"]
                graph.put_node("Decision", {"kind": KIND, "options": options if flag else list(OPTIONS)})""")
        self.assertEqual(frame.decision_variants(), {
            ("block_remedy", ("approve",)), ("block_remedy", ("approve", "grant")),
            ("block_remedy", ("approve_remedy", "reject", "escalate"))})

    def test_inventory_rejects_new_writers_dynamic_kinds_and_option_variants(self):
        site = "agentos/brain.py:OperatorBrain._handle_dependency_unmet"
        cases = {"new writer": ("def emit(graph):\n graph.put_node('Decision', {'kind': 'x', 'options': ['y']})", {}),
                 "dynamic kind": ("def emit(graph, kind):\n graph.put_node('Decision', {'kind': kind, 'options': []})",
                                  {"probe.py:emit": ("dependency",)}),
                 "option variant": (
                     "def emit(graph, flag):\n graph.put_node('Decision', {'kind': 'operator_brain.dependency_blocked',"
                     " 'options': ['acknowledge', 'retry'] if flag else ['acknowledge']})",
                     {"probe.py:emit": ("dependency",)}),
                 "kind removed": ("def emit(graph):\n graph.put_node('Decision', {'options': ['acknowledge']})",
                                  {"probe.py:emit": ("dependency",)})}
        for label, (text, sites) in cases.items():
            with self.subTest(case=label):
                failures = inventory_failures({"probe.py:emit": probe(text)}, self.fixtures, sites=sites, dynamic={})
                self.assertTrue(failures)
        frames = dict(self.writers)
        frames.pop(site)
        self.assertIn(f"{site}: inventoried writer no longer exists", inventory_failures(frames, self.fixtures))
        changed = probe("def requeue(service):\n service.graph.put_node('Decision', dict(service.card))")
        failures = inventory_failures({"agentos/policy_requeue.py:requeue": changed}, self.fixtures, sites={})
        self.assertTrue(any("dynamic writer changed" in failure for failure in failures))

    def test_policy_requeue_is_a_pinned_dynamic_writer_not_the_planner_source(self):
        site = "agentos/policy_requeue.py:requeue"
        pin, reason = DYNAMIC_WRITERS[site]
        self.assertEqual(ProducerSource(site).digest, pin)
        self.assertIn("Inherits kind, options", reason)
        self.assertNotIn(site, CREATION_SITES)
        self.assertNotIn(site, CALLERS)
        with self.assertRaises(Unresolved):
            ProducerSource(site).decision_variants()

    def requeue(self, original):
        """Run the real policy re-queue against stubbed service seams."""
        from agentos import approval_binding, policy_requeue
        bound = SimpleNamespace(id="mission", type="Mission", payload=mission(goal="Repair widget"))
        card_node = SimpleNamespace(id="card", type="Decision", payload=original)
        # The copy is proposed by a new revision of the bound conversation.
        conversation = SimpleNamespace(id="conversation", type="Conversation", payload={"turns": []})
        service = SimpleNamespace(
            graph=RecordingGraph(bound, card_node, conversation), cancel=mock.Mock(), _absorb_planner_view=mock.Mock(),
            _maybe_mission_row=lambda identity: {"mission_id": identity, "state": "APPROVED", "run_id": None,
                                                  "conversation_id": "conversation", "decision_id": "card"},
            _delivery_approval=lambda identity, payload: SimpleNamespace(
                payload={approval_binding.BINDING_FIELD: {"policy_digest": "sha256:old-policy"}}))
        version = {"digest": "sha256:new-policy", "event_id": "policy-event"}
        with mock.patch.object(policy_requeue.policy_mod, "version", return_value=version):
            self.assertEqual(len(policy_requeue.requeue(service, ["mission"], policy_key="autonomy.x", actor="brian")), 1)
        written = service.graph.decisions()
        self.assertEqual(len(written), 1)
        return written[0], bound.payload

    def test_requeued_card_inherits_kind_and_options_and_replaces_why_now_and_binding(self):
        from agentos.approval_binding import BINDING_FIELD
        for name in ("approval", "rerouted-approval"):
            with self.subTest(original=name):
                original = copy.deepcopy(self.fixtures[name].facts)
                # Approval writers record no kind; a stamped kind proves the copy carries whatever kind it has.
                original["kind"] = "inherited_probe_kind" if name == "rerouted-approval" else original.get("kind")
                requeued, payload = self.requeue(original)
                self.assertEqual((requeued.get("kind"), requeued["options"]), (original.get("kind"), original["options"]))
                self.assertNotEqual(requeued["why_now"], original["why_now"])
                self.assertIn("autonomy.x", requeued["why_now"])
                self.assertEqual(requeued[BINDING_FIELD]["action_digest"], mission_digest(payload))
                self.assertEqual(requeued[BINDING_FIELD]["policy_digest"], "sha256:new-policy")
                self.assertNotEqual(requeued[BINDING_FIELD], original.get(BINDING_FIELD))
                unchanged = {key for key in original if key not in {"why_now", BINDING_FIELD}}
                self.assertEqual({key: requeued[key] for key in unchanged}, {key: original[key] for key in unchanged})
        requeued, payload = self.requeue(copy.deepcopy(self.fixtures["approval"].facts))
        row, packet = project(requeued, payload)
        assert_risk_card(self, row, packet, requeued.get("kind"), requeued["options"])

    def test_cards_and_packets_cover_every_kind_variant_and_option_effect(self):
        kinds = set()
        for name, fixture in sorted(self.fixtures.items()):
            kind, options = fixture_variant(fixture.facts)
            with self.subTest(fixture=name, kind=kind):
                row, packet = project(fixture.facts, fixture.mission)
                kinds.add(kind)
                if not options:
                    self.assertIsNone(row, "a Decision without options is history, not a card")
                    self.assertEqual(set(FIELD_EXEMPTIONS[kind]), EXEMPTABLE_FIELDS)
                    continue
                assert_risk_card(self, row, packet, kind, options)
                self.assertEqual(packet["kind"], kind)
                recorded = fixture.facts.get("option_effects") or {}
                for option in options:
                    if option in recorded:
                        self.assertEqual(packet["consequence"]["options"][option], recorded[option])
                    else:
                        self.assertIn(EFFECT_CUES[kind][option], packet["consequence"]["options"][option])
        self.assertEqual(set(FIELD_EXEMPTIONS) - kinds, set(), "an exemption names no produced kind")

    def test_exemptions_name_kind_fields_and_a_specific_reason(self):
        reasons = [reason for fields in FIELD_EXEMPTIONS.values() for reason in fields.values()]
        self.assertEqual(len(set(reasons)), len(reasons), "each exemption gives its own reason")
        for kind, fields in FIELD_EXEMPTIONS.items():
            with self.subTest(kind=kind):
                self.assertIsInstance(kind, str)
                self.assertTrue(fields)
                self.assertLessEqual(set(fields), EXEMPTABLE_FIELDS)
                for reason in fields.values():
                    self.assertGreaterEqual(len(reason.split()), 10)

    def test_missing_fields_labels_and_uncovered_options_fail(self):
        facts, payload = self.fixtures["approval"]
        row, packet = project(facts, payload)
        assert_risk_card(self, row, packet, None, facts["options"])
        breaks = {
            "risk tier": lambda row, packet: packet["risk"].update(tier=None),
            "urgency as risk": lambda row, packet: packet["risk"].update(tier="NEEDS-YOU"),
            "consequence": lambda row, packet: (packet["consequence"].update(if_ignored=None),
                                                row.update(consequence_if_ignored=None)),
            "missing effect": lambda row, packet: packet["consequence"]["options"].pop("approve"),
            "uncovered option": lambda row, packet: row["options"].append("new_action"),
            "label as effect": lambda row, packet: packet["consequence"]["options"].update(discard="Discard"),
            "generic effect": lambda row, packet: packet["consequence"]["options"].update(
                discard="Answers this decision with “discard” right now."),
        }
        for label, damage in breaks.items():
            with self.subTest(damage=label):
                broken_row, broken = copy.deepcopy((row, packet))
                damage(broken_row, broken)
                expected = broken_row["options"]
                with self.assertRaises(AssertionError):
                    assert_risk_card(self, broken_row, broken, None, expected)
        unknown = decision_packet.packet({"kind": "new_kind", "options": ["new_action"]}, None, now=NOW)
        self.assertEqual(unknown["consequence"]["options"], {}, "an unknown effect is never its label")

    def test_risk_is_mission_classification_never_notification_urgency(self):
        from agentos.routing import evidence_risk_tier
        facts = self.fixtures["approval"].facts
        for payload in (mission(writable_paths=["tests/test_widget.py"]), mission(writable_paths=["src/widget.py"]),
                        mission(repository={"slug": "btmerr/agent-os-v1"}, writable_paths=["agentos/service.py"])):
            expected = evidence_risk_tier(payload["repository"], payload["writable_paths"])
            for urgency in ("FYI", "NEEDS-YOU", "BLOCKED"):
                with self.subTest(paths=payload["writable_paths"], urgency=urgency):
                    _, packet = project({**facts, "tier": urgency, "notification_tier": urgency}, payload)
                    self.assertEqual(packet["risk"], {"tier": expected, "source": "mission_scope"})
        routed = mission(routing={"risk_tier": "low"})
        self.assertEqual(project(facts, routed)[1]["risk"], {"tier": "low", "source": "mission_routing"})
        for tier, source in (("high", "evidence_pack"), ("URGENT", "mission_routing")):
            _, packet = project({**facts, "evidence_pack": {"risk_tier": tier}}, routed)
            self.assertEqual(packet["risk"], {"tier": tier if source == "evidence_pack" else "low", "source": source})
        self.assertEqual(project(self.fixtures["dependency"].facts, None)[1]["risk"], {"tier": None, "source": None})


if __name__ == "__main__":
    unittest.main()



if __name__ == "__main__":
    unittest.main()
