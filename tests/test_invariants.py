"""Fail-closed gate for the nine non-regression invariants.

Three jobs:
1. Hold `agentos/invariants.py` to the real source tree, and prove the verifier
   cannot pass vacuously (mirrors tests/test_threat_model.py's negative style).
2. Hold `docs/INVARIANTS.md` to the registry in both directions.
3. Carry the behavioral positive/negative cases the registry cites for the
   invariants that had no direct unit coverage before: approval base-commit
   binding (INV-002) and the mechanical bounds check (INV-004).
"""

from dataclasses import replace
import unittest

from agentos.deploy import GATE
from agentos.invariants import (
    COUNT, DOC_PATH, INVARIANTS, REPO_ROOT, Invariant, InvariantError,
    parse_document, render_document, verify_registry,
)
from agentos.mission import MissionError, check_approval, mission_digest
from agentos.overseer import assess_envelope, check_live, path_allowed
from agentos.service import CANONICAL_GATE_COMMAND
from agentos import test_impact
from tools.test_gate import discover_modules

CANONICAL_SUITE = ("python3", "tools/release_gate.py", "--focused")


def registry_with(index: int, **changes) -> list[Invariant]:
    """The real registry with one entry perturbed — the anti-vacuity fixture."""
    entries = list(INVARIANTS)
    entries[index] = replace(entries[index], **changes)
    return entries


class RegistryTest(unittest.TestCase):
    def test_registry_resolves_against_the_source_tree(self):
        verify_registry()

    def test_exactly_nine_unique_sequential_ids(self):
        ids = [entry.id for entry in INVARIANTS]
        self.assertEqual(len(ids), COUNT)
        self.assertEqual(len(set(ids)), COUNT)
        self.assertEqual(ids, [f"INV-{n:03d}" for n in range(1, COUNT + 1)])

    def test_every_invariant_declares_both_polarities(self):
        for entry in INVARIANTS:
            with self.subTest(invariant=entry.id):
                self.assertTrue(entry.positive_tests, "no positive test")
                self.assertTrue(entry.negative_tests, "no negative test")


