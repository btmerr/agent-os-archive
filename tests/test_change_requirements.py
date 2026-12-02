"""Disposable Git histories prove advisory integration without running any proof.

The ordinary release planner and --plan transport inspect fixture commits.
Referenced test files deliberately fail if imported. No live catalog freshness,
network, service, deployment, remote host or reserved evaluation task is used.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agentos import release_checks, test_impact
from agentos.architecture_contract import MODULE_MAP_FIELDS, MODULE_MAP_SCHEMA
from agentos.manifest import generate_manifest
from tools.file_purpose import CATALOG, meaning_sha256

ROOT = Path(__file__).resolve().parents[1]
MAP = "agentos/architecture_modules.json"
SOURCE = "agentos/example.py"
CONSUMER = "agentos/consumer.py"
SCHEMA_SOURCE = "agentos/schema.py"
DOCUMENT = "docs/behavior.md"
GENERATED = "docs/generated.json"
PROOF = "tests/test_example.py"


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class ChangeRequirementsIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.git("init", "-q")
        self.git("config", "user.name", "Change Requirements Fixture")
        self.git("config", "user.email", "change-requirements@example.invalid")
        self.write(SOURCE, "def produce():\n    return {'value': 1}\n")
        self.write(CONSUMER, "def consume(value):\n    return value['value']\n")
        self.write(SCHEMA_SOURCE, "FIELDS = ('value',)\n")
        self.write(DOCUMENT, "The producer returns a value.\n")
        self.write(GENERATED, '{"value": 1}\n')
        for name in (*test_impact.RELEASE_WIDE_MODULES, "test_example", "test_consumer", "test_schema",
                     "test_test_impact", "test_native_evidence"):
            self.write(f"tests/{name}.py", "raise AssertionError('advisory must never execute this proof')\n")
        self.modules = [self.module(path, proof) for path, proof in (
            (SOURCE, "test_example"), (CONSUMER, "test_consumer"), (SCHEMA_SOURCE, "test_schema"))]
        self.save_map()
        self.catalog = {
            "schema": "agentos.file-purpose-pilot.v1", "reviewed_base_commit": "a" * 40,
            "scope_note": "A disposable fixture slice; source references are not executed proof.",
            "records": [
                self.record(SOURCE, "module", [
                    self.edge("called_by", CONSUMER), self.edge("documented_by", DOCUMENT),
                    self.edge("tested_by", PROOF), self.edge("generates", GENERATED)],
                    evidence=(DOCUMENT, PROOF)),
                self.record(CONSUMER, "module", [self.edge("calls", SOURCE), self.edge("reads_schema", SCHEMA_SOURCE)]),
                self.record(SCHEMA_SOURCE, "module", [self.edge("schema", CONSUMER)]),
                self.record(DOCUMENT, "reference", [self.edge("documents", SOURCE)]),
                self.record(GENERATED, "data", [self.edge("generated_by", SOURCE)]),
            ],
        }
        self.save_catalog()
        self.base = self.commit("reviewed fixture baseline")
        # All ordinary planner source/reference scans stay inside this fixture.
        self.enterContext(mock.patch.object(release_checks, "DRIVER_ROOT", self.root))

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True, text=True, timeout=20).stdout.strip()

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def sha(self, path):
        return hashlib.sha256((self.root / path).read_bytes()).hexdigest()

    @staticmethod
    def module(path, proof):
        row = {field: [] for field in MODULE_MAP_FIELDS}
        row.update(path=path, purpose=f"Implement fixture behavior in {path}.", domain_owner="analytics",
                   allowed_dependency_direction="Fixture inputs only.", focused_test_modules=[proof])
        return row

    @staticmethod
    def edge(kind, path):
        return {"type": kind, "path": path, "note": f"Reviewed {kind} relationship."}

    def record(self, path, kind, relationships, evidence=()):
        mapped = next((row for row in self.modules if row["path"] == path), None)
        meaning = ({"purpose": mapped["purpose"], "owner": mapped["domain_owner"],
                    "proofs": mapped["focused_test_modules"]} if mapped else
                   {"purpose": f"Describe fixture behavior in {path}.", "owner": "analytics", "proofs": []})
        return {
            "path": path, "kind": kind, "lifecycle": "active fixture",
            "meaning_source": "architecture_modules" if mapped else "catalog",
            **({} if mapped else meaning), "supporting_role": "Provide disposable review context.",
            "supporting_features": [], "relationships": relationships,
            "evidence": [{"path": name, "symbol": "fixture", "note": "Source evidence only."}
                         for name in (path, *evidence)],
            "limits": ["No test referenced by this catalog was executed.", "Fixture-only scope."],
            "review": {"content_sha256": self.sha(path), "meaning_sha256": meaning_sha256(meaning),
                       "evidence_sha256": {name: self.sha(name) for name in evidence}},
        }

    def save_map(self):
        self.write(MAP, json.dumps({"schema": MODULE_MAP_SCHEMA, "version": 1, "modules": self.modules}, indent=2))

    def save_catalog(self):
        self.write(CATALOG, json.dumps(self.catalog, indent=2))

    def indexed_catalog(self):
        from agentos.change_requirements import INDEX
        parent = str(Path(INDEX).parent)
        entries = []
        for number, record in enumerate(self.catalog["records"]):
            name = f"fixture-{number}.json"
            self.write(f"{parent}/{name}", encoded({**self.catalog, "records": [record]}))
            entries.append({"path": record["path"], "review_catalog": name})
        self.write(INDEX, encoded({"schema": "agentos.file-audit-inventory.v1", "lookup_mode": "indexed", "files": entries,
                                  "metadata_purposes": {INDEX: "Index the fixture purpose shards."}}))
        self.base = self.commit("indexed reviewed baseline")
        return parent

    def test_indexed_source_change_keeps_proof_selection_and_actual_shard_provenance(self):
        parent = self.indexed_catalog()
        advisory = self.advisory(self.assert_selection_unchanged(self.change_source()))
        self.assertIn(("verify_generated_outputs", GENERATED), self.actions(advisory))
        purpose = next(row for row in advisory["requirements"] if row["path"] == SOURCE and row["action"] == "review_purpose")
        self.assertTrue(any(source["path"] == f"{parent}/fixture-0.json" for source in purpose["source"]))

    def test_indexed_metadata_removal_retains_base_obligation(self):
        parent = self.indexed_catalog()
        self.write(f"{parent}/fixture-0.json", encoded({**self.catalog, "records": []}))
        advisory = self.advisory(self.assert_selection_unchanged(self.commit("remove producer record")))
        self.assertIn(("review_metadata_retirement", SOURCE), self.actions(advisory))

    def test_legacy_inventory_keeps_the_pilot_as_the_historical_source(self):
        from agentos.change_requirements import INDEX
        parent = self.indexed_catalog()
        data = json.loads((self.root / INDEX).read_text())
        data.pop("lookup_mode")
        self.write(INDEX, encoded(data))
        self.write(f"{parent}/fixture-0.json", "not a readable shard")
        self.base = self.commit("historical inventory without indexed activation")
        advisory = self.advisory(self.assert_selection_unchanged(self.change_source()))
        purpose = next(row for row in advisory["requirements"] if row["path"] == SOURCE and row["action"] == "review_purpose")
        self.assertTrue(any(source["path"] == CATALOG for source in purpose["source"]))
        self.assertFalse(any(row["code"] == "catalog_unavailable" for row in advisory["diagnostics"]))

    def test_unrelated_records_do_not_consume_binding_read_budget(self):
        from agentos import change_requirements
        self.indexed_catalog()
        head = self.change_source()
        original = change_requirements._Trees.sha
        reads = []
        def observed(trees, revision, path):
            reads.append(path)
            return original(trees, revision, path)
        with mock.patch.object(change_requirements._Trees, "sha", observed):
            self.advisory(self.assert_selection_unchanged(head))
        self.assertNotIn(CONSUMER, reads)
        self.assertNotIn(SCHEMA_SOURCE, reads)

    def test_relation_bound_applies_to_affected_edges_instead_of_the_whole_catalog(self):
        from agentos import change_requirements as cr
        facts = {"unrelated": {"edges": [("documentation", "aaa/unrelated.py", "docs/unrelated.md")]},
                 "relevant": {"edges": [("documentation", SOURCE, DOCUMENT)]}}
        requirements, diagnostics = {}, []
        changed = {SOURCE: {"operation": "modified", "old_path": SOURCE, "new_path": SOURCE}}
        with mock.patch.object(cr, "MAX_RELATIONS", 1):
            cr._relation_requirements((facts, facts), (self.base, self.base), changed, set(), requirements, diagnostics)
        self.assertEqual([(row["action"], row["path"]) for row in requirements.values()], [("review_documentation", DOCUMENT)])
        self.assertEqual(diagnostics, [])

    def change_source(self):
        self.write(SOURCE, "def produce():\n    return {'value': 2}\n")
        return self.commit("change producer")

    def scope(self, head, *, base=None):
        return test_impact.plan_release_impact(self.root, base or self.base, head)

    def assert_selection_unchanged(self, head, *, base=None):
        with mock.patch.object(test_impact, "_with_change_requirements", side_effect=lambda root, manifest, scope: scope):
            original = self.scope(head, base=base)
        observed = self.scope(head, base=base)
        core = {key: value for key, value in observed.items() if key != "change_requirements"}
        self.assertEqual(encoded(core), encoded(original))
        return observed

    def advisory(self, scope):
        value = scope["change_requirements"]
        self.assertEqual(value["schema"], "agentos.change-requirements.v1")
        self.assertTrue(value["advisory_only"])
        self.assertEqual(value["mode"], "observation")
        self.assertEqual(value["scope"], "partial")
        self.assertEqual(value["proof_status"], "not_run")
        return value

    @staticmethod
    def actions(advisory):
        return {(row["action"], row["path"]) for row in advisory["requirements"]}

    def test_valid_unchanged_metadata_is_available_and_does_not_add_checks(self):
        scope = self.assert_selection_unchanged(self.base)
        self.assertEqual(scope["kind"], "focused")
        advisory = self.advisory(scope)
        self.assertEqual(advisory["status"], "available")
        self.assertTrue(advisory["complete"])
        self.assertEqual(advisory["requirements"], [])
        self.assertEqual(advisory["diagnostics"], [])
        self.assertEqual(advisory["binding"]["head_commit"], self.base)

    def test_changed_source_reports_direct_consumers_docs_proofs_and_generated_output(self):
        head = self.change_source()
        scope = self.assert_selection_unchanged(head)
        self.assertEqual(scope["kind"], "focused", scope)
        advisory = self.advisory(scope)
        actions = self.actions(advisory)
        self.assertIn(("review_purpose", SOURCE), actions)
        self.assertIn(("review_compatibility", CONSUMER), actions)
        self.assertIn(("review_documentation", DOCUMENT), actions)
        self.assertIn(("verify_generated_outputs", GENERATED), actions)
        self.assertTrue(any("test_example" in row["proof_refs"] for row in advisory["requirements"]))
        self.assertEqual(len({row["id"] for row in advisory["requirements"]}), len(advisory["requirements"]))

    def test_base_relationships_and_proofs_survive_candidate_metadata_removal(self):
        self.write(SOURCE, "def produce():\n    return {'value': 2}\n")
        self.catalog["records"] = [row for row in self.catalog["records"] if row["path"] != SOURCE]
        self.save_catalog()
        head = self.commit("remove candidate metadata beside source change")
        advisory = self.advisory(self.assert_selection_unchanged(head))
        self.assertIn(("review_documentation", DOCUMENT), self.actions(advisory))
        obligations = [row for row in advisory["requirements"] if "test_example" in row["proof_refs"]]
        self.assertTrue(obligations)
        self.assertTrue(any(source["revision"] == self.base for row in obligations for source in row["source"]))

    def test_rename_retains_old_subject_and_reports_new_path_without_changing_refusal(self):
        renamed = "agentos/renamed_example.py"
        self.git("mv", SOURCE, renamed)
        next(row for row in self.modules if row["path"] == SOURCE)["path"] = renamed
        self.save_map()
        head = self.commit("rename producer")
        manifest = generate_manifest(self.root, self.base, head)
        self.assertTrue(any(row["change_kind"] == "renamed" and row["old_path"] == SOURCE
                            and row["new_path"] == renamed for row in manifest.entries))
        advisory = self.advisory(self.assert_selection_unchanged(head))
        self.assertTrue(any(row["trigger"].get("old_path") == SOURCE
                            and row["trigger"].get("new_path") == renamed for row in advisory["requirements"]))
        self.assertIn(("review_documentation", DOCUMENT), self.actions(advisory))

    def test_copy_is_not_treated_as_retiring_the_original(self):
        copied = "docs/behavior-copy.md"
        self.write(copied, (self.root / DOCUMENT).read_text())
        head = self.commit("copy documented artifact")
        manifest = generate_manifest(self.root, self.base, head)
        self.assertTrue(any(row["change_kind"] == "copied" and row["old_path"] == DOCUMENT
                            and row["new_path"] == copied for row in manifest.entries))
        advisory = self.advisory(self.assert_selection_unchanged(head))
        self.assertTrue(any(row["code"] == "outside_pilot" and row["path"] == copied
                            for row in advisory["diagnostics"]))
        self.assertNotIn(("review_metadata_retirement", DOCUMENT), self.actions(advisory))

    def test_delete_retains_base_requirements_and_selects_the_base_checks(self):
        # Since 2026-11-22 a deleted agentos module keeps its focused checks
        # from the bound base, as a protected one already did; before, this
        # case blocked for good (PR 1896).
        self.git("rm", SOURCE)
        self.modules = [row for row in self.modules if row["path"] != SOURCE]
        self.save_map()
        head = self.commit("delete producer")
        scope = self.assert_selection_unchanged(head)
        self.assertEqual((scope["kind"], scope["reason"]), ("focused", "declared_behavior_checks"))
        advisory = self.advisory(scope)
        self.assertIn(("review_metadata_retirement", SOURCE), self.actions(advisory))
        self.assertIn(("review_documentation", DOCUMENT), self.actions(advisory))

    def test_dirty_worktree_bytes_cannot_change_committed_advisory_identity(self):
        head = self.change_source()
        before = self.advisory(self.assert_selection_unchanged(head))
        self.write(SOURCE, "raise AssertionError('dirty bytes must not be executed or observed')\n")
        self.write(CATALOG, "not JSON in the working tree")
        self.modules[0]["purpose"] = "Dirty uncommitted meaning."
        self.save_map()
        after = self.advisory(self.assert_selection_unchanged(head))
        self.assertEqual(encoded(after), encoded(before))
        self.assertEqual(after["binding"], {"base_commit": self.base, "head_commit": head,
                                            "manifest_digest": generate_manifest(self.root, self.base, head).digest})

    def test_stale_base_evidence_is_visible_without_hiding_unchanged_evidence(self):
        self.write(DOCUMENT, "Evidence changed after its review.\n")
        self.base = self.commit("make baseline evidence stale")
        head = self.change_source()
        advisory = self.advisory(self.assert_selection_unchanged(head))
        producer = next(row for row in advisory["records"] if row["path"] == SOURCE)
        self.assertTrue(producer["baseline_stale"])
        self.assertTrue(advisory["diagnostics"])
        self.assertIn(PROOF, encoded(producer["preserved_evidence"]))
        self.assertIn(("review_documentation", DOCUMENT), self.actions(advisory))

    def test_unknown_path_keeps_ordinary_missing_proof_behavior(self):
        self.write("deploy/unmapped.sh", "#!/bin/sh\nexit 0\n")
        head = self.commit("add unmapped runtime file")
        scope = self.assert_selection_unchanged(head)
        self.assertEqual((scope["kind"], scope["reason"]), ("blocked", "focused_proof_missing"))
        self.assertEqual(scope["missing"], ["deploy/unmapped.sh"])
        self.advisory(scope)

    def test_note_and_order_changes_do_not_invent_requirements(self):
        self.catalog["records"].reverse()
        for record in self.catalog["records"]:
            record["relationships"].reverse()
            record["evidence"].reverse()
            record["limits"].reverse()
            for relationship in record["relationships"]:
                relationship["note"] = "Reworded explanation with no relationship change."
        self.save_catalog()
        head = self.commit("reword and reorder metadata")
        advisory = self.advisory(self.assert_selection_unchanged(head))
        self.assertEqual(advisory["requirements"], [])

    def test_unrelated_canonical_row_change_does_not_stale_or_expand_selected_records(self):
        unrelated = "agentos/unrelated.py"
        self.write(unrelated, "VALUE = 1\n")
        self.modules.append(self.module(unrelated, "test_example"))
        self.save_map()
        self.base = self.commit("include an unrelated canonical row")
        self.modules[-1]["purpose"] = "A clearer description of unrelated behavior."
        self.save_map()
        head = self.commit("revise only unrelated meaning")
        advisory = self.advisory(self.assert_selection_unchanged(head))
        forbidden = {"verify_runtime_operation", "verify_generated_outputs", "verify_behavior"}
        self.assertFalse(any(row["action"] in forbidden for row in advisory["requirements"]))
        self.assertFalse(any(row["baseline_stale"] for row in advisory["records"] if row["path"] == SOURCE))

    def test_explanatory_document_edit_does_not_walk_into_runtime_generation_or_proofs(self):
        self.write(DOCUMENT, "A clearer explanation of the same value.\n")
        head = self.commit("edit explanatory documentation")
        advisory = self.advisory(self.assert_selection_unchanged(head))
        forbidden = {"verify_runtime_operation", "verify_generated_outputs", "verify_behavior"}
        self.assertFalse(any(row["action"] in forbidden for row in advisory["requirements"]), advisory)
        self.assertNotIn(("verify_generated_outputs", GENERATED), self.actions(advisory))

    def test_catalog_test_registration_never_becomes_runtime_advice(self):
        test_path, registry = "tests/test_graphmart.py", "tests/gate_manifest.json"
        self.write(test_path, "raise AssertionError('referenced proof must not run')\n")
        self.write(registry, '{"disposable_command_proofs": []}\n')
        # This relationship is copied from the pilot catalog, not inferred
        # from its explanatory note or from the word "scheduled" alone.
        record = self.record(test_path, "test", [{"type": "scheduled_by", "path": registry,
                                                  "note": "Included in release-gate test inventory."}])
        record["proofs"] = ["test_graphmart"]
        record["review"]["meaning_sha256"] = meaning_sha256(
            {key: record[key] for key in ("purpose", "owner", "proofs")})
        self.catalog["records"].append(record)
        self.save_catalog()
        self.base = self.commit("review catalog test registration")
        self.write(test_path, "raise AssertionError('changed referenced proof must not run')\n")
        for corrected in (False, True):
            with self.subTest(candidate_corrects_label=corrected):
                if corrected:
                    record["relationships"][0]["type"] = "registered_by"
                    self.save_catalog()
                head = self.commit("change test beside registration metadata")
                scope = self.assert_selection_unchanged(head)
                self.assertIn("test_graphmart", scope["modules"])
                advisory = self.advisory(scope)
                self.assertFalse(any(row["action"] == "verify_runtime_operation"
                                     or row["stage"] == "post_deploy" for row in advisory["requirements"]), advisory)
                self.assertFalse(any(row["trigger"].get("relation", {}).get("type") == "runtime"
                                     for row in advisory["requirements"]), advisory)

    def test_catalog_watchdog_runbook_link_targets_docs_without_runtime_proofs(self):
        watchdog = "tools/infra_watchdog.py"
        runbook = "docs/runbooks/stale-factory-report.md"
        self.write(watchdog, "def observe():\n    return 'fixture'\n")
        self.write("tests/test_infra_watchdog.py", "raise AssertionError('runtime proof must not run')\n")
        self.write(runbook, "Inspect the fixture report status.\n")
        # The shipped catalog uses this direction for an alert's runbook link.
        record = self.record(watchdog, "tool", [{"type": "documents", "path": runbook,
                                                "note": "Stale/missing report page supplies exact recovery runbook."}])
        record["proofs"] = ["test_infra_watchdog"]
        record["review"]["meaning_sha256"] = meaning_sha256(
            {key: record[key] for key in ("purpose", "owner", "proofs")})
        self.catalog["records"].extend([record, self.record(runbook, "procedure", [])])
        self.save_catalog()
        self.base = self.commit("review catalog watchdog runbook link")
        self.write(runbook, "Inspect the fixture report status and its age.\n")
        for corrected in (False, True):
            with self.subTest(candidate_corrects_label=corrected):
                if corrected:
                    record["relationships"][0]["type"] = "documented_by"
                    self.save_catalog()
                head = self.commit("edit only runbook behavior claims")
                advisory = self.advisory(self.assert_selection_unchanged(head))
                docs = [row for row in advisory["requirements"] if row["action"] == "review_documentation"]
                self.assertTrue(docs)
                self.assertTrue(all(row["path"] == runbook for row in docs), advisory)
                self.assertFalse(any("test_infra_watchdog" in row["proof_refs"]
                                     or row["action"] == "verify_runtime_operation"
                                     or row["stage"] == "post_deploy" for row in advisory["requirements"]), advisory)

    def test_expected_digest_restamps_require_review_without_discarding_unchanged_bytes(self):
        initial_base = self.base
        initial_catalog = json.loads(json.dumps(self.catalog))
        initial_modules = json.loads(json.dumps(self.modules))
        for kind in ("content", "meaning", "evidence"):
            with self.subTest(expected_binding=kind):
                self.git("checkout", "-qB", f"restamp-{kind}", initial_base)
                self.catalog = json.loads(json.dumps(initial_catalog))
                self.modules = json.loads(json.dumps(initial_modules))
                if kind == "content":
                    self.write(SOURCE, "def produce():\n    return {'value': 9}\n")
                elif kind == "meaning":
                    self.modules[0]["purpose"] = "Read the revised fixture report."
                    self.save_map()
                else:
                    self.write(DOCUMENT, "Evidence revised after its old review.\n")
                self.base = self.commit(f"retain stale {kind} review claim")
                producer = next(row for row in self.catalog["records"] if row["path"] == SOURCE)
                if kind == "content":
                    producer["review"]["content_sha256"] = self.sha(SOURCE)
                    expected_change = "content_sha256"
                elif kind == "meaning":
                    module = self.modules[0]
                    producer["review"]["meaning_sha256"] = meaning_sha256({
                        "purpose": module["purpose"], "owner": module["domain_owner"],
                        "proofs": module["focused_test_modules"]})
                    expected_change = "meaning_sha256"
                else:
                    producer["review"]["evidence_sha256"][DOCUMENT] = self.sha(DOCUMENT)
                    expected_change = f"evidence_sha256:{DOCUMENT}"
                self.save_catalog()
                head = self.commit(f"restamp only expected {kind} digest")
                manifest = generate_manifest(self.root, self.base, head)
                self.assertEqual({row["new_path"] for row in manifest.entries}, {CATALOG})
                advisory = self.advisory(self.assert_selection_unchanged(head))
                observed = next(row for row in advisory["records"] if row["path"] == SOURCE)
                self.assertTrue(observed["baseline_stale"])
                self.assertEqual(observed["head_binding"]["status"], "current")
                self.assertEqual(observed["status"], "affected")
                self.assertIn(expected_change, observed["expected_binding_changes"])
                self.assertEqual(observed["base_binding"]["source"], observed["head_binding"]["source"])
                self.assertIn(PROOF, observed["preserved_evidence"])
                self.assertNotIn(PROOF, observed["affected_evidence"])
                self.assertIn(("review_evidence", SOURCE), self.actions(advisory))
                self.assertEqual(advisory["status"], "partial")
                self.assertFalse(advisory["complete"])
                self.assertFalse(any(row["action"] == "verify_runtime_operation" for row in advisory["requirements"]))

    def test_new_selected_module_needs_purpose_and_evidence_review(self):
        added, proof = "agentos/added.py", "tests/test_added.py"
        self.write(added, "def added():\n    return 'new fixture capability'\n")
        self.write(proof, "raise AssertionError('new referenced proof must not run')\n")
        self.modules.append(self.module(added, "test_added"))
        self.save_map()
        self.catalog["records"].append(self.record(added, "module", [self.edge("tested_by", proof)], evidence=(proof,)))
        self.save_catalog()
        head = self.commit("add selected module and its declarations")
        scope = self.assert_selection_unchanged(head)
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertIn("test_added", scope["modules"])
        advisory = self.advisory(scope)
        self.assertIn(("review_purpose", added), self.actions(advisory))
        self.assertIn(("review_evidence", added), self.actions(advisory))
        self.assertFalse(advisory["complete"])

    def test_changed_generated_output_and_prose_use_committed_attributes_without_runtime_advice(self):
        self.write(".gitattributes", f"{GENERATED} agentos-generated\n")
        self.base = self.commit("declare generated artifact in the base")
        self.write(GENERATED, '{"value": 2}\n')
        self.write(DOCUMENT, "Explain the regenerated fixture value.\n")
        head = self.commit("regenerate output and explain it")
        manifest = generate_manifest(self.root, self.base, head)
        output = next(row for row in manifest.entries if row["new_path"] == GENERATED)
        self.assertTrue(output["generated"])
        self.assertFalse(any(row["new_path"] == ".gitattributes" for row in manifest.entries))
        advisory = self.advisory(self.assert_selection_unchanged(head))
        self.assertIn(("verify_generated_outputs", GENERATED), self.actions(advisory))
        self.assertIn(("review_documentation", DOCUMENT), self.actions(advisory))
        self.assertFalse(any(row["action"] == "verify_runtime_operation"
                             or row["stage"] == "post_deploy" for row in advisory["requirements"]), advisory)

    def test_broad_uses_stays_a_relation_review_while_explicit_schedule_needs_live_evidence(self):
        declaration = "docs/schedule.json"
        self.write(declaration, '{"interval": 1}\n')
        self.catalog["records"].append(self.record(declaration, "data", [self.edge("uses", SOURCE)]))
        self.save_catalog()
        self.base = self.commit("review broad navigation relationship")
        self.write(declaration, '{"interval": 2}\n')
        head = self.commit("change broadly related data")
        broad = self.advisory(self.assert_selection_unchanged(head))
        relation = next(row for row in broad["requirements"] if row["action"] == "review_relation")
        self.assertEqual(relation["trigger"]["relation"],
                         {"type": "review", "provider": SOURCE, "consumer": declaration})
        forbidden = {"verify_runtime_operation", "verify_generated_outputs", "verify_behavior"}
        self.assertFalse(any(row["action"] in forbidden for row in broad["requirements"]))
        self.git("checkout", "-qB", "explicit-schedule", self.base)
        self.catalog["records"][-1]["relationships"] = [self.edge("schedules", SOURCE)]
        self.save_catalog()
        self.base = self.commit("review explicit scheduler relationship")
        self.write(declaration, '{"interval": 2}\n')
        head = self.commit("change explicit schedule")
        explicit = self.advisory(self.assert_selection_unchanged(head))
        operation = next(row for row in explicit["requirements"]
                         if row["action"] == "verify_runtime_operation" and row["path"] == SOURCE)
        self.assertEqual((operation["stage"], operation["environment"]), ("post_deploy", "deployed"))
        self.assertTrue(operation["completion_evidence"])

    def test_test_and_navigation_cycles_stop_at_one_hop(self):
        consumer = next(row for row in self.catalog["records"] if row["path"] == CONSUMER)
        consumer["relationships"].append(self.edge("schedules", SCHEMA_SOURCE))
        self.catalog["records"].append(self.record(PROOF, "test", [
            self.edge("tests", SOURCE), self.edge("uses", CONSUMER)]))
        self.save_catalog()
        self.base = self.commit("review cyclic navigation and a separate runtime edge")
        head = self.change_source()
        advisory = self.advisory(self.assert_selection_unchanged(head))
        self.assertEqual(advisory["traversal"], "one_hop")
        self.assertIn(("review_compatibility", CONSUMER), self.actions(advisory))
        self.assertFalse(any(row["path"] == SCHEMA_SOURCE for row in advisory["requirements"]), advisory)
        self.assertFalse(any(row["action"] == "verify_runtime_operation" for row in advisory["requirements"]))

    def test_removed_evidence_key_or_record_preserves_unchanged_base_evidence(self):
        original = json.loads(json.dumps(self.catalog))
        for removal in ("key", "record"):
            with self.subTest(removal=removal):
                self.catalog = json.loads(json.dumps(original))
                producer = next(row for row in self.catalog["records"] if row["path"] == SOURCE)
                if removal == "key":
                    del producer["review"]["evidence_sha256"][PROOF]
                    producer["evidence"] = [row for row in producer["evidence"] if row["path"] != PROOF]
                else:
                    self.catalog["records"].remove(producer)
                self.save_catalog()
                head = self.commit(f"remove reviewed evidence {removal}")
                advisory = self.advisory(self.assert_selection_unchanged(head))
                record = next(row for row in advisory["records"] if row["path"] == SOURCE)
                self.assertIn(PROOF, record["preserved_evidence"])
                self.assertNotIn(PROOF, record["affected_evidence"])
                self.assertFalse(record["baseline_stale"])
                self.assertIn(("review_metadata_retirement", SOURCE), self.actions(advisory))

    def test_literal_unknown_and_tbd_meaning_cannot_match_a_forged_review_digest(self):
        module = next(row for row in self.modules if row["path"] == SOURCE)
        original = {key: module[key] for key in ("purpose", "domain_owner")}
        for field, value in (("purpose", "unknown"), ("domain_owner", "tbd")):
            with self.subTest(field=field, value=value):
                module.update(original)
                module[field] = value
                meaning = {"purpose": module["purpose"], "owner": module["domain_owner"],
                           "proofs": sorted(module["focused_test_modules"])}
                record = next(row for row in self.catalog["records"] if row["path"] == SOURCE)
                record["review"]["meaning_sha256"] = hashlib.sha256(encoded(meaning).encode()).hexdigest()
                self.save_map()
                self.save_catalog()
                head = self.commit(f"claim {value} meaning is reviewed")
                advisory = self.advisory(self.assert_selection_unchanged(head))
                observed = next(row for row in advisory["records"] if row["path"] == SOURCE)
                self.assertNotEqual(observed["head_binding"]["status"], "current")
                self.assertIsNone(observed["head_binding"]["meaning"])
                self.assertFalse(advisory["complete"])

    def test_missing_catalog_limits_keeps_unrelated_valid_requirements(self):
        del next(row for row in self.catalog["records"] if row["path"] == GENERATED)["limits"]
        self.save_catalog()
        head = self.change_source()
        advisory = self.advisory(self.assert_selection_unchanged(head))
        self.assertIn(("review_purpose", SOURCE), self.actions(advisory))
        self.assertIn(("review_compatibility", CONSUMER), self.actions(advisory))
        self.assertTrue(any(row["code"] == "record_unavailable" and row["path"] == GENERATED
                            for row in advisory["diagnostics"]))

    def test_metadata_only_runtime_edge_retirement_names_exact_target_without_live_proof(self):
        declaration = "docs/schedule.json"
        self.write(declaration, '{"interval": 1}\n')
        record = self.record(declaration, "data", [self.edge("schedules", SOURCE)])
        self.catalog["records"].append(record)
        self.save_catalog()
        self.base = self.commit("review schedule edge")
        record["relationships"] = []
        self.save_catalog()
        head = self.commit("remove only the metadata edge")
        advisory = self.advisory(self.assert_selection_unchanged(head))
        retired = [row for row in advisory["requirements"] if row["action"] == "review_metadata_retirement"
                   and row["trigger"].get("relation") ==
                   {"type": "runtime", "provider": declaration, "consumer": SOURCE}]
        self.assertTrue(retired, advisory)
        self.assertTrue(all((row["stage"], row["environment"]) == ("candidate", "review") for row in retired))
        self.assertFalse(any(row["action"] == "verify_runtime_operation" for row in advisory["requirements"]))

    def test_lifecycle_and_material_limit_changes_produce_review_advice_only(self):
        record = next(row for row in self.catalog["records"] if row["path"] == SOURCE)
        original_lifecycle, original_limits = record["lifecycle"], list(record["limits"])
        for field, value in (("lifecycle", "retained manual entry point"),
                             ("limits", [*record["limits"], "Scheduled use needs a separate operator review."])):
            with self.subTest(field=field):
                record.update(lifecycle=original_lifecycle, limits=list(original_limits))
                record[field] = value
                self.save_catalog()
                head = self.commit(f"change metadata {field}")
                advisory = self.advisory(self.assert_selection_unchanged(head))
                self.assertIn(("review_purpose", SOURCE), self.actions(advisory))
                forbidden = {"verify_runtime_operation", "verify_generated_outputs", "verify_behavior"}
                self.assertFalse(any(row["action"] in forbidden for row in advisory["requirements"]))

    def test_relation_and_requirement_overflow_remain_explicit_advisory_limits(self):
        from agentos import change_requirements
        head = self.change_source()
        normal = self.advisory(self.assert_selection_unchanged(head))
        self.assertIn(("verify_generated_outputs", GENERATED), self.actions(normal))
        self.assertFalse(any(row["code"] in {"relation_bound", "requirement_bound"} for row in normal["diagnostics"]))
        for constant, code in (("MAX_RELATIONS", "relation_bound"), ("MAX_REQUIREMENTS", "requirement_bound")):
            with self.subTest(constant=constant), mock.patch.object(change_requirements, constant, 1):
                scope = self.assert_selection_unchanged(head)
                limited = self.advisory(scope)
                self.assertEqual(scope["kind"], "focused")
                self.assertEqual(limited["status"], "partial")
                self.assertFalse(limited["complete"])
                self.assertTrue(any(row["code"] == code for row in limited["diagnostics"]))
                if constant == "MAX_REQUIREMENTS":
                    self.assertEqual(len(limited["requirements"]), 1)

    def test_adapter_exception_invalid_type_and_unserializable_value_are_isolated(self):
        from agentos import change_requirements
        head = self.change_source()
        with mock.patch.object(test_impact, "_with_change_requirements", side_effect=lambda root, manifest, scope: scope):
            original = self.scope(head)
        for value in (RuntimeError("fixture advisory failed"), [], {"bad": {"not", "JSON"}}, {"bad": float("nan")}):
            with self.subTest(value=type(value).__name__):
                options = {"side_effect": value} if isinstance(value, Exception) else {"return_value": value}
                with mock.patch.object(change_requirements, "observe", **options):
                    observed = self.scope(head)
                self.assertEqual(encoded({key: row for key, row in observed.items()
                                          if key != "change_requirements"}), encoded(original))
                advisory = observed["change_requirements"]
                self.assertEqual(advisory["scope"], "partial")
                self.assertEqual(advisory["status"], "unavailable")
                self.assertFalse(advisory["complete"])
                self.assertEqual(advisory["requirements"], [])
                self.assertEqual(advisory["binding"]["head_commit"], head)
                self.assertTrue(advisory["diagnostics"])
                json.dumps(observed)

    def test_missing_adapter_and_broken_catalog_do_not_add_a_gate_refusal(self):
        head = self.change_source()
        with mock.patch.dict(sys.modules, {"agentos.change_requirements": None}):
            unavailable = self.assert_selection_unchanged(head)
        self.assertEqual(unavailable["kind"], "focused")
        self.assertEqual(unavailable["change_requirements"]["status"], "unavailable")
        self.write(CATALOG, "not JSON")
        self.base = self.commit("broken baseline catalog")
        self.write(SOURCE, "def produce():\n    return {'value': 3}\n")
        head = self.commit("change with unavailable catalog")
        observed = self.assert_selection_unchanged(head)
        self.assertEqual(observed["kind"], "focused")
        self.assertEqual(observed["change_requirements"]["status"], "unavailable")

    def test_manifest_failure_retains_original_refusal_and_never_calls_adapter(self):
        from agentos import change_requirements
        with mock.patch.object(test_impact, "generate_manifest", side_effect=ValueError("fixture bad tree")), \
                mock.patch.object(change_requirements, "observe", side_effect=AssertionError("no trusted manifest")) as observe:
            result = self.assert_selection_unchanged(self.base)
        self.assertEqual(result["reason"], "impact_classification_unavailable")
        self.assertNotIn("change_requirements", result)
        observe.assert_not_called()

    def test_real_plan_transport_binds_composed_schema_and_consumer_without_running_checks(self):
        self.git("checkout", "-qb", "schema-change")
        self.write(SCHEMA_SOURCE, "FIELDS = ('value', 'extra')\n")
        schema_head = self.commit("extend fixture schema")
        self.git("checkout", "-qb", "advanced-base", self.base)
        self.write(CONSUMER, "def consume(value):\n    return value.get('extra', value['value'])\n")
        composed_base = self.commit("advance base consumer")
        self.git("merge", "--no-ff", "--no-edit", schema_head)
        composed = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", "HEAD^1"), composed_base)
        self.assertIn("extra", self.git("show", f"{composed}:{SCHEMA_SOURCE}"))
        self.assertIn("value.get", self.git("show", f"{composed}:{CONSUMER}"))
        scope = self.assert_selection_unchanged(composed, base=composed_base)
        self.assertIn(("verify_schema_compatibility", CONSUMER), self.actions(self.advisory(scope)))
        # The child runs the real argparse/JSON --plan route. Only its repository
        # roots and host capability probe are replaced with disposable inputs.
        bootstrap = """import sys
from pathlib import Path
from agentos import release_checks
from tools import release_gate
root = Path(sys.argv[1])
release_checks.DRIVER_ROOT = root
release_gate.ROOT = root
release_gate.host_inapplicable_checks = lambda modules: {}
def refused(*args, **kwargs):
    raise AssertionError('--plan must not execute checks')
release_gate.run_checks = release_gate.release_checks = release_gate.isolated_check = refused
raise SystemExit(release_gate.main(sys.argv[2:]))
"""
        result = subprocess.run([sys.executable, "-B", "-c", bootstrap, str(self.root), "--plan", "--base", composed_base],
                                cwd=self.root, env={**os.environ, "PYTHONPATH": str(ROOT)},
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(plan["schema"], "agentos.release-plan.v1")
        self.assertEqual((plan["commit"], plan["declarations_commit"], plan["base_commit"]),
                         (composed, composed, composed_base))
        self.assertEqual(encoded(plan["scope"]), encoded(scope))
        self.assertEqual(plan["scope"]["change_requirements"]["binding"]["head_commit"], composed)
        self.assertNotEqual(composed, schema_head)


if __name__ == "__main__":
    unittest.main()
