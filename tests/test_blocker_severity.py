import unittest

from agentos.blocker_severity import classify_blocker_severity


class BlockerSeverityTest(unittest.TestCase):
    def test_known_light_signal(self):
        self.assertEqual("light", classify_blocker_severity(
            cause="overseer_blocked", blockers=["wording and repo convention"],
            docs_only=False))

    def test_behavioral_and_ambiguous_fail_closed(self):
        self.assertEqual("behavioral", classify_blocker_severity(
            cause="verification_failed", blockers="test failed: regression"))
        self.assertEqual("behavioral", classify_blocker_severity(
            cause="overseer_blocked", blockers="please address concern"))

    def test_enforcement_dominates_mixed_signals(self):
        self.assertEqual("enforcement", classify_blocker_severity(
            blockers=["wording", "approval digest boundary"], docs_only=True))
        self.assertEqual("enforcement", classify_blocker_severity(
            blockers="wording", enforcement_markers=["service.py"]))


if __name__ == "__main__":
    unittest.main()