class AntiVacuityTest(unittest.TestCase):
    """The verifier must reject a registry that only looks verified."""

    def test_empty_registry_is_rejected(self):
        with self.assertRaisesRegex(InvariantError, "exactly 10 invariants, found 0"):
            verify_registry([])

    def test_truncated_registry_is_rejected(self):
        with self.assertRaisesRegex(InvariantError, "exactly 10 invariants, found 9"):
            verify_registry(list(INVARIANTS)[:-1])

    def test_extra_invariant_is_rejected(self):
        with self.assertRaisesRegex(InvariantError, "exactly 10 invariants, found 11"):
            verify_registry(list(INVARIANTS) + [INVARIANTS[0]])

    def test_duplicate_ids_are_rejected(self):
        entries = registry_with(1, id="INV-001")
        with self.assertRaisesRegex(InvariantError, r"duplicate invariant ids: \['INV-001'\]"):
            verify_registry(entries)

    def test_out_of_order_ids_are_rejected(self):
        entries = list(INVARIANTS)
        entries[0], entries[1] = entries[1], entries[0]
        with self.assertRaisesRegex(InvariantError, "must be INV-001..INV-010 in order"):
            verify_registry(entries)

    def test_fabricated_component_path_is_rejected(self):
        entries = registry_with(0, components=("agentos/nope.py:thing",))
        with self.assertRaisesRegex(InvariantError, "INV-001: component path does not exist"):
            verify_registry(entries)

    def test_fabricated_component_symbol_is_rejected(self):
        entries = registry_with(0, components=("agentos/mission.py:no_such_symbol_987",))
        with self.assertRaisesRegex(InvariantError, "INV-001: component symbol"):
            verify_registry(entries)

    def test_component_symbol_that_only_occurs_as_text_is_rejected(self):
        # `approval` is not a symbol in mission.py, but the word occurs there
        # inside error-code string literals. A textual check would pass it;
        # structural resolution must not.
        self.assertIn("approval", (REPO_ROOT / "agentos/mission.py").read_text())
        entries = registry_with(0, components=("agentos/mission.py:approval",))
        with self.assertRaisesRegex(InvariantError, "INV-001: component symbol 'approval'"):
            verify_registry(entries)

    def test_method_symbol_must_be_qualified_by_its_class(self):
        # A method is not a module-level symbol: the bare name must not resolve,
        # and the dotted form must.
        entries = registry_with(7, components=("agentos/graph.py:_feed_payload_chain",))
        with self.assertRaisesRegex(InvariantError, "component symbol '_feed_payload_chain'"):
            verify_registry(entries)
        verify_registry(registry_with(
            7, components=("agentos/graph.py:_NodeChainScan._feed_payload_chain",),
        ))

    def test_symbol_nested_under_the_wrong_class_is_rejected(self):
        entries = registry_with(7, components=("agentos/graph.py:Node._feed_payload_chain",))
        with self.assertRaisesRegex(InvariantError, "component symbol 'Node._feed_payload_chain'"):
            verify_registry(entries)

    def test_code_present_only_as_an_identifier_is_rejected(self):
        # `mission_digest` is a real symbol in mission.py, but it is not a code
        # the enforcement path emits, so it must not satisfy the code check.
        entries = registry_with(0, codes=("mission_digest",))
        with self.assertRaisesRegex(InvariantError, "code 'mission_digest'"):
            verify_registry(entries)

    def test_malformed_component_is_rejected(self):
        entries = registry_with(0, components=("agentos/mission.py",))
        with self.assertRaisesRegex(InvariantError, "INV-001: component must be path:symbol"):
            verify_registry(entries)

    def test_fabricated_error_code_is_rejected(self):
        entries = registry_with(0, codes=("approval.no_such_code_987",))
        with self.assertRaisesRegex(InvariantError, "INV-001: code 'approval.no_such_code_987'"):
            verify_registry(entries)

    def test_code_from_an_unrelated_file_is_rejected(self):
        # chain_hash_mismatch is real, but not in INV-001's components.
        entries = registry_with(0, codes=("chain_hash_mismatch",))
        with self.assertRaisesRegex(InvariantError, "does not appear in any of its components"):
            verify_registry(entries)

    def test_code_outside_the_named_symbol_is_rejected(self):
        # The approval code exists elsewhere in mission.py, but this unrelated
        # real symbol does not enforce it. File-wide literal lookup is vacuous.
        entries = registry_with(
            0, components=("agentos/mission.py:mission_engine_mix",),
        )
        with self.assertRaisesRegex(
            InvariantError, "code 'approval.digest_mismatch'",
        ):
            verify_registry(entries)

    def test_fabricated_test_reference_is_rejected(self):
        entries = registry_with(
            0, negative_tests=("tests/test_graph.py::GraphTest.test_no_such_method",),
        )
        with self.assertRaisesRegex(InvariantError, "INV-001: test does not resolve"):
            verify_registry(entries)

    def test_test_reference_to_a_missing_file_is_rejected(self):
        entries = registry_with(
            0, negative_tests=("tests/test_nope.py::NopeTest.test_x",),
        )
        with self.assertRaisesRegex(InvariantError, "INV-001: test file does not exist"):
            verify_registry(entries)

    def test_malformed_test_reference_is_rejected(self):
        entries = registry_with(0, negative_tests=("tests/test_graph.py",))
        with self.assertRaisesRegex(InvariantError, "INV-001: malformed test reference"):
            verify_registry(entries)

    def test_missing_positive_test_is_rejected(self):
        entries = registry_with(0, positive_tests=())
        with self.assertRaisesRegex(InvariantError, "INV-001: declares no positive test"):
            verify_registry(entries)

    def test_missing_negative_test_is_rejected(self):
        entries = registry_with(0, negative_tests=())
        with self.assertRaisesRegex(InvariantError, "INV-001: declares no negative test"):
            verify_registry(entries)

    def test_missing_codes_are_rejected(self):
        entries = registry_with(0, codes=())
        with self.assertRaisesRegex(InvariantError, "INV-001: declares no stable code"):
            verify_registry(entries)

    def test_empty_statement_is_rejected(self):
        entries = registry_with(0, statement="   ")
        with self.assertRaisesRegex(InvariantError, "INV-001: statement must be one"):
            verify_registry(entries)


