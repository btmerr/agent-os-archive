"""The delegations view: every authority in force, its scope, expiry, uses
and the owner route that withdraws it; learned trust listed apart."""

from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest
from unittest import mock
from urllib.parse import urlsplit

from agentos import brain_autopilot, brain_delegation, brain_trust, delegations, workflow_profiles
from agentos import policy as policy_mod, server as server_module
from agentos.brain import BRAIN_EPOCH
from tests import test_brain_trust as trust_tests
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

ROUTES = ("/api/v1/delegations", server_module._AUTH_BROWSER), (
    server_module.AGENT_API_PREFIX + "/delegations", server_module._AUTH_AGENT)
AUTHORITY_ROUTES = ("/api/v1/builds/{}/authority", server_module._AUTH_BROWSER), (
    server_module.AGENT_API_PREFIX + "/builds/{}/authority", server_module._AUTH_AGENT)
KINDS = {delegations.KIND_AUTOPILOT, delegations.KIND_DECISION_MODE, delegations.KIND_MERGE_GRANT,
         delegations.KIND_RULE, delegations.KIND_GOAL}
ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "agentos/web"
_PAUSE = {"method": "POST", "route": delegations.BRAIN_MESSAGE_ROUTE,
          "body": {"message": "/pause", "agent_role": "operator"}}
