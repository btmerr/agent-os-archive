"""High-assurance profile bindings and approval admission."""

from __future__ import annotations

import unittest
from unittest import mock

from agentos import policy as policy_mod
from agentos.errors import ServiceError
from agentos.execution_admission import runtime_resource_request
from agentos.runner.adapter import PreparedRun, apply_write_sandbox
from agentos.workflow_profiles import (
    FAST, GUARDED, HIGH_ASSURANCE, WORKFLOW_MODES,
    effective_egress_mode, guarded, profile, recorded_binding, selected_mode,
    lane_profile,
)

from tests import test_verification_preflight as preflight_tests
from tests.factories import NativeGraphCase
from tests.test_service_loop import GOOD_SCRIPT, StubEngine, proposal


class WorkflowProfileTest(unittest.TestCase):
    def test_modes_have_stable_exact_bindings(self):
        self.assertEqual(WORKFLOW_MODES, (FAST, GUARDED, HIGH_ASSURANCE))
        for mode in WORKFLOW_MODES:
            binding = profile(mode).binding()
            self.assertEqual(recorded_binding(mode, binding), binding)
            self.assertRegex(str(binding["digest"]), r"^sha256:[0-9a-f]{64}$")
        self.assertNotEqual(
            profile(GUARDED).binding()["digest"],
            profile(HIGH_ASSURANCE).binding()["digest"])

    def test_high_assurance_never_accepts_a_missing_or_changed_binding(self):
        with self.assertRaisesRegex(ValueError, "profile_binding_invalid"):
            recorded_binding(HIGH_ASSURANCE, None)
        changed = profile(HIGH_ASSURANCE).binding()
        changed["allows_automatic_merge"] = True
        with self.assertRaisesRegex(ValueError, "profile_binding_invalid"):
            recorded_binding(HIGH_ASSURANCE, changed)
        # Historical approvals keep their pre-profile Fast/Guarded behavior.
        self.assertEqual(recorded_binding(FAST, None)["name"], FAST)
        self.assertEqual(recorded_binding(GUARDED, None)["name"], GUARDED)

    def test_high_assurance_is_guarded_scoped_local_and_manual(self):
        selected = selected_mode(HIGH_ASSURANCE, fast_path=True)
        high = profile(selected)
        self.assertTrue(guarded(selected))
        self.assertTrue(high.requires_protected_acceptance)
        self.assertTrue(high.requires_cross_vendor_review)
        self.assertFalse(high.allows_same_vendor_review)
        self.assertFalse(high.allows_remote_execution)
        self.assertFalse(high.allows_automatic_merge)
        self.assertEqual(high.version, 2)
        self.assertEqual(
            dict(high.hard_runtime_limits)["max_processes"], 64)
        self.assertEqual(effective_egress_mode(selected, "open"), "scoped")

    def test_version_one_binding_remains_valid_for_existing_approvals(self):
        old = profile(HIGH_ASSURANCE, version=1).binding()
        self.assertNotIn("hard_runtime_limits", old)
        self.assertEqual(
            old["digest"],
            "sha256:8be8dfa19e6dddb772590748f3299e902bbee4df4b3afdb7ddab9a036caa9520")
        self.assertEqual(recorded_binding(HIGH_ASSURANCE, old), old)
        self.assertEqual(lane_profile({
            "workflow_mode": HIGH_ASSURANCE,
            "workflow_profile": old,
        }).version, 1)
        self.assertIsNone(runtime_resource_request(
            old, {"timeout_seconds": 1}))
        self.assertEqual(profile(HIGH_ASSURANCE).version, 2)


class HighAssuranceApprovalFixture(NativeGraphCase):
    """Shared High-assurance approval setup; holds no tests of its own."""

    _base_propose = preflight_tests.ApprovalGateTest._propose
    _answer_for = preflight_tests.ApprovalGateTest._answer_for

    def setUp(self):
        preflight_tests.ApprovalGateTest.setUp(self)
        policy_mod.set_value(
            "workflow.mode", HIGH_ASSURANCE, "test", graph=self.graph)

    class QualifiedStubEngine(StubEngine):
        needs_write_sandbox = True
        egress_hosts = ("api.example.test:443",)

        def prepare_run(self, context):
            self.prepared_context = context
            return super().prepare_run(context)

    class ContainedStubEngine(QualifiedStubEngine):
        def prepare_run(self, context):
            prepared = super().prepare_run(context)
            return PreparedRun(
                tuple(apply_write_sandbox(
                    list(prepared.argv), adapter=self, context=context)),
                prepared.environment,
            )

    class TamperedContainedStubEngine(ContainedStubEngine):
        def prepare_run(self, context):
            prepared = super().prepare_run(context)
            (context.run_dir / "sandbox.sbpl").write_text(
                "(version 1)\n(allow default)\n")
            return prepared

    @classmethod
    def _engine(cls):
        return cls.QualifiedStubEngine(GOOD_SCRIPT)

    def _propose(self, *, protected=False, timeout_seconds=None):
        value = proposal()
        if timeout_seconds is not None:
            value["mission"]["limits"]["timeout_seconds"] = timeout_seconds
        if protected:
            value["mission"]["protected_acceptance"] = {
                "suite_id": "00000000-0000-4000-8000-000000000001",
                "digest": "sha256:" + "1" * 64,
            }
        service, view = self._base_propose(proposal_value=value)
        service.engines["stub"] = self._engine()
        return service, view

    def _approve(self, service, view, **kwargs):
        with mock.patch(
                "agentos.runner.sandbox.host_write_sandbox_capability",
                return_value=type("Capability", (), {"os_enforced": True})()):
            return service.approve(
                mission_id=view["mission_id"], digest=view["mission_digest"],
                base_commit=view["mission"]["repository"]["base_commit"],
                **kwargs)

    def _approved_allocation(self, service, view, label):
        with mock.patch(
                "agentos.protected_acceptance.require_suite",
                return_value={"name": "qualified"}):
            self._approve(service, view)
        mission = self.graph.require(view["mission_id"])
        manager = service._worktree_manager(self.repo.as_posix())
        allocation = manager.allocate(
            run_id=f"high-assurance-{label}-check",
            base_commit=mission.payload["repository"]["base_commit"],
            branch_name=f"agentos/high-assurance-{label}-check")
        return mission, manager, allocation


