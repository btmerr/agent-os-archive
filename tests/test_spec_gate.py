"""spec_gate.evaluate() warns, without blocking, when a mission's
success_criteria depends on text only delivery — not the executor — controls:
the delivered/merged commit's message, subject, or text."""
from __future__ import annotations

import ast
import gc
import hashlib
import json
import os
import platform
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from copy import deepcopy
from types import SimpleNamespace

from agentos import spec_gate, static_facts
from agentos.verification_preflight import (
    NESTED_GATE_ATTRS, NESTED_GATE_MARKERS, NON_HERMETIC_MODULES,
    SUPERVISOR_MARKERS, _HAZARD_IMPORTS, _supervisor_spawning_modules,
    _source_is_hazardous, hazard_evaluation_scope, hazard_scan_measurement,
    hazardous_test_modules, preflight_verification,
    reset_hazard_scan_measurement,
)

from tests.factories import NativeGraphCase

try:
    from support import (
        copy_repository_fixture, git, write_gate_registry_fixture,
        write_proof_manifest_fixture, write_slopcheck_baselines_fixture,
    )
except ImportError:
    from tests.support import (
        copy_repository_fixture, git, write_gate_registry_fixture,
        write_proof_manifest_fixture, write_slopcheck_baselines_fixture,
    )


