"""PR642 WP 5.9: the Oracle planner writes one validated, versioned routing
decision; the M2 executor-mismatch exception is gone.

Proves, in one focused module:
  - validate_routing_policy()/load_routing_policy() still reject a malformed
    capability_tiers block the same way they already reject a malformed
    classes block;
  - compose_routing_decision()/build_routing_decision() never record a
    reason that implies unchanged / not-overridden while selected !=
    recommended, across the full risk/size x mission-class x owner/ledger
    matrix, including the added reviewer_tier field;
  - Planner canonicalization calls compose_routing_decision() exactly once
    and every compatibility-facing Mission field (routing, engine, model,
    execution_effort, mission_class, engine_mix, routing_rationale) is a
    read-only projection of that one decision;
  - Mission validation validates the authoritative routing_decision
    directly and the former M2 executor-mismatch exception is gone: a
    hand-crafted legacy-shaped payload that used to slip through it is now
    rejected;
  - historical M1 and M2 Mission fixtures (no routing_decision at all)
    still validate, and mission_routing_view() (the non-mutating read
    adapter) projects the same executor/effort/class/reviewer/inherit
    interpretation for them as it does for a fresh routing_decision Mission;
  - the PR642-WP5.9-HANDOFF sentinel and the "still the live Mission-payload
    writer" claims are gone.
"""

from __future__ import annotations

import copy
import inspect
import itertools
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest

from agentos import routing as routing_module
from agentos import routing_ledger as routing_ledger_module
from agentos.mission import (
    MissionError, check_approval, mission_digest, mission_routing_view, validate_mission_payload,
)
from agentos.oracle.planner import Planner
from agentos.routing import (
    RISK_TIERS, ROUTING_DECISION_REASONS, ROUTING_DECISION_SCHEMA_VERSION,
    SIZES, RoutingDecisionError, build_routing_decision, compose_routing_decision,
    routing_snapshot, validate_routing_decision,
)
from agentos.routing_ledger import (
    CLASSIFIER_VERSION, MISSION_CLASSES, RoutingPolicyError,
    load_routing_policy, resolve_execution_model, resolve_routing,
    validate_routing_policy,
)
from agentos.runner.codex import CodexAdapter
from agentos.usage import stream_model

POLICY_PATH = Path("agentos/routing_policy.json")
ELIGIBLE = ("claude", "codex", "grok", "hermes", "kimi", "opencode")
OWNER_ENGINE = "grok"
LEDGER_ENGINE = "kimi"
ROUTE_FIELDS = ("executor", "planning_effort", "execution_effort", "reviewer_tier")


def _risk_inputs(risk_tier: str) -> tuple[dict, list[str]]:
    if risk_tier == "low":
        return {"slug": "btmerr/agent-os-v1"}, ["docs/COST_MODEL.md"]
    return {"slug": "acme/app"}, ["src/app.py"]


def _ledger_row(mission_class: str, engine: str = LEDGER_ENGINE) -> dict:
    return {"mission_class": mission_class, "engine": engine,
            "sample_counts": {"merged": 5}, "merged_rate": 1.0,
            "cost_per_merged_pr_usd": 0.1,
            "cost_evidence": {
                "complete": True, "basis": "reported", "usage_measured": True}}


def _decision(*, risk_tier, size, mission_class, owner, ledger, **extra):
    repository, paths = _risk_inputs(risk_tier)
    owner_engine = OWNER_ENGINE if owner else None
    return build_routing_decision(
        repository=repository, writable_paths=paths, size=size,
        mission_class=mission_class, executor=owner_engine,
        owner_engine=owner_engine,
        policy=extra.get("policy") or load_routing_policy(),
        eligible_engines=extra.get("eligible_engines", ELIGIBLE),
        ledger_rows=[_ledger_row(mission_class)] if ledger else (),
        planning_effort=extra.get("planning_effort"),
        reviewer_tier=extra.get("reviewer_tier"),
        planning_engine=extra.get("planning_engine"),
        explicit_reviewer=extra.get("explicit_reviewer"),
        selection_key=extra.get("selection_key", "decision-matrix-key"),
        engine_slots=extra.get("engine_slots", {
            "claude": 2, "codex": 2, "grok": 1, "kimi": 1}),
    )


MATRIX = tuple(itertools.product(
    RISK_TIERS, SIZES, MISSION_CLASSES, (False, True), (False, True),
))


class GateManifestRegistrationTest(unittest.TestCase):
    def test_module_is_registered_in_canonical_lanes(self):
        manifest = json.loads(
            (Path(__file__).resolve().parent / "gate_manifest.json").read_text())
        flat = {module for lane in manifest["canonical_lanes"] for module in lane}
        self.assertEqual(sum(1 for name in flat if name == "test_routing_decision"), 1)


class RoutingHistoryWindowTest(unittest.TestCase):
    def test_planning_reads_only_the_most_recent_missions(self):
        from agentos.oracle import planner
        rows = [{"mission_id": f"m{i:04d}", "updated_at": f"2026-10-{1 + i % 28:02d}T00:00:{i % 60:02d}Z"}
                for i in range(planner.ROUTING_HISTORY_MISSIONS + 50)]
        recent = planner._recent_history(rows)
        self.assertEqual(len(recent), planner.ROUTING_HISTORY_MISSIONS)
        newest = sorted(rows, key=lambda row: row["updated_at"], reverse=True)
        self.assertEqual(recent, newest[:planner.ROUTING_HISTORY_MISSIONS])
        self.assertEqual(planner._recent_history(rows[:3]), sorted(rows[:3], key=lambda row: row["updated_at"], reverse=True))


