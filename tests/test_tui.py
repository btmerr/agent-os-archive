"""Terminal cockpit: pure logic, clean absence, and the dependency seam.

Everything here runs without ``textual`` installed — the suite must stay
green on a machine that never granted itself the optional extra. The pure
functions in ``agentos.tui`` carry all decision logic; the widget module is
only smoke-checked for importability when the dependency happens to exist.
"""

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from agentos import tui
from agentos.transitions import STATES

REPO_ROOT = Path(__file__).resolve().parent.parent
TEXTUAL_PRESENT = importlib.util.find_spec("textual") is not None


class ConnectionResolutionTest(unittest.TestCase):
    def test_base_prefers_flag_then_env_then_tailnet(self):
        self.assertEqual(tui.resolve_base("http://x:1/", {}), "http://x:1")
        self.assertEqual(
            tui.resolve_base(None, {"AGENTOS_TUI_BASE": "http://y:2"}),
            "http://y:2")
        self.assertEqual(tui.resolve_base(None, {}), tui.TAILNET_BASE)

    def test_tailnet_default_is_the_hosted_core_and_tui_sh_documents_it(self):
        # Owner ruling 2026-10-12: clients default to the core, not jammy.
        self.assertEqual(tui.TAILNET_BASE, "https://agentos-core.example.ts.net")
        wrapper = (REPO_ROOT / "tools" / "tui.sh").read_text("utf-8")
        self.assertIn(tui.TAILNET_BASE, wrapper)
        self.assertNotIn("jammy.example", wrapper)

    def test_token_prefers_flag_then_env_then_state_root_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "agent-token").write_text("from-file\n")
            self.assertEqual(
                tui.resolve_token("flag", {"AGENTOS_AGENT_TOKEN": "env"},
                                  root), "flag")
            self.assertEqual(
                tui.resolve_token(None, {"AGENTOS_AGENT_TOKEN": "env"},
                                  root), "env")
            self.assertEqual(tui.resolve_token(None, {}, root), "from-file")
            self.assertEqual(
                tui.resolve_token(None, {}, root / "missing"), "")


class StateVocabularyTest(unittest.TestCase):
    def test_every_canonical_and_presentation_state_is_styled(self):
        # Every canonical lifecycle state plus the two ledger projections
        # must resolve to a semantic role; nothing falls through to Unknown.
        for state in set(STATES) | {"MERGED", "SUPERSEDED"}:
            glyph, token, klass = tui.state_style(state)
            self.assertIn(glyph, "■●◆✓✕", state)
            self.assertNotEqual(token, "Unknown", state)
            self.assertIn(
                klass, ("progress", "ready", "finished", "failed", "dim"),
                state)

    def test_no_state_maps_to_amber_by_itself(self):
        # Amber is reserved for decision-backed attention; the widget layer
        # colors only the "attention" role amber and NO raw state carries it.
        for state in list(tui.STATE_STYLES) + ["ANYTHING_ELSE", "", None]:
            _, _, klass = tui.state_style(state)
            self.assertNotIn(klass, ("needs", "attention"), state)

    def test_finished_role_is_reserved_for_settled_truth(self):
        # Sage/finished may only come from durable merge/settlement states.
        finished = {s for s, (_, _, k) in tui.STATE_STYLES.items()
                    if k == "finished"}
        self.assertEqual(finished, {"MERGED", "DONE", "ALREADY_SATISFIED"})

    def test_unknown_states_render_dim_never_finished_or_ready(self):
        for raw in (None, "", "SOMETHING_NEW", "TOSTRING"):
            glyph, _, klass = tui.state_style(raw)
            self.assertEqual(glyph, "·")
            self.assertEqual(klass, "dim")

    def test_tab_partitions_are_total_and_disjoint(self):
        # Builds / Needs you / History: every displayed state lands in
        # exactly one primary tab.
        for state in set(STATES) | {"MERGED", "SUPERSEDED"}:
            row = {"displayed_state": state}
            buckets = sum(
                (tui.is_history(row), tui.is_needs_you(row)))
            self.assertLessEqual(buckets, 1, state)
        self.assertTrue(tui.is_history({"displayed_state": "MERGED"}))
        self.assertTrue(tui.is_history({"displayed_state": "SUPERSEDED"}))
        self.assertTrue(tui.is_history({"displayed_state": "CANCELLED"}))
        # Couldn't-finish is settled History; its recovery CHOICE surfaces
        # via RECOVERY_REQUIRED in Needs you.
        self.assertTrue(tui.is_history({"displayed_state": "FAILED"}))
        self.assertTrue(tui.is_needs_you({"displayed_state": "SPEC_READY"}))
        self.assertTrue(
            tui.is_needs_you({"displayed_state": "RECOVERY_REQUIRED"}))
        self.assertFalse(tui.is_needs_you({"displayed_state": "RUNNING"}))
        self.assertFalse(tui.is_needs_you({"displayed_state": "WAITING"}))