class DeployGateTest(unittest.TestCase):
    """Focused release policy retains the invariant suite for explicit use."""

    def test_mission_and_prospective_merge_command_is_canonical(self):
        self.assertEqual(CANONICAL_GATE_COMMAND, " ".join(CANONICAL_SUITE))

    def test_release_uses_focused_gate_and_full_suite_remains_available(self):
        self.assertEqual(tuple(GATE), ("tools/release_gate.py",))
        modules = discover_modules()
        self.assertIn("test_invariants", modules)
        self.assertEqual(len(modules), len(set(modules)))


class DocumentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = DOC_PATH.read_text(encoding="utf-8")

    def test_doc_is_exactly_rendered_from_the_registry(self):
        [dependency] = test_impact.generated_document_dependencies(["agentos/invariants.py"])
        self.assertEqual(REPO_ROOT / dependency.document_path, DOC_PATH)
        self.assertEqual(dependency.regeneration_instruction,
                         "regenerate: python3 -m agentos.invariants --write-doc")
        self.assertEqual(
            self.text, render_document(),
            "docs/INVARIANTS.md drifted from agentos/invariants.py — "
            f"{dependency.regeneration_instruction}",
        )

    def test_doc_entries_resolve_on_their_own(self):
        # Parsing the doc back and running the same verifier means a hand-edit
        # naming a bogus path, symbol, code, or test fails here by name.
        verify_registry(parse_document(self.text))

    def test_doc_and_registry_agree_in_both_directions(self):
        self.assertEqual(parse_document(self.text), INVARIANTS)

    def test_doc_missing_a_bullet_is_rejected(self):
        stripped = "\n".join(
            line for line in self.text.splitlines()
            if not line.startswith("- **Negative tests:**")
        )
        with self.assertRaisesRegex(InvariantError, r"INV-001: doc section missing"):
            parse_document(stripped)

    def test_doc_with_no_sections_is_rejected(self):
        with self.assertRaisesRegex(InvariantError, "no invariant sections"):
            parse_document("# nothing here\n")


class ApprovalBindingTest(unittest.TestCase):
    """INV-001 and INV-002, at the one surface that binds approval."""

    BASE = "a" * 40

    def payload(self, base_commit: str = BASE) -> dict:
        return {
            "goal": "do the thing",
            "repository": {"root": "/repo", "base_branch": "main",
                           "base_commit": base_commit},
        }

    def test_matching_digest_and_base_commit_is_accepted(self):
        payload = self.payload()
        check_approval(
            payload,
            approved_digest=mission_digest(payload),
            approved_base_commit=self.BASE,
        )

    def test_digest_mismatch_is_refused(self):
        with self.assertRaises(MissionError) as caught:
            check_approval(
                self.payload(),
                approved_digest="sha256:" + "0" * 64,
                approved_base_commit=self.BASE,
            )
        self.assertEqual(caught.exception.code, "approval.digest_mismatch")

    def test_base_commit_mismatch_is_refused(self):
        # The digest is correct; only the approved base commit differs. This is
        # the case a digest check alone would let through.
        payload = self.payload()
        with self.assertRaises(MissionError) as caught:
            check_approval(
                payload,
                approved_digest=mission_digest(payload),
                approved_base_commit="b" * 40,
            )
        self.assertEqual(caught.exception.code, "approval.base_commit_mismatch")

    def test_changing_the_payload_invalidates_the_digest(self):
        approved = mission_digest(self.payload())
        drifted = self.payload()
        drifted["goal"] = "do a different thing"
        with self.assertRaises(MissionError) as caught:
            check_approval(
                drifted, approved_digest=approved, approved_base_commit=self.BASE,
            )
        self.assertEqual(caught.exception.code, "approval.digest_mismatch")


