"""Socket-free proof of digest-bound, budgeted harness evaluations."""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from agentos import brain_trust, questions
from agentos.harness_proposals import (
    SAFETY_DECISION_KIND, HarnessProposalError, adopt, compare, evaluate,
    request_owner_approval, rollback, safety_components, validate,
)
from agentos.ids import content_digest
from tests.native_case import NativeCase, refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def proposal():
    return {"schema": "agentos.harness_proposal.v1",
            "change": {"kind": "tool_config", "before": {"limit": 1}, "after": {"limit": 2}},
            "expected_outcome": "Fewer failed tool calls",
            "affected_components": ["tool_config"],
            "held_out_set": [{"id": name, "split": "held_out", "prompt": name}
                             for name in ("regression", "improvement", "same", "partial", "absent")],
            "cost_budget_usd": 10.0, "rollback_plan": "Restore the prior tool limit"}


class ValidationTest(unittest.TestCase):
    def test_complete_proposal_has_stable_content_digest_and_detached_data(self):
        source = proposal()
        checked = validate(source)
        self.assertEqual(checked["digest"], content_digest(source))
        self.assertEqual(checked, validate(checked))
        checked["change"]["after"]["limit"] = 3
        self.assertEqual(source["change"]["after"]["limit"], 2)
        with self.assertRaisesRegex(HarnessProposalError, "digest"):
            validate(checked)

    def test_each_missing_required_field_is_named(self):
        for field in ("change.kind", "expected_outcome", "affected_components",
                      "held_out_set", "cost_budget_usd", "rollback_plan"):
            source = proposal()
            if field == "change.kind":
                source["change"].pop("kind")
            else:
                source.pop(field)
            with self.subTest(field=field), self.assertRaises(HarnessProposalError) as error:
                validate(source)
            self.assertIn(field, str(error.exception))

    def test_all_missing_fields_are_named_together(self):
        with self.assertRaises(HarnessProposalError) as error:
            validate({})
        for field in ("change.kind", "expected_outcome", "affected_components",
                      "held_out_set", "cost_budget_usd", "rollback_plan"):
            self.assertIn(field, str(error.exception))

    def test_malformed_fields_and_nonfinite_budgets_are_refused(self):
        invalid = {"schema": [None, "other"], "change": [None, {}, {"kind": " "}],
                   "expected_outcome": ["", False], "rollback_plan": [None, " "],
                   "affected_components": [[], "tool_config", [""]],
                   "held_out_set": [[], {}, [{"id": "x", "split": "training"}],
                                    [{"id": "x", "split": "held_out"}] * 2,
                                    [{"split": "held_out"}]],
                   "cost_budget_usd": [None, 0, -1, True, "1", float("nan"), float("inf")]}
        for field, values in invalid.items():
            for value in values:
                source = proposal()
                source[field] = value
                with self.subTest(field=field, value=value), self.assertRaises(HarnessProposalError):
                    validate(source)
        source = proposal()
        source["change"]["after"] = {"limit": float("nan")}
        with self.assertRaisesRegex(HarnessProposalError, "JSON"):
            validate(source)


class EvaluationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT"))
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.root.chmod(0o700)
        self.source = proposal()
        self.authorization = {"kind": "disposable_evaluation",
                              "proposal_digest": validate(self.source)["digest"],
                              "scratch_root": str(self.root)}
        self.workspaces = []

    def engine(self, *, proposal, task, arm, workspace):
        self.assertTrue(workspace.is_dir())
        self.assertEqual(workspace.parent, self.root)
        self.assertEqual(list(workspace.iterdir()), [])
        self.assertEqual(workspace.stat().st_mode & 0o777, 0o700)
        self.workspaces.append(workspace)
        (workspace / "cell-output").write_text(task["id"] + arm)
        return {"passed": True, "cost_usd": 0.1}

    def run_evaluation(self, engine=None):
        return evaluate(self.source, engine or self.engine, authorization=self.authorization)

    def test_both_arms_are_matched_and_all_workspaces_are_removed(self):
        report = self.run_evaluation()
        self.assertEqual(report["stop_reason"], "completed")
        self.assertEqual(report["spend_usd"], 1)
        self.assertEqual(report["unevaluated_tasks"], [])
        self.assertEqual(len(set(self.workspaces)), 10)
        self.assertTrue(all(not path.exists() for path in self.workspaces))
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual([(cell["task_id"], cell["arm"]) for cell in report["cells"]],
                         [(task["id"], arm) for task in self.source["held_out_set"]
                          for arm in ("baseline", "candidate")])
        self.assertEqual(compare(self.source, report)["unchanged"],
                         [task["id"] for task in self.source["held_out_set"]])

    def test_budget_is_checked_before_each_cell_and_partial_tasks_are_reported(self):
        self.source["cost_budget_usd"] = 0.3
        self.authorization["proposal_digest"] = validate(self.source)["digest"]
        report = self.run_evaluation()
        self.assertEqual(len(report["cells"]), 3)
        self.assertEqual(report["spend_usd"], 0.3)
        self.assertEqual(report["cost_budget_usd"], 0.3)
        self.assertEqual(report["stop_reason"], "cost_budget_reached")
        self.assertEqual(report["unevaluated_tasks"], ["improvement", "same", "partial", "absent"])
        self.assertEqual(report["unevaluated_cells"][0],
                         {"task_id": "improvement", "arm": "candidate"})
        self.assertEqual(compare(self.source, report)["unmatched"], report["unevaluated_tasks"])

    def test_last_cell_may_overshoot_but_no_subsequent_cell_starts(self):
        self.source["cost_budget_usd"] = 0.05
        self.authorization["proposal_digest"] = validate(self.source)["digest"]
        report = self.run_evaluation()
        self.assertEqual(len(report["cells"]), 1)
        self.assertEqual(report["spend_usd"], 0.1)

    def test_missing_cost_stops_immediately_and_preserves_known_spend(self):
        for unknown in ({"passed": False}, {"passed": False, "cost_usd": None}):
            engine = Mock(side_effect=[{"passed": True, "cost_usd": 0.2}, unknown])
            report = self.run_evaluation(engine)
            self.assertEqual(engine.call_count, 2)
            self.assertEqual(report["spend_usd"], "unknown")
            self.assertEqual(report["known_spend_usd"], 0.2)
            self.assertEqual(report["stop_reason"], "unknown_cost")
            self.assertEqual(report["unevaluated_tasks"], ["improvement", "same", "partial", "absent"])
            self.assertEqual(list(self.root.iterdir()), [])

    def test_authorization_is_required_and_digest_bound_before_engine_calls(self):
        for authorization in (None, {}, dict(self.authorization, kind="production"),
                              dict(self.authorization, proposal_digest="sha256:other")):
            engine = Mock()
            with self.subTest(authorization=authorization), self.assertRaises(HarnessProposalError):
                evaluate(self.source, engine, authorization=authorization)
            engine.assert_not_called()

    def test_scratch_root_must_be_owned_private_directory(self):
        file = self.root / "file"
        file.touch()
        link = self.root / "link"
        link.symlink_to(self.root, target_is_directory=True)
        for root in (str(file), str(link), str(self.root / "missing"), ".", ""):
            engine = Mock()
            with self.subTest(root=root), self.assertRaises(HarnessProposalError):
                evaluate(self.source, engine, authorization=dict(self.authorization, scratch_root=root))
            engine.assert_not_called()
        for mode in (0o755, 0o770, 0o777, 0o1700):
            self.root.chmod(mode)
            engine = Mock()
            with self.subTest(mode=mode), self.assertRaisesRegex(HarnessProposalError, "0700"):
                self.run_evaluation(engine)
            engine.assert_not_called()
        self.root.chmod(0o700)
        with patch("agentos.harness_proposals.os.getuid", return_value=os.getuid() + 1):
            engine = Mock()
            with self.assertRaisesRegex(HarnessProposalError, "owned"):
                self.run_evaluation(engine)
            engine.assert_not_called()

    def test_engine_exceptions_still_remove_workspace(self):
        def failing(**kwargs):
            self.engine(**kwargs)
            raise RuntimeError("engine failed")
        with self.assertRaisesRegex(RuntimeError, "engine failed"):
            self.run_evaluation(failing)
        self.assertFalse(self.workspaces[0].exists())

    def test_engine_mutation_cannot_change_matching_or_budget(self):
        def mutating(**kwargs):
            result = self.engine(**kwargs)
            kwargs["proposal"]["cost_budget_usd"] = 0
            kwargs["proposal"]["change"]["after"]["limit"] = 99
            kwargs["task"]["id"] = "other"
            return result
        original = deepcopy(self.source)
        report = self.run_evaluation(mutating)
        self.assertEqual(self.source, original)
        self.assertEqual(len(report["cells"]), 10)
        self.assertEqual(report["cells"][0]["task_id"], "regression")

    def test_invalid_engine_measurements_stop_with_cleanup(self):
        for result in ({"passed": "yes", "cost_usd": 0},
                       *({"passed": True, "cost_usd": cost}
                         for cost in (-1, True, "0.1", float("inf"), float("nan")))):
            engine = Mock(return_value=result)
            with self.subTest(result=result), self.assertRaises(HarnessProposalError):
                self.run_evaluation(engine)
            self.assertEqual(engine.call_count, 1)
            self.assertEqual(list(self.root.iterdir()), [])


