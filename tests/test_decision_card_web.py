"""Source contract for the cockpit's expandable NEEDS-YOU card.

The expansion is served off the existing decisions listing — no extra route —
and its field order is frozen so the web, iOS, and push surfaces stay in step.
"""
from pathlib import Path
import json
import re
import subprocess
import tempfile
import unittest

from agentos.overseer import assess_envelope
from agentos.payment_routes import mission_payment_view
from agentos.runner.worktrees import WorktreeAllocation
from agentos.service import MissionService


ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "agentos/web/app.js").read_text()
CSS = (ROOT / "agentos/web/style.css").read_text()
IOS_MODELS = (ROOT / "apps/ios/AgentOS/Models/Models.swift").read_text()

# The card detail is rendered by decisionDetailRows plus the decisionDetail
# wrapper (split in the compact-snapshot rework). The contract treats the
# pair as one surface: group(1) is the combined body text for the assertIn
# contracts; group(0) is BOTH complete function definitions so the node
# render test executes real code.
_ROWS_M = re.search(
    r"function decisionDetailRows\(decision\) \{(.*?)\n\}", APP, re.S)
_WRAP_M = re.search(
    r"function decisionDetail\(decision\) \{(.*?)\n\}", APP, re.S)


class _Span:
    def __init__(self, full, body):
        self._full, self._body = full, body

    def group(self, index=0):
        return self._full if index == 0 else self._body


DETAIL = None
if _WRAP_M is not None:
    DETAIL = _Span(
        "\n".join(m.group(0) for m in (_ROWS_M, _WRAP_M) if m),
        "\n".join(m.group(1) for m in (_ROWS_M, _WRAP_M) if m),
    )


# The additive spec-shape row: both helper definitions, executed as real
# code by the node render tests below. Pre-existing card literals must stay
# byte-for-byte; this surface is additions only.
_SHAPE_M = re.search(
    r"function specShapeBandLine\(label, dimension\) \{.*?\n\}\n\n"
    r"function specShapeText\(shape\) \{.*?\n\}", APP, re.S)


def _render_spec_shape(shape: dict) -> str:
    harness = (
        'const esc = (value) => String(value ?? "").replace(/[&<>"\']/g,'
        ' (c) => `&#${c.charCodeAt(0)};`);\n'
        + _SHAPE_M.group(0) + "\n"
        + f"process.stdout.write(specShapeText({json.dumps(shape)}));\n"
    )
    result = subprocess.run(["node", "-e", harness], check=True,
                            text=True, capture_output=True)
    return result.stdout


class SpecShapeCardTests(unittest.TestCase):
    """The pending card's advisory shape row: bands plus measured history."""

    LOW_SHAPE = {
        "advisory_only": True,
        "may_gate": False,
        "low_success_shape": True,
        "success_criteria_count": {
            "band": "6_plus",
            "history": {
                "settled_count": 10, "merge_rate": 0.3,
                "additional_non_prepared_runs_mean": 1.0,
                "observed_run_wall_time_p50_seconds": 900,
                "estimate_available": True, "missing_reason": None,
            },
        },
        "spec_size": {
            "band": "2000_plus_chars",
            "history": {
                "settled_count": 6, "merge_rate": 0.3333,
                "additional_non_prepared_runs_mean": None,
                "observed_run_wall_time_p50_seconds": None,
                "estimate_available": True, "missing_reason": None,
            },
        },
    }

    def test_card_template_renders_the_additive_shape_field(self):
        self.assertIsNotNone(_SHAPE_M)
        self.assertIn("pack.spec_shape", APP)
        self.assertIn('<span class="pack-k">shape</span>', APP)
        self.assertIn("specShapeText(pack.spec_shape)", APP)

    def test_low_band_card_shows_bands_and_measured_merge_rates(self):
        rendered = _render_spec_shape(self.LOW_SHAPE)
        self.assertIn("criteria 6_plus", rendered)
        self.assertIn("30% merged of 10 settled", rendered)
        self.assertIn("+1 extra runs avg", rendered)
        self.assertIn("~15m run wall p50", rendered)
        self.assertIn("length 2000_plus_chars", rendered)
        self.assertIn("33% merged of 6 settled", rendered)

    def test_empty_history_shows_insufficient_evidence_and_no_rate(self):
        empty_history = {
            "settled_count": 0, "merge_rate": None,
            "additional_non_prepared_runs_mean": None,
            "observed_run_wall_time_p50_seconds": None,
            "estimate_available": False,
            "missing_reason": "fewer_than_5_settled_outcomes",
        }
        rendered = _render_spec_shape({
            "success_criteria_count": {"band": "6_plus",
                                       "history": dict(empty_history)},
            "spec_size": {"band": "2000_plus_chars",
                          "history": dict(empty_history)},
        })
        self.assertIn("criteria 6_plus", rendered)
        self.assertIn("insufficient history (no measured merge rate)",
                      rendered)
        self.assertNotRegex(rendered, r"\d+% merged")
        self.assertNotRegex(rendered, r"\d+ settled")

    def test_shape_row_is_advisory_only_and_leaves_actions_alone(self):
        # Display only: the helpers render text, never controls, and the
        # card's existing answer options (approve / revise / discard on an
        # approval Decision) still come solely from decision.options.
        self.assertNotIn("<button", _SHAPE_M.group(0))
        self.assertNotIn("decision.options", _SHAPE_M.group(0))
        self.assertIn("(recommended ? [recommended] : []) : "
                      "(decision.options || []);", APP)


