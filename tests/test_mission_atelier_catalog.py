"""Contract tests for the Mission Atelier Atlas builder.

docs/design/mission-atelier-atlas/build_catalog.py derives its shared Figma
and publication metadata from figma-port-manifest.json's named fields. This
lane proves, in memory, that:

  * current inputs reproduce the exact checked catalog.json and
    atlas-data.generated.js bytes,
  * a canonical manifest metadata change reaches both output
    representations,
  * a missing required metadata field fails validation instead of silently
    defaulting or falling back to a similarly named legacy field, and
  * a current authority page identity assigned to two page names is
    rejected.

Hermetic: stdlib only, no subprocess, no network. build_catalog.build()
accepts an in-memory figma_port dict so mutation tests never touch the
checked figma-port-manifest.json on disk.
"""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
ATLAS_DIR = ROOT / "docs" / "design" / "mission-atelier-atlas"


def load_build_catalog():
    spec = importlib.util.spec_from_file_location(
        "mission_atelier_build_catalog", ATLAS_DIR / "build_catalog.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_manifest() -> dict:
    with (ATLAS_DIR / "figma-port-manifest.json").open(encoding="utf-8") as handle:
        return json.load(handle)


def parse_runtime_payload(runtime_text: str) -> dict:
    prefix = "window.AGENT_OS_ATLAS = "
    start = runtime_text.index(prefix) + len(prefix)
    end = runtime_text.rindex(";\n")
    return json.loads(runtime_text[start:end])


class GeneratedOutputContractTest(unittest.TestCase):
    def setUp(self):
        self.build_catalog = load_build_catalog()
        self.manifest = load_manifest()

    def test_current_inputs_reproduce_checked_catalog_bytes(self):
        catalog_text, _ = self.build_catalog.build(copy.deepcopy(self.manifest))
        checked = (ATLAS_DIR / "catalog.json").read_text(encoding="utf-8")
        self.assertEqual(catalog_text, checked)

    def test_current_inputs_reproduce_checked_runtime_bytes(self):
        _, runtime_text = self.build_catalog.build(copy.deepcopy(self.manifest))
        checked = (ATLAS_DIR / "atlas-data.generated.js").read_text(encoding="utf-8")
        self.assertEqual(runtime_text, checked)

    def test_manifest_metadata_change_propagates_to_both_outputs(self):
        mutated = copy.deepcopy(self.manifest)
        mutated["version"] = "9.9.9"
        mutated["generated_at"] = "2099-01-01"
        mutated["source_of_truth"]["file_key"] = "MUTATEDFILEKEY000000000000"
        mutated["source_of_truth"]["current_authority_pages"]["work"] = "999:1"
        mutated["current_publication"]["status"] = "mutated_status_for_test"

        catalog_text, runtime_text = self.build_catalog.build(mutated)
        catalog = json.loads(catalog_text)
        runtime = parse_runtime_payload(runtime_text)

        self.assertEqual(catalog["version"], "9.9.9")
        self.assertEqual(catalog["generated_at"], "2099-01-01")
        self.assertEqual(catalog["figma"]["current_file_key"], "MUTATEDFILEKEY000000000000")
        self.assertEqual(catalog["figma"]["work_page"], "999:1")
        self.assertEqual(catalog["figma"]["publication_status"], "mutated_status_for_test")

        self.assertEqual(runtime["meta"]["version"], "9.9.9")
        self.assertEqual(runtime["meta"]["generatedAt"], "2099-01-01")
        self.assertEqual(runtime["meta"]["figmaFileKey"], "MUTATEDFILEKEY000000000000")

        checked_catalog = (ATLAS_DIR / "catalog.json").read_text(encoding="utf-8")
        checked_runtime = (ATLAS_DIR / "atlas-data.generated.js").read_text(encoding="utf-8")
        self.assertNotEqual(catalog_text, checked_catalog)
        self.assertNotEqual(runtime_text, checked_runtime)


class MetadataValidationTest(unittest.TestCase):
    def setUp(self):
        self.build_catalog = load_build_catalog()
        self.manifest = load_manifest()

    def test_missing_top_level_field_raises_clear_error(self):
        mutated = copy.deepcopy(self.manifest)
        del mutated["version"]
        with self.assertRaises(ValueError) as ctx:
            self.build_catalog.build(mutated)
        self.assertIn("missing required field", str(ctx.exception))
        self.assertIn("version", str(ctx.exception))

    def test_missing_current_file_key_raises_clear_error(self):
        mutated = copy.deepcopy(self.manifest)
        del mutated["source_of_truth"]["file_key"]
        with self.assertRaises(ValueError) as ctx:
            self.build_catalog.build(mutated)
        self.assertIn("source_of_truth.file_key", str(ctx.exception))

    def test_missing_publication_status_raises_clear_error(self):
        mutated = copy.deepcopy(self.manifest)
        del mutated["current_publication"]["status"]
        with self.assertRaises(ValueError) as ctx:
            self.build_catalog.build(mutated)
        self.assertIn("current_publication.status", str(ctx.exception))

    def test_missing_foreign_proof_url_raises_clear_error(self):
        mutated = copy.deepcopy(self.manifest)
        del mutated["linked_proofs"][0]["figma_file_url"]
        with self.assertRaises(ValueError) as ctx:
            self.build_catalog.build(mutated)
        self.assertIn("linked_proofs[0].figma_file_url", str(ctx.exception))

    def test_missing_current_authority_page_does_not_fall_back_to_legacy_field(self):
        mutated = copy.deepcopy(self.manifest)
        # The legacy field stays present with a distinct value, so a silent
        # fallback would let this pass with "15:3" instead of failing.
        self.assertIn("component_contact_sheet", mutated["source_of_truth"])
        self.assertNotEqual(
            mutated["source_of_truth"]["component_contact_sheet"],
            mutated["source_of_truth"]["current_authority_pages"]["components"],
        )
        del mutated["source_of_truth"]["current_authority_pages"]["components"]

        with self.assertRaises(ValueError) as ctx:
            self.build_catalog.build(mutated)
        self.assertIn(
            "source_of_truth.current_authority_pages.components", str(ctx.exception))

    def test_missing_product_map_page_does_not_fall_back_to_current_authority_pages(self):
        mutated = copy.deepcopy(self.manifest)
        del mutated["source_of_truth"]["product_map_page"]
        with self.assertRaises(ValueError) as ctx:
            self.build_catalog.build(mutated)
        self.assertIn("source_of_truth.product_map_page", str(ctx.exception))

    def test_duplicate_current_authority_page_identity_raises_clear_error(self):
        mutated = copy.deepcopy(self.manifest)
        pages = mutated["source_of_truth"]["current_authority_pages"]
        pages["work"] = pages["canvas"]
        with self.assertRaises(ValueError) as ctx:
            self.build_catalog.build(mutated)
        message = str(ctx.exception)
        self.assertIn("Duplicate", message)
        self.assertIn("work=", message)
        self.assertIn("canvas=", message)


if __name__ == "__main__":
    unittest.main()
