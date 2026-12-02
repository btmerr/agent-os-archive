"""Hermetic, table-driven proof of the Program readiness projection.

Every expectation is loaded from tests/fixtures/program_reducer/cases.json.
The determinism properties (iteration order, epoch renumbering, inert
facts, input immutability) are asserted against every case in the table,
so a new case extends the proof without new test code.
"""

from copy import deepcopy
import json
from pathlib import Path
import unittest

from agentos.ids import canonical_json
from agentos.program_reducer import (
    AUTHORITY,
    CHANGE_KINDS,
    CHILD_STATES,
    INERT_FACT_KINDS,
    ProgramRefused,
    project_program,
)


CASES = json.loads((
    Path(__file__).parent / "fixtures" / "program_reducer" / "cases.json"
).read_text())


def _case(case_id):
    for case in CASES["cases"]:
        if case["id"] == case_id:
            return case
    raise AssertionError(f"no fixture case named {case_id}")


def _program(case_id):
    return deepcopy(_case(case_id)["program"])


def _states(result):
    return {canonical_json(child["identity"]).strip('"'): child["state"]
            for child in result["children"]}


def _identities(children):
    return [canonical_json(identity).strip('"') for identity in children]


def _kinds(entries):
    return sorted({entry["kind"] for entry in entries})


def _reordered(program):
    """Iteration-order permutations of the same durable facts."""
    for name in ("children", "facts"):
        supplied = program[name]
        for permuted in (list(reversed(supplied)),
                         supplied[1:] + supplied[:1],
                         sorted(supplied, key=canonical_json)):
            variant = deepcopy(program)
            variant[name] = deepcopy(permuted)
            yield variant


def _renumbered(program, scale, shift):
    """An order-preserving epoch renumbering of the same facts."""
    variant = deepcopy(program)
    for fact in variant["facts"]:
        fact["epoch"] = fact.get("epoch", 0) * scale + shift
    return variant


def _without_inert(program):
    variant = deepcopy(program)
    variant["facts"] = [fact for fact in variant["facts"]
                        if fact["kind"] not in INERT_FACT_KINDS]
    return variant


class ProgramProjectionTableTest(unittest.TestCase):
    """Each fixture case, projected exactly as its facts justify."""

    def _assert_each_case(self, check):
        for case in CASES["cases"]:
            with self.subTest(case=case["id"]):
                check(case, project_program(deepcopy(case["program"])))

    def test_every_case_projects_the_declared_child_states(self):
        def check(case, result):
            self.assertEqual(_states(result), case["expect"]["states"])
            for child in result["children"]:
                self.assertIn(child["state"], CHILD_STATES)
                self.assertEqual(child["ready"], child["state"] == "ready")
        self._assert_each_case(check)

    def test_every_case_projects_the_declared_completion(self):
        def check(case, result):
            completion = result["completion"]
            self.assertEqual(completion["complete"], case["expect"]["complete"])
            self.assertEqual(_kinds(completion["gaps"]), case["expect"]["gap_kinds"])
            self.assertFalse(completion["children_all_ended_is_sufficient"])
        self._assert_each_case(check)

    def test_every_case_names_its_absent_and_stale_facts(self):
        def check(case, result):
            self.assertEqual(_kinds(result["visible_failures"]),
                             case["expect"]["failure_kinds"])
        self._assert_each_case(check)

    def test_every_case_reports_the_exact_invalidation_closure(self):
        def check(case, result):
            invalidation = result["invalidation"]
            self.assertEqual(_identities(invalidation["closure"]),
                             case["expect"]["closure"])
            self.assertEqual(_identities(invalidation["invalidated"]),
                             case["expect"]["invalidated"])
            for child in result["children"]:
                named = canonical_json(child["identity"]).strip('"')
                self.assertEqual(child["invalidated"],
                                 named in case["expect"]["invalidated"])
        self._assert_each_case(check)

    def test_every_case_raises_only_the_declared_decisions(self):
        def check(case, result):
            self.assertEqual(_kinds(result["decisions"]),
                             sorted(set(case["expect"]["decisions"])))
            self.assertEqual(len(result["decisions"]),
                             len(case["expect"]["decisions"]))
        self._assert_each_case(check)

    def test_ready_requires_every_asserted_precondition_to_hold(self):
        def check(_, result):
            for child in result["children"]:
                holding = all(status["status"] == "holds"
                              for status in child["preconditions"])
                if not holding:
                    self.assertNotEqual(child["state"], "ready")
                if child["state"] == "ready":
                    self.assertTrue(holding)
                    self.assertEqual(child["blocked_reasons"], [])
                    self.assertEqual(child["pending_reasons"], [])
        self._assert_each_case(check)

    def test_projection_is_identical_across_iteration_orders(self):
        for case in CASES["cases"]:
            with self.subTest(case=case["id"]):
                expected = canonical_json(project_program(deepcopy(case["program"])))
                for variant in _reordered(case["program"]):
                    self.assertEqual(canonical_json(project_program(variant)),
                                     expected)

    def test_projection_is_identical_across_epoch_renumbering(self):
        for case in CASES["cases"]:
            with self.subTest(case=case["id"]):
                expected = canonical_json(project_program(deepcopy(case["program"])))
                for scale, shift in ((1, 97), (5, 3), (11, 0)):
                    renumbered = _renumbered(case["program"], scale, shift)
                    self.assertEqual(canonical_json(project_program(renumbered)),
                                     expected)

    def test_polling_and_narration_never_change_the_projection(self):
        for case in CASES["cases"]:
            with self.subTest(case=case["id"]):
                self.assertEqual(
                    canonical_json(project_program(_without_inert(case["program"]))),
                    canonical_json(project_program(deepcopy(case["program"]))))

    def test_projection_never_mutates_or_deletes_a_durable_fact(self):
        for case in CASES["cases"]:
            with self.subTest(case=case["id"]):
                supplied = deepcopy(case["program"])
                project_program(supplied)
                self.assertEqual(canonical_json(supplied),
                                 canonical_json(case["program"]))

    def test_derived_facts_are_appended_for_every_child_and_the_completion(self):
        def check(_, result):
            child_facts = [fact for fact in result["derived_facts"]
                           if fact["kind"] == "program.child_state"]
            self.assertEqual([fact["child"] for fact in child_facts],
                             [child["identity"] for child in result["children"]])
            self.assertEqual([fact["state"] for fact in child_facts],
                             [child["state"] for child in result["children"]])
            completion = [fact for fact in result["derived_facts"]
                          if fact["kind"] == "program.completion"]
            self.assertEqual(len(completion), 1)
            self.assertEqual(completion[0]["complete"],
                             result["completion"]["complete"])
        self._assert_each_case(check)

    def test_no_projection_claims_authority_over_a_run(self):
        def check(_, result):
            self.assertEqual(result["authority"], AUTHORITY)
            self.assertFalse(result["authority"]["cancels_runs"])
            self.assertTrue(result["authority"]["append_only"])
            for decision in result["decisions"]:
                self.assertEqual(decision["authority"], AUTHORITY)
        self._assert_each_case(check)