class DecisionCardWebContractTests(unittest.TestCase):
    def test_recovery_and_override_are_inline_and_server_authorized(self):
        self.assertNotIn("alert(", APP)
        self.assertNotIn("confirm(", APP)
        self.assertIn("view.recovery_hint?.recommended_action", APP)
        self.assertIn("preflight_override_reason: reason", APP)
        self.assertIn('maxlength="240"', APP)
        self.assertIn('id="wb-receipt"', APP)
        self.assertIn("missionReceipts.get(view.mission_id)", APP)
        self.assertIn('"Override recorded. Approval accepted."', APP)
        self.assertIn("if (view.run_id)", APP)
        for action in (
            "retry_run", "retry_pipeline", "retry_delivery", "continue",
            "replan", "close_out",
        ):
            self.assertIn(f"{action}:", APP)
        self.assertIn('decision.kind === "fix_exhausted_disposition"', APP)
        self.assertIn("(recommended ? [recommended] : [])", APP)
        self.assertIn("event.stopPropagation();", APP)
        self.assertIn("runRecoveryAction(", APP)
        self.assertIn("mission.superseded_by", APP)
        self.assertIn("mission.decision_id", APP)
        self.assertIn(
            'const TERMINAL = new Set(["DRAFT_READY", "MERGED", "CANCELLED"])',
            APP,
        )
        self.assertIn(
            'const active = missions.filter((mission) => '
            '!TERMINAL.has(mission.state));',
            APP,
        )
        self.assertIn(
            '["DRAFT_READY", "FAILED", "MERGED", "CANCELLED"]'
            '.contains(state ?? "")',
            IOS_MODELS,
        )

    def test_expansion_uses_the_existing_details_disclosure(self):
        self.assertIsNotNone(DETAIL)
        self.assertIn('<details class="decision-detail">', DETAIL.group(1))
        self.assertIn("<summary>", DETAIL.group(1))
        # It renders inside the card, above the answer buttons.
        self.assertLess(APP.index("decisionDetail(decision)}"),
                        APP.index('<div class="actions"></div>'))

    def test_every_card_explains_the_goal_and_each_option(self):
        body = DETAIL.group(1)
        self.assertIn("decision.mission_goal", body)
        self.assertIn("decision.option_effects", body)
        self.assertIn("decision.options", body)

    def test_blocked_cards_link_the_pr_and_list_the_conflicts(self):
        body = DETAIL.group(1)
        self.assertIn("decision.pr_url", body)
        self.assertIn("decision.pr_number", body)
        self.assertIn("decision.conflicts", body)
        self.assertIn("decision.gate_command", body)
        self.assertIn("decision.diagnostic", body)
        # The PR is rendered through the shared externalLink()/safeHref()
        # helpers (allowlisted href, universal noopener/noreferrer) rather
        # than an inline esc(decision.pr_url) anchor.
        self.assertIn("externalLink(", body)
        self.assertIn("decision.pr_url", body)
        anchor = re.search(
            r'<a href="\$\{safe\}"[^>]*>', APP)
        self.assertIsNotNone(anchor, "the PR must be a real clickable anchor")
        self.assertIn('rel="noopener', anchor.group(0))

    def test_field_order_is_frozen(self):
        body = DETAIL.group(1)
        order = re.findall(
            r'detailRow\("(goal|pull request|conflicts|gate|diagnostic)"', body)
        self.assertEqual(
            order, ["goal", "pull request", "conflicts", "gate", "diagnostic"])
        # Per-option effects follow the blocker detail, before packet rows.
        self.assertLess(body.index('detailRow("diagnostic"'),
                        body.index("effects[option]"))

    def test_packet_rows_follow_frozen_details_and_render_escaped_values(self):
        body = _ROWS_M.group(1)
        self.assertIn("decision.packet", body)
        self.assertLess(body.index("effects[option]"), body.index('detailRow("expiry"'))
        self.assertLess(body.index('detailRow("expiry"'), body.index('detailRow("lane"'))
        self.assertLess(body.index('detailRow("lane"'), body.index('detailRow("risk flags"'))
        for field in ("packet.expiry.expires_at", "packet.expiry.answerable",
                      "packet.rule.lane", "packet.risk_flags"):
            self.assertIn(field, body)
        harness = (
            'const esc = (v) => String(v ?? "").replace(/</g, "&lt;");\n'
            'const detailRow = (key, value) => `<dt>${key}</dt><dd>${value}</dd>`;\n'
            'const reviewEvidenceHTML = () => "", driftCardRows = () => "";\n'
            + _ROWS_M.group(0) + "\n"
            + 'process.stdout.write(decisionDetailRows({mission_goal: "goal", options: ["approve"],'
              'option_effects: {approve: "Run"}, packet: {expiry: {expires_at: "2026-11-01",'
              'answerable: false}, rule: {lane: "guarded"}, risk_flags: [{flag: "credential_path",'
              'why: "credential-shaped file", path: "<secret>"}]}}));'
        )
        result = subprocess.run(["node", "-e", harness], check=True, text=True, capture_output=True)
        self.assertIn("2026-11-01 · not answerable", result.stdout)
        self.assertIn("guarded", result.stdout)
        self.assertIn("credential_path: credential-shaped file · &lt;secret>", result.stdout)
        self.assertLess(result.stdout.index("Run"), result.stdout.index("expiry"))

    def test_answered_elsewhere_receipt_fetches_settlement_and_disables_answers(self):
        text = re.search(r"function decisionSettlementText\(settlement\) \{.*?\n\}", APP, re.S)
        refusal = re.search(r"async function decisionAnswerRefusal\(.*?\n\}", APP, re.S)
        self.assertIn('includes("already_answered")', refusal.group(0))
        self.assertIn("encodeURIComponent(decision.decision_id)", refusal.group(0))
        self.assertIn("decisionSettlementText(detail.settlement)", refusal.group(0))
        self.assertIn("decisionAnswerRefusal(error, decision, card, receipt)", APP)
        self.assertIn("decisionAnswerRefusal(retryError, decision, card, receipt)", APP)
        self.assertIn("if (authoritative.open === false)", APP)
        self.assertIn('detailRow("answered", esc(decisionSettlementText(decision.settlement)))', APP)
        harness = text.group(0) + "\n" + refusal.group(0) + "\n" + """
const buttons = [{disabled: false, dataset: {}},
  {disabled: true, dataset: {connectionDisabled: "1"}}], receipt = {};
let requested;
const api = async (path) => { requested = path; return {open: false, settlement: {
  approver: "Alice", channel: "ios", choice: "approve", created_at: "2026-10-31T12:00:00Z",
  mission_state: "DRAFT_READY", delivery_label: "delivered not merged"
}}; };
(async () => {
  const card = {querySelectorAll: () => buttons};
  const handled = await decisionAnswerRefusal(new Error("decision.already_answered raw 409"),
    {decision_id: "d/1"}, card, receipt);
  process.stdout.write(JSON.stringify({handled, requested, buttons, receipt}));
})().catch((error) => { console.error(error); process.exit(1); });
"""
        result = subprocess.run(["node", "-e", harness], check=True, text=True, capture_output=True)
        rendered = json.loads(result.stdout)
        self.assertTrue(rendered["handled"])
        self.assertEqual(rendered["requested"], "/api/v1/decisions/d%2F1")
        self.assertTrue(all(button["disabled"] for button in rendered["buttons"]))
        # Settlement owns the disable: the connection check may not undo it.
        self.assertEqual([button["dataset"] for button in rendered["buttons"]], [{}, {}])
        receipt = rendered["receipt"]["textContent"]
        for fact in ("Alice", "ios", "approve", "2026-10-31T12:00:00Z", "delivered not merged"):
            self.assertIn(fact, receipt)
        self.assertNotIn("409", receipt)

    def test_expansion_does_not_swallow_the_card_click_through_or_answers(self):
        self.assertRegex(
            APP,
            r'card\.querySelector\("\.decision-detail"\);\s*\n\s*'
            r'if \(detail\) \{\s*\n\s*detail\.addEventListener'
            r'\("click", \(event\) => event\.stopPropagation\(\)\);',
        )
        # The whole-card mission click-through and the answer buttons survive.
        self.assertIn('card.addEventListener("click", () => selectMission(decision.mission_id));',
                      APP)
        self.assertIn("/answer`", APP)

    def test_detail_block_collapses_to_one_column_on_mobile(self):
        self.assertRegex(CSS, r"\.decision-detail\s*\{[^}]*max-width\s*:\s*100%")
        mobile = [rule for rule in re.findall(
            r"@media \(width < 1000px\) \{(.*?)\n\}", CSS, re.S)
            if ".decision-detail" in rule]
        self.assertTrue(mobile, "no mobile rule for the expanded detail block")
        self.assertRegex(mobile[0],
                         r"\.decision-detail \.pack-row\s*\{[^}]*grid-template-columns\s*:\s*1fr")
        for selector in (".decision-detail .pack-v", ".detail-diag"):
            rule = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", CSS)
            self.assertIsNotNone(rule, selector)
            self.assertIn("overflow-wrap:anywhere", rule.group(1), selector)


