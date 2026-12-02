import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

class RemoteRunnerIOSContractTest(unittest.TestCase):
    def test_models_and_surviving_surfaces_have_host_parity(self):
        # SystemView was retired with the 2026-07 redesign
        # (corpus/design/retired/ios-redesign-handoff.md); host parity holds on the product surfaces.
        model = (ROOT / "apps/ios/AgentOS/Models/Models.swift").read_text()
        work = (ROOT / "apps/ios/AgentOS/Screens/WorkView.swift").read_text()
        detail = (ROOT / "apps/ios/AgentOS/Screens/MissionDetailView.swift").read_text()
        self.assertIn("executionHost", model)
        self.assertIn("executionHost", work)
        self.assertIn('label: "host"', detail)

if __name__ == "__main__": unittest.main()