class ProgramTableCoverageTest(unittest.TestCase):
    """The table must exercise every state and every change class."""

    def test_every_child_state_is_projected_by_some_case(self):
        projected = {state for case in CASES["cases"]
                     for state in case["expect"]["states"].values()}
        self.assertEqual(sorted(projected), sorted(CHILD_STATES))

    def test_every_change_class_is_exercised(self):
        declared = {fact["change_kind"] for case in CASES["cases"]
                    for fact in case["program"]["facts"]
                    if fact["kind"] == "change"}
        self.assertEqual(sorted(declared), sorted(CHANGE_KINDS))

    def test_every_case_identifier_is_unique(self):
        ids = [case["id"] for case in CASES["cases"] + CASES["refusals"]]
        self.assertEqual(sorted(ids), sorted(set(ids)))


class ProgramProjectionCaseTest(unittest.TestCase):
    """Named consequences that the summary table cannot state."""

    def _child(self, case_id, identity):
        result = project_program(_program(case_id))
        return next(child for child in result["children"]
                    if child["identity"] == identity), result

    def test_a_missing_precondition_fact_is_named_not_assumed(self):
        child, result = self._child("missing_precondition_fact_blocks_never_ready",
                                    "migrate")
        statuses = {status["condition"]: status["status"]
                    for status in child["preconditions"]}
        self.assertEqual(statuses, {"base_pinned": "holds",
                                    "schema_reviewed": "missing"})
        self.assertIn({"child": "migrate", "kind": "missing_precondition_fact",
                       "condition": "schema_reviewed"},
                      result["visible_failures"])

    def test_a_later_condition_fact_supersedes_the_earlier_one(self):
        child, _ = self._child("supersession_uses_the_latest_condition_fact",
                               "contract")
        status = child["preconditions"][0]
        self.assertEqual(status["status"], "unmet")
        self.assertEqual(status["at"], 1)
        supplied = _program("supersession_uses_the_latest_condition_fact")
        self.assertEqual([fact["holds"] for fact in supplied["facts"]],
                         [True, False])

    def test_a_later_epoch_outranks_a_higher_sequence(self):
        child, _ = self._child("epoch_boundary_orders_facts", "gate")
        self.assertEqual(child["preconditions"][0]["status"], "unmet")
        self.assertEqual(child["preconditions"][0]["at"], 1)

    def test_an_invalidated_running_child_keeps_running_and_raises_one_decision(self):
        child, result = self._child(
            "invalidated_running_child_keeps_running_and_raises_decision", "worker")
        self.assertEqual(child["state"], "running")
        self.assertTrue(child["invalidated"])
        self.assertEqual(child["run"]["state"], "RUNNING")
        self.assertEqual(len(result["decisions"]), 1)
        decision = result["decisions"][0]
        self.assertEqual(decision["child"], "worker")
        self.assertEqual(decision["run_id"], "run-worker")
        self.assertEqual(decision["invalidated_at"], child["invalidated_at"])

    def test_a_resumed_run_after_a_restart_is_the_same_run(self):
        child, _ = self._child("recovery_after_restart_keeps_running", "worker")
        self.assertEqual(child["run"],
                         {"run_id": "run-worker", "state": "RUNNING",
                          "resumed": True, "at": 2})

    def test_a_cancelled_run_leaves_no_evidence_behind(self):
        child, _ = self._child("cancelled_run_reprojects_from_preconditions",
                               "worker")
        self.assertEqual(child["run"]["state"], "CANCELLED")
        self.assertEqual(child["state"], "ready")

    def test_a_change_invalidates_the_descendant_closure_and_nothing_else(self):
        result = project_program(
            _program("candidate_replacement_invalidates_exact_closure"))
        change = result["invalidation"]["changes"][0]
        self.assertEqual(change["change_kind"], "candidate")
        self.assertEqual(change["scope"], "child")
        self.assertEqual(change["closure"], ["api", "core"])
        self.assertEqual(change["invalidated"], ["api", "core"])
        derived = {fact["child"]: fact for fact in result["derived_facts"]
                   if fact["kind"] == "program.child_state"}
        self.assertEqual(sorted(child for child, fact in derived.items()
                                if fact["invalidated"]), ["api", "core"])
        self.assertEqual(derived["docs"]["state"], "integrated")

    def test_a_program_scoped_change_invalidates_every_child(self):
        result = project_program(
            _program("base_drift_invalidates_completion_and_every_child"))
        change = result["invalidation"]["changes"][0]
        self.assertEqual((change["change_kind"], change["scope"]), ("base", "program"))
        self.assertEqual(change["closure"], ["api", "core"])
        self.assertFalse(result["completion"]["complete"])

    def test_every_child_ending_is_not_completion(self):
        result = project_program(
            _program("all_children_ended_without_postconditions_is_not_complete"))
        completion = result["completion"]
        self.assertTrue(completion["children_all_ended"])
        self.assertFalse(completion["complete"])
        self.assertEqual(completion["final_proof"],
                         {"proof": "release-proof", "verdict": "pass", "at": 4})
        self.assertEqual(completion["satisfied_postconditions"], [])

    def test_completion_names_every_required_postcondition_and_the_proof(self):
        result = project_program(
            _program("program_completes_with_postconditions_and_final_proof"))
        completion = result["completion"]
        self.assertTrue(completion["complete"])
        self.assertEqual(completion["required_postconditions"],
                         ["program_goal_live", "rollback_rehearsed"])
        self.assertEqual(completion["satisfied_postconditions"],
                         completion["required_postconditions"])
        self.assertEqual(result["visible_failures"], [])

    def test_a_narrated_completion_claim_is_not_a_transition(self):
        program = _program("polling_and_narration_never_advance_state")
        result = project_program(program)
        self.assertEqual(result["children"][0]["state"], "running")
        self.assertFalse(result["completion"]["complete"])
        self.assertEqual([fact["kind"] for fact in program["facts"]
                          if fact["kind"] in INERT_FACT_KINDS],
                         ["poll", "heartbeat", "poll", "narration",
                          "model_narration"])


class ProgramRefusalTest(unittest.TestCase):
    """A Program the reducer cannot read is refused, never guessed."""

    def test_declared_refusals_report_their_exact_code(self):
        for refusal in CASES["refusals"]:
            with self.subTest(case=refusal["id"]):
                with self.assertRaises(ProgramRefused) as raised:
                    project_program(deepcopy(refusal["program"]))
                self.assertEqual(raised.exception.code, refusal["code"])
                self.assertEqual(str(raised.exception),
                                 f"program_reducer.{refusal['code']}")

    def test_a_cycle_names_the_children_it_refuses(self):
        refusal = next(item for item in CASES["refusals"]
                       if item["id"] == "three_child_dependency_cycle")
        with self.assertRaises(ProgramRefused) as raised:
            project_program(deepcopy(refusal["program"]))
        self.assertEqual(sorted(raised.exception.detail["children"]),
                         ["a", "b", "c"])

    def test_a_non_mapping_program_is_refused(self):
        for supplied in (None, [], "prog"):
            with self.subTest(supplied=supplied):
                with self.assertRaises(ProgramRefused) as raised:
                    project_program(supplied)
                self.assertEqual(raised.exception.code, "program_invalid")


if __name__ == "__main__":
    unittest.main()
