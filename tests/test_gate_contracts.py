"""Checked contracts for the repository's six mechanical gates."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import corrective_replan
from agentos.architecture_contract import (
    ArchitectureContractError,
    MODULE_MAP_FIELDS,
    MODULE_MAP_SCHEMA,
    load_architecture_module_map,
)
from agentos.oracle.planner import (
    planning_gate_obligations, planning_gate_obligations_context,
)
from agentos.oracle.transport import OracleError


ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "agentos" / "gate_contracts.json"
EXPECTED_GATE_IDS = {
    "architecture_module_map_completeness",
    "canonical_lane_registration",
    "hermetic_lane_doctrine",
    "ios_proof_freshness",
    "mission_payload_get_census",
    "prompt_registry_pin",
    "structure_growth_budget",
    "structure_ratchet",
    "test_impact_reference_fanout",
    "writable_path_omission",
}
RECORD_FIELDS = {
    "id", "enforcement_path", "rule", "remedy", "failure_signature",
}
PLANNING_GATE_IDS = {
    "architecture_module_map_completeness", "ios_proof_freshness",
    "structure_ratchet",
}

# Manifest membership is data-owned by tests/gate_manifest.json, while its
# malformed-input message is emitted by the runtime manifest validator.
EMITTER_PATHS = {
    "architecture_module_map_completeness":
        "agentos/architecture_contract.py",
    "canonical_lane_registration": "tools/test_gate.py",
    "hermetic_lane_doctrine": "tools/test_gate.py",
    "ios_proof_freshness": "tools/verify_ios_proof.py",
    "mission_payload_get_census": "tests/test_mission_contract.py",
    "prompt_registry_pin": "tests/test_prompt_registry.py",
    "structure_growth_budget": "agentos/candidate_pipeline.py",
    "structure_ratchet": "tools/slopcheck.py",
    "test_impact_reference_fanout": "agentos/test_impact.py",
    "writable_path_omission": "agentos/executor_protocol.py",
}


def load_contracts() -> dict[str, object]:
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def load_gate_tool():
    spec = importlib.util.spec_from_file_location(
        "test_gate_tool_gate_contracts", ROOT / "tools" / "test_gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GateContractsTest(unittest.TestCase):
    def test_disposable_shards_restore_their_disk_floor_after_environment_scrub(self):
        from agentos.storage.runtime_health import disk_floor_bytes, execution_disk_blocker
        from types import SimpleNamespace
        gate = load_gate_tool()
        production = {'AGENTOS_DISK_FLOOR_BYTES': str(10 * 1024**3)}
        child = gate.shard_environment(production)
        self.assertEqual(production['AGENTOS_DISK_FLOOR_BYTES'], str(10 * 1024**3))
        with mock.patch.dict(os.environ, child, clear=True):
            self.assertEqual(disk_floor_bytes(), 0)
            self.assertIsNone(execution_disk_blocker('/fixture',
                usage=lambda path: SimpleNamespace(free=7 * 1024**3)))
        with mock.patch.dict(os.environ, production, clear=True):
            self.assertIsNotNone(execution_disk_blocker('/fixture',
                usage=lambda path: SimpleNamespace(free=7 * 1024**3)))

    def setUp(self) -> None:
        self.payload = load_contracts()
        self.gates = self.payload["gates"]

    def test_document_has_the_declared_schema(self):
        self.assertEqual(
            set(self.payload), {"contract_version", "schema_version", "gates"})
        self.assertEqual(self.payload["contract_version"], "TEACH-1")
        self.assertEqual(self.payload["schema_version"], 1)
        self.assertIsInstance(self.gates, dict)
        for gate_id, record in self.gates.items():
            with self.subTest(gate_id=gate_id):
                expected = RECORD_FIELDS | ({"activation", "planning_guidance"}
                                            if gate_id in PLANNING_GATE_IDS
                                            else set())
                self.assertEqual(set(record), expected)
                self.assertEqual(record["id"], gate_id)
                self.assertIsInstance(record["enforcement_path"], str)
                self.assertIsInstance(record["rule"], str)
                self.assertIsInstance(record["remedy"], list)
                self.assertIsInstance(record["failure_signature"], str)

    def test_planning_metadata_is_machine_readable_and_minimal(self):
        architecture = self.gates["architecture_module_map_completeness"]
        self.assertEqual(set(architecture["activation"]), {
            "new_artifact_globs", "impact_dossier_consumer"})
        self.assertEqual(set(architecture["planning_guidance"]), {
            "new_artifact", "impact_dossier_consumer"})
        ios = self.gates["ios_proof_freshness"]
        self.assertEqual(set(ios["activation"]), {"native_product_globs"})
        ratchet = self.gates["structure_ratchet"]
        self.assertEqual(ratchet["activation"]["writable_paths"],
                         ["tools/slopcheck_baselines.json"])

    def test_new_module_selects_stable_complete_architecture_obligation(self):
        first = planning_gate_obligations(
            ROOT, proposal="Add a new agentos/widget.py production module.")
        second = planning_gate_obligations(
            ROOT, proposal="Add a new agentos/widget.py production module.")

        self.assertEqual(first, second)
        self.assertRegex(first["digest"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(
            [item["id"] for item in first["active_records"]],
            ["architecture_module_map_completeness"])
        rendered = planning_gate_obligations_context(first)
        self.assertIn("agentos/architecture_modules.json", rendered)
        self.assertIn("tests/test_architecture_contract.py", rendered)
        self.assertIn("--write-module-map", rendered)
        self.assertIn("architecture_contract.module_map_missing_modules",
                      rendered)

    def test_digest_changes_with_relevant_contract_content(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            contract_dir = root / "agentos"
            contract_dir.mkdir()
            path = contract_dir / "gate_contracts.json"
            path.write_text(json.dumps(self.payload), encoding="utf-8")
            before = planning_gate_obligations(
                root, proposal="Add agentos/widget.py")
            changed = json.loads(json.dumps(self.payload))
            changed["gates"]["architecture_module_map_completeness"][
                "planning_guidance"]["new_artifact"].append(
                    "Require one additional focused check.")
            path.write_text(json.dumps(changed), encoding="utf-8")
            after = planning_gate_obligations(
                root, proposal="Add agentos/widget.py")

        self.assertNotEqual(before["digest"], after["digest"])

    def test_path_consumer_and_native_activations_expose_exact_guidance(self):
        dossier = {"dossier": {"layers": {
            "source_consumers": {"facts": {"consumers": [
                {"path": "agentos/caller.py"}]}},
            "test_coverage": {"facts": {
                "affected_tests": ["tests/test_caller.py"]}},
        }}}
        selected = planning_gate_obligations(
            ROOT,
            proposal={"writable_paths": [
                "tools/slopcheck_baselines.json",
                "apps/ios/AgentOS/Screens/WorkView.swift",
            ]},
            impact_dossier=dossier)
        rendered = planning_gate_obligations_context(selected)

        self.assertEqual(
            [item["id"] for item in selected["active_records"]], [
                "architecture_module_map_completeness", "ios_proof_freshness",
                "structure_ratchet",
            ])
        self.assertIn("tests/test_caller.py", rendered)
        self.assertIn("after all code and test changes", rendered)
        self.assertIn("tests.test_structure_ratchet", rendered)
        # Native recapture is the operator's pre-landing Mac step (PR #1248, change 1b).
        self.assertIn("out of executor `writable_paths`", rendered)
        self.assertIn("pre_landing/host criterion obligation running `python3 -m unittest tests.test_ios_theme`", rendered)

    def test_contract_evidence_failures_are_unavailable_and_fail_open(self):
        cases = ((None, "not_found"), ("{", "malformed"),
                 (json.dumps({"schema_version": 99}), "unsupported"))
        for content, reason in cases:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                if content is not None:
                    path = root / "agentos" / "gate_contracts.json"
                    path.parent.mkdir()
                    path.write_text(content, encoding="utf-8")
                snapshot = planning_gate_obligations(
                    root, proposal="Add agentos/widget.py")
            self.assertEqual(snapshot["availability"], {
                "status": "unavailable", "reason": reason})
            self.assertEqual(snapshot["active_records"], [])
            self.assertIsNone(snapshot["digest"])
            self.assertIn("does not grant authority",
                          planning_gate_obligations_context(snapshot))

        with mock.patch.object(Path, "read_text", side_effect=PermissionError):
            unreadable = planning_gate_obligations(
                ROOT, proposal="Add agentos/widget.py")
        self.assertEqual(unreadable["availability"]["reason"], "unreadable")

    def test_structure_ratchet_rule_states_the_enforced_line_allowance(self):
        # The catalog once said every ceiling growth needed an owner
        # authorization, while slopcheck allowed 50 lines; agents asked for
        # approval or rewrote code the gate already accepted (2026-10-14 audit).
        spec = importlib.util.spec_from_file_location("slopcheck_rule", ROOT / "tools" / "slopcheck.py")
        slopcheck = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(slopcheck)
        allowance = slopcheck.LOC_GROWTH_ALLOWANCE
        gate = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))["gates"]["structure_ratchet"]
        for text in (gate["rule"], gate["remedy"][1]):
            self.assertIn(f"{allowance} lines", text)
        held = {"high_cc_functions": 3, "high_cc_mass": 40.0}
        grown = {"high_cc_functions": 3, "high_cc_mass": 41.0}
        allowed = slopcheck.loc_growth_allowed
        self.assertTrue(allowed(allowance, held, held))
        self.assertFalse(allowed(allowance + 1, held, held), "beyond the allowance needs authorization")
        self.assertFalse(allowed(1, grown, held), "complexity growth is never covered by the allowance")
        self.assertFalse(allowed(0, held, held))

    def test_exactly_the_expected_gate_ids_are_sorted(self):
        self.assertEqual(set(self.gates), EXPECTED_GATE_IDS)
        self.assertEqual(list(self.gates), sorted(self.gates))

    def test_a_budget_overrun_gets_one_bounded_budget_remedy(self):
        """2026-10-30: three overruns on one Build, each re-planned in prose."""
        from agentos.corrective_replan import match_failure
        contract = match_failure("structure_growth_budget_exceeded: agentos/decision_packet.py "
                                 "high_cc_mass grew +1.2676 against an approved +0")
        self.assertEqual(contract.gate_id, "structure_growth_budget")
        message = contract.message
        self.assertIn("at most +50 loc and +2.0 high_cc_mass", message)
        self.assertIn("needs an owner decision", message)

    def fallback_refusal(self, cause):
        from agentos import test_impact
        fanout = test_impact.ReferenceFanoutError(
            {f"test_m{number}": ("run",) for number in range(300)},
            {"run": {("agentos/service.py", "Loop.run")}})
        return test_impact._fallback_refusal(fanout, cause)

    def test_unavailable_fallback_selection_gets_the_selection_cause_remedy(self):
        from agentos.corrective_replan import match_failure
        error = self.fallback_refusal({
            "kind": "blocked", "reason": "focused_proof_missing",
            "missing": ["agentos/widget.py: focused_test_modules is unknown"]})
        self.assertEqual(error.code, "test_impact.reference_fanout_fallback_unavailable")
        self.assertIn("focused_proof_missing: agentos/widget.py", error.detail)
        self.assertIn("300 registered modules statically match changed symbols; "
                      "inspection cap is 256; widest changed symbols: "
                      "Loop.run in agentos/service.py: 300 modules", error.detail)
        contract = match_failure(json.dumps({
            "kind": "verification.test_impact_blocked", "error": error.to_event()}))
        self.assertEqual(contract.gate_id, "test_impact_reference_fanout")
        self.assertEqual(self.gates[contract.gate_id]["enforcement_path"],
                         "agentos/test_impact.py")
        remedy = contract.message
        self.assertIn("parenthesized selection cause", remedy)
        self.assertIn("focused_proof_missing", remedy)
        self.assertIn("declare focused_test_modules for each named production module", remedy)
        self.assertIn("leave the bodies of the named widely referenced symbols unchanged", remedy)
        self.assertIn("new functions or methods with distinctive names", remedy)
        self.assertIn("records gate_fallback results", remedy)

    def test_fallback_rule_states_the_cap_and_the_shard_verdict(self):
        rule = self.gates["test_impact_reference_fanout"]["rule"]
        self.assertIn("MAX_REFERENCE_CANDIDATES (256)", rule)
        self.assertIn("keeps the authored commands", rule)
        self.assertIn("any failed, timed-out or unrun shard fails verification", rule)
        self.assertIn("names the selection cause and the fanout", rule)

    def test_placement_failure_is_a_named_refusal_cause(self):
        from agentos.corrective_replan import match_failure
        error = self.fallback_refusal({
            "reason": "gate_placement_unavailable", "detail": "ValueError: no gate manifest"})
        self.assertIn("(gate_placement_unavailable: ValueError: no gate manifest)", error.detail)
        self.assertEqual(error.to_event()["selection_cause"]["reason"], "gate_placement_unavailable")
        self.assertEqual(match_failure(json.dumps(error.to_event())).gate_id,
                         "test_impact_reference_fanout")

    def test_census_remedy_uses_only_the_test_module_and_preserves_the_gate(self):
        gate = self.gates["mission_payload_get_census"]
        remedy = "\n".join(gate["remedy"])
        self.assertIn("python3 -m unittest tests.test_mission_contract -v", remedy)
        self.assertIn("`verification_commands`", remedy)
        self.assertNotIn("tests/test_mission_contract.py", remedy)
        self.assertIn("success criteria", remedy)
        self.assertIn("keep the census test out of `writable_paths`", remedy)
        self.assertIn("A Build cannot edit the census ceiling", remedy)
        self.assertEqual(gate["enforcement_path"], "tests/test_mission_contract.py")
        self.assertEqual(gate["failure_signature"], "test_mission_get_census_cannot_rise")

    def test_every_enforcement_path_exists(self):
        for gate_id, record in self.gates.items():
            with self.subTest(gate_id=gate_id):
                path = record["enforcement_path"]
                self.assertTrue((ROOT / path).is_file(), path)

    def test_failure_signatures_are_nonempty_and_present_in_emitters(self):
        for gate_id, record in self.gates.items():
            with self.subTest(gate_id=gate_id):
                signature = record["failure_signature"]
                self.assertTrue(signature)
                emitter = (ROOT / EMITTER_PATHS[gate_id]).read_text(
                    encoding="utf-8")
                self.assertIn(signature, emitter)

    def test_architecture_signature_starts_runtime_failure(self):
        record = self.gates["architecture_module_map_completeness"]
        fields = {
            name: "known" if name in {
                "domain_owner", "purpose", "allowed_dependency_direction",
            } else []
            for name in MODULE_MAP_FIELDS
        }
        payload = {
            "schema": MODULE_MAP_SCHEMA,
            "version": 1,
            "modules": [{"path": "agentos/present.py", **fields}],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "architecture_modules.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ArchitectureContractError) as raised:
                load_architecture_module_map(
                    ROOT,
                    map_path=path,
                    production_modules=(
                        "agentos/missing.py", "agentos/present.py"),
                )
        self.assertTrue(
            str(raised.exception).startswith(record["failure_signature"]),
            str(raised.exception),
        )

    def test_manifest_signature_starts_runtime_failure(self):
        record = self.gates["hermetic_lane_doctrine"]
        invalid = {
            "canonical_lanes": [["test_example"]],
            "hermetic_modules": "test_example",
        }
        with self.assertRaises(RuntimeError) as raised:
            load_gate_tool()._validate_gate_manifest(
                invalid, ROOT / "tests" / "gate_manifest.json")
        self.assertTrue(
            str(raised.exception).startswith(record["failure_signature"]),
            str(raised.exception),
        )


class CorrectiveReplanFailureTest(unittest.TestCase):
    def setUp(self):
        self.contract = corrective_replan.match_failure(
            "test_mission_get_census_cannot_rise")
        self.service = mock.Mock()
        self.service.graph.require.return_value = SimpleNamespace(payload={
            "writable_paths": ["agentos/feature.py"],
            "engine_mix": {"execution": "codex"},
        })
        self.service.graph.head_of.return_value = SimpleNamespace(
            id="conversation-head", payload={"turns": []})
        self.service._mission_row.return_value = {
            "conversation_id": "conversation", "run_id": "failed-run"}
        patcher = mock.patch("agentos.corrective_replan.Planner")
        self.planner_class = patcher.start()
        self.addCleanup(patcher.stop)
        self.planner = self.planner_class.return_value

    def attempt(self):
        result = corrective_replan.attempt(
            self.service, "failed-build", self.contract.failure_signature)
        self.assertIsNone(result)
        self.service._absorb_planner_view.assert_not_called()

    def test_planner_exceptions_record_one_bounded_failure_on_the_failed_run(self):
        errors = [OracleError("oracle.spec_readiness_blocked", "x" * 500),
                  ValueError("planner failed")]
        for stage in (self.planner_class, self.planner.reply):
            for error in errors:
                with self.subTest(stage=stage, error=error), mock.patch(
                        "agentos.corrective_replan.traceback.print_exc") as log:
                    self.service._event.reset_mock()
                    stage.side_effect = error
                    self.attempt()
                    log.assert_called_once_with()
                    self.service._mission_row.assert_called_with("failed-build")
                    self.service._event.assert_called_once_with(
                        "failed-run", "corrective_replan.failed", {
                            "gate_id": self.contract.gate_id,
                            "code": (error.code if isinstance(error, OracleError)
                                     else type(error).__name__),
                            "reason": str(error)[:400],
                        })
                    stage.side_effect = None

    def test_a_timed_out_planner_reply_is_retried_once_per_turn(self):
        # 2026-11-14: a statement timeout lost two corrective replans.
        from agentos.storage import pipeline_choice_service as retry_module
        canceled = type("QueryCanceled", (Exception,), {"sqlstate": "57014"})
        view = {"mission_id": "successor"}
        self.planner.reply.side_effect = [canceled("timeout"), view]
        with mock.patch.object(retry_module, "_sleep") as slept:
            result = corrective_replan.attempt(
                self.service, "failed-build", self.contract.failure_signature)
        self.assertEqual(result, view)
        self.assertEqual(self.planner.reply.call_count, 2)
        slept.assert_called_once_with(retry_module.RETRY_DELAYS[0])
        self.service._absorb_planner_view.assert_called_once()
        # A turn the timed-out attempt already recorded is never sent again.
        recorded = SimpleNamespace(id="conversation-head", payload={"turns": [
            {"role": corrective_replan.ACTOR,
             "text": f"{corrective_replan.TURN_MARKER} `{self.contract.gate_id}`"}]})
        self.planner.reply.reset_mock()
        self.service._absorb_planner_view.reset_mock()
        self.planner.reply.side_effect = canceled("timeout")
        clean = self.service.graph.head_of.return_value
        # attempt() reads the lineage once, then each send() reads it again.
        self.service.graph.head_of.side_effect = [clean, clean, recorded]
        with mock.patch.object(retry_module, "_sleep"), \
                mock.patch("agentos.corrective_replan.traceback.print_exc"):
            self.attempt()
        self.assertEqual(self.planner.reply.call_count, 1)
        self.service.graph.head_of.side_effect = None

    def test_view_without_successor_records_one_failure(self):
        for view in ({"state": "PLANNING"}, {"mission_id": None}):
            with self.subTest(view=view):
                self.service._event.reset_mock()
                self.planner.reply.return_value = view
                self.attempt()
                self.service._event.assert_called_once_with(
                    "failed-run", "corrective_replan.failed", {
                        "gate_id": self.contract.gate_id,
                        "code": "corrective_replan.no_successor",
                        "reason": "Planner returned a view without mission_id",
                    })

    def test_unmatched_failure_does_not_record_an_event(self):
        self.assertIsNone(corrective_replan.attempt(
            self.service, "failed-build", "ordinary unrelated failure"))
        self.service._event.assert_not_called()
        self.service._mission_row.assert_not_called()
        self.planner_class.assert_not_called()

    def test_event_recording_failure_is_logged_and_ignored(self):
        for planner_error in (None, OracleError("oracle.spec_readiness_blocked")):
            with self.subTest(planner_error=planner_error), mock.patch(
                    "agentos.corrective_replan.traceback.print_exc") as log:
                self.service._event.reset_mock()
                self.planner.reply.return_value = {}
                self.planner.reply.side_effect = planner_error
                self.service._event.side_effect = RuntimeError("event write failed")
                self.attempt()
                self.service._event.assert_called_once()
                self.assertEqual(log.call_count, 2 if planner_error else 1)


# 2026-11-01: two Builds ended FAILED only because one needed file was
# outside their writable paths, and each waited for a hand-written re-plan.
MONITOR_REGISTRY_ADMISSION = (
    "run.executor_incomplete: `python3 -m unittest tests.test_monitor_registry` "
    "still fails because the registry pin lives in tests.test_monitor_registry, "
    "which is outside the authorized writable paths, so I could not update it.")
INVARIANTS_ADMISSION = (
    "run.executor_incomplete: the success criterion requires recording the new "
    "invariant in `docs/INVARIANTS.md`, but `docs/INVARIANTS.md` is outside the "
    "writable paths for this mission.")


class WritablePathOmissionTest(unittest.TestCase):
    def test_both_admissions_render_a_reply_that_adds_only_the_named_path(self):
        for text, path in ((MONITOR_REGISTRY_ADMISSION, "tests/test_monitor_registry.py"),
                           (INVARIANTS_ADMISSION, "docs/INVARIANTS.md")):
            with self.subTest(path=path):
                contract = corrective_replan.match_failure(text)
                self.assertEqual(contract.gate_id, "writable_path_omission")
                message = contract.message
                explanation = text.removeprefix("run.executor_incomplete: ")
                self.assertIn(f"> {explanation}", message)
                self.assertIn("retained candidate and keep its code", message)
                self.assertIn(f"Add only `{path}` to writable_paths.", message)
                self.assertIn("Raise limits.max_files by one.", message)
                self.assertIn("Change nothing else", message)
                self.assertNotIn("{path}", message)

    def test_guarded_paths_and_other_admissions_match_no_gate(self):
        texts = [
            "run.executor_incomplete: `agentos/policy.py` is outside the writable paths.",
            "run.executor_incomplete: the rule belongs in `AGENTS.md`, outside the writable paths.",
            "run.executor_incomplete: `.claude/settings.json` is outside the authorized writable paths.",
            "run.executor_incomplete: `/etc/hosts` is outside the writable paths.",
            "run.executor_incomplete: `docs/../AGENTS.md` is outside the writable paths.",
            "run.executor_incomplete: `tests/test_monitor_registry.py` still fails.",
            "run.executor_incomplete: structure ratchet: agentos/x.py loc grew.",
            "run.executor_incomplete: the needed file is outside the writable paths.",
        ]
        for text in texts:
            with self.subTest(text=text):
                self.assertIsNone(corrective_replan.match_failure(text))

    def test_the_path_closest_to_the_phrase_is_the_one_added(self):
        contract = corrective_replan.match_failure(
            "run.executor_incomplete: I finished `agentos/monitor.py`; "
            "`docs/MONITORS.md` is outside the writable paths.")
        self.assertIn("Add only `docs/MONITORS.md` to writable_paths.",
                      contract.message)


class RecordExecutorIncompleteTest(unittest.TestCase):
    def setUp(self):
        self.service = mock.Mock()
        self.service.graph.require.return_value = SimpleNamespace(payload={
            "writable_paths": ["agentos/monitor_registry.py"],
            "engine_mix": {"execution": "codex"},
        })
        self.service._mission_row.return_value = {
            "conversation_id": "conversation", "run_id": "failed-run"}
        patcher = mock.patch("agentos.corrective_replan.Planner")
        self.planner = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.planner.reply.return_value = {"mission_id": "successor"}

    def record(self, turns=()):
        self.service.graph.head_of.return_value = SimpleNamespace(
            id="conversation-head", payload={"turns": list(turns)})
        corrective_replan.record_executor_incomplete(
            self.service, "failed-build", blocked=MONITOR_REGISTRY_ADMISSION,
            cursor=mock.sentinel.cursor)
        self.service._observe.assert_called_once_with(
            "failed-build", "FAILED", trigger="provider_failed",
            cursor=mock.sentinel.cursor, blocked=MONITOR_REGISTRY_ADMISSION)

    def test_failed_transition_then_one_corrective_reply(self):
        self.record()
        message = corrective_replan.match_failure(
            MONITOR_REGISTRY_ADMISSION).message
        self.planner.reply.assert_called_once_with(
            conversation_id="conversation-head", user_message=message,
            actor="agentos-policy")
        self.service._absorb_planner_view.assert_called_once()

    def test_a_second_failure_in_the_lineage_gets_no_reply(self):
        prior = corrective_replan.match_failure(INVARIANTS_ADMISSION).message
        self.record(turns=[{"role": "agentos-policy", "text": prior}])
        self.planner.reply.assert_not_called()
        self.service._absorb_planner_view.assert_not_called()


if __name__ == "__main__":
    unittest.main()