class RowProjectionTest(unittest.TestCase):
    def test_mission_row_is_bounded_and_humanized(self):
        now = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)
        state, goal, repo, engine, _ = tui.mission_row({
            "displayed_state": "RUNNING", "goal": "x" * 200,
            "repository": {"root": "/repos/widget"}, "engine": "codex",
            "updated_at": "2026-07-25T11:00:00Z"})
        self.assertEqual(state, "● Running")
        self.assertLessEqual(len(goal), 72)
        self.assertEqual(repo, "widget")
        self.assertEqual(engine, "codex")
        self.assertEqual(
            tui.age_label("2026-07-25T11:00:00Z", now=now), "1h")
        # A raw ISO stamp never reaches the operator.
        self.assertEqual(tui.age_label("not-a-date"), "—")

    def test_burn_summary_reads_the_live_shape_defensively(self):
        line = tui.burn_summary({"engines": {
            "codex": {"last_5_hours": {"observed_cost_usd": 1.5,
                                       "observed_tokens": 10}},
            "grok": {"last_5_hours": {"observed_cost_usd": 0,
                                      "observed_tokens": 4200}},
            "idle": {"last_5_hours": {"observed_cost_usd": 0,
                                      "observed_tokens": 0}}}})
        self.assertIn("codex $1.50", line)
        self.assertIn("grok 4k tok", line)
        self.assertNotIn("idle", line)
        self.assertEqual(tui.burn_summary(None), "burn 5h: quiet")


class ActionEligibilityTest(unittest.TestCase):
    def test_approve_requires_the_digest_binding(self):
        detail = {"mission_id": "M1", "displayed_state": "SPEC_READY",
                  "mission_digest": "sha256:d",
                  "repository": {"base_commit": "c" * 40}}
        actions = tui.eligible_actions(detail)
        self.assertEqual(actions[0]["label"], "Approve exact plan")
        self.assertEqual(actions[0]["body"]["digest"], "sha256:d")
        # Without the binding there is no approve to fabricate (Stop
        # remains legal for an unapproved plan).
        labels = [a["label"] for a in tui.eligible_actions(
            {"mission_id": "M1", "displayed_state": "SPEC_READY"})]
        self.assertNotIn("Approve exact plan", labels)

    def test_stuck_states_offer_retry_and_waiting_routes_to_decision(self):
        retries = (
            ("retry_run", "Retry run", "retry-run"),
            ("retry_pipeline", "Resume pipeline", "retry-pipeline"),
            ("retry_delivery", "Retry delivery", "retry-delivery"),
        )
        retry_labels = {label for _, label, _ in retries}
        negatives = (
            {},
            {"recovery_hint": {"recommended_action": None}},
            {"recovery_hint": {"recommended_action": "unknown"}},
            {"recovery_hint": {"recommended_action": "close_out"}},
            {"recovery_hint": {"recommended_action": "continue"}},
            {"recovery_hint": {"recommended_action": "replan"}},
        )
        for state in ("FAILED", "RECOVERY_REQUIRED"):
            for action, label, slug in retries:
                actions = tui.eligible_actions({
                    "mission_id": "M1", "displayed_state": state,
                    "recovery_hint": {"recommended_action": action},
                })
                self.assertEqual(actions[0]["label"], label, (state, action))
                self.assertEqual(
                    actions[0]["endpoint"],
                    f"missions/M1/{slug}", (state, action))
            for extra in negatives:
                detail = {"mission_id": "M1", "displayed_state": state,
                          **extra}
                offered = tui.eligible_actions(detail)
                labels = [a["label"] for a in offered]
                self.assertFalse(
                    retry_labels.intersection(labels), (state, extra))
                self.assertNotIn("Retry", labels, (state, extra))
                self.assertFalse(
                    any("retry-" in str(a.get("endpoint") or "")
                        for a in offered),
                    (state, extra))
        waiting = tui.eligible_actions(
            {"mission_id": "M1", "displayed_state": "WAITING"})
        self.assertEqual(waiting[0]["label"], "Review decision")
        self.assertIsNone(waiting[0]["endpoint"])

    def test_stop_offered_only_while_stoppable_and_always_confirmed(self):
        for state in ("RUNNING", "SPEC_READY", "WAITING"):
            actions = tui.eligible_actions(
                {"mission_id": "M1", "displayed_state": state})
            stops = [a for a in actions if a["label"] == "Stop this Build"]
            self.assertEqual(len(stops), 1, state)
            self.assertTrue(stops[0]["confirm"], state)
        for state in ("MERGED", "CANCELLED", "FAILED", "DRAFT_READY"):
            actions = tui.eligible_actions(
                {"mission_id": "M1", "displayed_state": state})
            self.assertNotIn("Stop this Build",
                             [a["label"] for a in actions], state)

    def test_settled_states_offer_no_fabricated_actions(self):
        for state in ("MERGED", "CANCELLED", "DRAFT_READY", "SUPERSEDED"):
            labels = [a["label"] for a in tui.eligible_actions(
                {"mission_id": "M1", "displayed_state": state})]
            self.assertNotIn("Approve exact plan", labels, state)
            self.assertNotIn("Retry", labels, state)