class CachedRoutingHistoryTest(unittest.TestCase):
    def test_native_graph_uses_the_scoreboard_report_and_never_scores_inline(self):
        from unittest import mock
        from agentos.oracle import planner
        report = {"routing_ledger": {"rows": [{"engine": "codex"}]}, "engine_score_rows": [{"engine": "claude"}]}
        observations = mock.Mock()
        graph = SimpleNamespace(database=SimpleNamespace(scoreboard_observations=observations))
        with mock.patch("agentos.scoreboard.compute") as compute, \
                mock.patch("agentos.engine_score.build_score_table") as score:
            observations.observe.return_value = (report, {"state": "ready"})
            self.assertEqual(planner._routing_history(graph),
                             (report["routing_ledger"], [{"engine": "codex"}], [{"engine": "claude"}]))
            observations.observe.return_value = (None, {"state": "warming"})
            self.assertEqual(planner._routing_history(graph), ({}, [], []))
            observations.observe.side_effect = RuntimeError("storage unavailable")
            self.assertEqual(planner._routing_history(graph), ({}, [], []))
        compute.assert_not_called()
        score.assert_not_called()


class SentinelRemovedTest(unittest.TestCase):
    """WP 5.9 deletes the handoff sentinel and the old-writer claims it made."""

    def test_sentinel_constant_no_longer_exists(self):
        self.assertFalse(hasattr(routing_module, "PR642_WP59_HANDOFF"))

    def test_no_source_file_still_claims_a_pending_handoff(self):
        for path in (Path("agentos/routing.py"), Path("agentos/routing_ledger.py"),
                     Path("agentos/oracle/planner.py"), Path("agentos/mission.py")):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("PR642-WP5.9-HANDOFF", text, path)
            self.assertNotIn("PR642_WP59_HANDOFF", text, path)

    def test_routing_snapshot_and_resolve_routing_no_longer_claim_to_be_writers(self):
        for source in (inspect.getsource(routing_module.routing_snapshot),
                       inspect.getsource(routing_ledger_module.resolve_routing)):
            self.assertNotIn("live Mission-payload writer", source)
            self.assertNotIn("live writer", source)