class RepositoryFixtureTestCase(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        copy_repository_fixture(self.repo)
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def payload(self, success_criteria):
        return {
            "goal": "change feature", "included_scope": ["change src/feature.py"],
            "writable_paths": ["src/feature.py"],
            "verification_commands": [
                ["/usr/bin/python3", "-m", "unittest", "tests.test_feature"]],
            "limits": {"max_files": 8, "max_diff_lines": 400},
            "repository": {"root": str(self.repo), "base_commit": self.base},
            "success_criteria": success_criteria,
        }

    def verdict(self, success_criteria):
        return spec_gate.evaluate(
            self.payload(success_criteria), mission_id="current",
            graph=self.graph, preflight_findings=[])


class VacuousNegationReadinessTest(RepositoryFixtureTestCase):
    def canonical_check(self, tool):
        plan = self.payload(["The verification command checks the feature."])
        plan["verification_commands"] = [["sh", "-c", f"! {tool}"]]
        verdict = spec_gate.evaluate(
            plan, mission_id="current", graph=self.graph,
            preflight_findings=spec_gate._canonical_findings(plan))
        return next(check for check in verdict["checks"]
                    if check["id"] == "canonical_preflight")

    def test_negating_an_absent_tool_blocks_readiness(self):
        tool = "agentos_nonexistent_readiness_tool_7f31c9"
        check = self.canonical_check(tool)
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(check["severity"], "blocking")
        self.assertTrue(any(
            finding["code"] == "vacuous_negation"
            and finding.get("binary") == tool
            for finding in check["evidence"]))

    def test_negating_a_present_tool_does_not_block_readiness(self):
        check = self.canonical_check("grep")
        self.assertNotEqual(check["status"], "blocked")
        self.assertNotEqual(check["severity"], "blocking")


class BaseFreshnessIgnoredOverlapTest(unittest.TestCase):
    def freshness(self, changed_paths):
        base, origin = "a" * 40, "b" * 40
        script = [
            (["rev-parse", "--verify", "origin/main^{commit}"], origin + "\n"),
            (["cat-file", "-e", f"{base}^{{commit}}"], ""),
            (["merge-base", "--is-ancestor", base, origin], ""),
            (["diff", "--name-only", "-z", base, origin, "--"],
             "\0".join(changed_paths) + "\0"),
        ]

        def git_runner(repo_root, argv):
            self.assertEqual(repo_root, "/scripted-repo")
            expected, stdout = script.pop(0)
            self.assertEqual(argv, expected)
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

        result = spec_gate._base_freshness({
            "repository": {"base_commit": base},
            "writable_paths": ["tools", "src/feature.py"],
        }, "/scripted-repo", git_runner)
        self.assertEqual(script, [])
        return result

    def test_baseline_overlap_is_a_warning(self):
        result = self.freshness(["tools/slopcheck_baselines.json"])
        self.assertEqual(result["status"], "stale-but-disjoint")
        self.assertEqual(result["severity"], "warning")
        self.assertEqual(result["evidence"]["overlap"], [])
        self.assertEqual(result["evidence"]["ignored_overlap"],
                         ["tools/slopcheck_baselines.json"])

    def test_debt_ledger_overlap_is_a_warning(self):
        result = self.freshness(["tools/slopcheck_debt_ledger.json"])
        self.assertEqual(result["status"], "stale-but-disjoint")
        self.assertEqual(result["severity"], "warning")
        self.assertEqual(result["evidence"]["overlap"], [])
        self.assertEqual(result["evidence"]["ignored_overlap"],
                         ["tools/slopcheck_debt_ledger.json"])

    def test_other_writable_overlap_still_blocks(self):
        result = self.freshness([
            "tools/slopcheck_baselines.json", "src/feature.py"])
        self.assertEqual(result["status"], "stale-with-writable-path-overlap")
        self.assertEqual(result["severity"], "blocking")
        self.assertEqual(result["evidence"]["overlap"], ["src/feature.py"])
        self.assertEqual(result["evidence"]["ignored_overlap"],
                         ["tools/slopcheck_baselines.json"])


class ExplicitExecutionRequestTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        from agentos.oracle.planner import Planner
        from agentos.routing_ledger import load_routing_policy
        self.Planner = Planner
        self.policy = load_routing_policy()
        self.conversation = SimpleNamespace(id="execution-request", payload={
            "engine": "owner_spec", "repository": {"root": "/fixture",
                "base_commit": "a" * 40, "base_branch": "main", "slug": None},
            "engine_mix": {"execution": "codex"}})
        self.proposal = {"kind": "proposal", "text": "", "mission": {
            "goal": "Change widget", "outcome": "Widget works",
            "included_scope": ["src/widget.py"], "excluded_scope": [],
            "writable_paths": ["src/widget.py"],
            "verification_commands": [["python3", "-m", "unittest", "tests.test_widget"]],
            "success_criteria": ["Widget works"],
            "delivery": {"title": "Widget", "endpoint": "pull_request"}}}

    def canonical(self, proposal=None):
        return self.Planner._canonical_mission(None, self.conversation,
                                               deepcopy(proposal or self.proposal))

    def explicit(self):
        model = next(iter(sorted(spec_gate.policy_models(self.policy)["codex"])))
        self.proposal["mission"].update(execution_model=model, execution_effort="high")
        self.proposal["mission"]["delivery"]["integrate_upstream"] = True
        self.conversation.payload["owner_integrate_upstream"] = True
        return model

    def test_supported_requests_round_trip_and_validate(self):
        from agentos.mission import validate_mission_payload
        from agentos.mission_contract import mission_contract
        model = self.explicit()
        payload = self.canonical()
        self.assertEqual(payload["engine_mix"]["requested_model"], model)
        self.assertEqual(payload["model"], model)
        self.assertEqual(payload["execution_effort"], "high")
        self.assertIs(payload["delivery"]["integrate_upstream"], True)
        self.assertEqual(payload["routing_decision"]["reasons"]["execution_effort"], "owner-directive")
        self.assertEqual(validate_mission_payload(payload), [])
        self.assertEqual(mission_contract(payload).to_payload(), payload)
        self.assertEqual(spec_gate._execution_readiness(payload), [])

    def test_null_requests_preserve_the_prechange_digest(self):
        from agentos.mission import mission_digest, validate_mission_payload
        before = self.canonical()
        self.proposal["mission"].update(execution_model=None, execution_effort=None)
        self.proposal["mission"]["delivery"]["integrate_upstream"] = None
        after = self.canonical()
        self.assertEqual(after, before)
        self.assertEqual(mission_digest(after),
            "sha256:1011b6c8f1f79faa53b2595a4d6c4e26c5fa33a9edcf0d521579430a3cba139f")
        self.assertEqual(validate_mission_payload(after), [])

    def test_invalid_requests_block_with_field_value_and_reason(self):
        from agentos.oracle.transport import OracleError
        cases = [
            ("execution_model", "absent-model", "codex", "routing policy"),
            ("execution_model", "claude-opus-5-5", "codex", "selected engine codex"),
            ("execution_effort", "extreme", "codex", "requires one of"),
            ("execution_effort", "high", "grok", "does not support"),
            ("delivery.integrate_upstream", True, "codex", "owner authority"),
            ("delivery.integrate_upstream", "yes", "codex", "boolean"),
        ]
        for field, value, engine, reason in cases:
            with self.subTest(field=field, value=value, engine=engine):
                proposal = deepcopy(self.proposal)
                target = proposal["mission"]["delivery"] if field.startswith("delivery.") else proposal["mission"]
                target[field.split(".")[-1]] = value
                self.conversation.payload["engine_mix"]["execution"] = engine
                if field == "execution_effort":
                    from agentos.mission import MissionError
                    with self.assertRaises(MissionError) as caught:
                        self.canonical(proposal)
                    self.assertEqual(caught.exception.code, "routing.execution_effort_not_honored")
                    detail = caught.exception.detail
                    self.assertEqual((detail["engine"], detail["field"], detail["requested"]),
                                     (engine, field, value))
                    self.assertIn(reason, detail["reason"])
                    self.assertEqual(target[field], value)
                    continue
                with self.assertRaises(OracleError) as caught:
                    self.canonical(proposal)
                self.assertEqual(caught.exception.code, "oracle.spec_readiness_blocked")
                check = caught.exception.detail["checks"][0]
                self.assertEqual(check["severity"], "blocking")
                self.assertEqual(check["evidence"]["field"], field)
                self.assertEqual(check["evidence"]["requested"], value)
                self.assertIn(reason, check["evidence"]["reason"])
                self.assertEqual(target[field.split(".")[-1]], value)

    def test_all_policy_engines_accept_their_models(self):
        self.conversation.payload["available_execution_engines"] = list(
            self.policy["capability_tiers"]["engines"])
        for engine, models in spec_gate.policy_models(self.policy).items():
            for model in models:
                with self.subTest(engine=engine, model=model):
                    self.conversation.payload["engine_mix"]["execution"] = engine
                    self.proposal["mission"]["execution_model"] = model
                    payload = self.canonical()
                    self.assertEqual(payload["model"], model)
                    self.assertEqual(payload["engine_mix"]["requested_model"], model)

    def test_unsupported_delivery_is_a_blocking_finding_and_invalid_payload(self):
        from agentos.mission import validate_mission_payload
        from agentos.oracle.transport import OracleError
        self.explicit()
        self.proposal["mission"]["delivery"]["endpoint"] = "report"
        with self.assertRaises(OracleError) as caught:
            self.canonical()
        check = caught.exception.detail["checks"][0]
        self.assertEqual(check["evidence"]["field"], "delivery.integrate_upstream")
        self.assertIn("does not support", check["evidence"]["reason"])
        self.assertIn("invalid:delivery.integrate_upstream.unsupported",
            validate_mission_payload(self.proposal["mission"]))

    def test_prose_conflicts_in_goal_outcome_and_reply_name_both_values(self):
        from agentos.oracle.transport import OracleError
        payload = self.canonical()
        other = next(model for model in sorted(spec_gate.policy_models(self.policy)["codex"])
                     if model != payload["model"])
        other_effort = "low" if payload["execution_effort"] == "high" else "high"
        for location in ("goal", "outcome", "text"):
            for prose, field, requested in ((f"Use {other}", "execution_model", other),
                                            (f"Use {other_effort} execution effort", "execution_effort", other_effort)):
                with self.subTest(location=location, field=field):
                    proposal = deepcopy(self.proposal)
                    (proposal if location == "text" else proposal["mission"])[location] = prose
                    with self.assertRaises(OracleError) as caught:
                        self.canonical(proposal)
                    check = caught.exception.detail["checks"][0]
                    self.assertEqual(check["evidence"]["requested"], requested)
                    self.assertEqual(check["evidence"]["configured"], payload["model" if field == "execution_model" else field])
                    self.assertIn(repr(requested), check["remedy"])
                    self.assertIn(repr(check["evidence"]["configured"]), check["remedy"])

    def test_bare_effort_keyword_prose_conflicts_name_both_values(self):
        from agentos.routing_ledger import EXECUTION_EFFORTS
        for level in EXECUTION_EFFORTS:
            for keyword in ("effort", "EFFORT", "Effort", "eFfOrT"):
                for separator in (":", " : ", "=", " = "):
                    prose = f"Use {keyword}{separator}{level.upper() if keyword.isupper() else level}"
                    with self.subTest(prose=prose):
                        for configured in EXECUTION_EFFORTS:
                            payload = {"goal": prose, "outcome": "", "execution_effort": configured}
                            findings = spec_gate.execution_prose_findings(payload, policy=self.policy)
                            if configured == level:
                                self.assertEqual(findings, [])
                                continue
                            self.assertEqual(findings, [spec_gate._execution_conflict(
                                "execution_effort", level,
                                "prose names a different execution effort", configured)])
                            self.assertEqual(findings[0]["severity"], "blocking")
                            self.assertIn(repr(level), findings[0]["remedy"])
                            self.assertIn(repr(configured), findings[0]["remedy"])

    def test_reviewed_bare_effort_example_blocks_the_proposal(self):
        from agentos.oracle.transport import OracleError
        self.proposal["mission"].update(goal="Use effort: high", execution_effort="low")
        with self.assertRaises(OracleError) as caught:
            self.canonical()
        check = caught.exception.detail["checks"][0]
        self.assertEqual(check["severity"], "blocking")
        self.assertEqual((check["evidence"]["field"], check["evidence"]["requested"],
                          check["evidence"]["configured"]), ("execution_effort", "high", "low"))
        self.proposal["mission"]["execution_effort"] = "high"
        self.assertEqual(self.canonical()["execution_effort"], "high")

    def test_requested_model_validation_rejects_tampering(self):
        from agentos.mission import validate_mission_payload
        self.explicit()
        payload = self.canonical()
        for value in (None, "", 3, "different-model"):
            with self.subTest(value=value):
                payload["engine_mix"]["requested_model"] = value
                self.assertTrue(any(problem.startswith("invalid:engine_mix.requested_model")
                                    for problem in validate_mission_payload(payload)))

    def test_readiness_correction_restores_dropped_or_changed_explicit_values(self):
        from agentos.mission import validate_mission_payload
        model = self.explicit()
        original = self.canonical()
        self.assertEqual(validate_mission_payload(original), [])
        readiness = {"ready": False, "checks": [], "corrective_reply": "Keep scope unchanged"}
        for changed in (False, True):
            with self.subTest(changed=changed):
                corrected = deepcopy(self.proposal)
                corrected["mission"].update(execution_model="unavailable" if changed else None,
                                             execution_effort="low" if changed else None)
                corrected["mission"]["delivery"]["integrate_upstream"] = False if changed else None
                graph = self.graph
                planner = object.__new__(self.Planner)
                planner.graph = graph
                def validated(conversation, parsed, job):
                    payload = self.canonical(parsed)
                    self.assertEqual(validate_mission_payload(payload), [])
                    return payload
                planner._validated_mission = validated
                planner._readiness_verdict = lambda payload, parsed: {"ready": True}
                _, payload, verdict = planner._correct_readiness(
                    self.conversation, readiness, [], lambda prompt: json.dumps(corrected),
                    None, original, retained_contracts=(original,))
                self.assertTrue(verdict["ready"])
                self.assertEqual(payload["engine_mix"]["requested_model"], model)
                self.assertEqual(payload["execution_effort"], "high")
                self.assertIs(payload["delivery"]["integrate_upstream"], True)
                self.assertEqual(validate_mission_payload(payload), [])
                # Newest first: this subtest's correction event.
                [event] = graph.nodes_of_type("Event", limit=1)
                self.assertEqual({row["field"] for row in event.payload["restored"]},
                    {"execution_model", "execution_effort", "delivery.integrate_upstream"})

    def test_baseline_repair_holds_against_bare_and_prose_exclusions(self):
        """The ratchet's file is added even when the plan's own text excludes it."""
        for exclusion in (spec_gate.SLOPCHECK_BASELINES,
                          "Baseline pin tools/slopcheck_baselines.json", "tools/"):
            with self.subTest(exclusion=exclusion), tempfile.TemporaryDirectory(
                    dir=os.environ.get("AGENTOS_STATE_ROOT")) as tmp:
                repo = Path(tmp) / "repo"
                copy_repository_fixture(repo)
                write_slopcheck_baselines_fixture(repo, "present")
                payload = deepcopy(self.proposal["mission"])
                payload.update(repository={"root": str(repo), "base_commit": ""},
                               writable_paths=["agentos/service.py"], excluded_scope=[exclusion])
                closed, repairs = spec_gate.close_planning_requirements(payload)
                self.assertIn(spec_gate.SLOPCHECK_BASELINES, closed["writable_paths"])
                self.assertEqual(closed["excluded_scope"], [exclusion])
                [repair] = [row for row in repairs if row["check"] == "slopcheck_baseline"]
                self.assertEqual(repair["overrode_exclusions"], [exclusion])
                self.assertFalse(any(row.get("blocked") for row in repairs))
                verdict = spec_gate.evaluate(closed, mission_id="fixture", preflight_findings=[])
                conflict = next(check for check in verdict["checks"] if check["id"] == "planning_consistency")
                self.assertNotIn(spec_gate.SLOPCHECK_BASELINES, str(conflict["evidence"]["findings"]))


class ExcludedBaselineRepairTest(RepositoryFixtureTestCase):
    def test_an_excluded_baseline_is_added_and_the_exclusion_is_reported(self):
        """As a blocking conflict this stopped ten plans in five days (2026-11-06 to 11-11);
        no correction could clear it, because a correction may not change excluded_scope."""
        baseline_path = spec_gate.SLOPCHECK_BASELINES
        write_slopcheck_baselines_fixture(self.repo, "present")
        for clause in (baseline_path, f"Do not edit {baseline_path}", "No baseline edits."):
            with self.subTest(clause=clause):
                payload = self.payload(["The feature works."])
                payload.update(writable_paths=["agentos/service.py"], excluded_scope=[clause])
                baseline = spec_gate._baseline_toll(payload, str(self.repo))
                self.assertEqual(baseline["severity"], "blocking")
                closed, repairs = spec_gate.close_planning_requirements(payload)
                self.assertEqual(closed["writable_paths"], ["agentos/service.py", baseline_path])
                [repair] = [row for row in repairs if row["check"] == "slopcheck_baseline"]
                self.assertEqual(repair["added_writable_path"], baseline_path)
                self.assertEqual(repair["overrode_exclusions"], [clause])
                verdict = spec_gate.evaluate(closed, mission_id="fixture", preflight_findings=[])
                consistency = next(check for check in verdict["checks"]
                                   if check["id"] == "planning_consistency")
                self.assertEqual([row for row in consistency["evidence"]["findings"]
                                  if row["code"] == "planning.scope_exclusion_conflict"], [])

    def test_an_exclusion_of_an_ordinary_writable_file_is_still_a_conflict(self):
        payload = self.payload(["The feature works."])
        payload.update(writable_paths=["agentos/service.py"],
                       excluded_scope=["Do not edit agentos/service.py"])
        verdict = spec_gate.evaluate(payload, mission_id="fixture", preflight_findings=[])
        consistency = next(check for check in verdict["checks"] if check["id"] == "planning_consistency")
        self.assertEqual([(row["code"], row["path"]) for row in consistency["evidence"]["findings"]],
                         [("planning.scope_exclusion_conflict", "agentos/service.py")])


class DeliveredCommitReferenceWarningTest(RepositoryFixtureTestCase):
    def test_stuck_board_rows_keep_planning_target_without_readiness_approval(self):
        for state in ("FAILED", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED"):
            with self.subTest(state=state):
                row = {"mission_id": "retained", "state": state,
                       "conversation_id": "canonical-planning-conversation"}
                view = spec_gate.board_projection({}, row, self.graph)
                self.assertEqual(view["conversation_id"], row["conversation_id"])
                self.assertNotIn("spec_readiness", view)

    def test_explicit_unbounded_size_survives_closure_and_does_not_block(self):
        from agentos.overseer import assess_envelope, check_live
        payload = self.payload(["The feature works."])
        payload["limits"] = {"max_files": 0, "max_diff_lines": 0}
        closed, _ = spec_gate.close_planning_requirements(payload)
        self.assertEqual(closed["limits"], payload["limits"])
        envelope = spec_gate._envelope(closed, None, "current", str(self.repo))
        self.assertNotEqual(envelope["severity"], "blocking")
        stats = {"files": ["src/feature.py"], "lines_added": 100000, "lines_removed": 1}
        self.assertEqual(assess_envelope(mission=closed, stats=stats).band, "normal")
        # Unbounded size does not authorize unrelated paths.
        violation = check_live(mission=closed, stats={**stats, "files": ["outside.py"]})
        self.assertTrue(violation.hard_violation)

    def test_missing_negative_and_finite_file_limits_keep_existing_checks(self):
        for value in (None, -1, 1):
            payload = self.payload(["The feature works."])
            payload["writable_paths"] = ["src/a.py", "src/b.py"]
            payload["limits"]["max_files"] = value
            envelope = spec_gate._envelope(payload, None, "current", str(self.repo))
            self.assertEqual(envelope["severity"], "blocking", value)

    def test_fires_as_a_warning_for_a_criterion_naming_the_delivered_commit_message(self):
        verdict = self.verdict([
            "The delivered commit message states the fix is complete."])
        check = next(check for check in verdict["checks"]
                     if check["id"] == "delivered_commit_reference")
        self.assertEqual(check["severity"], "warning")
        self.assertEqual(check["status"], "warning")
        self.assertIn(
            "The delivered commit message states the fix is complete.",
            check["evidence"])
        self.assertIsNotNone(check["remedy"])

    def test_matches_squash_and_merged_commit_subject_phrasing_too(self):
        for criterion in (
            "The squash commit subject must read 'agentos: fix retries'.",
            "The merged commit's text must not mention internal paths.",
        ):
            with self.subTest(criterion=criterion):
                verdict = self.verdict([criterion])
                ids = {check["id"] for check in verdict["checks"]}
                self.assertIn("delivered_commit_reference", ids)

    def test_does_not_fire_for_unrelated_success_criteria(self):
        verdict = self.verdict([
            "The diff adds a retry with exponential backoff.",
            "tests/test_feature.py passes.",
            "We commit to shipping this by Friday.",
        ])
        ids = {check["id"] for check in verdict["checks"]}
        self.assertNotIn("delivered_commit_reference", ids)

    def test_warning_never_blocks_spec_readiness(self):
        clean = self.verdict([
            "The diff adds a retry with exponential backoff."])
        flagged = self.verdict([
            "The delivered commit message states the fix is complete."])
        self.assertEqual(clean["ready"], flagged["ready"])
        self.assertNotEqual(flagged["selected_correction"],
                            "delivered_commit_reference")


class UnconfirmableCriteriaTest(RepositoryFixtureTestCase):
    """2026-11-03: Build 01M6HQCK4T failed review on two such criteria."""

    def checks(self, verdict):
        return [check for check in verdict["checks"] if check["id"] == "unconfirmable_criteria"]

    def test_a_test_impact_plan_criterion_blocks(self):
        criterion = ("The body of Driver.run is unchanged, and the candidate's test-impact plan "
                     "does not report test_impact.reference_fanout.")
        verdict = self.verdict([criterion])
        [check] = self.checks(verdict)
        self.assertEqual((check["status"], check["severity"]), ("blocked", "blocking"))
        self.assertEqual(check["evidence"][0]["reason"], "test_impact_plan")
        self.assertIn('in the form "tests/test_<name>.py passes and asserts <behavior>"', check["remedy"])
        self.assertFalse(verdict["ready"])

    def test_an_updated_key_the_named_file_lacks_blocks(self):
        (self.repo / "catalog.json").write_text('{"modules": []}\n', encoding="utf-8")
        missing = "The module is declared in catalog.json with module_count updated."
        [check] = self.checks(self.verdict([missing]))
        self.assertEqual(check["evidence"][0], {"criterion": missing, "reason": "missing_key",
                                                "file": "catalog.json", "key": "module_count"})
        self.assertIn("mission.success_criteria", self.verdict([missing])["corrective_reply"])
        self.assertIn(f'criterion {json.dumps(missing)} passes as "catalog.json gains the key '
                      'module_count" (added, not updated)', check["remedy"])
        present = "The module is declared in catalog.json with schema_version updated."
        (self.repo / "catalog.json").write_text('{"schema_version": 1}\n', encoding="utf-8")
        self.assertEqual(self.checks(self.verdict([present])), [])

    def test_ordinary_criteria_pass(self):
        verdict = self.verdict([
            "agentos/test_impact.py selects the module's own tests.",
            "The diff adds a retry with exponential backoff.",
            "tests/test_feature.py passes.",
            "The module is declared in missing.json with module_count updated.",
        ])
        self.assertEqual(self.checks(verdict), [])

    def host_verdict(self, criteria, obligations):
        plan = self.payload(criteria)
        plan["criterion_obligations"] = obligations
        return spec_gate.evaluate(plan, mission_id="current", graph=self.graph,
                                  preflight_findings=[])

    HOST_ROW = {"criterion": "tests.test_verification_preflight passes on the host.",
                "stage": "pre_landing", "environment": "host",
                "command": ["python3", "-m", "unittest", "tests.test_verification_preflight"]}

    def test_a_generic_pass_claim_with_only_a_host_proof_blocks(self):
        criterion = "the existing preflight tests still pass"
        verdict = self.host_verdict([criterion, self.HOST_ROW["criterion"]], [
            {"criterion": criterion, "stage": "candidate"}, self.HOST_ROW])
        [check] = self.checks(verdict)
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(check["evidence"], [{
            "criterion": criterion, "reason": "host_only_test_claim",
            "modules": ["tests.test_verification_preflight"]}])
        self.assertIn("stage pre_landing, environment host", check["remedy"])
        self.assertIn("contained verification_commands", check["remedy"])
        command = '["python3", "-m", "unittest", "tests.test_verification_preflight"]'
        self.assertIn(f'the row {{"criterion": {json.dumps(criterion)}, "required": true, '
                      '"required_proof_type": "command", "stage": "pre_landing", "environment": "host", '
                      f'"command": {command}}}', check["remedy"])
        self.assertFalse(verdict["ready"])
        bound = {**self.HOST_ROW, "criterion": criterion, "required": True, "required_proof_type": "command"}
        self.assertEqual(self.checks(self.host_verdict([criterion, self.HOST_ROW["criterion"]],
                                                       [bound, self.HOST_ROW])), [], "the named form passes")

    POLICY_HOST = ["python3", "-m", "unittest", "tests.test_policy"]

    def test_a_generic_policy_claim_beside_a_policy_host_proof_names_that_one_module(self):
        criterion = "the existing policy tests still pass"
        proof = {"criterion": "tests.test_policy passes on the host.", "required": True,
                 "required_proof_type": "command", "stage": "pre_landing", "environment": "host",
                 "command": self.POLICY_HOST}
        criteria = [criterion, proof["criterion"]]
        verdict = self.host_verdict(criteria, [proof])
        [check] = self.checks(verdict)
        self.assertEqual(check["evidence"], [{
            "criterion": criterion, "reason": "host_only_test_claim", "modules": ["tests.test_policy"]}])
        bound = {**proof, "criterion": criterion}
        self.assertIn(f"the row {json.dumps(bound)}", check["remedy"])
        self.assertFalse(verdict["ready"])
        ready = self.host_verdict(criteria, [proof, bound])
        self.assertEqual(self.checks(ready), [])
        self.assertTrue(ready["ready"], [c["id"] for c in ready["checks"] if c["severity"] == "blocking"])

    def test_a_named_module_no_command_runs_blocks(self):
        criterion = "tests/test_other.py passes."
        verdict = self.host_verdict([criterion], {
            criterion: {"stage": "candidate"}})
        [check] = self.checks(verdict)
        self.assertEqual(check["evidence"], [{
            "criterion": criterion, "reason": "host_only_test_claim",
            "module": "tests.test_other"}])

    def test_a_bound_or_contained_module_passes(self):
        own = {**self.HOST_ROW, "command": ["python3", "-m", "unittest", "tests.test_other"],
               "criterion": "tests/test_other.py passes."}
        self.assertEqual(self.checks(self.host_verdict([own["criterion"]], [own])), [])
        generic = {**self.HOST_ROW, "criterion": "the existing preflight tests still pass"}
        self.assertEqual(self.checks(self.host_verdict([generic["criterion"]], [generic])), [])
        contained = "tests/test_feature.py still passes."
        self.assertEqual(self.checks(self.host_verdict(
            [contained, "the feature tests still pass"], [])), [])


class GitHistoryReferenceTest(RepositoryFixtureTestCase):
    CRITERION = "Every repository path named in the document exists at the base commit"

    def git_history_checks(self, verdict):
        return [check for check in verdict["checks"]
                if check["id"] == "git_history_reference"]

    def test_blocks_a_history_criterion_without_a_git_command(self):
        verdict = self.verdict([self.CRITERION])
        [check] = self.git_history_checks(verdict)
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(check["severity"], "blocking")
        self.assertEqual(check["priority"], 60)
        self.assertEqual(check["evidence"], [self.CRITERION])
        self.assertIn('["git", "ls-tree", "-r", "--name-only", "<base_commit>", '
                      '"--", "<path>"]', check["remedy"])
        self.assertIn("candidate-stage command proof", check["remedy"])
        self.assertIn("file snapshot with no git", check["remedy"])
        self.assertFalse(verdict["ready"])

    def test_corrective_reply_names_verification_commands_when_it_alone_blocks(self):
        verdict = self.verdict([self.CRITERION])
        self.assertEqual(verdict["blocking_count"], 1)
        self.assertEqual(verdict["selected_correction"], "git_history_reference")
        self.assertTrue(verdict["corrective_reply"].startswith(
            "Fix mission.verification_commands:"))
        self.assertTrue(verdict["corrective_reply"].endswith(
            ". Keep everything else unchanged."))

    def test_passes_with_a_read_only_git_ls_tree_command(self):
        payload = self.payload([self.CRITERION])
        payload["verification_commands"].append(
            ["git", "ls-tree", "-r", "--name-only", self.base, "--",
             "src/feature.py"])
        verdict = spec_gate.evaluate(
            payload, mission_id="current", graph=self.graph,
            preflight_findings=[])
        self.assertEqual(self.git_history_checks(verdict), [])

    def test_names_the_exact_listing_when_each_criterion_names_a_path(self):
        criteria = ["src/feature.py exists at the base commit.",
                    "docs/a.md and src/feature.py are unchanged from the base."]
        [check] = self.git_history_checks(self.verdict(criteria))
        command = ["git", "ls-tree", "-r", "--name-only", self.base, "--",
                   "src/feature.py", "docs/a.md"]
        self.assertEqual(check["command"], command)
        self.assertIn(json.dumps(command), check["remedy"])
        self.assertEqual(check["severity"], "blocking")
        [check] = self.git_history_checks(self.verdict([*criteria, self.CRITERION]))
        self.assertNotIn("command", check, "a criterion naming no path has no listing")
        self.assertIn('"<base_commit>"', check["remedy"])

    def test_a_criterion_that_names_a_commit_needs_a_command_that_reads_it(self):
        # jq trial change 05 (2026-11-29): a listing of two files at the base
        # passed this criterion. The review has no git, could not confirm it,
        # and blocked a correct Build.
        retained = "085e44bf845bfdee39aa12d4ee8e3b48004c2264"
        criterion = (f"Independent review confirms that the delta from retained candidate {retained} "
                     "changes only repeated-name binding behavior in src/feature.py.")
        listing = ["git", "ls-tree", "-r", "--name-only", self.base, "--", "src/feature.py"]
        payload = self.payload([criterion])
        payload["verification_commands"].append(listing)
        check = spec_gate._git_history_reference(payload)
        self.assertEqual((check["status"], check["evidence"]), ("blocked", [criterion]))
        self.assertNotIn("command", check, "a listing at the base proves nothing about another commit")
        self.assertIn("best removed: the review receives the base-to-head diff only", check["remedy"])
        payload["verification_commands"].append(["git", "diff", "--stat", retained[:12], "HEAD"])
        self.assertEqual(spec_gate._git_history_reference(payload)["status"], "passed")
        # A criterion that names the base is recorded by a read of the base.
        at_base = f"src/feature.py is unchanged from commit {self.base}."
        payload = self.payload([at_base])
        self.assertEqual(spec_gate._git_history_reference(payload)["command"], listing)
        payload["verification_commands"].append(listing)
        self.assertEqual(spec_gate._git_history_reference(payload)["status"], "passed")
        # A recorded criterion does not hide an unrecorded one.
        payload = self.payload([at_base, criterion])
        payload["verification_commands"].append(listing)
        self.assertEqual(spec_gate._git_history_reference(payload)["evidence"], [criterion])

    def test_does_not_fire_for_criteria_about_the_diff_or_tests(self):
        verdict = self.verdict([
            "The diff adds a retry with exponential backoff.",
            "tests/test_feature.py passes.",
        ])
        self.assertEqual(self.git_history_checks(verdict), [])

    def test_naming_the_base_commit_without_history_does_not_fire(self):
        verdict = self.verdict(["The Mission names the current base commit"])
        self.assertEqual(self.git_history_checks(verdict), [])

    def test_every_phrase_fires_after_case_and_whitespace_normalisation(self):
        self.assertEqual(spec_gate._GIT_HISTORY_TEXT_PHRASES, (
            "at the base commit", "exists at the base commit", "at commit ",
            "retained candidate", "earlier candidate", "previous candidate",
            "unchanged from", "git history", "git log", "ls-tree",
            "since commit"))
        for phrase in spec_gate._GIT_HISTORY_TEXT_PHRASES:
            criterion = "The  " + "\n".join(phrase.upper().split(" ")) + " holds."
            with self.subTest(phrase=phrase):
                self.assertTrue(spec_gate._references_git_history_text(criterion))
                check = spec_gate._git_history_reference(self.payload([criterion]))
                self.assertEqual(check["status"], "blocked")

    def test_read_only_git_subcommands_satisfy_the_check(self):
        self.assertEqual(spec_gate._GIT_READ_SUBCOMMANDS, frozenset({
            "ls-tree", "ls-files", "show", "cat-file", "log", "diff",
            "rev-parse", "rev-list", "merge-base"}))
        for subcommand in sorted(spec_gate._GIT_READ_SUBCOMMANDS):
            with self.subTest(subcommand=subcommand):
                self.assertTrue(spec_gate._records_git_history(
                    [["python3", "-m", "unittest"], ["git", subcommand]]))
        self.assertFalse(spec_gate._records_git_history([["git", "commit"]]))
        self.assertFalse(spec_gate._records_git_history([["git"]]))


class SpecLintTest(RepositoryFixtureTestCase):
    """Scope and criteria the executor cannot satisfy block at planning time
    (idea 01M4ADFFVD), instead of failing after a full run and review."""

    def lint(self, criteria, scope=("change src/feature.py",)):
        payload = self.payload(list(criteria))
        payload["included_scope"] = list(scope)
        verdict = spec_gate.evaluate(payload, mission_id="current", graph=self.graph,
                                     preflight_findings=[])
        return verdict, [check for check in verdict["checks"] if check["id"] == "spec_lint"]

    def rules(self, criteria, scope=("change src/feature.py",)):
        _, checks = self.lint(criteria, scope)
        return [finding["rule"] for check in checks for finding in check["evidence"]]

    def test_a_clean_spec_passes_and_keeps_its_check_list(self):
        verdict, checks = self.lint(["src/feature.py returns the greeting",
                                     "tests/test_feature.py passes"])
        self.assertEqual(checks, [])

    def test_a_non_file_target_blocks(self):
        # 01M4AC12NH ended executor_incomplete on this included scope.
        verdict, [check] = self.lint(
            ["src/feature.py returns the greeting"],
            scope=["Record one planning owner touch in existing mission metadata"])
        self.assertEqual((check["severity"], check["evidence"][0]["rule"]), ("blocking", "non_file_target"))
        self.assertEqual(check["evidence"][0]["severity"], "blocking")
        self.assertIn("owner touch", check["evidence"][0]["fix"])
        self.assertFalse(verdict["ready"])
        self.assertEqual(verdict["selected_correction"], "spec_lint")
        self.assertTrue(verdict["corrective_reply"].startswith("Fix mission.success_criteria:"))
        self.assertEqual(self.rules(["The worker records the outcome in the graph"]), ["non_file_target"])
        self.assertEqual(self.rules(["src/feature.py: the graph module's helper is unchanged"]), [])

    def test_a_live_or_outside_gate_criterion_blocks(self):
        # 01M3Y6SEAT asked for deployed-build readiness proof.
        for criterion in ("The deployed build reports ready", "The deploy gate passes",
                          "The live core serves the new page", "Works in production"):
            with self.subTest(criterion=criterion):
                self.assertIn("live_behavior_criterion", self.rules([criterion]))
        verdict, [check] = self.lint(["The deployed build reports ready"])
        self.assertEqual((check["status"], check["severity"]), ("blocked", "blocking"))
        self.assertEqual([(f["rule"], f["severity"]) for f in check["evidence"]],
                         [("live_behavior_criterion", "blocking")])
        self.assertFalse(verdict["ready"])
        self.assertEqual(verdict["selected_correction"], "spec_lint")
        self.assertEqual(self.rules(["src/feature.py: the deploy driver reports skipped"]), [])

    def test_a_named_test_assertion_is_not_a_live_criterion(self):
        # The accepted lock-wait criterion of idea 01M6CNGXK3VWMM9AQNVK2JXBQH.
        criterion = ("tests/test_continuous_deploy.py asserts MERGE_GATE_LOCK_WAIT_SECONDS is at least 2700 "
                     "and that a merge gate passes wait_seconds 2700.0 to deployment_transaction.")
        self.assertNotIn("live_behavior_criterion", self.rules([criterion]))
        for subject in ("tests/test_continuous_deploy.py", "tests.test_continuous_deploy"):
            for verb in ("asserts", "assert", "proves", "shows"):
                with self.subTest(subject=subject, verb=verb):
                    self.assertNotIn("live_behavior_criterion",
                                     self.rules([f"{subject} {verb} the merge gate passes on the candidate"]))
            with self.subTest(subject=subject, verb=None):
                self.assertIn("live_behavior_criterion",
                              self.rules([f"{subject} runs and the merge gate passes on the candidate"]))
        for criterion in ("The merge gate passes on the candidate.", "After the deploy, the cockpit shows X.",
                          "The live core reports Y."):
            with self.subTest(criterion=criterion):
                self.assertIn("live_behavior_criterion", self.rules([criterion]))

    def test_a_criterion_naming_a_file_outside_writable_paths_is_advisory(self):
        verdict, [check] = self.lint(["agentos/release_checks.py maps src/feature.py to its test"])
        self.assertEqual([(f["rule"], f["path"], f["severity"]) for f in check["evidence"]],
                         [("file_outside_writable_paths", "agentos/release_checks.py", "advisory")])
        self.assertIn("add agentos/release_checks.py to writable_paths", check["evidence"][0]["fix"])
        self.assertEqual((check["status"], check["severity"], check["remedy"]),
                         ("advisory", "warning", None))
        self.assertTrue(verdict["ready"], verdict)
        self.assertIsNone(verdict["selected_correction"])
        self.assertIsNone(verdict["corrective_reply"])
        for criterion in ("docs/guide.md is unchanged", "src/feature.py matches docs/guide.md",
                          "tests/test_other.py passes"):
            with self.subTest(criterion=criterion):
                self.assertEqual(self.rules([criterion]), [])
        # Citing a file in a document is a reference, not an edit (PX04 plan, 2026-10-30).
        self.assertEqual(self.rules(["The Existing basis table in docs/guide.md cites agentos/governance_invitations.py"]), [])
        # A runtime file under the state root is not a repository path (2026-10-30).
        self.assertEqual(self.rules(["Each package appends one line to audit/ledger.jsonl under the state root"]), [])
        self.assertEqual(self.rules(["src/feature.py writes audit/ledger.jsonl"]), ["file_outside_writable_paths"])
        # An example input or a writable_paths value is data, not an edit (2026-10-30/31 plans).
        self.assertEqual(self.rules(["src/feature.py skips a docs-only change such as docs/OPERATIONS.md"]), [])
        self.assertEqual(self.rules(["src/feature.py flags a spec whose writable_paths omit "
                                     "tools/slopcheck_baselines.json"]), [])
        self.assertEqual(self.rules(["src/feature.py adds a line to docs/OPERATIONS.md"]),
                         ["file_outside_writable_paths"])
        # Every item of a list that follows the data reference is data too (2026-11-01).
        self.assertEqual(self.rules(["src/feature.py warns for a spec whose writable_paths include "
                                     "tools/infra_watchdog.py or agentos/monitor_registry.py, "
                                     "but not tests/test_monitor_registry.py"]), [])
        self.assertEqual(self.rules(["src/feature.py skips a change such as docs/A.md, "
                                     "then edits docs/B.md"]), ["file_outside_writable_paths"])

    def test_a_proof_script_outside_writable_paths_leaves_the_plan_ready(self):
        # A test that feeds a proof script's check result only runs that script.
        verdict, [check] = self.lint([
            "tests.test_feature feeds the check result of tools/postgres_load_proof.py "
            "to src/feature.py"])
        self.assertTrue(verdict["ready"], verdict)
        self.assertEqual(verdict["status"], "ready")
        self.assertEqual(verdict["blocking_count"], 0)
        self.assertEqual((check["status"], check["severity"]), ("advisory", "warning"))
        self.assertEqual([(f["rule"], f["path"], f["severity"]) for f in check["evidence"]],
                         [("file_outside_writable_paths", "tools/postgres_load_proof.py", "advisory")])

    def test_mixed_advisory_and_blocking_findings_block_on_the_blocking_one(self):
        criteria = ["src/feature.py adds a line to docs/OPERATIONS.md",
                    "The deployed build reports ready"]
        verdict, [check] = self.lint(criteria)
        self.assertEqual([(f["rule"], f["severity"]) for f in check["evidence"]],
                         [("file_outside_writable_paths", "advisory"),
                          ("live_behavior_criterion", "blocking")])
        self.assertEqual((check["status"], check["severity"]), ("blocked", "blocking"))
        self.assertFalse(verdict["ready"])
        self.assertEqual(verdict["selected_correction"], "spec_lint")
        self.assertIn('live_behavior_criterion: "The deployed build reports ready"',
                      verdict["corrective_reply"])
        self.assertNotIn("docs/OPERATIONS.md", verdict["corrective_reply"])

    def test_writable_structure_baselines_without_ratchet_lane_blocks(self):
        fix = 'add ["python3", "-m", "unittest", "tests.test_structure_ratchet_lane"] to verification_commands'
        for writable in (spec_gate.SLOPCHECK_BASELINES, "tools", "tools/"):
            with self.subTest(writable=writable):
                payload = self.payload(["src/feature.py returns the greeting"])
                payload["writable_paths"].append(writable)
                # Merely naming the lane in a command does not execute it.
                payload["verification_commands"].append(["echo", spec_gate.RATCHET_LANE])
                verdict = spec_gate.evaluate(payload, mission_id="current", graph=self.graph,
                                             preflight_findings=[])
                check = next(check for check in verdict["checks"] if check["id"] == "spec_lint")
                self.assertEqual((check["status"], check["severity"]), ("blocked", "blocking"))
                self.assertEqual(len(check["evidence"]), 1)
                finding = check["evidence"][0]
                self.assertEqual(finding["rule"], "structure_baselines_without_ratchet_lane")
                self.assertEqual(finding["severity"], "blocking")
                self.assertEqual(finding["field"], "verification_commands")
                self.assertEqual(finding["fix"], fix)
                self.assertFalse(verdict["ready"])
                self.assertEqual(verdict["selected_correction"], "spec_lint")
                self.assertIn(fix, verdict["corrective_reply"])

    def test_writable_structure_baselines_with_ratchet_lane_passes(self):
        payload = self.payload(["src/feature.py returns the greeting"])
        payload["writable_paths"].append(spec_gate.SLOPCHECK_BASELINES)
        payload["verification_commands"].append(
            ["python3", "-m", "unittest", spec_gate.RATCHET_LANE])
        verdict = spec_gate.evaluate(payload, mission_id="current", graph=self.graph,
                                     preflight_findings=[])
        self.assertTrue(verdict["ready"], verdict)
        self.assertNotIn("spec_lint", [check["id"] for check in verdict["checks"]])

    def test_structure_baselines_not_writable_needs_no_ratchet_lane(self):
        for writable in ("src/feature.py", "tools/slopcheck.py", "tools/slopcheck_baselines.json.bak"):
            with self.subTest(writable=writable):
                payload = self.payload(["src/feature.py returns the greeting"])
                payload["writable_paths"].append(writable)
                check = spec_gate._spec_lint(payload)
                self.assertEqual((check["status"], check["evidence"]), ("passed", []))

    def test_appending_structure_baselines_fix_command_clears_finding(self):
        payload = self.payload(["src/feature.py returns the greeting"])
        payload["writable_paths"].append(spec_gate.SLOPCHECK_BASELINES)
        blocked = spec_gate.evaluate(payload, mission_id="current", graph=self.graph,
                                     preflight_findings=[])
        self.assertFalse(blocked["ready"])
        check = next(check for check in blocked["checks"] if check["id"] == "spec_lint")
        finding, = check["evidence"]
        command = json.loads(finding["fix"].removeprefix("add ").removesuffix(" to verification_commands"))
        payload["verification_commands"].append(command)
        corrected = spec_gate.evaluate(payload, mission_id="current", graph=self.graph,
                                       preflight_findings=[])
        self.assertTrue(corrected["ready"], corrected)
        self.assertNotIn("spec_lint", [check["id"] for check in corrected["checks"]])


class ConvergenceSampleCacheTest(RepositoryFixtureTestCase):
    """Board and mission-detail reads re-evaluate one mission every tick;
    one graph walk answers them for 30 s per mission and base commit."""

    def setUp(self):
        super().setUp()
        spec_gate._convergence_cache.clear()
        self.addCleanup(spec_gate._convergence_cache.clear)
        self.clock = [1000.0]
        clock = mock.patch.object(spec_gate, "monotonic",
                                  side_effect=lambda: self.clock[0])
        clock.start()
        self.addCleanup(clock.stop)

    def evaluate(self, base_commit):
        payload = self.payload(["The feature returns the new value"])
        payload["repository"]["base_commit"] = base_commit
        return spec_gate.evaluate(payload, mission_id="current",
                                  graph=self.graph, preflight_findings=[])

    def test_repeated_reads_walk_once_per_base_commit_and_window(self):
        with mock.patch.object(spec_gate, "_convergence_samples",
                               wraps=spec_gate._convergence_samples) as walk:
            first = self.evaluate(self.base)
            self.clock[0] += 29.0
            second = self.evaluate(self.base)
            self.assertEqual(walk.call_count, 1)
            envelope = [[check for check in verdict["checks"]
                         if check["id"] == "empirical_envelope"]
                        for verdict in (first, second)]
            self.assertEqual(envelope[0], envelope[1])

            self.evaluate("0" * 40)
            self.assertEqual(walk.call_count, 2)

            self.clock[0] += 1.0
            self.evaluate(self.base)
            self.assertEqual(walk.call_count, 3)

    def test_cached_samples_are_copies_keyed_by_graph(self):
        sample = {"mission_id": "prior", "artifact_id": "artifact",
                  "observed_max_files": 2, "observed_max_diff_lines": 40}
        read = lambda graph: spec_gate._cached_convergence_samples(
            graph, "current", str(self.repo), self.base, ["src/feature.py"])
        with mock.patch.object(spec_gate, "_convergence_samples",
                               side_effect=lambda *_: [dict(sample)]) as walk:
            read(self.graph)[0]["observed_max_files"] = 99
            self.assertEqual(read(self.graph), [sample])
            self.assertEqual(walk.call_count, 1)
            other = self.reader_graph()
            read(other)
            self.assertEqual(walk.call_count, 2)

    def test_cache_is_bounded(self):
        with mock.patch.object(spec_gate, "_CONVERGENCE_CACHE_ENTRIES", 2), \
                mock.patch.object(spec_gate, "_convergence_samples",
                                  return_value=[]):
            for mission_id in ("one", "two", "three"):
                spec_gate._cached_convergence_samples(
                    self.graph, mission_id, str(self.repo), self.base,
                    ["src/feature.py"])
            self.assertEqual(
                [key[1] for key in spec_gate._convergence_cache],
                ["two", "three"])


class SharedStaticFactsParityTest(unittest.TestCase):
    """spec_gate and verification_preflight both read agentos.static_facts;
    for the same fixture state they must agree on the underlying raw fact
    (which path is a pinned source / an exposed hotspot / an unregistered
    module) even though each emits its own check id or code, status or
    severity, and remedy for it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ios_pins_agree_with_preflight(self):
        write_proof_manifest_fixture(self.repo, "present")
        root = self.repo.as_posix()
        path = "agentos/server.py"

        check = spec_gate._ios_pins({"writable_paths": [path]}, root)
        findings = preflight_verification(
            [], writable_paths=[path], repo_root=root)

        self.assertIn(path, check["evidence"]["pinned_sources"])
        self.assertIn(path, findings[0]["message"])
        self.assertEqual(check["id"], "ios_proof_pins")
        self.assertEqual(findings[0]["code"], "proof_digest_invalidation")
        self.assertEqual(check["status"], "manifest_missing")
        self.assertEqual(findings[0]["severity"], "blocking")

    def test_baseline_toll_agrees_with_preflight(self):
        write_slopcheck_baselines_fixture(self.repo, "present")
        root = self.repo.as_posix()
        path = "agentos/service.py"

        check = spec_gate._baseline_toll({"writable_paths": [path]}, root)
        findings = preflight_verification(
            [], writable_paths=[path], repo_root=root)

        self.assertEqual(check["evidence"]["surfaces"], [path])
        self.assertEqual([f["code"] for f in findings], ["unpaid_slopcheck_toll"])
        self.assertEqual(check["id"], "slopcheck_baseline")
        self.assertEqual(check["status"], "blocked")
        # Same exposed surface, opposite severity: spec_gate blocks planning
        # on it, preflight only warns at approval.
        self.assertEqual(check["severity"], "blocking")
        self.assertEqual(findings[0]["severity"], "warning")

        check = spec_gate._baseline_toll(
            {"writable_paths": ["tests/test_feature.py"]}, root)
        self.assertEqual(check["status"], "passed")
        self.assertEqual(check["evidence"]["surfaces"], [])

    def test_test_lanes_agree_with_preflight_and_static_facts(self):
        write_gate_registry_fixture(self.repo, "present", via="both")
        root = self.repo.as_posix()
        path = "tests/test_newlane.py"

        check = spec_gate._test_lanes({"writable_paths": [path]}, root)
        findings = preflight_verification(
            [], writable_paths=[path], repo_root=root)
        registered = static_facts.gate_registered_modules(root)

        self.assertNotIn("test_newlane", registered)
        self.assertEqual(check["evidence"]["unregistered"], ["test_newlane"])
        self.assertEqual([f["code"] for f in findings], ["unregistered_test_lane"])
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(findings[0]["severity"], "blocking")

    def test_test_lanes_remedy_directs_to_an_existing_lane(self):
        write_gate_registry_fixture(self.repo, "present", via="both")
        root = self.repo.as_posix()

        check = spec_gate._test_lanes(
            {"writable_paths": ["tests/test_newlane.py"]}, root)

        self.assertIn("append", check["remedy"])
        self.assertIn("existing canonical_lanes lane", check["remedy"])


class DeferredCriterionStageTest(unittest.TestCase):
    """A criterion that a host-only module must pass is proven before landing,
    not left for candidate review, which never observes that module."""

    def _close(self, criteria, obligations=None):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            copy_repository_fixture(repo)
            write_slopcheck_baselines_fixture(repo, "present")
            (repo / "tests").mkdir(exist_ok=True)
            for name in ("test_remote_canary", "test_fly_exec"):
                (repo / "tests" / f"{name}.py").write_text("")
            payload = {
                "goal": "report engine readiness",
                "writable_paths": ["agentos/runner/remote.py", "tests/test_fly_exec.py",
                                   "tests/test_remote_canary.py"],
                "verification_commands": [["python3", "-m", "unittest", "tests.test_fly_exec"]],
                "limits": {"max_files": 2, "max_diff_lines": 400},
                "repository": {"root": str(repo), "base_commit": ""},
                "success_criteria": criteria,
                **({"criterion_obligations": obligations} if obligations else {}),
            }
            closed, _ = spec_gate.close_planning_requirements(payload)
            again, _ = spec_gate.close_planning_requirements(closed)
        self.assertEqual(again.get("criterion_obligations"), closed.get("criterion_obligations"))
        return {row["criterion"]: row for row in closed.get("criterion_obligations") or []}

    def test_criterion_naming_a_deferred_module_moves_to_host_proof(self):
        criterion = ("Fly diagnosis is unchanged: tests.test_fly_exec and "
                     "tests.test_remote_canary pass.")
        rows = self._close([criterion], [{
            "criterion": criterion, "required_proof_type": "command",
            "stage": "candidate", "environment": "contained"}])
        self.assertEqual(rows[criterion]["stage"], "pre_landing")
        self.assertEqual(rows[criterion]["environment"], "host")
        self.assertIs(rows[criterion]["required"], True)
        self.assertEqual(rows[criterion]["command"], [
            "python3", "-m", "unittest", "tests.test_fly_exec", "tests.test_remote_canary"])
        # The staged criterion already runs the module, so no second host proof.
        self.assertEqual(len(rows), 1, rows)

    def test_criterion_without_a_pass_claim_stays_with_review(self):
        criterion = "tests/test_remote_canary.py gains a case for a stale clone."
        rows = self._close([criterion])
        self.assertNotIn(criterion, rows)
        self.assertTrue(any(row["stage"] == "pre_landing" for row in rows.values()), rows)

    def test_recovery_suite_runs_as_host_proof_not_contained(self):
        # It slept 44 min on the check cell waiting for a real supervisor.
        from agentos.verification_preflight import (
            _check_containment_hazards, _spawns_beyond_postgres, _supervisor_spawning_modules)
        root = Path.cwd()
        for module in ("test_recovery", "test_release_gate"):
            self.assertIn(module, NON_HERMETIC_MODULES)
            findings = _check_containment_hazards(
                [["python3", "-m", "unittest", "tests." + module]], str(root))
            expected = ["non_hermetic_module"]
            # A module that opens a disposable PostgreSQL cluster is also a
            # spawning hazard off a cell with the server. That code only adds
            # to the refusal; a real supervisor spawn still fails here.
            if (module in _supervisor_spawning_modules(str(root))
                    and not _spawns_beyond_postgres(root / "tests" / f"{module}.py")):
                expected = ["supervisor_spawning_module", *expected]
            self.assertEqual([finding["code"] for finding in findings], expected)

    def test_contained_module_criterion_is_unchanged(self):
        criterion = "tests.test_fly_exec passes."
        rows = self._close([criterion])
        self.assertNotIn(criterion, rows)


class RatchetClauseClosureTest(unittest.TestCase):
    """Closing the slopcheck toll binds a clause a reviewer can confirm from
    the diff and the harness result, and runs the hermetic ratchet lane."""

    def test_closure_binds_a_confirmable_clause_and_the_lane(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            copy_repository_fixture(repo)
            write_slopcheck_baselines_fixture(repo, "present")
            payload = {
                "goal": "change the service",
                "writable_paths": ["agentos/service.py", "tests/test_feature.py"],
                "verification_commands": [["python3", "-m", "unittest", "tests.test_feature"]],
                "limits": {"max_files": 8, "max_diff_lines": 400},
                "repository": {"root": str(repo), "base_commit": ""},
                "success_criteria": ["Retries stop after three attempts."],
            }
            closed, repairs = spec_gate.close_planning_requirements(payload)
            closed_again, _ = spec_gate.close_planning_requirements(closed)
        toll = next(repair for repair in repairs if repair["check"] == "slopcheck_baseline")
        self.assertEqual(toll["added_verification_commands"],
                         [["python3", "-m", "unittest", "tests.test_structure_ratchet_lane"]])
        clause = next(item for item in closed["success_criteria"]
                      if "tests.test_structure_ratchet_lane passes" in item)
        self.assertIn("no change to it when nothing moves", clause)
        self.assertNotIn("Re-record only", clause)
        self.assertIn("tools/slopcheck_baselines.json", closed["writable_paths"])
        # Idempotent: a second closure adds nothing.
        self.assertEqual(closed_again["verification_commands"], closed["verification_commands"])
        self.assertEqual(closed_again["success_criteria"], closed["success_criteria"])

    def test_test_edit_keeps_scope_and_ratchet_proof(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            copy_repository_fixture(repo)
            write_slopcheck_baselines_fixture(repo, "present")
            payload = {
                "goal": "repair a regression",
                "writable_paths": ["agentos/corpus.py", "tests/test_corpus.py"],
                "verification_commands": [["python3", "-m", "unittest", "tests.test_corpus"]],
                "limits": {"max_files": 2, "max_diff_lines": 120},
                "repository": {"root": str(repo), "base_commit": ""},
                "success_criteria": ["Corpus retrieval passes its fixed evaluation."],
            }
            closed, repairs = spec_gate.close_planning_requirements(payload)
            closed_again, _ = spec_gate.close_planning_requirements(closed)
        self.assertEqual(closed["writable_paths"], payload["writable_paths"])
        self.assertEqual(closed["limits"]["max_files"], 2)
        self.assertIn(["python3", "-m", "unittest", "tests.test_structure_ratchet_lane"],
                      closed["verification_commands"])
        self.assertIn("tests.test_structure_ratchet_lane passes on the candidate.",
                      closed["success_criteria"])
        self.assertFalse(any("added_writable_path" in repair for repair in repairs))
        self.assertEqual(closed_again["verification_commands"], closed["verification_commands"])
        self.assertEqual(closed_again["success_criteria"], closed["success_criteria"])


class MissionCensusClosureTest(unittest.TestCase):
    """A plan writing agentos/ Python runs the Mission field census, so a new
    payload.get read fails in contained verification, not after landing."""

    CENSUS = ["python3", "-m", "unittest", "tests.test_mission_contract"]

    def _close(self, writable, commands):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            copy_repository_fixture(repo)
            write_slopcheck_baselines_fixture(repo, "present")
            payload = {
                "goal": "change the brain",
                "writable_paths": list(writable),
                "verification_commands": [list(command) for command in commands],
                "limits": {"max_files": 4, "max_diff_lines": 400},
                "repository": {"root": str(repo), "base_commit": ""},
                "success_criteria": ["Retries stop after three attempts."],
            }
            closed, repairs = spec_gate.close_planning_requirements(payload)
            again, repeated = spec_gate.close_planning_requirements(closed)
        return closed, repairs, again, repeated

    def _census_commands(self, mission):
        return [command for command in mission["verification_commands"]
                if spec_gate._command_exercises(command, spec_gate.MISSION_CENSUS)]

    def test_agentos_python_gains_exactly_one_census_command(self):
        closed, repairs, again, repeated = self._close(
            ["agentos/brain.py"], [["git", "diff", "--check"]])
        self.assertEqual(self._census_commands(closed), [self.CENSUS])
        self.assertEqual(closed["verification_commands"].count(self.CENSUS), 1)
        census = [repair for repair in repairs if repair["check"] == "mission_census"]
        self.assertEqual(census, [{"check": "mission_census",
                                   "added_verification_commands": [self.CENSUS]}])
        # Idempotent: a second closure adds no duplicate and no repair.
        self.assertEqual(again["verification_commands"], closed["verification_commands"])
        self.assertFalse(any(repair["check"] == "mission_census" for repair in repeated))

    def test_docs_or_tests_only_plan_gains_no_census(self):
        for writable, commands in (
                (["docs/guide.md"], [["git", "diff", "--check"]]),
                (["tests/test_feature.py"],
                 [["python3", "-m", "unittest", "tests.test_feature"]])):
            with self.subTest(writable=writable):
                closed, repairs, _, _ = self._close(writable, commands)
                self.assertEqual(self._census_commands(closed), [])
                self.assertFalse(any(repair["check"] == "mission_census"
                                     for repair in repairs))

    def test_plan_already_running_the_census_gains_no_duplicate(self):
        own = ["python3", "-m", "unittest", "tests.test_mission_contract", "-v"]
        closed, repairs, again, _ = self._close(["agentos/brain.py"], [own])
        self.assertEqual(self._census_commands(closed), [own])
        self.assertNotIn(self.CENSUS, closed["verification_commands"])
        self.assertFalse(any(repair["check"] == "mission_census" for repair in repairs))
        self.assertEqual(again["verification_commands"], closed["verification_commands"])


class SettingsPageClosureTest(unittest.TestCase):
    """Policy changes run the settings-page contract before landing."""

    SETTINGS = ["python3", "-m", "unittest", "tests.test_settings_page"]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        copy_repository_fixture(self.repo)
        write_slopcheck_baselines_fixture(self.repo, "present")
        self.test_file = self.repo / "tests/test_settings_page.py"
        self.test_file.parent.mkdir()
        self.test_file.write_text("import unittest\n", encoding="utf-8")

    def _close(self, writable, commands):
        payload = {
            "goal": "change policy defaults",
            "writable_paths": list(writable),
            "verification_commands": [list(command) for command in commands],
            "limits": {"max_files": 4, "max_diff_lines": 400},
            "repository": {"root": str(self.repo), "base_commit": ""},
            "success_criteria": ["Retries stop after three attempts."],
        }
        return spec_gate.close_planning_requirements(payload)

    def _settings_commands(self, mission):
        return [command for command in mission["verification_commands"]
                if spec_gate._command_exercises(command, "tests.test_settings_page")]

    def test_policy_scope_gains_exactly_one_settings_command_without_widening(self):
        # The broad prefix also covers the fixture's structure hotspot.
        for writable in (["agentos/policy.py"], ["agentos/", spec_gate.SLOPCHECK_BASELINES]):
            with self.subTest(writable=writable):
                closed, repairs = self._close(writable, [["git", "diff", "--check"]])
                self.assertEqual(self._settings_commands(closed), [self.SETTINGS])
                self.assertEqual(closed["writable_paths"], writable)
                self.assertEqual(
                    [repair for repair in repairs if repair["check"] == "settings_page"],
                    [{"check": "settings_page", "added_verification_commands": [self.SETTINGS]}])
                again, repeated = spec_gate.close_planning_requirements(closed)
                self.assertEqual(again["verification_commands"], closed["verification_commands"])
                self.assertFalse(any(repair["check"] == "settings_page" for repair in repeated))

    def test_plan_already_running_settings_gains_no_duplicate(self):
        for own in (self.SETTINGS + ["-v"], ["python3", "-m", "pytest", "tests/test_settings_page.py"]):
            with self.subTest(command=own):
                closed, repairs = self._close(["agentos/policy.py"], [own])
                self.assertEqual(self._settings_commands(closed), [own])
                self.assertFalse(any(repair["check"] == "settings_page" for repair in repairs))

    def test_unrelated_scope_gains_no_settings_command(self):
        for writable in (["agentos/brain.py"], ["docs/guide.md"]):
            with self.subTest(writable=writable):
                closed, repairs = self._close(writable, [["git", "diff", "--check"]])
                self.assertEqual(self._settings_commands(closed), [])
                self.assertFalse(any(repair["check"] == "settings_page" for repair in repairs))

    def test_tree_without_settings_test_gains_no_settings_command(self):
        self.test_file.unlink()
        closed, repairs = self._close(["agentos/policy.py"], [["git", "diff", "--check"]])
        self.assertEqual(self._settings_commands(closed), [])
        self.assertFalse(any(repair["check"] == "settings_page" for repair in repairs))


class ElapsedPollInventoryClosureTest(unittest.TestCase):
    """Test module changes run the elapsed-time polling inventory before landing."""

    LIVENESS = ["python3", "-m", "unittest", "tests.test_test_liveness"]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        copy_repository_fixture(self.repo)
        write_slopcheck_baselines_fixture(self.repo, "present")
        self.test_file = self.repo / "tests/test_test_liveness.py"
        self.test_file.parent.mkdir(exist_ok=True)
        self.test_file.write_text("import unittest\n", encoding="utf-8")

    def _close(self, writable, commands):
        payload = {
            "goal": "add a feature test",
            "writable_paths": list(writable),
            "verification_commands": [list(command) for command in commands],
            "limits": {"max_files": 4, "max_diff_lines": 400},
            "repository": {"root": str(self.repo), "base_commit": ""},
            "success_criteria": ["Retries stop after three attempts."],
        }
        return spec_gate.close_planning_requirements(payload)

    def _liveness_commands(self, mission):
        return [command for command in mission["verification_commands"]
                if spec_gate._command_exercises(command, "tests.test_test_liveness")]

    def _repairs(self, repairs):
        return [repair for repair in repairs if repair["check"] == "elapsed_poll_inventory"]

    def test_liveness_lane_is_a_harness_lane(self):
        self.assertEqual(spec_gate.LIVENESS_LANE, "tests.test_test_liveness")
        self.assertIn(spec_gate.LIVENESS_LANE, spec_gate.HARNESS_LANES)

    def test_test_module_scope_gains_exactly_one_liveness_command(self):
        closed, repairs = self._close(["tests/test_feature.py"], [["git", "diff", "--check"]])
        self.assertEqual(self._liveness_commands(closed), [self.LIVENESS])
        self.assertEqual(
            self._repairs(repairs),
            [{"check": "elapsed_poll_inventory", "added_verification_commands": [self.LIVENESS]}])
        notices = [notice for notice in spec_gate.repair_notices(repairs)
                   if notice["check"] == "elapsed_poll_inventory"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["code"], "planning.host_repair")
        self.assertIn("python3 -m unittest tests.test_test_liveness", notices[0]["message"])
        again, repeated = spec_gate.close_planning_requirements(closed)
        self.assertEqual(again["verification_commands"], closed["verification_commands"])
        self.assertEqual(self._repairs(repeated), [])

    def test_plan_already_running_liveness_gains_no_duplicate(self):
        for own in (self.LIVENESS, self.LIVENESS + ["-v"]):
            with self.subTest(command=own):
                closed, repairs = self._close(["tests/test_feature.py"], [own])
                self.assertEqual(self._liveness_commands(closed), [own])
                self.assertEqual(self._repairs(repairs), [])

    def test_scope_without_test_module_gains_no_liveness_command(self):
        for writable in (["agentos/brain.py"], ["docs/guide.md"], ["tests/support.py"]):
            with self.subTest(writable=writable):
                closed, repairs = self._close(writable, [["git", "diff", "--check"]])
                self.assertEqual(self._liveness_commands(closed), [])
                self.assertEqual(self._repairs(repairs), [])

    def test_tree_without_liveness_test_gains_no_liveness_command(self):
        self.test_file.unlink()
        closed, repairs = self._close(["tests/test_feature.py"], [["git", "diff", "--check"]])
        self.assertEqual(self._liveness_commands(closed), [])
        self.assertEqual(self._repairs(repairs), [])


class FixedRemedyClosureTest(unittest.TestCase):
    """Remedies with one answer are applied by closure, not asked of the planner."""

    DOCS = ["python3", "-m", "unittest", "tests.test_docs_consistency"]
    DIGEST = ["python3", "tools/verify_ios_proof.py", "--check-source-digest"]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        copy_repository_fixture(self.repo)
        write_slopcheck_baselines_fixture(self.repo, "present")
        (self.repo / "docs").mkdir(exist_ok=True)
        (self.repo / "docs/AGENT_API.md").write_text("# Agent API\n", encoding="utf-8")

    def _close(self, *, writable, commands=(("git", "diff", "--check"),), criteria=None, **extra):
        payload = {
            "goal": "change the service",
            "writable_paths": list(writable),
            "verification_commands": [list(command) for command in commands],
            "limits": {"max_files": 6, "max_diff_lines": 400},
            "repository": {"root": str(self.repo), "base_commit": ""},
            "success_criteria": list(criteria or ["The change works."]),
            **extra,
        }
        return spec_gate.close_planning_requirements(payload)

    def _repairs(self, repairs, check):
        return [repair for repair in repairs if repair["check"] == check]

    def test_an_agent_api_route_change_gains_the_reference_document(self):
        closed, repairs = self._close(
            writable=["agentos/server.py"],
            criteria=["GET /api/agent/v1/questions lists open questions."])
        self.assertIn("docs/AGENT_API.md", closed["writable_paths"])
        self.assertIn(spec_gate.AGENT_API_DOC_CLAUSE, closed["success_criteria"])
        self.assertIn(self.DOCS, closed["verification_commands"])
        self.assertEqual(self._repairs(repairs, "agent_api_doc_scope"), [{
            "check": "agent_api_doc_scope", "added_writable_path": "docs/AGENT_API.md",
            "added_verification_commands": [self.DOCS]}])
        again, repeated = spec_gate.close_planning_requirements(closed)
        self.assertEqual(again["writable_paths"], closed["writable_paths"])
        self.assertEqual(self._repairs(repeated, "agent_api_doc_scope"), [])

    def test_the_added_document_and_its_clause_do_not_count_toward_the_size_limit(self):
        work = [f"agentos/part_{index}.py" for index in range(5)] + ["agentos/server.py"]
        criteria = [f"behavior {index} is observable" for index in range(4)] + [
            "POST /api/agent/v1/questions records one question."]
        closed, _ = self._close(writable=work, criteria=criteria)
        self.assertIn("docs/AGENT_API.md", closed["writable_paths"])
        check = spec_gate._oversized(closed)
        self.assertEqual((check["status"], check["evidence"]["behavioral_criteria"],
                          len(check["evidence"]["work_paths"])), ("passed", 5, 6))

    def test_a_plan_that_forbids_editing_the_document_is_left_for_its_owner(self):
        closed, repairs = self._close(
            writable=["agentos/server.py"],
            criteria=["GET /api/agent/v1/questions lists open questions."],
            excluded_scope=["Do not edit docs/AGENT_API.md."])
        self.assertNotIn("docs/AGENT_API.md", closed["writable_paths"])
        self.assertEqual(self._repairs(repairs, "agent_api_doc_scope"), [])

    def test_a_plan_without_a_route_or_without_the_server_gains_nothing(self):
        for writable, criterion in (
                (["agentos/server.py"], "The page renders."),
                (["agentos/brain.py"], "GET /api/agent/v1/questions lists open questions.")):
            with self.subTest(writable=writable):
                closed, repairs = self._close(writable=writable, criteria=[criterion])
                self.assertNotIn("docs/AGENT_API.md", closed["writable_paths"])
                self.assertEqual(self._repairs(repairs, "agent_api_doc_scope"), [])

    def test_a_writable_proof_manifest_gains_the_digest_check(self):
        manifest = self.repo / spec_gate.PROOF_MANIFEST
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"source_files": [], "captures": []}), encoding="utf-8")
        closed, repairs = self._close(writable=["docs/guide.md", spec_gate.PROOF_MANIFEST])
        self.assertIn(self.DIGEST, closed["verification_commands"])
        self.assertEqual(self._repairs(repairs, "proof_source_digest"),
                         [{"check": "proof_source_digest", "added_verification_commands": [self.DIGEST]}])
        again, repeated = spec_gate.close_planning_requirements(closed)
        self.assertEqual(again["verification_commands"].count(self.DIGEST), 1)
        self.assertEqual(self._repairs(repeated, "proof_source_digest"), [])

    def test_a_command_that_runs_only_a_deleted_test_becomes_its_absence_proof(self):
        gone = ["python3", "-m", "unittest", "tests.test_old_importer"]
        closed, repairs = self._close(
            writable=["tests/test_old_importer.py", "agentos/importer.py"],
            commands=[gone, ["git", "diff", "--check"]],
            included_scope=["Delete tests/test_old_importer.py."],
            criteria=["tests/test_old_importer.py no longer exists."])
        self.assertEqual(closed["verification_commands"][0],
                         ["test", "!", "-e", "tests/test_old_importer.py"])
        self.assertNotIn(gone, closed["verification_commands"])
        self.assertEqual(self._repairs(repairs, "criteria_test_coverage")[0],
                         {"check": "criteria_test_coverage", "retired_deleted_test_commands": [gone]})
        coverage = spec_gate._criteria_test_coverage(closed, str(self.repo))
        self.assertNotEqual(coverage["status"], "blocked", coverage)

    def test_a_command_that_also_runs_a_kept_test_loses_only_the_deleted_module(self):
        mixed = ["python3", "-m", "unittest", "tests.test_old_importer", "tests.test_kept", "-v"]
        closed, _ = self._close(
            writable=["tests/test_old_importer.py"],
            commands=[mixed],
            included_scope=["Delete tests/test_old_importer.py."],
            criteria=["tests/test_old_importer.py no longer exists."])
        self.assertEqual(closed["verification_commands"][0],
                         ["python3", "-m", "unittest", "tests.test_kept", "-v"])
        self.assertIn(["test", "!", "-e", "tests/test_old_importer.py"], closed["verification_commands"])


class AddedFileSupportDeclarationTest(unittest.TestCase):
    """A plan adding a file no focused check covers gains the SUPPORT_CHECKS
    instruction the merge gate would otherwise refuse it for."""

    REGISTRY = "agentos/release_checks.py"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        copy_repository_fixture(self.repo)
        write_slopcheck_baselines_fixture(self.repo, "present")
        (self.repo / "agentos").mkdir()
        (self.repo / "tests").mkdir()
        # Observed with ast, never executed.
        (self.repo / self.REGISTRY).write_text(
            "raise SystemExit('candidate code must not run')\n"
            "SUPPORT_CHECKS = {'tools/declared_tool.py': ('test_declared_tool',),\n"
            "                  'agentos/new_module.py': ('test_declared_tool',)}\n", encoding="utf-8")
        (self.repo / "agentos/architecture_modules.json").write_text(json.dumps({"modules": []}))
        for module in ("test_declared_tool", "test_conventional_asset", "test_conventional_tool"):
            (self.repo / "tests" / f"{module}.py").write_text("import unittest\n", encoding="utf-8")
        (self.repo / "tools/existing_tool.py").write_text("print('hi')\n", encoding="utf-8")

    def _close(self, writable, **extra):
        payload = {
            "goal": "add a report",
            "writable_paths": list(writable),
            "verification_commands": [["git", "diff", "--check"]],
            "limits": {"max_files": 6, "max_diff_lines": 400},
            "repository": {"root": str(self.repo), "base_commit": ""},
            "success_criteria": ["The report lists open missions."],
            **extra,
        }
        return spec_gate.close_planning_requirements(payload)

    def _support(self, repairs):
        return [repair for repair in repairs if repair["check"] == "added_file_support"]

    def _clauses(self, mission):
        return [line for line in mission.get("included_scope") or []
                if line.startswith(spec_gate.SUPPORT_DECLARATION_CLAUSE)]

    def test_a_new_python_tool_gains_registry_access_and_its_exact_key(self):
        closed, repairs = self._close(["tools/new_report.py", "tests/test_new_report.py"])
        self.assertIn(self.REGISTRY, closed["writable_paths"])
        self.assertEqual(self._clauses(closed),
                         [spec_gate.support_declaration_clause("tools/new_report.py")])
        self.assertIn("`tools/new_report.py`", self._clauses(closed)[0])
        self.assertEqual(self._support(repairs), [{
            "check": "added_file_support", "added_writable_path": self.REGISTRY,
            "support_declarations": ["tools/new_report.py"]}])
        notice = spec_gate.repair_notices(repairs)
        self.assertTrue(any("tools/new_report.py" in row["message"] and self.REGISTRY in row["message"]
                            for row in notice if row["check"] == "added_file_support"))

    def test_a_new_swift_model_named_under_a_directory_prefix_gains_its_key(self):
        model = "apps/ios/AgentOS/Models/TaskSummary.swift"
        closed, repairs = self._close(
            ["apps/ios/AgentOS/Models/", "apps/ios/AgentOS/NewFeature"],
            included_scope=[f"Add {model} holding the summary fields."])
        self.assertIn(self.REGISTRY, closed["writable_paths"])
        self.assertEqual(self._clauses(closed), [spec_gate.support_declaration_clause(model)])
        # Neither directory prefix is a concrete added file.
        self.assertEqual(self._support(repairs)[0]["support_declarations"], [model])

    def test_declared_existing_conventional_and_special_paths_gain_nothing(self):
        for writable in (["tools/declared_tool.py"], ["tools/existing_tool.py"],
                         ["apps/ios/AgentOS/conventional_asset.json"],
                         ["apps/ios/AgentOSUITests/NewFlowUITests.swift"],
                         ["tools/slopcheck_new_rule.json"], ["docs/guide.txt"],
                         ["tests/test_brand_new.py"], ["tools/"]):
            with self.subTest(writable=writable):
                closed, repairs = self._close(writable)
                self.assertNotIn(self.REGISTRY, closed["writable_paths"])
                self.assertEqual(self._clauses(closed), [])
                self.assertEqual(self._support(repairs), [])

    def test_tools_scripts_covered_by_support_or_an_explicit_release_check_gain_nothing(self):
        # The driver's tables are patched; the candidate's are read from the fixture.
        (self.repo / "tests/gate_manifest.json").write_text(json.dumps({
            "canonical_lanes": [["test_declared_tool"]],
            "disposable_command_proofs": ["tools/postgres_new_proof.py"]}))
        from agentos import release_checks
        with mock.patch.dict(release_checks.SUPPORT_CHECKS, {"tools/driver_tool.py": ("test_declared_tool",)}), \
                mock.patch.dict(release_checks.SAFETY_CHECKS, {"tools/safety_tool.py": ("test_declared_tool",)}):
            for script in ("tools/declared_tool.py", "tools/driver_tool.py", "tools/safety_tool.py",
                           "tools/postgres_new_proof.py", "tools/slopcheck_new_rule.py"):
                with self.subTest(script=script):
                    closed, repairs = self._close([script], included_scope=[f"Add {script}."])
                    self.assertEqual(closed["writable_paths"], [script])
                    self.assertEqual(self._clauses(closed), [])
                    self.assertEqual(self._support(repairs), [])
            closed, repairs = self._close(["tools/safety_tool.py", "tools/uncovered_tool.py"])
        self.assertEqual(self._support(repairs)[0]["support_declarations"], ["tools/uncovered_tool.py"])
        self.assertEqual(self._clauses(closed), [spec_gate.support_declaration_clause("tools/uncovered_tool.py")])

    def test_a_new_tool_named_twice_gains_one_registry_path_and_one_clause_across_closures(self):
        closed, _ = self._close(["tools/", "tools/new_report.py"],
                                included_scope=["Add tools/new_report.py printing the report."],
                                success_criteria=["tools/new_report.py lists open missions."])
        for mission in (closed, spec_gate.close_planning_requirements(closed)[0]):
            self.assertEqual(mission["writable_paths"].count(self.REGISTRY), 1)
            self.assertEqual(self._clauses(mission), [spec_gate.support_declaration_clause("tools/new_report.py")])

    def test_a_tool_is_not_covered_by_its_same_named_test(self):
        closed, repairs = self._close(["tools/conventional_tool.py"])
        self.assertEqual(self._support(repairs)[0]["support_declarations"], ["tools/conventional_tool.py"])

    def test_an_agentos_module_keeps_its_architecture_declaration(self):
        # Even with a candidate SUPPORT_CHECKS entry naming it, readiness never offers one.
        for module in ("agentos/new_module.py", "agentos/other_module.py"):
            with self.subTest(module=module):
                closed, repairs = self._close([module])
                self.assertNotIn(self.REGISTRY, closed["writable_paths"])
                self.assertEqual(self._clauses(closed), [])
                self.assertEqual(self._support(repairs), [])

    def test_repeated_closure_adds_nothing_and_keeps_unrelated_fields(self):
        extra = {"excluded_scope": ["Leave the dashboard unchanged."], "outcome": "A report exists.",
                 "covers": ["R1"], "included_scope": ["Write the report tool."]}
        closed, _ = self._close(["tools/new_report.py", "apps/ios/AgentOS/Models/New.swift"], **extra)
        again, repeated = spec_gate.close_planning_requirements(closed)
        self.assertEqual(self._support(repeated), [])
        self.assertEqual(again["writable_paths"], closed["writable_paths"])
        self.assertEqual(again["writable_paths"].count(self.REGISTRY), 1)
        self.assertEqual(again["included_scope"], closed["included_scope"])
        self.assertEqual(len(self._clauses(again)), 2)
        for field in ("excluded_scope", "outcome", "covers", "goal"):
            self.assertEqual(again[field], closed[field])
        self.assertEqual(closed["included_scope"][0], "Write the report tool.")

    def test_a_covering_prefix_gains_only_the_clause(self):
        closed, repairs = self._close(["agentos/", "tools/new_report.py"])
        self.assertEqual(closed["writable_paths"][:2], ["agentos/", "tools/new_report.py"])
        self.assertNotIn(self.REGISTRY, closed["writable_paths"])
        self.assertEqual(self._support(repairs), [{
            "check": "added_file_support", "support_declarations": ["tools/new_report.py"]}])

    def test_a_plan_forbidding_registry_edits_is_left_for_its_owner(self):
        closed, repairs = self._close(["tools/new_report.py"],
                                      excluded_scope=[f"Do not edit {self.REGISTRY}."])
        self.assertNotIn(self.REGISTRY, closed["writable_paths"])
        self.assertEqual(self._support(repairs), [])

    def test_unavailable_facts_and_foreign_repositories_leave_the_plan(self):
        (self.repo / "agentos/architecture_modules.json").write_text("{broken")
        closed, repairs = self._close(["tools/new_report.py"])
        self.assertEqual(self._support(repairs), [])
        (self.repo / self.REGISTRY).unlink()
        closed, repairs = self._close(["tools/new_report.py"])
        self.assertNotIn(self.REGISTRY, closed["writable_paths"])
        self.assertEqual(self._support(repairs), [])

    def test_the_clause_is_a_harness_line(self):
        self.assertTrue(spec_gate.harness_clause(spec_gate.support_declaration_clause("tools/x.py")))


class StorageNativeEvidenceReadinessTest(unittest.TestCase):
    MODULE = "agentos/storage/new_store.py"
    PROOF = "tools/postgres_store_proof.py"
    NATIVE = "test_store_native"

    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT"))
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name)
        self.write(spec_gate.ARCHITECTURE_MAP, json.dumps({"modules": []}))
        self.write(spec_gate.SUPPORT_REGISTRY, "raise AssertionError('never import candidate')\n"
                   "SUPPORT_CHECKS = {}\nSAFETY_CHECKS = {}\n")
        self.write(spec_gate.GATE_MANIFEST, json.dumps({
            "canonical_lanes": [[self.NATIVE]], "disposable_command_proofs": [self.PROOF]}))
        self.write(self.PROOF, "raise AssertionError('never execute proof')\n")
        self.write(f"tests/{self.NATIVE}.py", "from tests.native_case import NativeCase\n"
                   "raise AssertionError('never import native test')\n")

    def write(self, path, content):
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")

    def plan(self, check=None):
        return {
            "goal": "Add a storage module", "repository": {"root": str(self.repo)},
            "writable_paths": [self.MODULE, spec_gate.ARCHITECTURE_MAP],
            "included_scope": [f"Declare `{check or self.PROOF}` in {spec_gate.ARCHITECTURE_MAP} "
                               f"focused_test_modules for `{self.MODULE}`."],
            "verification_commands": [["python3", "-m", "unittest", "tests.test_native_evidence"]],
        }

    def check(self, plan):
        return spec_gate._storage_native_evidence(plan, str(self.repo))

    def test_each_missing_obligation_blocks_and_names_the_module_and_remedy(self):
        for missing in ("native-evidence declaration", f"writable {spec_gate.ARCHITECTURE_MAP}",
                        "verification tests.test_native_evidence"):
            with self.subTest(missing=missing):
                plan = self.plan()
                if missing.startswith("native"):
                    plan["included_scope"] = ["Add native tests for the storage behavior."]
                elif missing.startswith("writable"):
                    plan["writable_paths"].remove(spec_gate.ARCHITECTURE_MAP)
                    # Predeclared evidence isolates the map-access obligation.
                    self.write(spec_gate.ARCHITECTURE_MAP, json.dumps({"modules": [{
                        "path": self.MODULE, "focused_test_modules": [self.PROOF]}]}))
                else:
                    plan["verification_commands"] = [["echo", "tests.test_native_evidence"]]
                result = self.check(plan)
                self.assertEqual((result["status"], result["severity"]), ("blocked", "blocking"))
                self.assertEqual(result["evidence"]["missing"], {self.MODULE: [missing]})
                self.assertIn(self.MODULE, result["remedy"])
                self.assertIn("tests.native_case", result["remedy"])
                self.assertIn(spec_gate.ARCHITECTURE_MAP, result["remedy"])
                self.assertIn("verification_commands", result["remedy"])

    def test_both_native_routes_and_all_supported_declaration_tables_pass(self):
        for check in (self.PROOF, self.NATIVE):
            with self.subTest(check=check):
                self.assertEqual(self.check(self.plan(check))["status"], "passed")
                for table in ("SUPPORT_CHECKS", "SAFETY_CHECKS"):
                    plan = self.plan(check)
                    plan["writable_paths"].append(spec_gate.SUPPORT_REGISTRY)
                    plan["included_scope"] = [f"Declare {table} in {spec_gate.SUPPORT_REGISTRY} "
                                              f"under `{self.MODULE}`, naming `{check}`."]
                    self.assertEqual(self.check(plan)["status"], "passed")
                    self.write(spec_gate.SUPPORT_REGISTRY,
                               f"raise AssertionError('no import')\n{table} = "
                               + repr({self.MODULE: (check,)}) + "\n")
                    plan["included_scope"] = []
                    self.assertEqual(self.check(plan)["status"], "passed")
                    self.write(spec_gate.SUPPORT_REGISTRY, "SUPPORT_CHECKS = {}\n")

    def test_future_native_artifacts_need_explicit_import_or_registration_declarations(self):
        for check, artifact, declaration in (
            (self.PROOF, self.PROOF, f"Register `{self.PROOF}` in {spec_gate.GATE_MANIFEST} "
             "disposable_command_proofs."),
            (self.NATIVE, f"tests/{self.NATIVE}.py",
             f"Add tests/{self.NATIVE}.py importing tests.native_case."),
        ):
            with self.subTest(check=check):
                (self.repo / artifact).unlink()
                if check == self.PROOF:
                    self.write(spec_gate.GATE_MANIFEST, json.dumps({"disposable_command_proofs": []}))
                plan = self.plan(check)
                plan["writable_paths"].extend([artifact, spec_gate.GATE_MANIFEST])
                self.assertEqual(self.check(plan)["status"], "blocked")
                plan["included_scope"].append(declaration)
                self.assertEqual(self.check(plan)["status"], "passed")
                plan["writable_paths"].remove(artifact)
                self.assertEqual(self.check(plan)["status"], "blocked")

    def test_contract_check_unrelated_tests_and_unregistered_proofs_are_not_evidence(self):
        for check in ("tests.test_native_evidence", "test_plain", "tools/postgres_unknown_proof.py"):
            with self.subTest(check=check):
                self.write("tests/test_native_evidence.py", "import unittest\n"
                           "MARKER = 'tests.native_case import'\n")
                self.write("tests/test_plain.py", "import unittest\n")
                self.write("tools/postgres_unknown_proof.py", "raise AssertionError\n")
                self.assertEqual(self.check(self.plan(check))["status"], "blocked")
        plan = self.plan()
        plan["included_scope"] = [f"Add {self.MODULE} and tests/{self.NATIVE}.py."]
        self.assertEqual(self.check(plan)["status"], "blocked")

    def test_each_new_module_needs_its_own_association_and_paths_use_existing_prediction(self):
        other = "agentos/storage/other_store.py"
        plan = self.plan()
        plan["writable_paths"] = ["agentos/", "tests/"]
        plan["included_scope"].append(f"Add `{other}`.")
        result = self.check(plan)
        self.assertEqual(result["evidence"]["modules"], [self.MODULE, other])
        self.assertEqual(list(result["evidence"]["missing"]), [other])
        plan["included_scope"] = []
        for path in ("agentos/storage/../outside.py", "agentos/storage/*.py", "agentos/storage/"):
            plan["writable_paths"] = [path]
            self.assertEqual(self.check(plan)["status"], "not_applicable")

    def test_existing_storage_and_new_nonstorage_modules_do_not_apply(self):
        self.write(self.MODULE, "# existing storage module\n")
        for path in (self.MODULE, "agentos/new_module.py", "tools/new_tool.py"):
            with self.subTest(path=path):
                plan = self.plan()
                plan["writable_paths"] = [path]
                self.assertEqual(self.check(plan)["status"], "not_applicable")

    def test_evaluation_uses_observation_root_and_is_read_only(self):
        plan = self.plan(self.NATIVE)
        original = deepcopy(plan)
        files = {path: path.read_bytes() for path in self.repo.rglob("*") if path.is_file()}
        # The declared root is deliberately unavailable; observation_root owns the facts.
        plan["repository"]["root"] = str(self.repo / "unavailable")
        verdict = spec_gate.evaluate(plan, mission_id="current", preflight_findings=[],
                                    observation_root=str(self.repo),
                                    git_runner=lambda *args: SimpleNamespace(
                                        returncode=1, stdout="", stderr="no git fixture"))
        checks = verdict["checks"]
        position = next(i for i, check in enumerate(checks) if check["id"] == "storage_native_evidence")
        self.assertEqual(checks[position]["status"], "passed")
        self.assertEqual(checks[position + 1]["id"], "criteria_test_coverage")
        plan["repository"] = original["repository"]
        self.assertEqual(plan, original)
        self.assertEqual({path: path.read_bytes() for path in self.repo.rglob("*") if path.is_file()}, files)


class BrandDesignParkedTest(unittest.TestCase):
    """Owner ruling (Brian, 2026-10-31, restated 2026-11-04): no brand or
    design work until he says so; policy planning.brand_design_parked."""

    def check(self, goal, outcome=""):
        from agentos.spec_gate import _brand_design_parked
        return _brand_design_parked({"goal": goal, "outcome": outcome})

    def test_a_brand_or_design_plan_is_parked_with_the_ruling(self):
        parked = self.check("Refresh the brand palette and the logo.", "A new design system.")
        self.assertEqual((parked["status"], parked["severity"]), ("blocked", "blocking"))
        self.assertEqual(parked["evidence"], ["brand", "design system", "logo"])
        self.assertIn("until he says so", parked["remedy"])

    def test_ordinary_work_and_a_lifted_ruling_pass(self):
        for goal in ("Fix the Brain page error when a card is missing.", "Log out idle sessions after 30 days."):
            with self.subTest(goal=goal):
                self.assertEqual(self.check(goal)["severity"], "none")
        with mock.patch("agentos.policy.get_bool", return_value=False):
            self.assertEqual(self.check("Refresh the brand.")["severity"], "none")


class DirectoryGlobRepairTest(unittest.TestCase):
    """Readiness rewrites a trailing directory glob to its prefix instead of
    leaving preflight to refuse the whole plan."""

    def test_directory_globs_become_prefixes_and_other_globs_stay(self):
        from agentos.spec_gate import _rewrite_directory_globs
        mission = {"writable_paths": ["agentos/web/*", "docs/**", "agentos/web", "agentos/*.py"]}
        repairs = []
        written = _rewrite_directory_globs(mission, list(mission["writable_paths"]), repairs)
        self.assertEqual(written, ["agentos/web", "docs", "agentos/*.py"])
        self.assertEqual(mission["writable_paths"], written)
        self.assertEqual(repairs, [{"check": "glob_writable_path",
                                    "rewritten": {"agentos/web/*": "agentos/web", "docs/**": "docs"}}])

    def test_a_plan_without_directory_globs_is_untouched(self):
        from agentos.spec_gate import _rewrite_directory_globs
        mission = {"writable_paths": ["agentos/web/app.js", "tests/"]}
        repairs = []
        self.assertEqual(_rewrite_directory_globs(mission, ["agentos/web/app.js", "tests/"], repairs),
                         ["agentos/web/app.js", "tests/"])
        self.assertEqual(repairs, [])


class CliSmokeCoverageTest(unittest.TestCase):
    """A plan that adds or changes a command-line entry point must run it
    once on synthetic input (2026-09-08 trial on a friend's product: eleven
    green unit tests,
    a `recall enrich` command that failed three ways on first real use)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "pyproject.toml").write_text(
            '[project]\nname = "recall"\nversion = "0"\n\n'
            '[project.scripts]\nrecall = "recall.cli:main"\n')
        (self.root / "tests").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _payload(self, *, criteria, commands, writable=("recall/cli.py",)):
        return {
            "goal": "add enrichment", "writable_paths": list(writable),
            "verification_commands": [list(command) for command in commands],
            "limits": {"max_files": 8, "max_diff_lines": 400},
            "repository": {"root": str(self.root), "base_commit": ""},
            "success_criteria": list(criteria),
        }

    def test_new_subcommand_without_a_smoke_command_is_blocked_with_the_remedy(self):
        payload = self._payload(
            criteria=["The new `recall enrich` subcommand writes evidence spans "
                      "for every hint in the input file."],
            commands=[["python3", "-m", "unittest", "tests.test_enrich"]])
        check = spec_gate._cli_smoke_coverage(payload, str(self.root))
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(check["severity"], "blocking")
        self.assertEqual(check["evidence"], {"entry_points": ["recall enrich"],
                                             "uncovered": ["recall enrich"]})
        self.assertIn("`recall enrich`", check["remedy"])
        self.assertIn("synthetic input", check["remedy"])
        verdict = spec_gate.evaluate(payload, mission_id="m", preflight_findings=[])
        self.assertFalse(verdict["ready"])
        smoke = next(item for item in verdict["checks"] if item["id"] == "cli_smoke_coverage")
        self.assertEqual((smoke["status"], smoke["severity"]), ("blocked", "blocking"))

    def test_smoke_command_in_either_form_satisfies_the_check(self):
        criteria = ["The new `recall enrich` subcommand writes evidence spans."]
        for command in (["recall", "enrich", "--input", "fixtures/sample.json"],
                        ["python3", "-m", "recall.cli", "enrich", "fixtures/sample.json"],
                        ["sh", "-c", "cd fixtures && recall enrich sample.json"]):
            with self.subTest(command=command):
                check = spec_gate._cli_smoke_coverage(
                    self._payload(criteria=criteria, commands=[command]), str(self.root))
                self.assertEqual(check["status"], "passed", check)
                self.assertEqual(check["evidence"]["uncovered"], [])

    def test_python_module_targets_and_unrelated_specs(self):
        payload = self._payload(
            criteria=["`python3 -m recall doctor` reports the cache size."],
            commands=[["python3", "-m", "unittest", "tests.test_doctor"]])
        blocked = spec_gate._cli_smoke_coverage(payload, str(self.root))
        self.assertEqual(blocked["evidence"]["uncovered"], ["python3 -m recall"])
        payload["verification_commands"].append(["python3", "-m", "recall", "doctor", "--json"])
        self.assertEqual(spec_gate._cli_smoke_coverage(payload, str(self.root))["status"], "passed")
        untouched = self._payload(
            criteria=["The `recall enrich` docstring mentions the cache."],
            commands=[["python3", "-m", "unittest", "tests.test_docs"]],
            writable=("recall/docs.py",))
        # A mention without entry-point language names no command to run.
        check = spec_gate._cli_smoke_coverage(untouched, str(self.root))
        self.assertEqual((check["status"], check["severity"]), ("not_applicable", "none"))
        plain = spec_gate._cli_smoke_coverage(
            self._payload(criteria=["Sorting is stable."], commands=[]), str(self.root))
        self.assertEqual(plain["status"], "not_applicable")

    def test_a_command_the_plan_cannot_change_needs_no_smoke(self):
        # 2026-11-01: a preflight change named `python3 -m agentos.invariants --write-doc`
        # only as a remedy; agentos/invariants.py was not writable.
        named = ["A finding names `python3 -m recall.cli enrich` as the remedy."]
        for writable, status in ((("recall/docs.py",), "not_applicable"),
                                 (("recall/cli.py",), "blocked"), (("recall",), "blocked")):
            with self.subTest(writable=writable):
                check = spec_gate._cli_smoke_coverage(self._payload(
                    criteria=named, commands=[["python3", "-m", "unittest", "tests.test_docs"]],
                    writable=writable), str(self.root))
                self.assertEqual(check["status"], status)
        console = self._payload(
            criteria=["The new `recall enrich` subcommand writes evidence spans."],
            commands=[["python3", "-m", "unittest", "tests.test_docs"]], writable=("docs/guide.md",))
        self.assertEqual(spec_gate._cli_smoke_coverage(console, str(self.root))["status"], "not_applicable")

    def test_closure_binds_the_requirement_and_leaves_the_verdict_blocked(self):
        payload = self._payload(
            criteria=["The new `recall enrich` subcommand writes evidence spans."],
            commands=[["python3", "-m", "unittest", "tests.test_enrich"]])
        closed, repairs = spec_gate.close_planning_requirements(payload)
        self.assertIn({"check": "cli_smoke_coverage", "required_entry_points": ["recall enrich"]},
                      repairs)
        self.assertTrue(any("`recall enrich`" in clause and "synthetic input" in clause
                            for clause in closed["success_criteria"]))
        self.assertEqual(closed["verification_commands"],
                         [["python3", "-m", "unittest", "tests.test_enrich"]])


    def test_closure_adds_a_start_up_run_for_a_module_entry_point(self):
        # 2026-11-03: the autonomy trial's first spec named `python3 -m
        # mdlinkcheck`, ran it only through unit tests, and waited 40 minutes
        # for a planner reply.
        payload = self._payload(
            criteria=["`python3 -m recall` prints a summary of the index."],
            commands=[["python3", "-m", "unittest", "tests.test_enrich"]], writable=("recall",))
        self.assertEqual(spec_gate._cli_smoke_coverage(payload, str(self.root))["status"], "blocked")
        closed, repairs = spec_gate.close_planning_requirements(payload)
        self.assertIn({"check": "cli_smoke_coverage",
                       "added_verification_commands": [["python3", "-m", "recall", "--help"]]}, repairs)
        self.assertEqual(closed["verification_commands"][-1], ["python3", "-m", "recall", "--help"])
        self.assertTrue(any("`python3 -m recall --help`" in clause and "exits 0" in clause
                            for clause in closed["success_criteria"]))
        self.assertFalse(any("synthetic input" in clause for clause in closed["success_criteria"]))
        self.assertEqual(spec_gate._cli_smoke_coverage(closed, str(self.root))["status"], "passed")


class SpecShapeAdvisoryTest(unittest.TestCase):
    def _check(self, payload):
        verdict = spec_gate.evaluate(
            payload, mission_id="current", graph=None,
            preflight_findings=[])
        return verdict, next(check for check in verdict["checks"]
                             if check["id"] == "spec_shape")

    def _payload(self, criteria):
        return {
            "goal": "change feature",
            "writable_paths": ["src/feature.py"],
            "verification_commands": [],
            "limits": {"max_files": 8, "max_diff_lines": 400},
            "repository": {"root": "", "base_commit": ""},
            "success_criteria": criteria,
        }

    def test_small_spec_passes_silently(self):
        _, check = self._check(self._payload(["a passes", "b passes"]))
        self.assertEqual(check["status"], "passed")
        self.assertEqual(check["severity"], "none")

    def test_low_success_shape_warns_but_never_blocks(self):
        verdict, check = self._check(
            self._payload([f"criterion {index}" for index in range(7)]))
        self.assertEqual(check["severity"], "warning")
        self.assertTrue(check["evidence"]["low_success_shape"])
        self.assertEqual(check["evidence"]["success_criteria_count"],
                         "6_plus")
        self.assertIn("consider splitting", check["remedy"])
        blocking_ids = {item["id"] for item in verdict["checks"]
                        if item["severity"] == "blocking"}
        self.assertNotIn("spec_shape", blocking_ids)
        self.assertNotEqual(verdict["selected_correction"], "spec_shape")


class GoalBoundTest(unittest.TestCase):
    def _check(self, goal, limits):
        payload = {
            "goal": goal, "writable_paths": ["src/feature.py"],
            "verification_commands": [], "limits": limits,
            "repository": {"root": "", "base_commit": ""},
            "success_criteria": ["a passes"],
        }
        verdict = spec_gate.evaluate(
            payload, mission_id="current", graph=None, preflight_findings=[])
        return verdict, next(check for check in verdict["checks"]
                             if check["id"] == "goal_bound")

    def test_parser_reads_line_and_file_bounds(self):
        self.assertEqual(spec_gate.goal_bounds("At most 1,200 changed lines"),
                         {"lines": 1200})
        self.assertEqual(spec_gate.goal_bounds("no more than 4 files"),
                         {"files": 4})
        self.assertEqual(spec_gate.goal_bounds(
            "NO MORE THAN 300 lines and at most 2 files"),
            {"lines": 300, "files": 2})
        self.assertEqual(spec_gate.goal_bounds("change the feature"), {})

    def test_line_bound_honored_passes(self):
        verdict, check = self._check(
            "change feature in at most 500 changed lines",
            {"max_files": 8, "max_diff_lines": 500})
        self.assertEqual(check["status"], "passed")
        self.assertEqual(check["evidence"], {"lines": 500})
        self.assertNotEqual(verdict["selected_correction"], "goal_bound")

    def test_line_bound_exceeded_blocks(self):
        verdict, check = self._check(
            "change feature in at most 500 changed lines",
            {"max_files": 8, "max_diff_lines": 800})
        self.assertEqual(check["severity"], "blocking")
        self.assertIn("500", check["remedy"])
        self.assertIn("800", check["remedy"])
        self.assertFalse(verdict["ready"])

    def test_file_bound(self):
        _, check = self._check("no more than 4 files",
                               {"max_files": 6, "max_diff_lines": 400})
        self.assertEqual(check["severity"], "blocking")
        self.assertIn("4", check["remedy"])
        self.assertIn("6", check["remedy"])
        _, check = self._check("no more than 4 files",
                               {"max_files": 4, "max_diff_lines": 400})
        self.assertEqual(check["status"], "passed")
        self.assertEqual(check["evidence"], {"files": 4})

    def test_absent_limit_with_bound_blocks(self):
        _, check = self._check("at most 500 changed lines", {"max_files": 8})
        self.assertEqual(check["severity"], "blocking")
        self.assertIn("absent", check["remedy"])

    def test_no_bound_is_not_applicable(self):
        verdict, check = self._check(
            "change feature", {"max_files": 8, "max_diff_lines": 400})
        self.assertEqual(check["status"], "not_applicable")
        self.assertEqual(check["severity"], "none")
        self.assertNotEqual(verdict["selected_correction"], "goal_bound")


if __name__ == "__main__":
    unittest.main()


class MacPinnedVerificationTest(RepositoryFixtureTestCase):
    def evaluate_commands(self, commands, *, host="linux"):
        payload = self.payload(["The feature works."])
        payload["verification_commands"] = commands
        with mock.patch("sys.platform", host):
            return spec_gate.evaluate(
                payload, mission_id="current", graph=self.graph,
                preflight_findings=[])

    def test_whole_module_blocks_with_or_without_verbose(self):
        for flags in ([], ["-v"]):
            with self.subTest(flags=flags):
                verdict = self.evaluate_commands([
                    ["python3", "-m", "unittest", "tests.test_supervisor", *flags]])
                self.assertFalse(verdict["ready"])
                [check] = [row for row in verdict["checks"]
                           if row["id"] == "mac_pinned_verification"]
                self.assertEqual(check["status"], "blocked")
                self.assertEqual(check["severity"], "blocking")
                self.assertEqual(check["evidence"], [
                    {"command_index": 0, "modules": ["tests.test_supervisor"]}])
                self.assertIn("tests.test_supervisor", check["remedy"])
                self.assertIn("run only the test classes the change adds or edits",
                              check["remedy"])
                self.assertIn("whole module as a pre-landing host proof", check["remedy"])
                self.assertEqual(verdict["selected_correction"], check["id"])
                self.assertTrue(verdict["corrective_reply"].startswith(
                    "Fix mission.verification_commands:"))

    def test_reports_each_command_and_module(self):
        verdict = self.evaluate_commands([
            ["git", "grep", "tests.test_supervisor"],
            ["python3", "-m", "unittest", "tests.test_supervisor",
             "tests.test_sandbox", "-v"],
            ["python3", "-m", "unittest", "tests.test_supervisor"]])
        [check] = [row for row in verdict["checks"]
                   if row["id"] == "mac_pinned_verification"]
        self.assertEqual(check["evidence"], [
            {"command_index": 1, "modules": [
                "tests.test_sandbox", "tests.test_supervisor"]},
            {"command_index": 2, "modules": ["tests.test_supervisor"]}])
        for module in ("tests.test_supervisor", "tests.test_sandbox"):
            self.assertIn(module, check["remedy"])

    def test_focused_targets_and_other_commands_have_no_finding(self):
        for command in (
            ["python3", "-m", "unittest", "tests.test_supervisor.SomeClass"],
            ["python3", "-m", "unittest", "tests.test_supervisor.SomeClass.test_method"],
            ["python3", "-m", "unittest", "tests.test_spec_gate"],
            ["git", "grep", "tests.test_supervisor"],
            ["grep", "tests.test_supervisor", "README.md"],
        ):
            with self.subTest(command=command):
                verdict = self.evaluate_commands([command])
                self.assertNotIn("mac_pinned_verification",
                                 [row["id"] for row in verdict["checks"]])

    def test_whole_module_on_mac_has_no_finding(self):
        verdict = self.evaluate_commands([
            ["python3", "-m", "unittest", "tests.test_supervisor", "-v"]], host="darwin")
        self.assertNotIn("mac_pinned_verification",
                         [row["id"] for row in verdict["checks"]])


class CriteriaTestCoverageTest(unittest.TestCase):
    """A writable test module must be exercised by a verification
    command (the 2026-09-08 trial on a friend's product: eleven promised
    tests, none run)."""

    def _payload(self, *, criteria=(), writable=("src/feature.py",),
                 commands=(), outcome="", scope=()):
        return {
            "goal": "change feature", "outcome": outcome,
            "included_scope": list(scope),
            "writable_paths": list(writable),
            "verification_commands": [list(command) for command in commands],
            "limits": {"max_files": 8, "max_diff_lines": 400},
            "repository": {"root": "", "base_commit": ""},
            "success_criteria": list(criteria),
        }

    def _check(self, payload):
        verdict = spec_gate.evaluate(
            payload, mission_id="current", graph=None, preflight_findings=[])
        return verdict, next(check for check in verdict["checks"]
                             if check["id"] == "criteria_test_coverage")

    def test_spec_naming_no_tests_is_not_applicable(self):
        _, check = self._check(self._payload(criteria=["a passes"]))
        self.assertEqual(check["status"], "not_applicable")
        self.assertEqual(check["severity"], "none")

    def test_criterion_naming_an_unrun_module_blocks_with_the_exact_remedy(self):
        verdict, check = self._check(self._payload(
            criteria=["The focused suites tests/test_kit_enrich.py and "
                      "tests.test_kit_search pass with synthetic fixtures."],
            writable=["tests/test_kit_enrich.py", "tests/test_kit_search.py"],
            commands=[["python3", "-m", "unittest", "tests.test_recall"]]))
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(check["severity"], "blocking")
        self.assertEqual(check["evidence"]["uncovered"],
                         ["tests.test_kit_enrich", "tests.test_kit_search"])
        self.assertIn('["python3", "-m", "unittest", "tests.test_kit_enrich"]',
                      check["remedy"])
        self.assertFalse(verdict["ready"])

    def test_off_a_mac_a_mac_pinned_module_is_deferred_not_required_in_the_cell(self):
        """2026-10-30: test_corpus was forced into Linux contained verification.

        test_corpus runs on Linux since 2026-11-17; test_supervisor is the
        Mac-pinned module here."""
        from unittest import mock
        payload = self._payload(criteria=["tests.test_supervisor passes on the candidate."],
                                writable=["tests/test_supervisor.py"],
                                commands=[["python3", "-m", "unittest", "tests.test_recall"]])
        with mock.patch("sys.platform", "linux"):
            _, linux = self._check(payload)
        self.assertEqual(linux["status"], "passed")
        self.assertEqual(linux["evidence"]["deferred_to_deploy_gate"], ["tests.test_supervisor"])
        with mock.patch("sys.platform", "darwin"):
            _, mac = self._check(payload)
        self.assertEqual(mac["status"], "blocked")
        self.assertEqual(mac["evidence"]["uncovered"], ["tests.test_supervisor"])

    def test_writable_test_file_counts_as_a_promise(self):
        _, check = self._check(self._payload(
            writable=["recall/kit.py", "tests/test_kit_enrich.py"],
            commands=[["python3", "-m", "unittest", "tests.test_recall"]]))
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(check["evidence"]["uncovered"], ["tests.test_kit_enrich"])

    def test_a_test_module_importing_a_writable_one_must_run(self):
        """2026-11-19: tests/test_graph_projection.py imported a class a Build
        removed from tests/test_auto_merge.py; only the merge gate saw it."""
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "tests").mkdir()
            (Path(root) / "tests" / "test_a.py").write_text("class Helper:\n    pass\n")
            (Path(root) / "tests" / "test_b.py").write_text("from tests.test_a import Helper\n")
            payload = self._payload(writable=["tests/test_a.py"],
                                    commands=[["python3", "-m", "unittest", "tests.test_a"]])
            coverage = spec_gate._criteria_test_coverage(payload, root)
            self.assertEqual((coverage["status"], coverage["evidence"]["uncovered"]),
                             ("blocked", ["tests.test_b"]), coverage)
            self.assertEqual(coverage["evidence"]["importers"], {"tests.test_b": "tests/test_a.py"})
            self.assertIn('["python3", "-m", "unittest", "tests.test_b"]', coverage["remedy"])
            payload["verification_commands"].append(["python3", "-m", "unittest", "tests.test_b"])
            self.assertEqual(spec_gate._criteria_test_coverage(payload, root)["status"], "passed")

    # 2026-11-09: Build 01M713PGZD deleted its own test module and had to run it.
    DELETED = "tools/old.py and tests/test_old.py no longer exist, and nothing imports them."
    PROOF = ["test", "!", "-e", "tests/test_old.py"]

    def _deleting(self, *commands, criteria=None):
        return self._payload(criteria=[criteria or self.DELETED], writable=["tools/old.py", "tests/test_old.py"],
                             commands=[["python3", "-m", "unittest", "tests.test_recall"], *commands])

    def test_a_deleted_test_file_is_proven_absent_instead_of_run(self):
        _, check = self._check(self._deleting(self.PROOF))
        self.assertEqual(check["status"], "passed", check)
        self.assertNotIn("tests.test_old", check["evidence"]["named"] + check["evidence"]["uncovered"])
        _, discover = self._check(self._deleting(["python3", "-m", "unittest", "discover", "-s", "tests"], self.PROOF))
        self.assertEqual(discover["status"], "passed", discover)

    def test_running_or_not_proving_a_deleted_test_file_blocks(self):
        _, running = self._check(self._deleting(["python3", "-m", "unittest", "tests.test_old"], self.PROOF))
        self.assertEqual((running["status"], running["evidence"]["runs_deleted"]), ("blocked", ["tests.test_old"]))
        self.assertIn("this spec deletes them", running["remedy"])
        _, unproven = self._check(self._deleting())
        self.assertEqual((unproven["status"], unproven["evidence"]["unproven_deletions"]),
                         ("blocked", ["tests/test_old.py"]))
        self.assertIn(str(self.PROOF), unproven["remedy"])

    def test_the_closure_adds_the_absence_proof(self):
        payload = self._deleting()
        root = str(Path(__file__).resolve().parents[1])
        payload["repository"]["root"] = root
        closed, repairs = spec_gate.close_planning_requirements(payload)
        self.assertIn(self.PROOF, closed["verification_commands"])
        self.assertIn(self.PROOF, [command for row in repairs for command in row.get("added_verification_commands") or ()])
        self.assertEqual(spec_gate._criteria_test_coverage(closed, root)["status"], "passed")
        from agentos.verification_preflight import preflight_verification
        self.assertEqual(preflight_verification([self.PROOF], writable_paths=[], repo_root=root), [],
                         "the absence proof passes approval preflight")

    def test_a_removal_word_that_does_not_govern_the_file_marks_no_deletion(self):
        """2026-11-11: the closure replaced a kept test's run with `test ! -e`."""
        from agentos.mission_contract import mission_contract
        kept = [
            "The change touches only tools/old.py and tests/test_old.py and removes none of main's existing "
            "imports or tests in tests/test_old.py. docs/OPERATIONS.md is identical to main.",
            "The change does not delete tests/test_old.py.",
            "tools/old.py is deleted. tests/test_old.py covers the remaining branch.",
            "No test is removed; tests/test_old.py still passes.",
        ]
        gone = [
            self.DELETED, "Delete tools/old.py and tests/test_old.py.", "tests/test_old.py is removed.",
            "The change deletes the obsolete module tests.test_old and its fixture.",
            "tests/test_old.py, tools/old.py and tools/old_helper.py are deleted.",
        ]
        for expected, criteria in (([], kept), (["tests/test_old.py"], gone)):
            for criterion in criteria:
                with self.subTest(criterion=criterion):
                    self.assertEqual(spec_gate.declared_deletions(mission_contract(
                        self._deleting(criteria=criterion))), expected)
        closed, _ = spec_gate.close_planning_requirements(
            {**self._deleting(["python3", "-m", "unittest", "tests.test_old"], criteria=kept[0]),
             "repository": {"root": str(Path(__file__).resolve().parents[1])}})
        self.assertIn(["python3", "-m", "unittest", "tests.test_old"], closed["verification_commands"])
        self.assertNotIn(self.PROOF, closed["verification_commands"])

    def test_a_criterion_that_does_not_remove_the_file_still_requires_its_run(self):
        _, check = self._check(self._deleting(criteria="tests/test_old.py covers the new branch."))
        self.assertEqual((check["status"], check["evidence"]["uncovered"]), ("blocked", ["tests.test_old"]))

    def test_a_removal_inside_a_test_file_does_not_delete_the_file(self):
        for criteria in ("The legacy helper is removed from tests/test_old.py.",
                         "Delete the stale assertions in `tests.test_old`.",
                         "tools/old.py is deleted; the cases within tests/test_old.py still pass."):
            with self.subTest(criteria=criteria):
                _, check = self._check(self._deleting(criteria=criteria))
                self.assertEqual((check["status"], check["evidence"].get("uncovered")),
                                 ("blocked", ["tests.test_old"]))
                _, run = self._check(self._deleting(
                    ["python3", "-m", "unittest", "tests.test_old"], criteria=criteria))
                self.assertEqual(run["status"], "passed", run)

    def test_docs_only_test_references_do_not_add_commands_or_host_proofs(self):
        modules = ["tests.test_brain_autopilot", "tests.test_fly_verify"]
        payload = self._payload(
            writable=["docs/note.md"],
            outcome=f"Describe {modules[0]} and {modules[1]}.",
            criteria=[f"{modules[0]} and {modules[1]} pass."],
            scope=["Document tests/test_spec_gate.py as a related suite."])
        root = str(Path(__file__).resolve().parents[1])
        payload["repository"]["root"] = root
        coverage = spec_gate._criteria_test_coverage(payload, root)
        self.assertEqual(coverage["status"], "passed", coverage)
        self.assertEqual(coverage["evidence"]["prose_only"],
                         modules + ["tests.test_spec_gate"])
        self.assertEqual(coverage["evidence"]["named"], [])
        self.assertEqual(coverage["evidence"]["uncovered"], [])
        self.assertEqual(coverage["evidence"]["deferred_to_deploy_gate"], [])
        # Planned on a Mac, so the corpus lane stays a command (a Linux
        # check cell binds it as a host proof instead).
        with mock.patch.object(spec_gate, "mac_only_modules", return_value=frozenset()):
            closed, _ = spec_gate.close_planning_requirements(payload)
        # Prose references add nothing; the only command is the corpus
        # evaluation that any docs/ Markdown edit runs.
        self.assertEqual(closed["verification_commands"],
                         [["python3", "-m", "unittest", spec_gate.CORPUS_LANE]])
        self.assertEqual(closed["success_criteria"], payload["success_criteria"])
        self.assertFalse(closed.get("criterion_obligations"))

    def test_writable_modules_keep_contained_and_host_closure(self):
        # An ordinary contained module; tests.test_spec_gate served until it
        # counted as PostgreSQL-backed through tests/factories.py (2026-11-20).
        for module, deferred in (("tests.test_gate_contracts", False),
                                 ("tests.test_server", True)):
            with self.subTest(module=module):
                payload = self._payload(writable=[module.replace(".", "/") + ".py"])
                root = str(Path(__file__).resolve().parents[1])
                payload["repository"]["root"] = root
                coverage = spec_gate._criteria_test_coverage(payload, root)
                self.assertEqual(coverage["status"], "passed" if deferred else "blocked")
                self.assertEqual(coverage["evidence"]["prose_only"], [])
                key = "deferred_to_deploy_gate" if deferred else "uncovered"
                self.assertEqual(coverage["evidence"][key], [module])
                closed, _ = spec_gate.close_planning_requirements(payload)
                command = ["python3", "-m", "unittest", module]
                if deferred:
                    hosts = [row for row in closed["criterion_obligations"]
                             if row.get("stage") == "pre_landing"
                             and row.get("environment") == "host" and row.get("required")]
                    self.assertIn(command, [row["command"] for row in hosts])
                    self.assertNotIn(command, closed["verification_commands"])
                else:
                    self.assertIn(command, closed["verification_commands"])

    def test_a_host_proof_never_replaces_the_contained_run_of_a_writable_module(self):
        # 2026-11-13: two SQLite test conversions named their PostgreSQL
        # modules only as host proofs, so the merge gate was their first run.
        root = str(Path(__file__).resolve().parents[1])
        host = {"criterion": "Declared host proof", "required_proof_type": "command",
                "stage": "pre_landing", "environment": "host", "required": True}
        # tests.test_gate_contracts is an ordinary contained module
        # (tests.test_spec_gate until it counted as PostgreSQL-backed, 2026-11-20).
        for module, writable, deferred in (
                ("tests.test_gate_contracts", True, False),
                ("tests.test_gate_contracts", False, True),
                ("tests.test_server", True, True),
                ("tests.test_brain_product", True, True)):
            with self.subTest(module=module, writable=writable):
                path = module.replace(".", "/") + ".py"
                payload = self._payload(writable=[path if writable else "docs/note.md"],
                                        criteria=[f"{module} passes."])
                payload["repository"]["root"] = root
                payload["criterion_obligations"] = [
                    {**host, "command": ["python3", "-m", "unittest", module, "-v"]}]
                coverage = spec_gate._criteria_test_coverage(payload, root)
                evidence = coverage["evidence"]
                self.assertEqual(evidence["deferred_to_deploy_gate"], [module] if deferred else [])
                self.assertEqual(evidence["uncovered"], [] if deferred else [module])
                closed, _ = spec_gate.close_planning_requirements(payload)
                command = ["python3", "-m", "unittest", module]
                if deferred:
                    self.assertNotIn(command, closed["verification_commands"])
                else:
                    self.assertIn(command, closed["verification_commands"])

    def test_a_policy_registry_edit_carries_the_response_shape_fixture(self):
        root = str(Path(__file__).resolve().parents[1])
        fixture = spec_gate.RESPONSE_SHAPE_FIXTURE
        lane = ["python3", "-m", "unittest", spec_gate.RESPONSE_SHAPE_LANE]
        for writable, expected in ((["agentos/policy.py", "tests/test_policy.py"], True),
                                   (["agentos/admission.py"], False)):
            with self.subTest(writable=writable):
                payload = self._payload(writable=writable)
                payload["repository"]["root"] = root
                closed, repairs = spec_gate.close_planning_requirements(payload)
                self.assertEqual(fixture in closed["writable_paths"], expected)
                # The lane runs on PostgreSQL, so hermetic verification binds
                # it as a required pre-landing host proof; either way the
                # Build must prove it.
                proven = lane in closed["verification_commands"] or any(
                    row.get("command") == lane and row.get("stage") == "pre_landing"
                    and row.get("required") is True
                    for row in closed.get("criterion_obligations") or [] if isinstance(row, dict))
                self.assertEqual(proven, expected)
                self.assertEqual(any(row.get("check") == "policy_registry_fixture" for row in repairs),
                                 expected)

    def test_a_tracked_markdown_edit_runs_the_corpus_evaluation(self):
        root = str(Path(__file__).resolve().parents[1])
        lane = ["python3", "-m", "unittest", spec_gate.CORPUS_LANE]
        for writable, expected in ((["docs/MCP.md", "agentos/mcp.py"], True),
                                   (["corpus/notes/x.md"], True), (["docs"], True),
                                   ([".claude/skills/a/SKILL.md"], True),
                                   (["agentos/admission.py", "README.md"], False),
                                   (["docs/schema.json"], False)):
            with self.subTest(writable=writable):
                payload = self._payload(writable=writable)
                payload["repository"]["root"] = root
                closed, repairs = spec_gate.close_planning_requirements(payload)
                # Run in verification, or bound as a host proof when the
                # sandbox cannot run it; either way the Build proves it.
                proven = lane in closed["verification_commands"] or any(
                    row.get("command") == lane for row in closed.get("criterion_obligations") or []
                    if isinstance(row, dict))
                self.assertEqual(proven, expected)
                self.assertEqual(any(row.get("check") == "corpus_retrieval" for row in repairs), expected)
        # Planned off a Mac, the pinned lane is a host proof, never a command.
        payload = self._payload(writable=["docs/MCP.md"])
        payload["repository"]["root"] = root
        with mock.patch.object(spec_gate, "mac_only_modules", return_value=frozenset({"test_corpus"})):
            closed, repairs = spec_gate.close_planning_requirements(payload)
        self.assertNotIn(lane, closed["verification_commands"])
        self.assertTrue(any(row.get("command") == lane and row.get("environment") == "host"
                            for row in closed["criterion_obligations"]))
        self.assertIn({"check": "corpus_retrieval", "host_proof_modules": [spec_gate.CORPUS_LANE]}, repairs)

    def test_only_required_pre_landing_host_proof_preserves_a_prose_module(self):
        module = "tests.test_server"
        criterion = f"{module} passes."
        for placement in ({"required": True}, {"required": False},
                          {"advisory": True}, {"stage": "post_deploy"},
                          {"environment": "contained"}):
            with self.subTest(placement=placement):
                payload = self._payload(writable=["docs/note.md"], criteria=[criterion])
                payload["criterion_obligations"] = [{
                    "criterion": "Declared host proof", "required_proof_type": "command",
                    "stage": "pre_landing", "environment": "host",
                    "command": ["python3", "-m", "unittest", module], **placement}]
                with tempfile.TemporaryDirectory() as root:
                    payload["repository"]["root"] = root
                    coverage = spec_gate._criteria_test_coverage(payload, root)
                    self.assertEqual(coverage["status"], "passed", coverage)
                    deferred = placement == {"required": True}
                    evidence = coverage["evidence"]
                    self.assertEqual(evidence["deferred_to_deploy_gate"],
                                     [module] if deferred else [])
                    self.assertEqual(evidence["prose_only"], [] if deferred else [module])
                    closed, _ = spec_gate.close_planning_requirements(payload)
                staged = [row for row in closed["criterion_obligations"]
                          if row["criterion"] == criterion]
                if deferred:
                    self.assertEqual(len(staged), 1)
                    self.assertEqual(staged[0]["stage"], "pre_landing")
                    self.assertEqual(staged[0]["environment"], "host")
                    self.assertTrue(staged[0]["required"])
                    self.assertEqual(staged[0]["command"],
                                     ["python3", "-m", "unittest", module])
                else:
                    self.assertEqual(staged, [])
                self.assertEqual(closed["verification_commands"], [])

    def test_module_run_by_name_path_or_discovery_passes(self):
        for command in (
            ["python3", "-m", "unittest", "tests.test_kit_enrich"],
            ["python3", "tests/test_kit_enrich.py"],
            ["python3", "-m", "pytest", "tests/test_kit_enrich.py", "-q"],
            ["python3", "-m", "unittest", "discover", "-s", "tests"],
        ):
            with self.subTest(command=command):
                _, check = self._check(self._payload(
                    criteria=["tests/test_kit_enrich.py passes"],
                    writable=["tests/test_kit_enrich.py"],
                    commands=[command]))
                self.assertEqual(check["status"], "passed", check)
                self.assertEqual(check["evidence"]["uncovered"], [])

    def test_a_longer_module_name_does_not_cover_a_shorter_one(self):
        _, check = self._check(self._payload(
            criteria=["tests.test_kit passes"],
            writable=["tests/test_kit.py"],
            commands=[["python3", "-m", "unittest", "tests.test_kit_enrich"]]))
        self.assertEqual(check["evidence"]["uncovered"], ["tests.test_kit"])

    def test_hermetic_block_outranks_coverage_in_the_corrective_reply(self):
        verdict, check = self._check(self._payload(
            criteria=["tests.test_kit_enrich passes"],
            writable=["tests/test_kit_enrich.py"],
            commands=[["python3", "-m", "unittest", "discover"]]))
        self.assertEqual(check["status"], "passed")
        blocking = [item["id"] for item in verdict["checks"]
                    if item["severity"] == "blocking"]
        self.assertIn("hermetic_verification", blocking)
        self.assertNotIn("criteria_test_coverage", blocking)

    def test_only_a_test_runner_selecting_the_module_counts(self):
        cases = {
            "echo": (["echo", "tests.test_kit_enrich"], "blocked"),
            "pytest-other-dir": (["python3", "-m", "pytest", "other_tests/"], "blocked"),
            "pytest-ignored": (["python3", "-m", "pytest", "tests",
                                "--ignore=tests/test_kit_enrich.py"], "blocked"),
            "pytest-node-id": (["python3", "-m", "pytest",
                                "tests/test_kit_enrich.py::test_one"], "passed"),
            "pytest-all": (["pytest", "-q"], "passed"),
            "interpreter-other-file": (["python3", "tests/test_recall.py"], "blocked"),
        }
        for label, (command, expected) in cases.items():
            with self.subTest(label=label):
                _, check = self._check(self._payload(
                    criteria=["tests.test_kit_enrich passes"],
                    writable=["tests/test_kit_enrich.py"], commands=[command]))
                self.assertEqual(check["status"], expected, (label, check))

    def test_runner_names_as_arguments_and_non_executing_flags_never_count(self):
        cases = {
            "inline-code": (["python3", "-c", "pass", "unittest",
                             "tests.test_kit_enrich"], "blocked"),
            "pytest-ignore-space": (["python3", "-m", "pytest", "tests",
                                     "--ignore", "tests/test_kit_enrich.py"], "blocked"),
            "pytest-ignore-glob": (["pytest", "tests", "--ignore-glob=tests/test_kit_*"],
                                   "blocked"),
            "pytest-collect-only": (["pytest", "tests/test_kit_enrich.py",
                                     "--collect-only"], "blocked"),
            "pytest-deselect-other": (["pytest", "tests", "--deselect",
                                       "tests/test_recall.py::test_x"], "passed"),
        }
        for label, (command, expected) in cases.items():
            with self.subTest(label=label):
                _, check = self._check(self._payload(
                    criteria=["tests.test_kit_enrich passes"],
                    writable=["tests/test_kit_enrich.py"], commands=[command]))
                self.assertEqual(check["status"], expected, (label, check))

    def test_a_named_module_absent_from_the_repository_is_not_a_promise(self):
        # 2026-09-10: criterion 18 of the deploy-gate spec described a
        # disposable fixture as "unittest.loader._FailedTest.tests.test_beta";
        # closure appended `unittest tests.test_beta`, which cannot import.
        with tempfile.TemporaryDirectory() as root:
            tests_dir = Path(root) / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_alpha.py").write_text("")
            payload = self._payload(
                criteria=["A red group with an alpha assertion in "
                          "tests.test_alpha and a loader failure id "
                          "unittest.loader._FailedTest.tests.test_beta "
                          "implicates both modules."],
                writable=["tests/test_alpha.py"],
                commands=[["python3", "-m", "unittest", "tests.test_alpha"]])
            payload["repository"] = {"root": root, "base_commit": ""}
            check = spec_gate._criteria_test_coverage(payload, root)
        self.assertEqual(check["status"], "passed", check)
        self.assertEqual(check["evidence"]["unknown"], ["tests.test_beta"])
        self.assertEqual(check["evidence"]["prose_only"], ["tests.test_beta"])
        self.assertEqual(check["evidence"]["named"], ["tests.test_alpha"])

    def test_a_writable_new_test_module_is_a_promise_even_before_it_exists(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "tests").mkdir()
            payload = self._payload(
                writable=["src/feature.py", "tests/test_new_feature.py"],
                commands=[["python3", "-m", "unittest", "tests.test_other"]])
            check = spec_gate._criteria_test_coverage(payload, root)
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(check["evidence"]["uncovered"], ["tests.test_new_feature"])
        self.assertEqual(check["evidence"]["unknown"], [])

    def test_containment_hazardous_modules_are_deferred_not_demanded(self):
        _, check = self._check(self._payload(
            writable=["agentos/server.py", "tests/test_server.py"],
            commands=[["python3", "-m", "unittest", "tests.test_service_loop"]]))
        self.assertEqual(check["status"], "passed", check)
        self.assertEqual(check["evidence"]["deferred_to_deploy_gate"],
                         ["tests.test_server"])
        self.assertEqual(check["evidence"]["uncovered"], [])

    def _base_without_future_host_module(self):
        """A disposable tree whose tests directory lacks the future host file."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        (base / "tests").mkdir()
        host_file = base / "tests" / "test_planning_interview_host.py"
        self.assertFalse(host_file.is_file())
        return base

    def test_absent_predeclared_host_module_defers_without_contained_proof(self):
        # The file is not in this base. Readiness still defers the writable
        # host-only module to the exact-main gate and does not demand a
        # contained command for it.
        base = self._base_without_future_host_module()
        host = "tests.test_planning_interview_host"
        proposal = self._payload(
            criteria=["The host-only planning interview proof is "
                      f"{host} and is not contained."],
            writable=["agentos/oracle/planner.py",
                      "tests/test_planning_interview_host.py"],
            commands=[["python3", "-m", "unittest", "tests.test_spec_gate"]],
        )
        proposal["repository"] = {"root": str(base), "base_commit": "base"}
        coverage = spec_gate._criteria_test_coverage(proposal, str(base))
        self.assertEqual(coverage["status"], "passed", coverage)
        self.assertEqual(coverage["severity"], "none")
        self.assertIsNone(coverage["remedy"])
        self.assertEqual(coverage["evidence"]["deferred_to_deploy_gate"], [host])
        self.assertEqual(coverage["evidence"]["uncovered"], [])
        self.assertNotIn(host, coverage["evidence"]["unknown"])

    def test_absent_ordinary_writable_module_still_needs_contained_proof(self):
        base = self._base_without_future_host_module()
        ordinary_path = "tests/test_plain_writable_gap.py"
        ordinary = "tests.test_plain_writable_gap"
        self.assertFalse((base / ordinary_path).is_file())
        proposal = self._payload(
            scope=["Add an ordinary focused test that is not host-only."],
            writable=["src/feature.py", ordinary_path],
            commands=[["python3", "-m", "unittest", "tests.test_spec_gate"]],
        )
        proposal["repository"] = {"root": str(base), "base_commit": "base"}
        missing = spec_gate._criteria_test_coverage(proposal, str(base))
        self.assertEqual(missing["status"], "blocked", missing)
        self.assertEqual(missing["severity"], "blocking")
        self.assertEqual(missing["evidence"]["uncovered"], [ordinary])
        self.assertEqual(missing["evidence"]["deferred_to_deploy_gate"], [])
        self.assertEqual(missing["evidence"]["unknown"], [])
        self.assertIn(
            '["python3", "-m", "unittest", "tests.test_plain_writable_gap"]',
            missing["remedy"])
        proposal["verification_commands"].append(
            ["python3", "-m", "unittest", ordinary])
        satisfied = spec_gate._criteria_test_coverage(proposal, str(base))
        self.assertEqual(satisfied["status"], "passed", satisfied)
        self.assertEqual(satisfied["evidence"]["uncovered"], [])
        self.assertEqual(satisfied["evidence"]["deferred_to_deploy_gate"], [])


def _reference_imports_banned(node: ast.AST, banned: str) -> bool:
    """Old import matcher, kept here so the benchmark does not call the
    repaired walk. Same rules as verification_preflight._imports_banned_module.
    """
    kind = type(node)
    if kind is ast.Import:
        return any(
            item.name == banned or item.name.startswith(banned + ".")
            for item in node.names)
    if kind is not ast.ImportFrom or node.level:
        return False
    module = node.module or ""
    if module == banned or module.startswith(banned + "."):
        return True
    head = f"{module}." if module else ""
    return any(head + item.name == banned for item in node.names)


def _reference_source_is_hazardous(text: str, account: dict | None = None) -> bool:
    """The pre-repair scanner: every AST node pays the banned-module check."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        markers = SUPERVISOR_MARKERS + NESTED_GATE_MARKERS
        return any(marker in text for marker in markers)
    for node in ast.walk(tree):
        matched = False
        for banned in _HAZARD_IMPORTS:
            if account is not None:
                account["banned_checks"] += 1
            if _reference_imports_banned(node, banned):
                matched = True
                break
        if matched:
            return True
        if type(node) is ast.Attribute and node.attr in NESTED_GATE_ATTRS:
            return True
    return False


