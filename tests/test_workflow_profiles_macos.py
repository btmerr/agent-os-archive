"""Real Seatbelt launches of High-assurance approvals (macOS only)."""

from __future__ import annotations

from pathlib import Path
import unittest
from unittest import mock

from agentos.build_product import project_build_detail
from agentos.errors import ServiceError
from agentos.runner.sandbox import SANDBOX_EXEC

from tests import test_workflow_profiles as profiles
from tests.test_service_loop import GOOD_SCRIPT, ledgered

#: A contained executor writes only its worktree. Seatbelt keeps a linked
#: worktree's shared .git (index, objects, refs) read-only, so the harness
#: commits (WorktreeManager.commit_all); GOOD_SCRIPT's in-sandbox commit
#: cannot succeed there.
CONTAINED_SCRIPT = ledgered("mkdir -p src && echo hello > src/out.txt")


@unittest.skipUnless(Path(SANDBOX_EXEC).is_file(), "requires macOS Seatbelt")
class HighAssuranceSeatbeltTest(profiles.HighAssuranceApprovalFixture):
    def test_real_contained_launch_records_admission_and_runs(self):
        service, view = self._propose(protected=True)
        service.engines["stub"] = self.ContainedStubEngine(CONTAINED_SCRIPT)
        mission, manager, allocation = self._approved_allocation(
            service, view, "contained")
        try:
            handle, run_payload, _ = service._spawn_local_candidate(
                mission_id=mission.id, payload=dict(mission.payload),
                allocation=allocation, prompt="test",
                run_id="run-contained-check")
            receipt = run_payload["execution_admission"]
            self.assertTrue(receipt["decision"]["admitted"])
            self.assertEqual(
                [item["status"] for item in receipt["controls"][:2]],
                ["passed", "passed"],
            )
            resource_control = next(
                item for item in receipt["controls"]
                if item["key"] == "process_resources")
            self.assertTrue(resource_control["required"])
            self.assertEqual(resource_control["status"], "passed")
            self.assertEqual(
                receipt["requested_resource_limits"]["max_processes"], 64)
            self.assertTrue((handle.paths.run_dir / "sandbox.sbpl").is_file())
            self.assertTrue((handle.paths.run_dir / "egress.json").is_file())
            outcome = handle.wait(timeout_seconds=10)
            self.assertEqual(handle.exit_code(), 0)
            self.assertEqual(outcome["status"], "succeeded")
            self.assertEqual(
                (Path(allocation.worktree_path) / "src/out.txt").read_text(), "hello\n")
            self.assertEqual(
                outcome["resource_limits"]["requested"],
                receipt["requested_resource_limits"],
            )
            self.assertEqual(
                outcome["resource_limits"]["applied"]["process_allowance"],
                64,
            )
            run_node = service._register_local_run(
                mission_id=mission.id, run_id="run-contained-check",
                handle=handle, run_payload=run_payload, codex_execution={},
            )
            service._event(run_node.id, "run.finished", {
                "status": outcome["status"],
                "exit_code": outcome["provider_exit_code"],
                "resource_limits": outcome["resource_limits"],
            })
            recorded = service.show(mission.id)
            self.assertEqual(
                recorded["execution_admission"]["receipt_digest"],
                receipt["receipt_digest"],
            )
            finished = next(event for event in recorded["events"]
                            if event["kind"] == "run.finished")
            self.assertEqual(
                finished["resource_limits"]["applied"],
                outcome["resource_limits"]["applied"])
            stage = next(
                item for item in project_build_detail(recorded)["proof_spine"]
                if item["key"] == "execution_controls")
            self.assertEqual(stage["status"], "confirmed")
            projected_resource = next(
                item for item in stage["controls"]
                if item["key"] == "process_resources")
            self.assertIn(
                "trusted launcher apply", projected_resource["reason"])
        finally:
            manager.cleanup(allocation, force=True, evidence=self.graph)

    def test_tampered_control_is_recorded_and_refused_before_process_launch(self):
        service, view = self._propose(protected=True)
        service.engines["stub"] = self.TamperedContainedStubEngine(GOOD_SCRIPT)
        service.executor = mock.Mock()
        mission, manager, allocation = self._approved_allocation(
            service, view, "tamper")
        try:
            with self.assertRaises(ServiceError) as caught:
                service._spawn_local_candidate(
                    mission_id=mission.id, payload=dict(mission.payload),
                    allocation=allocation, prompt="test",
                    run_id="run-tamper-check")
            self.assertEqual(
                caught.exception.code,
                "run.high_assurance_admission_refused",
            )
            service.executor.launch.assert_not_called()
            admissions = [
                node for _, node in self.graph.neighbors(
                    mission.id, edge_type="produced", direction="out")
                if node.type == "Evidence"
                and node.payload.get("kind") == "execution_admission"
            ]
            self.assertEqual(len(admissions), 1)
            self.assertFalse(admissions[0].payload["decision"]["admitted"])
        finally:
            manager.cleanup(allocation, force=True, evidence=self.graph)

    def test_v2_hard_deadline_terminates_a_real_contained_run(self):
        service, view = self._propose(
            protected=True, timeout_seconds=0.1)
        service.engines["stub"] = self.ContainedStubEngine("sleep 60")
        mission, manager, allocation = self._approved_allocation(
            service, view, "deadline")
        try:
            handle, run_payload, _ = service._spawn_local_candidate(
                mission_id=mission.id, payload=dict(mission.payload),
                allocation=allocation, prompt="test",
                run_id="run-deadline-check")
            self.assertTrue(
                run_payload["execution_admission"]["decision"]["admitted"])
            outcome = handle.wait(timeout_seconds=10)
            self.assertEqual(outcome["status"], "timed_out")
            self.assertEqual(
                outcome["reasons"], ["runtime.deadline_exceeded"])
            self.assertTrue(outcome["provider_group_dead"])
            self.assertEqual(handle.exit_code(), 124)
        finally:
            manager.cleanup(allocation, force=True, evidence=self.graph)



if __name__ == "__main__":
    unittest.main()