SHARED = (ROOT / "agentos/web/shared.js").read_text()


def _app_function(signature: str) -> str:
    match = re.search(re.escape(signature) + r" \{.*?\n\}", APP, re.S)
    assert match is not None, signature
    return match.group(0)


_CONNECTION_M = re.search(
    r"let decisionsConfirmedAt = null;.*?\n"
    r"function noteDecisionsSnapshot\(resource, arrivedAt\) \{.*?\n\}", APP, re.S)

# A DOM double just deep enough for the real renderDecisions, the snapshot
# and changes loops, and the connection check. Card markup is not parsed:
# a card whose template names class="actions" gets that one child.
_COCKPIT_DOUBLE = r"""
class El {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.attrs = {};
    this.listeners = {}; this.disabled = false; this.textContent = ""; this.className = "";
    this.classList = { add: (name) => { this.className += ` ${name}`; }, contains: () => true }; }
  set innerHTML(html) { this.html = html; this.children = [];
    if (html.includes('class="actions"')) this.appendChild(Object.assign(new El("div"), { className: "actions" })); }
  setAttribute(key, value) { this.attrs[key] = value; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  appendChild(node) { this.children.push(node); node.parent = this; return node; }
  after(node) { const list = this.parent.children; list.splice(list.indexOf(this) + 1, 0, node); node.parent = this.parent; }
  all() { return this.children.flatMap((child) => [child, ...child.all()]); }
  matches(selector) { const last = selector.split(" ").pop();
    return last.startsWith(".") ? this.className.split(" ").includes(last.slice(1)) : this.tag === last; }
  querySelector(selector) { return this.all().find((node) => node.matches(selector)) || null; }
  querySelectorAll(selector) { return this.all().filter((node) => node.matches(selector)); }
}
const nodes = {}, $ = (id) => nodes[id] ||= new El("div");
const panel = $("decisions-panel");
panel.appendChild(Object.assign(new El("h2"), { textContent: "Needs you" }));
panel.appendChild($("decisions"));
const document = { hidden: false, createElement: (tag) => new El(tag) };
Object.defineProperty(globalThis, "navigator", { value: { onLine: true }, configurable: true, writable: true });
let NOW = Date.parse("2026-11-07T12:00:00Z");
Date.now = () => NOW;
globalThis.setTimeout = () => 0;
const esc = (value) => String(value ?? ""), externalLink = () => "", decisionDetail = () => "";
const admissionText = () => "", engineMixText = () => "", specShapeText = () => "";
const decisionDetailRows = () => "", activateNodeRefs = () => {}, selectMission = () => {};
const missionReceipts = new Map(), scheduleSafetyRefresh = () => {}, snapshotStatus = () => {};
const cacheSnapshotResource = () => {}, renderHistory = () => {}, renderGraphLive = () => {};
const requests = [], answered = new Set(), refusals = new Map();
let DECISIONS = [], NETWORK_DOWN = false, snapshotApiCache = null, snapshotCursor = "c0";
let snapshotAbort = null, changesAbort = null, changesInFlight = null;
const refresh = async () => {};
async function api(path, options = {}) {
  requests.push([options.method || "GET", path]);
  if (NETWORK_DOWN) throw new Error("Failed to fetch");
  if (path === "/api/v1/decisions") return DECISIONS;
  const id = (path.match(/^\/api\/v1\/decisions\/([^/]+)/) || [])[1];
  if (id && path.endsWith("/answer")) {
    if (answered.has(id)) throw new Error("409 decision.already_answered");
    if (refusals.has(id)) throw new Error(refusals.get(id));
    return {};
  }
  if (id) return { open: false, settlement: { approver: "Alice", channel: "ios", choice: "approve",
    created_at: "2026-11-07T11:59:00Z", delivery_label: "queued" } };
  if (path.startsWith("/api/v1/cockpit/changes")) return { cursor: "c1", invalidated: [] };
  return {};
}
const SNAPSHOT_RENDERERS = { decisions: renderDecisions };
const cards = () => $("decisions").children;
const buttonsOf = (card) => card.querySelectorAll(".actions button");
const click = (card, index = 0) => buttonsOf(card)[index].listeners.click[0]({ stopPropagation() {} });
const posts = () => requests.filter(([method, path]) => method === "POST" && path.endsWith("/answer"));
function view() {
  const line = panel.querySelector(".decisions-connection");
  return { label: line.textContent, role: line.attrs.role, state: line.dataset.state,
    afterHeading: panel.children[1] === line,
    buttons: cards().map((card) => buttonsOf(card).map((button) =>
      ({ disabled: button.disabled, marked: Boolean(button.dataset.connectionDisabled) }))),
    receipts: cards().map((card) => card.querySelector(".mutation-receipt").textContent),
    posts: posts().length };
}
const steps = {};
const step = (name) => { steps[name] = view(); };
"""


