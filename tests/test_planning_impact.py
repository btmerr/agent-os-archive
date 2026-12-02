"""Hermetic planning use of base-bound impact Evidence."""

from __future__ import annotations

import json
from pathlib import Path
import unittest
from unittest import mock

from agentos.architecture_contract import ArchitectureContractError
from agentos.graph import GraphError
from agentos.ids import content_digest
from agentos.mission import validate_mission_payload
from agentos.architecture_contract import (
    SCHEMA, require_projection_binding, resolve_projection, store_projection)
from agentos.oracle.planner import (
    Planner,
    _proposal_impact_snapshot,
    observe_repository,
    planning_impact_context,
    planning_impact_snapshot,
    repository_impact_dossiers,
)
from agentos.oracle.transport import OracleTurn
from agentos.review_lenses import ReviewLensError
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.support import git


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class _ProposalTransport:
    engine_id = "stub"

    def __init__(self, proposal):
        self.proposal = proposal
        self.prompt = ""

    def run_turn(self, *, prompt="", **_kwargs):
        self.prompt = prompt
        return OracleTurn(
            "stub", "thread", json.dumps(self.proposal), 1, "")


class PlanningImpactTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        tests = self.root / "tests"
        tests.mkdir()
        (tests / "gate_manifest.json").write_text(json.dumps({
            "canonical_lanes": [[
                "test_logic", "test_build", "test_migration", "test_hazard",
            ]],
        }), encoding="utf-8")
        self.repository = {
            "root": self.root.as_posix(), "slug": "acme/project",
            "base_branch": "main", "base_commit": "a" * 40,
            "tree_digest": "tree-current",
        }

    def dossier(self, *, paths=("src/logic.py",), tests=("tests/test_logic.py",),
                consumers=(),
                unsupported=(), uncovered=(), truncated=False,
                base=None, tree=None):
        binding = {
            "repository_identity": (self.repository["slug"]
                                    or self.repository["root"]),
            "base_commit": base or self.repository["base_commit"],
            "tree_digest": tree or self.repository["tree_digest"],
            "manifest_digest": "manifest-current",
        }
        binding["binding_digest"] = content_digest(binding)
        source = {
            "facts": {
                "changed_source_paths": list(paths),
                "affected_source_paths": list(paths),
                "consumers": list(consumers),
            },
            "confidence": 1.0, "unsupported_regions": list(unsupported),
            "truncated": truncated,
            "truncation": {
                "cap": 1 if truncated else 500,
                "omitted_count": 1 if truncated else 0,
                "omitted_paths": ["src/omitted.py"] if truncated else [],
            },
        }
        coverage = {
            "facts": {
                "affected_tests": list(tests), "covered_source_facts": [],
                "uncovered_source_facts": list(uncovered),
            },
            "confidence": 1.0, "unsupported_regions": [],
            "truncated": False,
            "truncation": {"cap": None, "omitted_count": 0,
                           "omitted_paths": []},
        }
        dossier = {
            "format": "agentos-impact-dossier", "format_version": 1,
            "binding": binding,
            "layers": {
                "source_consumers": source,
                "test_coverage": coverage,
                "provenance_impact": {
                    "facts": {}, "confidence": 1.0,
                    "unsupported_regions": [], "truncated": False,
                    "truncation": {"cap": None, "omitted_count": 0,
                                   "omitted_paths": []},
                },
            },
        }
        dossier["dossier_digest"] = content_digest(dossier)
        return self.graph.put_node("Evidence", dossier, {"creator": "fixture"})

    def snapshot(self):
        return planning_impact_snapshot(
            self.graph, self.repository, repo_root=self.root.as_posix())

    def test_precise_symbol_paths_and_registered_lane_have_exact_references(self):
        self.dossier(paths=("src/logic.py", "src/consumer.py"))

        snapshot = self.snapshot()
        public = dict(snapshot)
        public.pop("_selected_envelope")
        proposal = {
            "writable_paths": ["src/logic.py", "src/consumer.py"],
            "verification_commands": [[
                "python3", "-m", "unittest", "tests.test_logic", "-v",
            ]],
            "excluded_scope": ["src/unrelated.py"],
        }
        before = json.loads(json.dumps(proposal))
        planned = _proposal_impact_snapshot(
            public, proposal, owner_text="Exclude src/unrelated.py",
            owner_authored=False)

        self.assertEqual(proposal, before)
        self.assertTrue(all(
            item["support"] == "impact_dossier"
            and item["reference"]["evidence_id"]
            and item["reference"]["dossier_path"].startswith("$.")
            for item in planned["writable_path_explanations"]
            + planned["verification_command_explanations"]))
        self.assertEqual(planned["exclusion_explanations"][0]["support"],
                         "owner_override")

    def test_build_target_and_migration_paths_keep_covering_lanes(self):
        self.dossier(
            paths=("Makefile", "db/migrations/004_add_index.py"),
            tests=("tests/test_build.py", "tests/test_migration.py"))

        snapshot = self.snapshot()

        self.assertEqual(
            [item["path"] for item in snapshot["build_or_migration_paths"]],
            ["Makefile", "db/migrations/004_add_index.py"])
        self.assertEqual(
            [item["argv"][3] for item in
             snapshot["suggested_verification_commands"]],
            ["tests.test_build", "tests.test_migration"])

    def test_common_name_flood_and_dynamic_edge_are_named_and_deferred(self):
        self.dossier(unsupported=(
            {"kind": "unresolved_common_name_flood", "symbol": "run"},
            {"kind": "unresolved_dynamic_reference",
             "expression": "import_module(name)"},
        ))

        snapshot = self.snapshot()
        kinds = {item["kind"] for item in snapshot["uncertainties"]}

        self.assertIn("unresolved_common_name_flood", kinds)
        self.assertIn("unresolved_dynamic_reference", kinds)
        self.assertTrue(all(
            item["deploy_gate_deferral"] for item in snapshot["uncertainties"]
            if item["kind"] in kinds))

    def test_missing_coverage_is_uncertainty_not_an_empty_claim(self):
        self.dossier(tests=(), uncovered=({
            "source": "src/logic.py", "reason": "no supported test evidence",
        },))

        snapshot = self.snapshot()

        self.assertEqual(snapshot["suggested_verification_commands"], [])
        self.assertIn("missing_test_coverage",
                      snapshot["deploy_gate_deferrals"])

    def test_hazardous_registered_lane_is_deferred_not_suggested(self):
        self.dossier(tests=("tests/test_hazard.py",))

        with mock.patch(
                "agentos.oracle.planner.verification_preflight."
                "hazardous_test_modules",
                return_value=frozenset({"test_hazard"})):
            snapshot = self.snapshot()

        self.assertEqual(snapshot["suggested_verification_commands"], [])
        self.assertIn("hazardous_test_lane",
                      snapshot["deploy_gate_deferrals"])

    def test_truncated_impact_defers_without_a_broad_command(self):
        self.dossier(truncated=True)

        snapshot = self.snapshot()

        self.assertTrue(snapshot["truncated"])
        self.assertIn("truncated_impact", snapshot["deploy_gate_deferrals"])
        self.assertNotIn(
            ["python3", "tools/test_gate.py"],
            [item["argv"] for item in
             snapshot["suggested_verification_commands"]])

    def test_owner_override_stays_exact_and_does_not_expand_scope(self):
        self.dossier()
        snapshot = self.snapshot()
        selected = snapshot.pop("_selected_envelope")
        proposal = {
            "writable_paths": ["src/logic.py", "src/owner_choice.py"],
            "verification_commands": [["custom", "owner-proof"]],
            "excluded_scope": [],
        }

        planned = _proposal_impact_snapshot(
            snapshot, proposal,
            owner_text="Change src/owner_choice.py and run custom owner-proof",
            owner_authored=False)

        self.assertIsNotNone(selected)
        self.assertEqual(proposal["writable_paths"],
                         ["src/logic.py", "src/owner_choice.py"])
        self.assertEqual(proposal["verification_commands"],
                         [["custom", "owner-proof"]])
        self.assertEqual(
            [item["item"] for item in planned["owner_overrides"]],
            ["src/owner_choice.py", ["custom", "owner-proof"]])

    def test_stale_dossier_is_not_selected_and_reuses_freshness_finding(self):
        stale = self.dossier(base="b" * 40)

        snapshot = self.snapshot()

        self.assertIsNone(snapshot["selected_dossier"])
        self.assertEqual(snapshot["freshness_candidate"]["evidence_id"],
                         stale.id)
        self.assertEqual(
            [item["code"] for item in snapshot["impact_preflight_findings"]],
            ["impact_dossier_stale"])

    def test_matching_dossiers_and_snapshot_are_deterministic(self):
        first = self.dossier(paths=("src/first.py",))
        second = self.dossier(paths=("src/second.py",))

        lookup = repository_impact_dossiers(self.graph, self.repository)
        one = self.snapshot()
        two = self.snapshot()

        self.assertEqual(
            [item["evidence_id"] for item in lookup["matching"]],
            [second.id, first.id])
        self.assertEqual(one, two)
        self.assertEqual(one["selected_dossier"]["evidence_id"], second.id)
        self.assertEqual([item["path"] for item in one["affected_source_paths"]],
                         ["src/second.py"])

    def test_each_advisory_reader_failure_is_independently_fail_open(self):
        projection = {"schema": "architecture-fixture", "facts": ["kept"]}
        failures = (
            ("repository_impact_dossiers", GraphError("graph.unavailable"),
             "impact_dossier", "architecture_projection", projection),
            ("repository_impact_dossiers", ReviewLensError("bad dossier"),
             "impact_dossier", "architecture_projection", projection),
            ("repository_impact_dossiers", OSError("graph unreadable"),
             "impact_dossier", "architecture_projection", projection),
            ("build_architecture_projection",
             ArchitectureContractError("architecture_contract.authority_drift"),
             "architecture_projection", "impact_dossier", None),
            ("build_architecture_projection", OSError("manifest unreadable"),
             "architecture_projection", "impact_dossier", None),
        )
        (self.root / ".git").mkdir()
        for reader, failure, failed_source, surviving_source, expected in failures:
            with self.subTest(reader=reader, failure=type(failure).__name__), \
                    mock.patch(f"agentos.oracle.planner.{reader}",
                               side_effect=failure), \
                    mock.patch(
                        "agentos.oracle.planner.build_architecture_projection",
                        return_value=projection) if reader != \
                            "build_architecture_projection" else mock.patch(
                                "agentos.oracle.planner.repository_impact_dossiers",
                                return_value={"matching": [], "stale": []}):
                snapshot = self.snapshot()

            self.assertEqual(
                snapshot["advisory_sources"][failed_source]["status"],
                "unknown")
            self.assertEqual(
                snapshot["advisory_sources"][surviving_source]["status"],
                "present" if expected is not None else "absent")
            if expected is not None:
                self.assertEqual(resolve_projection(
                    self.graph, snapshot["architecture_projection"]), expected)

        without_graph = planning_impact_snapshot(
            None, self.repository, repo_root=self.root.as_posix())
        self.assertEqual(without_graph["advisory_sources"]["impact_dossier"], {
            "status": "absent", "reason": "graph_not_available"})

    def test_store_dedupes_by_digest_and_resolves_the_full_projection(self):
        projection = {"schema": "architecture-fixture",
                      "module_map": {f"m{i}": ["x" * 100] * 50 for i in range(40)}}
        first = store_projection(self.graph, projection)
        second = store_projection(self.graph, dict(projection))
        self.assertEqual(first, second)
        self.assertEqual(first["stored"], "by_digest")
        self.assertLess(len(json.dumps(first)), 400)
        self.assertEqual(
            len([n for n in self.graph.nodes_of_type("Evidence", limit=50)
                 if n.payload.get("kind") == "architecture_projection"]), 1)
        self.assertEqual(resolve_projection(self.graph, first), projection)

    def test_resolved_projection_keeps_list_order_and_passes_its_binding_check(self):
        binding = {"repository_identity": "owner/repo", "base_commit": "a" * 40,
                   "tree_digest": "b" * 40}
        projection = {
            "schema": SCHEMA,
            "binding": {**binding, "binding_digest": content_digest(binding)},
            # Sorted by id, but not by their JSON text.
            "facts": [{"id": "a", "value": 2}, {"category": "c", "id": "b"}],
        }
        projection["projection_digest"] = content_digest(projection)
        resolved = resolve_projection(
            self.graph, store_projection(self.graph, projection))
        self.assertEqual(resolved, projection)
        require_projection_binding(resolved, binding)

    def test_resolve_passes_legacy_full_payloads_and_refuses_broken_references(self):
        full = {"schema": "architecture-fixture", "facts": ["inline"]}
        self.assertEqual(resolve_projection(self.graph, full), full)
        self.assertIsNone(resolve_projection(self.graph, None))
        self.assertIsNone(resolve_projection(self.graph, {
            "stored": "by_digest", "evidence_id": "missing", "projection_digest": "x"}))
        reference = store_projection(self.graph, full)
        self.assertIsNone(resolve_projection(self.graph, {**reference, "projection_digest": "tampered"}))
        self.assertIsNone(resolve_projection(None, reference))

    def test_present_advisory_content_is_preserved_under_its_labels(self):
        self.dossier()
        projection = {"schema": "architecture-fixture", "facts": ["kept"]}
        (self.root / ".git").mkdir()
        with mock.patch(
                "agentos.oracle.planner.build_architecture_projection",
                return_value=projection):
            snapshot = self.snapshot()

        context = planning_impact_context(snapshot)

        reference = snapshot["architecture_projection"]
        self.assertEqual(reference["stored"], "by_digest")
        self.assertEqual(resolve_projection(self.graph, reference), projection)
        self.assertEqual(
            snapshot["advisory_sources"]["impact_dossier"]["status"],
            "present")
        self.assertIn(json.dumps(
            projection, ensure_ascii=False, separators=(",", ":"),
            sort_keys=True), context)
        self.assertIn('"selected_dossier":{', context)
        self.assertEqual(context.count("Planning advisory —"), 2)

    def test_missing_manifest_and_authority_drift_are_explicitly_unknown(self):
        repository_root = self.root / "bare-content"
        repository_root.mkdir()
        git(repository_root, "init", "-q", "-b", "main")
        git(repository_root, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "--allow-empty", "-qm", "empty")
        repository = {
            **self.repository, "root": repository_root.as_posix(),
            "base_commit": git(repository_root, "rev-parse", "HEAD"),
            "tree_digest": git(repository_root, "rev-parse", "HEAD^{tree}"),
            "slug": None,
        }

        missing = planning_impact_snapshot(
            self.graph, repository, repo_root=repository_root.as_posix())
        self.assertEqual(
            missing["advisory_sources"]["architecture_projection"]["status"],
            "unknown")

        with mock.patch(
                "agentos.oracle.planner.build_architecture_projection",
                side_effect=ArchitectureContractError(
                    "architecture_contract.authority_drift")):
            drift = planning_impact_snapshot(
                self.graph, repository, repo_root=repository_root.as_posix())
        self.assertEqual(
            drift["advisory_sources"]["architecture_projection"], {
                "status": "unknown",
                "reason": "architecture_contract.authority_drift",
            })

    def test_git_only_repository_completes_a_schema_valid_planning_turn(self):
        repository_root = self.root / "git-only"
        repository_root.mkdir()
        git(repository_root, "init", "-q", "-b", "main")
        git(repository_root, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "--allow-empty", "-qm", "empty")
        body = {
            "goal": "Add a repository overview",
            "outcome": "README.md explains the repository",
            "why": "The empty repository needs an entry point",
            "included_scope": ["add README.md"],
            "excluded_scope": ["application code"],
            "writable_paths": ["README.md"],
            "verification_commands": [["python3", "-m", "unittest",
                                       "tests.test_planning_impact", "-v"]],
            "criteria_coverage": None,
            "network": False,
            "limits": {"timeout_seconds": 300, "max_files": 1,
                       "max_diff_lines": 100},
            "delivery": {"title": "Add repository overview"},
            "success_criteria": ["README.md explains the repository"],
            "risks": [], "size_judgment": "docs-only", "executor": None,
            "planning_effort": None, "reviewer_tier": None,
        }
        transport = _ProposalTransport({
            "kind": "proposal", "text": "Ready.", "mission": body})
        planner = Planner(self.graph, {"stub": transport}, {"stub"})

        result = planner.start(
            idea_text="Add a README to this empty repository.",
            repo_root=repository_root.as_posix(), engine="stub")

        self.assertEqual(result["state"], "SPEC_READY")
        self.assertEqual(validate_mission_payload(result["mission"]), [])
        for key in ("goal", "outcome", "why", "included_scope",
                    "excluded_scope", "writable_paths"):
            self.assertEqual(result["mission"][key], body[key])
        prompt_preamble, owner_text = transport.prompt.split(
            "Brian's rough idea:\n", 1)
        self.assertIn("Planning advisory — impact dossier evidence",
                      prompt_preamble)
        self.assertIn("Planning advisory — architecture projection evidence",
                      prompt_preamble)
        self.assertIn("Planning advisory — active gate obligations",
                      prompt_preamble)
        self.assertIn("Availability: unavailable", prompt_preamble)
        self.assertGreaterEqual(prompt_preamble.count("Availability: unknown"),
                                1)
        self.assertIn("Availability: absent", prompt_preamble)
        self.assertEqual(owner_text,
                         "Add a README to this empty repository.\n")
        recorded = self.graph.head_of(result["conversation_id"])
        self.assertEqual(recorded.payload["turns"][-1]["prompt"],
                         transport.prompt)
        self.assertEqual(
            recorded.payload["planning_gate_obligations"]["availability"],
            {"status": "unavailable", "reason": "not_found"})

    def test_initial_and_revision_prompts_retain_active_consumer_obligations(self):
        repository_root = self.root / "contract-repo"
        (repository_root / "agentos").mkdir(parents=True)
        (repository_root / "tests").mkdir()
        contract_source = (Path(__file__).resolve().parents[1] / "agentos" /
                           "gate_contracts.json")
        (repository_root / "agentos" / "gate_contracts.json").write_text(
            contract_source.read_text(encoding="utf-8"), encoding="utf-8")
        (repository_root / "tests" / "gate_manifest.json").write_text(
            json.dumps({"canonical_lanes": [["test_widget"]]}),
            encoding="utf-8")
        git(repository_root, "init", "-q", "-b", "main")
        git(repository_root, "add", ".")
        git(repository_root, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "contract fixture")
        self.repository = observe_repository(repository_root)
        self.dossier(
            paths=("agentos/seam.py",), tests=("tests/test_widget.py",),
            consumers=({"path": "agentos/consumer.py"},))
        body = {
            "goal": "Add the widget production module",
            "outcome": "agentos/widget.py provides the widget seam",
            "why": "The repository needs the widget seam",
            "included_scope": ["add agentos/widget.py and register it"],
            "excluded_scope": ["unrelated modules"],
            "writable_paths": [
                "agentos/widget.py", "agentos/architecture_modules.json",
                "tests/test_architecture_contract.py",
            ],
            "verification_commands": [[
                "python3", "-m", "unittest", "tests.test_architecture_contract",
                "-v",
            ]],
            "criteria_coverage": None, "network": False,
            "limits": {"timeout_seconds": 300, "max_files": 3,
                       "max_diff_lines": 200},
            "delivery": {"title": "Add widget module"},
            "success_criteria": [
                "The complete module-map entry and module_count pin are current"],
            "risks": [], "size_judgment": "small-code", "executor": None,
            "planning_effort": None, "reviewer_tier": None,
        }
        transport = _ProposalTransport({
            "kind": "proposal", "text": "Ready.", "mission": body})
        planner = Planner(self.graph, {"stub": transport}, {"stub"})
        idea_text = "Add a new agentos/widget.py production module."

        initial = planner.start(
            idea_text=idea_text, repo_root=repository_root.as_posix(),
            engine="stub")
        initial_prompt = transport.prompt
        initial_digest = initial_prompt.split("Digest: ", 1)[1].splitlines()[0]
        self.assertIn("architecture_module_map_completeness", initial_prompt)
        self.assertIn("agentos/consumer.py", initial_prompt)
        self.assertIn("tests/test_widget.py", initial_prompt)
        self.assertEqual(
            initial_prompt.split("Brian's rough idea:\n", 1)[1],
            idea_text + "\n")

        reply_text = "Keep the exact agentos/widget.py scope and consumer fixture."
        revised = planner.reply(
            conversation_id=initial["conversation_id"],
            user_message=reply_text)
        revision_prompt = transport.prompt
        revision_digest = revision_prompt.split("Digest: ", 1)[1].splitlines()[0]

        self.assertEqual(initial_digest, revision_digest)
        self.assertIn("agentos/consumer.py", revision_prompt)
        self.assertIn("tests/test_widget.py", revision_prompt)
        self.assertEqual(
            revision_prompt.split("Brian's reply:\n", 1)[1], reply_text)
        recorded = self.graph.head_of(revised["conversation_id"])
        self.assertEqual(recorded.payload["turns"][-1]["prompt"],
                         revision_prompt)
        self.assertEqual(
            recorded.payload["planning_gate_obligations"]["digest"],
            revision_digest)


if __name__ == "__main__":
    unittest.main()