class ComparisonTest(unittest.TestCase):
    def setUp(self):
        self.source = proposal()
        outcomes = {"regression": (True, False), "improvement": (False, True),
                    "same": (False, False), "partial": (True,)}
        self.results = {"proposal_digest": validate(self.source)["digest"], "cells": [
            {"task_id": task, "arm": arm, "result": {"passed": passed, "cost_usd": 0.1}}
            for task, values in outcomes.items()
            for arm, passed in zip(("baseline", "candidate"), values)]}

    def test_tool_config_comparison_names_regression_and_every_unmatched_task(self):
        report = compare(self.source, self.results)
        self.assertEqual(report["regressed"], ["regression"])
        self.assertEqual(report["improved"], ["improvement"])
        self.assertEqual(report["unchanged"], ["same"])
        self.assertEqual(report["unmatched"], ["partial", "absent"])
        by_task = {item["task_id"]: item for item in report["tasks"]}
        for cell in self.results["cells"]:
            self.assertEqual(by_task[cell["task_id"]][cell["arm"]], cell["result"])
        self.assertIsNone(by_task["partial"]["candidate"])
        self.assertIsNone(by_task["absent"]["baseline"])

    def test_results_bound_to_other_proposal_are_refused(self):
        self.results["proposal_digest"] = "sha256:other"
        with self.assertRaisesRegex(HarnessProposalError, "digest"):
            compare(self.source, self.results)

    def test_duplicate_unexpected_and_malformed_results_are_refused(self):
        for cell in (self.results["cells"][0], {"task_id": "other", "arm": "baseline"},
                     {"task_id": "absent", "arm": "other"},
                     {"task_id": "absent", "arm": "baseline", "result": {}}, None):
            results = deepcopy(self.results)
            results["cells"].append(cell)
            with self.subTest(cell=cell), self.assertRaises(HarnessProposalError):
                compare(self.source, results)


class AdoptionTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT"))
        self.addCleanup(directory.cleanup)
        self.store = Path(directory.name)
        self.store.chmod(0o700)
        self.source = proposal()
        self.digest = validate(self.source)["digest"]
        self.report = compare(self.source, {"proposal_digest": self.digest, "cells": []})
        self.prior = {"tool_limit": 1}
        self.adopt({"tool_limit": 0})
        self.adopt(self.prior)

    def adopt(self, configuration, comparison=None, store=None):
        return adopt(self.source, self.report if comparison is None else comparison,
                     store=self.store if store is None else store, configuration=configuration)

    def files(self):
        return {path.name: path.read_bytes() for path in self.store.iterdir()}

    def test_adoption_keeps_previous_and_one_rollback_restores_it(self):
        result = self.adopt({"tool_limit": 2})
        self.assertEqual(result, {"digest": content_digest({"tool_limit": 2}),
                                  "previous_digest": content_digest(self.prior)})
        current = json.loads((self.store / "current.json").read_text())
        self.assertEqual(current, {"configuration": {"tool_limit": 2},
                                   "digest": result["digest"], "proposal_digest": self.digest})
        self.assertEqual(json.loads((self.store / "previous.json").read_text())["configuration"],
                         self.prior)
        self.assertEqual(rollback(self.store), content_digest(self.prior))
        restored = json.loads((self.store / "current.json").read_text())
        self.assertEqual(restored["configuration"], self.prior)
        self.assertEqual(restored["digest"], content_digest(self.prior))
        self.assertEqual(sorted(self.files()), ["current.json"])

    def test_rollback_with_nothing_to_restore_is_refused_by_name(self):
        rollback(self.store)
        before = self.files()
        with self.assertRaisesRegex(HarnessProposalError, "no previous configuration"):
            rollback(str(self.store))
        self.assertEqual(self.files(), before)

    def test_first_adoption_has_no_previous_configuration(self):
        (self.store / "current.json").unlink()
        result = self.adopt(self.prior)
        self.assertIsNone(result["previous_digest"])
        self.assertEqual(sorted(self.files()), ["current.json"])
        with self.assertRaisesRegex(HarnessProposalError, "no previous configuration"):
            rollback(self.store)

    def test_refused_adoption_leaves_store_unchanged(self):
        before = self.files()
        other = dict(self.report, proposal_digest="sha256:other")
        for comparison in (other, {"proposal_digest": self.digest}, {}, []):
            with self.subTest(comparison=comparison), self.assertRaisesRegex(
                    HarnessProposalError, "proposal_digest"):
                self.adopt({"tool_limit": 3}, comparison=comparison)
            self.assertEqual(self.files(), before)
        for configuration in ([], {"limit": float("nan")}, {"limit": object()}):
            with self.subTest(configuration=configuration), self.assertRaises(HarnessProposalError):
                self.adopt(configuration)
            self.assertEqual(self.files(), before)
        self.source["expected_outcome"] = ""
        with self.assertRaises(HarnessProposalError):
            self.adopt({"tool_limit": 3})
        self.assertEqual(self.files(), before)

    def test_store_must_be_owned_private_directory(self):
        before = self.files()
        file = self.store / "file"
        file.touch()
        link = self.store / "link"
        link.symlink_to(self.store, target_is_directory=True)
        for store in (str(file), str(link), str(self.store / "missing"), ".", "", 7):
            with self.subTest(store=store), self.assertRaisesRegex(HarnessProposalError, "store"):
                self.adopt({"tool_limit": 3}, store=store)
            with self.subTest(store=store), self.assertRaisesRegex(HarnessProposalError, "store"):
                rollback(store)
        file.unlink()
        link.unlink()
        for mode in (0o755, 0o770, 0o777, 0o1700):
            self.store.chmod(mode)
            with self.subTest(mode=mode), self.assertRaisesRegex(HarnessProposalError, "0700"):
                self.adopt({"tool_limit": 3})
            self.store.chmod(0o700)
            self.assertEqual(self.files(), before)
        with patch("agentos.harness_proposals.os.getuid", return_value=os.getuid() + 1):
            with self.assertRaisesRegex(HarnessProposalError, "owned"):
                self.adopt({"tool_limit": 3})
        self.assertEqual(self.files(), before)

    def test_tampered_records_are_refused_without_writes(self):
        record = json.loads((self.store / "previous.json").read_text())
        record["configuration"]["tool_limit"] = 9
        (self.store / "previous.json").write_text(json.dumps(record))
        before = self.files()
        with self.assertRaisesRegex(HarnessProposalError, "previous.json"):
            rollback(self.store)
        self.assertEqual(self.files(), before)
        (self.store / "current.json").write_text("{")
        before = self.files()
        with self.assertRaisesRegex(HarnessProposalError, "current.json"):
            self.adopt({"tool_limit": 3})
        self.assertEqual(self.files(), before)

    def test_failed_write_leaves_store_unchanged(self):
        before = self.files()
        with patch("agentos.harness_proposals.os.replace", side_effect=OSError("disk")):
            with self.assertRaisesRegex(OSError, "disk"):
                self.adopt({"tool_limit": 3})
        self.assertEqual(self.files(), before)


