import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


SPEC = importlib.util.spec_from_file_location(
    "queue_proof", Path(__file__).parents[1] / "tools/verify_queue_legibility_ui.py")
queue_proof = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(queue_proof)


class QueueProofContractTest(unittest.TestCase):
    def test_mixed_fixture_positions_are_unique_dispatch_order(self):
        rows = queue_proof.fixtures()["mixed"]
        self.assertEqual([r["mission_id"] for r in rows],
                         sorted(r["mission_id"] for r in rows))
        self.assertEqual([r["position"] for r in rows], [1, 2, 3, 4])
        self.assertEqual({r["blocker"] for r in rows},
                         {"writable_path_lease", "engine_capacity",
                          "repository_queue", "repo_capacity"})

    def test_validator_fails_closed_for_incomplete_observations(self):
        self.assertTrue(queue_proof.validate_observations({}))

    def test_complete_schema_passes(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            captures = {}
            for name in ("desktop", "mobile", "ios"):
                shot = root / f"{name}.png"; shot.touch()
                captures[name] = {"status": "passed", "screenshot": str(shot)}
            data = {"schema_version": 1, "captures": captures,
                    "checks": {name: True for name in queue_proof.CHECKS}}
            self.assertEqual(queue_proof.validate_observations(data), [])


if __name__ == "__main__": unittest.main()