class EventCursorTest(unittest.TestCase):
    def test_synthesized_cursor_is_a_now_lower_bound(self):
        # 26 chars, and lexically >= any ULID minted in an earlier
        # millisecond, < any minted in a later one (Crockford ordering) —
        # the "never an empty since" rule that keeps the long poll from
        # replaying all history.
        cursor = tui.synthesize_cursor(1_784_000_000_000)
        self.assertEqual(len(cursor), 26)
        self.assertTrue(cursor.endswith("0" * 16))
        earlier = tui.synthesize_cursor(1_784_000_000_000 - 1)
        later = tui.synthesize_cursor(1_784_000_000_000 + 1)
        self.assertLess(earlier, cursor)
        self.assertLess(cursor, later)

    def test_backlog_row_reads_the_graph_idea_node_shape(self):
        text, repo, _, idea_id = tui.backlog_row({
            "id": "01KY", "created_at": "2026-07-24T00:00:00Z",
            "payload": {"text": "y" * 100,
                        "repository_root": "/Users/owner/agent-os-v1"}})
        self.assertLessEqual(len(text), 72)
        self.assertEqual(repo, "agent-os-v1")
        self.assertEqual(idea_id, "01KY")

    def test_cursor_advances_and_survives_empty_polls(self):
        self.assertEqual(tui.event_cursor(
            {"pagination": {"next_cursor": "01A"}}, None), "01A")
        # Empty poll echoing null must not lose the position.
        self.assertEqual(tui.event_cursor(
            {"pagination": {"next_cursor": None}}, "01A"), "01A")
        self.assertIsNone(tui.event_cursor({}, None))


class CleanAbsenceTest(unittest.TestCase):
    def test_tui_module_imports_without_textual(self):
        # This file imported agentos.tui at module load; assert the seam:
        # the pure module must not import textual transitively.
        self.assertNotIn("textual", sys.modules.keys() & {"textual"})

    def test_cli_prints_install_hint_when_textual_is_absent(self):
        # Block textual resolution for a child process regardless of the
        # host machine's site-packages.
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "textual"
            blocker.mkdir()
            (blocker / "__init__.py").write_text(
                "raise ImportError('textual blocked for the test')\n")
            env = dict(os.environ)
            # The blocker shadows any installed textual; everything else
            # (user site for the core deps) stays intact.
            env["PYTHONPATH"] = f"{tmp}:{REPO_ROOT}"
            result = subprocess.run(
                [sys.executable, "-m", "agentos", "tui", "--token", "t"],
                cwd=REPO_ROOT, capture_output=True, text=True, env=env,
                timeout=60)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("textual", result.stdout)
        self.assertIn("pip install", result.stdout)

    @unittest.skipUnless(TEXTUAL_PRESENT, "textual not installed")
    def test_widget_module_imports_when_textual_is_present(self):
        import agentos.tui_app  # noqa: F401


