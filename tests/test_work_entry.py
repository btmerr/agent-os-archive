"""Socket-free proof of the consumer entry and Work/Build review loop."""

import json
from html import escape
from pathlib import Path
import re
import subprocess
import types
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from agentos import server
from agentos.build_product import (
    BUILDING,
    COULD_NOT_FINISH,
    FINISHED,
    NEEDS_YOU,
    PAUSED_LABEL,
    PIPELINE_PAUSED_REASON,
    project_build_detail,
    project_build_summary,
)
from agentos.delivery_cards import (
    PIPELINE_OPTION_EFFECTS,
    PIPELINE_OPTION_LABELS,
    PIPELINE_QUESTION,
    pipeline_payload,
)
from agentos.ids import ulid
from agentos.service import decision_option_effects
from agentos.storage.pipeline_choices import PAUSED as NATIVE_PAUSED
from agentos.work_product import WorkProduct, WorkProductError
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "agentos" / "web"
WORK_JS = (WEB / "work.js").read_text()
WORK_CSS = (WEB / "work.css").read_text()


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def section(start, end):
    return WORK_JS[WORK_JS.index(start):WORK_JS.index(end)]


def render_js(driver):
    # Execute the shipped renderers and handlers; no browser or socket needed.
    source = (WEB / "work-builds.js").read_text().replace("export ", "")
    source += "\nconst escapeHTML = escapeBuildHTML;\n"
    source += section("function externalActionHref(", "function setActiveNav(")
    source += section("function workTextKey(", "function canvasState(")
    source += section("function handoffMode(", "function buildStateClass(")
    source += section("const BUILD_RECOVERY_ACTIONS", "function announceStartResult(")
    source += "\nfunction renderProtectedAcceptance() { return ''; }\n"
    source += "function buildExplanationSection() { return ''; }\n"
    result = subprocess.run(
        ["node", "-e", source + "\n" + driver], text=True,
        capture_output=True, timeout=30, check=False)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


class WorkEntryRoutesTest(unittest.TestCase):
    def test_root_and_named_operator_routes(self):
        for route, name, marker in (
            ("/", "work.html", 'id="work-main"'),
            ("/work", "work.html", 'id="work-main"'),
            ("/work/", "work.html", 'id="work-main"'),
            ("/work-preview", "work.html", 'id="work-main"'),
            ("/operator", "index.html", 'id="command-center"'),
            ("/operator/", "index.html", 'id="command-center"'),
            ("/index.html", "index.html", 'id="command-center"'),
            ("/brain", "index.html", 'id="command-center"'),
        ):
            with self.subTest(route=route):
                request = Mock(command="GET")
                self.assertTrue(server._dispatch_get_route(
                    request, Mock(), urlsplit(route), server._AUTH_BROWSER))
                request._send_file.assert_called_once_with(
                    name, "text/html; charset=utf-8")
                self.assertIn(marker, (WEB / name).read_text())