def safety_proposal(*components):
    source = proposal()
    source["affected_components"] = list(components) or ["agentos/runner/sandbox.py", "tool_config"]
    return source


class SafetyProposalTest(NativeCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT"))
        self.addCleanup(directory.cleanup)
        self.store = Path(directory.name)
        self.store.chmod(0o700)
        self.prior = {"tool_limit": 1}
        for configuration in ({"tool_limit": 0}, self.prior):
            self.adopt(proposal(), configuration)
        self.source = safety_proposal()
        self.digest = validate(self.source)["digest"]

    def adopt(self, source, configuration, **gate):
        digest = validate(source)["digest"]
        report = compare(source, {"proposal_digest": digest, "cells": []})
        return adopt(source, report, store=self.store, configuration=configuration, **gate)

    def files(self):
        return {path.name: path.read_bytes() for path in self.store.iterdir()}

    def request(self, source=None, proposer="alice"):
        return request_owner_approval(self.graph, source or self.source, proposer=proposer)

    def answer(self, decision, choice, creator, channel):
        """Write an Answer as any route could, bypassing the service's gate."""
        answer = self.graph.put_node("Answer", {"choice": choice, "approver": creator},
                                     {"creator": creator, "channel": channel})
        self.graph.put_edge(answer.id, decision.id, "answers")

    def adopt_safety(self, decision_id):
        return self.adopt(self.source, {"tool_limit": 2}, graph=self.graph,
                          approval_decision_id=decision_id)

    def test_policy_and_guarded_paths_classify_as_safety_by_name(self):
        for components, expected in (
                (["agentos/policy.py", "tool_config"], ["agentos/policy.py"]),
                (["tool_config", "agentos/runner/sandbox.py"], ["agentos/runner/sandbox.py"]),
                (["./agentos/policy.py"], ["./agentos/policy.py"]),
                (["AGENTS.md", "agentos/web/app.js"], ["AGENTS.md", "agentos/web/app.js"]),
                (["tool_config"], []), (["agentos/harness_proposals.py"], [])):
            with self.subTest(components=components):
                self.assertEqual(safety_components(safety_proposal(*components)), expected)

    def test_owner_approval_decision_is_owner_only_and_bound_to_the_digest(self):
        before = self.files()
        decision = self.request()
        self.assertEqual(self.files(), before, "requesting consent must not adopt configuration")
        self.assertEqual(decision.type, "Decision")
        self.assertEqual(decision.payload["kind"], SAFETY_DECISION_KIND)
        self.assertEqual(list(decision.payload["options"]), ["approve", "reject"])
        self.assertEqual(set(decision.payload["option_effects"]), {"approve", "reject"})
        self.assertIn("separate checked operation", decision.payload["option_effects"]["approve"])
        self.assertIn("cannot authorize adoption", decision.payload["option_effects"]["reject"])
        self.assertEqual(decision.payload["proposal_digest"], self.digest)
        self.assertEqual(decision.payload["proposer"], "alice")
        self.assertEqual(list(decision.payload["safety_components"]),
                         ["agentos/runner/sandbox.py"])
        self.assertIn(SAFETY_DECISION_KIND, brain_trust.OWNER_ONLY_DECISION_KINDS)
        refusal = questions.answer_refusal(SAFETY_DECISION_KIND, None, True)
        self.assertEqual(refusal["code"], questions.REFUSAL_OWNER_CHANNEL)
        for channel in ("browser", "native"):
            self.assertIsNone(questions.answer_refusal(SAFETY_DECISION_KIND, channel, True))
        with self.assertRaisesRegex(brain_trust.MissionGradeError, "owner_channel_required"):
            brain_trust.record_decision_answer(self.graph, decision, "approve", "brian", None)
        with self.assertRaisesRegex(HarnessProposalError, "no safety policy"):
            self.request(proposal())
        with self.assertRaisesRegex(HarnessProposalError, "proposer"):
            self.request(proposer=" ")

    def test_safety_adoption_without_owner_approval_is_refused_without_writes(self):
        before = self.files()
        with self.assertRaisesRegex(HarnessProposalError, "sandbox.py requires owner approval"):
            self.adopt(self.source, {"tool_limit": 2})
        cases = {"no Decision": None, "unknown id": "missing", "unanswered": self.request().id}
        other = self.request(safety_proposal("agentos/policy.py")).id
        cases["another proposal digest"] = other
        plain = self.graph.put_node("Decision", {"kind": "pipeline_recovery",
                                                 "proposal_digest": self.digest},
                                    {"creator": "alice"})
        cases["another Decision kind"] = plain.id
        for label, choice, creator, channel in (
                ("owner rejects", "reject", "brian", "browser"),
                ("machine token approves", "approve", "brian", None),
                ("Brain approves on the browser", "approve", "operator-brain", "browser"),
                ("policy actor approves", "approve", "policy:brain.trust.auto_ratify", "browser"),
                ("proposer approves", "approve", "alice@github", "browser"),
                ("proposer's device approves", "approve", "Alice", "native")):
            decision = self.request()
            self.answer(decision, choice, creator, channel)
            cases[label] = decision.id
        for label, decision_id in cases.items():
            with self.subTest(label), self.assertRaises(HarnessProposalError) as error:
                self.adopt_safety(decision_id)
            self.assertIn("requires owner approval", str(error.exception))
            self.assertEqual(self.files(), before)
        with self.assertRaisesRegex(HarnessProposalError, "owner answered reject"):
            self.adopt_safety(cases["owner rejects"])
        with self.assertRaisesRegex(HarnessProposalError, "mismatch"):
            self.adopt_safety(cases["another proposal digest"])

    def test_any_owner_reject_refuses_even_after_an_approve(self):
        decision = self.request()
        self.answer(decision, "approve", "brian", "browser")
        self.answer(decision, "reject", "brian", "native")
        before = self.files()
        with self.assertRaisesRegex(HarnessProposalError, "owner answered reject"):
            self.adopt_safety(decision.id)
        self.assertEqual(self.files(), before)

    def test_owner_browser_approve_adopts_and_one_rollback_restores_prior(self):
        decision = self.request()
        brain_trust.record_decision_answer(self.graph, decision, "approve", "brian", "browser")
        result = self.adopt_safety(decision.id)
        self.assertEqual(result, {"digest": content_digest({"tool_limit": 2}),
                                  "previous_digest": content_digest(self.prior)})
        current = json.loads((self.store / "current.json").read_text())
        self.assertEqual(current["proposal_digest"], self.digest)
        self.assertEqual(rollback(self.store), content_digest(self.prior))
        self.assertEqual(json.loads((self.store / "current.json").read_text())["digest"],
                         content_digest(self.prior))

    def test_non_safety_proposal_adopts_without_a_decision(self):
        result = self.adopt(proposal(), {"tool_limit": 5})
        self.assertEqual(result["previous_digest"], content_digest(self.prior))


if __name__ == "__main__":
    unittest.main()
