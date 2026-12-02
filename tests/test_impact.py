"""Base-bound repository index and impact dossier coverage."""

import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

from agentos.ids import content_digest
from agentos.impact import (
    IMPACT_DOSSIER_FORMAT,
    PROVENANCE_LAYER_NAME,
    evaluate_impact_cases,
    evidence_digest,
    impact_evidence_from_index,
    record_impact_dossier,
)
from agentos import repository_index as repository_index_module
from agentos.repository_index import (
    RepositoryIndexError,
    build_repository_index,
    validate_repository_index,
)
from agentos.test_impact import plan_test_impact
from tests.factories import NativeGraphCase


class RepositoryIndexFixture:
    """A committed fixture repository under a private state root."""

    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "repo"
        self.state = Path(self.temp.name) / "state"
        self.root.mkdir()
        self.previous_state = os.environ.get("AGENTOS_STATE_ROOT")
        os.environ["AGENTOS_STATE_ROOT"] = self.state.as_posix()
        self.addCleanup(self._restore_state)
        self._git("init", "-q")
        self._git("config", "user.email", "fixture@example.com")
        self._git("config", "user.name", "Fixture")
        self.write("pyproject.toml", """
[project]
name = "fixture"
version = "1.0"
dependencies = []
[project.scripts]
fixture = "pkg.a:alpha"
[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"
[tool.setuptools.packages.find]
include = ["pkg*"]
""")
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": [["test_a"]],
            "hermetic_modules": ["test_a"],
        }))
        self.write("tools/test_gate.py", "REGISTERED = True\n")
        self.write("pkg/__init__.py", "from .a import alpha\n")
        self.write("pkg/a.py", """from pkg.b import beta

__all__ = ["alpha"]

def alpha(value):
    return beta(value)

def shared():
    return "a"
""")
        self.write("pkg/b.py", """from pkg.a import alpha

def beta(value):
    return value + 1 + shared() * 0

def shared():
    return alpha(0)
""")
        self.write("tests/test_a.py", """from pkg.a import alpha

def test_alpha():
    assert alpha(1) == 2

REFERENCE_ONLY = "beta"
""")
        self.write("generated/client_generated.py", "# generated; do not edit\n")
        self.write("vendor/lib.py", "def vendored():\n    return 1\n")
        self.write("Sources/App.swift", "struct App {}\n")
        self.write("web/app.js", "export const app = true;\n")
        self.write("Makefile", "all:\n\t@true\n")
        self._commit("fixture")

    def _restore_state(self):
        if self.previous_state is None:
            os.environ.pop("AGENTOS_STATE_ROOT", None)
        else:
            os.environ["AGENTOS_STATE_ROOT"] = self.previous_state

    def _git(self, *args):
        return subprocess.run(
            ["/usr/bin/git", *args], cwd=self.root,
            check=True, text=True, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ).stdout.strip()

    def write(self, relative, content):
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def _commit(self, message):
        self._git("add", ".")
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "HEAD")

    def index(self, commit=None, identity="fixture/repository"):
        return build_repository_index(
            self.root, commit or self._git("rev-parse", "HEAD"),
            repository_identity=identity,
        )


