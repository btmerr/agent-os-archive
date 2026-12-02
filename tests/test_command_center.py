from pathlib import Path
import re
import unittest

from agentos.oracle.jobs import Jobs
from agentos.storage.conversations import ConversationStore
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "agentos/web/index.html").read_text()
CSS = (ROOT / "agentos/web/style.css").read_text()
JS = (ROOT / "agentos/web/app.js").read_text()
BRAIN_JS = (ROOT / "agentos/web/brain.js").read_text()
PROOF = (ROOT / "tools/verify_mission_collection_browser.py").read_text()


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class CommandCenterContractTest(unittest.TestCase):
    def test_brain_uses_isolated_assistant_and_operator_surfaces(self):
        for value in (
                'data-brain-role="assistant"', 'data-brain-role="operator"',
                'id="brain-goal-dialog"', 'id="brain-message-mode"',
                'value="follow_up"', 'value="steer"',
                'id="brain-compose-label"'):
            self.assertIn(value, HTML)
        for value in (
                'status.roles?.assistant', 'status.roles?.operator',
                'thread.roles?.assistant', 'thread.roles?.operator',
                'agent_role: sentRole',
                'entry.in_reply_to === pendingAssistantTurnId',
                '&& activeBrainRole === "operator"',
                'brainDrafts[activeBrainRole]',
                'setBrainReceipt(sentRole',
                'brainDraftVersions[sentRole] === sentDraftVersion'):
            self.assertIn(value, JS)
        self.assertIn('Previous Brain history', BRAIN_JS)
        self.assertIn('brain-repository', BRAIN_JS)
        self.assertIn('/repo &lt;name&gt;', BRAIN_JS)
        self.assertIn('autopilot.repository ||', BRAIN_JS)
        self.assertIn('window.BrainDashboardUI.renderRole', JS)
        self.assertFalse((ROOT / "agentos/web/brain.html").exists())

    def test_settled_truth_browser_proof_uses_production_assets(self):
        for value in ('"merged"', '"superseded"', '"MERGED"',
                      '"SUPERSEDED"', '"observations.json"'):
            self.assertIn(value, PROOF)
        self.assertIn("WEB_ROOT = REPO_ROOT / \"agentos\" / \"web\"", PROOF)
        self.assertIn("selectedMission", PROOF)
        self.assertIn("1440, 900", PROOF)
        self.assertIn("390, 844", PROOF)
    def test_four_zones_and_compact_destinations(self):
        for value in ("icon-rail", "inbox-spine", "object-surface", "fleet-rail"):
            self.assertIn(f'id="{value}"', HTML)
        self.assertEqual(re.findall(r'data-command-view="([^"]+)"',
            re.search(r'<nav id="tabbar".*?</nav>', HTML, re.S).group()),
            ["inbox", "fleet", "missions", "backlog", "system"])
        for label in ("Director", "Missions", "Backlog", "System"):
            self.assertIn(f'title="{label}"', HTML)
        tabbar = re.search(r'<nav id="tabbar".*?</nav>', HTML, re.S).group()
        self.assertEqual(re.findall(r'<button[^>]*>([^<]+)</button>', tabbar),
                         ["Brain", "Fleet", "Missions", "Backlog", "System"])

    def test_compact_brain_is_focused_and_missions_owns_attention(self):
        self.assertIn(
            'missions: ["decisions-panel", "missions-panel", "workbench"]', JS)
        self.assertIn('surface.appendChild($("decisions-panel"))', JS)
        self.assertIn(
            '"compact-panel-inactive", MOBILE.matches && compactView !== "missions"',
            JS,
        )
        self.assertIn('missions: "Needs you and mission history"', JS)
        self.assertIn('MOBILE.matches ? "BRAIN" : "DIRECTOR"', JS)
        self.assertIn('data-command-view="inbox" class="active">Brain</button>', HTML)

    def test_only_one_layout_breakpoint(self):
        self.assertIn("const COMPACT_BREAKPOINT = 1000", JS)
        widths = re.findall(r"@media \(width < (\d+)px", CSS)
        self.assertEqual(set(widths), {"1000"})
        self.assertNotIn("720px", CSS + JS)

    def test_backlog_is_list_first_with_focused_capture_dialog(self):
        for value in ('id="backlog-create"', 'aria-haspopup="dialog"',
                      'id="backlog-create-dialog"',
                      'aria-labelledby="backlog-create-title"',
                      'id="backlog-text" rows="4" required'):
            self.assertIn(value, HTML)
        self.assertIn('backlogDialog.showModal()', JS)
        self.assertIn('$("backlog-create-form").addEventListener("submit"', JS)
        self.assertNotIn("phone capture comes before the queue", CSS)
        self.assertIn("Backlog stays list-first", CSS)

    def test_advanced_idea_planning_uses_a_focused_dialog(self):
        for value in ('id="idea-open"', 'id="idea-dialog"',
                      'aria-labelledby="idea-dialog-title"',
                      'id="idea-cancel"'):
            self.assertIn(value, HTML)
        self.assertIn('ideaDialog.showModal()', JS)
        idea_panel = re.search(
            r'<section class="panel" id="idea-panel">(.*?)</section>',
            HTML, re.S).group(1)
        self.assertIn('aria-haspopup="dialog"', idea_panel)
        self.assertNotRegex(idea_panel, r'^\s*<textarea')

    def test_brain_goal_is_separate_from_message_action_row(self):
        html = HTML
        heading = html.split('class="director-compose-heading"', 1)[1].split(
            '</div>', 1)[0]
        action_row = html.split('class="director-compose-heading"', 1)[1].split(
            '<div class="row">', 1)[1].split('</div>', 1)[0]
        self.assertIn('id="brain-goal-open"', heading)
        self.assertNotIn('id="brain-goal-open"', action_row)
        self.assertIn('id="brain-message"', action_row)
        self.assertIn('type="submit"', action_row)

    def test_desktop_rail_changes_the_work_surface(self):
        self.assertIn('focusedDesktop = !MOBILE.matches', JS)
        self.assertIn('"command-panel-inactive"', JS)
        self.assertIn(".command-panel-inactive { display:none !important; }", CSS)
        self.assertIn('backlog: "Backlog"', JS)
        self.assertNotIn('backlog: "Queued ideas"', JS)
        self.assertIn('active = new Set(["workbench", "conversation-panel"])', JS)
        self.assertIn('"jobs-panel"', JS)
        self.assertIn('"planning-panel"', JS)
        system_bucket = re.search(
            r'const COMPACT_SURFACE_PANELS = \{(.*?)\n\};', JS, re.S).group(1)
        self.assertIn('"jobs-panel"', system_bucket)
        self.assertIn('"planning-panel"', system_bucket)
        self.assertNotIn("legacy-launcher", HTML + JS + CSS)
        self.assertNotIn("focusedLegacyPanel", JS)
        self.assertNotIn("data-legacy", HTML + JS)

    def test_backlog_rows_keep_expert_routing_controls_disclosed(self):
        self.assertIn('document.createElement("details")', JS)
        self.assertIn('<summary class="backlog-summary">', JS)
        self.assertIn('class="backlog-detail"', JS)
        self.assertIn('<details class="backlog-options">', JS)
        self.assertIn('class="backlog-options-show">Show planning options', JS)
        self.assertIn('class="backlog-options-hide">Hide planning options', JS)
        self.assertIn('<button class="primary backlog-plan">Start planning</button>', JS)
        self.assertIn(".backlog-item { cursor:default; padding:0; overflow:clip; }", CSS)
        self.assertIn("-webkit-line-clamp:2", CSS)
        self.assertIn(".backlog-item[open] .backlog-hide", CSS)

    def test_backlog_rows_can_retire_an_idea_with_a_recorded_reason(self):
        for value in ('class="backlog-retire"',
                      'class="backlog-retire-show">Show more actions',
                      'class="backlog-retire-hide">Hide more actions',
                      'Removing an idea keeps it in history.',
                      'class="backlog-retire-reason" required',
                      'class="backlog-retire-error" aria-live="polite"',
                      'const retirementReason = reason.value.trim()',
                      '/retire', 'Idea removed from Backlog.'):
            self.assertIn(value, JS)
        self.assertIn(".backlog-retire summary", CSS)

    def test_keyboard_shortcuts_ignore_entry_contexts(self):
        self.assertIn('input, textarea, select, [contenteditable=true]', JS)
        for key in ('"j"', '"k"', '"a"', '"d"'):
            self.assertIn(key, JS)