def _run_cockpit(scenario: str) -> dict:
    harness = "\n".join([
        SHARED, _COCKPIT_DOUBLE,
        _app_function("function decisionSettlementText(settlement)"),
        _app_function("async function decisionAnswerRefusal(error, decision, card, receipt)"),
        _CONNECTION_M.group(0),
        _app_function("async function renderDecisions()"),
        _app_function("async function applySnapshot(snapshot)"),
        _app_function("async function runSnapshotRefresh()"),
        _app_function("async function startChanges()"),
        "(async () => {", scenario,
        "process.stdout.write(JSON.stringify(steps));",
        "})().catch((error) => { console.error(error); process.exit(1); });",
    ])
    result = subprocess.run(["node", "-e", harness], text=True, capture_output=True)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


_TWO_DECISIONS = """
DECISIONS = [{ decision_id: "d1", title: "One", options: ["approve", "revise"] },
             { decision_id: "d2", title: "Two", options: ["approve", "discard"] }];
"""
_FRESH_SNAPSHOT = """
await applySnapshot({ cursor: "c1", resources: { decisions: { available: true, stale: false,
  value: DECISIONS, observed_at: new Date(NOW).toISOString() } } });
"""


class DecisionsConnectionStateTests(unittest.TestCase):
    """The decisions panel's Online / Offline / Stale line and answer gate."""

    def test_helper_is_pure_with_a_named_120_second_limit(self):
        self.assertIn("const DECISIONS_STALE_AFTER_MS = 120000;", SHARED)
        harness = SHARED + """
const now = Date.parse("2026-11-07T12:00:00Z");
process.stdout.write(JSON.stringify([
  decisionsFreshness(true, now - 30000, now),
  decisionsFreshness(true, now - DECISIONS_STALE_AFTER_MS, now),
  decisionsFreshness(true, now - DECISIONS_STALE_AFTER_MS - 1000, now),
  decisionsFreshness(false, now - 5000, now),
  decisionsFreshness(true, null, now),
  decisionsFreshness(false, now - 3725000, now),
]));
"""
        result = subprocess.run(["node", "-e", harness], check=True,
                                text=True, capture_output=True)
        self.assertEqual(json.loads(result.stdout), [
            {"state": "online", "label": "Online · data 30s old", "answerable": True},
            {"state": "online", "label": "Online · data 2m 0s old", "answerable": True},
            {"state": "stale", "label": "Stale · data 2m 1s old", "answerable": False},
            {"state": "offline", "label": "Offline · data 5s old", "answerable": False},
            {"state": "stale", "label": "Stale · no confirmed data", "answerable": False},
            {"state": "offline", "label": "Offline · data 1h 2m old", "answerable": False},
        ])

    def test_online_with_fresh_decisions_keeps_every_answer_enabled(self):
        steps = _run_cockpit(_TWO_DECISIONS + _FRESH_SNAPSHOT + """
NOW += 30000;
await startChanges();
NOW += 45000;
checkDecisionsConnection();
step("online");
await click(cards()[0]);
step("answered");
""")
        online = steps["online"]
        self.assertEqual(online["label"], "Online · data 45s old")
        self.assertEqual(online["state"], "online")
        self.assertEqual(online["role"], "status")
        self.assertTrue(online["afterHeading"])
        self.assertEqual(online["buttons"], [[{"disabled": False, "marked": False}] * 2] * 2)
        self.assertEqual(steps["answered"]["posts"], 1)

    def test_offline_browser_or_failed_request_disables_answers_and_sends_nothing(self):
        steps = _run_cockpit(_TWO_DECISIONS + _FRESH_SNAPSHOT + """
NOW += 5000;
navigator.onLine = false;
checkDecisionsConnection();
step("browser_offline");
await click(cards()[0]);
step("browser_offline_click");
navigator.onLine = true;
NETWORK_DOWN = true;
NOW += 5000;
await startChanges();
step("changes_failed");
NETWORK_DOWN = false;
await applySnapshot({ cursor: "c2", resources: { decisions: { available: true, stale: false,
  value: DECISIONS, observed_at: new Date(NOW).toISOString() } } });
NOW += 5000;
NETWORK_DOWN = true;
await runSnapshotRefresh();
step("snapshot_failed");
await click(cards()[1], 1);
step("snapshot_failed_click");
""")
        disabled = [[{"disabled": True, "marked": True}] * 2] * 2
        for name, label in (("browser_offline", "Offline · data 5s old"),
                            ("changes_failed", "Offline · data 10s old"),
                            ("snapshot_failed", "Offline · data 5s old")):
            self.assertEqual(steps[name]["label"], label, name)
            self.assertEqual(steps[name]["state"], "offline", name)
            self.assertEqual(steps[name]["buttons"], disabled, name)
        for name in ("browser_offline_click", "snapshot_failed_click"):
            self.assertEqual(steps[name]["posts"], 0, name)
        self.assertIn("Not sent", steps["browser_offline_click"]["receipts"][0])
        self.assertIn("Not sent", steps["snapshot_failed_click"]["receipts"][1])

    def test_decisions_older_than_120_seconds_read_stale_and_disable_answers(self):
        steps = _run_cockpit(_TWO_DECISIONS + _FRESH_SNAPSHOT + """
NOW += 121000;
checkDecisionsConnection();
step("aged");
await click(cards()[0]);
step("aged_click");
await applySnapshot({ cursor: "c2", resources: { decisions: { available: true, stale: true,
  value: DECISIONS, observed_at: new Date(NOW - 200000).toISOString(),
  error: { code: "resource_unavailable", detail: "boom" } } } });
step("stale_resource");
""")
        disabled = [[{"disabled": True, "marked": True}] * 2] * 2
        self.assertEqual(steps["aged"]["label"], "Stale · data 2m 1s old")
        self.assertEqual(steps["aged"]["state"], "stale")
        self.assertEqual(steps["aged"]["buttons"], disabled)
        self.assertEqual(steps["aged_click"]["posts"], 0)
        # A stale snapshot resource dates from its observed_at, not arrival;
        # its freshly rendered buttons are disabled too.
        self.assertEqual(steps["stale_resource"]["label"], "Stale · data 3m 20s old")
        self.assertEqual(steps["stale_resource"]["buttons"], disabled)

    def test_fresh_data_re_enables_only_the_buttons_the_check_disabled(self):
        steps = _run_cockpit("""
DECISIONS = [{ decision_id: "d1", title: "One", options: ["approve", "revise"] },
             { decision_id: "d2", title: "Two", options: ["approve", "discard"] },
             { decision_id: "d3", title: "Three", options: ["approve"] }];
""" + _FRESH_SNAPSHOT + """
answered.add("d1");
await click(cards()[0]);
step("settled_online");
NOW += 121000;
checkDecisionsConnection();
step("stale");
await decisionAnswerRefusal(new Error("decision.already_answered"), DECISIONS[1],
  cards()[1], cards()[1].querySelector(".mutation-receipt"));
NETWORK_DOWN = true;
await startChanges();
step("offline");
NETWORK_DOWN = false;
await startChanges();
step("fresh");
""")
        settled = [{"disabled": True, "marked": False}]
        self.assertEqual(steps["settled_online"]["buttons"][0], settled * 2)
        self.assertEqual(steps["stale"]["buttons"], [
            settled * 2, [{"disabled": True, "marked": True}] * 2,
            [{"disabled": True, "marked": True}]])
        self.assertEqual(steps["offline"]["label"], "Offline · data 2m 1s old")
        fresh = steps["fresh"]
        self.assertEqual(fresh["label"], "Online · data 0s old")
        self.assertEqual(fresh["buttons"], [
            settled * 2, settled * 2, [{"disabled": False, "marked": False}]])
        self.assertIn("Alice", fresh["receipts"][0])
        self.assertIn("Alice", fresh["receipts"][1])

    def test_connection_is_rechecked_on_events_on_a_timer_and_before_posting(self):
        self.assertIn('window.addEventListener("online", checkDecisionsConnection);', APP)
        self.assertIn('window.addEventListener("offline", () => noteDecisionsRead(null, true));', APP)
        self.assertRegex(APP, r"setInterval\(checkDecisionsConnection, \d{4}\);")
        render = _app_function("async function renderDecisions()")
        self.assertLess(render.index("if (!decisionsConnection().answerable)"),
                        render.index("await answer({ choice: option });"))
        self.assertLess(render.rindex("if (!decisionsConnection().answerable)"),
                        render.index("override_preflight: true"))