class RepositoryIndexTest(RepositoryIndexFixture, unittest.TestCase):
    def test_reference_projection_keeps_impact_selection_without_loading_dossier(self):
        from agentos import test_impact
        from agentos.manifest import generate_manifest
        base = self._git("rev-parse", "HEAD")
        self.write("tests/test_loader.py", '''from importlib.util import spec_from_file_location
loaded = spec_from_file_location("fixture", "pkg/a.py")
def test_loaded():
    return loaded.alpha(1)
''')
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": [["test_a", "test_loader"]],
            "hermetic_modules": ["test_a", "test_loader"],
        }))
        self.write("pkg/a.py", (self.root / "pkg/a.py").read_text().replace(
            "return beta(value)", "return beta(value) + 1"))
        head = self._commit("change alpha and retain loader references")
        entries = generate_manifest(self.root, base, head).entries
        full = self.index(head)
        with mock.patch.object(test_impact, "build_repository_index", return_value=full):
            expected = plan_test_impact(self.root, base, head, entries, [])
        for path in (self.state / "repository-index/files").glob("*.json"):
            cached = json.loads(path.read_text())
            if cached.get("facts", {}).get("path") == "tests/test_loader.py":
                cached["facts"]["references"] = []  # Invalid digest must force source re-observation.
                path.write_text(json.dumps(cached))
        read = repository_index_module._read_json
        def file_cache_only(path):
            self.assertNotEqual(path.parent.name, "snapshots")
            return read(path)
        with mock.patch.object(repository_index_module, "_read_json", side_effect=file_cache_only):
            actual = plan_test_impact(self.root, base, head, entries, [])
        self.assertEqual(actual.to_event(), expected.to_event())
        self.assertEqual(actual.commands, expected.commands)

    def test_canonical_python_registry_boundary_and_unknown_facts(self):
        before = self._git("status", "--porcelain=v1", "--untracked-files=all")
        first = self.index()
        second = self.index()

        self.assertEqual(first, second)
        self.assertEqual(first["digest"], second["digest"])
        self.assertEqual(before, self._git(
            "status", "--porcelain=v1", "--untracked-files=all"))
        self.assertIn("pkg.a", {item["module"] for item in first["modules"]})
        alpha = next(item for item in first["symbols"]
                     if item["qualified_name"] == "pkg.a.alpha")
        self.assertEqual(alpha["location"]["line"], 5)
        self.assertIn("pkg.a.alpha", {
            item["qualified_name"] for item in first["public_interfaces"]})
        self.assertTrue(any(item["module"] == "pkg.b"
                            for item in first["imports"]))
        self.assertTrue(any(item["target"] == "beta"
                            for item in first["call_candidates"]))
        self.assertTrue(any(item["name"] == "beta"
                            for item in first["reference_candidates"]))
        self.assertEqual(first["dependency_cycles"], [["pkg.a", "pkg.b"]])
        self.assertEqual(first["registries"]["packaging"]["name"], "fixture")
        self.assertEqual(first["registries"]["build"]["backend"],
                         "setuptools.build_meta")
        self.assertEqual(first["registries"]["tests"]["registered_modules"],
                         ["test_a"])
        self.assertTrue(any(item["test"] == "tests/test_a.py"
                            and item["source"] == "pkg/a.py"
                            for item in first["test_consumers"]))
        self.assertEqual({item["kind"] for item in first["boundaries"]},
                         {"generated", "vendored"})
        unsupported = {(item["kind"], item["path"])
                       for item in first["unsupported_regions"]}
        self.assertIn(("unsupported_language", "Sources/App.swift"), unsupported)
        self.assertIn(("unsupported_language", "web/app.js"), unsupported)
        self.assertIn(("unsupported_build_declaration", "Makefile"), unsupported)
        self.assertTrue(any(item["kind"] == "ambiguous_call_target"
                            and item["target"] == "shared"
                            for item in first["ambiguous_facts"]))

    def test_changed_blob_invalidates_snapshot_and_unchanged_files_are_reused(self):
        first = self.index()
        cached_before = set((self.state / "repository-index" / "files").glob("*.json"))
        old_a = next(item for item in first["modules"] if item["path"] == "pkg/a.py")
        old_b = next(item for item in first["modules"] if item["path"] == "pkg/b.py")
        self.write("pkg/a.py", "from pkg.b import beta\n\ndef alpha(value):\n    return beta(value) + 1\n")
        changed_commit = self._commit("change a")
        changed = self.index(changed_commit)
        new_a = next(item for item in changed["modules"] if item["path"] == "pkg/a.py")
        new_b = next(item for item in changed["modules"] if item["path"] == "pkg/b.py")

        self.assertNotEqual(first["binding"]["tree_digest"],
                            changed["binding"]["tree_digest"])
        self.assertNotEqual(first["digest"], changed["digest"])
        self.assertNotEqual(old_a["content_digest"], new_a["content_digest"])
        self.assertEqual(old_b["content_digest"], new_b["content_digest"])
        cached_after = set((self.state / "repository-index" / "files").glob("*.json"))
        self.assertEqual(len(cached_after - cached_before), 1)
        self.assertEqual(changed, self.index(changed_commit))

    def test_small_cache_ceiling_evicts_least_recently_used_entries(self):
        first_commit = self._git("rev-parse", "HEAD")
        self.index(first_commit)
        cache = self.state / "repository-index"
        first_snapshot = next((cache / "snapshots").glob("*.json"))
        self.write("pkg/a.py", "from pkg.b import beta\n\ndef alpha(value):\n    return beta(value) + 1\n")
        second_commit = self._commit("change a")

        with mock.patch.dict(os.environ, {"AGENTOS_REPOSITORY_INDEX_CACHE_BYTES": "20000"}):
            second = self.index(second_commit)
            total = sum(
                item.stat().st_size for subdirectory in ("files", "snapshots")
                for item in (cache / subdirectory).glob("*.json"))
            self.assertLessEqual(total, 20000)

            new_snapshots = set((cache / "snapshots").glob("*.json")) - {first_snapshot}
            self.assertEqual(len(new_snapshots), 1)
            newest_snapshot = next(iter(new_snapshots))
            self.assertFalse(first_snapshot.exists())

            with mock.patch.object(
                repository_index_module, "_show",
                side_effect=AssertionError("rebuild attempted on a cache hit"),
            ):
                reused = self.index(second_commit)
            self.assertEqual(reused, second)
            self.assertTrue(newest_snapshot.exists())

        evictions = json.loads((cache / "evictions.json").read_text(encoding="utf-8"))
        self.assertGreater(evictions["count"], 0)
        self.assertGreater(evictions["bytes"], 0)
        self.assertIn("last_at", evictions)
        first_count, first_bytes = evictions["count"], evictions["bytes"]

        self.write("pkg/b.py", "def beta(value):\n    return value + 2\n")
        third_commit = self._commit("change b")
        with mock.patch.dict(os.environ, {"AGENTOS_REPOSITORY_INDEX_CACHE_BYTES": "20000"}):
            self.index(third_commit)

        evictions = json.loads((cache / "evictions.json").read_text(encoding="utf-8"))
        self.assertGreater(evictions["count"], first_count)
        self.assertGreater(evictions["bytes"], first_bytes)

    def test_default_ceiling_evicts_nothing_for_a_small_cache(self):
        first_commit = self._git("rev-parse", "HEAD")
        self.index(first_commit)
        self.write("pkg/a.py", "from pkg.b import beta\n\ndef alpha(value):\n    return beta(value) + 1\n")
        second_commit = self._commit("change a")
        cache = self.state / "repository-index"
        before = {p.name for p in cache.rglob("*.json")}

        self.index(second_commit)

        after = {p.name for p in cache.rglob("*.json")}
        self.assertLessEqual(before, after)
        self.assertFalse((cache / "evictions.json").exists())

    def test_successful_cache_hits_refresh_recency_for_files_and_snapshots(self):
        first_commit = self._git("rev-parse", "HEAD")
        self.index(first_commit)
        cache = self.state / "repository-index"
        snapshot_path = next((cache / "snapshots").glob("*.json"))
        b_cache = next(
            candidate for candidate in (cache / "files").glob("*.json")
            if json.loads(candidate.read_text(encoding="utf-8"))["path"] == "pkg/b.py")
        stale = time.time() - 100000
        os.utime(snapshot_path, (stale, stale))
        os.utime(b_cache, (stale, stale))

        self.index(first_commit)
        self.assertGreater(snapshot_path.stat().st_mtime, stale)
        self.assertAlmostEqual(b_cache.stat().st_mtime, stale, delta=1.0)

        self.write("pkg/a.py", "from pkg.b import beta\n\ndef alpha(value):\n    return beta(value) + 1\n")
        second_commit = self._commit("change a")
        self.index(second_commit)
        self.assertGreater(b_cache.stat().st_mtime, stale)

    def test_recently_read_entry_survives_ahead_of_unused_entry(self):
        cache = self.state / "repository-index"
        ri = repository_index_module

        ri._cached_python(cache, "pkg/old.py", "oid-old", "def old():\n    return 1\n")
        ri._cached_python(cache, "pkg/unused.py", "oid-unused", "def unused():\n    return 2\n")
        files_dir = cache / "files"
        by_path = {
            json.loads(candidate.read_text(encoding="utf-8"))["path"]: candidate
            for candidate in files_dir.glob("*.json")
        }
        old_entry = by_path["pkg/old.py"]
        unused_entry = by_path["pkg/unused.py"]
        baseline = time.time() - 100000
        os.utime(old_entry, (baseline, baseline))
        os.utime(unused_entry, (baseline + 10, baseline + 10))

        ri._cached_python(cache, "pkg/old.py", "oid-old", "def old():\n    return 1\n")
        self.assertGreater(old_entry.stat().st_mtime, unused_entry.stat().st_mtime)

        ri._cached_python(cache, "pkg/new.py", "oid-new", "def new():\n    return 1\n")
        new_entry = next(
            candidate for candidate in files_dir.glob("*.json")
            if json.loads(candidate.read_text(encoding="utf-8"))["path"] == "pkg/new.py")
        total = old_entry.stat().st_size + unused_entry.stat().st_size + new_entry.stat().st_size
        new_entry.unlink()

        with mock.patch.dict(
            os.environ, {"AGENTOS_REPOSITORY_INDEX_CACHE_BYTES": str(total - 1)},
        ):
            ri._cached_python(cache, "pkg/new.py", "oid-new", "def new():\n    return 1\n")

        remaining = {candidate.name for candidate in files_dir.glob("*.json")}
        self.assertIn(old_entry.name, remaining)
        self.assertIn(new_entry.name, remaining)
        self.assertNotIn(unused_entry.name, remaining)

        evictions = json.loads((cache / "evictions.json").read_text(encoding="utf-8"))
        self.assertEqual(evictions["count"], 1)
        self.assertGreater(evictions["bytes"], 0)

    def test_oversized_protected_entry_survives_eviction(self):
        first_commit = self._git("rev-parse", "HEAD")
        cache = self.state / "repository-index"

        with mock.patch.dict(os.environ, {"AGENTOS_REPOSITORY_INDEX_CACHE_BYTES": "1"}):
            self.index(first_commit)

        snapshot_files = list((cache / "snapshots").glob("*.json"))
        self.assertEqual(len(snapshot_files), 1)
        self.assertGreater(snapshot_files[0].stat().st_size, 1)
        self.assertEqual(list((cache / "files").glob("*.json")), [])

        evictions = json.loads((cache / "evictions.json").read_text(encoding="utf-8"))
        self.assertGreater(evictions["count"], 0)
        self.assertGreater(evictions["bytes"], 0)

    def test_foreign_schema_repository_tree_and_tampering_never_satisfy(self):
        index = self.index()
        tampered = json.loads(json.dumps(index))
        tampered["schema_version"] = 999
        with self.assertRaises(RepositoryIndexError):
            validate_repository_index(tampered)
        tampered = json.loads(json.dumps(index))
        tampered["modules"][0]["path"] = "stale.py"
        with self.assertRaises(RepositoryIndexError):
            validate_repository_index(tampered)

        snapshot_path = next(
            (self.state / "repository-index" / "snapshots").glob("*.json"))
        stale_cache = json.loads(snapshot_path.read_text(encoding="utf-8"))
        stale_cache["schema_version"] = 999
        stale_cache["digest"] = content_digest({
            key: value for key, value in stale_cache.items() if key != "digest"})
        snapshot_path.write_text(json.dumps(stale_cache), encoding="utf-8")
        self.assertEqual(self.index(), index)

        foreign = self.index(identity="other/repository")
        self.assertNotEqual(index["binding"], foreign["binding"])
        self.assertNotEqual(index["digest"], foreign["digest"])
        self.write("pkg/new.py", "VALUE = 1\n")
        moved = self._commit("new tree")
        self.assertNotEqual(index["digest"], self.index(moved)["digest"])
        with self.assertRaises(RepositoryIndexError):
            build_repository_index(
                self.root, moved, repository_identity="fixture/repository",
                tree_digest=index["binding"]["tree_digest"])

    def test_changed_symbol_test_impact_consumes_the_shared_index(self):
        base = self._git("rev-parse", "HEAD")
        self.write("pkg/a.py", """from pkg.b import beta

def alpha(value):
    return beta(value) + 10
""")
        head = self._commit("change callable")
        plan = plan_test_impact(
            self.root, base, head,
            [{
                "old_path": "pkg/a.py", "new_path": "pkg/a.py",
                "before": {"present": True, "mode": "100644"},
                "after": {"present": True, "mode": "100644"},
            }],
            declared_commands=(),
        )

        self.assertEqual(plan.source_paths, ("pkg/a.py",))
        self.assertIn("alpha", plan.changed_symbols)
        self.assertEqual([item.module for item in plan.selected], ["test_a"])
        self.assertIsNone(plan.architecture_map_digest)

    def _mission_contract_plan(self, path, content):
        self.write("tests/test_mission_contract.py", "def test_census():\n    assert True\n")
        self.write("agentos/__init__.py", "")
        self.write("agentos/service.py", "VALUE = 1\n")
        self.write("docs/guide.md", "# Guide\n")
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": [["test_a", "test_mission_contract"]],
            "hermetic_modules": ["test_a", "test_mission_contract"],
        }))
        self._git("add", ".")
        self._git("commit", "-q", "--allow-empty", "-m", "register mission contract")
        base = self._git("rev-parse", "HEAD")
        self.write(path, content)
        head = self._commit("change " + path)
        return plan_test_impact(
            self.root, base, head,
            [{
                "old_path": path, "new_path": path,
                "before": {"present": True, "mode": "100644"},
                "after": {"present": True, "mode": "100644"},
            }], declared_commands=())

    def test_agentos_python_change_selects_mission_contract(self):
        plan = self._mission_contract_plan("agentos/service.py", "VALUE = 2\n")
        additions = {item.module: item for item in plan.additions}
        self.assertIn("test_mission_contract", additions)
        self.assertEqual(
            additions["test_mission_contract"].reasons,
            ("agentos/service.py:repository_gate:mission_get_census",))

    def test_docs_or_tools_change_does_not_select_mission_contract(self):
        for path, content in (("docs/guide.md", "# Guide v2\n"),
                              ("tools/test_gate.py", "REGISTERED = False\n")):
            with self.subTest(path=path):
                plan = self._mission_contract_plan(path, content)
                self.assertNotIn("test_mission_contract",
                                 [item.module for item in plan.selected])

    def test_mapped_focused_tests_extend_fallback_and_publish_map_identity(self):
        self.write("tests/test_mapped.py", "def test_mapped():\n    assert True\n")
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": [["test_a", "test_mapped"]],
            "hermetic_modules": ["test_a", "test_mapped"],
        }))
        base = self._commit("register mapped test")
        self.write("pkg/a.py", """from pkg.b import beta

def alpha(value):
    return beta(value) + 10
""")
        head = self._commit("change mapped module")
        module_map = {
            "version": 7, "digest": "sha256:map-fixture",
            "modules": [{
                "path": "pkg/a.py",
                "focused_test_modules": ["test_mapped"],
            }],
        }
        with mock.patch(
                "agentos.test_impact.load_architecture_module_map",
                return_value=module_map):
            plan = plan_test_impact(
                self.root, base, head,
                [{
                    "old_path": "pkg/a.py", "new_path": "pkg/a.py",
                    "before": {"present": True, "mode": "100644"},
                    "after": {"present": True, "mode": "100644"},
                }], declared_commands=())

        self.assertEqual([item.module for item in plan.selected],
                         ["test_a", "test_mapped"])
        self.assertEqual([item.module for item in plan.additions],
                         ["test_a", "test_mapped"])
        self.assertIn("pkg/a.py:architecture_map_focus",
                      plan.selected[1].reasons)
        self.assertEqual(plan.to_event()["architecture_map"], {
            "version": 7, "digest": "sha256:map-fixture"})