class CommandCenterProducerTest(NativeGraphCase):
    """The card fields the command center reads, from real native producers."""

    def setUp(self):
        super().setUp()
        self.raw = str(self.root.resolve())
        self.service = self.make_service()

    def repository(self):
        return {"root": self.raw, "slug": "agentos/test", "base_branch": "main",
                "base_commit": "a" * 40}

    def test_card_fields_are_present_in_real_producer_projections(self):
        service = self.service
        active = self.mission("active-fixture", goal="active producer fixture",
                              payload={"repository": self.repository()})
        self.mission("settled-fixture", goal="history producer fixture",
                     payload={"outcome": "proved", "repository": self.repository()})
        self.advance("settled-fixture", ("APPROVED", "approve"), ("RUNNING", "launch"),
                     ("FAILED", "provider_failed"))
        conversation = self.graph.put_node("Conversation", {
            "engine": "codex", "engine_mix": {"planning": "codex"},
            "turns": [{"role": "user", "text": "source idea"},
                      {"role": "oracle", "text": "oracle response"}]},
            {"creator": "test"})
        ConversationStore(self.database).bind(
            self.scope, self.project, conversation.id, expected_version=-1,
            key=f"bind:{conversation.id}")
        mission = next(row for row in service.list_missions()
                       if row["mission_id"] == active.id)
        history = service.history()["results"][0]
        planning = service.open_conversations()[0]
        jobs = Jobs(service)
        job_id = jobs.submit(kind="new_idea", request={"idea_text": "job source"},
                             meta={"idea": "job source", "engine": "codex",
                                   "actor": "brian"}, launch=False)
        job = next(row for row in jobs.snapshot() if row["job_id"] == job_id)
        self.assertTrue({"mission_id", "state", "merged", "blocked_reason",
                         "goal", "event_count", "updated_at"} <= mission.keys())
        self.assertTrue({"mission_id", "displayed_state", "goal", "outcome",
                         "repository_root", "repository_slug", "updated_at"} <= history.keys())
        self.assertTrue({"conversation_id", "idea", "last_oracle", "engine",
                         "engine_mix", "updated_at"} <= planning.keys())
        self.assertTrue({"job_id", "kind", "status", "elapsed_seconds", "meta",
                         "error", "association"} <= job.keys())
        self.assertNotIn("events", job)  # renderer's tested optional empty state

    def test_page_envelope_feeds_the_same_card_fields(self):
        self.mission("page-fixture", goal="page card fixture",
                     payload={"engine": "codex", "repository": self.repository()})
        page = self.service.mission_summary_page()
        row = page["missions"][0]
        # The command center's queue/admission/merged/blocked/delta cards
        # read exactly these, now over the page envelope.
        self.assertTrue({"mission_id", "mission_ref", "state", "merged",
                         "blocked_reason", "goal", "admission", "event_count",
                         "updated_at", "repository", "engine"} <= row.keys())
        self.assertEqual(set(row["repository"]), {"root", "slug"})
        self.assertEqual(row["engine"], "codex")
        self.assertEqual(set(page["pagination"]),
                         {"limit", "returned", "total", "has_more",
                          "next_cursor", "truncated"})


