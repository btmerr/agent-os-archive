"""Disposable Git fixtures prove the partial lookup's bindings and read-only behavior.

No live catalog freshness assertion belongs here. Git writes occur only while
constructing temporary fixtures; inspection uses ls-files and never runs proof
commands or imports fixture Python. This test file is outside the pilot slice.
"""

from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agentos.feature_registry import Feature
from tools import file_purpose as lookup


class FilePurposeTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.directory / "repo"
        self.root.mkdir()
        self.git("init", "--quiet")
        self.write("agentos/sample.py", "raise RuntimeError('must never import fixture source')\n")
        self.write("tools/report.py", "# Report fixture\n")
        self.write("tests/test_sample.py", "raise RuntimeError('must never run referenced proof')\n")
        self.write("docs/proof.md", "Reviewed evidence.\n")
        self.write("outside-slice.txt", "Tracked but not selected.\n")
        self.modules = [{"path": "agentos/sample.py", "purpose": "Read one fixture report.",
                         "domain_owner": "analytics", "focused_test_modules": ["test_sample"]},
                        {"path": "agentos/unrelated.py", "purpose": "Unrelated meaning.",
                         "domain_owner": "storage", "focused_test_modules": []}]
        self.write_modules()
        self.features = (Feature(id="FEAT-900", title="Fixture reports", summary="Read reports.",
                                 owner="analytics", modules=("agentos/sample.py",)),
                         Feature(id="FEAT-901", title="Fixture operations", summary="Inspect reports.",
                                 owner="operations", modules=("agentos/other.py",)))
        mapped = dict(path="agentos/sample.py", kind="module", lifecycle="active library",
                      meaning_source="architecture_modules", supporting_role="Read the fixture report.",
                      supporting_features=[], relationships=[dict(type="uses", path="docs/proof.md", note="Context.")],
                      evidence=[dict(path=lookup.MODULES, symbol="modules[path=agentos/sample.py]", note="Meaning authority."),
                                dict(path="docs/proof.md", symbol="document", note="Reviewed evidence.")],
                      limits=["Fixture proof is not live proof."])
        other = dict(path="tools/report.py", kind="tool", lifecycle="active command",
                     meaning_source="catalog", purpose="Inspect a fixture report.", owner="operations",
                     proofs=["test_sample"], supporting_role="Offer an operator entry point.",
                     supporting_features=["FEAT-901"], relationships=[],
                     evidence=[dict(path="docs/proof.md", symbol="document", note="Reviewed evidence.")],
                     limits=["No live effects."])
        self.catalog = dict(schema=lookup.SCHEMA, reviewed_base_commit="a" * 40,
                            scope_note="Two selected fixture files, not complete coverage.", records=[mapped, other])
        for record in self.catalog["records"]:
            meaning = ({"purpose": self.modules[0]["purpose"], "owner": self.modules[0]["domain_owner"],
                        "proofs": self.modules[0]["focused_test_modules"]}
                       if record["meaning_source"] == "architecture_modules" else
                       {key: record[key] for key in ("purpose", "owner", "proofs")})
            record["review"] = dict(content_sha256=self.sha(record["path"]),
                                    meaning_sha256=lookup.meaning_sha256(meaning),
                                    evidence_sha256={"docs/proof.md": self.sha("docs/proof.md")})
        self.save()
        self.git("add", ".")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True, text=True, timeout=10)

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def sha(self, path):
        return hashlib.sha256((self.root / path).read_bytes()).hexdigest()

    def write_modules(self):
        self.write(lookup.MODULES, json.dumps({"schema": "agentos-architecture-modules.v1", "modules": self.modules}))

    def save(self):
        self.write(lookup.CATALOG, json.dumps(self.catalog))

    def inspect(self, paths=None, **kwargs):
        return lookup.inspect(self.root, paths, features=kwargs.pop("features", self.features), **kwargs)

    def codes(self, row):
        return {reason["code"] for reason in row["reasons"]}

    def assert_record_error(self, path, detail):
        result = self.inspect([path])
        self.assertEqual(result["records"][0]["status"], "unavailable")
        self.assertTrue(any(detail in item["detail"] for item in result["catalog_diagnostics"]), result)

    def cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = lookup.main(list(args), root=self.root, features=self.features)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_current_resolves_canonical_meaning_and_feature_labels(self):
        result = self.inspect()
        self.assertEqual(result["scope"], "partial")
        self.assertEqual(result["selected_count"], 2)
        module, tool = result["records"]
        self.assertEqual((module["status"], tool["status"]), ("current", "current"))
        self.assertEqual(module["meaning"], {"purpose": "Read one fixture report.", "owner": "analytics",
                                              "proofs": ["test_sample"]})
        self.assertEqual(module["meaning_source"]["path"], lookup.MODULES)
        self.assertEqual(module["features"][0]["title"], "Fixture reports")
        self.assertEqual(module["features"][0]["relationships"][0]["type"], "registry_modules")
        self.assertEqual(tool["features"][0]["relationships"][0]["type"], "catalog_supporting_feature")
        self.assertIn(lookup.CATALOG, tool["features"][0]["relationships"][0]["source"])
        renamed = (replace(self.features[0], title="Renamed feature", owner="architecture"), self.features[1])
        current = self.inspect(["agentos/sample.py"], features=renamed)["records"][0]
        self.assertEqual(current["features"][0]["title"], "Renamed feature")
        self.assertEqual(current["features"][0]["owner"], "architecture")

    def indexed_fixture(self):
        parent = str(Path(lookup.INDEX).parent)
        for name, record in zip(("first.json", "second.json"), self.catalog["records"]):
            self.write(f"{parent}/{name}", json.dumps({**self.catalog, "records": [record]}))
        inventory = {"schema": "agentos.file-audit-inventory.v1", "lookup_mode": "indexed", "baseline_commit": "a" * 40,
                     "files": [{"path": "agentos/sample.py", "review_catalog": "first.json"},
                               {"path": "tools/report.py", "review_catalog": "second.json"}],
                     "metadata_purposes": {lookup.INDEX: "Index the reviewed fixture purpose shards."}}
        self.write(lookup.INDEX, json.dumps(inventory))
        self.git("add", ".")
        return parent

    def test_default_index_resolves_shards_and_declares_its_own_purpose_without_self_hash_claim(self):
        parent = self.indexed_fixture()
        result = self.inspect(["tools/report.py", lookup.INDEX])
        self.assertEqual(result["scope"], "indexed")
        self.assertEqual([row["status"] for row in result["records"]], ["current", "declared"])
        self.assertEqual(result["records"][0]["meaning_source"]["path"], f"{parent}/second.json")
        self.assertNotIn("expected_sha256", result["records"][1]["bindings"]["observation"])
        explicit = self.inspect(catalog_path=lookup.CATALOG)
        self.assertEqual(explicit["scope"], "partial")

    def test_broken_shard_keeps_other_indexed_records_available(self):
        parent = self.indexed_fixture()
        self.write(f"{parent}/first.json", "not JSON")
        result = self.inspect(["tools/report.py"])
        self.assertEqual(result["records"][0]["status"], "current")
        self.assertEqual(result["catalog_diagnostics"][0]["code"], "catalog_unavailable")

    def test_one_file_query_does_not_emit_the_whole_catalog_inventory(self):
        parent = self.indexed_fixture()
        result = self.inspect(["tools/report.py"])
        self.assertEqual(result["selected_paths"], ["tools/report.py"])
        self.assertEqual((result["selected_count"], result["catalog_count"]), (1, 3))
        self.assertEqual(result["reviewed_catalogs"], [{"path": f"{parent}/second.json", "commit": "a" * 40}])

    def test_historical_inventory_does_not_silently_replace_the_active_pilot(self):
        parent = self.indexed_fixture()
        data = json.loads((self.root / lookup.INDEX).read_text())
        data.pop("lookup_mode")
        self.write(lookup.INDEX, json.dumps(data))
        self.write(f"{parent}/first.json", "not a readable shard")
        result = self.inspect(["agentos/sample.py"])
        self.assertEqual((result["scope"], result["records"][0]["status"]), ("partial", "current"))

    def test_full_index_check_names_uncovered_tracked_files_without_a_blocking_exit(self):
        self.indexed_fixture()
        code, output, _ = self.cli("--check", "--json")
        result = json.loads(output)
        self.assertEqual(code, 0)
        self.assertGreater(result["uncovered_count"], 0)
        self.assertIn("outside-slice.txt", result["uncovered_paths"])
        focused = self.inspect(["tools/report.py"])
        self.assertEqual(focused["uncovered_paths"], [])
        self.assertGreater(focused["uncovered_count"], 0)

    def test_only_the_exact_instruction_alias_is_accepted_as_metadata(self):
        self.indexed_fixture()
        self.write("AGENTS.md", "Fixture instructions.\n")
        alias = self.root / "CLAUDE.md"
        alias.symlink_to("AGENTS.md")
        data = json.loads((self.root / lookup.INDEX).read_text())
        data["metadata_purposes"]["CLAUDE.md"] = "Link to the repository instructions."
        self.write(lookup.INDEX, json.dumps(data))
        self.git("add", ".")
        self.assertEqual(self.inspect(["CLAUDE.md"])["records"][0]["status"], "alias")
        (self.root / "AGENTS.md").unlink()
        self.assertEqual(self.inspect(["CLAUDE.md"])["records"][0]["status"], "unavailable")
        self.write("AGENTS.md", "Restored fixture instructions.\n")
        alias.unlink()
        alias.write_text("This is not the declared alias.")
        self.assertEqual(self.inspect(["CLAUDE.md"])["records"][0]["status"], "unavailable")
        alias.unlink()
        alias.symlink_to("outside-slice.txt")
        self.assertEqual(self.inspect(["CLAUDE.md"])["records"][0]["status"], "unavailable")
        data["metadata_purposes"]["agentos/sample.py"] = "Attempt to bypass its reviewed binding."
        self.write(lookup.INDEX, json.dumps(data))
        with self.assertRaises(lookup.CatalogError):
            self.inspect()

    def test_nonobject_index_returns_the_structured_cli_error(self):
        self.write(lookup.INDEX, "[]")
        code, output, _ = self.cli("--list", "--json")
        self.assertEqual(code, 2)
        self.assertIn("inventory schema", json.loads(output)["error"])

    def test_index_rejects_catalog_traversal_and_duplicate_records(self):
        parent = self.indexed_fixture()
        self.write(f"{parent}/second.json", json.dumps({**self.catalog, "records": [self.catalog["records"][0]]}))
        result = self.inspect(["agentos/sample.py"])
        self.assertEqual(result["records"][0]["status"], "unavailable")
        data = json.loads((self.root / lookup.INDEX).read_text())
        data["files"][0]["review_catalog"] = "../outside.json"
        self.write(lookup.INDEX, json.dumps(data))
        with self.assertRaises(lookup.CatalogError):
            self.inspect()

    def test_existing_feature_test_doc_and_runbook_edges_keep_registry_provenance(self):
        record = {"path": "tests/test_sample.py", "supporting_features": ["FEAT-901"]}
        feature = replace(self.features[0], tests=("test_sample",))
        rows = lookup._feature_links(record, (feature, self.features[1]), "diagnostic.json")
        self.assertEqual(rows[0]["relationships"], [{"type": "registry_tests",
                         "source": "agentos/feature_registry.py:FEATURES[FEAT-900].tests"}])
        self.assertEqual(rows[1]["relationships"][0]["type"], "catalog_supporting_feature")
        self.assertIn("diagnostic.json", rows[1]["relationships"][0]["source"])
        feature = replace(feature, docs=("docs/proof.md",), runbooks=("docs/proof.md",))
        record = {"path": "docs/proof.md", "supporting_features": []}
        links = lookup._feature_links(record, (feature,), lookup.CATALOG)[0]["relationships"]
        self.assertEqual({link["type"] for link in links}, {"registry_docs", "registry_runbooks"})

    def test_mapped_catalog_must_not_duplicate_meaning(self):
        self.catalog["records"][0]["purpose"] = "Copied meaning."
        self.save()
        self.assert_record_error("agentos/sample.py", "expected fields")

    def test_mapped_file_cannot_claim_catalog_meaning(self):
        record = self.catalog["records"][0]
        record.update(meaning_source="catalog", purpose="Copy.", owner="analytics", proofs=[])
        record["evidence"] = []
        record["review"]["evidence_sha256"] = {}
        self.save()
        self.assert_record_error("agentos/sample.py", "mapped modules must resolve")

    def test_source_drift_is_reported_without_running_anything(self):
        self.write("agentos/sample.py", "raise RuntimeError('changed but never imported')\n")
        row = self.inspect(["agentos/sample.py"])["records"][0]
        self.assertEqual(row["status"], "stale")
        self.assertEqual(self.codes(row), {"source_changed"})
        self.assertEqual(row["meaning"]["purpose"], "Read one fixture report.")

    def test_evidence_drift_and_cache_are_scoped_to_one_inspection(self):
        original = lookup.hashlib.file_digest
        with mock.patch.object(lookup.hashlib, "file_digest", wraps=original) as digest:
            self.inspect()
        paths = [Path(call.args[0].name).relative_to(self.root).as_posix() for call in digest.call_args_list]
        self.assertEqual(paths.count("docs/proof.md"), 1)
        self.write("docs/proof.md", "Evidence changed.\n")
        rows = self.inspect()["records"]
        self.assertTrue(all("evidence_changed" in self.codes(row) for row in rows))

    def test_selected_meaning_drift_does_not_hash_the_entire_registry(self):
        self.modules[0]["domain_owner"] = "storage"
        self.write_modules()
        row = self.inspect(["agentos/sample.py"])["records"][0]
        self.assertEqual(row["status"], "stale")
        self.assertEqual(self.codes(row), {"meaning_changed"})
        self.assertEqual(row["meaning"]["owner"], "storage")

    def test_unrelated_module_change_does_not_stale_selected_record(self):
        self.modules[1]["purpose"] = "Changed unrelated module."
        self.write_modules()
        self.assertEqual(self.inspect(["agentos/sample.py"])["records"][0]["status"], "current")

    def test_meaning_fingerprint_sorts_proofs(self):
        left = {"purpose": "Read.", "owner": "storage", "proofs": ["test_z", "test_a"]}
        right = {**left, "proofs": ["test_a", "test_z"]}
        expected = hashlib.sha256(json.dumps(right, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(lookup.meaning_sha256(left), expected)

    def test_missing_source_and_missing_reference_are_explicit(self):
        (self.root / "agentos/sample.py").unlink()
        (self.root / "tests/test_sample.py").unlink()
        row = self.inspect(["agentos/sample.py"])["records"][0]
        self.assertEqual(row["status"], "unavailable")
        self.assertIn("source_missing", self.codes(row))
        self.assertIn("reference_missing", self.codes(row))

    def test_untracked_and_nonregular_sources_are_explicit(self):
        self.git("rm", "--cached", "--quiet", "tools/report.py")
        row = self.inspect(["tools/report.py"])["records"][0]
        self.assertIn("source_untracked", self.codes(row))
        (self.root / "tools/report.py").unlink()
        (self.root / "tools/report.py").mkdir()
        row = self.inspect(["tools/report.py"])["records"][0]
        self.assertIn("source_nonregular", self.codes(row))

    def test_symlink_source_and_parent_are_not_followed(self):
        outside = self.directory / "private.txt"
        outside.write_text("Must not read this target.\n")
        source = self.root / "tools/report.py"
        source.unlink()
        source.symlink_to(outside)
        row = self.inspect(["tools/report.py"])["records"][0]
        self.assertIn("source_symlink", self.codes(row))
        self.assertIsNone(row["bindings"]["source"]["sha256"])
        source.unlink()
        (self.root / "tools").rmdir()
        (self.root / "tools").symlink_to(self.directory, target_is_directory=True)
        row = self.inspect(["tools/report.py"])["records"][0]
        self.assertIn("source_symlink", self.codes(row))

    def test_record_and_reference_path_escape_are_rejected(self):
        for field, bad in (("path", "../private.txt"), ("path", "/tmp/private.txt"),
                           ("path", "tools/./report.py"), ("path", "tools\\report.py"),
                           ("evidence", "../private.txt")):
            with self.subTest(field=field, bad=bad):
                saved = json.loads(json.dumps(self.catalog))
                if field == "path":
                    self.catalog["records"][0]["path"] = bad
                else:
                    self.catalog["records"][0]["evidence"][0]["path"] = bad
                self.save()
                result = self.inspect(["tools/report.py"])
                self.assertEqual(result["records"][0]["status"], "current")
                self.assertTrue(any("repository-relative" in item["detail"]
                                    for item in result["catalog_diagnostics"]))
                self.catalog = saved
        with self.assertRaisesRegex(lookup.CatalogError, "repository-relative"):
            self.inspect(["../private.txt"])

    def test_catalog_symlink_is_rejected(self):
        link = self.directory / "catalog-link.json"
        link.symlink_to(self.root / lookup.CATALOG)
        with self.assertRaisesRegex(lookup.CatalogError, "symlink"):
            self.inspect(catalog_path=link)

    def test_out_of_scope_does_not_claim_repository_absence(self):
        result = self.inspect(["outside-slice.txt", "does-not-exist.py"])
        self.assertEqual([row["status"] for row in result["records"]], ["out_of_scope"] * 2)
        for row in result["records"]:
            self.assertEqual(self.codes(row), {"not_selected"})
            self.assertIn("existence is not assessed", row["reasons"][0]["detail"])

    def test_top_level_schema_and_unknown_fields_are_fatal(self):
        for mutation, message in ((lambda: self.catalog.update(schema="other.v1"), "unsupported schema"),
                                  (lambda: self.catalog.update(status="complete"), "expected fields")):
            with self.subTest(message=message):
                saved = json.loads(json.dumps(self.catalog))
                mutation()
                self.save()
                with self.assertRaisesRegex(lookup.CatalogError, message):
                    self.inspect()
                self.catalog = saved

    def test_unknown_features_and_unbound_evidence_are_rejected(self):
        self.catalog["records"][1]["supporting_features"] = ["FEAT-999"]
        self.save()
        self.assert_record_error("tools/report.py", "unknown supporting features")
        self.catalog["records"][1]["supporting_features"] = []
        self.catalog["records"][1]["review"]["evidence_sha256"] = {}
        self.save()
        self.assert_record_error("tools/report.py", "bind every evidence")

    def test_bad_unrelated_records_do_not_hide_valid_lookup(self):
        baseline = json.loads(json.dumps(self.catalog))
        for defect in ("duplicate", "unsupported_kind", "unknown_feature", "conflicting_authority", "malformed"):
            with self.subTest(defect=defect):
                self.catalog = json.loads(json.dumps(baseline))
                self.modules = self.modules[:2]
                bad = self.catalog["records"][1]
                if defect == "duplicate":
                    self.catalog["records"].append(json.loads(json.dumps(bad)))
                elif defect == "unsupported_kind":
                    bad["kind"] = "unsupported"
                elif defect == "unknown_feature":
                    bad["supporting_features"] = ["FEAT-999"]
                elif defect == "conflicting_authority":
                    self.modules.append({"path": "tools/report.py", "purpose": "Canonical meaning.",
                                         "domain_owner": "analytics", "focused_test_modules": []})
                else:
                    del bad["review"]
                self.save()
                self.write_modules()
                code, output, error = self.cli("agentos/sample.py", "--json")
                result = json.loads(output)
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(result["records"][0]["status"], "current")
                self.assertTrue(result["catalog_diagnostics"])
                bad_row = self.inspect(["tools/report.py"])["records"][0]
                self.assertEqual(bad_row["status"], "unavailable")
                self.assertNotIn("meaning", bad_row)
                if defect == "duplicate":
                    self.assertIn("duplicate_record", self.codes(bad_row))
                code, output, _ = self.cli("agentos/sample.py")
                self.assertEqual(code, 0)
                self.assertIn("Catalog diagnostics:", output)
                self.assertIn("tools/report.py", output)

    def test_malformed_row_without_valid_path_is_diagnosed_alongside_valid_rows(self):
        self.catalog["records"].append({"kind": "tool"})
        self.save()
        result = self.inspect()
        self.assertEqual([row["status"] for row in result["records"]], ["current", "current"])
        diagnostic = result["catalog_diagnostics"][0]
        self.assertEqual(diagnostic["record_index"], 3)
        self.assertIsNone(diagnostic["record_path"])
        _, output, _ = self.cli("agentos/sample.py")
        self.assertIn("record 3 (no valid path)", output)

    def test_blank_or_unknown_meaning_is_never_presented_as_current(self):
        for value in (" ", "unknown", {"status": "unknown"}):
            with self.subTest(value=value):
                self.catalog["records"][1]["purpose"] = value
                self.save()
                self.assert_record_error("tools/report.py", "meaning.purpose")
        self.catalog["records"][1]["purpose"] = "Inspect a fixture report."
        self.save()
        self.modules[0]["purpose"] = {"status": "unknown"}
        self.write_modules()
        row = self.inspect(["agentos/sample.py"])["records"][0]
        self.assertEqual(row["status"], "unavailable")
        self.assertIn("meaning_unknown", self.codes(row))

    def test_invalid_canonical_proof_values_render_unavailable_in_text_and_json(self):
        for proofs in ({"status": "unknown"}, 42):
            with self.subTest(proofs=proofs):
                self.modules[0]["focused_test_modules"] = proofs
                self.write_modules()
                code, output, error = self.cli("agentos/sample.py")
                self.assertEqual((code, error), (0, ""))
                self.assertIn("Proof references (not run): unavailable", output)
                self.assertNotIn("Proof references (not run): status", output)
                code, output, error = self.cli("agentos/sample.py", "--json")
                self.assertEqual((code, error), (0, ""))
                row = json.loads(output)["records"][0]
                self.assertEqual(row["status"], "unavailable")
                self.assertEqual(row["meaning_status"], "unavailable")
                self.assertIn("meaning_unknown", self.codes(row))

    def test_inspection_is_read_only_and_does_not_walk_an_import_graph(self):
        def snapshot():
            return {p.relative_to(self.root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
                    for p in self.root.rglob("*") if p.is_file()}
        before = snapshot()
        with mock.patch("agentos.impact_map.impact", side_effect=AssertionError("not an impact scan")), \
                mock.patch("agentos.impact_map.import_graph", side_effect=AssertionError("not an import scan")):
            self.inspect()
        self.assertEqual(snapshot(), before)
        self.assertFalse(list(self.root.rglob("__pycache__")))

    def test_cli_json_list_stale_and_malformed_exit_codes(self):
        code, output, error = self.cli("--check", "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(len(json.loads(output)["records"]), 2)
        self.write("tools/report.py", "# changed\n")
        code, output, _ = self.cli("tools/report.py", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["records"][0]["status"], "stale")
        code, output, _ = self.cli("--list")
        self.assertEqual(code, 0)
        self.assertEqual(len(output.splitlines()), 4)
        self.catalog["schema"] = "unsupported"
        self.save()
        code, output, _ = self.cli("--check", "--json")
        self.assertEqual(code, 2)
        self.assertIn("unsupported schema", json.loads(output)["error"])

    def test_plain_lookup_shows_bounded_relationships_and_material_limits(self):
        record = self.catalog["records"][1]
        record["relationships"] = [dict(type="uses", path="docs/proof.md", note=f"Related behavior {n}.")
                                   for n in range(8)]
        caveat = "A restart preserves the completed failure's retry deadline."
        record["limits"] = [caveat, *[f"Material limit {n}." for n in range(5)]]
        self.save()
        code, output, error = self.cli("tools/report.py")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(output.count("  Relationship: uses docs/proof.md"), 6)
        self.assertIn("Related behavior 0.", output)
        self.assertIn("2 relationships omitted; use --json", output)
        self.assertEqual(output.count("  Limit:"), 4)
        self.assertIn(caveat, output)
        self.assertIn("2 limits omitted; use --json", output)
        _, full, _ = self.cli("tools/report.py", "--json")
        rendered = json.loads(full)["records"][0]
        self.assertEqual(rendered["relationships"], record["relationships"])
        self.assertEqual(rendered["limits"], record["limits"])

    def test_working_tree_observation_names_root_and_separates_review_baseline(self):
        self.write("tools/report.py", "# changed after review\n")
        code, output, _ = self.cli("tools/report.py", "--json")
        result = json.loads(output)
        self.assertEqual(code, 0)
        self.assertEqual(result["inspection_root"], str(self.root))
        self.assertEqual(result["observation"], "working_tree")
        self.assertEqual(result["reviewed_base_commit"], "a" * 40)
        self.assertEqual(result["records"][0]["status"], "stale")
        self.assertIn("review baseline", result["observation_note"])
        _, text, _ = self.cli("tools/report.py")
        self.assertTrue(text.startswith(f"Working-tree observation: {self.root}\n"))
        self.assertIn(f"Review baseline: {'a' * 40}", text)

    def test_limits_bound_requests_catalog_and_cli_output(self):
        with self.assertRaisesRegex(lookup.CatalogError, "at most 10"):
            self.inspect([f"not-selected-{n}.py" for n in range(11)])
        self.catalog["records"] *= 51
        self.save()
        with self.assertRaisesRegex(lookup.CatalogError, "at most 100"):
            self.inspect()
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit_code:
            lookup.main([f"not-selected-{n}.py" for n in range(11)])
        self.assertEqual(exit_code.exception.code, 2)

    def test_actual_cli_help_and_json_use_script_root_without_live_catalog(self):
        script = Path(lookup.__file__).resolve()
        # Site startup can preload stdlib operator and hide tools/operator.py
        # shadowing. A clean interpreter reproduces the Linux gate failure.
        help_result = subprocess.run([sys.executable, "-S", "-B", str(script), "--help"], cwd=self.directory,
                                     capture_output=True, text=True, timeout=10)
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("--check", help_result.stdout)
        self.assertNotIn("--repo", help_result.stdout)
        record = json.loads(json.dumps(self.catalog["records"][1]))
        record.update(path="AGENTS.md", kind="reference", supporting_features=[], proofs=[], evidence=[])
        record["review"] = dict(content_sha256=hashlib.sha256((lookup.ROOT / "AGENTS.md").read_bytes()).hexdigest(),
                                meaning_sha256=lookup.meaning_sha256({key: record[key] for key in lookup.MEANING_FIELDS}),
                                evidence_sha256={})
        diagnostic = self.directory / "diagnostic.json"
        diagnostic.write_text(json.dumps({**self.catalog, "records": [record]}))
        result = subprocess.run([sys.executable, "-S", "-B", str(script), "--json", "--catalog", str(diagnostic), "AGENTS.md"],
                                cwd=self.directory, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["records"][0]["status"], "current")
        self.assertEqual(json.loads(result.stdout)["records"][0]["meaning_source"]["path"], str(diagnostic))
        self.assertLess(len(result.stdout), 10000)


if __name__ == "__main__":
    unittest.main()
