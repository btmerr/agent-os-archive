"""Source contract for the native decision review card.

Semantic parity is the rule: iOS renders the same fields in the same order as
the web decision detail while using standard native disclosure and human action
labels. New decision fields remain optional for older payloads.
"""
from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import re
from types import SimpleNamespace
import unittest

from agentos import decision_packet
from agentos.approval_binding import BINDING_FIELD
from tests import decision_packet_fixture
from tools import verify_work_browser


ROOT = Path(__file__).resolve().parents[1]
IOS = ROOT / "apps" / "ios" / "AgentOS"
MODELS = (IOS / "Models" / "Models.swift").read_text()
CARD = (IOS / "Screens" / "DecisionCardView.swift").read_text()
APP = (ROOT / "agentos/web/app.js").read_text()
PACKET_FIXTURE = ROOT / "apps/ios/AgentOSContractTests/Fixtures/decision_packet_valid.json"
PACKET_UI_TEST = (ROOT / "apps/ios/AgentOSUITests/DecisionPacketUITests.swift").read_text()

DECISION = re.search(r"nonisolated struct Decision:.*?\n\}", MODELS, re.S)
DETAIL = re.search(r"private var detailDisclosure: some View \{.*?\n    \}",
                   CARD, re.S)

FIELDS = [
    ("question", "String?"),
    ("rationale", "String?"),
    ("kind", "String?"),
    ("missionGoal", "String?"),
    ("optionLabels", "[String: String]?"),
    ("optionEffects", "[String: String]?"),
    ("prUrl", "String?"),
    ("prNumber", "Int?"),
    ("repository", "String?"),
    ("blocker", "String?"),
    ("conflicts", "[String]?"),
    ("gateCommand", "String?"),
    ("diagnostic", "String?"),
]


class DecisionCardIOSContractTests(unittest.TestCase):
    def test_preflight_override_is_typed_inline(self):
        self.assertIn('TextField("One-line override reason"', CARD)
        self.assertIn("preflightOverrideReason: override ? overrideReason : nil", CARD)
        self.assertNotIn("Approve anyway? The override is recorded.", CARD)

    def test_new_fields_decode_as_optional_properties(self):
        self.assertIsNotNone(DECISION)
        body = DECISION.group(0)
        for name, swift_type in FIELDS:
            self.assertRegex(body, rf"var {name}: {re.escape(swift_type)}\n", name)
            self.assertRegex(body, rf"case [^\n]*\b{name}\b", f"{name} coding key")

    def test_card_uses_standard_native_disclosures(self):
        self.assertIsNotNone(DETAIL)
        self.assertIn("@State private var detailOpen = false", CARD)
        self.assertIn("DisclosureGroup(isExpanded: $detailOpen)", CARD)
        self.assertIn('Text("Decision details")', CARD)
        self.assertIn("DisclosureGroup(isExpanded: $oracleOpen)", CARD)
        self.assertIn('Text("Why now")', CARD)
        self.assertNotIn("▶", CARD)
        self.assertIn("decision.hasDetail", CARD)
        # The standard layout preserves web order. Compact consumer cards use
        # the explicit actionFirst branch to keep the decision controls above
        # supporting detail.
        standard_layout = CARD.index("} else {", CARD.index("if actionFirst"))
        self.assertLess(CARD.index("detailDisclosure", standard_layout),
                        CARD.index("ignoredLine", standard_layout))
        self.assertLess(CARD.index("detailDisclosure", standard_layout),
                        CARD.index("actionsRow", standard_layout))

    def test_pr_url_is_a_tappable_link(self):
        body = DETAIL.group(0)
        self.assertIn('PackRow(label: "pull request")', body)
        self.assertRegex(CARD, r"Link\(destination: target\)")
        self.assertRegex(CARD, r"URL\(string: url\)")

    def test_expanded_field_order_matches_the_web_surface(self):
        native = re.findall(
            r'(?:PackTextRow|PackRow)\(label: "(goal|pull request|conflicts'
            r'|gate|diagnostic)"', DETAIL.group(0))
        # Row order lives in decisionDetailRows since the compact-snapshot
        # rework; fall back to the wrapper for older sources.
        web_detail = re.search(
            r"function decisionDetailRows\(decision\) \{(.*?)\n\}",
            APP, re.S) or re.search(
            r"function decisionDetail\(decision\) \{(.*?)\n\}", APP, re.S)
        web_detail = web_detail.group(1)
        web = re.findall(
            r'detailRow\("(goal|pull request|conflicts|gate|diagnostic)"',
            web_detail)
        self.assertEqual(native, web)
        self.assertEqual(native,
                         ["goal", "pull request", "conflicts", "gate", "diagnostic"])

    def test_per_option_effects_render_last_in_options_order(self):
        body = DETAIL.group(0)
        self.assertIn("decision.optionEffects ?? [:]", body)
        self.assertIn("ForEach(decision.options ?? [], id: \\.self)", body)
        self.assertLess(body.index('label: "diagnostic"'),
                        body.index("effects[option]"))

    def test_tap_resolves_typed_mission_or_expands_decision(self):
        self.assertIn("guard let reference = decision.missionRef", CARD)
        self.assertIn('reference.type == "Mission"', CARD)
        self.assertIn("await store.refreshMission(reference.id)", CARD)
        self.assertIn("store.mission(reference.id) != nil", CARD)
        self.assertIn("onOpenMission?(reference.id)", CARD)
        self.assertGreaterEqual(CARD.count("detailOpen = true"), 2)
        self.assertNotIn("decision.missionId { onOpenMission?", CARD)

    def test_fallback_renders_question_rationale_and_existing_options(self):
        body = DETAIL.group(0)
        self.assertIn("if let question = decision.question", CARD)
        self.assertIn("Text(question)", CARD)
        self.assertIn('PackTextRow(label: "Why", text: rationale, mono: false)',
                      body)
        self.assertIn("ForEach(decision.options ?? [], id: \\.self)", CARD)

    def test_native_action_labels_hide_internal_option_vocabulary(self):
        self.assertIn("decision.optionLabels?[option]", CARD)
        self.assertIn('case "approve": "Approve"', CARD)
        self.assertIn('case "revise": "Request changes"', CARD)
        self.assertIn('case "discard": "Discard Build"', CARD)
        self.assertIn('Text("No option is selected automatically.")', CARD)


