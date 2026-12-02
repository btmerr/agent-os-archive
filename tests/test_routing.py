"""Routing policy, canonical Mission, digest, evidence, and presentation contracts.

Also hosts Delegation Frontier unit tests (read-side advisory analysis) so the
already-registered routing lane in tools/test_gate.py's CANONICAL_LANES covers
them without introducing a new top-level test module.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from agentos.delegation_frontier import (
    KIND_COUNTERFACTUAL, KIND_OBSERVED, ROUTE_TAXONOMY,
    analyze_fixture_document, compare_delegation_routes,
    format_report_text, infer_observed_route,
    owner_attention_minutes_from_timestamps,
)
from agentos.graph import NODE_TYPES
from agentos.mission import mission_digest, validate_mission_payload
from agentos.oracle.planner import Planner, TURN_SCHEMA, _evidence_pack
from agentos.roles import snapshot_role
from agentos.routing import (
    ROUTING_POLICY, CapabilityTierError, _validate_capability_tiers,
    capability_tier, classify_oracle_effort, load_capability_tiers,
    recommendation, reviewer_meets_capability_floor, routing_snapshot,
)

from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


FIXTURE_PATH = (
    Path(__file__).resolve().parent / "fixtures" / "delegation_frontier_cases.json"
)
POLICY_PATH = Path("agentos/routing_policy.json")


class RoutingPolicyTest(unittest.TestCase):
    def digest(self, *paths, truncated=False):
        return {"tree": list(paths), "tree_truncated": truncated,
                "file_count": len(paths)}

    def test_precall_oracle_effort_uses_positive_resolved_evidence(self):
        digest = self.digest(
            "docs/COST_MODEL.md", "tests/test_routing.py", "src/app.py")
        low = classify_oracle_effort(
            "Correct a typo in docs/COST_MODEL.md only", digest)
        medium = classify_oracle_effort(
            "Add a focused case in tests/test_routing.py", digest)
        bounded_code = classify_oracle_effort(
            "Make a focused low-risk change in src/app.py", digest)

        self.assertEqual(low["effort"], "low")
        self.assertEqual(low["evidence"]["policy_cell"], "low/docs-only")
        self.assertEqual(medium["effort"], "medium")
        self.assertEqual(medium["evidence"]["policy_cell"], "low/small-code")
        self.assertEqual(bounded_code["effort"], "medium")

    def test_readme_name_resolves_through_digest_metadata(self):
        digest = self.digest("README.md", "src/app.py")
        digest["readme"] = {"path": "README.md", "head": "# Product"}

        classified = classify_oracle_effort(
            "Correct one typo in the README only", digest)

        self.assertEqual(classified["effort"], "low")
        self.assertEqual(classified["evidence"]["resolved_paths"], ["README.md"])

    def test_precall_oracle_effort_falls_back_high_on_ambiguity(self):
        digest = self.digest(
            "docs/COST_MODEL.md", "src/app.py", "agentos/service.py")
        cases = {
            "no paths": "Improve planning quality",
            "unresolved": "Edit docs/MISSING.md",
            "mixed": "Update docs/COST_MODEL.md and src/app.py",
            "protected": "Make a focused change to agentos/service.py",
            "broad": "Rewrite all documentation in docs/COST_MODEL.md",
            "insufficient": "Change src/app.py",
            "size_without_risk": "Make a focused change in src/app.py",
        }
        for label, text in cases.items():
            with self.subTest(label=label):
                classified = classify_oracle_effort(text, digest)
                self.assertEqual(classified["effort"], "high")
                self.assertTrue(classified["evidence"]["reason"])

    def test_home_protected_path_prefixes_force_high_risk(self):
        home = {"slug": "btmerr/agent-os-v1"}
        for path in ("agentos/service.py", "agentos", "agentos/", "."):
            self.assertEqual(routing_snapshot(
                repository=home, writable_paths=[path], size="small-code",
                executor=None, planning_effort=None, reviewer_tier=None,
            )["risk_tier"], "high")
        for path in ("agentos/service.py.notes", "tools/service.py", "tests"):
            self.assertEqual(routing_snapshot(
                repository=home, writable_paths=[path], size="small-code",
                executor=None, planning_effort=None, reviewer_tier=None,
            )["risk_tier"], "low")
    def test_all_six_policy_rows(self):
        expected = {
            ("low", "docs-only"): ("low", "opencode", "light"),
            ("low", "small-code"): ("medium", "codex", "standard"),
            ("low", "large-code"): ("medium", "claude", "standard"),
            ("high", "docs-only"): ("medium", "codex", "standard"),
            ("high", "small-code"): ("high", "claude", "strict"),
            ("high", "large-code"): ("high", "claude", "strict"),
        }
        self.assertEqual(set(ROUTING_POLICY), set(expected))
        for key, values in expected.items():
            route = recommendation(*key)
            self.assertEqual(
                (route["planning_effort"], route["executor"], route["reviewer_tier"]),
                values,
            )

    def test_defaults_and_independent_explicit_overrides(self):
        default = routing_snapshot(
            repository={"slug": "foreign/repo"}, writable_paths=["src/app.py"],
            size="small-code", executor=None, planning_effort=None,
            reviewer_tier=None,
        )
        self.assertEqual(default["selected"], default["recommended"])
        self.assertFalse(any(default["overrides"].values()))

        overridden = routing_snapshot(
            repository={"slug": "foreign/repo"}, writable_paths=["src/app.py"],
            size="small-code", executor="grok", planning_effort="low",
            reviewer_tier="light",
        )
        self.assertEqual(overridden["selected"], {
            "executor": "grok", "planning_effort": "low", "reviewer_tier": "light",
        })
        self.assertTrue(all(overridden["overrides"].values()))
        self.assertEqual(overridden["recommended"], default["recommended"])

    def test_oracle_contract_requires_judgment_and_nullable_selections(self):
        mission = TURN_SCHEMA["properties"]["mission"]
        for field in ("size_judgment", "executor", "planning_effort", "reviewer_tier"):
            self.assertIn(field, mission["required"])
        self.assertIn("null", mission["properties"]["executor"]["type"])


class CanonicalRoutingTest(unittest.TestCase):
    def proposal(self, **route):
        mission = {
            "goal": "ship", "outcome": "shipped", "why": "needed",
            "included_scope": ["code"], "excluded_scope": ["other"],
            "writable_paths": ["src/app.py"],
            "verification_commands": [["python3", "-m", "unittest"]],
            "network": False,
            "limits": {"timeout_seconds": 900, "max_files": 2, "max_diff_lines": 100},
            "delivery": {"title": "Ship"}, "success_criteria": ["works"], "risks": [],
            "size_judgment": "small-code", "executor": None,
            "planning_effort": None, "reviewer_tier": None,
        }
        mission.update(route)
        return {"kind": "proposal", "text": "ready", "mission": mission}

    def canonical(self, **route):
        conversation = SimpleNamespace(payload={
            "engine": "grok",
            "repository": {"root": "/repo", "slug": "foreign/repo",
                           "base_branch": "main", "base_commit": "abc"},
            "execution_role": snapshot_role(phase="execution"),
        })
        return Planner._canonical_mission(None, conversation, self.proposal(**route))

    def test_selected_executor_is_existing_engine_and_snapshot_validates(self):
        mission = self.canonical()
        self.assertEqual(mission["engine"], "claude")
        self.assertEqual(mission["routing"]["selected"]["executor"], "claude")
        self.assertEqual(validate_mission_payload(mission), [])
        self.assertIn("digest", mission["execution_role"])

    def test_override_is_preserved_and_visible_in_evidence(self):
        mission = self.canonical(executor="codex", planning_effort="medium")
        self.assertEqual(mission["engine"], "codex")
        self.assertTrue(mission["routing"]["overrides"]["executor"])
        self.assertFalse(mission["routing"]["overrides"]["reviewer_tier"])
        self.assertEqual(_evidence_pack(mission)["routing"], mission["routing"])

    def test_every_routing_change_changes_digest(self):
        mission = self.canonical()
        base = mission_digest(mission)
        for path, value in (
            (("size",), "large-code"),
            (("recommended", "executor"), "codex"),
            (("selected", "executor"), "grok"),
            (("overrides", "executor"), True),
        ):
            changed = copy.deepcopy(mission)
            target = changed["routing"]
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            self.assertNotEqual(mission_digest(changed), base)

    def test_engine_with_no_healthy_host_is_left_out_with_its_reason(self):
        # 2026-10-26: two Builds routed to muse while its only Fly host was
        # parked and waited two hours (idea 01M5XB97CX). The capability table
        # already leaves such an engine out; the decision now says why.
        from agentos.routing_ledger import EngineChoices
        choices = EngineChoices({"claude", "codex"}, {"muse": "engine-unavailable:fly_host_parked"})
        planner = SimpleNamespace(graph=None, execution_engines=choices)
        conversation = SimpleNamespace(payload={
            "engine": "grok",
            "repository": {"root": "/repo", "slug": "foreign/repo",
                           "base_branch": "main", "base_commit": "abc"},
            "execution_role": snapshot_role(phase="execution"),
            "available_execution_engines": ["claude", "codex", "muse"],
        })
        mission = Planner._canonical_mission(planner, conversation, self.proposal())
        evidence = mission["routing_decision"]["evidence"]
        self.assertEqual(evidence["eligible_engines"], ["claude", "codex"])
        self.assertIn({"engine": "muse", "reason": "engine-unavailable:fly_host_parked"},
                      evidence["rejections"])
        self.assertNotEqual(mission["engine"], "muse")
        self.assertEqual(validate_mission_payload(mission), [])

    def test_planner_keeps_the_rejections_its_engine_choices_carry(self):
        from agentos.routing_ledger import EngineChoices
        choices = EngineChoices({"codex"}, {"kimi": "engine-unavailable:fly_host_parked"})
        planner = Planner(None, {"codex": object()}, execution_engines=choices)
        self.assertEqual(planner.execution_engines, {"codex"})
        self.assertEqual(planner.execution_engines.rejections, {"kimi": "engine-unavailable:fly_host_parked"})
        self.assertEqual(Planner(None, {"codex": object()}).execution_engines, {"codex"})

    def test_tampered_recommendation_is_rejected(self):
        mission = self.canonical()
        mission["routing"]["recommended"]["executor"] = "codex"
        self.assertIn("invalid:routing.recommendation", validate_mission_payload(mission))


class CapabilityTierTest(unittest.TestCase):
    """routing_policy.json v4 schema and capability-tier taxonomy."""

    def setUp(self):
        self.tiers = load_capability_tiers()

    def configured_pairs(self):
        policy = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
        pairs = []
        for entry in policy["classes"].values():
            pairs.append((entry["engine"], entry.get("model")))
            fallback = entry.get("fallback")
            if fallback:
                pairs.append((fallback["engine"], fallback.get("model")))
        return policy, pairs

    def test_checked_in_policy_is_v5_and_defines_ordered_tiers(self):
        policy, _ = self.configured_pairs()
        self.assertEqual(policy["version"], 6)
        order = self.tiers["order"]
        self.assertGreaterEqual(len(order), 3)
        self.assertEqual(len(set(order)), len(order))

    def test_checked_in_policy_has_only_the_live_schema(self):
        policy, _ = self.configured_pairs()
        self.assertEqual(
            set(policy),
            {"version", "note", "classes", "review", "capability_tiers", "notes"})
        self.assertEqual(set(policy["review"]), {"retired_shadow_candidates"})
        for name, entry in policy["classes"].items():
            with self.subTest(name=name):
                self.assertEqual(
                    set(entry), {"engine", "model", "effort", "fallback"})

    def test_every_configured_engine_model_pair_resolves_to_a_tier(self):
        _, pairs = self.configured_pairs()
        known = set(self.tiers["order"])
        for engine, model in pairs:
            if engine == "inherit":
                continue  # a policy directive, not an engine
            with self.subTest(engine=engine, model=model):
                tier = capability_tier(engine, model, tiers=self.tiers)
                self.assertIn(tier, known)

    def test_unknown_model_falls_back_to_engine_default(self):
        self.assertEqual(
            capability_tier("codex", "gpt-99-nonexistent", tiers=self.tiers),
            self.tiers["engines"]["codex"]["default"])
        self.assertEqual(
            capability_tier("opencode", "opencode/mystery-1", tiers=self.tiers),
            self.tiers["engines"]["opencode"]["default"])

    def test_unknown_engine_fails_closed(self):
        with self.assertRaises(CapabilityTierError):
            capability_tier("not-an-engine", None, tiers=self.tiers)

    def test_v4_pro_is_agentic_and_flash_stays_bulk(self):
        self.assertEqual(
            capability_tier(
                "opencode", "opencode/deepseek-v4-pro", tiers=self.tiers),
            "agentic")
        self.assertEqual(
            capability_tier(
                "opencode", "opencode/deepseek-v4-flash", tiers=self.tiers),
            "bulk")

    def test_cheap_cells_pin_v4_pro_and_floor_cells_do_not(self):
        policy, _ = self.configured_pairs()
        docs = policy["classes"]["docs-sweep"]
        self.assertEqual(docs["engine"], "grok")
        self.assertIsNone(docs["model"])
        self.assertEqual(docs["effort"], "low")
        self.assertEqual(docs["fallback"], {
            "engine": "opencode", "model": "opencode/deepseek-v4-pro"})
        grok_fallback = {"engine": "grok", "model": None}
        for name in ("service-core", "enforcement-core", "product-surface",
                     "analytics-read-side", "adapter", "test-infra"):
            self.assertEqual(
                policy["classes"][name]["fallback"], grok_fallback, name)
        for name in ("service-core", "hardest-design", "adapter",
                     "graph-module", "ui-proofed", "research", "test-infra"):
            entry = policy["classes"][name]
            self.assertNotEqual(
                entry.get("model"), "opencode/deepseek-v4-pro", name)
            fallback = entry.get("fallback") or {}
            self.assertNotEqual(
                fallback.get("model"), "opencode/deepseek-v4-pro", name)

    def test_doctrine_pairs_rank_in_strict_ascending_order(self):
        models = (
            "opencode/deepseek-v4-flash",   # bulk
            "opencode/claude-haiku-4-5",    # light
            "opencode/gemini-3.5-flash",    # mid
            "opencode/claude-opus-5",       # agentic (owner floor ruling:
                                            # downgrades land on Opus 5,
                                            # never 4.8)
            "opencode/claude-fable-5",      # frontier
        )
        ranks = [
            self.tiers["rank"][capability_tier("opencode", model, tiers=self.tiers)]
            for model in models
        ]
        self.assertEqual(ranks, sorted(ranks))
        self.assertEqual(len(set(ranks)), len(ranks))

    def test_floor_satisfied_when_reviewer_stronger_or_equal(self):
        # strictly above: frontier reviews bulk
        self.assertTrue(reviewer_meets_capability_floor(
            "opencode", "opencode/claude-fable-5",
            "opencode", "opencode/deepseek-v4-flash", tiers=self.tiers))
        # strictly above across engines: agentic reviews light
        self.assertTrue(reviewer_meets_capability_floor(
            "claude", "claude-opus-5",
            "opencode", "opencode/claude-haiku-4-5", tiers=self.tiers))
        # equal tier: agentic reviews agentic
        self.assertTrue(reviewer_meets_capability_floor(
            "claude", "claude-opus-5", "codex", None, tiers=self.tiers))
        self.assertTrue(reviewer_meets_capability_floor(
            "codex", "gpt-5.6-luna", "kimi", "kimi-code/k3", tiers=self.tiers))

    def test_floor_violated_when_reviewer_strictly_below(self):
        self.assertFalse(reviewer_meets_capability_floor(
            "opencode", "opencode/claude-haiku-4-5",
            "claude", "claude-opus-5", tiers=self.tiers))
        self.assertFalse(reviewer_meets_capability_floor(
            "opencode", "opencode/deepseek-v4-flash",
            "kimi", "kimi-code/k3", tiers=self.tiers))
        self.assertFalse(reviewer_meets_capability_floor(
            "opencode", "opencode/gemini-3.5-flash",
            "grok", None, tiers=self.tiers))

    def test_malformed_capability_tiers_block_raises_typed_error(self):
        good = json.loads(POLICY_PATH.read_text(encoding="utf-8"))["capability_tiers"]
        first = good["order"][0]
        variants = (
            None,                                                     # missing
            "bulk",                                                   # not a dict
            {"engines": good["engines"]},                             # no order
            {"order": [], "engines": good["engines"]},                # empty order
            {"order": [first, first], "engines": good["engines"]},    # dup order
            {"order": good["order"], "engines": []},                  # engines type
            {"order": good["order"], "engines": {}},                  # no engines
            {"order": good["order"],
             "engines": {"codex": {"default": "nope", "models": {}}}},
            {"order": good["order"],
             "engines": {"codex": {"models": {}}}},                   # no default
            {"order": good["order"],
             "engines": {"codex": {"default": first, "models": []}}},
            {"order": good["order"],
             "engines": {"codex": {"default": first,
                                   "models": {"m-1": "nope"}}}},
        )
        for variant in variants:
            with self.subTest(variant=repr(variant)[:70]):
                with self.assertRaises(CapabilityTierError):
                    _validate_capability_tiers(variant)

    def test_malformed_policy_file_raises_typed_error(self):
        policy = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
        policy["capability_tiers"] = {"order": ["only-tier"], "engines": {}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "routing_policy.json"
            path.write_text(json.dumps(policy), encoding="utf-8")
            with self.assertRaises(CapabilityTierError):
                load_capability_tiers(path)
        with self.assertRaises(CapabilityTierError):
            load_capability_tiers(Path(tmp) / "missing.json")


class PresentationContractTest(unittest.TestCase):
    def test_approval_and_notification_render_all_route_dimensions(self):
        web = Path("agentos/web/app.js").read_text(encoding="utf-8")
        attention = Path("agentos/attention.py").read_text(encoding="utf-8")
        for token in ("risk_tier", "size", "planning_effort", "executor", "reviewer_tier",
                      "override", "recommended"):
            self.assertIn(token, web)
        for token in ("route:", "planning_effort", "executor", "reviewer_tier", "override"):
            self.assertIn(token, attention)


class DelegationFrontierFixtureTest(unittest.TestCase):
    """Fixture-backed Delegation Frontier proofs (no live graph)."""

    @classmethod
    def setUpClass(cls):
        cls.document = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        cls.report = analyze_fixture_document(cls.document)

    def test_taxonomy_covers_required_routes(self):
        required = {
            "owner-direct", "deterministic-tool", "cheaper-executor",
            "frontier-planner", "independent-reviewer", "decomposition",
            "defer-decline",
        }
        self.assertEqual(set(ROUTE_TAXONOMY), required)
        self.assertEqual(self.report["route_taxonomy"], list(ROUTE_TAXONOMY))

    def test_at_least_one_mission_compares_three_or_more_routes(self):
        multi = [
            m for m in self.report["missions"]
            if len(m.get("routes") or ()) >= 3
        ]
        self.assertTrue(multi, "expected a mission with >=3 routes")
        mission = multi[0]
        names = {entry["route"] for entry in mission["routes"]}
        self.assertIn(mission["observed_route"], names)
        self.assertGreaterEqual(len(names), 3)

    def test_observed_vs_counterfactual_labeling_and_uncertainty(self):
        for mission in self.report["missions"]:
            observed = [
                r for r in mission["routes"] if r["kind"] == KIND_OBSERVED
            ]
            counterfactuals = [
                r for r in mission["routes"] if r["kind"] == KIND_COUNTERFACTUAL
            ]
            self.assertEqual(len(observed), 1, mission["mission_id"])
            self.assertEqual(observed[0]["route"], mission["observed_route"])
            self.assertEqual(
                observed[0]["uncertainty_tier"], "observed")
            self.assertGreaterEqual(
                len(counterfactuals), 2, mission["mission_id"])
            for entry in counterfactuals:
                self.assertEqual(entry["kind"], KIND_COUNTERFACTUAL)
                self.assertTrue(
                    entry.get("uncertainty_tier"),
                    f"counterfactual missing uncertainty: {entry}",
                )
                self.assertNotEqual(entry["uncertainty_tier"], "observed")

    def test_cost_completeness_surfaced_explicitly(self):
        by_id = {m["mission_id"]: m for m in self.report["missions"]}
        incomplete = by_id["fixture-incomplete-cost"]
        self.assertFalse(incomplete["cost_evidence"]["complete"])
        self.assertIsNone(incomplete["cost_usd"])
        for route in incomplete["routes"]:
            self.assertIn("complete", route["cost_evidence"])
            self.assertIn("basis", route["cost_evidence"])

        complete = by_id["fixture-cheap-executor-observed"]
        self.assertTrue(complete["cost_evidence"]["complete"])
        self.assertIsNotNone(complete["cost_usd"])
        observed = next(
            r for r in complete["routes"] if r["kind"] == KIND_OBSERVED)
        self.assertTrue(observed["cost_evidence"]["complete"])

    def test_unmeasured_ledger_does_not_fabricate_owner_divergence(self):
        divergences = self.report["owner_directive_divergences"]
        self.assertTrue(divergences, "expected an owner-directive comparison")
        hit = next(
            (d for d in divergences
             if d.get("mission_id") == "fixture-owner-directive-divergence"
             and d.get("diverged") is False),
            None,
        )
        self.assertIsNotNone(hit)
        self.assertEqual(hit["owner_engine"], "claude")
        # These historical fixture rows predate measured usage. They cannot be
        # ranked on the merged comparable basis, so class policy remains truth.
        self.assertEqual(hit["ledger_recommended_engine"], "claude")
        self.assertEqual(hit["ledger_winning_rule"], "mission-class-policy")
        delta = hit["outcome_delta"]
        self.assertTrue(delta["accepted"])
        self.assertEqual(delta["observed_outcome"], "merged")
        self.assertEqual(delta["note"],
                         "owner-directive matched ledger recommendation")

    def test_defer_route_observed_from_fixture_hint(self):
        by_id = {m["mission_id"]: m for m in self.report["missions"]}
        deferred = by_id["fixture-defer-decline"]
        self.assertEqual(deferred["observed_route"], "defer-decline")
        self.assertFalse(deferred["accepted_outcome"])

    def test_owner_attention_timestamp_helper(self):
        result = owner_attention_minutes_from_timestamps([
            ("2026-08-01T10:00:00+00:00", "2026-08-01T10:15:00+00:00"),
            ("2026-08-01T11:00:00+00:00", "2026-08-01T11:05:00+00:00"),
            ("bad", "also-bad"),
        ])
        self.assertEqual(result["owner_attention_minutes"], 20.0)
        self.assertEqual(result["decision_answer_pairs"], 2)
        self.assertEqual(result["skipped_pairs"], 1)

    def test_infer_observed_route_taxonomy_branches(self):
        self.assertEqual(
            infer_observed_route(
                engine="kimi", state="MERGED", has_runs=True,
                outcome_overall="merged", has_binding_review=True),
            "cheaper-executor",
        )
        self.assertEqual(
            infer_observed_route(
                engine="claude", state="MERGED", has_runs=True,
                outcome_overall="merged", has_binding_review=True),
            "frontier-planner",
        )
        self.assertEqual(
            infer_observed_route(
                engine=None, state="CANCELLED", has_runs=False,
                outcome_overall="stopped", has_binding_review=False,
                explicit_hint="defer-decline"),
            "defer-decline",
        )

    def test_format_report_text_mentions_counterfactuals(self):
        text = format_report_text(self.report)
        self.assertIn("Delegation Frontier", text)
        self.assertIn("counterfactual", text)
        self.assertIn("fixture-owner-directive-divergence", text)


class DelegationFrontierNativeTest(NativeGraphCase):
    def test_compare_delegation_routes_is_read_only_on_empty_graph(self):
        before = {kind: list(self.graph.iter_type(kind)) for kind in NODE_TYPES}
        missions_before = self.graph.mission_rows(limit=1000)
        report = compare_delegation_routes(self.graph, [])
        after = {kind: list(self.graph.iter_type(kind)) for kind in NODE_TYPES}
        missions_after = self.graph.mission_rows(limit=1000)
        self.assertEqual(report["mission_count"], 0)
        self.assertEqual(before, after)
        self.assertEqual(missions_before, missions_after)


if __name__ == "__main__":
    unittest.main()
