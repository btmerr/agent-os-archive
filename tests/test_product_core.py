"""Characterizes agentos.product_core - the shared Build-state ladder,
repository serializer, limit parser, error base, and proof-projection
helpers - and mechanically gates work_product/build_product/library_product
against re-implementing any of it locally.

Hermetic: stdlib + agentos imports only, absolute imports throughout.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
import re
import unittest

from agentos import product_core
from agentos import build_product
from agentos import library_product
from agentos import work_product
from agentos import product_copy
from agentos.mission_contract import MISSION_STATES


class VocabularyRegistryTest(unittest.TestCase):
    def assert_codes_exist(self, registry):
        root = Path(__file__).resolve().parents[1]
        contracts = {
            "agentos/mission_contract.py": MISSION_STATES,
            "agentos/product_core.py": product_core.BUILD_STATE_LABELS,
            "agentos/build_product.py": (
                build_product._BLOCKED_COPY.keys() | build_product._RETRY_ACTIONS.keys()),
        }
        for term, entry in registry.items():
            self.assertEqual(term, entry["term"])
            self.assertTrue(entry["backend_concept"])
            self.assertTrue((root / entry["source_file"]).is_file())
            self.assertTrue(entry["machine_codes"], term)
            for source_file, codes in entry["machine_codes"].items():
                source = (root / source_file).read_text(encoding="utf-8")
                for code in codes:
                    context = f"{term}: {source_file}: {code}"
                    if source_file in contracts:
                        self.assertIn(code, contracts[source_file], context)
                    else:
                        self.assertRegex(source, r"(['\"])" + re.escape(code) + r"\1", context)

    def test_every_machine_code_exists_in_its_source_contract(self):
        self.assert_codes_exist(product_copy.VOCABULARY)

    def test_invented_codes_fail_for_each_contract_and_literal_source(self):
        for term, source in (
            ("Approved", "agentos/mission_contract.py"),
            ("Building", "agentos/product_core.py"),
            ("Blocked reason", "agentos/build_product.py"),
            ("Retry Build", "agentos/build_product.py"),
            ("Who pays", "agentos/payment_routes.py"),
        ):
            entry = dict(product_copy.VOCABULARY[term])
            entry["machine_codes"] = {source: ("invented_nonexistent_code",)}
            with self.assertRaises(AssertionError, msg=term):
                self.assert_codes_exist({term: entry})

    def test_registry_covers_all_state_and_recovery_contracts(self):
        for source, expected in (
            ("agentos/mission_contract.py", set(MISSION_STATES)),
            ("agentos/product_core.py", set(product_core.BUILD_STATE_LABELS)),
            ("agentos/build_product.py",
             build_product._BLOCKED_COPY.keys() | build_product._RETRY_ACTIONS.keys()),
        ):
            actual = {code for entry in product_copy.VOCABULARY.values()
                      for code in entry["machine_codes"].get(source, ())}
            self.assertEqual(actual, expected, source)

    def test_raw_mission_copy_has_exactly_one_label_and_detail_per_state(self):
        self.assertEqual(set(product_copy.MISSION_STATE_COPY), set(MISSION_STATES))
        for state, copy in product_copy.MISSION_STATE_COPY.items():
            self.assertIsInstance(copy, tuple, state)
            self.assertEqual(len(copy), 2, state)
            for text in copy:
                self.assertIsInstance(text, str)
                self.assertTrue(text.strip(), state)

    def test_owner_terms_aliases_and_state_copy_have_no_internal_words(self):
        self.assertGreaterEqual(product_copy.FORBIDDEN_INTERNAL_WORDS,
                                {"overseer", "envelope", "gate lane", "ratchet",
                                 "bundle", "graph node"})
        texts = [text for entry in product_copy.VOCABULARY.values()
                 for text in (entry["term"], *entry["aliases"])]
        texts.extend(text for copy in product_copy.MISSION_STATE_COPY.values() for text in copy)
        for text in texts:
            for forbidden in product_copy.FORBIDDEN_INTERNAL_WORDS:
                self.assertNotRegex(text.casefold(), r"\b" + re.escape(forbidden) + r"\b")

    def test_registry_and_all_nested_values_are_read_only(self):
        with self.assertRaises(TypeError):
            product_copy.VOCABULARY["Work"] = {}
        for entry in product_copy.VOCABULARY.values():
            with self.assertRaises(TypeError):
                entry["term"] = "Changed"
            with self.assertRaises(TypeError):
                entry["aliases"] += ("Changed",)
            self.assertIsInstance(entry["aliases"], tuple)
            with self.assertRaises(TypeError):
                entry["machine_codes"]["new.py"] = ("Changed",)
            for codes in entry["machine_codes"].values():
                self.assertIsInstance(codes, tuple)
                with self.assertRaises(TypeError):
                    codes[0] = "Changed"
        with self.assertRaises(TypeError):
            product_copy.MISSION_STATE_COPY["DRAFT"] = ("Changed", "Changed")
        with self.assertRaises(TypeError):
            product_copy.MISSION_STATE_COPY["DRAFT"][0] = "Changed"
        self.assertIsInstance(product_copy.FORBIDDEN_INTERNAL_WORDS, frozenset)

    def test_recover_meanings_are_distinct_and_qualified(self):
        expected = {
            "Resume verification": "agentos work recover",
            "Restore a checkpoint": "agentos recover restore",
            "Replace owner credentials": "agentos auth recover",
        }
        self.assertNotIn("recover", product_copy.VOCABULARY)
        for term, alias in expected.items():
            self.assertIn(alias, product_copy.VOCABULARY[term]["aliases"])
        self.assertEqual(len({product_copy.VOCABULARY[term]["backend_concept"]
                              for term in expected}), 3)


class BuildStateLadderTest(unittest.TestCase):
    """The one Build-state ladder: lifecycle facts + live Decision."""

    OPEN_DECISION = {"decision_id": "D-1", "mission_id": "M-1"}

    def test_six_canonical_states_are_defined_once(self):
        self.assertEqual(len(product_core.PRODUCT_STATES), 6)
        self.assertEqual(set(product_core.PRODUCT_STATES),
                          set(product_core.BUILD_STATE_LABELS))
        self.assertEqual(product_core.PRODUCT_STATES, (
            product_core.BUILDING, product_core.NEEDS_YOU,
            product_core.READY_TO_REVIEW, product_core.FINISHED,
            product_core.COULD_NOT_FINISH, product_core.STOPPED,
        ))

    def test_raw_state_mapping_is_total_without_needs_you(self):
        expected = {
            "SPEC_READY": product_core.BUILDING,
            "APPROVED": product_core.BUILDING,
            "RUNNING": product_core.BUILDING,
            "VERIFYING": product_core.BUILDING,
            "REVIEWING": product_core.BUILDING,
            "WAITING": product_core.BUILDING,
            "DRAFT_READY": product_core.READY_TO_REVIEW,
            "FAILED": product_core.COULD_NOT_FINISH,
            "RECOVERY_REQUIRED": product_core.COULD_NOT_FINISH,
            "CANCELLED": product_core.STOPPED,
        }
        for raw_state, expected_key in expected.items():
            with self.subTest(raw_state=raw_state):
                self.assertEqual(
                    product_core.build_state(raw_state=raw_state),
                    expected_key)

    def test_live_open_decision_outranks_every_unsettled_raw_state(self):
        for raw_state in (
            "SPEC_READY", "APPROVED", "RUNNING", "VERIFYING", "REVIEWING",
            "WAITING", "DRAFT_READY", "FAILED", "RECOVERY_REQUIRED",
        ):
            with self.subTest(raw_state=raw_state):
                self.assertEqual(
                    product_core.build_state(
                        raw_state=raw_state,
                        open_decision=self.OPEN_DECISION),
                    product_core.NEEDS_YOU)

    def test_merged_and_superseded_outcomes_outrank_attention_everywhere(self):
        cases = (
            ({"raw_state": "WAITING", "merged": True},
             product_core.FINISHED),
            ({"raw_state": "MERGED", "displayed_state": "WAITING"},
             product_core.FINISHED),
            ({"raw_state": "WAITING", "displayed_state": "MERGED"},
             product_core.FINISHED),
            ({"raw_state": "CANCELLED", "displayed_state": "WAITING"},
             product_core.STOPPED),
            ({"raw_state": "SUPERSEDED", "displayed_state": "WAITING"},
             product_core.STOPPED),
            ({"raw_state": "WAITING", "displayed_state": "SUPERSEDED"},
             product_core.STOPPED),
        )
        for facts, expected in cases:
            with self.subTest(facts=facts):
                self.assertEqual(product_core.build_state(
                    **facts, open_decision=self.OPEN_DECISION), expected)

    def test_resolver_admits_only_matching_non_superseded_live_decision(self):
        open_decision = self.OPEN_DECISION
        stale = {"decision_id": "D-STALE", "mission_id": "M-OLD"}
        resolved = product_core.resolve_open_decisions(
            [open_decision, stale],
            is_superseded=lambda decision_id: decision_id == "D-STALE",
        )
        self.assertEqual(resolved, {"M-1": open_decision})

        for label, live_set, superseded in (
            ("missing", [], set()),
            ("answered", [], set()),
            ("stale", [stale], set()),
            ("superseded", [open_decision], {"D-1"}),
        ):
            with self.subTest(label=label):
                by_mission = product_core.resolve_open_decisions(
                    live_set,
                    is_superseded=lambda decision_id: (
                        decision_id in superseded),
                )
                self.assertIsNone(by_mission.get("M-1"))
                self.assertEqual(
                    product_core.build_state(
                        raw_state="WAITING",
                        open_decision=by_mission.get("M-1")),
                    product_core.BUILDING,
                )

    def test_legacy_spec_ready_without_live_decision_reports_data_health(self):
        with self.assertWarnsRegex(
                product_core.ProductDataHealthWarning,
                "SPEC_READY has no live open approval Decision"):
            state = product_core.build_state(raw_state="SPEC_READY")
        self.assertEqual(state, product_core.BUILDING)

    def test_unknown_raw_state_is_non_positive_building(self):
        self.assertEqual(
            product_core.build_state(raw_state="SOME_FUTURE_STATE"),
            product_core.BUILDING)
        self.assertEqual(
            product_core.build_state(raw_state=None), product_core.BUILDING)

    def test_labels_are_the_canonical_language(self):
        self.assertEqual(product_core.BUILD_STATE_LABELS, {
            product_core.BUILDING: "Building",
            product_core.NEEDS_YOU: "Needs you",
            product_core.READY_TO_REVIEW: "Ready to review",
            product_core.FINISHED: "Finished",
            product_core.COULD_NOT_FINISH: "Couldn’t finish",
            product_core.STOPPED: "Stopped",
        })


class RepositorySerializerTest(unittest.TestCase):
    """The one repository shape: bounded root/slug, derived slug, None."""

    def test_missing_fields_report_none_not_empty_string(self):
        self.assertEqual(
            product_core.repository(), {"root": None, "slug": None})
        self.assertEqual(
            product_core.repository("", ""), {"root": None, "slug": None})

    def test_slug_is_derived_from_root_when_absent(self):
        self.assertEqual(
            product_core.repository("/repos/widget"),
            {"root": "/repos/widget", "slug": "widget"})
        self.assertEqual(
            product_core.repository("/repos/widget/"),
            {"root": "/repos/widget/", "slug": "widget"})

    def test_explicit_slug_is_kept_verbatim(self):
        self.assertEqual(
            product_core.repository("/repos/widget", "acme/widget"),
            {"root": "/repos/widget", "slug": "acme/widget"})

    def test_root_and_slug_are_bounded(self):
        result = product_core.repository("/" + "r" * 2000, "s" * 2000)
        self.assertEqual(len(result["root"]), 1000)
        self.assertEqual(len(result["slug"]), 240)


class ParseLimitTest(unittest.TestCase):
    def test_default_and_maximum_match_every_product_surface(self):
        self.assertEqual(
            product_core.parse_limit(
                None, error=product_core.ProductError, code="x"), 50)
        self.assertEqual(
            product_core.parse_limit(
                "", error=product_core.ProductError, code="x"), 50)
        self.assertEqual(
            product_core.parse_limit(
                "100", error=product_core.ProductError, code="x"), 100)

    def test_out_of_bounds_and_non_numeric_raise_the_given_error(self):
        for value in (0, 101, "not-a-number"):
            with self.subTest(value=value):
                with self.assertRaises(product_core.ProductError) as raised:
                    product_core.parse_limit(
                        value, error=product_core.ProductError, code="x.limit_invalid")
                self.assertEqual(raised.exception.code, "x.limit_invalid")

    def test_default_and_maximum_are_overridable(self):
        self.assertEqual(
            product_core.parse_limit(
                None, error=product_core.ProductError, code="x",
                default=5, maximum=10), 5)
        with self.assertRaises(product_core.ProductError):
            product_core.parse_limit(
                11, error=product_core.ProductError, code="x", maximum=10)


class ProductErrorTest(unittest.TestCase):
    def test_carries_code_and_detail(self):
        error = product_core.ProductError("x.not_found", {"a": 1})
        self.assertEqual(error.code, "x.not_found")
        self.assertEqual(error.detail, {"a": 1})
        self.assertIn("x.not_found", str(error))

    def test_is_a_value_error(self):
        self.assertTrue(issubclass(product_core.ProductError, ValueError))


class ClaimProjectionTest(unittest.TestCase):
    def test_claim_status_defaults_unknown_and_missing_to_not_recorded(self):
        claims = {
            "merged": {"status": "confirmed"},
            "deployed": {"status": "some_future_status"},
        }
        self.assertEqual(
            product_core.claim_status(claims, "merged"), "confirmed")
        self.assertEqual(
            product_core.claim_status(claims, "deployed"), "not_recorded")
        self.assertEqual(
            product_core.claim_status(claims, "missing"), "not_recorded")
        self.assertEqual(
            product_core.claim_status(None, "merged"), "not_recorded")

    def test_claim_levels_projects_key_label_status_rows(self):
        claims = {"merged": {"status": "confirmed"}}
        levels = product_core.claim_levels(
            claims, (("merged", "Merged", "merged"),
                     ("deployed", "Deployed", "deployed")))
        self.assertEqual(levels, [
            {"key": "merged", "label": "Merged", "status": "confirmed"},
            {"key": "deployed", "label": "Deployed", "status": "not_recorded"},
        ])


class ParityGateTest(unittest.TestCase):
    """Mechanically fails if a product module re-implements shared core
    logic locally instead of calling into product_core."""

    def test_error_classes_derive_from_the_one_shared_base_without_override(self):
        for cls in (
            work_product.WorkProductError,
            build_product.BuildProductError,
            library_product.LibraryProductError,
        ):
            with self.subTest(cls=cls.__name__):
                self.assertTrue(issubclass(cls, product_core.ProductError))
                self.assertIsNot(cls, product_core.ProductError)
                self.assertIs(
                    cls.__init__, product_core.ProductError.__init__,
                    f"{cls.__name__} must not re-implement __init__")

    def test_parse_limit_is_not_locally_reimplemented(self):
        for owner, method in (
            (work_product.WorkProduct, work_product.WorkProduct.parse_limit),
            (build_product.BuildProduct, build_product.BuildProduct.parse_limit),
            (library_product.LibraryProduct, library_product.LibraryProduct.parse_limit),
        ):
            source = inspect.getsource(method)
            with self.subTest(owner=owner.__name__):
                self.assertIn("product_core.parse_limit(", source)
                self.assertNotIn("int(value)", source)

    def test_repository_serializer_is_not_locally_reimplemented(self):
        for module, fn in (
            (work_product, work_product._repository),
            (build_product, build_product._repository),
            (library_product, library_product._repository),
        ):
            source = inspect.getsource(fn)
            with self.subTest(module=module.__name__):
                self.assertIn("product_core.repository(", source)
                self.assertNotIn("rstrip", source)

    def test_ladder_is_not_locally_reimplemented(self):
        work_source = inspect.getsource(work_product._build_status)
        build_source = inspect.getsource(build_product.product_state)
        self.assertIn("product_core.build_state(", work_source)
        self.assertIn("product_core.build_state(", build_source)
        for source in (work_source, build_source):
            self.assertNotIn("SUPERSEDED", source)
            self.assertNotIn("workflow.CANCELLED", source)
            self.assertNotIn("DRAFT_READY", source)

    def test_live_open_decisions_use_the_one_shared_resolver(self):
        work_source = inspect.getsource(
            work_product.WorkProduct._resolved_open_decisions)
        build_source = inspect.getsource(build_product._resolved_decisions)
        for source in (work_source, build_source):
            self.assertIn("product_core.resolve_open_decisions(", source)
            self.assertIn('edge_type="supersedes"', source)

    def test_build_product_labels_are_sourced_from_the_shared_table(self):
        source = inspect.getsource(build_product)
        self.assertIn("product_core.BUILD_STATE_LABELS[product_core.BUILDING]",
                       source)

    def test_claim_status_is_not_locally_reimplemented(self):
        build_source = inspect.getsource(build_product._claim_status)
        library_source = inspect.getsource(library_product._proof)
        self.assertIn("product_core.claim_status(", build_source)
        self.assertNotIn("not_applicable", build_source)
        self.assertIn("product_core.claim_levels(", library_source)

    def test_product_core_never_imports_the_product_modules_or_service(self):
        tree = ast.parse(inspect.getsource(product_core))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
        forbidden = {
            "work_product", "build_product", "library_product", "service",
        }
        self.assertEqual(imported & forbidden, set())


if __name__ == "__main__":
    unittest.main()
