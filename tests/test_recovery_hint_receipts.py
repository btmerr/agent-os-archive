"""Recovery hints judge receipts without loading a repository index."""

import unittest
from types import SimpleNamespace
from unittest import mock

from agentos import service as service_module
from agentos.service import MissionService, _keep_commands


def _receipt(argv, head):
    return SimpleNamespace(type="Receipt", payload={
        "effect": "verification", "schema": next(iter(service_module.VERIFICATION_RECEIPT_SCHEMAS)),
        "binding": {"argv": argv, "head_commit": head},
        "output": {"stdout": {"path": "out.txt"}, "stderr": {"path": "err.txt"}}})


class RecoveryHintReceiptsTest(unittest.TestCase):
    def setUp(self):
        self.argv = ["python3", "-m", "unittest", "tests.test_x"]
        self.head = "h" * 40
        receipt = _receipt(self.argv, self.head)
        self.fake = SimpleNamespace(
            graph=SimpleNamespace(neighbors=lambda *_a, **_k: [(None, receipt)]),
            _narrowed_verification_commands=lambda allocation, head, commands:
                MissionService._narrowed_verification_commands(self.fake, allocation, head, commands))
        self.run = SimpleNamespace(id="run", payload={"run_dir": "/tmp/run"})
        self.allocation = SimpleNamespace(worktree_path="/tmp/wt", base_commit="b" * 40)
        self.payload = {"verification_commands": [self.argv]}
        for patcher in (
                mock.patch("agentos.protected_acceptance.proof_valid", return_value=True),
                mock.patch.object(service_module, "validate_verification_receipt", return_value=True),
                mock.patch.object(service_module, "receipt_timeout_seconds", return_value=1)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_keep_commands_never_plans_test_impact(self):
        with mock.patch.object(service_module, "plan_test_impact",
                               side_effect=AssertionError("repository index loaded")):
            self.assertTrue(MissionService._verification_receipts_valid(
                self.fake, self.run, self.allocation, self.payload, self.head, narrower=_keep_commands))

    def test_a_command_listed_twice_needs_one_receipt(self):
        payload = {"verification_commands": [self.argv, self.argv]}
        self.assertTrue(MissionService._verification_receipts_valid(
            self.fake, self.run, self.allocation, payload, self.head, narrower=_keep_commands))
        other = {"verification_commands": [self.argv, ["python3", "-m", "unittest", "tests.test_y"]]}
        self.assertFalse(MissionService._verification_receipts_valid(
            self.fake, self.run, self.allocation, other, self.head, narrower=_keep_commands))

    def test_default_check_still_narrows_and_fails_closed(self):
        manifest = SimpleNamespace(base_commit="b" * 40, head_commit=self.head, entries=())
        with mock.patch.object(service_module, "plan_test_impact",
                               return_value=SimpleNamespace(commands_on=lambda host: (tuple(self.argv),))) as plan, \
                mock.patch.object(service_module.manifest_mod, "generate_manifest", return_value=manifest):
            self.assertTrue(MissionService._verification_receipts_valid(
                self.fake, self.run, self.allocation, self.payload, self.head))
        plan.assert_called_once()
        with mock.patch.object(service_module, "plan_test_impact", side_effect=service_module.TestImpactError("x", "detail", "remedy")), \
                mock.patch.object(service_module.manifest_mod, "generate_manifest", return_value=manifest):
            self.assertFalse(MissionService._verification_receipts_valid(
                self.fake, self.run, self.allocation, self.payload, self.head))

    def test_recovery_hint_passes_the_no_narrowing_validator(self):
        captured = {}

        def eligibility(mission_id, *, row=None, receipt_validator=None):
            captured["validator"] = receipt_validator
            return SimpleNamespace(reason="stale", recommended_action="retry_run", details={})
        strict = mock.Mock(return_value=True)
        fake = SimpleNamespace(
            _verification_receipts_valid=strict, _recovery_eligibility=eligibility,
            _mission_row=lambda mission_id: {"state": "FAILED", "run_id": "run", "mission_id": mission_id},
            _recovery_failure_cause=lambda mission_id: None)
        hint = MissionService.recovery_hint(fake, "m1")
        self.assertEqual(hint.get("recommended_action"), "retry_run")
        self.assertTrue(captured["validator"](self.run, self.allocation, self.payload, self.head))
        strict.assert_called_once_with(self.run, self.allocation, self.payload, self.head, narrower=_keep_commands)
        fake._verification_receipts_valid = None
        MissionService.recovery_hint(fake, "m1")
        self.assertIsNone(captured["validator"], "no strict validator means no hint validator either")


if __name__ == "__main__":
    unittest.main()
