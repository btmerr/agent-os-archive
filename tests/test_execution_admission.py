"""Launch admission uses inspected artifacts, not placement declarations."""

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agentos.capability_manifest import (
    compile_capability_manifest, evaluate_launch,
)
from agentos.execution_admission import inspect_launch, with_runtime_observation
from agentos.mission import default_authority_envelope
from agentos.runner import egress, resources, sandbox
from agentos.workflow_profiles import FAST, HIGH_ASSURANCE, profile


class ExecutionAdmissionTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.worktree = self.root / "worktree"
        self.run_dir = self.root / "run"
        self.worktree.mkdir()
        self.run_dir.mkdir()
        self.payload = {
            "goal": "make a contained change",
            "repository": {
                "root": self.worktree.as_posix(),
                "base_commit": "a" * 40,
                "base_branch": "main",
            },
            "writable_paths": ["src"],
            "network": False,
            "limits": {"timeout_seconds": 300},
        }
        self.payload["authority_envelope"] = default_authority_envelope(
            self.payload)
        self.policy = egress.EgressPolicy("scoped", (), "network=false")
        self.hosts = ("api.example.test:443",)
        # Fixture only the host capability seam; requested-limit validation,
        # profile and manifest inspection, and admission decisions stay real.
        self.host_supported = self._host_supported(True)

    def _host_supported(self, supported):
        patcher = mock.patch.object(
            resources, "host_supported", return_value=supported)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def tearDown(self):
        self.temporary.cleanup()

    def _prepared(self):
        profile_path = self.run_dir / "sandbox.sbpl"
        profile_path.write_text(sandbox.build_profile(
            worktree=self.worktree, run_dir=self.run_dir,
            network=False, egress_contained=True,
        ))
        egress.write_manifest(
            self.run_dir,
            egress.ExecutorCell("stub", self.hosts, self.policy),
        )
        return [sandbox.SANDBOX_EXEC, "-f", profile_path.as_posix(), "/bin/true"]

    def _inspect(self, mode, argv):
        return inspect_launch(
            mission_id="mission-test", payload=self.payload,
            workflow_mode=mode, workflow_profile=profile(mode).binding(),
            run_id="run-test", engine="stub", run_dir=self.run_dir,
            worktree=self.worktree, argv=argv,
            environment={"SAFE_NAME": "secret-value"},
            engine_hosts=self.hosts, egress_policy=self.policy,
            limits=self.payload["limits"],
        )

    def test_high_assurance_admits_only_observed_write_and_egress_controls(self):
        receipt = self._inspect(HIGH_ASSURANCE, self._prepared())
        self.assertTrue(receipt["decision"]["admitted"])
        statuses = {item["key"]: item for item in receipt["controls"]}
        self.assertEqual(statuses["write_containment"]["status"], "passed")
        self.assertEqual(statuses["egress_containment"]["status"], "passed")
        self.assertEqual(statuses["read_containment"]["status"], "unavailable")
        self.assertEqual(statuses["process_resources"]["status"], "passed")
        self.assertEqual(receipt["environment_keys"], ["SAFE_NAME"])
        self.assertNotIn("secret-value", str(receipt))
        self.assertRegex(receipt["receipt_digest"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(
            receipt["requested_resource_limits"]["max_processes"],
            profile(HIGH_ASSURANCE).binding()["hard_runtime_limits"][
                "max_processes"])
        self.assertIsNone(receipt["resource_limit_error"])
        self.host_supported.assert_called()

    def test_unsupported_resource_host_refuses_high_assurance_launch(self):
        self.host_supported.return_value = False
        receipt = self._inspect(HIGH_ASSURANCE, self._prepared())
        self.assertFalse(receipt["decision"]["admitted"])
        self.assertIsNone(receipt["requested_resource_limits"])
        self.assertEqual(
            receipt["resource_limit_error"],
            "run.high_assurance_resources_unavailable")
        refused = {item["dimension"] for item in receipt["decision"]["refusals"]}
        self.assertEqual(refused, {"process_resources"})
        control = next(item for item in receipt["controls"]
                       if item["key"] == "process_resources")
        self.assertEqual(control["status"], "failed")
        statuses = {item["key"]: item["status"] for item in receipt["controls"]}
        self.assertEqual(statuses["write_containment"], "passed")
        self.assertEqual(statuses["egress_containment"], "passed")

    def test_tampered_profile_is_refused_before_high_assurance_launch(self):
        argv = self._prepared()
        (self.run_dir / "sandbox.sbpl").write_text("(version 1)\n(allow default)\n")
        receipt = self._inspect(HIGH_ASSURANCE, argv)
        self.assertFalse(receipt["decision"]["admitted"])
        refused = {item["dimension"] for item in receipt["decision"]["refusals"]}
        self.assertEqual(
            refused, {"writable_data", "network_destinations"})

    def test_invalid_v2_resource_profile_fails_closed(self):
        binding = profile(HIGH_ASSURANCE).binding()
        binding["hard_runtime_limits"]["max_processes"] = 0
        receipt = inspect_launch(
            mission_id="mission-test", payload=self.payload,
            workflow_mode=HIGH_ASSURANCE, workflow_profile=binding,
            run_id="run-test", engine="stub", run_dir=self.run_dir,
            worktree=self.worktree, argv=self._prepared(), environment={},
            engine_hosts=self.hosts, egress_policy=self.policy,
            limits=self.payload["limits"],
        )
        self.assertFalse(receipt["decision"]["admitted"])
        self.assertEqual(
            receipt["resource_limit_error"],
            "run.high_assurance_resources_unavailable")

    def test_runtime_observation_projects_applied_limits_or_missing_attestation(self):
        receipt = self._inspect(HIGH_ASSURANCE, self._prepared())
        applied = {"open_files": 1024, "process_allowance": 64}
        observed = with_runtime_observation(receipt, {
            "status": "succeeded",
            "resource_limits": {
                "requested": receipt["requested_resource_limits"],
                "applied": applied,
            },
        })
        self.assertEqual(observed["applied_resource_limits"], applied)
        control = next(item for item in observed["controls"]
                       if item["key"] == "process_resources")
        self.assertEqual(control["status"], "passed")
        missing = with_runtime_observation(receipt, {
            "status": "supervisor_failed"})
        missing_control = next(item for item in missing["controls"]
                               if item["key"] == "process_resources")
        self.assertEqual(missing_control["status"], "failed")

    def test_credential_transport_records_names_without_values(self):
        secret = "credential-value-that-must-not-persist"
        receipt = inspect_launch(
            mission_id="mission-test", payload=self.payload,
            workflow_mode=HIGH_ASSURANCE,
            workflow_profile=profile(HIGH_ASSURANCE).binding(),
            run_id="run-test", engine="stub", run_dir=self.run_dir,
            worktree=self.worktree, argv=self._prepared(),
            environment={"PATH": "/usr/bin:/bin", "PROVIDER_TOKEN": secret},
            engine_hosts=self.hosts, egress_policy=self.policy,
            limits=self.payload["limits"],
            credential_environment_keys=("PROVIDER_TOKEN",),
        )
        self.assertTrue(receipt["decision"]["admitted"])
        self.assertEqual(
            receipt["credential_transport"]["transported_environment_keys"],
            ["PROVIDER_TOKEN"])
        self.assertNotIn(secret, str(receipt))
        control = next(item for item in receipt["controls"]
                       if item["key"] == "credential_isolation")
        self.assertEqual(control["status"], "unavailable")
        self.assertIn("provider process", control["reason"])

    def test_fast_records_missing_controls_without_changing_admission(self):
        receipt = self._inspect(FAST, ["/bin/true"])
        self.assertTrue(receipt["decision"]["admitted"])
        self.assertFalse(receipt["enforced"])
        self.assertTrue(all(
            item["status"] == "unavailable" for item in receipt["controls"]))

    def test_declared_placement_capability_is_not_runtime_evidence(self):
        manifest = compile_capability_manifest(
            self.payload["authority_envelope"], "macos_seatbelt_local",
            False, self.payload["limits"],
        )
        decision = evaluate_launch(
            manifest, required_dimensions=("writable_data",),
            require_runtime=True,
        )
        self.assertFalse(decision["admitted"])
        self.assertIn(
            "runtime_observation",
            {item["dimension"] for item in decision["refusals"]},
        )

    def test_runtime_manifest_requires_an_observation_for_every_dimension(self):
        with self.assertRaisesRegex(ValueError, "observed enforcement is incomplete"):
            compile_capability_manifest(
                self.payload["authority_envelope"], "macos_seatbelt_local",
                False, self.payload["limits"],
                observed_enforcement={
                    "writable_data": {
                        "enforcement_class": "mechanical",
                        "enforcing_mechanism": "fixture",
                        "rationale": "fixture observation",
                    },
                },
            )


if __name__ == "__main__":
    unittest.main()
