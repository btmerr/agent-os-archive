import json
import unittest
from unittest import mock

from agentos.ids import ulid
from agentos.memory import jaccard, prior_art, summarize, text_tokens
from agentos.oracle.planner import Planner
from agentos.oracle.transport import OracleTurn
from tests.native_case import NativeCase, refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())

# Workflow steps from SPEC_READY to each settled state the tests record.
_STEPS = {
    "SPEC_READY": (),
    "DRAFT_READY": (("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
                    ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered")),
    "FAILED": (("APPROVED", "approve"), ("RUNNING", "launch"), ("FAILED", "provider_failed")),
}


class TokenTests(unittest.TestCase):
    def test_text_tokens_drop_stopwords_and_keep_paths(self):
        tokens = text_tokens("Fix the flaky scoreboard in agentos/web/app.js")
        self.assertIn("flaky", tokens)
        self.assertIn("scoreboard", tokens)
        self.assertIn("app", tokens)
        self.assertIn("web", tokens)
        self.assertNotIn("the", tokens)
        self.assertNotIn("fix", tokens)
        self.assertEqual(tokens, text_tokens(
            "Fix the flaky scoreboard in agentos/web/app.js"))

    def test_jaccard_bounds(self):
        self.assertEqual(jaccard(set(), {"a"}), 0.0)
        self.assertEqual(jaccard({"a"}, {"a"}), 1.0)
        self.assertEqual(jaccard({"a", "b"}, {"b", "c"}), 1 / 3)


class PriorArtTests(NativeCase):
    def _mission(self, goal, *, state="DRAFT_READY", repo_root="/tmp/repo",
                 engine="codex"):
        # ULIDs keep the SQLite fixture's creation-ordered mission ids.
        mission_id = ulid()
        mission = self.mission(mission_id, goal=goal, payload={
            "outcome": "", "engine": engine, "repository": {"root": repo_root}})
        self.advance(mission_id, *_STEPS[state])
        return mission

    def _merge(self, mission):
        run = self.graph.put_node("Run", {"engine": "codex"},
                                  {"creator": "agentos"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        pr = self.graph.put_node(
            "PullRequest", {"number": 1, "url": "u", "repository": "o/r",
                            "head_commit": "h", "head_branch": "b",
                            "is_draft": True},
            {"creator": "agentos"})
        self.graph.put_edge(run.id, pr.id, "delivered_as")
        receipt = self.graph.put_node(
            "Receipt", {"effect": "merge", "run": run.id, "sha": "h"},
            {"creator": "agentos"})
        self.graph.put_edge(receipt.id, pr.id, "receipt_of")
        return run

    def test_merged_mission_ranks_with_outcome(self):
        mission = self._mission("improve the provenance scoreboard rendering")
        self._merge(mission)
        entries = prior_art(
            self.graph,
            text="polish provenance scoreboard rendering colors",
            repo_root="/tmp/repo")
        self.assertTrue(entries)
        top = entries[0]
        self.assertEqual(top["mission_id"], mission.id)
        self.assertEqual(top["outcome"], "MERGED")
        self.assertIsInstance(top["duration_minutes"], int)
        self.assertEqual(top["engine"], "codex")

    def test_failed_mission_surfaces_blockers(self):
        mission = self._mission("harden the delivery receipt chain",
                                state="FAILED")
        run = self.graph.put_node("Run", {"engine": "codex"},
                                  {"creator": "agentos"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        review = self.graph.put_node(
            "Review",
            {"approve": False, "blockers": ["receipt digest mismatch"],
             "notes": "", "drift_reasons": [], "reviewer_engine": "claude",
             "fallback_from": None, "head_commit": "h"},
            {"creator": "overseer"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        entries = prior_art(
            self.graph,
            text="improve delivery receipt chain robustness checks broadly",
            repo_root="/tmp/repo")
        self.assertTrue(entries)
        self.assertEqual(entries[0]["outcome"], "FAILED")
        self.assertIn("receipt digest mismatch", entries[0]["blockers"])
        summary = summarize(entries)
        self.assertIn("failed", summary)

    def test_near_duplicate_flag(self):
        self._mission("rename the cockpit provenance panel header")
        entries = prior_art(
            self.graph, text="rename the cockpit provenance panel header",
            repo_root="/tmp/repo")
        self.assertTrue(entries)
        self.assertTrue(entries[0]["near_duplicate"])
        self.assertIn("near-duplicate", summarize(entries))

    def test_unrelated_text_is_excluded(self):
        self._mission("improve the provenance scoreboard rendering")
        entries = prior_art(self.graph, text="bake sourdough croissants",
                            repo_root="/tmp/repo")
        self.assertEqual(entries, [])
        self.assertEqual(summarize(entries), "")

    def test_cross_repo_needs_double_score(self):
        self._mission("tune scoreboard color thresholds",
                      repo_root="/other/repo")
        weak_hit = prior_art(
            self.graph, text="tune scoreboard color output slightly",
            repo_root="/tmp/repo")
        same_repo_hit = prior_art(
            self.graph, text="tune scoreboard color output slightly",
            repo_root="/other/repo")
        self.assertTrue(same_repo_hit)
        self.assertLessEqual(len(weak_hit), len(same_repo_hit))

    def test_cooccurrence_edge_pulls_in_neighbor(self):
        matched = self._mission("refactor scoreboard aggregation internals")
        neighbor = self._mission("unrelated goal wording entirely different")
        self.graph.put_edge(
            *sorted((matched.id, neighbor.id)), "derived_from",
            kind="derived", method="cooccurrence", weight=0.9)
        entries = prior_art(
            self.graph, text="refactor scoreboard aggregation internals",
            repo_root="/tmp/repo")
        ids = {entry["mission_id"] for entry in entries}
        self.assertIn(matched.id, ids)
        self.assertIn(neighbor.id, ids)
        neighbor_entry = next(e for e in entries
                              if e["mission_id"] == neighbor.id)
        self.assertEqual(neighbor_entry["signals"], ["cooccurrence"])

    def test_superseded_missions_are_skipped(self):
        old = self._mission("improve the provenance scoreboard rendering")
        new = self._mission("improve the provenance scoreboard rendering v2")
        self.graph.put_edge(new.id, old.id, "supersedes")
        entries = prior_art(
            self.graph, text="improve provenance scoreboard rendering",
            repo_root="/tmp/repo")
        ids = {entry["mission_id"] for entry in entries}
        self.assertNotIn(old.id, ids)
        self.assertIn(new.id, ids)

    def test_exclude_ids_and_determinism(self):
        mission = self._mission("improve the provenance scoreboard rendering")
        excluded = prior_art(
            self.graph, text="improve provenance scoreboard rendering",
            repo_root="/tmp/repo", exclude_ids=frozenset({mission.id}))
        self.assertEqual(excluded, [])
        first = prior_art(self.graph,
                          text="improve provenance scoreboard rendering",
                          repo_root="/tmp/repo")
        second = prior_art(self.graph,
                           text="improve provenance scoreboard rendering",
                           repo_root="/tmp/repo")
        self.assertEqual(first, second)

    def test_never_raises_and_writes_nothing(self):
        self._mission("improve the provenance scoreboard rendering")
        before = self.journal_position()
        entries = prior_art(
            self.graph, text="improve provenance scoreboard rendering")
        self.assertTrue(entries)
        self.assertEqual(before, self.journal_position())
        # a broken graph degrades to empty, never raises
        self.database.close()
        self.assertEqual(
            prior_art(self.graph, text="improve provenance scoreboard"), [])

    def journal_position(self):
        # Every native graph or workflow write advances the workspace journal.
        return self.admin.execute(
            "SELECT position FROM agentos.journal_heads WHERE workspace_id=%s",
            (self.scope.workspace,)).fetchone()[0]

    def test_mission_node_without_workflow_row_degrades(self):
        self.graph.put_node(
            "Mission",
            {"goal": "improve the provenance scoreboard rendering",
             "repository": {"root": "/tmp/repo"}},
            {"creator": "oracle"})
        entries = prior_art(
            self.graph, text="improve provenance scoreboard rendering",
            repo_root="/tmp/repo")
        self.assertTrue(entries)
        self.assertIsNone(entries[0]["outcome"])


class _StubTransport:
    """Answers the first turn with one valid interview question."""

    engine_id = "stub"

    def __init__(self):
        self.prompts = []

    def run_turn(self, *, prompt, workdir, **kwargs):
        self.prompts.append(prompt)
        return OracleTurn(
            engine_id="stub", thread_id="t1", tokens=1, raw_stdout="",
            message=json.dumps(
                {"kind": "message", "text": "1. What about X?",
                 "mission": None}),
        )


class PreTurnPromptTests(PriorArtTests):
    """The prior-art scan the approval evidence pack already runs must ALSO
    reach the Oracle pre-turn: prior art is a planning input, not a
    post-proposal surprise on the approval card."""

    def start(self, transport, idea_text):
        planner = Planner(self.graph, {"stub": transport})
        observed = {"root": "/tmp/repo", "base_branch": "main",
                    "base_commit": "abc123", "slug": None}
        with mock.patch("agentos.oracle.planner.observe_repository",
                        return_value=observed):
            return planner.start(idea_text=idea_text, repo_root="/tmp/repo",
                                 engine="stub")

    def test_merged_prior_art_reaches_the_planning_prompt(self):
        self._merge(self._mission(
            "improve the provenance scoreboard rendering"))
        transport = _StubTransport()

        view = self.start(transport,
                          "polish provenance scoreboard rendering colors")

        self.assertEqual(view["state"], "PLANNING")
        prompt = transport.prompts[0]
        self.assertIn("Closest already-delivered", prompt)
        self.assertIn("improve the provenance scoreboard rendering", prompt)
        # the hit carries its outcome, so done work reads as done
        self.assertIn("MERGED", prompt)
        # the block lands BEFORE the idea it is meant to inform
        self.assertLess(prompt.index("Closest already-delivered"),
                        prompt.index("Brian's rough idea"))

    def test_no_match_means_no_block(self):
        self._mission("improve the provenance scoreboard rendering")
        transport = _StubTransport()

        view = self.start(transport, "bake sourdough croissants")

        self.assertEqual(view["state"], "PLANNING")
        self.assertNotIn("Closest already-delivered", transport.prompts[0])

    def test_empty_graph_still_plans_without_the_block(self):
        transport = _StubTransport()

        view = self.start(transport, "build a fresh feature")

        self.assertEqual(view["state"], "PLANNING")
        prompt = transport.prompts[0]
        self.assertNotIn("Closest already-delivered", prompt)
        self.assertIn("Brian's rough idea:\nbuild a fresh feature", prompt)


if __name__ == "__main__":
    unittest.main()
