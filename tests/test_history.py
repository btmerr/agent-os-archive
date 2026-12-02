"""Focused History projection, route, lineage, and UI contracts."""

import unittest
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from unittest import mock

from agentos.build_product import BuildProduct
from agentos.ids import ulid
from agentos.mission_queries import compact_mission_detail
from agentos.service import ServiceError
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class HistoryTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()

    def mission(self, goal, state, *, outcome="", repository="/work/acme/widget",
                blocked=None, updated="2026-01-01T00:00:00Z", run_id=None):
        """A Mission node plus its mission row pinned to `state`.

        The native workflow reaches a state only through its transitions, so
        the fixture records the row and then sets it directly, as the SQLite
        fixture inserted it. The row refuses an empty goal; a legacy Mission
        with no goal keeps the empty goal on its node, where stories read it."""
        from agentos.storage.workflow import creation_body, record_creation

        node = self.graph.put_node("Mission", {
            "goal": goal, "outcome": outcome,
            "repository": {"root": repository, "slug": "acme/widget",
                           "base_branch": "main", "base_commit": "abc123"},
        }, {"creator": "test"}, node_id=ulid())
        with self.database.transaction(self.scope) as conn:
            record_creation(conn, self.scope, self.project, creation_body(
                self.project, node.id, goal or "legacy mission",
                {"conversation_id": None, "decision_id": None}))
        self.set_row(node.id, state=state, run_id=run_id,
                     blocked_reason=blocked, updated_at=updated)
        return node

    def set_row(self, mission_id, **columns):
        assignments = ",".join(f"{column}=%s" for column in columns)
        self.admin.execute(
            f"UPDATE agentos.missions SET {assignments} WHERE workspace_id=%s AND id=%s",
            (*columns.values(), self.scope.workspace, mission_id))

    def counts(self):
        """(nodes, edges) in this test's workspace."""
        return tuple(self.admin.execute(
            "SELECT (SELECT count(*) FROM agentos.graph_nodes WHERE workspace_id=%s),"
            " (SELECT count(*) FROM agentos.graph_edges WHERE workspace_id=%s)",
            (self.scope.workspace, self.scope.workspace)).fetchone())

    def test_compact_status_matches_full_report_without_building_it(self):
        for state in ("DRAFT", "SPEC_READY", "APPROVED", "RUNNING",
                      "WAITING", "DRAFT_READY", "FAILED", "RECOVERY_REQUIRED",
                      "RECOMPOSE_BLOCKED", "MERGED", "CANCELLED"):
            with self.subTest(state=state):
                run = self.graph.put_node(
                    "Run", {"engine": "codex", "execution_host": "linux"},
                    {"creator": "test"})
                mission = self.mission(
                    f"Status in {state}", state, run_id=run.id,
                    blocked="Pending external observation" if state == "WAITING" else None)
                self.graph.put_edge(mission.id, run.id, "executed_as")
                for node_type, payload in (
                    ("PullRequest", {"url": "https://example.test/pr/1"}),
                    ("Event", {"kind": "run.started"}),
                    ("Evidence", {"passed": True, "observations": [{}]}),
                ):
                    artifact = self.graph.put_node(node_type, payload, {"creator": "test"})
                    self.graph.put_edge(run.id, artifact.id, "produced")
                expected = compact_mission_detail(self.service.show(mission.id))
                before = self.graph.mutation_token()
                with ExitStack() as stack:
                    for owner, method in (
                        (self.graph, "verify_integrity"),
                        (self.graph, "last_verified_chain"),
                        (self.service.queries, "mission_story"),
                    ):
                        stack.enter_context(mock.patch.object(
                            owner, method, side_effect=AssertionError(method)))
                    for target in (
                        "agentos.bundles.collect_mission_bundle",
                        "agentos.outcome.outcome_receipt",
                        "agentos.service.preflight_verification",
                    ):
                        stack.enter_context(mock.patch(
                            target, side_effect=AssertionError(target)))
                    actual = self.service.mission_status(mission.id)
                self.assertEqual(actual, expected)
                self.assertEqual(actual["execution_host"], "linux")
                self.assertEqual(actual["pull_request_url"], "https://example.test/pr/1")
                self.assertEqual(self.graph.mutation_token(), before)

    def test_compact_status_reads_current_state_and_rejects_missing_mission(self):
        mission = self.mission("Current state", "RUNNING")
        self.assertEqual(self.service.mission_status(mission.id)["state"], "RUNNING")
        self.set_row(mission.id, state="CANCELLED", updated_at="2026-09-04T00:00:00Z")
        status = self.service.mission_status(mission.id)
        self.assertEqual(status["state"], "CANCELLED")
        # The native row renders the same instant with microseconds and an offset.
        self.assertEqual(datetime.fromisoformat(status["updated_at"]),
                         datetime.fromisoformat("2026-09-04T00:00:00Z"))
        self.assertNotIn("recommended_action", status["recovery_hint"])
        with self.assertRaises(ServiceError) as raised:
            self.service.mission_status("missing-mission")
        self.assertEqual(raised.exception.code, "mission.not_found")

    def test_repository_query_keeps_missions_and_only_current_reachable_ideas(self):
        # The native store stamps created_at from the database clock, so the
        # Ideas are newer than the Mission by creation order.
        self.mission("Known repository", "MERGED", repository="/work/existing")
        stale = self.graph.put_node(
            "Idea", {"repository_root": "/work/stale"}, {"creator": "test"})
        current = self.graph.put_node(
            "Idea", {"repository_root": "/work/new"}, {"creator": "test"})
        self.graph.put_edge(current.id, stale.id, "supersedes")
        self.graph.put_node(
            "Idea", {"repository_root": "/work/gone"}, {"creator": "test"})
        before = self.graph.mutation_token()
        # The native read (agentos/storage/repository_reads.py) imports the
        # reachability check from agentos.repo_identity at call time.
        with mock.patch(
                "agentos.repo_identity.root_is_reachable_git",
                side_effect=lambda root: root != "/work/gone"):
            repositories = self.service.known_repositories()
        self.assertEqual([entry["root"] for entry in repositories],
                         ["/work/new", "/work/existing"])
        self.assertEqual(repositories[1]["slug"], "acme/widget")
        self.assertEqual(self.graph.mutation_token(), before)

    def test_search_normalizes_and_covers_all_visible_fields(self):
        failed = self.mission("Repair Login", "FAILED", outcome="Restore SSO",
                              blocked="Token EXPIRED", repository="/src/Acme/Auth")
        cases = ["  repair   LOGIN ", "restore sso", failed.id.lower(), " failed ",
                 "ACME/AUTH", "/SRC/acme/auth", " token expired "]
        for query in cases:
            with self.subTest(query=query):
                result = self.service.history(query)
                self.assertEqual([row["mission_id"] for row in result["results"]],
                                 [failed.id])

    def test_searches_before_cap_and_orders_newest_matches(self):
        old = self.mission("Needle archive", "CANCELLED",
                           updated="2020-01-01T00:00:00Z")
        for number in range(6):
            self.mission(f"routine {number}", "FAILED",
                         updated=f"2026-01-0{number + 1}T00:00:00Z")
        unfiltered = self.service.history(limit=2)
        self.assertTrue(unfiltered["capped"])
        self.assertEqual(unfiltered["match_count"], 7)
        found = self.service.history("needle", limit=2)
        self.assertEqual(found["match_count"], 1)
        self.assertEqual(found["results"][0]["mission_id"], old.id)

    def test_settled_membership_and_merged_display_search(self):
        # Merged-ness is canonical MERGED state alone (#418 retired the
        # legacy merge-Receipt scan); a merged mission carries state=MERGED
        # directly rather than being inferred from a Receipt node.
        draft = self.mission("landed", "MERGED", run_id="run-1")
        failed = self.mission("failed", "FAILED")
        cancelled = self.mission("cancelled", "CANCELLED")
        self.mission("waiting", "WAITING")
        self.mission("recover", "RECOVERY_REQUIRED")
        result = self.service.history()
        self.assertEqual({row["mission_id"] for row in result["results"]},
                         {draft.id, failed.id, cancelled.id})
        self.assertEqual(self.service.history("merged")["results"][0]["mission_id"],
                         draft.id)
        self.assertEqual(self.service.history("draft_ready")["match_count"], 0)

    def test_branching_lineage_metadata_is_deterministic(self):
        mission = self.graph.put_node("Mission", {"goal": "root"}, {"creator": "t"})
        first = self.graph.put_node("Conversation", {"turns": []}, {"creator": "t"})
        second = self.graph.put_node("Decision", {"title": "approve"}, {"creator": "t"})
        prior = self.graph.put_node("Mission", {"goal": "prior"}, {"creator": "t"})
        self.graph.put_edge(second.id, mission.id, "decides")
        self.graph.put_edge(first.id, mission.id, "proposes")
        self.graph.put_edge(mission.id, prior.id, "supersedes")
        one = self.service.lineage(mission.id)
        two = self.service.lineage(mission.id)
        self.assertEqual(one, two)
        self.assertEqual({step["depth"] for step in one}, {1})
        self.assertTrue(all(step["connected_through"] == mission.id for step in one))
        self.assertEqual({step["direction"] for step in one},
                         {"incoming", "outgoing"})
        self.assertTrue(all("edge" in step and "node_id" in step for step in one))

    def test_history_route_is_read_only(self):
        mission = self.mission("route target", "FAILED")
        before_nodes = self.counts()[0]
        before = self.service.show(mission.id)
        payload = self.service.history("ROUTE")
        self.assertEqual(payload["match_count"], 1)
        # do_GET dispatches via a declarative route table now (#10e3629);
        # the read-only invariant is expressed there, not as an inline
        # `route == ...` check inside do_GET's body.
        server_source = (Path(__file__).parents[1] / "agentos" / "server.py").read_text()
        self.assertIn(
            '("GET", "/api/v1/history", _get_browser_history, _AUTH_BROWSER)',
            server_source)
        handler_source = server_source.split(
            "def _get_browser_history", 1)[1].split("\n\n\n", 1)[0]
        self.assertIn("service.history(search, limit=limit)", handler_source)
        post_routes = server_source.split("_POST_ROUTES = (", 1)[1].split(
            "\n)\n", 1)[0]
        self.assertNotIn("history", post_routes)
        after_nodes = self.counts()[0]
        after = self.service.show(mission.id)
        self.assertEqual(before_nodes, after_nodes)
        self.assertEqual((before["state"], before["updated_at"]),
                         (after["state"], after["updated_at"]))

    def test_complete_merged_story_is_six_truth_bound_entries(self):
        mission = self.mission("Ship the story", "DRAFT_READY")
        decision = self.graph.put_node("Decision", {}, {"creator": "test"})
        answer = self.graph.put_node(
            "Answer", {"choice": "approve", "approver": "Brian"},
            {"creator": "test"})
        self.graph.put_edge(decision.id, mission.id, "decides")
        self.graph.put_edge(answer.id, decision.id, "answers")
        run = self.graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "test"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        started = self.graph.put_node(
            "Event", {"kind": "run.started", "at": "2026-01-02T00:00:00Z"},
            {"creator": "test"})
        evidence = self.graph.put_node(
            "Evidence", {"passed": True, "observations": [{}]},
            {"creator": "test"})
        review = self.graph.put_node(
            "Review", {"approve": True, "reviewer_engine": "claude"},
            {"creator": "test"})
        shadow = self.graph.put_node(
            "Review", {"approve": False, "shadow": True,
                       "reviewer_engine": "shadow"},
            {"creator": "test"})
        pr = self.graph.put_node(
            "PullRequest", {"url": "https://example.test/pr/1", "is_draft": True},
            {"creator": "test"})
        for node, edge in ((started, "produced"), (evidence, "produced"),
                           (review, "reviewed_by"), (shadow, "reviewed_by"),
                           (pr, "delivered_as")):
            self.graph.put_edge(run.id, node.id, edge)
        self.graph.put_node(
            "Receipt", {"effect": "merge", "run": run.id},
            {"creator": "test"})
        self.set_row(mission.id, run_id=run.id)

        story = self.service.show(mission.id)["story"]
        self.assertEqual(len(story), 6)
        self.assertTrue(all(set(entry) == {"at", "text"} for entry in story))
        self.assertTrue(all(entry["at"] for entry in story))
        self.assertIn("Ship the story", story[0]["text"])
        self.assertIn("Brian", story[1]["text"])
        self.assertIn("codex", story[2]["text"])
        self.assertEqual(story[3]["text"], "Mission verification passed.")
        self.assertIn("claude", story[4]["text"])
        self.assertNotIn("shadow", story[4]["text"])
        self.assertIn("draft pull request and merged", story[5]["text"])

    def test_fast_path_merged_story_prefers_settlement_and_skipped_proof(self):
        mission = self.mission("Ship quickly", "CANCELLED")
        run = self.graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "test"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        stale_evidence = self.graph.put_node("Evidence", {
            "passed": False,
            "head_commit": "a" * 40,
            "observations": [{"exit_code": 1}],
        }, {"creator": "test"})
        evidence = self.graph.put_node("Evidence", {
            "passed": True,
            "head_commit": "f" * 40,
            "skipped": {"verification": True, "review": True},
        }, {"creator": "test"})
        pull_request = self.graph.put_node("PullRequest", {
            "url": "https://example.test/pr/fast", "is_draft": True,
        }, {"creator": "test"})
        self.graph.put_edge(run.id, stale_evidence.id, "produced")
        self.graph.put_edge(run.id, evidence.id, "produced")
        self.graph.put_edge(run.id, pull_request.id, "delivered_as")
        self.graph.put_node(
            "Receipt", {"effect": "merge", "run": run.id},
            {"creator": "test"})
        cancelled = self.graph.put_node("Event", {
            "kind": "workflow.transition",
            "state": "CANCELLED",
            "trigger": "merge_finalized",
            "detail": {"close_out": "merged"},
        }, {"creator": "test"})
        self.graph.put_edge(mission.id, cancelled.id, "produced")
        self.set_row(mission.id, run_id=run.id)

        shown = self.service.show(mission.id)
        story = shown["story"]

        self.assertEqual(story[3]["text"], "Mission verification was skipped.")
        self.assertEqual(story[4]["text"], "Mission review was skipped.")
        self.assertIn("draft pull request and merged", story[5]["text"])
        self.assertNotIn("cancelled", story[5]["text"])
        self.assertIsNone(shown["evidence"]["passed"])
        self.assertEqual(shown["evidence"]["commands"], 0)
        self.assertEqual(
            shown["evidence"]["skipped"],
            {"verification": True, "review": True},
        )
        detail = BuildProduct(self.service).get(mission.id)
        self.assertEqual(detail["proof"]["candidate_revision"], "f" * 40)
        self.assertIsNone(detail["proof"]["verification"]["passed"])

    def test_failed_and_incomplete_stories_report_reasons_and_unknowns(self):
        failed = self.mission("Break honestly", "FAILED", blocked="provider timed out")
        transition = self.graph.put_node("Event", {
            "kind": "workflow.transition", "at": "2026-01-03T00:00:00Z",
            "state": "FAILED", "trigger": "provider_failed",
            "blocked": "provider timed out", "detail": {},
        }, {"creator": "test"})
        self.graph.put_edge(failed.id, transition.id, "produced")
        failed_story = self.service.show(failed.id)["story"]
        self.assertEqual(failed_story[-1]["at"], "2026-01-03T00:00:00Z")
        self.assertIn("provider timed out", failed_story[-1]["text"])
        self.assertTrue(all(entry["at"] is None for entry in failed_story[1:5]))
        self.assertTrue(all("unknown" in entry["text"].lower()
                            for entry in failed_story[1:5]))

        legacy = self.mission("", "FAILED")
        legacy_story = self.service.show(legacy.id)["story"]
        self.assertEqual(len(legacy_story), 6)
        self.assertIn("unknown", legacy_story[0]["text"].lower())
        self.assertTrue(all(entry["at"] is None for entry in legacy_story[1:]))
        self.assertIn("unknown", legacy_story[-1]["text"].lower())

        reasonless = self.mission("Missing reason", "RECOVERY_REQUIRED")
        transition = self.graph.put_node("Event", {
            "kind": "workflow.transition", "at": "2026-01-04T00:00:00Z",
            "state": "RECOVERY_REQUIRED", "trigger": "supervisor_lost",
            "blocked": None, "detail": {},
        }, {"creator": "test"})
        self.graph.put_edge(reasonless.id, transition.id, "produced")
        ending = self.service.show(reasonless.id)["story"][-1]
        self.assertIsNone(ending["at"])
        self.assertIn("reason is unknown", ending["text"])

    def test_story_projection_is_deterministic_and_read_only(self):
        mission = self.mission("Read only", "FAILED")
        before = self.counts()
        first = self.service.show(mission.id)["story"]
        second = self.service.show(mission.id)["story"]
        after = self.counts()
        self.assertEqual(first, second)
        self.assertEqual(tuple(before), tuple(after))

    def test_required_history_markup_and_assets(self):
        web = Path(__file__).parents[1] / "agentos" / "web"
        html = (web / "index.html").read_text(encoding="utf-8")
        js = (web / "app.js").read_text(encoding="utf-8")
        css = (web / "style.css").read_text(encoding="utf-8")
        for contract in ("history-search", "history-count", "history-detail",
                         "lineage-panel", "aria-live"):
            self.assertIn(contract, html)
        self.assertIn(
            'id="history-clear" type="button" hidden disabled', html)
        self.assertNotIn(
            '<button type="button" data-view="history">History + lineage', html)
        self.assertIn("/api/v1/history", js)
        self.assertIn("function syncHistoryClear()", js)
        self.assertIn("clear.hidden = !hasQuery", js)
        self.assertIn("clear.disabled = !hasQuery", js)
        self.assertIn("function formatTimestamp(value)", js)
        self.assertIn(
            'if (value == null || !String(value).trim()) return "";', js)
        self.assertIn("entry.at ? formatTimestamp(entry.at)", js)
        self.assertIn("mission.mission_ref?.label || mission.goal", js)
        self.assertNotIn(
            '${nodeRefChip(mission.mission_ref)}',
            js[js.index("function historyCard"):js.index(
                "function markHistorySelection")])
        self.assertIn('event.key === "Enter"', js)
        self.assertIn('event.key === " "', js)
        self.assertIn('class="history-view" aria-hidden="true">View', js)
        self.assertIn(".history-card-meta", css)
        self.assertIn(".history-card.selected", css)
        self.assertIn("@media (width < 1000px)", css)  # compact IA block
        self.assertIn("#tabbar", css)  # thumb navigation exists on mobile
        self.assertLess(js.index("missionStory(view.story)"),
                        js.index('<div class="kv history-kv">'))
        self.assertIn('<details class="mission-operational"', js)
        self.assertIn('id="wb-operational"', js)
        self.assertIn('"Unknown time"', js)

    def test_legacy_web_verification_uses_four_truthful_states(self):
        js = (
            Path(__file__).parents[1] / "agentos" / "web" / "app.js"
        ).read_text(encoding="utf-8")
        start = js.index("function verificationStateLabel(evidence)")
        end = js.index("\n}\n", start)
        helper = js[start:end]
        states = (
            'evidence?.skipped?.verification === true) return "Skipped"',
            'evidence?.passed === true) return "Passed"',
            'evidence?.passed === false) return "Failed"',
            'return "Unknown"',
        )
        for state in states:
            self.assertIn(state, helper)
        self.assertEqual(
            [helper.index(state) for state in states],
            sorted(helper.index(state) for state in states),
        )
        self.assertEqual(
            js.count("${verificationStateLabel(view.evidence)}"), 2)
        self.assertNotIn(
            'view.evidence.passed ? "Passed" : "Failed"', js)
        self.assertNotIn(
            'view.evidence.passed ? "passed" : "FAILED"', js)

    def test_ios_model_and_view_consume_server_story_before_fields(self):
        root = Path(__file__).parents[1]
        models = (root / "apps/ios/AgentOS/Models/Models.swift").read_text()
        view = (root / "apps/ios/AgentOS/Screens/MissionDetailView.swift").read_text()
        self.assertIn("struct StoryItem: Decodable", models)
        self.assertIn("var story: [StoryItem]?", models)
        self.assertLess(view.index("story(m.story ?? [])"),
                        view.index("fieldTable(m)"))
        self.assertIn("Unknown time", view)
        self.assertNotIn("Mission was planned", view)


if __name__ == "__main__":
    unittest.main()