class DecisionClosedRefusalTests(unittest.TestCase):
    """An expired or access-revoked refusal closes the card with a named receipt."""

    def refused(self, message):
        return _run_cockpit(_TWO_DECISIONS + _FRESH_SNAPSHOT + f"""
refusals.set("d1", {json.dumps(message)});
await click(cards()[0]);
step("refused");
for (const button of buttonsOf(cards()[0])) if (!button.disabled) await button.listeners.click[0]({{ stopPropagation() {{}} }});
NOW += 5000;
await startChanges();
step("after_fresh_data");
""" + """
steps.reads = requests.filter(([method, path]) => method === "GET" && path === "/api/v1/decisions/d1").length;
""")

    def assert_closed(self, steps, receipt):
        closed = [{"disabled": True, "marked": False}] * 2
        for name in ("refused", "after_fresh_data"):
            self.assertEqual(steps[name]["buttons"], [closed, [{"disabled": False, "marked": False}] * 2], name)
            self.assertEqual(steps[name]["posts"], 1, name)
            self.assertEqual(steps[name]["receipts"][0], receipt, name)
        self.assertNotIn("Failed", steps["refused"]["receipts"][0])
        self.assertEqual(steps["reads"], 0)

    def test_expired_refusal_shows_an_expired_receipt_and_never_retries(self):
        self.assert_closed(self.refused('approval.expired {"expires_at": "2026-11-07T11:00:00Z"}'),
                           "Expired: this card's answer window passed. Nothing was recorded.")

    def test_project_forbidden_refusal_shows_access_revoked_and_never_retries(self):
        self.assert_closed(self.refused("project_forbidden "),
                           "Access revoked: this browser can no longer answer for this project. "
                           "Nothing was recorded.")

    def test_unauthorized_refusal_shows_access_revoked_and_never_retries(self):
        self.assert_closed(self.refused("unauthorized Bearer token revoked"),
                           "Access revoked: this browser is no longer authorized to answer. "
                           "Nothing was recorded.")

    def test_other_failures_keep_the_card_answerable(self):
        steps = self.refused("500 boom")
        self.assertEqual(steps["refused"]["buttons"][0], [{"disabled": False, "marked": False}] * 2)
        self.assertIn("Failed", steps["refused"]["receipts"][0])