class WorkBuildRenderingTest(unittest.TestCase):
    def test_open_build_is_native_navigation_and_planning_still_confirms(self):
        result = render_js(r'''
const elements = new Map();
const element = (selector) => {
  if (!elements.has(selector)) elements.set(selector, {
    value: '', listeners: {}, style: {}, textContent: '',
    addEventListener(kind, fn) { this.listeners[kind] = fn; },
    replaceChildren() {},
  });
  return elements.get(selector);
};
let html = '', currentWork, priorSuggestionState = null, dialogs = 0;
const main = {querySelector: s => s === '#handle-it' && !html.includes('id="handle-it"') ? null : element(s), querySelectorAll: () => []};
const dialog = {querySelector: element, showModal: () => { dialogs++; }};
const document = {createTextNode: x => x};
const sessionStorage = {getItem: () => 'unsaved context'};
const announcement = {};
const setActiveNav = () => {};
const bindViewSwitch = () => {};
const noteDraftKey = x => x;
const autopilotFor = () => false;
const workRevisionLane = () => ({});
const captureWorkRevisionRoute = () => ({});
const workRevisionResponseMatches = () => true;
let saves = 0;
const saveDraft = async () => { saves++; };
const work = {id: 'idea-source', title: 'Source', repository: 'widget', sections: [],
  related_builds: [{build_id: 'build-existing/id'}], source_ref: {kind: 'idea'},
  revision: {number: 2, digest: 'digest'}, accepted_suggestions: [], draft: ''};
html = noteMarkup(work);
bindNote(work);
const existing = {html, dialogs, saves, hasPlanningHandler: !!main.querySelector('#handle-it')};
work.related_builds = [];
html = noteMarkup(work);
bindNote(work);
(async () => {
  const button = main.querySelector('#handle-it');
  await button.listeners.click({currentTarget: button});
  console.log(JSON.stringify({existing, planning: {html, dialogs, saves,
    title: element('#handoff-title').textContent, confirm: element('#confirm-handoff').textContent}}));
})();
''')
        existing = result["existing"]
        self.assertIn('href="#/builds/existing%2Fid"', existing["html"])
        self.assertFalse(existing["hasPlanningHandler"])
        self.assertEqual((existing["dialogs"], existing["saves"]), (0, 0))
        planning = result["planning"]
        self.assertEqual((planning["dialogs"], planning["saves"]), (1, 1))
        self.assertEqual(planning["confirm"], "Start planning")
        self.assertIn("Ready to plan", planning["title"])
        # The only handoff request remains behind the explicit confirmation.
        confirmation = section('dialog?.querySelector("#confirm-handoff")',
                               'document.querySelectorAll(\n  "a.brand')
        self.assertIn("await handleWork(", confirmation)
        self.assertNotIn("handleWork(", section("function bindNote(", "function canvasState("))

    def render_build(self, **overrides):
        build = {
            "id": "build-1", "title": 'Long <title> "' * 100,
            "state_detail": "Review this candidate.",
            "source_work": {"id": "idea-source", "title": "Source request"},
            "proof_spine": [{"key": "verification", "status": "confirmed"}],
            "intent_trace": {
                "status": "complete", "criteria": [{"number": 1, "criterion": "Exact criterion"}],
                "owner_acceptance": {"status": "not_recorded", "eligible": True, "label": "Accept result"},
            },
            "outcome_receipt": {"delivered": "The candidate fixes entry navigation.",
                                "proof_levels": [{"key": "candidate", "status": "confirmed"}]},
        }
        build.update(overrides)
        return render_js("console.log(JSON.stringify(buildDetailMarkup(normalizeBuildDetail("
                         + json.dumps(build) + "))));")

    def test_result_checks_and_next_action_precede_collapsed_trace(self):
        html = self.render_build()
        positions = [html.index(value) for value in (
            'id="build-result-title"', 'id="build-check-summary"',
            'id="build-next-action"', 'class="proof-disclosure criterion-trace"',
            'class="intent-criteria"')]
        self.assertEqual(positions, sorted(positions))
        disclosure = re.search(r'<details[^>]*class="proof-disclosure criterion-trace"[^>]*>', html)[0]
        self.assertNotIn(" open", disclosure)
        self.assertLess(html.index('id="confirm-build-result"'), positions[3])
        self.assertIn("The candidate fixes entry navigation.", html)
        self.assertIn("Checks passed", html)
        self.assertNotIn("Confirmed", html)
        heading = re.search(r'<h1([^>]*)>(.*?)</h1>', html)
        self.assertLessEqual(len(heading[2].replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')), 110)
        self.assertIn("aria-label=", heading[1])
        self.assertIn("Full Build goal", html)
        self.assertIn(('Long &lt;title&gt; &quot;' * 100), html)

    def test_recorded_interpretation_labels_source_and_goal_inside_trace(self):
        html = self.render_build(intent_trace={
            "interpretation_delta": {
                "source_text": "Original <request>",
                "accepted_goal": "Accepted <goal>",
            },
        })
        interpretation = re.search(
            r'<section aria-labelledby="recorded-interpretation-title">.*?</section>',
            html, re.S)[0]
        self.assertIn('<h3 id="recorded-interpretation-title">Recorded interpretation</h3>', interpretation)
        self.assertIn('<dt>Recorded source</dt><dd>Original &lt;request&gt;</dd>', interpretation)
        self.assertIn('<dt>Accepted Build goal</dt><dd>Accepted &lt;goal&gt;</dd>', interpretation)
        self.assertIn("No source artifact is linked.", interpretation)
        trace_start = html.index('<details class="proof-disclosure criterion-trace">')
        self.assertLess(trace_start, html.index(interpretation))
        self.assertLess(html.index(interpretation), html.index("No acceptance criteria recorded"))
        self.assertNotIn("</details>", html[trace_start:html.index(interpretation)])
        missing = self.render_build(intent_trace={})
        for label in ("Recorded source", "Accepted Build goal"):
            self.assertIn(f'<dt>{label}</dt><dd>Not recorded</dd>', missing)

    def test_each_delivery_level_is_reported_independently(self):
        keys = ["candidate", "verified", "merged", "deployed", "accepted"]
        labels = ["Candidate produced", "Checks passed", "Merged", "Deployment observed", "Owner acceptance"]
        for reached in keys:
            with self.subTest(reached=reached):
                html = render_js("console.log(JSON.stringify(renderBuildResult({outcome_receipt: {proof_levels: "
                                 + json.dumps([{"key": key, "status": "confirmed" if key == reached else "not_recorded"} for key in keys])
                                 + "}, intent_trace: {owner_acceptance: {status: 'not_recorded'}}})));")
                for key, label in zip(keys, labels):
                    expected = "Reached" if key == reached else "Not reached — not recorded"
                    self.assertIn(f"<span>{label}</span><strong>{expected}</strong>", html)
                self.assertNotIn("Confirmed", html)
        html = self.render_build(proof_spine=[{"key": "verification", "status": "failed"}])
        self.assertIn("Checks: Failed", html)

    def test_source_link_and_empty_state(self):
        html = self.render_build()
        self.assertIn('href="#/work/idea-source">Source request</a>', html)
        self.assertNotIn("No source Work recorded", html)
        self.assertIn("No source Work recorded", self.render_build(source_work=None))
        self.assertNotIn("No source Work recorded", self.render_build(source_work={"id": "idea-source"}))

    def test_legacy_failed_projection_preserves_recorded_verification_failure(self):
        build = project_build_detail({
            "mission_id": "legacy-failed", "goal": "Fix entry navigation",
            "state": "FAILED", "displayed_state": "FAILED",
            "evidence": {"passed": False, "summary": "Checks failed"},
        })
        levels = {level["key"]: level["status"]
                  for level in build["outcome_receipt"]["proof_levels"]}
        self.assertEqual(levels["verified"], "not_recorded")
        verification = next(stage for stage in build["proof_spine"]
                            if stage["key"] == "verification")
        self.assertEqual(verification["status"], "failed")
        html = render_js("console.log(JSON.stringify(buildDetailMarkup(normalizeBuildDetail("
                         + json.dumps(build) + "))));")
        result = re.search(r'<section class="build-section build-result".*?</section>',
                           html, re.S)[0]
        self.assertIn("Checks: Failed", result)
        self.assertNotIn("Checks: Not recorded yet", result)
        self.assertIn("Checks failed", html)
        self.assertIn("<span>Checks passed</span><strong>Not reached — failed</strong>", result)
        for label in ("Candidate produced", "Merged", "Deployment observed", "Owner acceptance"):
            self.assertIn(f"<span>{label}</span><strong>Not reached — not recorded</strong>", result)
        self.assertNotIn("<strong>Reached</strong>", result)
        self.assertNotIn("Checks: Checks passed", result)

    def test_recorded_receipt_then_recorded_spine_status_precedence(self):
        statuses = ["failed", "confirmed", "not_applicable", "not_recorded"]
        receipt_labels = ["Not reached — failed", "Reached",
                          "Not reached — not applicable", "Not reached — not recorded"]
        proof_labels = ["Failed", "Checks passed", "Not applicable", "Not recorded yet"]
        mappings = [("verified", "verification", "Checks passed"),
                    ("merged", "merge", "Merged"),
                    ("deployed", "deploy", "Deployment observed"),
                    ("reviewed", "independent_review", "Independent review passed")]
        for receipt_status in statuses:
            for spine_status in statuses:
                with self.subTest(receipt=receipt_status, spine=spine_status):
                    build = {
                        "outcome_receipt": {"proof_levels": [
                            {"key": key, "status": receipt_status} for key, _, _ in mappings]},
                        "proof_spine": [{"key": stage, "status": spine_status}
                                        for _, stage, _ in mappings],
                    }
                    html = render_js("console.log(JSON.stringify(renderBuildResult("
                                     + json.dumps(build) + ")));")
                    expected = spine_status if receipt_status == "not_recorded" else receipt_status
                    index = statuses.index(expected)
                    for _, _, label in mappings[:3]:
                        self.assertIn(f"<span>{label}</span><strong>{receipt_labels[index]}</strong>", html)
                    self.assertIn(f"Checks: {proof_labels[index]}", html)
                    review_label = "Independent review passed" if expected == "confirmed" else proof_labels[index]
                    self.assertIn(f"Independent review: {review_label}", html)

    def test_display_title_truncates_by_code_point_and_keeps_full_title_accessible(self):
        title = "A" * 106 + "😀" + " longer tail"
        display = render_js("console.log(JSON.stringify(buildDisplayTitle("
                            + json.dumps(title) + ")));")
        self.assertEqual(display, "A" * 106 + "😀…")
        self.assertFalse(any(0xD800 <= ord(character) <= 0xDFFF for character in display))
        html = self.render_build(title=title)
        heading = re.search(r'<h1([^>]*)>(.*?)</h1>', html)
        self.assertEqual(heading[2], display)
        self.assertIn(f'title="{title}"', heading[1])
        self.assertIn(f'aria-label="{title}"', heading[1])
        self.assertIn(f'<summary>Full Build goal</summary><p>{title}</p>', html)


class BuildSourceWorkTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.work = WorkProduct(self.service)

    def node(self, kind, payload):
        return self.graph.put_node(kind, payload, {"creator": "test"})

    def real_mission(self, **payload):
        # A recorded Build that failed, walked through the real workflow.
        mission_id = ulid()
        mission = self.mission(mission_id, goal=payload.pop("goal", "Retain Build proof"), payload=payload)
        self.advance(mission_id, ("APPROVED", "approve"), ("RUNNING", "launch"),
                     ("FAILED", "provider_failed"))
        return mission

    def real_response(self, mission):
        request = Mock(command="GET")
        self.assertTrue(server._dispatch_get_route(request, self.service,
            urlsplit(f"/api/v1/builds/{mission.id}"), server._AUTH_BROWSER))
        request._send_json.assert_called_once()
        self.assertFalse(request._send_json.call_args.kwargs)
        return request._send_json.call_args.args[0]

    def test_real_detail_shortened_title_retains_authentic_accessible_goal(self):
        goal = ('Improve café navigation 😀 <safely> "for everyone". ' * 8
                + 'Preserve the complete original C02 journey and its remaining requirements.')
        view = self.real_response(self.real_mission(goal=goal))
        self.assertNotEqual(view["title"], goal)
        self.assertLessEqual(len(view["title"]), 89)
        self.assertEqual(view["goal"], goal)
        html = render_js("console.log(JSON.stringify(buildDetailMarkup(normalizeBuildDetail("
                         + json.dumps(view) + "))));")
        heading = re.search(r'<h1([^>]*)>(.*?)</h1>', html)
        self.assertEqual(heading[2], escape(view["title"], quote=True))
        self.assertIn(f'aria-label="{escape(goal, quote=True)}"', heading[1])
        self.assertIn(f'title="{escape(goal, quote=True)}"', heading[1])
        disclosure = re.search(r'<details class="build-request"><summary>Full Build goal</summary>.*?</details>', html)[0]
        self.assertIn(f'<p>{escape(goal, quote=True)}</p>', disclosure)
        self.assertNotIn(' open', disclosure)

    def test_real_missing_source_returns_build_proof_and_submitted_provenance(self):
        binding = {"work_id": "idea-genuinely-missing", "revision_id": "missing-revision",
                   "revision_digest": "sha256:submitted"}
        mission = self.real_mission(work_binding=binding)
        with self.assertRaises(WorkProductError) as missing:
            self.work.get(binding["work_id"])
        self.assertEqual(missing.exception.code, "work.not_found")
        before = server.BuildProduct(self.service).get(mission.id)
        view = self.real_response(mission)
        self.assertEqual(view["proof"], before["proof"])
        self.assertEqual(view["intent_trace"], before["intent_trace"])
        self.assertEqual(view["source_work"], {**before["source_work"], "available": False, "href": None})
        self.assertEqual(dict(self.graph.require(mission.id).payload)["work_binding"], binding)
        html = render_js("console.log(JSON.stringify(buildDetailMarkup(normalizeBuildDetail("
                         + json.dumps(view) + "))));")
        self.assertIn("Source Work — unavailable", html)
        self.assertIn("Submitted revision: sha256:submitted", html)
        self.assertNotIn('href="#/work/', html)
        self.assertIn("Full proof and delivery history", html)

    def test_source_enrichment_only_absorbs_work_not_found(self):
        source = self.work.create(text="Recorded source", repo_root="/repos/widget", actor="test")
        mission = self.real_mission(work_binding={"work_id": source["work_id"],
            "revision_id": source["revision"]["id"], "revision_digest": source["revision"]["digest"]})
        for error in (WorkProductError("work.not_found", "Gone"),
                      WorkProductError("work.forbidden", "Denied"), OSError("Storage unavailable")):
            with self.subTest(error=str(error)), patch.object(WorkProduct, "get", side_effect=error):
                if getattr(error, "code", None) == "work.not_found":
                    view = self.real_response(mission)
                    self.assertFalse(view["source_work"]["available"])
                    self.assertEqual(view["source_work"]["revision_digest"], source["revision"]["digest"])
                else:
                    with self.assertRaises(type(error)) as raised:
                        self.real_response(mission)
                    self.assertIs(raised.exception, error)

    def response(self, mission):
        request = Mock(command="GET")
        with patch.object(server, "BuildProduct") as product:
            product.return_value.get.return_value = {"id": mission.id, "source_work": None}
            self.assertTrue(server._dispatch_get_route(request, self.service,
                urlsplit(f"/api/v1/builds/{mission.id}"), server._AUTH_BROWSER))
        return request._send_json.call_args.args[0]

    def test_legacy_planning_source_returns_resolvable_work(self):
        source = self.work.create(text="Fix entry", repo_root="/repos/widget", actor="test")
        conversation = self.node("Conversation", {"status": "proposed"})
        mission = self.node("Mission", {"goal": "Fix entry"})
        self.graph.put_edge(conversation.id, source["source_ref"]["id"], "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        linked = self.response(mission)["source_work"]
        self.assertEqual(linked["id"], source["work_id"])
        self.assertEqual(self.work.get(linked["id"])["work_id"], source["work_id"])
        self.assertEqual(linked["title"], "Fix entry")

    def test_inherited_revision_binding_links_to_stable_work(self):
        source = self.work.create(text="Original request", repo_root="/repos/widget", actor="test")
        revised = self.work.revise(source["work_id"], base_revision_digest=source["revision"]["digest"], title="Revised request")
        conversation = self.node("Conversation", {"work_binding": {"work_id": f"idea-{revised['revision']['id']}"}})
        mission = self.node("Mission", {"goal": "Revised request"})
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        linked = self.response(mission)["source_work"]
        self.assertEqual(linked["id"], source["work_id"])
        self.assertEqual(self.work.get(linked["id"])["work_id"], source["work_id"])
        self.assertEqual(linked["title"], "Revised request")

    def test_direct_binding_preserves_submitted_revision(self):
        source = self.work.create(text="Bound request", repo_root="/repos/widget", actor="test")
        mission = self.node("Mission", {"goal": "Bound request", "work_binding": {
            "work_id": source["work_id"], "revision_id": source["revision"]["id"],
            "revision_digest": source["revision"]["digest"],
        }})
        view = {"id": mission.id, "source_work": {"id": source["work_id"],
                "revision_digest": source["revision"]["digest"]}}
        server._resolve_build_source_work(self.service, view)
        self.assertEqual(view["source_work"]["id"], source["work_id"])
        self.assertEqual(view["source_work"]["revision_digest"], source["revision"]["digest"])
        self.assertEqual(view["source_work"]["title"], "Bound request")

    def test_authored_title_uses_work_projection_and_preserves_submitted_metadata(self):
        source = self.work.create(text="Original request", repo_root="/repos/widget", actor="test")
        title = "Improve café navigation 😀. Preserve this authored second sentence."
        revised = self.work.revise(source["work_id"],
            base_revision_digest=source["revision"]["digest"], title=title,
            content={"sections": [{"heading": "Context", "body": "Different planning text"}]})
        binding = {"work_id": source["work_id"],
                   "revision_id": source["revision"]["id"],
                   "revision_digest": source["revision"]["digest"]}
        mission = self.node("Mission", {"goal": "Accepted Build goal", "work_binding": binding})
        recorded = {"id": source["work_id"], "title": "Old title",
                    "revision_id": binding["revision_id"],
                    "revision_digest": binding["revision_digest"], "href": "#/recorded-source"}
        view = {"id": mission.id, "source_work": recorded.copy()}
        server._resolve_build_source_work(self.service, view)
        self.assertEqual(revised["title"], title)
        self.assertEqual(view["source_work"], {**recorded, "title": title})
        self.assertNotEqual(revised["revision"]["digest"], binding["revision_digest"])

    def test_legacy_idea_and_conversation_titles_use_supported_work_data(self):
        for kind, payload, edge, expected in (
            ("Idea", {"text": "Legacy source request"}, "derived_from", "Legacy source request"),
            ("Conversation", {"turns": [
                {"role": "oracle", "text": "Oracle suggestion"},
                {"role": "owner", "text": "Plan café navigation 😀"},
            ]}, "proposes", "Plan café navigation 😀"),
            ("Conversation", {}, "proposes", "Untitled Work"),
        ):
            with self.subTest(kind=kind, payload=payload):
                source = self.node(kind, payload)
                mission = self.node("Mission", {"goal": "Accepted Build goal"})
                if kind == "Idea":
                    self.graph.put_edge(mission.id, source.id, edge)
                else:
                    self.graph.put_edge(source.id, mission.id, edge)
                linked = self.response(mission)["source_work"]
                self.assertEqual(linked, {"id": f"{kind.lower()}-{source.id}", "title": expected})
                self.assertEqual(linked["title"], self.work.get(linked["id"])["title"])

    def test_missing_mission_and_unresolved_recorded_source_preserve_provenance(self):
        mission = self.node("Mission", {"goal": "Standalone"})
        conversation = self.node("Conversation", {"turns": [{"role": "owner", "text": "Other source"}]})
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        for mission_id in (mission.id, "missing-mission"):
            with self.subTest(mission_id=mission_id):
                recorded = {"id": "idea-missing", "title": "Recorded source", "revision_digest": "submitted"}
                view = {"id": mission_id, "source_work": recorded.copy()}
                server._resolve_build_source_work(self.service, view)
                expected = recorded if mission_id == "missing-mission" else {
                    **recorded, "available": False, "href": None}
                self.assertEqual(view["source_work"], expected)
        view = {"id": "missing-mission", "source_work": None}
        server._resolve_build_source_work(self.service, view)
        self.assertIsNone(view["source_work"])

    def test_source_absence_and_conversation_work(self):
        mission = self.node("Mission", {"goal": "Standalone"})
        self.assertIsNone(self.response(mission)["source_work"])
        conversation = self.node("Conversation", {"goal": "Plan request"})
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        linked = self.response(mission)["source_work"]
        self.assertEqual(linked["id"], f"conversation-{conversation.id}")
        self.assertEqual(self.work.get(linked["id"])["work_id"], linked["id"])


#: The pipeline-recovery copy Agent OS recorded onto Decision nodes before
#: this change. Those cards stay in the append-only graph exactly as
#: recorded, so the correction has to happen in the Build projection.
RECORDED_PIPELINE_CARD = {
    "kind": "pipeline_recovery",
    "title": "Build verification was interrupted",
    "question": "Resume verification and review once?",
    "why_now": ("Agent OS restarted before this Build finished its "
                "verification. Nothing was replayed."),
    "options": ["resume", "defer", "abandon"],
    "option_effects": {
        "resume": ("Continues verification and review once using the same "
                   "run and surviving candidate."),
        "defer": "Keeps this Build paused. No pipeline stage runs automatically.",
        "abandon": ("Records an honest verification failure and ends this "
                    "attempt. The candidate worktree is retained as recovery "
                    "material; nothing is replayed."),
    },
    "default": "none",
    "consequence_if_ignored": ("The Build remains paused; verification and "
                               "review do not restart automatically."),
}


def escape_markup(value):
    """Escape exactly as the shipped renderer's escapeBuildHTML does."""
    return (str(value).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#039;"))


def paused_record(state="VERIFYING", **extra):
    """The mission row the native defer answer leaves behind."""
    return {
        "mission_id": "M-paused", "goal": "Improve the Builds screen",
        "state": state, "displayed_state": state, "run_id": "R-1",
        "blocked_reason": NATIVE_PAUSED,
        "repository": {"slug": "acme/app", "root": "/repos/app"},
        "updated_at": "2026-10-01T12:00:00Z", **extra,
    }


def open_card(payload):
    """The open-decision entry service.open_decisions() builds from a card."""
    return {
        "decision_id": "D-pipeline", "mission_id": "M-paused",
        "option_labels": dict(payload.get("option_labels") or {}),
        "option_effects": {**decision_option_effects(payload["options"]),
                           **payload["option_effects"]},
        **{key: payload[key] for key in (
            "kind", "title", "question", "why_now", "options", "default",
            "consequence_if_ignored")},
    }


def native_card(state="VERIFYING"):
    """A card built by the real native payload for an interrupted stage."""
    mission = types.SimpleNamespace(
        id="M-paused", payload={"goal": "Improve the Builds screen"})
    return pipeline_payload(
        mission, {"state": state, "run_id": "R-1"},
        episode="R-1:" + state + ":0", observed_at=0)


class PausedPipelineBuildTest(unittest.TestCase):
    """A Build the owner paused must read as paused, not as progress."""

    def test_projection_reason_is_the_exact_native_paused_reason(self):
        self.assertEqual(PIPELINE_PAUSED_REASON, NATIVE_PAUSED)

    def test_paused_summary_and_detail_report_paused_and_no_automatic_stage(self):
        for state in ("VERIFYING", "REVIEWING"):
            with self.subTest(state=state):
                record = paused_record(state)
                views = [project_build_summary(record),
                         project_build_detail(record)]
                for view in views:
                    self.assertEqual(view["state"], BUILDING)
                    self.assertEqual(view["activity_label"], PAUSED_LABEL)
                    self.assertEqual(view["state_detail"], NATIVE_PAUSED)
                    self.assertIn("no stage will run automatically",
                                  view["state_detail"])
                    self.assertNotIn("moving this Build forward",
                                     view["state_detail"])
                    self.assertFalse(view["needs_you"])
                detail = views[1]
                # A recorded pause is not owner work and not a result.
                self.assertIsNone(detail["current_action"])
                self.assertIsNone(detail["result_action"])
                self.assertIsNone(detail["outcome_receipt"])
                self.assertEqual(detail["recovery"]["reason"], NATIVE_PAUSED)
                self.assertNotIn("action", detail["recovery"])

    def test_paused_reason_changes_no_delivery_evidence(self):
        record = paused_record()
        running = {key: value for key, value in record.items()
                   if key != "blocked_reason"}
        paused = project_build_detail(record)
        active = project_build_detail(running)
        self.assertEqual(active["activity_label"], BUILDING)
        self.assertEqual(active["state_detail"],
                         "Agent OS is moving this Build forward.")
        evidence = ("proof", "intent_trace", "delivery_action", "stage_progress",
                    "outcome_receipt", "result_action", "specification")
        for key in evidence:
            self.assertEqual(paused.get(key), active.get(key), key)
        stages = {stage["key"]: stage for stage in paused["proof_spine"]}
        other = {stage["key"]: stage for stage in active["proof_spine"]}
        for key in ("verification", "independent_review", "merge", "deploy"):
            self.assertEqual(stages[key], other[key], key)
        # The pause is honest unresolved work, never a claimed failure,
        # completion, or delivery.
        self.assertEqual(stages["unresolved_risk"]["unresolved_work"],
                         [NATIVE_PAUSED])
        self.assertEqual(stages["unresolved_risk"]["residual_risk"], [])

    def test_stale_paused_reason_never_relabels_an_advanced_record(self):
        for state, expected_state, expected_label, detail_text in (
            ("DRAFT_READY", "Ready to review", "Ready to review",
             "A delivered change is ready to review."),
            ("MERGED", FINISHED, FINISHED, "The result is recorded as merged."),
            ("FAILED", COULD_NOT_FINISH, COULD_NOT_FINISH,
             "This Build ended without a finished result."),
        ):
            with self.subTest(state=state):
                record = paused_record(state, merged=state == "MERGED")
                summary = project_build_summary(record)
                detail = project_build_detail(record)
                self.assertEqual(summary["state"], expected_state)
                self.assertEqual(summary["activity_label"], expected_label)
                self.assertEqual(summary["state_detail"], detail_text)
                self.assertNotEqual(summary["activity_label"], PAUSED_LABEL)
                self.assertIsNone(detail["recovery"]["reason"])

    def test_unrelated_active_records_keep_their_own_presentation(self):
        running = project_build_summary(
            paused_record(blocked_reason=None))
        self.assertEqual(running["activity_label"], BUILDING)
        self.assertEqual(running["state_detail"],
                         "Agent OS is moving this Build forward.")
        waiting = project_build_summary({
            **paused_record("APPROVED", blocked_reason="queued: no capacity"),
            "admission": {"status": "queued"}})
        self.assertEqual(waiting["activity_label"], "Waiting to start")
        self.assertEqual(
            waiting["state_detail"],
            "Approval is recorded. Waiting for Agent OS to start this Build.")

    def test_an_open_card_still_reads_as_needs_you_not_as_paused(self):
        # The pause label must never pre-empt genuine open owner work.
        detail = project_build_detail(
            paused_record(), open_decisions=[open_card(native_card())])
        self.assertEqual(detail["state"], NEEDS_YOU)
        self.assertEqual(detail["activity_label"], NEEDS_YOU)
        self.assertTrue(detail["needs_you"])


class PipelineRecoveryCardCopyTest(unittest.TestCase):
    """Recovery copy describes a conditional continuation, not a resume."""

    def action(self, payload):
        return project_build_detail(
            paused_record(), open_decisions=[open_card(payload)],
        )["current_action"]

    def test_native_payload_keeps_the_exact_option_contract(self):
        for state in ("VERIFYING", "REVIEWING"):
            with self.subTest(state=state):
                payload = native_card(state)
                self.assertEqual(payload["options"],
                                 ["resume", "defer", "abandon"])
                self.assertEqual(payload["default"], "none")
                self.assertEqual(payload["pipeline_stage"], state)
                self.assertEqual(payload["pipeline_episode"], f"R-1:{state}:0")
                self.assertEqual(payload["option_labels"],
                                 PIPELINE_OPTION_LABELS)
                self.assertEqual(payload["option_effects"],
                                 PIPELINE_OPTION_EFFECTS)
                self.assertIn("Nothing was replayed", payload["why_now"])
                self.assertIn("unresolved", payload["why_now"])

    def test_new_and_recorded_cards_project_the_same_truthful_contract(self):
        for name, payload in (("native", native_card()),
                              ("recorded", RECORDED_PIPELINE_CARD)):
            with self.subTest(card=name):
                action = self.action(payload)
                self.assertEqual(action["options"],
                                 ["resume", "defer", "abandon"])
                self.assertEqual(action["default"], "none")
                self.assertEqual(action["option_labels"],
                                 PIPELINE_OPTION_LABELS)
                self.assertEqual(action["option_effects"],
                                 PIPELINE_OPTION_EFFECTS)
                self.assertEqual(action["question"], PIPELINE_QUESTION)
                self.assertEqual(action["title"],
                                 "Decide how to continue this Build")
                # Continuation is attempted, never promised or automatic.
                self.assertIn("one attempt", action["option_effects"]["resume"])
                self.assertIn("refuses that attempt",
                              action["option_effects"]["resume"])
                self.assertIn("outcome is unresolved",
                              action["option_effects"]["resume"])
                self.assertIn("automatic-fix budget is exhausted",
                              action["option_effects"]["resume"])
                self.assertIn("No pipeline stage runs automatically",
                              action["option_effects"]["defer"])
                self.assertIn("honest verification failure",
                              action["option_effects"]["abandon"])
                for choice in action["options"]:
                    effect = action["option_effects"][choice]
                    # Answering is a recorded mutation, not a status read.
                    self.assertIn("Records", effect)
                    self.assertNotIn("refresh", effect.casefold())
                    self.assertNotIn("status check", effect.casefold())

    def test_recorded_card_keeps_its_recorded_explanation(self):
        action = self.action(RECORDED_PIPELINE_CARD)
        self.assertEqual(action["why_now"],
                         RECORDED_PIPELINE_CARD["why_now"])
        self.assertNotIn(
            RECORDED_PIPELINE_CARD["option_effects"]["resume"],
            action["option_effects"].values())
        # Nothing in the projection rewrites the stored Decision payload.
        self.assertEqual(RECORDED_PIPELINE_CARD["question"],
                         "Resume verification and review once?")

    def test_other_recovery_cards_keep_their_own_recorded_copy(self):
        quota = {
            "decision_id": "D-quota", "mission_id": "M-paused",
            "kind": "github_quota_recovery", "title": "Reviewed change",
            "question": "Make one merge attempt now?", "why_now": "Quota ended.",
            "options": ["resume", "defer"],
            "option_labels": {"resume": "Merge once", "defer": "Keep open"},
            "option_effects": {"resume": "Runs one merge attempt.",
                               "defer": "Keeps this Build paused."},
            "default": "none",
        }
        action = project_build_detail(
            paused_record("DRAFT_READY"), open_decisions=[quota],
        )["current_action"]
        self.assertEqual(action["option_labels"], quota["option_labels"])
        self.assertEqual(action["option_effects"], quota["option_effects"])
        self.assertEqual(action["question"], quota["question"])
        self.assertEqual(action["title"], "Resume Build")


class PausedBuildRenderingTest(unittest.TestCase):
    """The shipped renderer shows the corrected projection as it is."""

    def markup(self, detail):
        return render_js("console.log(JSON.stringify(buildDetailMarkup("
                         "normalizeBuildDetail(" + json.dumps(detail) + "))));")

    def test_paused_detail_renders_paused_and_claims_no_progress(self):
        for state in ("VERIFYING", "REVIEWING"):
            with self.subTest(state=state):
                html = self.markup(project_build_detail(paused_record(state)))
                self.assertIn(
                    '<span class="build-state state-text-paused">Paused</span>',
                    html)
                self.assertIn(escape_markup(NATIVE_PAUSED), html)
                self.assertNotIn("moving this Build forward", html)
                self.assertNotIn("Your decision is needed below.", html)
                self.assertNotIn("data-decision-choice", html)

    def test_recovery_controls_keep_every_option_in_the_shipped_markup(self):
        for name, payload in (("native", native_card()),
                              ("recorded", RECORDED_PIPELINE_CARD)):
            with self.subTest(card=name):
                detail = project_build_detail(
                    paused_record(), open_decisions=[open_card(payload)])
                html = self.markup(detail)
                options = html[html.index('<div class="decision-options">'):]
                positions = []
                for choice in ("resume", "defer", "abandon"):
                    marker = f'data-decision-choice="{choice}"'
                    self.assertIn(marker, options)
                    positions.append(options.index(marker))
                    self.assertIn(
                        "<strong>"
                        + escape_markup(PIPELINE_OPTION_LABELS[choice])
                        + "</strong>", options)
                    self.assertIn(
                        "<small>"
                        + escape_markup(PIPELINE_OPTION_EFFECTS[choice])
                        + "</small>", options)
                self.assertEqual(positions, sorted(positions))
                # No bare verb and no stale promise survives projection.
                self.assertNotIn("<strong>abandon</strong>", options)
                self.assertNotIn("Resume verification and review once?", html)
                self.assertNotIn(
                    escape_markup(
                        RECORDED_PIPELINE_CARD["option_effects"]["resume"]),
                    html)
                self.assertIn(escape_markup(PIPELINE_QUESTION), html)
                self.assertIn("Your answer is recorded immediately.", html)
                self.assertIn("unresolved", options)
                self.assertIn("automatic-fix budget is exhausted", options)
                # The existing responsive control markup is unchanged.
                self.assertIn(
                    '<span class="decision-commit" aria-hidden="true">Choose'
                    "</span>", options)
                self.assertNotIn("disabled", options[:options.index("</div>")])

    def test_decision_controls_keep_their_wrapping_rules(self):
        self.assertIn(".decision-options { display: grid;", WORK_CSS)
        self.assertIn(
            ".decision-options button > span:first-child { display: grid;",
            WORK_CSS)
        self.assertIn(".decision-options button small { display: block;",
                      WORK_CSS)
        rules = WORK_CSS[WORK_CSS.index(".decision-options {"):
                         WORK_CSS.index(".decision-commit {")]
        self.assertNotIn("nowrap", rules)

    def test_paused_summary_reaches_the_list_renderer_unchanged(self):
        summary = project_build_summary(paused_record())
        row = render_js("console.log(JSON.stringify(normalizeBuildSummary("
                        + json.dumps(summary) + ")));")
        self.assertEqual(row["activityLabel"], PAUSED_LABEL)
        self.assertEqual(row["state"], BUILDING)
        self.assertEqual(row["state_detail"], NATIVE_PAUSED)
        self.assertFalse(row["needs_you"])