def missing_keys(expected, served, where="packet"):
    """Every key path in ``expected`` that ``served`` lacks, lists by index."""
    if isinstance(expected, dict):
        if not isinstance(served, dict):
            return [where]
        return [missing for key, value in expected.items()
                for missing in ([f"{where}.{key}"] if key not in served
                                else missing_keys(value, served[key], f"{where}.{key}"))]
    if isinstance(expected, list) and any(isinstance(item, (dict, list)) for item in expected):
        if not isinstance(served, list) or len(served) < len(expected):
            return [where]
        return [missing for index, item in enumerate(expected)
                for missing in missing_keys(item, served[index], f"{where}[{index}]")]
    return []


def served_packet(fixture):
    """What agentos.decision_packet.packet() returns for the fixture's guarded
    Mission, which writes one credential-shaped path."""
    action, affected = fixture["action"], fixture["affected"]
    row = {"decision_id": fixture["decision_id"], "kind": fixture["kind"],
           "mission_id": action["mission_id"], "mission_digest": action["mission_digest"],
           "base_commit": action["base_commit"], "options": list(fixture["consequence"]["options"]),
           "consequence_if_ignored": fixture["consequence"]["if_ignored"],
           "spec_readiness": fixture["evidence"]["spec_readiness"],
           BINDING_FIELD: {"expires_at": fixture["expiry"]["expires_at"]}}
    payload = {"repository": {"slug": affected["repository"], "base_commit": action["base_commit"]},
               "writable_paths": affected["writable_paths"], "network": affected["network"],
               "engine": affected["engine"], "limits": affected["limits"]}
    return decision_packet.packet(row, payload, now=datetime(2026, 11, 8, tzinfo=timezone.utc))


class DecisionPacketFixtureContractTests(unittest.TestCase):
    def setUp(self):
        self.fixture = json.loads(PACKET_FIXTURE.read_text(encoding="utf-8"))

    def test_fixture_states_a_guarded_credential_decision_with_expiry_and_readiness(self):
        for section in ("schema", "decision_id", "expiry", "rule", "risk", "risk_flags", "evidence"):
            self.assertIn(section, self.fixture)
        self.assertEqual(self.fixture["schema"], "agentos.decision-packet.v1")
        self.assertEqual(self.fixture["decision_id"], decision_packet_fixture.DECISION_ID)
        self.assertEqual(set(self.fixture["expiry"]), {"expires_at", "answerable"})
        self.assertEqual(self.fixture["rule"]["lane"], "guarded")
        self.assertEqual([flag["flag"] for flag in self.fixture["risk_flags"]], ["credential_path"])
        self.assertEqual(set(self.fixture["risk_flags"][0]), {"flag", "path", "why"})
        self.assertIn("ready", self.fixture["evidence"]["spec_readiness"])

    def test_every_fixture_key_is_in_the_servers_packet(self):
        served = served_packet(self.fixture)
        self.assertEqual(missing_keys(self.fixture, served), [])
        for section in ("schema", "decision_id", "expiry", "rule", "risk", "risk_flags", "evidence"):
            self.assertEqual(self.fixture[section], served[section], section)

    def test_a_key_the_server_drops_is_reported_missing(self):
        served = served_packet(self.fixture)
        del served["risk_flags"][0]["why"]
        del served["expiry"]
        self.assertEqual(missing_keys(self.fixture, served), ["packet.expiry", "packet.risk_flags[0].why"])


