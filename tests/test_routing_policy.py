import copy
import unittest
from pathlib import Path
from types import SimpleNamespace

from agentos.mission import mission_digest, validate_mission_payload
from agentos.oracle.planner import Planner
from agentos.routing_ledger import (MISSION_CLASSES, RoutingPolicyError,
    load_routing_policy, resolve_routing, validate_routing_policy)
from agentos.runner.opencode import OPENCODE_DEFAULT_MODEL, OpenCodeAdapter


def row(engine, merged=5, rate=1.0, cost=1.0, complete=True):
    return {"mission_class": "service-core", "engine": engine,
            "sample_counts": {"merged": merged}, "merged_rate": rate,
            "cost_per_merged_pr_usd": cost,
            "cost_evidence": {
                "complete": complete,
                "basis": "reported" if complete else None,
                "usage_measured": complete,
            }}


class RoutingPolicyTest(unittest.TestCase):
    def setUp(self):
        self.policy = load_routing_policy()
        self.engines = ["claude", "codex", "grok", "hermes", "kimi", "opencode"]

    def resolve(self, mission_class="service-core", **kw):
        return resolve_routing(mission_class=mission_class, policy=self.policy,
            eligible_engines=kw.pop("eligible_engines", self.engines),
            planning_engine=kw.pop("planning_engine", "codex"), **kw)

    def test_policy_validation_requires_all_classes_and_allows_reserved(self):
        validate_routing_policy(self.policy)
        self.assertTrue(set(MISSION_CLASSES) <= set(self.policy["classes"]))
        broken = {**self.policy, "classes": dict(self.policy["classes"])}
        del broken["classes"][MISSION_CLASSES[0]]
        with self.assertRaises(RoutingPolicyError):
            validate_routing_policy(broken)

    def test_all_seven_cold_start_defaults_and_inherit(self):
        for mission_class in MISSION_CLASSES:
            result = self.resolve(mission_class)
            entry = self.policy["classes"][mission_class]
            expected = "codex" if entry["engine"] == "inherit" else entry["engine"]
            self.assertEqual(result["engine"], expected)
            self.assertEqual(result["execution_effort"],
                             entry["effort"] if expected in ("codex", "claude") else None)

    def test_eligible_owner_directive_precedes_automatic_rules(self):
        self.assertEqual(self.resolve(owner_engine="opencode",
            ledger_rows=[row("claude")])["winning_rule"], "owner-directive")
        selected = self.resolve(owner_engine="opencode",
                                ledger_rows=[row("claude", cost=.1)])
        self.assertEqual(selected["engine"], "opencode")
        self.assertTrue(selected["evidence"]["owner_engine_eligible"])
        self.assertNotEqual(self.resolve("graph-module",
            explicit_reviewer="claude")["engine"], "claude")

    def test_ineligible_owner_directive_is_refused_with_stable_state(self):
        with self.assertRaisesRegex(
                RoutingPolicyError,
                r"^routing\.owner_engine:owner-adapter:engine-ineligible$"):
            self.resolve(owner_engine="owner-adapter",
                         eligible_engines=["codex"])

    def test_unavailable_policy_uses_deterministic_fallback(self):
        result = self.resolve("docs-sweep", eligible_engines=["hermes"])
        self.assertEqual((result["engine"], result["winning_rule"]),
                         ("hermes", "deterministic-fallback"))

    def test_threshold_unknown_cost_and_qualified_winner(self):
        # The ledger cost path serves METERED engines only; subscription-pool
        # engines route by proportional allocation and are rejected here as
        # engine-ineligible by design (ROUTE-2).
        below = self.resolve(ledger_rows=[row("opencode", merged=4)])
        self.assertEqual(below["engine"], "codex")
        self.assertIn({"engine": "opencode", "reason": "below-merged-threshold"},
                      below["evidence"]["rejections"])
        unmeasured = self.resolve(ledger_rows=[row(
            "opencode", cost=None, complete=False)])
        self.assertEqual(unmeasured["engine"], "codex")
        self.assertIn({"engine": "opencode", "reason": "usage-unmeasured"},
                      unmeasured["evidence"]["rejections"])
        pool = self.resolve(ledger_rows=[row("claude", merged=5, cost=.1)])
        self.assertIn({"engine": "claude", "reason": "engine-ineligible"},
                      pool["evidence"]["rejections"])
        qualified = self.resolve(
            ledger_rows=[row("opencode", merged=5, cost=.1)])
        self.assertEqual(qualified["engine"], "opencode")
        self.assertEqual(qualified["winning_rule"], "qualified-ledger")

    def test_tie_break_is_stable_and_lexical(self):
        # Two metered engines (muse joined the allocation pool on 2026-10-12,
        # so it no longer reaches the qualified-ledger tie-break).
        rows = [row("opencode", cost=.5, rate=.5), row("hermes", cost=.5, rate=.5)]
        eligible = ["hermes", "opencode"]
        a = self.resolve(ledger_rows=rows, eligible_engines=eligible)
        b = self.resolve(ledger_rows=list(reversed(rows)),
                         eligible_engines=eligible)
        self.assertEqual(a, b)
        self.assertEqual(a["engine"], "hermes")
        self.assertEqual(a["winning_rule"], "qualified-ledger")

    def test_opencode_model_argv_is_exact(self):
        argv = OpenCodeAdapter(executable=Path("/usr/bin/true")).build_argv(
            worktree=Path("/tmp/wt"), model="opencode/deepseek-v4-flash")
        self.assertEqual(argv[argv.index("--model") + 1],
                         "opencode/deepseek-v4-flash")

    def test_unrouted_opencode_argv_uses_the_v4_pro_pin(self):
        argv = OpenCodeAdapter(executable=Path("/usr/bin/true")).build_argv(
            worktree=Path("/tmp/wt"))
        self.assertEqual(argv[argv.index("--model") + 1], OPENCODE_DEFAULT_MODEL)

    def test_docs_sweep_is_grok_and_fallbacks_follow_the_vendor_order(self):
        docs = self.policy["classes"]["docs-sweep"]
        self.assertEqual(docs["engine"], "grok")
        self.assertIsNone(docs["model"])
        self.assertEqual(docs["effort"], "low")
        self.assertEqual(docs["fallback"], {
            "engine": "opencode", "model": "opencode/deepseek-v4-pro"})
        research = self.policy["classes"]["research"]
        self.assertEqual(research["engine"], "grok")
        self.assertIsNone(research["model"])
        self.assertEqual(research["effort"], "medium")
        grok_fallback = {"engine": "grok", "model": None}
        for name in ("service-core", "enforcement-core", "product-surface",
                     "analytics-read-side", "adapter", "test-infra"):
            self.assertEqual(
                self.policy["classes"][name]["fallback"], grok_fallback, name)
        self.assertEqual(self.policy["classes"]["hardest-design"]["fallback"],
                         {"engine": "codex", "model": None})
        self.assertEqual(self.policy["classes"]["research"]["fallback"],
                         {"engine": "muse", "model": None})
        self.assertEqual(self.policy["classes"]["graph-module"]["fallback"],
                         {"engine": "claude", "model": "claude-opus-5-5"})
        self.assertEqual(self.policy["classes"]["ui-proofed"]["fallback"],
                         {"engine": "claude", "model": "claude-opus-5-5"})
        self.assertIsNone(self.policy["classes"]["bounded-fix"]["fallback"])
        note = next(text for text in self.policy["notes"]
                    if text.startswith("2026-10-06 owner directive from Brian"))
        self.assertIn("Grok replaces OpenCode as the class fallback", note)
        self.assertIn(
            "null Grok model resolves to the current Grok default at selection",
            note)
        self.assertIn("deepseek-v4-pro", note)
        self.assertIn("2026-08-21", note)

    def canonical_mission(self):
        conversation = SimpleNamespace(payload={
            "engine": "claude",
            "repository": {"root": "/repo", "base_branch": "main",
                           "base_commit": "abc"},
            "available_execution_engines": self.engines,
        })
        proposal = {"kind": "proposal", "text": "ready", "mission": {
            "goal": "fix", "outcome": "done", "included_scope": ["code"],
            "excluded_scope": ["other"], "writable_paths": ["agentos/x.py"],
            "verification_commands": [["python3", "-m", "unittest"]],
            "network": False,
            "limits": {"timeout_seconds": 900, "max_files": 2,
                       "max_diff_lines": 100},
            "delivery": {"title": "fix"}, "success_criteria": ["passes"],
            "size_judgment": "small-code", "executor": None,
            "planning_effort": None, "reviewer_tier": None,
        }}
        return Planner._canonical_mission(None, conversation, proposal)

    def test_m2_selection_is_digest_bound(self):
        mission = self.canonical_mission()
        digest = mission_digest(mission)
        changes = {"engine": "hermes", "model": "different/model",
                   "execution_effort": "high", "routing_rationale": {}}
        for key, value in changes.items():
            changed = copy.deepcopy(mission)
            changed[key] = value
            self.assertNotEqual(mission_digest(changed), digest, key)

    def test_m1_routing_snapshot_remains_valid(self):
        legacy = self.canonical_mission()
        legacy.pop("model")
        legacy.pop("execution_effort")
        self.assertIn("mission_class", legacy)
        self.assertIn("routing_rationale", legacy)
        self.assertEqual(validate_mission_payload(legacy), [])


if __name__ == "__main__":
    unittest.main()