class UnifiedLoaderTest(unittest.TestCase):
    def setUp(self):
        self.policy = load_routing_policy()

    def test_checked_in_policy_loads_classes_and_capability_tiers(self):
        validate_routing_policy(self.policy)
        self.assertTrue(set(MISSION_CLASSES) <= set(self.policy["classes"]))
        self.assertIn("order", self.policy["capability_tiers"])
        self.assertIn("engines", self.policy["capability_tiers"])

    def test_malformed_classes_still_raise_routing_policy_error(self):
        broken = {**self.policy, "classes": dict(self.policy["classes"])}
        del broken["classes"][MISSION_CLASSES[0]]
        with self.assertRaises(RoutingPolicyError):
            validate_routing_policy(broken)

    def test_malformed_capability_tiers_raise_the_same_error_type(self):
        good = self.policy["capability_tiers"]
        first = good["order"][0]
        variants = (
            None,
            "bulk",
            {"engines": good["engines"]},
            {"order": [], "engines": good["engines"]},
            {"order": [first, first], "engines": good["engines"]},
            {"order": good["order"], "engines": []},
            {"order": good["order"], "engines": {}},
            {"order": good["order"],
             "engines": {"codex": {"default": "nope", "models": {}}}},
            {"order": good["order"],
             "engines": {"codex": {"models": {}}}},
            {"order": good["order"],
             "engines": {"codex": {"default": first, "models": []}}},
            {"order": good["order"],
             "engines": {"codex": {"default": first,
                                   "models": {"m-1": "nope"}}}},
        )
        for variant in variants:
            with self.subTest(variant=repr(variant)[:70]):
                broken = {**self.policy, "capability_tiers": variant}
                with self.assertRaises(RoutingPolicyError) as caught:
                    validate_routing_policy(broken)
                self.assertIn("capability_tiers", str(caught.exception))

    def test_load_routing_policy_rejects_malformed_capability_tiers_file(self):
        broken = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
        broken["capability_tiers"] = {"order": ["only-tier"], "engines": {}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "routing_policy.json"
            path.write_text(json.dumps(broken), encoding="utf-8")
            with self.assertRaises(RoutingPolicyError):
                load_routing_policy(path)


class RoutingDecisionMatrixTest(unittest.TestCase):
    def test_full_matrix_reasons_are_truthful(self):
        # Derived from the live class registry so a class split or
        # addition can never red this gate through a stale literal
        # (the 7 -> 12 split did exactly that, 2026-08-25).
        self.assertEqual(
            len(MATRIX), 2 * 3 * len(MISSION_CLASSES) * 2 * 2)
        for risk_tier, size, mission_class, owner, ledger in MATRIX:
            with self.subTest(risk_tier=risk_tier, size=size,
                              mission_class=mission_class,
                              owner=owner, ledger=ledger):
                record = _decision(
                    risk_tier=risk_tier, size=size,
                    mission_class=mission_class, owner=owner, ledger=ledger)
                self.assertEqual(record["schema_version"],
                                 ROUTING_DECISION_SCHEMA_VERSION)
                self.assertEqual(record["risk_tier"], risk_tier)
                self.assertEqual(record["size"], size)
                self.assertEqual(record["mission_class"], mission_class)
                validate_routing_decision(record)
                for field in ROUTE_FIELDS:
                    reason = record["reasons"][field]
                    self.assertIn(reason, ROUTING_DECISION_REASONS)
                    selected = record["selected"][field]
                    recommended = record["recommended"][field]
                    if selected != recommended:
                        self.assertNotEqual(reason, "unchanged", field)
                        self.assertNotIn(reason, ("not-overridden", "not overridden"))
                if owner:
                    self.assertEqual(record["reasons"]["executor"], "owner-directive")
                    self.assertEqual(record["selected"]["executor"], OWNER_ENGINE)
                    self.assertEqual(record["winning_rule"], "owner-directive")
                else:
                    self.assertEqual(record["winning_rule"],
                                     "proportional-allocation")
                    self.assertIn("allocation", record["evidence"])
                    if record["selected"]["executor"] != record["recommended"]["executor"]:
                        self.assertEqual(record["reasons"]["executor"],
                                         "proportional-allocation")
                    else:
                        self.assertEqual(record["reasons"]["executor"], "unchanged")

    def test_planning_effort_and_reviewer_tier_owner_directive_are_truthful(self):
        matching = _decision(
            risk_tier="low", size="docs-only", mission_class="bounded-fix",
            owner=False, ledger=False, planning_effort="low", reviewer_tier="light")
        self.assertEqual(matching["selected"]["planning_effort"],
                         matching["recommended"]["planning_effort"])
        self.assertEqual(matching["reasons"]["planning_effort"], "owner-directive")
        self.assertEqual(matching["selected"]["reviewer_tier"],
                         matching["recommended"]["reviewer_tier"])
        self.assertEqual(matching["reasons"]["reviewer_tier"], "owner-directive")
        differing = _decision(
            risk_tier="low", size="docs-only", mission_class="bounded-fix",
            owner=False, ledger=False, planning_effort="high", reviewer_tier="strict")
        self.assertNotEqual(differing["selected"]["planning_effort"],
                            differing["recommended"]["planning_effort"])
        self.assertEqual(differing["reasons"]["planning_effort"], "owner-directive")
        self.assertNotEqual(differing["selected"]["reviewer_tier"],
                            differing["recommended"]["reviewer_tier"])
        self.assertEqual(differing["reasons"]["reviewer_tier"], "owner-directive")

    def test_deterministic_fallback_reason_tracks_value_change(self):
        # graph-module wants kimi; fallback is claude. Drop kimi so fallback wins.
        differ = _decision(
            risk_tier="low", size="docs-only", mission_class="graph-module",
            owner=False, ledger=False, eligible_engines=("hermes", "opencode"))
        self.assertEqual(differ["winning_rule"], "deterministic-fallback")
        self.assertNotEqual(differ["selected"]["executor"],
                            differ["recommended"]["executor"])
        self.assertEqual(differ["reasons"]["executor"], "deterministic-fallback")


class RoutingDecisionValidatorTest(unittest.TestCase):
    def test_rejects_untruthful_unchanged_reason(self):
        record = _decision(
            risk_tier="low", size="docs-only", mission_class="graph-module",
            owner=False, ledger=False, selection_key="compat")
        self.assertNotEqual(record["selected"]["executor"],
                            record["recommended"]["executor"])
        record["reasons"]["executor"] = "unchanged"
        with self.assertRaises(RoutingDecisionError) as caught:
            validate_routing_decision(record)
        self.assertIn("untruthful", str(caught.exception))

    def test_rejects_unknown_schema_and_reason(self):
        record = _decision(
            risk_tier="low", size="docs-only", mission_class="bounded-fix",
            owner=False, ledger=False)
        record["schema_version"] = ROUTING_DECISION_SCHEMA_VERSION + 1
        with self.assertRaises(RoutingDecisionError):
            validate_routing_decision(record)
        record["schema_version"] = ROUTING_DECISION_SCHEMA_VERSION
        record["reasons"]["executor"] = "not-overridden"
        with self.assertRaises(RoutingDecisionError):
            validate_routing_decision(record)

    def test_rejects_stale_schema_version(self):
        record = _decision(
            risk_tier="low", size="docs-only", mission_class="bounded-fix",
            owner=False, ledger=False)
        stale = {**record, "schema_version": 1}
        with self.assertRaises(RoutingDecisionError) as caught:
            validate_routing_decision(stale)
        self.assertIn("schema_version", str(caught.exception))

    def test_rejects_bad_risk_tier_size_and_mission_class(self):
        record = _decision(
            risk_tier="low", size="docs-only", mission_class="bounded-fix",
            owner=False, ledger=False)
        for key, bogus in (("risk_tier", "medium"), ("size", "huge"),
                           ("mission_class", "not-a-class")):
            with self.subTest(key=key):
                broken = {**record, key: bogus}
                with self.assertRaises(RoutingDecisionError):
                    validate_routing_decision(broken)


class InheritBehaviorTest(unittest.TestCase):
    def test_inherit_class_still_resolves_through_the_snapshot_and_resolution(self):
        policy = load_routing_policy()
        self.assertEqual(policy["classes"]["bounded-fix"]["engine"], "inherit")
        snapshot = routing_snapshot(
            repository={"slug": "foreign/repo"}, writable_paths=["src/app.py"],
            size="small-code", executor=None, planning_effort=None,
            reviewer_tier=None,
        )
        self.assertEqual(set(snapshot["overrides"]),
                         {"executor", "planning_effort", "reviewer_tier"})
        self.assertFalse(any(snapshot["overrides"].values()))
        self.assertEqual(snapshot["selected"], snapshot["recommended"])
        result = resolve_routing(
            mission_class="bounded-fix", policy=policy,
            eligible_engines=ELIGIBLE,
            planning_engine=snapshot["selected"]["executor"],
            selection_key="inherit-key")
        self.assertIn(result["engine"], ("claude", "codex", "grok", "kimi"))
        self.assertEqual(result["winning_rule"], "proportional-allocation")
        self.assertEqual(set(result),
                         {"engine", "model", "execution_effort",
                          "winning_rule", "evidence"})
        decision = compose_routing_decision(
            snapshot=snapshot, resolution=result, mission_class="bounded-fix",
            policy=policy)
        validate_routing_decision(decision)
        expected_reason = ("unchanged" if decision["selected"]["executor"] ==
                           decision["recommended"]["executor"] else
                           "proportional-allocation")
        self.assertEqual(decision["reasons"]["executor"], expected_reason)


class PlannerSingleDecisionTest(unittest.TestCase):
    def test_canonical_mission_writes_one_authoritative_routing_decision(self):
        conversation = SimpleNamespace(payload={
            "engine": "claude",
            "repository": {"root": "/repo", "base_branch": "main",
                           "base_commit": "abc"},
            "available_execution_engines": list(ELIGIBLE),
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
        mission = Planner._canonical_mission(None, conversation, proposal)
        self.assertEqual(mission["mission_class"], "bounded-fix")
        self.assertEqual(
            load_routing_policy()["classes"]["bounded-fix"]["engine"], "inherit")
        self.assertEqual(validate_mission_payload(mission), [])
        self.assertIn("engine_mix", mission)
        self.assertEqual(mission["routing"]["overrides"]["executor"], False)

        decision = mission["routing_decision"]
        validate_routing_decision(decision)
        self.assertEqual(decision["schema_version"], ROUTING_DECISION_SCHEMA_VERSION)
        # Every compatibility-facing field is a read projection of the one
        # decision — never a second, independently-reasoned rationale.
        self.assertEqual(mission["engine"], decision["selected"]["executor"])
        self.assertEqual(mission["model"], decision["model"])
        self.assertEqual(mission["execution_effort"],
                         decision["selected"]["execution_effort"])
        self.assertEqual(mission["mission_class"], decision["mission_class"])
        self.assertEqual(mission["routing"]["selected"]["executor"],
                         decision["selected"]["executor"])
        self.assertEqual(mission["routing"]["selected"]["reviewer_tier"],
                         decision["selected"]["reviewer_tier"])
        self.assertEqual(mission["routing_rationale"]["winning_rule"],
                         decision["winning_rule"])


class MissionValidationDecisionTest(unittest.TestCase):
    def test_executor_override_resolves_before_replacement_digest(self):
        from agentos.service import MissionService
        from agentos.runner.claude import ClaudeAdapter
        original = MissionService._rerouted_payload(self.canonical(), "codex")
        original["model"] = original["routing_decision"]["model"] = "gpt-6-astra"
        original["routing_decision"]["evidence"]["owner_model"] = "gpt-6-astra"
        saved = copy.deepcopy(original)
        decision = SimpleNamespace(payload={"blocked_engine": "codex"})
        service = SimpleNamespace(_rerouted_payload=MissionService._rerouted_payload)
        successor, approval = MissionService._reroute_artifacts(service, original, decision, "claude", "brian")
        self.assertEqual(original, saved)
        self.assertEqual(successor["model"], "claude-opus-5-5")
        self.assertEqual(successor["routing_decision"]["model"], successor["model"])
        self.assertEqual(successor["routing_rationale"]["model"], successor["model"])
        self.assertNotIn("owner_model", successor["routing_decision"]["evidence"])
        self.assertEqual(approval["mission_digest"], mission_digest(successor))
        self.assertNotEqual(mission_digest(original), approval["mission_digest"])
        with tempfile.TemporaryDirectory() as tmp:
            argv = ClaudeAdapter(executable=Path("/usr/bin/true")).build_argv(
                worktree=Path(tmp), model=successor["model"])
        self.assertEqual(argv[argv.index("--model") + 1], successor["model"])
        historical = {**saved, "engine": "claude", "model": None}
        digest = mission_digest(historical)
        check_approval(historical, approved_digest=digest,
                       approved_base_commit=historical["repository"]["base_commit"])
        self.assertEqual(mission_digest(historical), digest)

    def canonical(self):
        conversation = SimpleNamespace(payload={
            "engine": "claude",
            "repository": {"root": "/repo", "slug": "foreign/repo",
                           "base_branch": "main", "base_commit": "abc"},
            "available_execution_engines": list(ELIGIBLE),
        })
        proposal = {"kind": "proposal", "text": "ready", "mission": {
            "goal": "fix", "outcome": "done", "included_scope": ["code"],
            "excluded_scope": ["other"], "writable_paths": ["agentos/graph.py"],
            "verification_commands": [["python3", "-m", "unittest"]],
            "network": False,
            "limits": {"timeout_seconds": 900, "max_files": 2,
                       "max_diff_lines": 100},
            "delivery": {"title": "fix"}, "success_criteria": ["passes"],
            "size_judgment": "small-code", "executor": None,
            "planning_effort": None, "reviewer_tier": None,
        }}
        return Planner._canonical_mission(None, conversation, proposal)

    def test_tampered_routing_decision_reason_is_rejected(self):
        mission = self.canonical()
        decision = mission["routing_decision"]
        if decision["selected"]["executor"] == decision["recommended"]["executor"]:
            self.skipTest("fixture must diverge to exercise this check")
        tampered = copy.deepcopy(mission)
        tampered["routing_decision"]["reasons"]["executor"] = "unchanged"
        self.assertIn("invalid:routing_decision", validate_mission_payload(tampered))

    def test_tampered_compatibility_field_mismatch_is_rejected(self):
        mission = self.canonical()
        tampered = copy.deepcopy(mission)
        tampered["model"] = "some/other-model"
        self.assertIn("invalid:routing_decision.model_mismatch",
                      validate_mission_payload(tampered))
        tampered = copy.deepcopy(mission)
        tampered["mission_class"] = (
            "adapter" if mission["mission_class"] != "adapter" else "docs-sweep")
        self.assertIn("invalid:routing_decision.mission_class_mismatch",
                      validate_mission_payload(tampered))

    def test_malformed_routing_decision_is_rejected(self):
        mission = self.canonical()
        tampered = copy.deepcopy(mission)
        tampered["routing_decision"]["schema_version"] = 1
        self.assertIn("invalid:routing_decision", validate_mission_payload(tampered))


class ExecutorMismatchExceptionRemovedTest(unittest.TestCase):
    """The old M2 exception let an unoverridden executor diverge from the
    recommendation whenever a hand-typed routing_rationale merely CLAIMED a
    policy winning_rule. WP 5.9 removes that: without a validated, matching
    routing_decision, the same shape is now rejected."""

    def _legacy_shaped_payload(self):
        repository = {"slug": "foreign/repo", "root": "/repo",
                      "base_branch": "main", "base_commit": "abc"}
        writable_paths = ["src/app.py"]
        recommended = {"executor": "claude", "planning_effort": "high",
                       "reviewer_tier": "strict"}
        selected = {"executor": "kimi", "planning_effort": "high",
                    "reviewer_tier": "strict"}
        return {
            "goal": "g", "outcome": "o", "included_scope": ["x"],
            "excluded_scope": ["y"], "writable_paths": writable_paths,
            "repository": repository,
            "verification_commands": [["python3", "-m", "unittest"]],
            "network": False, "engine": "kimi",
            "limits": {"timeout_seconds": 900, "max_files": 2,
                       "max_diff_lines": 100},
            "delivery": {"title": "g"}, "success_criteria": ["z"],
            "routing": {"risk_tier": "high", "size": "small-code",
                       "recommended": recommended, "selected": selected,
                       "overrides": {"executor": False, "planning_effort": False,
                                    "reviewer_tier": False}},
            "engine_mix": {"planning": "claude", "execution": "kimi",
                          "execution_mode": "auto",
                          "execution_fallback_reason": None,
                          "review": None, "review_mode": "auto"},
            "model": None, "execution_effort": "high",
            "mission_class": "bounded-fix", "mission_class_version": CLASSIFIER_VERSION,
            "routing_rationale": {
                "engine": "kimi", "model": None, "execution_effort": "high",
                "winning_rule": "mission-class-policy",
                "evidence": {}, "classifier_version": CLASSIFIER_VERSION,
                "class_evidence": {}, "executor_authority": {},
                "owner_authority": {}, "reviewer_independence": {},
            },
        }

    def test_a_fabricated_policy_claim_without_routing_decision_is_now_rejected(self):
        payload = self._legacy_shaped_payload()
        self.assertNotIn("routing_decision", payload)
        problems = validate_mission_payload(payload)
        self.assertIn("invalid:routing.default", problems)

    def test_the_same_divergence_backed_by_a_real_matching_decision_is_accepted(self):
        payload = self._legacy_shaped_payload()
        policy = load_routing_policy()
        payload["routing_decision"] = compose_routing_decision(
            snapshot={
                "risk_tier": "high", "size": "small-code",
                "recommended": {"executor": "claude", "planning_effort": "high",
                                "reviewer_tier": "strict"},
                "selected": {"executor": "kimi", "planning_effort": "high",
                            "reviewer_tier": "strict"},
                "overrides": {"executor": False, "planning_effort": False,
                             "reviewer_tier": False},
            },
            resolution={"engine": "kimi", "model": None,
                       "execution_effort": "high",
                       "winning_rule": "mission-class-policy", "evidence": {}},
            mission_class="bounded-fix", policy=policy)
        problems = validate_mission_payload(payload)
        self.assertNotIn("invalid:routing.default", problems)
        self.assertNotIn("invalid:routing_decision", problems)

    def test_allocator_divergence_backed_by_matching_decision_is_accepted(self):
        payload = self._legacy_shaped_payload()
        payload["routing_rationale"]["winning_rule"] = "proportional-allocation"
        payload["routing_decision"] = compose_routing_decision(
            snapshot=payload["routing"],
            resolution={"engine": "kimi", "model": None,
                        "execution_effort": "high",
                        "winning_rule": "proportional-allocation", "evidence": {}},
            mission_class="bounded-fix", policy=load_routing_policy())
        self.assertEqual(validate_mission_payload(payload), [])

    def test_unknown_decision_reason_does_not_back_executor_divergence(self):
        payload = self._legacy_shaped_payload()
        payload["routing_decision"] = compose_routing_decision(
            snapshot=payload["routing"],
            resolution={"engine": "kimi", "model": None,
                        "execution_effort": "high",
                        "winning_rule": "proportional-allocation", "evidence": {}},
            mission_class="bounded-fix", policy=load_routing_policy())
        payload["routing_decision"]["reasons"]["executor"] = "unknown-reason"
        problems = validate_mission_payload(payload)
        self.assertIn("invalid:routing_decision", problems)
        self.assertIn("invalid:routing.default", problems)

    def test_allocator_rationale_without_decision_is_rejected(self):
        payload = self._legacy_shaped_payload()
        payload["routing_rationale"]["winning_rule"] = "proportional-allocation"
        problems = validate_mission_payload(payload)
        self.assertNotIn("invalid:routing_rationale", problems)
        self.assertIn("invalid:routing.default", problems)


class HistoricalReadAdapterTest(unittest.TestCase):
    """Historical M1 (bare routing snapshot) and M2 (+ class/rationale)
    Mission payloads predate routing_decision entirely; they still validate
    and mission_routing_view() projects the same interpretation."""

    def _m1_payload(self, engine="claude"):
        return {
            "goal": "g", "outcome": "o", "included_scope": ["x"],
            "excluded_scope": ["y"], "writable_paths": ["src/app.py"],
            "repository": {"slug": "foreign/repo", "root": "/repo",
                           "base_branch": "main", "base_commit": "abc"},
            "verification_commands": [["python3", "-m", "unittest"]],
            "network": False, "engine": engine,
            "limits": {"timeout_seconds": 900, "max_files": 2,
                       "max_diff_lines": 100},
            "delivery": {"title": "g"}, "success_criteria": ["z"],
            "routing": {
                "risk_tier": "high", "size": "small-code",
                "recommended": {"executor": "claude", "planning_effort": "high",
                                "reviewer_tier": "strict"},
                "selected": {"executor": engine, "planning_effort": "high",
                            "reviewer_tier": "strict"},
                "overrides": {"executor": False, "planning_effort": False,
                             "reviewer_tier": False},
            },
            "engine_mix": {"planning": "claude", "execution": engine,
                          "execution_mode": "auto",
                          "execution_fallback_reason": None,
                          "review": None, "review_mode": "auto"},
        }

    def _m2_payload(self, engine="claude"):
        payload = self._m1_payload(engine)
        payload.update({
            "model": None, "execution_effort": "high",
            "mission_class": "bounded-fix", "mission_class_version": CLASSIFIER_VERSION,
            "routing_rationale": {
                "engine": engine, "model": None, "execution_effort": "high",
                "winning_rule": "mission-class-policy",
                "evidence": {}, "classifier_version": CLASSIFIER_VERSION,
                "class_evidence": {}, "executor_authority": {},
                "owner_authority": {}, "reviewer_independence": {},
            },
        })
        return payload

    def test_m1_payload_still_validates_and_projects(self):
        payload = self._m1_payload()
        self.assertEqual(validate_mission_payload(payload), [])
        view = mission_routing_view(payload)
        self.assertEqual(view["source"], "legacy")
        self.assertEqual(view["executor"], "claude")
        self.assertEqual(view["planning_effort"], "high")
        self.assertEqual(view["reviewer_tier"], "strict")
        self.assertIsNone(view["mission_class"])
        self.assertIsNone(view["execution_effort"])

    def test_m2_payload_still_validates_and_projects(self):
        payload = self._m2_payload()
        self.assertEqual(validate_mission_payload(payload), [])
        view = mission_routing_view(payload)
        self.assertEqual(view["source"], "legacy")
        self.assertEqual(view["executor"], "claude")
        self.assertEqual(view["execution_effort"], "high")
        self.assertEqual(view["mission_class"], "bounded-fix")
        self.assertEqual(view["winning_rule"], "mission-class-policy")

    def test_read_adapter_agrees_with_a_fresh_routing_decision_mission(self):
        """The inherit-class interpretation reads the same whether it came
        from a fresh routing_decision or a stripped legacy projection."""
        conversation = SimpleNamespace(payload={
            "engine": "claude",
            "repository": {"root": "/repo", "slug": "foreign/repo",
                           "base_branch": "main", "base_commit": "abc"},
            "available_execution_engines": list(ELIGIBLE),
        })
        proposal = {"kind": "proposal", "text": "ready", "mission": {
            "goal": "fix", "outcome": "done", "included_scope": ["code"],
            "excluded_scope": ["other"], "writable_paths": ["src/app.py"],
            "verification_commands": [["python3", "-m", "unittest"]],
            "network": False,
            "limits": {"timeout_seconds": 900, "max_files": 2,
                       "max_diff_lines": 100},
            "delivery": {"title": "fix"}, "success_criteria": ["passes"],
            "size_judgment": "small-code", "executor": None,
            "planning_effort": None, "reviewer_tier": None,
        }}
        mission = Planner._canonical_mission(None, conversation, proposal)
        fresh_view = mission_routing_view(mission)
        self.assertEqual(fresh_view["source"], "routing_decision")

        legacy_shaped = dict(mission)
        del legacy_shaped["routing_decision"]
        legacy_view = mission_routing_view(legacy_shaped)
        self.assertEqual(legacy_view["source"], "legacy")

        for key in ("executor", "planning_effort", "reviewer_tier",
                    "execution_effort", "mission_class", "winning_rule"):
            self.assertEqual(fresh_view[key], legacy_view[key], key)

    def test_historical_null_codex_approval_is_not_rewritten(self):
        payload = self._m2_payload("codex")
        policy = load_routing_policy()
        payload["routing_decision"] = compose_routing_decision(
            snapshot=payload["routing"],
            resolution={"engine": "codex", "model": None,
                        "execution_effort": "high",
                        "winning_rule": "mission-class-policy", "evidence": {}},
            mission_class="bounded-fix", policy=policy)
        self.assertIsNone(payload["routing_decision"]["model"])
        before_models = (
            payload["model"], payload["routing_decision"]["model"],
            payload["routing_rationale"]["model"], payload["engine"])
        self.assertEqual(validate_mission_payload(payload), [])
        view = mission_routing_view(payload)
        self.assertEqual(view["executor"], "codex")
        digest = mission_digest(payload)
        check_approval(payload, approved_digest=digest,
                       approved_base_commit=payload["repository"]["base_commit"])
        self.assertEqual(mission_digest(payload), digest)
        self.assertEqual((
            payload["model"], payload["routing_decision"]["model"],
            payload["routing_rationale"]["model"], payload["engine"]),
            before_models)
        self.assertIsNone(payload["model"])
        self.assertIsNone(resolve_execution_model(
            "codex", payload["model"], allow_default=False))


class CodexExecutionMissionTests(unittest.TestCase):
    """A new Codex mission records gpt-6.1-sol before approval.

    The adapter is exercised with a synthetic executable and is not launched.
    """

    def proposal(self, **limits):
        return {"kind": "proposal", "text": "ready", "mission": {
            "goal": "fix", "outcome": "done", "included_scope": ["code"],
            "excluded_scope": ["other"], "writable_paths": ["agentos/tiny.py"],
            "verification_commands": [["python3", "-m", "unittest"]],
            "network": False,
            "limits": {"timeout_seconds": 900, "max_files": 10,
                       "max_diff_lines": 1000, **limits},
            "delivery": {"title": "fix"}, "success_criteria": ["passes"],
            "size_judgment": "small-code", "executor": None,
            "planning_effort": None, "reviewer_tier": None,
        }}

    def conversation(self, **payload):
        body = {
            "engine": "claude",
            "repository": {"root": "/repo", "slug": "acme/app",
                           "base_branch": "main", "base_commit": "abc"},
            "engine_mix": {"planning": "claude", "execution": "auto",
                           "review": "auto"},
            "available_execution_engines": ["codex"],
            "execution_role": None,
        }
        body.update(payload)
        return SimpleNamespace(id="codex-mission", payload=body)

    def test_composed_mission_records_sol_and_adapter_receives_it(self):
        mission = Planner._canonical_mission(
            None, self.conversation(), self.proposal())
        self.assertEqual(validate_mission_payload(mission), [])
        self.assertEqual(mission["engine"], "codex")
        self.assertEqual(mission["execution_effort"], "high")
        self.assertEqual(mission["mission_class"], "service-core")
        for record in (mission["model"], mission["routing_decision"]["model"],
                       mission["routing_rationale"]["model"]):
            self.assertEqual(record, "gpt-6.1-sol")
        self.assertEqual(mission["routing_decision"]["winning_rule"],
                         "proportional-allocation")
        self.assertEqual(mission["routing_decision"]["selected"]["execution_effort"],
                         "high")
        for key in ("effective_model", "resolved_model", "provider_model"):
            self.assertNotIn(key, mission["routing_decision"]["evidence"])

        synthetic = Path("/tmp/agentos-synthetic-codex")
        self.assertFalse(synthetic.exists())
        worktree = Path("/tmp/agentos-synthetic-worktree")
        routed = CodexAdapter(executable=synthetic).build_argv(
            worktree=worktree, model=mission["model"],
            effort=mission["execution_effort"])
        self.assertEqual(routed[routed.index("--model") + 1], "gpt-6.1-sol")
        self.assertIn('model_reasoning_effort="high"', routed)
        bare = CodexAdapter(executable=synthetic).build_argv(worktree=worktree)
        self.assertNotIn("--model", bare)

        owner = Planner._canonical_mission(None, self.conversation(
            engine="owner_spec",
            owner_execution_model="gpt-5.6-luna",
            engine_mix={"planning": "owner_spec", "execution": "codex",
                        "review": "auto"},
            available_execution_engines=["codex", "claude"],
        ), self.proposal())
        self.assertEqual(owner["model"], "gpt-5.6-luna")
        self.assertEqual(owner["routing_decision"]["model"], "gpt-5.6-luna")
        self.assertEqual(owner["routing_rationale"]["model"], "gpt-5.6-luna")
        self.assertEqual(owner["routing_decision"]["evidence"]["owner_model"],
                         "gpt-5.6-luna")
        self.assertEqual(validate_mission_payload(owner), [])

    def test_stream_without_model_identity_stays_unreported(self):
        raw = "\n".join([
            json.dumps({"type": "session.created",
                        "msg": {"session_id": "codex-1"}}),
            json.dumps({"type": "turn.completed", "msg": {"info": {
                "total_token_usage": {"input_tokens": 3, "output_tokens": 1}}}}),
        ])
        summary = CodexAdapter(
            executable=Path("/tmp/agentos-synthetic-codex")).parse_stream(raw)
        self.assertEqual(summary.input_tokens, 3)
        self.assertIsNone(getattr(summary, "model", None))
        self.assertIsNone(stream_model("codex", raw))
        self.assertEqual(stream_model("codex", json.dumps(
            {"type": "session.created", "msg": {"model": "gpt-5.6-luna"}})),
            "gpt-5.6-luna")


class ExecutionEffortCapabilityTests(unittest.TestCase):
    proposal = CodexExecutionMissionTests.proposal
    conversation = CodexExecutionMissionTests.conversation

    def canonical(self, engine, supplied=None):
        proposal = self.proposal()
        proposal["mission"].update(supplied or {})
        conversation = self.conversation(
            available_execution_engines=[engine],
            engine_mix={"planning": "claude", "execution": engine, "review": "auto"})
        return Planner._canonical_mission(None, conversation, proposal)

    def test_real_planner_records_valid_capability_default_for_each_known_engine(self):
        for engine in ("kimi", "grok", "muse", "opencode", "hermes"):
            with self.subTest(engine=engine):
                mission = self.canonical(engine)
                self.assertEqual(validate_mission_payload(mission), [])
                self.assertIsNone(mission["execution_effort"])
                decision = mission["routing_decision"]
                self.assertEqual(decision["reasons"]["executor"], "owner-directive")
                self.assertEqual(decision["reasons"]["execution_effort"], "mission-class-policy")
                self.assertEqual(decision["evidence"]["execution_effort_default"], {
                    "engine": engine, "policy_effort": "high", "reason": "adapter_unsupported"})
                self.assertTrue(routing_ledger_module.valid_unsupported_effort_default(mission))
        for engine in ("codex", "claude", "fixture-engine"):
            with self.subTest(engine=engine):
                mission = self.canonical(engine)
                self.assertEqual(mission["execution_effort"], "high")
                self.assertNotIn("execution_effort_default", mission["routing_decision"]["evidence"])

    def test_explicit_effort_is_never_erased_or_promoted_to_owner_authority(self):
        for engine, effort in (("kimi", "high"), ("grok", "low"), ("claude", "low"),
                               ("codex", "max"), ("codex", False)):
            with self.subTest(engine=engine, effort=effort):
                with self.assertRaises(MissionError) as caught:
                    self.canonical(engine, {"execution_effort": effort})
                self.assertEqual(caught.exception.code, "routing.execution_effort_not_honored")
                self.assertEqual(caught.exception.detail["engine"], engine)
        for engine in ("codex", "claude"):
            mission = self.canonical(engine, {"execution_effort": "high"})
            self.assertEqual(mission["execution_effort"], "high")
            self.assertEqual(mission["routing_decision"]["reasons"]["execution_effort"], "unchanged")

    def test_null_requires_matching_new_routing_evidence(self):
        valid = self.canonical("kimi")
        mutations = (
            lambda m: m.pop("routing_decision"),
            lambda m: m["routing_decision"]["evidence"].pop("execution_effort_default"),
            lambda m: m["routing_decision"]["evidence"]["execution_effort_default"].update(engine="grok"),
            lambda m: m["routing_decision"]["evidence"]["execution_effort_default"].update(policy_effort="low"),
            lambda m: m["routing_rationale"].update(evidence={}),
            lambda m: m["routing_decision"]["reasons"].update(execution_effort="owner-directive"),
            lambda m: m["routing_decision"].update(schema_version=1),
            lambda m: m.update(engine="codex"),
        )
        for mutate in mutations:
            tampered = copy.deepcopy(valid)
            mutate(tampered)
            self.assertIn("invalid:execution_effort", validate_mission_payload(tampered))
        for engine in ("codex", "claude", "fixture-engine"):
            malformed = self.canonical(engine)
            malformed["execution_effort"] = None
            self.assertIn("invalid:execution_effort", validate_mission_payload(malformed))

    def test_legacy_nonnull_unsupported_mission_keeps_approval_and_digest(self):
        old = self.canonical("kimi")
        old.pop("routing_decision")
        old["execution_effort"] = old["routing_rationale"]["execution_effort"] = "high"
        old["routing_rationale"]["evidence"].pop("execution_effort_default")
        self.assertEqual(validate_mission_payload(old), [])
        before = copy.deepcopy(old)
        digest = mission_digest(old)
        check_approval(old, approved_digest=digest, approved_base_commit=old["repository"]["base_commit"])
        self.assertEqual(old, before)
        missing = copy.deepcopy(old)
        missing["execution_effort"] = missing["routing_rationale"]["execution_effort"] = None
        self.assertIn("invalid:execution_effort", validate_mission_payload(missing))

    def test_reroute_recomputes_only_a_valid_implicit_default(self):
        from agentos.service import MissionService
        original = self.canonical("kimi")
        saved = copy.deepcopy(original)
        for engine, effort in (("codex", "high"), ("claude", "high"), ("grok", None)):
            successor = MissionService._rerouted_payload(original, engine)
            self.assertEqual(validate_mission_payload(successor), [])
            self.assertEqual(successor["execution_effort"], effort)
            self.assertNotEqual(mission_digest(successor), mission_digest(original))
        self.assertEqual(original, saved)
        explicit = self.canonical("codex", {"execution_effort": "high"})
        successor = MissionService._rerouted_payload(explicit, "kimi")
        before = copy.deepcopy(successor)
        routing_ledger_module.rerouted_execution_effort(explicit, successor)
        self.assertEqual(successor, before)
        self.assertEqual(successor["execution_effort"], "high")

    def test_escalation_recomputes_effort_for_both_capability_directions(self):
        for source, target in (("grok", "codex"), ("claude", "opencode")):
            with self.subTest(source=source, target=target):
                policy = load_routing_policy()
                policy["classes"]["service-core"].update(engine=source, model=None)
                if source == "claude":
                    # The checked-in policy tiers claude-opus-5-5 frontier (no step
                    # above it); this fixture pins it agentic to exercise an upward step.
                    policy["capability_tiers"]["engines"]["claude"]["models"] = {"claude-opus-5-5": "agentic"}
                kwargs = dict(mission_class="service-core", policy=policy,
                              eligible_engines=[source, target], planning_engine=source)
                normal = resolve_routing(**kwargs)
                result = resolve_routing(**kwargs, predecessor_context={
                    "mission_id": "predecessor", "failure": "mission", "escalation_in_chain": False})
                self.assertEqual(result["engine"], target)
                self.assertEqual(result["winning_rule"], "escalation")
                self.assertEqual(normal["execution_effort"], None if source == "grok" else "high")
                self.assertEqual(result["execution_effort"], "high" if target == "codex" else None)
                marker = result["evidence"].get("execution_effort_default")
                self.assertEqual(marker, None if target == "codex" else {
                    "engine": target, "policy_effort": "high", "reason": "adapter_unsupported"})


if __name__ == "__main__":
    unittest.main()