class HighAssuranceApprovalTest(HighAssuranceApprovalFixture):
    def test_missing_protected_acceptance_refuses_before_approval(self):
        service, view = self._propose()
        with self.assertRaises(ServiceError) as caught:
            self._approve(service, view)
        self.assertEqual(
            caught.exception.code,
            "approve.high_assurance_protected_acceptance_required")
        self.assertEqual(service.show(view["mission_id"])["state"], "SPEC_READY")

    def test_approval_binds_profile_and_policy_change_cannot_downgrade_it(self):
        service, view = self._propose(protected=True)
        with mock.patch(
                "agentos.protected_acceptance.require_suite",
                return_value={"name": "qualified"}), mock.patch(
                    "agentos.runner.resources.host_supported", return_value=True):
            self._approve(service, view)
        answer = self._answer_for(view["mission_id"])
        self.assertEqual(answer.payload["workflow_mode"], HIGH_ASSURANCE)
        self.assertEqual(
            answer.payload["workflow_profile"],
            profile(HIGH_ASSURANCE).binding())
        policy_mod.set_value("workflow.mode", FAST, "test", graph=self.graph)
        lane = service._recorded_lane(view["mission_id"])
        self.assertEqual(lane["workflow_mode"], HIGH_ASSURANCE)
        self.assertEqual(
            lane["workflow_profile"], profile(HIGH_ASSURANCE).binding())

    def test_preflight_override_is_forbidden(self):
        service, view = self._propose(protected=True)
        with mock.patch(
                "agentos.protected_acceptance.require_suite",
                return_value={"name": "qualified"}), self.assertRaises(
                    ServiceError) as caught:
            self._approve(
                service, view, override_preflight=True,
                preflight_override_reason="Reviewed outside the harness")
        self.assertEqual(
            caught.exception.code,
            "approve.high_assurance_override_forbidden")

    def test_v2_approval_refuses_a_host_without_runtime_limit_support(self):
        service, view = self._propose(protected=True)
        with mock.patch(
                "agentos.protected_acceptance.require_suite",
                return_value={"name": "qualified"}), mock.patch(
                    "agentos.runner.resources.host_supported",
                    return_value=False), self.assertRaises(ServiceError) as caught:
            self._approve(service, view)
        self.assertEqual(
            caught.exception.code,
            "approve.high_assurance_resources_unavailable")

    def test_bubblewrap_host_is_not_a_high_assurance_placement(self):
        from agentos.runner.sandbox import HostWriteSandboxCapability
        service, view = self._propose(protected=True)
        with mock.patch(
                "agentos.protected_acceptance.require_suite",
                return_value={"name": "qualified"}), mock.patch(
                    "agentos.runner.sandbox.host_write_sandbox_capability",
                    return_value=HostWriteSandboxCapability(
                        "bubblewrap", True, "fail-closed")), self.assertRaises(
                            ServiceError) as caught:
            service.approve(
                mission_id=view["mission_id"], digest=view["mission_digest"],
                base_commit=view["mission"]["repository"]["base_commit"])
        self.assertEqual(
            caught.exception.code,
            "approve.high_assurance_placement_unavailable")

    def test_launch_rechecks_the_applied_sandbox_not_adapter_declaration(self):
        service, view = self._propose(protected=True)
        # Establish the qualified-host approval fixture; launch below must
        # still reject the adapter's missing applied sandbox on every host.
        with mock.patch("agentos.runner.resources.host_supported", return_value=True):
            mission, manager, allocation = self._approved_allocation(
                service, view, "sandbox")
        try:
            with self.assertRaises(ServiceError) as caught:
                service._spawn_local_candidate(
                    mission_id=mission.id, payload=dict(mission.payload),
                    allocation=allocation, prompt="test", run_id="run-sandbox-check")
            self.assertEqual(
                caught.exception.code,
                "run.high_assurance_sandbox_missing")
            self.assertEqual(
                service.engines["stub"].prepared_context.egress.mode,
                "scoped")
        finally:
            manager.cleanup(allocation, force=True, evidence=self.graph)


if __name__ == "__main__":
    unittest.main()