def _reference_inventory(root: str, account: dict | None = None) -> set[str]:
    found: set[str] = set()
    for source in sorted((Path(root) / "tests").glob("test_*.py")):
        try:
            text = source.read_text()
        except OSError:
            continue
        if account is not None:
            account["classifications"] += 1
        if _reference_source_is_hazardous(text, account):
            found.add(source.stem)
    return found


def _pad_same_length(safe: str, hazard: str) -> tuple[str, str]:
    """Trailing spaces keep both single-line sources the same length."""
    assert safe.endswith("\n") and hazard.endswith("\n")
    assert safe.count("\n") == 1 and hazard.count("\n") == 1
    width = max(len(safe), len(hazard))

    def pad(text: str) -> str:
        body = text[:-1]
        return body + (" " * (width - len(text))) + "\n"

    safe, hazard = pad(safe), pad(hazard)
    assert len(safe) == len(hazard) == width
    return safe, hazard


def _median(samples: list[float]) -> float:
    ordered = sorted(samples)
    return ordered[len(ordered) // 2]


def _emit_benchmark(record: str) -> None:
    sys.__stdout__.write(record)
    if not record.endswith("\n"):
        sys.__stdout__.write("\n")
    sys.__stdout__.flush()


class HazardScanPreservationTest(unittest.TestCase):
    """Real imports, nested-gate attributes, literals, and malformed sources
    stay on the pre-repair side of the line. A cache hit repeats the miss.
    """

    def setUp(self):
        static_facts.clear_source_scan_cache()
        reset_hazard_scan_measurement()
        self.addCleanup(static_facts.clear_source_scan_cache)

    def test_classification_matches_the_reference_scanner(self):
        cases = {
            "absolute-import": ("import agentos.runner.process\n", True),
            "import-alias": ("import agentos.runner.process as arp\n", True),
            "imported-submodule": (
                "import agentos.runner.process.child\n", True),
            "from-import": ("from agentos.runner import process\n", True),
            "from-import-alias": (
                "from agentos.runner import process as p\n", True),
            "from-module": (
                "from agentos.runner.process import Worker\n", True),
            "star-import": (
                "from agentos.runner.process import *\n", True),
            "native-import": ("import tests.native_case\n", True),
            "native-submodule": ("import tests.native_case.child\n", True),
            "native-from": ("from tests.native_case import NativeCase\n", True),
            "native-parent": ("from tests import native_case\n", True),
            "native-bare": ("import native_case\n", True),
            "native-bare-from": ("from native_case import run\n", True),
            "postgres-import": ("import tools.postgres_rehearsal\n", True),
            "postgres-parent": ("from tools import postgres_rehearsal\n", True),
            "nested-attribute": (
                "bound = manager.mechanical_redelivery\n", True),
            "nested-call": (
                "manager.mechanical_redelivery(allocation)\n", True),
            "reconcile-call": (
                "service._reconcile_conflicting(run)\n", True),
            "reconcile-attribute": (
                "bound = service._reconcile_conflicting\n", True),
            "nested-inside-function": (
                "def test_one():\n    import agentos.runner.process\n", True),
            "docstring": (
                '"""import agentos.runner.process"""\n', False),
            "string": (
                'NAME = "agentos.runner.process"\n', False),
            "bytes": (
                'BLOB = b"agentos.runner.process mechanical_redelivery"\n',
                False),
            "comment": (
                "# import agentos.runner.process\nvalue = 1\n", False),
            "relative-from": ("from .native_case import helper\n", False),
            "relative-bare": ("from . import native_case\n", False),
            "prefix-trap": ("import agentos.runner.processing\n", False),
            "name-trap": ("import native_case_extra\n", False),
            "import-only-worktrees": (
                "from agentos.runner.worktrees import WorktreeManager\n",
                False),
            "malformed-marker": (
                "def broken(:\n    import agentos.runner.process\n", True),
            "malformed-nested-marker": (
                "def broken(:\n    manager.mechanical_redelivery(\n", True),
            "malformed-clean": ("def broken(:\n    return 1\n", False),
        }
        for label, (text, expected) in cases.items():
            with self.subTest(label=label):
                static_facts.clear_source_scan_cache()
                reset_hazard_scan_measurement()
                self.assertEqual(
                    _reference_source_is_hazardous(text), expected, label)
                self.assertEqual(_source_is_hazardous(text), expected, label)
                after_miss = hazard_scan_measurement()
                self.assertEqual(after_miss["parses"], 1, label)
                self.assertEqual(_source_is_hazardous(text), expected, label)
                after_hit = hazard_scan_measurement()
                self.assertEqual(after_hit["parses"], 1, label)
                self.assertEqual(after_hit["hits"], 1, label)

    def test_non_import_nodes_do_not_pay_banned_checks(self):
        lines = []
        for number in range(30):
            lines.append("def f_%d(value):" % number)
            lines.append("    return value + %d" % number)
        text = "\n".join(lines) + "\n"
        static_facts.clear_source_scan_cache()
        reset_hazard_scan_measurement()
        self.assertFalse(_source_is_hazardous(text))
        measured = hazard_scan_measurement()
        self.assertGreater(measured["other_nodes"], 0)
        self.assertLessEqual(
            measured["banned_checks"], measured["import_nodes"] * len(_HAZARD_IMPORTS))
        self.assertLess(measured["banned_checks"], measured["other_nodes"])


class HazardSourceChangeTest(unittest.TestCase):
    """Reuse follows the bytes now on disk. Git HEAD, mtime, and an earlier
    safe or hazardous result do not decide the next inventory.
    """

    def setUp(self):
        static_facts.clear_source_scan_cache()
        reset_hazard_scan_measurement()
        self.addCleanup(static_facts.clear_source_scan_cache)
        self.safe, self.hazard = _pad_same_length(
            "value = 'safe-module-placeholder-text'\n",
            "import agentos.runner.process as proc\n",
        )

    def _scan(self, root: Path) -> set[str]:
        return _supervisor_spawning_modules(str(root))

    def test_same_head_dirty_new_deleted_renamed_and_replaced(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        tests = root / "tests"
        tests.mkdir()
        tracked = tests / "test_tracked.py"
        tracked.write_text(self.safe)
        stamp = tracked.stat()
        git(root, "init", "-b", "main")
        git(root, "add", "tests/test_tracked.py")
        git(root, "-c", "user.name=Hazard Scan", "-c",
            "user.email=hazard@example.com", "commit", "-qm", "safe")
        head = git(root, "rev-parse", "HEAD")
        self.assertNotIn("test_tracked", self._scan(root))

        tracked.write_text(self.hazard)
        os.utime(tracked, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(tracked.stat().st_mtime_ns, stamp.st_mtime_ns)
        self.assertEqual(len(tracked.read_text()), len(self.safe))
        self.assertEqual(git(root, "rev-parse", "HEAD"), head)
        porcelain = git(root, "status", "--porcelain")
        self.assertIn("test_tracked.py", porcelain)
        self.assertIn("test_tracked", self._scan(root))

        tracked.write_text(self.safe)
        os.utime(tracked, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertNotIn("test_tracked", self._scan(root))

        fresh = tests / "test_untracked.py"
        fresh.write_text(self.hazard)
        self.assertIn("?? tests/test_untracked.py", git(root, "status", "--porcelain"))
        self.assertIn("test_untracked", self._scan(root))
        fresh.unlink()
        self.assertNotIn("test_untracked", self._scan(root))

        tracked.unlink()
        self.assertIn("test_tracked.py", git(root, "status", "--porcelain"))
        self.assertNotIn("test_tracked", self._scan(root))

        renamed_from = tests / "test_rename_me.py"
        renamed_from.write_text(self.hazard)
        self.assertIn("test_rename_me", self._scan(root))
        renamed_to = tests / "test_renamed.py"
        renamed_from.rename(renamed_to)
        renamed = self._scan(root)
        self.assertNotIn("test_rename_me", renamed)
        self.assertIn("test_renamed", renamed)
        renamed_to.write_text(self.safe)
        self.assertNotIn("test_renamed", self._scan(root))

        blocked = tests / "test_was_file.py"
        blocked.write_text(self.hazard)
        self.assertIn("test_was_file", self._scan(root))
        blocked.unlink()
        blocked.mkdir()
        self.assertNotIn("test_was_file", self._scan(root))

    def test_separate_roots_and_in_scope_edits_do_not_reuse_a_stale_inventory(self):
        first = tempfile.TemporaryDirectory()
        second = tempfile.TemporaryDirectory()
        self.addCleanup(first.cleanup)
        self.addCleanup(second.cleanup)
        root_a = Path(first.name)
        root_b = Path(second.name)
        (root_a / "tests").mkdir()
        (root_b / "tests").mkdir()
        file_a = root_a / "tests" / "test_shared_name.py"
        file_b = root_b / "tests" / "test_shared_name.py"
        file_a.write_text(self.safe)
        file_b.write_text(self.hazard)
        self.assertNotIn("test_shared_name", self._scan(root_a))
        self.assertIn("test_shared_name", self._scan(root_b))
        self.assertNotIn("test_shared_name", self._scan(root_a))

        live = root_a / "tests" / "test_live.py"
        live.write_text(self.safe)
        with hazard_evaluation_scope():
            self.assertNotIn("test_live", self._scan(root_a))
            live.write_text(self.hazard)
            self.assertIn("test_live", self._scan(root_a))
            live.write_text(self.safe)
            self.assertNotIn("test_live", self._scan(root_a))
        self.assertIn("test_shared_name", self._scan(root_b))

    def test_repeated_evaluation_keeps_host_only_until_bytes_change(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        tests = root / "tests"
        tests.mkdir()
        focus = tests / "test_focus.py"
        focus.write_text("def test_ok():\n    assert True\n")
        host = "tests.test_planning_interview_host"
        ordinary = "tests.test_plain_writable_gap"
        self.assertFalse((tests / "test_planning_interview_host.py").is_file())
        self.assertFalse((tests / "test_plain_writable_gap.py").is_file())
        self.assertIn("test_planning_interview_host", NON_HERMETIC_MODULES)

        def git_runner(_root, argv):
            stdout = "abc123\n" if argv[:1] == ["rev-parse"] else ""
            return mock.Mock(stdout=stdout, stderr="", returncode=0)

        def payload(commands):
            return {
                "goal": "keep the host-only module on the deploy gate",
                "outcome": "Contained checks stay free of the host module.",
                "included_scope": ["Cover the focused module."],
                "writable_paths": [
                    "tests/test_focus.py",
                    "tests/test_planning_interview_host.py",
                    "tests/test_plain_writable_gap.py",
                ],
                "verification_commands": [list(command) for command in commands],
                "limits": {"max_files": 8, "max_diff_lines": 400},
                "repository": {"root": str(root), "base_commit": "abc123"},
                "success_criteria": [
                    f"{host} stays on the deploy gate. {ordinary} is ordinary. "
                    "tests.test_focus is the contained proof."
                ],
            }

        commands = [["python3", "-m", "unittest", "tests.test_focus"]]
        reset_hazard_scan_measurement()
        static_facts.clear_source_scan_cache()
        first = spec_gate.evaluate(
            payload(commands), mission_id="repeat-1", graph=None,
            git_runner=git_runner)
        second = spec_gate.evaluate(
            payload(commands), mission_id="repeat-2", graph=None,
            git_runner=git_runner)

        def criteria(verdict):
            return next(check for check in verdict["checks"]
                        if check["id"] == "criteria_test_coverage")

        def signature(verdict):
            return [(check["id"], check["status"], check["severity"], check["remedy"])
                    for check in verdict["checks"]]

        self.assertEqual(signature(first), signature(second))
        self.assertEqual(criteria(first)["evidence"], criteria(second)["evidence"])
        self.assertEqual(criteria(first)["evidence"]["deferred_to_deploy_gate"], [host])
        self.assertEqual(criteria(first)["evidence"]["uncovered"], [ordinary])
        self.assertNotIn(host, criteria(first)["evidence"]["unknown"])
        self.assertIn("test_planning_interview_host", hazardous_test_modules(str(root)))
        measured = hazard_scan_measurement()
        self.assertEqual(measured["parses"], 1)
        self.assertGreaterEqual(measured["inventory_scope_reuses"], 2)
        self.assertLess(measured["parses"], measured["inventory_builds"]
                        + measured["inventory_scope_reuses"])

        focus.write_text(self.hazard)
        changed = spec_gate.evaluate(
            payload(commands), mission_id="repeat-3", graph=None,
            git_runner=git_runner)
        changed_codes = [
            finding["code"] for finding in next(
                check["evidence"] for check in changed["checks"]
                if check["id"] == "canonical_preflight")
            if isinstance(finding, dict)]
        self.assertIn("supervisor_spawning_module", changed_codes)
        self.assertIn(
            "tests.test_focus",
            criteria(changed)["evidence"]["deferred_to_deploy_gate"])
        self.assertNotEqual(signature(first), signature(changed))

        focus.write_text("def test_ok():\n    assert True\n")
        restored = spec_gate.evaluate(
            payload(commands), mission_id="repeat-4", graph=None,
            git_runner=git_runner)
        self.assertEqual(signature(first), signature(restored))
        self.assertEqual(criteria(first)["evidence"], criteria(restored)["evidence"])


# Representative shape from the read-only board profile: 8 inventory passes
# over 337 sources is 2696 classifications. Profiled durations are not a
# speedup baseline; this test times its own unprofiled samples.
CORPUS_SOURCES = 337
INVENTORY_REQUESTS = 8
REFERENCE_CLASSIFICATIONS = CORPUS_SOURCES * INVENTORY_REQUESTS
SAFE_FUNCTIONS = 80
SCAN_SAMPLES = 5
CONSUMER_SAMPLES = 3


def _hazard_corpus_sources() -> list[tuple[str, str, bool]]:
    hazards = [
        ("test_hazard_import_process", "import agentos.runner.process\n", True),
        ("test_hazard_import_alias", "import agentos.runner.process as arp\n", True),
        ("test_hazard_import_child", "import agentos.runner.process.child\n", True),
        ("test_hazard_from_import", "from agentos.runner import process\n", True),
        ("test_hazard_from_alias", "from agentos.runner import process as p\n", True),
        ("test_hazard_from_module", "from agentos.runner.process import Worker\n", True),
        ("test_hazard_star", "from agentos.runner.process import *\n", True),
        ("test_hazard_native", "import tests.native_case\n", True),
        ("test_hazard_native_child", "import tests.native_case.child\n", True),
        ("test_hazard_native_from", "from tests.native_case import NativeCase\n", True),
        ("test_hazard_native_parent", "from tests import native_case\n", True),
        ("test_hazard_native_bare", "import native_case\n", True),
        ("test_hazard_native_bare_from", "from native_case import run\n", True),
        ("test_hazard_postgres", "import tools.postgres_rehearsal\n", True),
        ("test_hazard_postgres_parent", "from tools import postgres_rehearsal\n", True),
        ("test_hazard_nested_attr", "bound = manager.mechanical_redelivery\n", True),
        ("test_hazard_nested_call", "manager.mechanical_redelivery(allocation)\n", True),
        ("test_hazard_reconcile_call", "service._reconcile_conflicting(run)\n", True),
        ("test_hazard_reconcile_attr", "bound = service._reconcile_conflicting\n", True),
        ("test_malformed_hazard_marker",
         "def broken(:\n    import agentos.runner.process\n", True),
        ("test_malformed_hazard_nested",
         "def broken(:\n    manager.mechanical_redelivery(\n", True),
        ("test_malformed_clean", "def broken(:\n    return 1\n", False),
        ("test_edge_prefix", "import agentos.runner.processing\n", False),
        ("test_edge_name", "import native_case_extra\n", False),
        ("test_edge_relative", "from .native_case import helper\n", False),
    ]
    generic = CORPUS_SOURCES - len(hazards)
    rows = []
    for index in range(generic):
        lines = [
            '"""agentos.runner.process stays in this docstring."""',
            'NOTE = "mechanical_redelivery _reconcile_conflicting"',
            'BLOB = b"tests.native_case tools.postgres_rehearsal"',
            "# from agentos.runner import process",
            "from .native_case import helper",
            "from . import native_case",
            "import unittest",
            f"TOKEN = {index}",
        ]
        for number in range(SAFE_FUNCTIONS):
            lines.append(f"def case_{index}_{number}(value):")
            lines.append(f"    label = 'safe {number}'")
            lines.append(f"    return value + {number} + {index}")
        rows.append((f"test_safe_{index:03d}", "\n".join(lines) + "\n", False))
    rows.extend(hazards)
    return rows


def _write_corpus(root: Path) -> set[str]:
    tests = root / "tests"
    tests.mkdir()
    expected = set()
    for stem, text, hazardous in _hazard_corpus_sources():
        (tests / f"{stem}.py").write_text(text)
        if hazardous:
            expected.add(stem)
    return expected


def _corpus_identity(root: Path) -> str:
    lines = []
    for path in sorted((root / "tests").glob("test_*.py")):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append(f"{path.name} {digest}")
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def _time_calls(action, samples: int, prepare=None) -> list[float]:
    timings = []
    for _ in range(samples):
        if prepare is not None:
            prepare()
        gc.collect()
        started = time.perf_counter()
        action()
        timings.append(time.perf_counter() - started)
    return timings


class HazardScanBenchmarkTest(unittest.TestCase):
    """Eight inventory requests over one immutable 337-file corpus.

    Elapsed samples are unprofiled. Work counts come from a later counted
    pass. The reference scanner is the old every-node walk, run here.
    """

    def test_repeated_scans_do_less_work_and_take_less_time(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.addCleanup(static_facts.clear_source_scan_cache)
        root = Path(temporary.name)
        expected = _write_corpus(root)
        sources = list((root / "tests").glob("test_*.py"))
        self.assertEqual(len(sources), CORPUS_SOURCES)
        self.assertEqual(len(expected), sum(
            1 for _stem, _text, hazardous in _hazard_corpus_sources() if hazardous))
        identity = _corpus_identity(root)
        root_text = str(root)
        static_facts.clear_source_scan_cache()
        reset_hazard_scan_measurement()

        # Setup, not part of either timed operation.
        _reference_inventory(root_text)
        static_facts.clear_source_scan_cache()
        warmed = _supervisor_spawning_modules(root_text)
        static_facts.clear_source_scan_cache()
        self.assertEqual(warmed, expected)

        def reference_eight():
            for _ in range(INVENTORY_REQUESTS):
                _reference_inventory(root_text)

        def repaired_eight():
            for _ in range(INVENTORY_REQUESTS):
                _supervisor_spawning_modules(root_text)

        def clear_cache():
            static_facts.clear_source_scan_cache()

        cold_reference = _time_calls(
            lambda: _reference_inventory(root_text), SCAN_SAMPLES)
        cold_repaired = _time_calls(
            lambda: _supervisor_spawning_modules(root_text), SCAN_SAMPLES,
            prepare=clear_cache)
        repeated_reference = _time_calls(reference_eight, SCAN_SAMPLES)
        repeated_repaired = _time_calls(
            repaired_eight, SCAN_SAMPLES, prepare=clear_cache)

        commands = [
            ["python3", "-m", "unittest", "tests.test_safe_000"],
            ["python3", "-m", "unittest", "tests.test_hazard_import_process"],
            ["python3", "-m", "unittest", "tests.test_planning_interview_host"],
        ]
        writable = [
            "tests/test_safe_000.py",
            "tests/test_hazard_import_process.py",
            "tests/test_planning_interview_host.py",
            "tests/test_plain_writable_gap.py",
        ]
        coverage_payload = {
            "goal": "compare hazard decisions",
            "outcome": "The corpus keeps the same containment result.",
            "included_scope": [],
            "writable_paths": writable,
            "verification_commands": [list(command) for command in commands],
            "limits": {"max_files": 8, "max_diff_lines": 400},
            "repository": {"root": root_text, "base_commit": ""},
            "success_criteria": [
                "tests.test_safe_000 passes. tests.test_hazard_import_process "
                "is hazardous. tests.test_planning_interview_host is host-only. "
                "tests.test_plain_writable_gap still needs contained proof."
            ],
        }

        def consumers():
            for _ in range(INVENTORY_REQUESTS // 2):
                preflight_verification(
                    commands, writable_paths=writable, repo_root=root_text)
                spec_gate._criteria_test_coverage(coverage_payload, root_text)

        with mock.patch(
                "agentos.verification_preflight._source_is_hazardous",
                _reference_source_is_hazardous):
            consumer_reference = _time_calls(consumers, CONSUMER_SAMPLES)
            reference_findings = preflight_verification(
                commands, writable_paths=writable, repo_root=root_text)
            reference_coverage = spec_gate._criteria_test_coverage(
                coverage_payload, root_text)
        static_facts.clear_source_scan_cache()
        consumer_repaired = _time_calls(
            consumers, CONSUMER_SAMPLES, prepare=clear_cache)
        repaired_findings = preflight_verification(
            commands, writable_paths=writable, repo_root=root_text)
        repaired_coverage = spec_gate._criteria_test_coverage(
            coverage_payload, root_text)
        repeated_findings = preflight_verification(
            commands, writable_paths=writable, repo_root=root_text)
        repeated_coverage = spec_gate._criteria_test_coverage(
            coverage_payload, root_text)

        account = {"classifications": 0, "banned_checks": 0}
        reference_set = None
        for _ in range(INVENTORY_REQUESTS):
            found = _reference_inventory(root_text, account)
            reference_set = found if reference_set is None else reference_set
            self.assertEqual(found, reference_set)
        reset_hazard_scan_measurement()
        static_facts.clear_source_scan_cache()
        repaired_set = None
        for _ in range(INVENTORY_REQUESTS):
            found = _supervisor_spawning_modules(root_text)
            repaired_set = found if repaired_set is None else repaired_set
            self.assertEqual(found, repaired_set)
        measured = hazard_scan_measurement()
        self.assertEqual(_corpus_identity(root), identity)

        def view(check):
            return (check["status"], check["severity"], check["remedy"],
                    check["evidence"])

        cold_reference_median = _median(cold_reference)
        cold_repaired_median = _median(cold_repaired)
        repeated_reference_median = _median(repeated_reference)
        repeated_repaired_median = _median(repeated_repaired)
        consumer_reference_median = _median(consumer_reference)
        consumer_repaired_median = _median(consumer_repaired)
        record = "\n".join([
            "HAZARD_SCAN_BENCHMARK",
            f"fixture_identity=sha256:{identity}",
            f"source_count={len(sources)}",
            f"inventory_requests={INVENTORY_REQUESTS}",
            f"reference_classifications_expected={REFERENCE_CLASSIFICATIONS}",
            "reference_identity=ast-walk-banned-check-on-every-node",
            "repaired_identity=static_facts.cached_source_classification"
            "+import-or-attribute-dispatch+evaluation-scope",
            f"cache_bound={static_facts.SOURCE_SCAN_CACHE_MAX}",
            "digest=sha256-utf8",
            f"interpreter={platform.python_implementation()} {platform.python_version()}",
            f"executable={sys.executable}",
            f"host={platform.node()}",
            f"platform={platform.platform()}",
            f"safe_functions_per_file={SAFE_FUNCTIONS}",
            f"cold_reference_samples={['%.6f' % item for item in cold_reference]}",
            f"cold_reference_median={cold_reference_median:.6f}",
            f"cold_repaired_samples={['%.6f' % item for item in cold_repaired]}",
            f"cold_repaired_median={cold_repaired_median:.6f}",
            f"repeated_reference_samples={['%.6f' % item for item in repeated_reference]}",
            f"repeated_reference_median={repeated_reference_median:.6f}",
            f"repeated_repaired_samples={['%.6f' % item for item in repeated_repaired]}",
            f"repeated_repaired_median={repeated_repaired_median:.6f}",
            f"consumer_reference_samples={['%.6f' % item for item in consumer_reference]}",
            f"consumer_reference_median={consumer_reference_median:.6f}",
            f"consumer_repaired_samples={['%.6f' % item for item in consumer_repaired]}",
            f"consumer_repaired_median={consumer_repaired_median:.6f}",
            f"reference_classifications={account['classifications']}",
            f"reference_banned_checks={account['banned_checks']}",
            f"repaired_parses={measured['parses']}",
            f"repaired_hits={measured['hits']}",
            f"repaired_banned_checks={measured['banned_checks']}",
            f"repaired_import_nodes={measured['import_nodes']}",
            f"repaired_attribute_nodes={measured['attribute_nodes']}",
            f"repaired_other_nodes={measured['other_nodes']}",
            f"repaired_inventory_builds={measured['inventory_builds']}",
            "elapsed_samples_are_unprofiled=true",
            "profiled_board_durations_are_not_a_speedup_baseline=true",
            f"hazard_sets_equal={reference_set == repaired_set == expected}",
            f"findings_equal={reference_findings == repaired_findings == repeated_findings}",
            f"coverage_equal={view(reference_coverage) == view(repaired_coverage) == view(repeated_coverage)}",
        ]) + "\n"
        _emit_benchmark(record)

        self.assertEqual(account["classifications"], REFERENCE_CLASSIFICATIONS, record)
        self.assertEqual(measured["parses"], CORPUS_SOURCES, record)
        self.assertEqual(
            measured["hits"], REFERENCE_CLASSIFICATIONS - CORPUS_SOURCES, record)
        self.assertLess(measured["parses"], account["classifications"], record)
        self.assertGreater(measured["other_nodes"], 0, record)
        self.assertLessEqual(
            measured["banned_checks"],
            measured["import_nodes"] * len(_HAZARD_IMPORTS), record)
        self.assertLess(measured["banned_checks"], account["banned_checks"], record)
        self.assertEqual(reference_set, expected, record)
        self.assertEqual(repaired_set, expected, record)
        self.assertEqual(reference_findings, repaired_findings, record)
        self.assertEqual(repaired_findings, repeated_findings, record)
        self.assertEqual(view(reference_coverage), view(repaired_coverage), record)
        self.assertEqual(view(repaired_coverage), view(repeated_coverage), record)
        host = "tests.test_planning_interview_host"
        self.assertEqual(
            repaired_coverage["evidence"]["deferred_to_deploy_gate"],
            ["tests.test_hazard_import_process", host], record)
        self.assertEqual(
            repaired_coverage["evidence"]["uncovered"],
            ["tests.test_plain_writable_gap"], record)
        self.assertNotIn(host, repaired_coverage["evidence"]["unknown"], record)
        self.assertLess(repeated_repaired_median, repeated_reference_median, record)
        self.assertLess(consumer_repaired_median, consumer_reference_median, record)


class WritableGateOnlyHostProofTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        tests = self.root / "tests"
        tests.mkdir()
        names = ["test_alpha", "test_beta", "test_plain", "test_unrunnable"]
        (tests / "gate_manifest.json").write_text(json.dumps({
            "canonical_lanes": [names], "hermetic_modules": ["test_plain"]}))
        for name in names:
            (tests / f"{name}.py").write_text("")
        limits = mock.patch("agentos.proof_stages.landing_capabilities", return_value={
            "test_beta": {"hosts": ["mac_gate"], "reason": "fixture merge-gate route"},
            "test_unrunnable": {"hosts": ["deploy_gate"], "reason": "fixture has no host"}})
        limits.start()
        self.addCleanup(limits.stop)

    def payload(self, *modules):
        return {"goal": "Keep widget behavior", "success_criteria": ["Widget order is stable."],
                "writable_paths": [f"tests/{name}.py" for name in modules],
                "verification_commands": [["git", "diff", "--check"]],
                "repository": {"root": str(self.root), "base_commit": ""}}

    def gaps(self, payload):
        return [finding for finding in preflight_verification(
            payload["verification_commands"], writable_paths=payload["writable_paths"],
            payload=payload, repo_root=str(self.root))
                if finding["code"] == "gate_only_module_proof_gap"]

    def assert_reread_preserved(self, closed):
        from agentos.mission import mission_digest
        encoded = json.dumps(closed, sort_keys=True)
        for mechanics in (True, False):
            again, repairs = spec_gate.close_planning_requirements(closed, mechanics=mechanics)
            self.assertEqual(json.dumps(again, sort_keys=True), encoded)
            self.assertEqual(mission_digest(again), mission_digest(closed))
            self.assertFalse(any(row.get("host_proof_modules") for row in repairs))

    def test_planning_binds_local_and_merge_gate_modules_once(self):
        closed, repairs = spec_gate.close_planning_requirements(
            self.payload("test_alpha", "test_beta", "test_plain"), mechanics=True)
        rows = closed["criterion_obligations"]
        self.assertEqual(len(rows), 2)
        for name, row in zip(("test_alpha", "test_beta"), rows):
            command = ["python3", "-m", "unittest", f"tests.{name}"]
            clause = spec_gate.HOST_PROOF_CLAUSE + " ".join(command)
            self.assertEqual(row, {"criterion": clause, "required_proof_type": "command",
                "required": True, "stage": "pre_landing", "environment": "host",
                "command": command})
            self.assertEqual(closed["success_criteria"].count(clause), 1)
            self.assertFalse(any(spec_gate._command_exercises(argv, f"tests.{name}")
                                 for argv in closed["verification_commands"]))
        self.assertIn(["python3", "-m", "unittest", "tests.test_plain"],
                      closed["verification_commands"])
        self.assertIn({"check": "criteria_test_coverage",
                       "host_proof_modules": ["tests.test_alpha", "tests.test_beta"]}, repairs)
        self.assertEqual(self.gaps(closed), [])
        check = spec_gate._criteria_test_coverage(spec_gate.mission_contract(closed), str(self.root))
        self.assertEqual(check["status"], "passed")
        self.assertEqual(check["evidence"]["deferred_to_deploy_gate"],
                         ["tests.test_alpha", "tests.test_beta"])
        self.assert_reread_preserved(closed)

    def test_closure_outside_planning_generates_no_gate_only_obligation(self):
        payload = self.payload("test_alpha")
        payload["verification_commands"].append(["python3", "-m", "unittest", "tests.test_alpha"])
        closed, repairs = spec_gate.close_planning_requirements(payload, mechanics=False)
        self.assertFalse(closed.get("criterion_obligations"))
        self.assertEqual(closed["success_criteria"], payload["success_criteria"])
        self.assertEqual(closed["verification_commands"], payload["verification_commands"])
        self.assertFalse(any(row.get("host_proof_modules") for row in repairs))

    def test_existing_bound_whole_module_proof_is_preserved(self):
        payload = self.payload("test_alpha")
        row = {"criterion": payload["success_criteria"][0], "required_proof_type": "command",
               "required": True, "stage": "pre_landing", "environment": "host",
               "command": ["python3", "-m", "unittest", "tests.test_alpha", "-v"]}
        payload["criterion_obligations"] = [row]
        closed, _ = spec_gate.close_planning_requirements(payload, mechanics=True)
        self.assertEqual(closed["criterion_obligations"], [row])
        self.assertEqual(closed["success_criteria"], payload["success_criteria"])
        self.assertNotIn(["python3", "-m", "unittest", "tests.test_alpha"],
                         closed["verification_commands"])
        self.assertEqual(self.gaps(closed), [])
        self.assert_reread_preserved(closed)

    def test_authored_contained_command_moves_gate_only_module_to_required_host_proof(self):
        for mixed in (False, True):
            with self.subTest(mixed=mixed):
                payload = self.payload("test_alpha", "test_plain")
                command = ["python3", "-m", "unittest", "tests.test_alpha", "-v"]
                if mixed:
                    command.append("tests.test_plain")
                criterion = payload["success_criteria"][0]
                payload["verification_commands"].append(command)
                payload["criteria_coverage"] = [[], [criterion]]
                closed, _ = spec_gate.close_planning_requirements(payload, mechanics=True)
                self.assertNotIn(command, closed["verification_commands"])
                rows = closed["criterion_obligations"]
                self.assertTrue(all(row["required"] is True for row in rows))
                self.assertTrue(all((row["stage"], row["environment"]) ==
                                    ("pre_landing", "host") for row in rows))
                self.assertTrue(all(row["command"] == ["python3", "-m", "unittest",
                                                       "tests.test_alpha"] for row in rows))
                self.assertEqual(len(rows), 1)
                if mixed:
                    index = closed["verification_commands"].index(
                        ["python3", "-m", "unittest", "-v", "tests.test_plain"])
                    self.assertEqual(closed["criteria_coverage"][index], [criterion])
                else:
                    self.assertIn(criterion, [row["criterion"] for row in rows])
                    self.assertNotIn([criterion], closed["criteria_coverage"])
                self.assertEqual(len(closed["criteria_coverage"]),
                                 len(closed["verification_commands"]))
                self.assertEqual(self.gaps(closed), [])
                self.assert_reread_preserved(closed)

    def test_host_or_external_proof_criterion_carries_the_module_proof(self):
        external = "The external proof on the exact head passes tests.test_alpha with no skips."
        both = "Host proof of tests.test_alpha and tests.test_beta passes on the candidate."
        for criterion, modules in ((external, ["tests.test_alpha"]),
                                   (both, ["tests.test_alpha", "tests.test_beta"])):
            with self.subTest(criterion=criterion):
                payload = self.payload(*(module.removeprefix("tests.") for module in modules))
                payload["success_criteria"] = [criterion]
                closed, _ = spec_gate.close_planning_requirements(payload, mechanics=True)
                self.assertEqual(closed["success_criteria"], [criterion])
                rows = [row for row in closed["criterion_obligations"]
                        if row["criterion"] == criterion]
                self.assertEqual(rows, [{"criterion": criterion, "required_proof_type": "command",
                    "required": True, "stage": "pre_landing", "environment": "host",
                    "command": ["python3", "-m", "unittest", *modules]}])
                self.assertEqual(self.gaps(closed), [])
                self.assert_reread_preserved(closed)

    def test_authored_command_without_coverage_retains_existing_criteria(self):
        payload = self.payload("test_alpha", "test_beta")
        command = ["python3", "-m", "unittest", "tests.test_alpha", "tests.test_beta"]
        payload["verification_commands"].append(command)
        closed, _ = spec_gate.close_planning_requirements(payload, mechanics=True)
        self.assertEqual(closed["success_criteria"], payload["success_criteria"])
        self.assertNotIn(command, closed["verification_commands"])
        self.assertEqual(closed["criterion_obligations"], [{
            "criterion": payload["success_criteria"][0], "required_proof_type": "command",
            "required": True, "stage": "pre_landing", "environment": "host", "command": command}])
        self.assertEqual(self.gaps(closed), [])
        self.assert_reread_preserved(closed)

    def test_optional_proof_criterion_is_preserved_without_a_duplicate(self):
        for wording, stage, environment in (("host", "pre_landing", "host"),
                                             ("whole-module", "pre_landing", "host"),
                                             ("external", "post_deploy", "external")):
            for mapping in (False, True):
                with self.subTest(wording=wording, mapping=mapping):
                    criterion = f"The {wording} proof on the exact head passes tests.test_alpha."
                    payload = self.payload("test_alpha")
                    payload["success_criteria"] = [criterion]
                    row = {"criterion": criterion, "required_proof_type": "command", "required": False,
                           "stage": stage, "environment": environment,
                           "command": ["python3", "-m", "unittest", "tests.test_alpha"]}
                    payload["criterion_obligations"] = {criterion: row} if mapping else [row]
                    self.assertEqual([gap["severity"] for gap in self.gaps(payload)], ["warning"])
                    closed, _ = spec_gate.close_planning_requirements(payload, mechanics=True)
                    self.assertEqual(closed["success_criteria"], [criterion])
                    self.assertEqual(closed["criterion_obligations"], [
                        {**row, "required": True, "stage": "pre_landing", "environment": "host"}])
                    self.assertEqual(self.gaps(closed), [])
                    self.assert_reread_preserved(closed)

    def test_unrunnable_module_warns_without_an_impossible_obligation(self):
        payload = self.payload("test_unrunnable")
        payload["success_criteria"] = ["tests.test_unrunnable passes."]
        closed, _ = spec_gate.close_planning_requirements(payload, mechanics=True)
        self.assertFalse(closed.get("criterion_obligations"))
        self.assertEqual(closed["success_criteria"], payload["success_criteria"])
        self.assertEqual([gap["severity"] for gap in self.gaps(closed)], ["warning"])
        self.assertNotIn(["python3", "-m", "unittest", "tests.test_unrunnable"],
                         closed["verification_commands"])
        self.assert_reread_preserved(closed)

    def test_ordinary_module_has_only_contained_proof_and_no_warning(self):
        closed, _ = spec_gate.close_planning_requirements(self.payload("test_plain"), mechanics=True)
        self.assertFalse(closed.get("criterion_obligations"))
        self.assertIn(["python3", "-m", "unittest", "tests.test_plain"],
                      closed["verification_commands"])
        self.assertEqual(self.gaps(closed), [])
        self.assert_reread_preserved(closed)

    def test_invalid_coverage_does_not_replace_required_module_proof(self):
        command = ["python3", "-m", "unittest", "tests.test_alpha"]
        clause = spec_gate.HOST_PROOF_CLAUSE + " ".join(command)
        for changes in ({"required": False}, {"criterion": "Unbound criterion"},
                        {"command": ["python3", "-m", "unittest", "tests.test_beta"]}):
            with self.subTest(changes=changes):
                payload = self.payload("test_alpha")
                payload["success_criteria"].append(clause)
                payload["criterion_obligations"] = [{
                    "criterion": clause, "required_proof_type": "command", "required": True,
                    "stage": "pre_landing", "environment": "host", "command": command, **changes}]
                self.assertEqual([gap["severity"] for gap in self.gaps(payload)], ["warning"])
                closed, _ = spec_gate.close_planning_requirements(payload, mechanics=True)
                self.assertEqual(closed["success_criteria"].count(clause), 1)
                required = [row for row in closed["criterion_obligations"]
                            if row["criterion"] == clause and row.get("required") is True]
                self.assertEqual(len(required), 1)
                self.assertEqual(required[0]["command"], command)
                self.assertEqual(self.gaps(closed), [])
                self.assert_reread_preserved(closed)

    def test_directory_scope_and_deleted_modules_add_no_host_obligation(self):
        payload = self.payload("test_alpha")
        payload["writable_paths"] = ["tests/"]
        closed, _ = spec_gate.close_planning_requirements(payload, mechanics=True)
        self.assertFalse(closed.get("criterion_obligations"))
        payload = self.payload("test_alpha")
        payload["success_criteria"] = ["Delete tests/test_alpha.py."]
        closed, _ = spec_gate.close_planning_requirements(payload, mechanics=True)
        self.assertFalse(closed.get("criterion_obligations"))


class NativeModuleHostProofTest(unittest.TestCase):
    """2026-10-30, Build 01M67BRAZ2: tests.test_brain_progress has NativeCase
    classes, the Linux check cell has no PostgreSQL 18, and the Build failed
    its verification after the whole run."""

    def test_only_a_check_cell_host_treats_postgres_modules_as_hazards(self):
        from agentos.verification_preflight import _check_containment_hazards, native_test_modules
        # A native module that spawns nothing beyond PostgreSQL. test_brain_progress
        # was the example until it borrowed a supervisor-importing fixture (2026-11-18).
        command = [["python3", "-m", "unittest", "tests.test_delivery_rearm_native", "-v"]]
        with mock.patch("agentos.verification_preflight.check_cell_host", return_value=True):
            native = native_test_modules(str(Path.cwd()))
            findings = _check_containment_hazards(command, str(Path.cwd()))
        # test_spec_gate reaches NativeGraphCase through tests/factories.py
        # (2026-11-20); test_advisory_analytics takes only a plain factory.
        self.assertLessEqual({"test_brain_progress", "test_brain_planning_native",
                              "test_delivery_rearm_native", "test_spec_gate"}, native)
        self.assertNotIn("test_advisory_analytics", native)
        self.assertEqual([finding["code"] for finding in findings], ["native_module"])
        with mock.patch("agentos.verification_preflight.check_cell_host", return_value=False):
            self.assertEqual(native_test_modules(str(Path.cwd())), frozenset())
            self.assertEqual(_check_containment_hazards(command, str(Path.cwd())), [])

    def test_a_shared_helper_carries_the_native_fixture_by_name(self):
        # 2026-11-20: a module that took NativeGraphCase from tests/factories.py
        # was not PostgreSQL-backed, so it could run where no server exists.
        from agentos import verification_preflight as preflight
        native_users = {
            "test_graph_case": "from tests.factories import NativeGraphCase\n",
            "test_bare_case": "from factories import (\n    GraphCase,\n    NativeGraphCase)\n",
            "test_module_case": "from tests import factories\n\nclass T(factories.NativeGraphCase):\n    pass\n",
            "test_star_case": "from tests.factories import *\n",
            "test_second_helper": "from tests.governance_helper import GovernanceCase\n",
            "test_borrows_case": "from tests.test_graph_case import NativeGraphCase\n",
        }
        plain_users = {
            "test_plain_factory": "from tests.factories import make_service, GraphCase  # not native\n",
            "test_plain_module": "import tests.factories\n\nservice = tests.factories.make_service\n",
            "test_plain_second": "from tests.governance_helper import seed_credential\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests/native_case.py").write_text("class NativeCase:\n    pass\n")
            (root / "tests/factories.py").write_text(
                "import unittest\nfrom tests.native_case import NativeCase\n\n"
                "class GraphCase(unittest.TestCase):\n    pass\n\n"
                "class NativeGraphCase(NativeCase):\n    pass\n\n"
                "def make_service():\n    return None\n")
            (root / "tests/governance_helper.py").write_text(
                "from tests import factories\n\n"
                "class GovernanceCase(factories.NativeGraphCase):\n    pass\n\n"
                "def seed_credential():\n    return None\n")
            for stem, text in {**native_users, **plain_users}.items():
                (root / "tests" / f"{stem}.py").write_text(text)
            with mock.patch("agentos.verification_preflight.check_cell_host", return_value=True), \
                    mock.patch.dict(os.environ, {"AGENTOS_FLY_CHECK_IMAGE": ""}):
                native = preflight.native_test_modules(str(root))
                landing = preflight.landing_hazard_modules(str(root))
                findings = preflight._check_containment_hazards(
                    [["python3", "-m", "unittest", "tests.test_graph_case"]], str(root))
            spawning = preflight._supervisor_spawning_modules(str(root))
        self.assertEqual(native, frozenset(native_users))
        self.assertLessEqual(set(native_users), landing)
        self.assertFalse(set(plain_users) & landing)
        self.assertEqual({finding["code"] for finding in findings},
                         {"supervisor_spawning_module", "native_module"})
        # A helper import spawns the cluster as a direct fixture import does;
        # borrowing a class from a test module stays PostgreSQL-backed only.
        self.assertEqual(spawning, set(native_users) - {"test_borrows_case"})

    def test_planning_moves_a_postgres_module_to_a_host_proof(self):
        native = ["python3", "-m", "unittest", "tests.test_store_native", "-v"]
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            copy_repository_fixture(repo)
            write_slopcheck_baselines_fixture(repo, "present")
            (repo / "tests").mkdir(exist_ok=True)
            (repo / "tests" / "test_store_native.py").write_text(
                "from tests.native_case import NativeCase\n")
            payload = {
                "goal": "store the reply",
                "writable_paths": ["agentos/storage/store.py"],
                "verification_commands": [native, ["git", "diff", "--check"]],
                "limits": {"max_files": 2, "max_diff_lines": 400},
                "repository": {"root": str(repo), "base_commit": ""},
                "success_criteria": ["The reply is stored once."],
            }
            with mock.patch("agentos.verification_preflight.check_cell_host", return_value=True):
                closed, _ = spec_gate.close_planning_requirements(payload)
        self.assertEqual(closed["verification_commands"], [
            ["git", "diff", "--check"],
            ["python3", "-m", "unittest", "tests.test_mission_contract"]])
        hosts = [row for row in closed["criterion_obligations"]
                 if row["environment"] == "host" and row["stage"] == "pre_landing"]
        self.assertEqual([row["command"] for row in hosts], [native])

    def test_a_check_cell_host_has_no_local_boundary_and_a_cell_app(self):
        from agentos.verification_preflight import check_cell_host
        for provider, app, expected in ((None, "agentos-check-cell", True),
                                        ("seatbelt", "agentos-check-cell", False),
                                        (None, "", False)):
            with mock.patch("agentos.runner.verify._containment_provider", return_value=("x", provider)), \
                    mock.patch.dict(os.environ, {"AGENTOS_FLY_CHECK_APP": app}):
                self.assertIs(check_cell_host(), expected, (provider, app))

    @staticmethod
    def cell_repository(root, *, label):
        """A commit whose worker Dockerfile does or does not declare the
        PostgreSQL server, with a direct, an indirect and a spawning
        PostgreSQL-backed module. Returns an image ref tagged with it."""
        from agentos.runner.worker_contract import CELL_POSTGRES_LABEL
        (root / "tests").mkdir(parents=True)
        (root / "containers/worker").mkdir(parents=True)
        (root / "containers/worker/Dockerfile").write_text(
            "FROM python:3.14-slim-trixie\n" + (CELL_POSTGRES_LABEL + "\n" if label else ""))
        (root / "tests/test_store_native.py").write_text("from tests.native_case import NativeCase\n")
        (root / "tests/test_store_progress.py").write_text("from tests.test_store_native import NativeCase\n")
        (root / "tests/test_store_spawns.py").write_text(
            "import agentos.runner.process\nfrom tests.native_case import NativeCase\n")
        git(root, "init", "-q")
        git(root, "add", "-A")
        git(root, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-qm", "cell")
        return f"registry.fly.io/agentos-exec-claude:worker-{git(root, 'rev-parse', 'HEAD')}@sha256:{'0' * 64}"

    def test_a_cell_image_with_postgres_runs_postgres_modules_but_not_spawning_ones(self):
        from agentos import verification_preflight as preflight
        native = [["python3", "-m", "unittest", "tests.test_store_native", "tests.test_store_progress"]]
        spawning = [["python3", "-m", "unittest", "tests.test_store_spawns"]]
        with tempfile.TemporaryDirectory() as tmp:
            for label in (True, False):
                root = Path(tmp) / str(label)
                image = self.cell_repository(root, label=label)
                with self.subTest(label=label), \
                        mock.patch("agentos.verification_preflight.check_cell_host", return_value=True), \
                        mock.patch.dict(os.environ, {"AGENTOS_FLY_CHECK_IMAGE": image}):
                    self.assertIs(preflight.check_cell_postgres(str(root)), label)
                    def codes(commands):
                        return {finding["code"] for finding in
                                preflight._check_containment_hazards(commands, str(root))}
                    self.assertEqual(codes(native), set() if label else {
                        "supervisor_spawning_module", "native_module"})
                    self.assertEqual(codes(spawning), {"supervisor_spawning_module"} if label else {
                        "supervisor_spawning_module", "native_module"})
                    hazards = preflight.hazardous_test_modules(str(root))
                    self.assertEqual("test_store_native" in hazards, not label)
                    self.assertEqual("test_store_progress" in hazards, not label)
                    self.assertIn("test_store_spawns", hazards)
                    # A landing still proves every PostgreSQL-backed module on the Fly gate.
                    self.assertLessEqual({"test_store_native", "test_store_progress", "test_store_spawns"},
                                         preflight.landing_hazard_modules(str(root)))

    def test_an_untagged_or_unknown_cell_image_counts_as_no_server(self):
        from agentos.verification_preflight import check_cell_postgres
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.cell_repository(root, label=True)
            for image in ("", "registry.fly.io/agentos-check-cell@sha256:" + "0" * 64,
                          f"registry.fly.io/agentos-exec-claude:worker-{'f' * 40}@sha256:{'0' * 64}"):
                with self.subTest(image=image), mock.patch.dict(os.environ, {"AGENTOS_FLY_CHECK_IMAGE": image}):
                    self.assertFalse(check_cell_postgres(str(root)))


class RepairNoticesTest(unittest.TestCase):
    """Each change the host makes to a plan is one informational card line."""

    def test_each_record_becomes_one_info_line_that_names_the_change(self):
        notices = spec_gate.repair_notices([
            {"check": "slopcheck_baseline", "added_writable_path": "tools/slopcheck_baselines.json",
             "added_verification_commands": [["python3", "-m", "unittest", "tests.test_structure_ratchet_lane"]]},
            {"check": "hermetic_verification",
             "deferred_to_deploy_gate": [["python3", "-m", "unittest", "tests.test_service_loop"]]},
            {"check": "slopcheck_baseline", "added_writable_path": "tools/slopcheck_baselines.json",
             "overrode_exclusions": ["No baseline edits."]},
            {"check": "empirical_envelope", "declared": {}, "closed": {}}, "not a record"])
        self.assertEqual([(notice["code"], notice["severity"], notice["check"]) for notice in notices], [
            ("planning.host_repair", "info", "slopcheck_baseline"),
            ("planning.host_repair", "info", "hermetic_verification"),
            ("planning.host_repair", "info", "slopcheck_baseline"),
            ("planning.host_repair", "info", "empirical_envelope")])
        self.assertEqual(notices[0]["message"], (
            "Agent OS added tools/slopcheck_baselines.json to the writable paths; added the "
            "verification command(s) python3 -m unittest tests.test_structure_ratchet_lane "
            "(slopcheck_baseline)."))
        self.assertIn("to a host proof before landing", notices[1]["message"])
        self.assertIn("this exclusion in the plan does not apply to it: No baseline edits.",
                      notices[2]["message"])
        self.assertEqual(notices[3]["message"], "Agent OS adjusted the plan (empirical_envelope).")

    def test_a_retired_deleted_test_command_is_named(self):
        [notice] = spec_gate.repair_notices([{
            "check": "criteria_test_coverage",
            "retired_deleted_test_commands": [["python3", "-m", "unittest", "tests.test_old"]]}])
        self.assertEqual(notice["message"], (
            "Agent OS stopped running test files this plan deletes in "
            "python3 -m unittest tests.test_old (criteria_test_coverage)."))

    def test_a_bound_host_test_claim_names_its_criterion_and_command(self):
        criterion = "python3 -m unittest tests.test_planning_interview_host -v passes"
        [notice] = spec_gate.repair_notices([{"check": "host_only_test_claim", "bound_host_proofs": [
            {"criterion": criterion, "command": ["python3", "-m", "unittest", "tests.test_planning_interview_host"]}]}])
        self.assertEqual((notice["code"], notice["severity"], notice["check"]),
                         ("planning.host_repair", "info", "host_only_test_claim"))
        self.assertEqual(notice["message"], (
            "Agent OS bound each test-pass criterion to a host proof before landing: "
            f"\"{criterion}\" by python3 -m unittest tests.test_planning_interview_host (host_only_test_claim)."))

    def test_no_repairs_means_no_lines(self):
        self.assertEqual(spec_gate.repair_notices(None), [])
        self.assertEqual(spec_gate.repair_notices([]), [])


class OversizedSpecTest(unittest.TestCase):
    HOST = ["python3", "-m", "unittest", "tests.test_brain_planning_native"]

    def _payload(self, *, criteria=("the widget renders",), writable=("src/feature.py",), **extra):
        return {
            "goal": "change feature",
            "writable_paths": list(writable),
            "verification_commands": [],
            "limits": {"max_files": 12, "max_diff_lines": 400},
            "repository": {"root": "", "base_commit": ""},
            "success_criteria": list(criteria),
            **extra,
        }

    def _verdict(self, payload):
        return spec_gate.evaluate(payload, mission_id="current", graph=None, preflight_findings=[])

    def _oversized(self, verdict):
        return [check for check in verdict["checks"] if check["id"] == "oversized"]

    def test_six_behavioral_criteria_warn_and_never_block(self):
        """Size is advice: it blocked 36 proposals in five days and none was repaired."""
        verdict = self._verdict(self._payload(
            criteria=[f"behavior {index} is observable" for index in range(6)]))
        [check] = self._oversized(verdict)
        self.assertEqual((check["status"], check["severity"]), ("warning", "warning"))
        self.assertEqual(check["evidence"]["behavioral_criteria"], 6)
        self.assertIn("Advice only", check["remedy"])
        # The size warning alone never makes a spec unready or picks a correction.
        self.assertFalse(any(row["id"] == "oversized" and row["severity"] == "blocking"
                             for row in verdict["checks"]))
        self.assertNotEqual(verdict["selected_correction"], "oversized")

    def test_mechanical_criteria_do_not_count(self):
        behavioral = [f"behavior {index} is observable" for index in range(5)]
        mechanical = [
            "tests.test_structure_ratchet_lane passes on the candidate, and "
            "tools/slopcheck_baselines.json changes only for a structure-ratchet measure this "
            "change moves.",
            "The structure ratchet passes.",
            "git diff --check passes on the candidate.",
            "Required host proof passes on the exact candidate: "
            "python3 -m unittest tests.test_brain_planning_native",
        ]
        obligations = [{"criterion": mechanical[-1], "stage": "pre_landing",
                        "environment": "host", "required_proof_type": "command",
                        "command": self.HOST}]
        verdict = self._verdict(self._payload(criteria=behavioral + mechanical,
                                              criterion_obligations=obligations))
        self.assertEqual(self._oversized(verdict), [])
        self.assertEqual(spec_gate._oversized(self._payload(
            criteria=behavioral + mechanical, criterion_obligations=obligations,
        ))["evidence"]["mechanical_criteria"], mechanical)

    def test_a_test_module_without_a_host_proof_is_behavioral(self):
        criteria = [f"behavior {index} is observable" for index in range(5)] + [
            "Required host proof passes on the exact candidate: "
            "python3 -m unittest tests.test_brain_planning_native"]
        [check] = self._oversized(self._verdict(self._payload(criteria=criteria)))
        self.assertEqual(check["evidence"]["behavioral_criteria"], 6)

    def test_a_ratchet_criterion_that_also_states_behavior_elsewhere_is_behavioral(self):
        criteria = [f"behavior {index} is observable" for index in range(5)] + [
            "The structure ratchet passes and tests.test_feature proves the widget renders."]
        self.assertEqual(len(self._oversized(self._verdict(self._payload(criteria=criteria)))), 1)

    def test_harness_files_are_not_work_paths(self):
        writable = [f"agentos/piece_{index}.py" for index in range(5)] + [
            "tools/slopcheck_baselines.json", "tools/slopcheck_debt_ledger.json"]
        check = spec_gate._oversized(self._payload(writable=writable))
        self.assertEqual(check["status"], "passed")
        self.assertEqual(self._oversized(self._verdict(self._payload(writable=writable))), [])

    def test_seven_work_paths_warn(self):
        writable = [f"agentos/piece_{index}.py" for index in range(7)]
        [check] = self._oversized(self._verdict(self._payload(writable=writable)))
        self.assertEqual(check["severity"], "warning")
        self.assertIn("7 work paths", check["remedy"])

    def test_apps_with_agentos_or_tools_warns(self):
        for other in ("agentos/service.py", "tools/release_gate.py"):
            with self.subTest(other=other):
                [check] = self._oversized(self._verdict(self._payload(
                    writable=["apps/ios/View.swift", other])))
                self.assertEqual(check["severity"], "warning")
                self.assertIn("apps/ and", check["remedy"])
        self.assertEqual(self._oversized(self._verdict(self._payload(
            writable=["apps/ios/View.swift", "tests/test_feature.py",
                      "tools/slopcheck_baselines.json"]))), [])

    def test_move_only_spec_is_exempt(self):
        payload = self._payload(
            writable=[f"agentos/moved_{index}.py" for index in range(10)],
            criteria=[f"behavior {index} is observable" for index in range(7)],
            deliverable_class="move-only")
        self.assertEqual(self._oversized(self._verdict(payload)), [])


class HostProofFormTest(unittest.TestCase):
    """Host proofs the model wrote another way are rewritten, not bounced back."""

    def test_selections_and_wrappers_become_the_whole_module_command(self):
        for authored, canonical in (
                (["python3", "-m", "unittest", "tests.test_x.SomeTest.test_y"],
                 ["python3", "-m", "unittest", "tests.test_x"]),
                (["python3", "-m", "pytest", "tests/test_x.py", "-k", "case"],
                 ["python3", "-m", "unittest", "tests.test_x"]),
                (["sh", "-c", "python3 -I -m unittest tests.test_a tests.test_b"],
                 ["python3", "-m", "unittest", "tests.test_a", "tests.test_b"]),
                (["python3", "-m", "unittest", "-v", "tests.test_x"],
                 ["python3", "-m", "unittest", "tests.test_x"]),
                (["python3", "tools/postgres_jobs_proof.py", "--verbose"],
                 ["python3", "tools/postgres_jobs_proof.py"])):
            with self.subTest(authored=authored):
                self.assertEqual(spec_gate.canonical_host_command(authored), canonical)

    def test_accepted_or_unnamed_commands_are_left_alone(self):
        self.assertIsNone(spec_gate.canonical_host_command(
            ["python3", "-m", "unittest", "tests.test_ok"]))
        self.assertIsNone(spec_gate.canonical_host_command(["make", "check"]))
        self.assertIsNone(spec_gate.canonical_host_command(None))

    def test_the_rewrite_is_recorded_as_a_readiness_repair(self):
        mission = {"criterion_obligations": [
            {"criterion": "the gate passes", "stage": "pre_landing",
             "command": ["python3", "-m", "unittest", "tests.test_x.Case"]},
            {"criterion": "it renders", "stage": "candidate", "command": None}]}
        repairs = []
        spec_gate._canonical_host_proofs(mission, repairs)
        self.assertEqual(mission["criterion_obligations"][0]["command"],
                         ["python3", "-m", "unittest", "tests.test_x"])
        self.assertEqual(repairs, [{
            "check": "host_proof_form", "criterion": "the gate passes",
            "authored": ["python3", "-m", "unittest", "tests.test_x.Case"],
            "canonical": ["python3", "-m", "unittest", "tests.test_x"]}])


class HostProofRouteTest(unittest.TestCase):
    """Readiness never approves a host proof that would fail at landing: one
    the core cannot run goes to the merge gate, one no host can run is
    refused with its reason and the accepted alternative."""

    KNOWN = ("test_fly_verify", "test_brain", "test_brain_autopilot", "test_brain_product")

    def _consistency(self, commands, *, mac=False):
        from agentos import proof_stages
        criteria = [f"criterion {index} holds" for index in range(len(commands))]
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            copy_repository_fixture(repo)
            write_slopcheck_baselines_fixture(repo, "present")
            payload = {
                "goal": "render the product page",
                "writable_paths": ["agentos/brain_product.py"],
                "verification_commands": [["git", "diff", "--check"]],
                "limits": {"max_files": 2, "max_diff_lines": 400},
                "repository": {"root": str(repo), "base_commit": ""},
                "success_criteria": criteria,
                "criterion_obligations": [
                    {"criterion": criterion, "required_proof_type": "command", "required": True,
                     "stage": "pre_landing", "environment": "host", "command": command}
                    for criterion, command in zip(criteria, commands)]}
            with mock.patch.object(proof_stages, "host_contains_verification", return_value=mac):
                closed, _ = spec_gate.close_planning_requirements(payload)
                verdict = spec_gate.evaluate(closed, mission_id="fixture", preflight_findings=[])
        self.assertEqual([row["command"] for row in closed["criterion_obligations"]][:len(commands)], commands)
        return next(check for check in verdict["checks"] if check["id"] == "planning_consistency")

    @staticmethod
    def _proof_findings(check):
        return [row for row in check["evidence"]["findings"] if row["code"].startswith("criterion_proof.")]

    def test_each_module_the_core_cannot_run_is_accepted_for_the_merge_gate(self):
        check = self._consistency([["python3", "-m", "unittest", f"tests.{name}"] for name in self.KNOWN])
        self.assertEqual(self._proof_findings(check), [])

    def test_a_proof_no_landing_host_can_run_is_refused_with_its_reason(self):
        script = ["python3", "tools/postgres_capacity_proof.py"]
        check = self._consistency([["python3", "-m", "unittest", "tests.test_brain_product"], script])
        self.assertEqual(check["severity"], "blocking")
        self.assertEqual([(row["code"], row["criterion"]) for row in self._proof_findings(check)],
                         [("criterion_proof.host_unrunnable", "criterion 1 holds")])
        self.assertIn("contained verification", check["remedy"])
        self.assertIn("named unittest module", check["remedy"])
        self.assertEqual(self._proof_findings(self._consistency([script], mac=True)), [])


class PinnedClassSelectionTest(unittest.TestCase):
    """A Mac-pinned module's class selection names only runnable test classes."""

    MODULE = """import unittest
class StubRemote:
    pass
class GateStubRemote(StubRemote):
    def push(self):
        pass
class Mixin:
    def test_shared(self):
        pass
class GateTest(unittest.TestCase):
    def test_a(self):
        pass
class MoreGateTest(GateTest):
    pass
class MixedTest(Mixin, unittest.TestCase):
    pass
class EmptyTest(unittest.TestCase):
    def helper(self):
        pass
"""

    def test_a_named_stub_helper_is_never_selected(self):
        # 2026-11-15: a risk note naming MechanicalGateStubRemote became the
        # verification command tests.test_prospective_merge_gate.
        # MechanicalGateStubRemote, which exits 1 on every candidate.
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "tests").mkdir()
        (root / "tests" / "test_x.py").write_text(self.MODULE, encoding="utf-8")
        contract = spec_gate.mission_contract({
            "outcome": "x", "success_criteria": [], "writable_paths": ["agentos/a.py"],
            "included_scope": ["Keep GateStubRemote, Mixin, GateTest, MoreGateTest, MixedTest and EmptyTest working."]})
        self.assertEqual(spec_gate._pinned_class_selections(contract, "test_x", str(root)), [
            "tests.test_x.GateTest", "tests.test_x.MixedTest", "tests.test_x.MoreGateTest"])


class GateImpactClosureTest(unittest.TestCase):
    """Planning adds the merge gate's impacted tests for a plan's writable
    paths, read from the recorded base, and places every check containment
    cannot run (Build 01M881MCS5)."""

    PASSING = "import unittest\n\n\nclass Case(unittest.TestCase):\n    def test_it(self):\n        pass\n"
    IMPORTER = "from agentos import service\n\n" + PASSING
    SERVICE = "agentos/service.py"
    PROOF = "tools/postgres_http_context_proof.py"

    def setUp(self):
        self.fresh_repository()
        # External seams: the host's Mac pinning, hazard inventory and landing hosts.
        self.enterContext(mock.patch.object(spec_gate, "mac_only_modules",
                                            return_value=frozenset({"test_pinned"})))
        self.enterContext(mock.patch.object(spec_gate, "_hazardous_modules",
                                            return_value=frozenset({"test_hazard"})))
        self.enterContext(mock.patch("agentos.proof_stages.landing_capabilities", return_value={
            "test_unrunnable": {"hosts": ["deploy_gate"], "reason": "fixture has no landing host"}}))

    def fresh_repository(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git(self.root, "init", "-q", "-b", "main")

    def commit(self, *, focus, lanes=None, hermetic=None, extra=()):
        """Commit a service.py repository; returns the base commit."""
        files = {self.SERVICE: "", self.PROOF: "",
                 "agentos/architecture_modules.json": json.dumps({"modules": [
                     {"path": self.SERVICE, "focused_test_modules": list(focus)}]}),
                 "tests/test_service_loop.py": self.PASSING}
        files.update({f"tests/{name}.py": self.PASSING for name in focus})
        files.update({f"tests/{name}.py": self.IMPORTER for name in extra})
        if "test_marked" in extra:
            files["tests/test_marked.py"] = "import os\nROOT = os.environ.get('AGENTOS_STATE_ROOT')\n" + self.IMPORTER
        registered = sorted(Path(path).stem for path in files if path.startswith("tests/test_"))
        files[spec_gate.GATE_MANIFEST] = json.dumps({
            "canonical_lanes": [registered] if lanes is None else lanes,
            "hermetic_modules": list(focus) + ["test_marked", "test_hazard"] if hermetic is None else hermetic})
        for path, text in files.items():
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(text)
        git(self.root, "add", "-A")
        git(self.root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
        return git(self.root, "rev-parse", "HEAD")

    def payload(self, base, *commands):
        criterion = "The service retries."
        commands = [list(command) for command in commands] or [["python3", "-m", "unittest", "tests.test_h05"]]
        return {"goal": "Change the service", "writable_paths": [self.SERVICE],
                "success_criteria": [criterion], "verification_commands": commands,
                "criteria_coverage": [[criterion]] + [[] for _ in commands[1:]],
                "repository": {"root": str(self.root), "base_commit": base}}

    @staticmethod
    def record(repairs):
        return [row for row in repairs if row["check"] == spec_gate.GATE_IMPACT_CHECK]

    @staticmethod
    def contained(closed, prefix="tests.test_h"):
        return [command[-1] for command in closed["verification_commands"]
                if command[:3] == ["python3", "-m", "unittest"] and command[-1].startswith(prefix)]

    def test_service_plan_adds_missing_hermetic_modules_from_the_gates_shared_selector(self):
        from agentos import test_impact
        focus = [f"test_h{index:02d}" for index in range(15)]
        base = self.commit(focus=focus, extra=("test_marked", "test_hazard", "test_unrunnable", "test_pinned"))
        # The base decides: an uncommitted allowlist edit changes nothing.
        (self.root / spec_gate.GATE_MANIFEST).write_text(json.dumps(
            {"canonical_lanes": [focus], "hermetic_modules": []}))
        authored = self.payload(base)
        shared = test_impact.focused_path_checks
        with mock.patch.object(test_impact, "focused_path_checks", wraps=shared) as path_checks, \
                mock.patch.object(test_impact, "plan_release_impact") as release, \
                mock.patch.object(test_impact, "plan_test_impact") as symbols:
            closed, repairs = spec_gate.close_planning_requirements(deepcopy(authored), mechanics=True)
        self.assertIn(self.SERVICE, [call.args[2] for call in path_checks.call_args_list])
        release.assert_not_called()
        symbols.assert_not_called()
        # Existing mechanics keep their commands and order; the closure appends after them.
        commands = closed["verification_commands"]
        self.assertEqual(commands[0], authored["verification_commands"][0])
        diff = commands.index(list(spec_gate.DIFF_CHECK))
        # impact_selection's own cap added twelve; the authored command runs test_h05.
        added = ["tests.test_h13", "tests.test_h14"]
        self.assertEqual([command[-1] for command in commands[diff + 1:]], added)
        self.assertEqual(sorted(self.contained(closed)), [f"tests.{name}" for name in focus])
        self.assertEqual(len(closed["criteria_coverage"]), len(commands))
        self.assertEqual(closed["criteria_coverage"][0], authored["criteria_coverage"][0])
        self.assertEqual(closed["success_criteria"][0], authored["success_criteria"][0])
        [record] = self.record(repairs)
        self.assertEqual(record["added_verification_commands"],
                         [["python3", "-m", "unittest", module] for module in added])
        self.assertEqual(repairs[-2:-1], [record], "the closure records after diff_check")

    def test_hazards_and_native_proofs_become_host_proofs_or_keep_their_gate(self):
        base = self.commit(focus=["test_h00"], extra=("test_marked", "test_hazard", "test_unrunnable", "test_pinned"))
        closed, repairs = spec_gate.close_planning_requirements(self.payload(base), mechanics=True)
        hosts = ["tests.test_hazard", "tests.test_marked", "tests.test_pinned", "tests.test_service_loop", self.PROOF]
        flat = " ".join(" ".join(command) for command in closed["verification_commands"])
        for check in [*hosts, "tests.test_unrunnable"]:
            self.assertNotIn(check, flat)
        rows = {tuple(row["command"]): row for row in closed["criterion_obligations"]}
        for check in hosts:
            command = ("python3", check) if check.startswith("tools/") else ("python3", "-m", "unittest", check)
            clause = spec_gate.HOST_PROOF_CLAUSE + " ".join(command)
            self.assertEqual(closed["success_criteria"].count(clause), 1)
            self.assertEqual((rows[command]["stage"], rows[command]["environment"], rows[command]["required"]),
                             ("pre_landing", "host", True))
        self.assertNotIn(("python3", "-m", "unittest", "tests.test_unrunnable"), rows)
        [record] = self.record(repairs)
        self.assertEqual(record["host_proof_modules"], hosts)
        self.assertEqual(record["deferred_checks"], ["tests.test_unrunnable"])
        again, repeated = spec_gate.close_planning_requirements(deepcopy(closed), mechanics=True)
        self.assertEqual(again, closed, "no duplicate host obligation")
        self.assertEqual(self.record(repeated), [{
            "check": spec_gate.GATE_IMPACT_CHECK, "added_verification_commands": [],
            "deferred_checks": ["tests.test_unrunnable"]}])

    def test_existing_whole_module_coverage_and_host_proofs_are_not_duplicated(self):
        base = self.commit(focus=["test_h00", "test_h01"], extra=("test_hazard",))
        hazard = ["python3", "-m", "unittest", "tests.test_hazard"]
        payload = self.payload(base, ["python3", "-m", "unittest", "tests.test_h01", "-v"],
                               ["python3", "-m", "unittest", "tests.test_service_loop.Case"])
        clause = spec_gate.HOST_PROOF_CLAUSE + " ".join(hazard)
        payload["success_criteria"].append(clause)
        payload["criterion_obligations"] = [{"criterion": clause, "required_proof_type": "command", "required": True,
                                             "stage": "pre_landing", "environment": "host", "command": hazard}]
        closed, repairs = spec_gate.close_planning_requirements(deepcopy(payload), mechanics=True)
        self.assertEqual(closed["verification_commands"][:2], payload["verification_commands"])
        self.assertEqual(len([command for command in closed["verification_commands"]
                              if spec_gate._command_exercises(command, "tests.test_h01")]), 1)
        self.assertEqual(closed["success_criteria"].count(clause), 1)
        self.assertEqual([row["command"] for row in closed["criterion_obligations"]].count(hazard), 1)
        # A class selection is not whole-module coverage: the module still gets its host proof.
        [record] = self.record(repairs)
        self.assertEqual(record["host_proof_modules"], ["tests.test_service_loop", self.PROOF])

    def test_added_contained_modules_stop_at_forty_across_repeated_closure(self):
        for count, over in ((40, []), (41, ["tests.test_h40"]),
                            (45, [f"tests.test_h{index}" for index in range(40, 45)])):
            with self.subTest(count=count):
                self.fresh_repository()
                base = self.commit(focus=[f"test_h{index:02d}" for index in range(count)])
                closed, repairs = spec_gate.close_planning_requirements(self.payload(base), mechanics=True)
                ranked = [f"tests.test_h{index:02d}" for index in range(min(count, 40))]
                self.assertEqual(sorted(self.contained(closed)), ranked)
                [record] = self.record(repairs)
                self.assertEqual(record.get("over_cap", []), over)
                again, repeated = spec_gate.close_planning_requirements(deepcopy(closed), mechanics=True)
                self.assertEqual(again, closed, "a repeated closure adds nothing")
                self.assertEqual([row for row in repeated if row.get("added_verification_commands")], [])
                self.assertEqual([row.get("over_cap", []) for row in self.record(repeated)], [over] if over else [])

    def test_unusable_base_manifest_skips_only_the_gate_closure(self):
        for name, lanes, focus in (("no registered modules", [[]], []),
                                   ("no registered modules, focused", [[]], ["test_h00"])):
            with self.subTest(name):
                self.fresh_repository()
                base = self.commit(focus=focus, lanes=lanes, hermetic=[],
                                   extra=("test_hazard", "test_unrunnable"))
                authored = self.payload(base, ["python3", "-m", "unittest", "tests.test_h05"])
                closed, repairs = spec_gate.close_planning_requirements(deepcopy(authored), mechanics=True)
                again, repeated = spec_gate.close_planning_requirements(deepcopy(closed), mechanics=True)
                self.assertEqual(again, closed)
                self.assertFalse(closed.get("criterion_obligations"))
                self.assertEqual(closed["success_criteria"], authored["success_criteria"])
                expected = [authored["verification_commands"][0],
                            ["python3", "-m", "unittest", "tests.test_mission_contract"],
                            *([["python3", "-m", "unittest", "tests.test_h00"]] if focus else []),
                            list(spec_gate.DIFF_CHECK)]
                self.assertEqual(closed["verification_commands"], expected)
                skipped = [row for row in repairs if "gate_impact_skipped" in row]
                self.assertEqual(len(skipped), 1)
                self.assertEqual(len([row for row in repeated if "gate_impact_skipped" in row]), 1)
                self.assertEqual(skipped[0]["check"], "impact_selection" if focus else spec_gate.GATE_IMPACT_CHECK)
                self.assertIn("canonical_lanes has no registered modules", skipped[0]["gate_impact_skipped"]["cause"])
                self.assertEqual([row["check"] for row in repairs if row["check"] != spec_gate.GATE_IMPACT_CHECK],
                                 ["mission_census", *(["impact_selection"] if focus else []), "diff_check",
                                  "empirical_envelope"])
                [notice] = [row for row in spec_gate.repair_notices(repairs) if row["check"] == skipped[0]["check"]]
                self.assertIn("did not add the merge gate's impacted tests", notice["message"])

    def test_a_tree_off_the_recorded_base_or_no_base_adds_nothing(self):
        base = self.commit(focus=[f"test_h{index:02d}" for index in range(15)])
        (self.root / "README.md").write_text("moved\n")
        git(self.root, "add", "-A")
        git(self.root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "moved")
        for recorded, cause in ((base, "not the recorded base"), ("", "records no repository.base_commit")):
            with self.subTest(recorded=recorded):
                closed, repairs = spec_gate.close_planning_requirements(self.payload(recorded), mechanics=True)
                # The authored test_h05 and impact_selection's own twelve.
                self.assertEqual(len(self.contained(closed)), 13)
                [record] = [row for row in repairs if "gate_impact_skipped" in row]
                self.assertIn(cause, record["gate_impact_skipped"]["cause"])
                self.assertFalse(self.record(repairs))

    def test_the_finding_lists_added_modules_host_proofs_deferred_checks_and_truncation(self):
        [notice] = spec_gate.repair_notices([{
            "check": spec_gate.GATE_IMPACT_CHECK,
            "added_verification_commands": [["python3", "-m", "unittest", "tests.test_h13"]],
            "host_proof_modules": ["tests.test_service_loop", self.PROOF],
            "deferred_checks": ["tests.test_unrunnable"], "over_cap": ["tests.test_h40"]}])
        self.assertEqual((notice["code"], notice["severity"]), ("planning.host_repair", "info"))
        self.assertEqual(notice["message"], (
            "Agent OS added the verification command(s) python3 -m unittest tests.test_h13; required "
            f"tests.test_service_loop, {self.PROOF} as host proof(s) before landing; left tests.test_unrunnable "
            "with the merge gate, since no landing host proof can run them; left tests.test_h40 with the merge "
            "gate beyond the 40-module contained cap (gate_impact_selection)."))