# escapeHTML in shared.js goes through the DOM; this double escapes the same
# characters a browser's textContent -> innerHTML round trip does.
_ESCAPE_DOCUMENT = r"""
const document = { createElement: () => ({
  set textContent(value) { this.text = value; },
  get innerHTML() { return this.text.replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;"); } }) };
"""


def _render_payment_routes(view) -> str:
    harness = (SHARED + _ESCAPE_DOCUMENT
               + f"process.stdout.write(paymentRoutesMarkup({json.dumps(view)}));\n")
    result = subprocess.run(["node", "-e", harness], check=True,
                            text=True, capture_output=True)
    return result.stdout


def _pack_rows(markup: str) -> dict:
    return dict(re.findall(
        r'<div class="pack-row"><span class="pack-k">(.*?)</span>\s*'
        r'<span class="pack-v">(.*?)</span></div>', markup, re.S))


def _slot(engine, provider, model, kind):
    return {"engine": engine, "provider": provider, "model": model,
            "route": {"kind": kind}}


class PaymentRoutesCardTests(unittest.TestCase):
    """Each approval card's 'who pays' row: provider, engine, model, route."""

    @staticmethod
    def _view(planning, execution, review):
        return mission_payment_view({"engine_mix": {
            "planning": planning, "execution": execution, "execution_mode": "pinned",
            "execution_fallback_reason": None, "review": review,
            "review_mode": "pinned"}})

    def test_every_slot_carries_its_engines_provider_or_null(self):
        slots = self._view("claude", "codex", "grok")["slots"]
        self.assertEqual({name: slot["provider"] for name, slot in slots.items()},
                         {"planning": "anthropic", "execution": "openai",
                          "review": "xai"})
        slots = self._view(None, "claude", "opencode")["slots"]
        self.assertEqual({name: slot["provider"] for name, slot in slots.items()},
                         {"planning": None, "execution": "anthropic",
                          "review": None})
        self.assertIsNone(
            mission_payment_view({"engine": "opencode"})["slots"]["execution"]["provider"])

    def test_who_pays_row_lists_each_slot_and_auxiliary_sits_apart(self):
        rendered = _render_payment_routes({
            "slots": {
                "planning": _slot("claude", "anthropic", None, "provider_allowance"),
                "execution": _slot("claude", "anthropic", "claude-opus-5-5",
                                   "provider_allowance"),
                "review": _slot("opencode", None, None, "unknown"),
            },
            "auxiliary": ["review"],
        })
        rows = _pack_rows(rendered)
        self.assertEqual(list(rows), ["who pays", "auxiliary"])
        self.assertEqual(rows["who pays"].split("<br>"), [
            "planning: provider anthropic · engine claude · model not known"
            " · route provider allowance",
            "execution: provider anthropic · engine claude · model claude-opus-5-5"
            " · route provider allowance",
        ])
        self.assertEqual(rows["auxiliary"],
                         "review: provider not known · engine opencode"
                         " · model not known · route not known")
        self.assertNotIn("style=", rendered)

    def test_route_labels_and_escaping(self):
        rendered = _render_payment_routes({
            "slots": {
                "planning": _slot("grok", "xai", "grok-4", "api_charges"),
                "execution": _slot("<b>", None, "m&1", "agentos_charges"),
                "review": _slot(None, None, None, "invented_kind"),
            },
            "auxiliary": [],
        })
        rows = _pack_rows(rendered)
        self.assertEqual(rows["who pays"].split("<br>"), [
            "planning: provider xai · engine grok · model grok-4"
            " · route API charges, pay per use",
            "execution: provider not known · engine &lt;b&gt; · model m&amp;1"
            " · route Agent OS charges, pay per use",
            "review: provider not known · engine not known · model not known"
            " · route not known",
        ])

    def test_empty_auxiliary_renders_no_auxiliary_row_and_null_renders_nothing(self):
        view = {"slots": {"execution": _slot("codex", "openai", None,
                                             "provider_allowance")},
                "auxiliary": []}
        self.assertEqual(list(_pack_rows(_render_payment_routes(view))), ["who pays"])
        self.assertNotIn("auxiliary", _render_payment_routes(view))
        self.assertEqual(_render_payment_routes(None), "")

    def test_server_view_renders_through_the_shared_helper(self):
        rows = _pack_rows(_render_payment_routes(self._view(None, "claude", "opencode")))
        self.assertIn("execution: provider anthropic · engine claude", rows["who pays"])
        self.assertIn("review: provider not known · engine opencode · model not known"
                      " · route not known", rows["auxiliary"])

    def test_render_decisions_inserts_the_row_into_each_card(self):
        render = _app_function("async function renderDecisions()")
        self.assertIn("paymentRoutesMarkup(decision.payment_routes)", render)
        helper = re.search(r"function paymentRoutesMarkup\(view\) \{.*?\n\}",
                           SHARED, re.S).group(0)
        self.assertNotIn("style", helper)
        self.assertNotIn("style=", render)
        steps = _run_cockpit("""
escapeHTML = esc;
DECISIONS = [{ decision_id: "d1", title: "One", options: ["approve"], payment_routes: {
    slots: { execution: { engine: "codex", provider: "openai", model: null,
      route: { kind: "provider_allowance" } } }, auxiliary: [] } },
  { decision_id: "d2", title: "Two", options: ["approve"], payment_routes: null }];
""" + _FRESH_SNAPSHOT + """
steps.html = cards().map((card) => card.html);
""")
        first, second = steps["html"]
        self.assertIn('<div class="pack"><div class="pack-row"><span class="pack-k">'
                      'who pays</span>', first)
        self.assertIn("execution: provider openai · engine codex", first)
        self.assertNotIn("who pays", second)


if __name__ == "__main__":
    unittest.main()
