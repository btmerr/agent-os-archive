import unittest
from types import SimpleNamespace

from agentos.brain import OperatorBrain


class _Graph:
    def __init__(self, payload):
        self.node = SimpleNamespace(payload=payload)

    def require(self, unused):
        return self.node


class BrainContinuationAutonomyTest(unittest.TestCase):
    def required(self, payload):
        brain = object.__new__(OperatorBrain)
        brain.graph = _Graph(payload)
        return brain._continuation_authorization_required({
            "action": "answer_decision",
            "target": {"decision_id": "d", "choice": "continue"},
        })

    def test_light_continue_always_asks(self):
        self.assertTrue(self.required({
            "kind": "fix_exhausted_disposition", "severity": "light",
            "enforcement_path": False}))

    def test_enforcement_continue_always_asks(self):
        self.assertTrue(self.required({
            "kind": "fix_exhausted_disposition", "severity": "light",
            "enforcement_path": True}))
        self.assertTrue(self.required({
            "kind": "fix_exhausted_disposition", "severity": "enforcement"}))


if __name__ == "__main__":
    unittest.main()