class PathAllowedTest(unittest.TestCase):
    """INV-004, at the prefix matcher the bounds check is built on."""

    WRITABLE = ["agentos/invariants.py", "docs/", "tests"]

    def test_paths_inside_writable_prefixes_are_allowed(self):
        for candidate in ("agentos/invariants.py", "docs/INVARIANTS.md",
                          "docs/notes/deep/file.md", "tests/test_invariants.py"):
            with self.subTest(path=candidate):
                self.assertTrue(path_allowed(candidate, self.WRITABLE))

    def test_paths_outside_writable_prefixes_are_refused(self):
        for candidate in ("agentos/service.py", "docs.md", "testsuite/x.py",
                          "agentos/invariants.py.bak"):
            with self.subTest(path=candidate):
                self.assertFalse(path_allowed(candidate, self.WRITABLE))

    def test_no_writable_paths_allows_nothing(self):
        self.assertFalse(path_allowed("agentos/invariants.py", []))


class LiveBoundsTest(unittest.TestCase):
    """INV-004, at the deterministic check the poll loop and the gate share."""

    MISSION = {
        "writable_paths": ["agentos/invariants.py", "tests/"],
        "limits": {"max_files": 2, "max_diff_lines": 100},
    }

    def stats(self, files, added=10, removed=5) -> dict:
        return {"files": list(files), "lines_added": added, "lines_removed": removed}

    def test_work_inside_all_bounds_is_ok(self):
        check = check_live(
            mission=self.MISSION,
            stats=self.stats(["agentos/invariants.py", "tests/test_invariants.py"]),
        )
        self.assertTrue(check.ok)
        self.assertFalse(check.hard_violation)
        self.assertEqual(check.reasons, [])

    def test_file_outside_writable_paths_is_a_hard_violation(self):
        check = check_live(
            mission=self.MISSION,
            stats=self.stats(["agentos/service.py"]),
        )
        self.assertFalse(check.ok)
        self.assertTrue(check.hard_violation)
        self.assertEqual(check.reasons, ["writable_paths.violation:agentos/service.py"])

    def test_normal_advisory_and_exact_twice_hard_boundary(self):
        cases = ((100, "normal"), (101, "advisory"),
                 (199, "advisory"), (200, "hard"))
        mission = {"limits": {"max_files": 0, "max_diff_lines": 100}}
        for observed, expected in cases:
            with self.subTest(observed=observed):
                assessment = assess_envelope(
                    mission=mission, stats=self.stats([], added=observed, removed=0),
                )
                self.assertEqual(assessment.band, expected)

        advisory = check_live(
            mission=self.MISSION,
            stats=self.stats(["tests/a.py", "tests/b.py"], added=101, removed=0),
        )
        self.assertFalse(advisory.ok)
        self.assertFalse(advisory.hard_violation)
        self.assertTrue(advisory.reasons[0].startswith("envelope.advisory:"))

    def test_a_hard_violation_and_drift_are_reported_together(self):
        check = check_live(
            mission=self.MISSION,
            stats=self.stats(
                ["agentos/service.py", "tests/a.py", "tests/b.py"], added=200,
            ),
        )
        self.assertTrue(check.hard_violation)
        self.assertEqual(check.reasons[0],
                         "writable_paths.violation:agentos/service.py")
        self.assertTrue(check.reasons[1].startswith("envelope.hard:"))

    def test_absent_limits_disable_only_the_ceilings(self):
        check = check_live(
            mission={"writable_paths": ["tests/"], "limits": {}},
            stats=self.stats(["tests/a.py"] * 50, added=9999),
        )
        self.assertTrue(check.ok)


if __name__ == "__main__":
    unittest.main()