class MissionReaderResilienceTest(unittest.TestCase):
    """The compact Inbox/Missions reader isolates and narrates failure."""

    def test_missions_reader_isolates_failure_from_the_refresh_cycle(self):
        # renderMissions must swallow its own error (like renderFleet) so the
        # shared Promise.all cannot be aborted by a missions fetch failure.
        reader = re.search(r"async function renderMissions\(\).*?\n}", JS, re.S).group()
        self.assertIn("try {", reader)
        self.assertIn("} catch", reader)
        self.assertNotIn("throw", reader)

    def test_cold_failure_never_renders_a_false_empty_state(self):
        # "No active missions" is gated behind a successful load; a cold
        # failure renders a named, retryable error instead.
        self.assertIn("if (!missionState.loaded)", JS)
        self.assertIn("Missions unavailable:", JS)
        self.assertIn("function retryMissions", JS)

    def test_stale_rows_are_preserved_and_labelled(self):
        self.assertIn("missionState.stale", JS)
        self.assertIn("Showing last-known missions", JS)

    def test_pagination_controls_exist(self):
        self.assertIn("Load older missions", JS)
        self.assertIn("function loadOlderMissions", JS)
        self.assertIn("missionState.hasMore", JS)
        # Truncation is announced, not silent.
        self.assertIn("of ${missionState.total} missions", JS)
