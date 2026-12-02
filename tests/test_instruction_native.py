"""Native bridge contracts with fake transfers and verifier; no providers."""
import json
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agentos import instruction_experiments as ie
from tools.instruction_native import NativeRunner, COMMAND, BOUNDARY
import tools.instruction_native as native


class NativeInstructionTests(unittest.TestCase):
    def test_acceptance_never_crosses_provider_boundary_and_drift_is_rejected(self):
        image = "python@sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("repo", "protected", "input"):
                (root / name).mkdir()
            (root / "repo/AGENTS.md").write_text("Read carefully.")
            (root / "protected/acceptance.py").write_text("PRIVATE ACCEPTANCE")
            payload = {"agent_command": [COMMAND], "identity": {
                "model": "claude-opus-5-5", "effort": "high", "image": image,
                "harness_version": "fixture", "tools": [BOUNDARY, "protected-verifier:" + image,
                    "native-runner-source:" + hashlib.sha256(Path(native.__file__).read_bytes()).hexdigest()]},
                "task": "Compute 6 times 7.", "timeout": 30, "source_commit": "b" * 40}
            runner = NativeRunner(core_app="agentos-core", worker="fly-claude", verifier_image=image, execute=True)
            requests = []
            def command(argv, timeout):
                if "put" in argv and argv[4].endswith("request.json"):
                    requests.append(json.loads(Path(argv[4]).read_text()))
                if "get" in argv:
                    Path(argv[5]).write_text(json.dumps({"request_digest": requests[-1]["digest"],
                        "message": "42", "observed_identity": payload["identity"], "metrics": {}}))
            with patch.object(runner, "_command", side_effect=command), \
                    patch.object(runner.verifier, "_invoke", return_value={"exit_code": 0}) as verifier:
                result = runner.run(payload, root)
            self.assertEqual(result["verification"]["exit_code"], 0)
            self.assertEqual((root / "repo/.native-response.txt").read_text(), "42")
            self.assertNotIn("PRIVATE ACCEPTANCE", json.dumps(requests))
            self.assertNotIn("acceptance_script", requests[0])
            self.assertEqual(verifier.call_args.args[2], "verify")
            self.assertEqual(verifier.call_args.args[0]["identity"]["image"], image)
            payload["identity"]["tools"][-1] = "native-runner-source:" + "0" * 64
            with self.assertRaises(ie.ExperimentError):
                runner.run(payload, root)
            payload["agent_command"] = ["/usr/local/bin/claude"]
            with self.assertRaises(ie.ExperimentError):
                runner.run(payload, root)

    def test_refuses_unpinned_verifier_and_missing_execution_opt_in(self):
        for execute, image in ((False, "fixture@sha256:" + "a" * 64), (True, "fixture:latest")):
            with self.subTest(execute=execute), self.assertRaises(ie.ExperimentError):
                NativeRunner(core_app="agentos-core", worker="fly-claude", verifier_image=image, execute=execute)