# One delegation of each kind for the --preview server used in manual review.
PREVIEW_LISTING = {
    "delegations": [
        {"kind": delegations.KIND_AUTOPILOT, "id": "01PREVIEWAUTOPILOT", "expires_at": None, "uses": 4,
         "scope": {"goal_id": "01PREVIEWGOAL", "goal_status": "active", "repo_root": "/srv/owner/repo",
                   "repository_identity": "/srv/owner/repo", "scope_kind": "repository_owner_queued",
                   "action_classes": ["plan_queued", "retry"], "protected_paths": False,
                   "decision_mode": "autonomous"}, "revoke": _PAUSE},
        {"kind": delegations.KIND_DECISION_MODE, "id": "brain.decision_mode", "expires_at": None, "uses": 4,
         "scope": {"policy_key": "brain.decision_mode", "mode": "autonomous"},
         "revoke": {"method": "POST", "route": "/api/v1/policy/brain.decision_mode",
                    "body": {"value": "manual"}}},
        {"kind": delegations.KIND_MERGE_GRANT, "id": delegations.MERGE_DELEGATION_ID, "expires_at": None,
         "uses": 2, "scope": {"label": "owner repos", "repos": ["owner/repo"], "granted_by": "owner",
                              "granted_at": "2026-11-01T09:00:00Z"},
         "revoke": {"method": "POST", "route": delegations.MERGE_DELEGATION_ROUTE, "body": {"active": False}}},
        {"kind": delegations.KIND_RULE, "id": "01PREVIEWRULE", "expires_at": "2026-12-01T09:00:00Z",
         "uses": 3, "use_limit": 10,
         "scope": {"action_class": "retry", "repo_root": "/srv/owner/repo",
                   "repository_identity": "/srv/owner/repo", "trust_band": "graduating"},
         "revoke": {"method": "POST", "route": "/api/v1/brain/ratification-grants/01PREVIEWRULE/revoke",
                    "body": {}}},
        {"kind": delegations.KIND_GOAL, "id": "01PREVIEWGOAL", "expires_at": None, "uses": 4,
         "scope": {"repo_root": "/srv/owner/repo", "statement": brain_autopilot.AUTOPILOT_STATEMENT,
                   "scope_kind": "repository_owner_queued", "status": "active"}, "revoke": _PAUSE},
    ],
    "learned_guidance": [
        {"repository_identity": "/srv/owner/repo", "action_class": "deploy_adjacent",
         "required_ratifications": 3, "consecutive_ratifications": 2,
         "ratification_progress": "2/3 ratifications", "graduated": False,
         "ratification_ids": [], "last_reversal_id": None, "grants_authority": False},
    ],
}


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class DelegationsViewTest(NativeGraphCase):
    # The real approve-and-remember fixture: an owner "grant" answer on a
    # ratification card creates the rule exactly as production does.
    provenance = trust_tests.BrainTrustLedgerTest.provenance
    goal = trust_tests.RatificationGrantTest.goal
    action = trust_tests.RatificationGrantTest.action
    card = trust_tests.RatificationGrantTest.card
    answer = trust_tests.RatificationGrantTest.answer
    grant_for = trust_tests.RatificationGrantTest.grant_for
    make_grant = trust_tests.RatificationGrantTest.make_grant

    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.identity = str(self.repo.resolve())
        self.service = self.make_service()
        self.settings = {"github.automerge": True, "brain.decision_mode": "autonomous"}
        for name in ("get_bool", "get_enum"):
            real = getattr(policy_mod, name)
            patcher = mock.patch.object(policy_mod, name, side_effect=lambda key, real=real: (
                self.settings[key] if key in self.settings else real(key)))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.rule_goal, _, self.rule = self.make_grant()
        self.brain_goal = self.graph.put_node("Memory", {
            "statement": brain_autopilot.AUTOPILOT_STATEMENT, "scope": {"repo_root": self.identity},
            "tags": ["operator-brain", "standing-intent", f"brain-epoch-{BRAIN_EPOCH}",
                     brain_autopilot.SCOPE_TAG]}, {"creator": brain_trust.OPERATOR_ACTOR})
        self.autopilot, _ = brain_delegation.create_decision(
            self.graph, goal=self.brain_goal, idea_ids=[], repo_root=self.identity,
            repository_identity=self.identity, brain_epoch=BRAIN_EPOCH,
            actor=brain_trust.OPERATOR_ACTOR, scope_kind=brain_delegation.SCOPE_REPOSITORY,
            decision_mode=brain_delegation.AUTONOMOUS)
        owner = self.graph.put_node("Answer", {"choice": "authorize", "approver": "brian"},
                                    {"creator": "brian", "channel": "browser"})
        self.graph.put_edge(owner.id, self.autopilot.id, "answers")
        self.graph.put_node("Event", {
            "kind": brain_trust.ACTION_EVENT_KIND, "status": "success",
            "standing_intent_id": self.brain_goal.id,
            "authorization_mode": brain_delegation.AUTHORIZATION_MODE,
            "goal_delegation": {"decision_id": self.autopilot.id, "goal_id": self.brain_goal.id}},
            {"creator": brain_trust.OPERATOR_ACTOR})
        grant = self.grant = self.service.merge_grants.set(
            active=True, scope="owner repos", granted_by="brian", repos=["owner/repo"])
        self.graph.put_node("Receipt", {
            "effect": "merge", "run": "run-1", "sha": "a" * 40,
            "delegated_by": self.service.merge_grants.attribution(grant)}, {"creator": "agentos"})
        self.graph.put_node("Decision", {
            "kind": brain_trust.AUTHORIZATION_KIND, "trust_band": brain_trust.BAND_GRADUATING,
            "repository_identity": self.identity, "action_class": "retry"},
            {"creator": brain_trust.OPERATOR_ACTOR})

    def get(self, path, auth, status=200):
        request = trust_tests._RouteRequest("GET", path)
        self.assertTrue(server_module._dispatch_get_route(request, self.service, urlsplit(path), auth))
        self.assertEqual(request.status, status, request.payload)
        return request.payload

    def rows(self):
        return {row["kind"]: row for row in delegations.listing(self.service)["delegations"]}

    def revoke(self, row):
        revoke = row["revoke"]
        request = trust_tests._RouteRequest(revoke["method"], revoke["route"], body=revoke["body"])
        request._native_browser_actor = "brian"
        self.assertTrue(server_module._dispatch_post_route(
            request, self.service, urlsplit(revoke["route"]), server_module._AUTH_BROWSER))
        self.assertEqual(request.status, 200, request.payload)

    def test_both_routes_list_one_row_per_kind_with_scope_expiry_uses_and_revoke(self):
        browser, agent = (self.get(path, auth) for path, auth in ROUTES)
        self.assertEqual(browser, agent)
        rows = browser["delegations"]
        self.assertEqual(sorted(row["kind"] for row in rows), sorted(KINDS))
        for row in rows:
            with self.subTest(kind=row["kind"]):
                self.assertLessEqual({"kind", "id", "scope", "expires_at", "uses", "revoke"}, set(row))
                self.assertIsInstance(row["scope"], dict)
                self.assertIsInstance(row["uses"], int)
                self.assertEqual(set(row["revoke"]), {"method", "route", "body"})
                self.assertEqual(row["revoke"]["method"], "POST")
                self.assertTrue(any(
                    method == "POST" and auth == server_module._AUTH_BROWSER
                    and server_module._match_route_pattern(pattern, row["revoke"]["route"])[0]
                    for method, pattern, _handler, auth in server_module._POST_ROUTES))
        by_kind = {row["kind"]: row for row in rows}
        rule = by_kind[delegations.KIND_RULE]
        self.assertEqual(rule["id"], self.rule.id)
        self.assertEqual((rule["expires_at"], rule["use_limit"], rule["uses"]),
                         (self.rule.payload["expires_at"], self.rule.payload["use_limit"], 0))
        self.assertEqual(rule["revoke"]["route"], f"/api/v1/brain/ratification-grants/{self.rule.id}/revoke")
        for kind in KINDS - {delegations.KIND_RULE}:
            self.assertIsNone(by_kind[kind]["expires_at"])
            self.assertNotIn("use_limit", by_kind[kind])
        autopilot = by_kind[delegations.KIND_AUTOPILOT]
        self.assertEqual((autopilot["id"], autopilot["uses"]), (self.autopilot.id, 1))
        self.assertEqual(autopilot["scope"]["decision_mode"], brain_delegation.AUTONOMOUS)
        self.assertEqual(by_kind[delegations.KIND_GOAL]["id"], self.brain_goal.id)
        self.assertEqual(by_kind[delegations.KIND_GOAL]["uses"], 1)
        for kind in (delegations.KIND_AUTOPILOT, delegations.KIND_GOAL):
            self.assertEqual(by_kind[kind]["revoke"]["body"], {"message": "/pause", "agent_role": "operator"})
        self.assertEqual(by_kind[delegations.KIND_MERGE_GRANT]["scope"]["repos"], ["owner/repo"])
        self.assertEqual(by_kind[delegations.KIND_MERGE_GRANT]["uses"], 1)
        self.assertEqual(by_kind[delegations.KIND_MERGE_GRANT]["revoke"]["body"], {"active": False})
        self.assertEqual(by_kind[delegations.KIND_DECISION_MODE]["revoke"],
                         {"method": "POST", "route": "/api/v1/policy/brain.decision_mode",
                          "body": {"value": "manual"}})

    def test_learned_guidance_grants_no_authority_and_is_never_a_delegation(self):
        listing = self.get(*ROUTES[1])
        [guidance] = listing["learned_guidance"]
        self.assertIs(guidance["grants_authority"], False)
        self.assertEqual((guidance["repository_identity"], guidance["action_class"]), (self.identity, "retry"))
        self.assertIn("ratification_progress", guidance)
        self.assertNotIn("guidance", {row["kind"] for row in listing["delegations"]})
        self.assertTrue(all("grants_authority" not in row for row in listing["delegations"]))

    def test_revoked_rule_and_revoked_merge_grant_leave_no_row(self):
        rows = self.rows()
        self.revoke(rows[delegations.KIND_RULE])
        self.revoke(rows[delegations.KIND_MERGE_GRANT])
        self.assertEqual(set(self.rows()), KINDS - {delegations.KIND_RULE, delegations.KIND_MERGE_GRANT})

    def test_automerge_off_and_manual_mode_leave_no_row(self):
        self.settings.update({"github.automerge": False, "brain.decision_mode": "manual"})
        self.assertEqual(set(self.rows()), KINDS - {delegations.KIND_MERGE_GRANT, delegations.KIND_DECISION_MODE})

    def lifecycle(self, action):
        self.graph.put_node("Event", {
            "kind": delegations.GOAL_LIFECYCLE_KIND, "goal_id": self.brain_goal.id, "action": action,
            "repo_root": self.identity, "brain_epoch": BRAIN_EPOCH, "agent_role": "operator"},
            {"creator": brain_trust.OPERATOR_ACTOR})

    def test_paused_goal_stays_listed_and_completed_goal_leaves_no_row(self):
        self.lifecycle("pause")
        rows = self.rows()
        self.assertEqual(rows[delegations.KIND_GOAL]["scope"]["status"], "paused")
        self.assertEqual(rows[delegations.KIND_AUTOPILOT]["revoke"]["body"]["message"], "/complete")
        self.lifecycle("complete")
        self.assertEqual(set(self.rows()), KINDS - {delegations.KIND_GOAL, delegations.KIND_AUTOPILOT})

    def test_rejected_or_superseded_goal_grant_is_not_listed(self):
        rejected = self.graph.put_node("Answer", {"choice": "reject", "approver": "brian"}, {"creator": "brian"})
        self.graph.put_edge(rejected.id, self.autopilot.id, "answers")
        self.assertNotIn(delegations.KIND_AUTOPILOT, self.rows())
        newer = self.graph.put_node("Memory", {**self.brain_goal.payload, "statement": "Newer goal."},
                                    {"creator": brain_trust.OPERATOR_ACTOR})
        self.graph.put_edge(newer.id, self.brain_goal.id, "supersedes")
        self.assertEqual(self.rows()[delegations.KIND_GOAL]["id"], newer.id)

    def test_delegations_screen_renders_and_revokes_the_listed_rows(self):
        payload = self.root / "delegations-screen.json"
        payload.write_text(json.dumps(delegations.listing(self.service)))
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node.js is required for the Delegations screen proof")
        script = Path(__file__).with_name("test_delegations.mjs")
        proof = subprocess.run([node, "--test", str(script)], capture_output=True, text=True, timeout=60,
                               env={**os.environ, "DELEGATIONS_SCREEN_PAYLOAD": str(payload)})
        self.assertEqual(proof.returncode, 0, proof.stdout + proof.stderr)


    def build(self, *, slug="owner/repo", paths=("docs/fixture.md",)):
        mission = self.graph.put_node("Mission", {
            "goal": "fixture build", "repository": {"root": self.identity, "slug": slug},
            "writable_paths": list(paths)}, {"creator": "fixture-owner-spec"})
        run = self.graph.put_node("Run", {"mission": mission.id}, {"creator": "agentos"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        return mission, run

    def deliver(self, run, head="b" * 40):
        pr = self.graph.put_node("PullRequest", {
            "number": 7, "url": "https://github.com/owner/repo/pull/7", "repository": "owner/repo",
            "head_commit": head}, {"creator": "agentos"})
        self.graph.put_edge(run.id, pr.id, "delivered_as")

    def review(self, run, head="b" * 40):
        review = self.graph.put_node("Review", {"approve": True, "head_commit": head, "blockers": []},
                                     {"creator": "agentos"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")

    def brain_action(self, mission, **payload):
        return self.graph.put_node("Event", {
            "kind": brain_trust.ACTION_EVENT_KIND, "action": "approve",
            "target": {"mission_id": mission.id}, **payload}, {"creator": brain_trust.OPERATOR_ACTOR})

    def authority(self, mission_id):
        return delegations.explain_authority(self.service, mission_id)

    def merge_effects(self, mission_id):
        return [effect for effect in self.authority(mission_id)["effects"] if effect["effect"] == "merge"]

    def constraint_codes(self, mission_id):
        return {effect["basis"]["id"] for effect in self.merge_effects(mission_id)
                if effect["verdict"] == "held" and effect["basis"]["kind"] == delegations.BASIS_CONSTRAINT}

    def test_grant_merged_build_cites_the_repository_merge_grant_on_both_routes(self):
        mission, run = self.build()
        self.deliver(run)
        receipt = self.graph.put_node("Receipt", {
            "effect": "merge", "run": run.id, "sha": "c" * 40,
            "delegated_by": self.service.merge_grants.attribution(self.grant)}, {"creator": "agentos"})
        browser, agent = (self.get(path.format(mission.id), auth) for path, auth in AUTHORITY_ROUTES)
        self.assertEqual(browser, agent)
        self.assertEqual(browser["mission_id"], mission.id)
        [merge] = [effect for effect in browser["effects"] if effect["effect"] == "merge"]
        self.assertEqual(merge["verdict"], "allowed")
        basis = merge["basis"]
        self.assertEqual((basis["kind"], basis["id"]), (delegations.BASIS_MERGE_GRANT, self.grant["record"]))
        detail = basis["detail"]
        self.assertEqual((detail["granted_by"], detail["repository"], detail["repos"]),
                         ("brian", "owner/repo", ["owner/repo"]))
        self.assertEqual((detail["receipt_id"], detail["commit"]), (receipt.id, "c" * 40))

    def test_explicit_owner_merge_cites_the_owner_answer(self):
        mission, run = self.build()
        card = self.graph.put_node("Decision", {"kind": "delivery_recovery"}, {"creator": "agentos"})
        self.graph.put_edge(card.id, mission.id, "decides")
        answer = self.graph.put_node("Answer", {"choice": "merge", "approver": "brian"}, {"creator": "brian"})
        self.graph.put_edge(answer.id, card.id, "answers")
        self.graph.put_node("Receipt", {"effect": "merge", "run": run.id, "sha": "d" * 40,
                                        "delegated_by": "brian"}, {"creator": "agentos"})
        [merge] = self.merge_effects(mission.id)
        self.assertEqual((merge["verdict"], merge["basis"]["kind"], merge["basis"]["id"]),
                         ("allowed", delegations.BASIS_OWNER_ANSWER, answer.id))

    def test_guarded_build_without_binding_review_at_delivered_head_is_held_by_guarded_path(self):
        mission, run = self.build(paths=("AGENTS.md", "docs/fixture.md"))
        self.deliver(run)
        self.review(run, head="e" * 40)  # an approval for an older head does not count
        [merge] = self.merge_effects(mission.id)
        self.assertEqual((merge["verdict"], merge["basis"]["kind"]), ("held", delegations.BASIS_GUARDED))
        self.assertEqual(merge["basis"]["detail"]["paths"], ["AGENTS.md"])
        self.assertEqual(merge["basis"]["detail"]["delivered_head"], "b" * 40)
        self.review(run)
        [merge] = self.merge_effects(mission.id)
        self.assertEqual((merge["verdict"], merge["basis"]["kind"], merge["basis"]["id"]),
                         ("pending", delegations.BASIS_MERGE_GRANT, self.grant["record"]))

    def test_hard_constraints_hold_the_merge_with_their_codes(self):
        mission, run = self.build()
        self.deliver(run)
        self.review(run)
        self.assertEqual(self.constraint_codes(mission.id), set())
        self.settings["github.automerge"] = False
        self.assertEqual(self.constraint_codes(mission.id), {"automerge_disabled"})
        self.settings["github.automerge"] = True
        foreign, _ = self.build(slug="other/repo")
        [scope] = self.merge_effects(foreign.id)
        self.assertEqual((scope["basis"]["id"], scope["basis"]["detail"]["code"]), ("grant_scope", "grant_scope"))
        self.assertEqual((scope["basis"]["detail"]["repository"], scope["basis"]["detail"]["grant_repos"]),
                         ("other/repo", ["owner/repo"]))
        card = self.graph.put_node("Decision", {"kind": "approval"}, {"creator": "agentos"})
        self.graph.put_edge(card.id, mission.id, "decides")
        approval = self.graph.put_node("Answer", {
            "choice": "approve", "approver": "brian", "workflow_mode": workflow_profiles.HIGH_ASSURANCE,
            "workflow_profile": workflow_profiles.profile(workflow_profiles.HIGH_ASSURANCE).binding()},
            {"creator": "brian"})
        self.graph.put_edge(approval.id, card.id, "answers")
        [lane] = self.merge_effects(mission.id)
        self.assertEqual((lane["verdict"], lane["basis"]["kind"], lane["basis"]["id"]),
                         ("held", delegations.BASIS_CONSTRAINT, "automatic_merge_not_allowed"))
        self.assertEqual((lane["basis"]["detail"]["workflow_mode"], lane["basis"]["detail"]["approval_answer_id"]),
                         (workflow_profiles.HIGH_ASSURANCE, approval.id))

    def test_brain_actions_name_the_autopilot_grant_the_rule_or_the_enforcement_floor(self):
        mission, _ = self.build()
        delegated = self.brain_action(
            mission, status="success", authorization_mode=brain_delegation.AUTHORIZATION_MODE,
            goal_delegation={"decision_id": self.autopilot.id, "goal_id": self.brain_goal.id})
        denied = self.brain_action(mission, status="denied", report="Enforcement-core edits are outside",
                                   eligibility={"reason": "enforcement_core_edit_denied",
                                                "enforcement_paths": ["agentos/policy.py"]})
        actions = {effect["event_id"]: effect for effect in self.authority(mission.id)["effects"]
                   if effect["effect"] == "brain_action"}
        self.assertEqual(set(actions), {delegated.id, denied.id})
        self.assertEqual((actions[delegated.id]["verdict"], actions[delegated.id]["basis"]["kind"],
                          actions[delegated.id]["basis"]["id"]),
                         ("allowed", delegations.BASIS_AUTOPILOT, self.autopilot.id))
        floor = actions[denied.id]
        self.assertEqual((floor["verdict"], floor["basis"]["kind"], floor["basis"]["id"]),
                         ("held", delegations.BASIS_CONSTRAINT, "enforcement_floor"))
        self.assertEqual(floor["basis"]["detail"]["paths"], ["agentos/policy.py"])
        ruled = self.action(goal=self.rule_goal)
        self.card(ruled)
        brain_trust.reconcile_ratification_grants(self.graph)
        [effect] = [effect for effect in self.authority(ruled.payload["mission_id"])["effects"]
                    if effect["effect"] == "brain_action"]
        self.assertEqual((effect["verdict"], effect["basis"]["kind"], effect["basis"]["id"]),
                         ("allowed", delegations.BASIS_RULE, self.rule.id))
        origin = self.graph.require(self.rule.payload["origin_action_event_id"])
        [owner] = [effect for effect in self.authority(origin.payload["mission_id"])["effects"]
                   if effect["effect"] == "brain_action"]
        self.assertEqual((owner["verdict"], owner["basis"]["kind"], owner["basis"]["detail"]["choice"]),
                         ("allowed", delegations.BASIS_OWNER_ANSWER, "grant"))

    def test_reading_authority_writes_nothing_and_unknown_build_is_not_found(self):
        mission, run = self.build(paths=("AGENTS.md",))
        self.deliver(run)
        self.brain_action(mission, status="denied", eligibility={"enforcement_paths": ["agentos/policy.py"]})
        grant_file = (self.service.state_root / "merge_delegation.json").read_bytes()
        policy_version = policy_mod.version()
        refuse = mock.Mock(side_effect=AssertionError("the authority view wrote"))
        with mock.patch.object(self.graph, "put_node", refuse), mock.patch.object(self.graph, "put_edge", refuse), \
                mock.patch.object(policy_mod, "set_value", refuse):
            for path, auth in AUTHORITY_ROUTES:
                self.assertTrue(self.get(path.format(mission.id), auth)["effects"])
                missing = self.get(path.format("01UNKNOWNBUILD"), auth, status=404)
                self.assertEqual(missing["error"], "build.not_found")
            self.get(AUTHORITY_ROUTES[1][0].format(self.brain_goal.id), AUTHORITY_ROUTES[1][1], status=404)
        refuse.assert_not_called()
        self.assertEqual((self.service.state_root / "merge_delegation.json").read_bytes(), grant_file)
        self.assertEqual(policy_mod.version(), policy_version)


class DelegationsScreenWiringTest(unittest.TestCase):
    def test_both_work_navigations_link_and_work_js_routes_without_fetching(self):
        html = (WEB / "work.html").read_text()
        navs = re.findall(r'<nav class="(wide|compact)-nav"[^>]*>(.*?)</nav>', html, re.S)
        self.assertEqual([name for name, _ in navs], ["wide", "compact"])
        for name, nav in navs:
            self.assertIn('<a data-settings-nav="delegations" href="#/delegations">', nav, name)
        work = (WEB / "work.js").read_text()
        self.assertIn('import { loadDelegations } from "./work-delegations.js";', work)
        branch = work[work.index('location.hash === "#/delegations"'):]
        branch = branch[:branch.index("} else if")]
        self.assertIn('setActiveNav("delegations")', branch)
        self.assertIn("loadDelegations(main, () => expectedRouteVersion === routeVersion", branch)
        self.assertIn("csrf: csrfToken", branch)
        self.assertNotIn("fetch(", work)

    def test_preview_listing_has_one_row_of_each_kind_in_the_listing_shape(self):
        rows = PREVIEW_LISTING["delegations"]
        self.assertEqual(sorted(row["kind"] for row in rows), sorted(KINDS))
        for row in rows:
            self.assertLessEqual({"kind", "id", "scope", "expires_at", "uses", "revoke"}, set(row))
            self.assertEqual(set(row["revoke"]), {"method", "route", "body"})
        self.assertIs(PREVIEW_LISTING["learned_guidance"][0]["grants_authority"], False)


class _PreviewHandler(SimpleHTTPRequestHandler):
    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/api/v1/delegations":
            self._json(200, PREVIEW_LISTING)
        elif path.startswith("/api/"):
            self._json(404, {"error": "preview.unavailable"})
        else:
            super().do_GET()

    def _json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def preview(port: int) -> None:
    """Serve agentos/web with the fixed one-of-each-kind delegations listing."""
    server = ThreadingHTTPServer(("127.0.0.1", port), partial(_PreviewHandler, directory=str(WEB)))
    with server:
        server.serve_forever()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--preview":
        preview(int(sys.argv[2]))
    else:
        unittest.main()
