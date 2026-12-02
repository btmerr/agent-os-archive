"""Read-only policy suggestions from owner judgments on the native project graph."""

from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import urlsplit

from agentos import brain_delegation, brain_trust, delegations, policy, server
from agentos.errors import ServiceError
from agentos.ids import content_digest
from tests import test_brain_trust as trust_tests
from tests import test_delegations as delegation_tests
from tests.native_case import refuse_sqlite_graph

PREPARE = "/api/v1/delegations/recommendations/{}/prepare"


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class _Request(trust_tests._RouteRequest):
    # Answer routes wake the Brain after recording; no runtime runs here.
    route_deps = SimpleNamespace(brain_runtime=None, ts_identity=None)


class RecommendationFixture(unittest.TestCase):
    """The real owner-consent fixture and recommendation card helpers; it
    holds no tests, so other modules may reuse it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The native fixture opens its database once per class.
        delegation_tests.DelegationsViewTest.setUpClass()
        cls.addClassCleanup(delegation_tests.DelegationsViewTest.tearDownClass)

    def setUp(self):
        # Reuse the real owner-consent fixture without inheriting its tests.
        self.fixture = delegation_tests.DelegationsViewTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.graph = self.fixture.graph
        self.service = self.fixture.service
        self.identity = self.fixture.identity

    def judgment(self, choice, *, action_class="retry", repository=None,
                 creator="brian", channel="browser"):
        trust = self.fixture.provenance(repo=repository, action_class=action_class)
        action = {"action": "retry_run", "target": {"mission_id": "fixture"}, **trust}
        decision = self.graph.put_node("Decision", {
            "kind": brain_trust.AUTHORIZATION_KIND, **action},
            {"creator": brain_trust.OPERATOR_ACTOR})
        answer = self.graph.put_node("Answer", {"choice": choice},
                                     {"creator": creator, "channel": channel})
        self.graph.put_edge(answer.id, decision.id, "answers")
        if choice == "authorize":
            event = self.graph.put_node("Event", {
                "kind": brain_trust.ACTION_EVENT_KIND, "authorization_id": decision.id,
                "status": "success", **action}, {"creator": brain_trust.OPERATOR_ACTOR})
            return event.id
        return answer.id

    def authority_state(self):
        recent = self.graph.recent(limit=1000)
        self.assertLess(len(recent), 1000, "the node snapshot must hold every node")
        nodes = sorted((node.id, node.digest) for node in recent)
        rules = brain_trust.ratification_grants(self.graph)
        return {"nodes": nodes, "policy": policy.version(), "rules": rules,
                "merge_grant": self.service.merge_grants.current()}

    def policy_state(self):
        """Every authority in force, without the graph nodes a card adds."""
        state = self.authority_state()
        del state["nodes"]
        return {**state, "delegations": delegations.listing(self.service)["delegations"]}

    def post(self, path, body, *, actor="brian", owner=True, principal=None, auth=server._AUTH_BROWSER):
        request = _Request("POST", path, body=body, actor=actor)
        request.path = path
        request._native_browser_actor, request._native_browser_owner = actor, owner
        request._post_ctx.principal = principal
        self.assertTrue(server._dispatch_post_route(request, self.service, urlsplit(path), auth))
        return request

    def prepare(self, proposal, **kwargs):
        request = self.post(PREPARE.format(proposal["id"]), {"recommendation": proposal}, **kwargs)
        return request.status, request.payload

    def answer(self, decision_id, choice="accept", *, agent=False, body=None, **kwargs):
        prefix, auth = ((server.AGENT_API_PREFIX, server._AUTH_AGENT) if agent
                        else ("/api/v1", server._AUTH_BROWSER))
        return self.post(f"{prefix}/decisions/{decision_id}/answer", body or {"choice": choice},
                         auth=auth, **kwargs).payload

    def answers(self, node_id):
        return [node for _, node in self.graph.neighbors(node_id, edge_type="answers", direction="in")]

    def tighter(self):
        """Two owner rejections: one tighter proposal per covering delegation."""
        evidence = [self.judgment("reject"), self.judgment("reject")]
        return evidence, {item["delegation"]["kind"]: item for item in delegations.recommendations(self.service)}

    def broader(self):
        """A graduated class with no active rule and one open card offering a bounded rule."""
        brain_trust.revoke_ratification_grant(self.graph, self.fixture.rule.id, "brian")
        for _ in range(3):
            self.judgment("authorize")
        card = self.fixture.card(self.fixture.action(goal=self.fixture.goal(seed="broader")))
        [proposal] = delegations.recommendations(self.service)
        return card, proposal

    def grants(self, card):
        return [row for row in brain_trust.ratification_grants(self.graph)
                if self.graph.require(row["grant_id"]).payload["origin_decision_id"] == card.id]


class PolicyRecommendationsTest(RecommendationFixture):

    def test_both_routes_propose_revoke_for_each_covering_delegation_without_writing(self):
        evidence = [self.judgment("reject"), self.judgment("reject")]
        before = self.authority_state()
        self.assertTrue(next(rule for rule in before["rules"]
                             if rule["grant_id"] == self.fixture.rule.id)["active"])
        browser, agent = [self.fixture.get(path, auth) for path, auth in delegation_tests.ROUTES]
        self.assertEqual(browser, agent)
        self.assertEqual(self.authority_state(), before)
        proposals = browser["recommendations"]
        self.assertEqual(proposals, delegations.recommendations(self.service))
        self.assertEqual(len(proposals), 2)
        self.assertEqual({item["delegation"]["id"] for item in proposals},
                         {self.fixture.rule.id, self.fixture.autopilot.id})
        rows = {row["id"]: row for row in browser["delegations"]}
        for item in proposals:
            with self.subTest(delegation=item["delegation"]):
                row = rows[item["delegation"]["id"]]
                self.assertEqual(item["delegation"], {"kind": row["kind"], "id": row["id"]})
                self.assertEqual(item["proposed_change"], row["revoke"])
                self.assertEqual(item["evidence_ids"], evidence)
                self.assertEqual((item["direction"], item["repository_identity"], item["action_class"]),
                                 ("tighter", self.identity, "retry"))
                self.assertEqual(item["state"], "proposed")
                self.assertIs(item["grants_authority"], False)
                self.assertTrue(item["reason"])
                self.assertEqual(item["id"], content_digest(
                    {key: value for key, value in item.items() if key != "id"}))
                self.assertNotIn(item["id"], rows)
                self.assertNotIn(item, browser["delegations"])
        self.assertEqual(self.authority_state(), before)

    def test_one_rejection_does_not_recommend_tightening(self):
        self.judgment("reject")
        self.assertEqual(delegations.recommendations(self.service), [])

    def test_only_last_five_judgments_count_including_window_boundary(self):
        evidence = [self.judgment("reject"), self.judgment("reject")]
        for _ in range(3):
            self.judgment("authorize")
        proposals = delegations.recommendations(self.service)
        self.assertEqual(len(proposals), 2)
        self.assertTrue(all(item["evidence_ids"] == evidence for item in proposals))
        self.judgment("authorize")
        self.assertEqual(delegations.recommendations(self.service), [],
                         "one rejection in the last five also prevents broader suggestions")

    def test_graduated_class_without_active_rule_gets_a_broader_proposal(self):
        evidence = [self.judgment("authorize", action_class="plan_queued") for _ in range(3)]
        before = self.authority_state()
        first, second = [self.fixture.get(path, auth) for path, auth in delegation_tests.ROUTES]
        self.assertEqual(first, second)
        [proposal] = first["recommendations"]
        self.assertEqual((proposal["direction"], proposal["repository_identity"], proposal["action_class"]),
                         ("broader", self.identity, "plan_queued"))
        self.assertEqual(proposal["evidence_ids"], evidence)
        self.assertIsNone(proposal["delegation"])
        self.assertIsNone(proposal["proposed_change"])
        self.assertEqual(proposal["state"], "proposed")
        self.assertIs(proposal["grants_authority"], False)
        self.assertNotIn(proposal, first["delegations"])
        self.assertEqual(self.authority_state(), before)

    def test_active_rule_suppresses_broader_proposal_but_revoked_rule_does_not(self):
        for _ in range(3):
            self.judgment("authorize")
        self.assertEqual(delegations.recommendations(self.service), [])
        brain_trust.revoke_ratification_grant(self.graph, self.fixture.rule.id, "brian")
        [proposal] = delegations.recommendations(self.service)
        self.assertEqual((proposal["direction"], proposal["action_class"]), ("broader", "retry"))

    def test_older_rejections_do_not_suppress_broader_proposal(self):
        for _ in range(2):
            self.judgment("reject", action_class="plan_queued")
        evidence = [self.judgment("authorize", action_class="plan_queued") for _ in range(5)]
        [proposal] = delegations.recommendations(self.service)
        self.assertEqual(proposal["direction"], "broader")
        self.assertEqual(proposal["evidence_ids"], evidence)

    def test_ungraduated_class_gets_no_broader_proposal(self):
        for _ in range(2):
            self.judgment("authorize", action_class="plan_queued")
        self.assertEqual(delegations.recommendations(self.service), [])

    def test_graduation_uses_current_required_ratifications(self):
        for _ in range(3):
            self.judgment("authorize", action_class="plan_queued")
        real = policy.get_int
        with mock.patch.object(policy, "get_int", side_effect=lambda key: (
                4 if key == "brain.trust.required_ratifications" else real(key))):
            self.assertEqual(delegations.recommendations(self.service), [])

    def test_rejections_are_scoped_to_repository_and_class(self):
        self.judgment("reject")
        self.judgment("reject", action_class="plan_queued")
        self.judgment("reject", repository="another/repository")
        self.assertEqual(delegations.recommendations(self.service), [])
        evidence = self.judgment("reject", action_class="plan_queued")
        [proposal] = delegations.recommendations(self.service)
        self.assertEqual(proposal["delegation"]["id"], self.fixture.autopilot.id)
        self.assertEqual(proposal["action_class"], "plan_queued")
        self.assertEqual(proposal["evidence_ids"][-1], evidence)

    def test_non_owner_rejections_do_not_trigger_tightening(self):
        for _ in range(2):
            self.judgment("reject", creator="legacy-agent", channel=None)
        self.assertEqual(delegations.recommendations(self.service), [])

    def test_ratification_cards_are_also_qualifying_judgments(self):
        cards = [self.fixture.card(self.fixture.action(goal=self.fixture.rule_goal)) for _ in range(2)]
        evidence = [self.fixture.answer(card, "reverse").id for card in cards]
        # These reversals invalidate the remembered rule as well as informing
        # recommendations, leaving the covering Autopilot grant to tighten.
        [proposal] = delegations.recommendations(self.service)
        self.assertEqual(proposal["delegation"]["id"], self.fixture.autopilot.id)
        self.assertEqual(proposal["evidence_ids"], evidence)

    def test_listing_never_records_context_invalidation(self):
        replacement = self.fixture.goal(seed="replacement")
        self.graph.put_edge(replacement.id, self.fixture.rule_goal.id, "supersedes")
        before = self.graph.project_mutation_token()
        for path, auth in delegation_tests.ROUTES:
            listing = self.fixture.get(path, auth)
            self.assertNotIn(self.fixture.rule.id, {row["id"] for row in listing["delegations"]})
        self.assertEqual(self.graph.project_mutation_token(), before)

    def test_owner_accepts_each_tighter_recommendation_on_its_decision_card(self):
        evidence, proposals = self.tighter()
        enforced = {delegations.KIND_RULE: lambda: brain_trust.grant_active(self.graph, self.fixture.rule),
                    delegations.KIND_AUTOPILOT: lambda: brain_delegation._owner_answer(
                        self.graph, self.fixture.autopilot, actor=brain_trust.OPERATOR_ACTOR) is not None}
        for kind, proposal in proposals.items():
            with self.subTest(kind=kind):
                before = self.policy_state()
                status, prepared = self.prepare(proposal)
                self.assertEqual((status, prepared["created"]), (201, True))
                self.assertEqual(self.prepare(proposal), (200, {**prepared, "created": False}))
                self.assertEqual(self.policy_state(), before, "preparing changes no authority")
                decision = self.graph.require(prepared["decision_id"])
                change = decision.payload["change"]
                self.assertEqual((decision.payload["recommendation"], decision.payload["repository_identity"],
                                  decision.payload["evidence_ids"], change["delegation_id"]),
                                 (proposal, self.identity, evidence, proposal["delegation"]["id"]))
                self.assertEqual(decision.payload["options"], ["accept", "decline"])
                self.assertTrue(enforced[kind]())
                result = self.answer(decision.id)
                [answer] = self.answers(decision.id)
                self.assertEqual((answer.payload["approver"], answer.payload["change_digest"]),
                                 ("brian", content_digest(change)))
                self.assertEqual(answer.provenance["channel"], "browser")
                self.assertEqual(result["applied"]["effect"], change["effect"])
                self.assertFalse(enforced[kind]())
                after = self.policy_state()
                self.assertEqual(after["delegations"], [row for row in before["delegations"]
                                                        if row["id"] != change["delegation_id"]])
                with self.assertRaisesRegex(ServiceError, "decision.already_answered"):
                    self.answer(decision.id)
                self.assertEqual((self.policy_state(), len(self.answers(decision.id))), (after, 1))

    def test_owner_accepts_broader_recommendation_as_the_offered_bounded_rule(self):
        card, proposal = self.broader()
        before = self.policy_state()
        status, prepared = self.prepare(proposal)
        self.assertEqual(status, 201)
        self.assertEqual(self.policy_state(), before)
        change, offer = prepared["change"], card.payload["grant_offer"]
        self.assertEqual((change["effect"], change["origin_decision_id"], change["scope"]),
                         (delegations.CHANGE_REMEMBER_RULE, card.id, offer["scope"]))
        self.assertEqual((change["use_limit"], change["expiry_seconds"]), (10, 3600))
        # A newer offering card neither stales nor replaces the bound one.
        self.fixture.card(self.fixture.action(goal=self.graph.require(offer["scope"]["goal_id"])))
        # The owner's marked device is an owner channel on the Agent API.
        self.answer(prepared["decision_id"], agent=True, actor="brian-phone", principal=SimpleNamespace(owner=True))
        [grant] = self.grants(card)
        self.assertTrue(grant["active"])
        self.assertEqual((grant["scope"], grant["use_limit"]), (offer["scope"], 10))
        [consent] = self.answers(card.id)
        self.assertEqual((consent.payload["choice"], consent.provenance["channel"]), ("grant", "native"))
        rows = delegations.listing(self.service)
        self.assertIn(grant["grant_id"], {row["id"] for row in rows["delegations"]})
        self.assertEqual(rows["recommendations"], [])
        with self.assertRaisesRegex(ServiceError, "decision.already_answered"):
            self.answer(prepared["decision_id"], agent=True, actor="brian-phone", principal=SimpleNamespace(owner=True))
        self.assertEqual(len(self.grants(card)), 1)

    def test_broader_recommendation_without_an_offered_rule_is_not_prepared(self):
        brain_trust.revoke_ratification_grant(self.graph, self.fixture.rule.id, "brian")
        for _ in range(3):
            self.judgment("authorize")
        [proposal] = delegations.recommendations(self.service)
        before = self.authority_state()
        with self.assertRaisesRegex(ServiceError, "recommendation.no_bounded_change"):
            self.prepare(proposal)
        self.assertEqual(self.authority_state(), before)

    def test_unknown_or_altered_proposals_are_refused_before_any_write(self):
        evidence, proposals = self.tighter()
        proposal = proposals[delegations.KIND_RULE]
        before = self.authority_state()
        for body, code in ((dict(proposal, evidence_ids=evidence[:1]), delegations.ALTERED),
                           (dict(proposal, delegation=proposals[delegations.KIND_AUTOPILOT]["delegation"]),
                            delegations.ALTERED),
                           (dict(proposal, id="sha256:unknown"), delegations.STALE)):
            with self.subTest(code=code), self.assertRaisesRegex(ServiceError, code):
                self.post(PREPARE.format(body["id"]), {"recommendation": body})
        self.assertEqual(self.authority_state(), before)

    def test_stale_or_forged_cards_are_refused_without_an_answer_or_change(self):
        _, proposals = self.tighter()
        prepared = self.graph.require(self.prepare(proposals[delegations.KIND_RULE])[1]["decision_id"])
        payload = prepared.payload
        other = proposals[delegations.KIND_AUTOPILOT]["delegation"]["id"]
        widened = dict(payload["change"], delegation_id=other)
        forged = {
            "brain-authored": (dict(payload), brain_trust.OPERATOR_ACTOR, delegations.ALTERED),
            "change-swapped": (dict(payload, change=widened), "agentos", delegations.ALTERED),
            "digest-rebound": (dict(payload, change=widened, change_digest=content_digest(widened)), "agentos",
                               "approval.digest_mismatch"),
        }
        before = self.policy_state()
        for label, (body, creator, code) in forged.items():
            with self.subTest(card=label):
                card = self.graph.put_node("Decision", body, {"creator": creator})
                with self.assertRaisesRegex(ServiceError, code):
                    self.answer(card.id)
                self.assertEqual(self.answers(card.id), [])
        self.judgment("reject")  # New evidence replaces the recommendation the card bound.
        with self.assertRaisesRegex(ServiceError, delegations.STALE):
            self.answer(prepared.id)
        self.assertEqual((self.answers(prepared.id), self.policy_state()), ([], before))

    def test_a_second_card_for_an_accepted_recommendation_cannot_repeat_its_effect(self):
        card, proposal = self.broader()
        prepared = self.graph.require(self.prepare(proposal)[1]["decision_id"])
        twin = self.graph.put_node("Decision", dict(prepared.payload), dict(prepared.provenance))
        self.answer(prepared.id)
        accepted = self.policy_state()
        with self.assertRaisesRegex(ServiceError, delegations.STALE):
            self.answer(twin.id)
        self.assertEqual((self.answers(twin.id), self.policy_state(), len(self.grants(card))), ([], accepted, 1))

    def test_declining_records_the_owner_answer_and_changes_nothing(self):
        _, proposals = self.tighter()
        prepared = self.prepare(proposals[delegations.KIND_RULE])[1]
        before = self.policy_state()
        self.assertNotIn("applied", self.answer(prepared["decision_id"], "decline"))
        [answer] = self.answers(prepared["decision_id"])
        self.assertEqual((answer.payload["choice"], self.policy_state()), ("decline", before))


if __name__ == "__main__":
    unittest.main()