class ProductAlignmentTest(unittest.TestCase):
    """Handoff checklist pins that need no terminal (source-text contract)."""

    @classmethod
    def setUpClass(cls):
        cls.app_src = (REPO_ROOT / "agentos" / "tui_app.py").read_text()
        cls.client_src = (REPO_ROOT / "agentos" / "tui.py").read_text()

    def test_primary_tabs_teach_the_product_model(self):
        for tab in ('TabPane("Builds"', 'TabPane("Needs you"',
                    'TabPane("History"', 'TabPane("Operator"'):
            self.assertIn(tab, self.app_src)
        for retired in ('TabPane("Work"', 'TabPane("Brain"',
                        'TabPane("Backlog"', 'TabPane("Missions"'):
            self.assertNotIn(retired, self.app_src)

    def test_brain_and_backlog_live_under_operator(self):
        operator = self.app_src[self.app_src.index('TabPane("Operator"'):]
        self.assertIn("brain-input", operator)
        self.assertIn("ASSISTANT · Operator: /goal · /follow-up · /steer",
                      operator)
        self.assertIn('placeholder="Ask Assistant"', operator)
        self.assertIn('"parent_turn_id": parts[1]', operator)
        self.assertIn('"agent_role": agent_role', operator)
        self.assertIn('"agent_role": "operator"', operator)
        self.assertIn('roles.get("assistant")', operator)
        self.assertIn('roles.get("operator")', operator)
        self.assertIn('self.brain_goal_status != "active"', operator)
        self.assertIn('set an active /goal first', operator)
        self.assertIn(
            'self.brain_enabled = bool((thread or {}).get("enabled"))',
            operator)
        self.assertIn('brain_input.disabled = not self.brain_enabled', operator)
        self.assertIn('Brain is off. Enable it in Settings', operator)
        self.assertIn('if not self.brain_enabled:', operator)
        self.assertIn('entry.get("in_reply_to") == boundary', operator)
        self.assertIn('BRANCHED APPROACH · active', operator)
        self.assertIn('Proposal digest · ', operator)
        self.assertIn('classification in {"follow_up", "steer"}', operator)
        self.assertIn('"Approach change" if classification == "steer"', operator)
        self.assertIn("backlog-table", operator)
        self.assertIn('self.api.get("brain/thread")', operator)
        self.assertIn("#brain-log {{ height: 1fr; min-height: 5; }}",
                      self.app_src)
        self.assertIn("#backlog-table {{ max-height: 2; }}", self.app_src)

    def test_primary_collections_have_truthful_empty_states(self):
        for state_id in (
                "missions-state", "decisions-state", "attention-state",
                "history-state", "backlog-state"):
            self.assertIn(state_id, self.app_src)
        for copy in (
                "No active Builds.", "No decisions need you.",
                "No additional owner actions.",
                "No settled Builds yet.", "No queued Ideas."):
            self.assertIn(copy, self.app_src)

    def test_needs_you_deduplicates_decision_backed_builds(self):
        self.assertIn("decision_missions = {", self.app_src)
        self.assertIn(
            'str(m.get("mission_id")) not in decision_missions',
            self.app_src)
        self.assertIn(
            'self.query_one("#attention-heading", Static).display',
            self.app_src)

    def test_mission_detail_carries_the_conservative_intent_trace(self):
        self.assertIn("async def get_product", self.client_src)
        self.assertIn('app.api.get_product(f"builds/{self.mission_id}")',
                      self.app_src)
        for copy in (
            "INTENT TRACE", "interpretation · ", "criterion ",
            "mission-level evidence only",
            "verification ", " · review ", " · criterion result ",
            "missing · ", "trace gaps · ",
        ):
            self.assertIn(copy, self.app_src)
        self.assertIn("return_exceptions=True", self.app_src)

    def test_attention_count_comes_from_decisions_only(self):
        status = self.app_src[
            self.app_src.index("def render_status"):
            self.app_src.index("def set_status")]
        self.assertIn("len(self.decisions)", status)
        self.assertNotIn("attention)} needs you", status)
        self.assertNotIn("clear[/]", status)

    def test_acknowledgement_is_staged_not_final(self):
        action = self.app_src[self.app_src.index("async def run_action"):]
        self.assertIn("· requested", action)
        self.assertIn("observed:", action)
        self.assertIn("no state change observed yet", action)
        self.assertLess(action.index("· requested"),
                        action.index("observed:"))

    def test_refresh_preserves_the_selected_row(self):
        self.assertIn("def _refill", self.app_src)
        refill = self.app_src[self.app_src.index("def _refill"):]
        self.assertIn("move_cursor", refill)
        self.assertLess(refill.index("table.clear()"),
                        refill.index("move_cursor"))

    def test_narrow_terminals_prioritize_primary_columns_and_status(self):
        self.assertIn("self.size.width < 80", self.app_src)
        self.assertIn('(\"state\", \"goal\", \"age\")', self.app_src)
        self.assertIn('(\"decision\", \"age\")', self.app_src)
        self.assertIn("def _mission_cells", self.app_src)
        self.assertIn("def _decision_cells", self.app_src)
        compact_status = self.app_src[
            self.app_src.index("if self._compact_layout:",
                               self.app_src.index("def render_status")):
            self.app_src.index("def set_status")]
        self.assertIn("events {self.last_event_age}", compact_status)
        self.assertNotIn("self.api.base", compact_status.split("else:")[0])
        self.assertNotIn("burn_summary", compact_status.split("else:")[0])

    def test_semantic_colors_hold_their_roles(self):
        self.assertIn('"finished": SAGE', self.app_src)
        self.assertIn('"progress": INDIGO', self.app_src)
        # Amber appears only for decision-backed attention markup.
        for line in self.app_src.splitlines():
            if "AMBER" in line and "=" not in line.split("AMBER")[0][-3:]:
                self.assertNotIn("state_style", line)


if __name__ == "__main__":
    unittest.main()