class RepositoryIndexDossierTest(RepositoryIndexFixture, NativeGraphCase):
    """The index-driven impact dossier, recorded on the native graph."""

    def test_index_drives_impact_and_repeatable_static_characterization(self):
        index = self.index()
        manifest = {"entries": [{"old_path": "pkg/a.py", "new_path": "pkg/a.py"}]}
        manifest_digest = evidence_digest(manifest)
        dependency, tests = impact_evidence_from_index(
            index, manifest_digest=manifest_digest)
        provenance = {
            "binding": {**dependency["binding"]}, "facts": [],
        }
        provenance["evidence_digest"] = evidence_digest(provenance)
        binding = {
            **dependency["binding"],
            "dependency_evidence_digest": evidence_digest(dependency),
            "test_evidence_digest": evidence_digest(tests),
            "artifact_provenance_digest": evidence_digest(provenance),
        }
        reported_sources = sorted({
            item["consumer"] for item in index["dependencies"]
            if item["dependency"] == "pkg/a.py"
            and not item["consumer"].startswith("tests/")
        })
        reported_tests = sorted({
            item["test"] for item in index["test_consumers"]
            if item["source"] == "pkg/a.py"
        })
        characterization = {
            "id": "static-fixture",
            "source_expected": ["pkg/b.py", "dynamic.py"],
            "source_reported": reported_sources,
            "source_universe": [
                "pkg/__init__.py", "pkg/b.py", "dynamic.py"],
            "test_expected": ["tests/test_a.py"],
            "test_reported": reported_tests,
            "test_universe": ["tests/test_a.py"],
        }
        result = record_impact_dossier(
            self.graph, proposed_candidate=binding, observed_candidate=binding,
            changed_manifest=manifest, manifest_digest=manifest_digest,
            repository_identity=binding["repository_identity"],
            base_commit=binding["base_commit"], tree_digest=binding["tree_digest"],
            artifact_provenance=provenance, repository_index=index,
            evaluation_cases=[characterization],
        )

        self.assertEqual(result["status"], "recorded")
        source = result["dossier"]["layers"]["source_consumers"]
        self.assertIn("pkg/b.py", source["facts"]["affected_source_paths"])
        kinds = {item["kind"] for item in source["unsupported_regions"]}
        self.assertIn("unsupported_language", kinds)
        measured = result["dossier"]["evaluation"]["source_consumer"]
        self.assertEqual((measured["true_positives"], measured["false_positives"],
                          measured["false_negatives"]), (1, 1, 1))
        self.assertEqual(
            result["dossier"]["evaluation"],
            evaluate_impact_cases([characterization]),
        )


class ImpactDossierTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.repository = "acme/project"
        self.base = "a" * 40
        self.tree = "sha256:" + "b" * 64
        self.manifest = {
            "format": "fixture-manifest", "base_commit": self.base,
            "entries": [{"new_path": "src/a.py", "old_path": "src/a.py",
                         "generated": False}],
        }
        self.manifest_digest = evidence_digest(self.manifest)

    def evidence(self, facts=(), **extra):
        value = {
            "binding": {
                "repository_identity": self.repository,
                "base_commit": self.base,
                "tree_digest": self.tree,
                "manifest_digest": self.manifest_digest,
            },
            "facts": list(facts),
            **extra,
        }
        value["evidence_digest"] = evidence_digest(value)
        return value

    def inputs(self, *, dependency=(), tests=(), provenance=(),
               dependency_extra=None, test_extra=None):
        dependency_evidence = self.evidence(
            dependency, **(dependency_extra or {}))
        test_evidence = self.evidence(tests, **(test_extra or {}))
        artifact_provenance = self.evidence(provenance)
        binding = {
            "repository_identity": self.repository,
            "base_commit": self.base,
            "tree_digest": self.tree,
            "manifest_digest": self.manifest_digest,
            "dependency_evidence_digest": evidence_digest(dependency_evidence),
            "test_evidence_digest": evidence_digest(test_evidence),
            "artifact_provenance_digest": evidence_digest(artifact_provenance),
        }
        return {
            "proposed_candidate": dict(binding, kind="proposed"),
            "observed_candidate": dict(binding, kind="observed"),
            "changed_manifest": self.manifest,
            "manifest_digest": self.manifest_digest,
            "repository_identity": self.repository,
            "base_commit": self.base,
            "tree_digest": self.tree,
            "dependency_evidence": dependency_evidence,
            "test_evidence": test_evidence,
            "artifact_provenance": artifact_provenance,
        }

    def record(self, **overrides):
        supplied = self.inputs(
            dependency=overrides.pop("dependency", ()),
            tests=overrides.pop("tests", ()),
            provenance=overrides.pop("provenance", ()),
            dependency_extra=overrides.pop("dependency_extra", None),
            test_extra=overrides.pop("test_extra", None),
        )
        supplied.update(overrides)
        return record_impact_dossier(self.graph, **supplied)

    def test_records_one_versioned_deterministically_bound_evidence(self):
        result = self.record(dependency=[{
            "dependency": "src/a.py", "consumer": "src/b.py",
            "kind": "import", "confidence": .9, "evidence": "b.py:1",
        }])
        self.assertEqual(result["status"], "recorded")
        nodes = self.graph.nodes_of_type("Evidence")
        self.assertEqual(len(nodes), 1)
        payload = nodes[0].payload
        self.assertEqual(payload["format"], IMPACT_DOSSIER_FORMAT)
        self.assertEqual(payload["format_version"], 1)
        self.assertEqual(
            payload["binding"]["binding_digest"],
            content_digest({key: value for key, value in payload["binding"].items()
                            if key != "binding_digest"}),
        )
        for layer in payload["layers"].values():
            self.assertEqual(layer["evidence_digest"], evidence_digest(layer))
        self.assertEqual(payload["dossier_digest"], content_digest({
            key: value for key, value in payload.items() if key != "dossier_digest"}))

    def test_direct_and_transitive_consumers_are_reached_once_with_evidence(self):
        result = self.record(dependency=[
            {"dependency": "src/a.py", "consumer": "src/b.py",
             "confidence": .9, "evidence": "b imports a"},
            {"dependency": "src/b.py", "consumer": "src/c.py",
             "confidence": .8, "evidence": "c imports b"},
            {"dependency": "src/a.py", "consumer": "src/c.py",
             "confidence": .7, "evidence": "c also imports a"},
        ])
        source = result["dossier"]["layers"]["source_consumers"]
        self.assertEqual([item["path"] for item in source["facts"]["consumers"]],
                         ["src/b.py", "src/c.py"])
        by_path = {item["path"]: item for item in source["facts"]["consumers"]}
        self.assertEqual(by_path["src/b.py"]["relationship"], "direct")
        self.assertEqual(by_path["src/c.py"]["relationship"], "direct")
        self.assertEqual(by_path["src/b.py"]["relationship_evidence"][0]["evidence"],
                         "b imports a")

    def test_cycle_terminates_and_cap_names_omitted_region(self):
        cycle = self.record(dependency=[
            {"dependency": "src/a.py", "consumer": "src/b.py"},
            {"dependency": "src/b.py", "consumer": "src/a.py"},
        ])
        source = cycle["dossier"]["layers"]["source_consumers"]
        self.assertEqual(source["facts"]["consumer_count"], 1)
        self.assertEqual(len(source["facts"]["cycles"]), 1)

        capped = self.record(dependency=[
            {"dependency": "src/a.py", "consumer": "src/b.py"},
            {"dependency": "src/a.py", "consumer": "src/c.py"},
        ], traversal_cap=1)
        source = capped["dossier"]["layers"]["source_consumers"]
        self.assertTrue(source["truncated"])
        self.assertEqual(source["truncation"]["omitted_count"], 1)
        self.assertIn("src/c.py", source["truncation"]["omitted_paths"])
        self.assertIn("traversal_cap", {item["kind"] for item in source["unsupported_regions"]})

    def test_dynamic_unknown_is_unsupported_not_a_consumer(self):
        result = self.record(
            dependency=[{"dependency": "src/a.py", "consumer": "src/known.py"}],
            dependency_extra={"dynamic_references": [{
                "source": "src/a.py", "expression": "import_module(name)",
                "possible_consumer": "src/unknown.py",
            }]},
        )
        source = result["dossier"]["layers"]["source_consumers"]
        self.assertNotIn("src/unknown.py", source["facts"]["affected_source_paths"])
        self.assertIn("unresolved_dynamic_reference",
                      {item["kind"] for item in source["unsupported_regions"]})

    def test_generated_change_is_named_without_inventing_generated_internals(self):
        self.manifest["entries"][0]["generated"] = True
        self.manifest_digest = evidence_digest(self.manifest)
        result = self.record(dependency=[
            {"dependency": "src/a.py", "consumer": "src/consumer.py",
             "evidence": "generator output imported"},
        ])
        source = result["dossier"]["layers"]["source_consumers"]
        effect = source["facts"]["generated_file_effects"][0]
        self.assertTrue(effect["generated"])
        self.assertFalse(effect["generated_internals_confirmed"])
        self.assertEqual(effect["available_dependency_evidence"][0]["path"],
                         "src/consumer.py")

    def test_test_coverage_is_separate_and_reports_uncovered_source(self):
        result = self.record(
            dependency=[{"dependency": "src/a.py", "consumer": "src/b.py"}],
            tests=[{"source": "src/a.py", "test": "tests/test_a.py",
                    "confidence": .95, "evidence": "test_a imports a"}],
        )
        layer = result["dossier"]["layers"]["test_coverage"]
        self.assertEqual(layer["facts"]["affected_tests"], ["tests/test_a.py"])
        self.assertEqual(layer["facts"]["uncovered_source_facts"], [{
            "source": "src/b.py", "reason": "no supported test evidence"}])

    def test_provenance_only_links_do_not_increase_code_impact(self):
        result = self.record(provenance=[{
            "from": "run-1", "to": "receipt-1", "kind": "produced",
        }])
        layers = result["dossier"]["layers"]
        provenance = layers["provenance_impact"]
        self.assertEqual(provenance["name"], PROVENANCE_LAYER_NAME)
        self.assertEqual(provenance["facts"]["consumer_count"], 0)
        self.assertEqual(provenance["facts"]["code_blast_radius"], 0)
        self.assertEqual(provenance["facts"]["affected_source_paths"], [])
        self.assertEqual(layers["source_consumers"]["facts"]["consumer_count"], 0)

    def test_any_binding_mismatch_refuses_before_graph_write(self):
        fields = (
            "repository_identity", "base_commit", "tree_digest",
            "manifest_digest", "dependency_evidence_digest",
        )
        for field in fields:
            with self.subTest(field=field):
                supplied = self.inputs()
                supplied["observed_candidate"][field] = "moved"
                result = record_impact_dossier(self.graph, **supplied)
                self.assertEqual(result["status"], "refused")
                self.assertFalse(result["recorded"])
        self.assertEqual(self.graph.nodes_of_type("Evidence"), [])

    def test_moved_base_is_explicit_stale_refusal_and_not_refreshed(self):
        supplied = self.inputs()
        supplied["observed_candidate"]["base_commit"] = "c" * 40
        result = record_impact_dossier(self.graph, **supplied)
        self.assertEqual(result["code"], "impact.stale_base")
        self.assertIn("not refreshed", result["message"])
        self.assertEqual(result["binding"]["base_commit"], self.base)
        self.assertEqual(self.graph.nodes_of_type("Evidence"), [])

    def test_evaluation_rates_and_advisory_non_authority_are_explicit(self):
        cases = [{
            "id": "direct", "source_expected": ["b"],
            "source_reported": ["b", "x"], "source_universe": ["b", "x"],
            "test_expected": ["test_b"], "test_reported": [],
            "test_universe": ["test_b", "test_x"],
        }]
        measured = evaluate_impact_cases(cases)
        self.assertEqual(measured["source_consumer"]["false_positives"], 1)
        self.assertEqual(measured["source_consumer"]["false_positive_rate"], 1.0)
        self.assertEqual(measured["test_coverage"]["false_negatives"], 1)
        self.assertEqual(measured["test_coverage"]["false_negative_rate"], 1.0)
        result = self.record(evaluation_cases=cases,
                             hard_policy_result={"allow": False})
        advisory = result["dossier"]["advisory"]
        self.assertFalse(advisory["creates_approval"])
        self.assertFalse(advisory["grants_authority"])
        self.assertFalse(advisory["overrides_hard_policy"])
        self.assertEqual(advisory["hard_policy_result"], {"allow": False})
        self.assertEqual(self.graph.nodes_of_type("Decision"), [])
        self.assertEqual(self.graph.nodes_of_type("Answer"), [])


if __name__ == "__main__":
    unittest.main()


class RepositoryIndexWriteTest(unittest.TestCase):
    """Concurrent writers of one index entry never trip over a shared temp file."""

    def test_threads_writing_one_entry_all_succeed(self):
        import threading
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "files" / "entry.json"
            errors = []
            start = threading.Barrier(8)

            def write(index):
                try:
                    start.wait()
                    for round_ in range(50):
                        repository_index_module._write_json(path, {"writer": index, "round": round_})
                except BaseException as exc:  # noqa: BLE001 - the test reports any failure
                    errors.append(exc)

            threads = [threading.Thread(target=write, args=(index,)) for index in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            self.assertIn(json.loads(path.read_text())["writer"], range(8))
            self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["entry.json"])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