class DecisionPacketFixtureServerTests(unittest.TestCase):
    """The fixture server's answers, read without opening a socket."""

    def get(self, path):
        handler = decision_packet_fixture.Handler.__new__(decision_packet_fixture.Handler)
        handler.path, handler.command = path, "GET"
        handler.request_version, handler.requestline = "HTTP/1.1", f"GET {path} HTTP/1.1"
        handler.wfile = io.BytesIO()
        handler.server = SimpleNamespace(config=verify_work_browser.FixtureConfig(), runtime=None)
        handler.do_GET()
        head, _, body = handler.wfile.getvalue().partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(body)

    def test_the_proof_decision_serves_the_contract_fixture(self):
        status, body = self.get("/api/agent/v1/decisions/D-PROOF-APPROVAL/packet")
        self.assertEqual(status, 200)
        self.assertEqual(body, json.loads(PACKET_FIXTURE.read_text(encoding="utf-8")))

    def test_an_unknown_decision_answers_the_servers_404(self):
        status, body = self.get("/api/agent/v1/decisions/D-UNKNOWN/packet")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "decision_detail_unavailable")

    def test_other_routes_fall_through_to_the_work_proof_api(self):
        self.assertEqual(self.get("/api/agent/v1/doctor"), (200, {"version": "work-proof"}))

    def test_print_packet_prints_once_and_exits_nonzero_for_404(self):
        for decision_id, code, key in (("D-PROOF-APPROVAL", 0, "risk_flags"), ("D-UNKNOWN", 1, "error")):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(decision_packet_fixture.main(["--print-packet", decision_id]), code)
            self.assertIn(key, json.loads(out.getvalue()))


class DecisionPacketCardSourceTests(unittest.TestCase):
    def test_model_decodes_optional_packet_sections(self):
        packet = re.search(r"nonisolated struct DecisionPacket:.*?\n\}", MODELS, re.S)
        self.assertIsNotNone(packet)
        for declaration in ("var expiry: PacketExpiry?", "var rule: PacketRule?", "var risk: PacketRisk?",
                            "var riskFlags: [PacketRiskFlag]?", "var evidence: PacketEvidence?"):
            self.assertIn(declaration, packet.group(0))
        for declaration in ("var expiresAt: String?", "var answerable: Bool?", "var lane: String?",
                            "var guardedPathsMatched: [String]?", "var tier: String?", "var flag: String?",
                            "var path: String?", "var why: String?", "var specReadiness: SpecReadiness?"):
            self.assertIn(declaration, MODELS)

    def test_card_requests_the_packet_through_the_agent_client(self):
        self.assertIn("store.settings.makeClient()", CARD)
        self.assertIn('"decisions/\\(decision.decisionId)/packet"', CARD)
        self.assertIn(".task(id: decision.id) { await loadPacket() }", CARD)

    def test_packet_rows_render_before_the_answer_buttons(self):
        section = re.search(r"private var packetSection: some View \{.*?\n    \}", CARD, re.S).group(0)
        labels = re.findall(r'(?:PackTextRow|PackRow)\(label: "([^"]+)"', section)
        self.assertEqual(labels, ["Expires", "Lane", "Risk flags", "Evidence"])
        self.assertIn('Text("Packet unavailable")', section)
        self.assertIn("packetFailed = true", CARD)
        action_first = CARD.index("if actionFirst")
        standard = CARD.index("} else {", action_first)
        self.assertLess(CARD.index("packetSection", action_first), CARD.index("actionsRow", action_first))
        self.assertLess(standard, CARD.index("packetSection", standard))
        self.assertLess(CARD.index("packetSection", standard), CARD.index("actionsRow", standard))

    def test_ui_test_checks_each_packet_field_before_any_answer(self):
        self.assertIn("python -B -m tests.decision_packet_fixture", PACKET_UI_TEST)
        self.assertIn('"D-PROOF-APPROVAL"', PACKET_UI_TEST)
        fixture = json.loads(PACKET_FIXTURE.read_text(encoding="utf-8"))
        for text in (fixture["expiry"]["expires_at"], "can still be answered",
                     "Guarded lane · matches " + fixture["rule"]["guarded_paths_matched"][0],
                     fixture["risk_flags"][0]["why"], "Spec readiness: Ready · 2 checks · 0 blocking",
                     '"Packet unavailable"'):
            self.assertIn(text, PACKET_UI_TEST)
        self.assertNotIn(".tap()", PACKET_UI_TEST)


if __name__ == "__main__":
    unittest.main()
