"""The feature registry resolves against the source tree, covers every mapped
module, and renders its doc.

Pure data and file checks; no service, network, or production state.
"""

from dataclasses import replace
import unittest
from unittest import mock

from agentos import feature_registry, test_impact
from agentos.feature_registry import FEATURES, ROADMAP, Feature, RoadmapItem


def sample(**changes) -> Feature:
    base = Feature(id="FEAT-900", title="A sample feature", summary="It does one thing.",
                   owner="architecture", modules=("agentos/rule_registry.py",),
                   tests=("test_rule_registry",), docs=("docs/RULES.md",))
    return replace(base, **changes)


class RegistryTest(unittest.TestCase):
    def test_every_feature_and_roadmap_item_resolves_and_every_module_is_claimed(self):
        feature_registry.verify_registry()

    def test_the_doc_is_rendered_from_the_registry(self):
        [dependency] = test_impact.generated_document_dependencies(["agentos/feature_registry.py"])
        document = feature_registry.REPO_ROOT / dependency.document_path
        self.assertEqual(document, feature_registry.DOC_PATH)
        self.assertEqual(dependency.regeneration_instruction,
                         "regenerate: python3 -m agentos.feature_registry --write-doc")
        text = document.read_text(encoding="utf-8")
        self.assertEqual(text, feature_registry.render_document(),
                         dependency.regeneration_instruction)

    def test_a_new_claimed_module_leaves_the_doc_unchanged(self):
        # Two changes that each add a module must not both have to rewrite the doc.
        more = feature_registry.module_paths() + ("agentos/idea_sample_addition.py",)
        with mock.patch.object(feature_registry, "module_paths", return_value=more):
            self.assertEqual(feature_registry.unclaimed(), ())
            grown = feature_registry.render_document()
        self.assertEqual(grown, feature_registry.render_document())

    def test_every_roadmap_item_points_at_a_real_feature_or_none(self):
        ids = {feature.id for feature in FEATURES}
        for item in ROADMAP:
            with self.subTest(item=item.id):
                self.assertTrue(not item.feature or item.feature in ids)

    def test_the_roadmap_covers_the_whole_2026_09_30_catalog(self):
        ids = {item.id for item in ROADMAP}
        expected = ({f"E{n:02d}" for n in range(1, 31) if n != 0} - {"E00"}) | {
            f"C{n:02d}" for n in range(1, 14)} | {f"PX{n:02d}" for n in range(1, 12)}
        self.assertEqual(ids, expected)


class RefusalTest(unittest.TestCase):
    def refused(self, feature, message):
        with self.assertRaisesRegex(AssertionError, message):
            feature_registry.verify_registry([feature], roadmap=())

    def test_a_sample_feature_passes(self):
        feature_registry.verify_registry([sample()], roadmap=())

    def test_a_pattern_that_matches_nothing_is_refused(self):
        self.refused(sample(modules=("agentos/no_such_module_*.py",)), "matches no file")

    def test_a_missing_test_module_is_refused(self):
        self.refused(sample(tests=("test_no_such_module",)), "test module does not exist")

    def test_a_missing_document_is_refused(self):
        self.refused(sample(docs=("docs/NO_SUCH.md",)), "document does not exist")

    def test_a_runbook_outside_the_runbook_tree_is_refused(self):
        self.refused(sample(runbooks=("docs/RULES.md",)), "runbooks live under docs/runbooks/")

    def test_an_unknown_live_check_is_refused(self):
        self.refused(sample(live_check="no_such_check"), "live check")

    def test_an_unknown_owner_is_refused(self):
        self.refused(sample(owner="nobody"), "owner")

    def test_an_unfinished_roadmap_item_must_say_what_is_missing(self):
        with self.assertRaisesRegex(AssertionError, "says what is missing"):
            feature_registry.verify_registry(
                [sample()], roadmap=(RoadmapItem("E99", "Sample", "partial", "build", "FEAT-900"),))


class CoverageRatchetTest(unittest.TestCase):
    def test_a_new_unclaimed_module_is_refused(self):
        without = tuple(feature for feature in FEATURES if feature.id != "FEAT-017")
        with self.assertRaisesRegex(AssertionError, "agentos/mcp.py"):
            feature_registry.verify_registry(without, baseline=frozenset())

    def test_a_baseline_entry_that_is_now_claimed_must_be_removed(self):
        with self.assertRaisesRegex(AssertionError, "still in UNCLAIMED_BASELINE"):
            feature_registry.verify_registry(FEATURES, baseline=frozenset({"agentos/mcp.py"}))


if __name__ == "__main__":
    unittest.main()
