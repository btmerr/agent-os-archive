"""The learned-rule registry resolves against the source tree and its doc.

Pure data and AST checks; no service, network, or production state.
"""

from dataclasses import replace
import datetime
import unittest

from agentos import invariants, rule_registry, test_impact
from agentos.rule_registry import RULES, Rule, RuleError


def enforced(**changes) -> Rule:
    base = Rule(
        id="RULE-001", title="A sample rule", rule="A sample rule holds.",
        learned="2026-11-04 sample incident.", stage="readiness", status="enforced",
        owner="planning", action="block",
        enforced_by=("agentos/spec_gate.py:_unconfirmable_criteria",),
        codes=("unconfirmable_criteria",),
        tests=("tests/test_spec_gate.py::UnconfirmableCriteriaTest.test_a_test_impact_plan_criterion_blocks",),
        false_positive_tests=("tests/test_spec_gate.py::UnconfirmableCriteriaTest.test_ordinary_criteria_pass",))
    return replace(base, **changes)


class RegistryTest(unittest.TestCase):
    def test_every_rule_resolves(self):
        rule_registry.verify_registry()

    def test_the_doc_is_rendered_from_the_registry(self):
        [dependency] = test_impact.generated_document_dependencies(["agentos/rule_registry.py"])
        document = rule_registry.REPO_ROOT / dependency.document_path
        self.assertEqual(document, rule_registry.DOC_PATH)
        text = document.read_text(encoding="utf-8")
        self.assertEqual(text, rule_registry.render_document(),
                         dependency.regeneration_instruction)

    def test_the_backlog_is_every_rule_not_fully_enforced_earliest_stage_first(self):
        found = rule_registry.backlog()
        self.assertEqual({rule.id for rule in found},
                         {rule.id for rule in RULES if rule.status in ("partial", "memory")})
        stages = [rule_registry.STAGES.index(rule.stage) for rule in found]
        self.assertEqual(stages, sorted(stages))

    def test_review_dates_are_reminders_not_failures(self):
        late = datetime.date(2099, 1, 1)
        self.assertEqual(len(rule_registry.overdue(late)), len(RULES))
        self.assertEqual(rule_registry.overdue(datetime.date(2026, 1, 1)), ())
        rule_registry.verify_registry()  # an overdue review never fails the check


class RefusalTest(unittest.TestCase):
    def refused(self, rule, message):
        with self.assertRaisesRegex(AssertionError, message):
            rule_registry.verify_registry([rule])

    def test_a_sample_rule_passes(self):
        rule_registry.verify_registry([enforced()])

    def test_a_missing_symbol_is_refused(self):
        self.refused(enforced(enforced_by=("agentos/spec_gate.py:_no_such_check",)), "not defined")

    def test_a_test_that_does_not_resolve_is_refused(self):
        self.refused(enforced(tests=("tests/test_spec_gate.py::UnconfirmableCriteriaTest.test_missing",)),
                     "does not resolve")

    def test_a_missing_proof_is_refused(self):
        self.refused(enforced(tests=(), proofs=("tools/postgres_no_such_proof.py",)), "proof does not exist")

    def test_an_enforced_rule_needs_code_and_a_failing_test(self):
        self.refused(enforced(enforced_by=()), "names the code")
        self.refused(enforced(tests=()), "test or proof")
        self.refused(enforced(gap="still manual"), "mark it partial")

    def test_partial_and_memory_rules_say_what_relies_on_memory(self):
        self.refused(enforced(status="partial"), "relies on memory")
        memory = dict(status="memory", enforced_by=(), tests=(), codes=(), false_positive_tests=())
        self.refused(enforced(status="memory", gap="convert it"), "names no enforcing code")
        self.refused(enforced(**memory), "relies on memory")
        rule_registry.verify_registry([enforced(**memory, gap="convert it")])

    def test_a_retired_rule_names_its_reason_and_leaves_the_backlog(self):
        bare = dict(status="retired", enforced_by=(), tests=(), codes=(), false_positive_tests=())
        self.refused(enforced(**bare), "why it retired")
        retired = enforced(**bare, gap="a later rule removed the harm")
        rule_registry.verify_registry([retired])
        self.assertEqual(rule_registry.backlog([retired]), ())

    def test_shape_errors_are_refused(self):
        self.refused(enforced(stage="someday"), "stage")
        self.refused(enforced(status="hoped"), "status")
        self.refused(enforced(learned="sample incident"), "ISO date")
        self.refused(enforced(review_by="soon"), "not a date")
        self.refused(enforced(rule="no full stop"), "end in")
        self.refused(enforced(title="two\nlines"), "one non-empty line")
        self.refused(enforced(id="RULE-002"), "in order")

    def test_owner_action_and_earliest_stage_are_checked(self):
        self.refused(enforced(owner="nobody"), "owner")
        self.refused(enforced(action="shrug"), "action")
        self.refused(enforced(earliest="release"), "no later than")
        rule_registry.verify_registry([enforced(stage="approval", earliest="readiness")])

    def test_a_repair_says_what_it_repairs_and_a_block_may_say_why_not(self):
        self.refused(enforced(action="repair"), "says what it repairs")
        self.refused(enforced(repair="Rewrites the criterion."), "only a repair rule")
        rule_registry.verify_registry([enforced(repair="None: the planner must restate it.")])
        rule_registry.verify_registry([enforced(action="repair", repair="Rewrites the criterion.")])

    def test_codes_must_appear_in_the_enforcing_code(self):
        self.refused(enforced(codes=("no.such_code",)), "does not appear")
        self.refused(enforced(status="memory", enforced_by=(), tests=(), false_positive_tests=(), gap="x"),
                     "only a rule enforced by runtime code")

    def test_a_rule_that_stops_work_proves_correct_work_passes(self):
        self.refused(enforced(false_positive_tests=()), "correct work passes")
        rule_registry.verify_registry([enforced(action="page", false_positive_tests=())])

    def test_policy_keys_must_be_registered(self):
        self.refused(enforced(policy=("no.such.key",)), "not registered")
        rule_registry.verify_registry([enforced(policy=("deploy.core_release_worker_images",))])


class GapReportTest(unittest.TestCase):
    def test_late_rules_blocks_without_repair_and_uncounted_rules_are_listed(self):
        late = enforced(stage="approval", earliest="readiness")
        quiet = enforced(codes=(), repair="None: it must wait.")
        self.assertEqual(rule_registry.late([late, enforced()]), (late,))
        self.assertEqual(rule_registry.repair_candidates([late, quiet]), (late,))
        self.assertEqual(rule_registry.uncounted([late, quiet]), (quiet,))

    def test_existing_checks_no_rule_explains_are_listed_by_source(self):
        unlinked = rule_registry.unlinked_checks([enforced(codes=("cli_smoke_coverage",))])
        self.assertEqual(set(unlinked), set(rule_registry.CHECK_SOURCES))
        self.assertNotIn("cli_smoke_coverage", unlinked["agentos/spec_gate.py"])
        self.assertIn("unconfirmable_criteria", unlinked["agentos/spec_gate.py"])
        self.assertIn("low_disk", unlinked["agentos/monitor_registry.py"])
        self.assertNotIn("low_disk", rule_registry.unlinked_checks()["agentos/monitor_registry.py"])

    def test_the_reused_resolvers_are_the_invariant_ones(self):
        with self.assertRaises(invariants.InvariantError):
            rule_registry.verify_registry([enforced(enforced_by=("agentos/no_such_module.py:x",))])
        self.assertTrue(issubclass(RuleError, AssertionError))


if __name__ == "__main__":
    unittest.main()
