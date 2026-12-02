"""Disposable repositories and injected replay runners; no model/network spend."""
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agentos import instruction_experiments as ie


class TaskRunner:
    """Actually edits a disposable task according to the visible instruction."""

    def __init__(self):
        self.seen = []
        self.roots = []

    def run(self, payload, root):
        repo = root / "repo"
        self.roots.append(root)
        assert not (repo / "answer.txt").exists(), "cross-cell contamination"
        instructions = (repo / "AGENTS.md").read_text()
        self.seen.append(instructions)
        # The original instruction misdirects this frozen task. The corrected
        # instruction causes the simulated agent to satisfy its independent check.
        (repo / "answer.txt").write_text("42" if "Use the task requirement." in instructions else "0")
        verification = subprocess.run(
            ["python3", str(root / "protected" / "acceptance.py"), str(repo)],
            capture_output=True, timeout=5)
        return {"agent": {"exit_code": 0, "runtime_seconds": 1.0},
                "verification": {"exit_code": verification.returncode},
                "observed_identity": payload["identity"],
                "metrics": {"tool_calls": 1, "tokens": 20,
                            "cost_usd": 0, "interventions": 0}}


class InstructionExperimentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "AGENTS.md").write_text("# Instructions\n\nAlways answer zero.\n\nKeep the other instruction.\n")
        (self.repo / "task.txt").write_text("Answer 42.")
        for command in (["init", "-q"], ["add", "."],
                        ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                         "commit", "-qm", "fixture"]):
            subprocess.run(["git", "-C", str(self.repo), *command], check=True,
                           capture_output=True, timeout=10)
        self.verifier = self.root / "verify.py"
        self.verifier.write_text("import sys\nfrom pathlib import Path\n"
                                 "sys.exit(0 if (Path(sys.argv[1]) / 'answer.txt').read_text() == '42' else 1)\n")
        self.options = dict(task="Answer 42.", instruction="AGENTS.md",
                            original="Always answer zero.", replacement="Use the task requirement.",
                            identity={"model": "fixture-model-1", "effort": "high",
                                      "harness_version": "fixture@1", "tools": ["write@1"],
                                      "image": "fixture@sha256:" + "a" * 64},
                            agent_command=["/opt/offline-agent"], acceptance_file=self.verifier,
                            acceptance_criteria="answer.txt contains exactly 42", repeats=3)

    def prepare(self, **changes):
        return ie.prepare(self.repo, **{**self.options, **changes})

    def test_snapshot_preserves_files_and_bytes_despite_export_attributes(self):
        expected = {"critical.py": b"assert True\n", "version.txt": b"$Format:%H$\n"}
        for name, content in expected.items():
            (self.repo / name).write_bytes(content)
        (self.repo / ".gitattributes").write_text(
            "critical.py export-ignore\nversion.txt export-subst\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Test",
                        "-c", "user.email=test@example.invalid", "commit", "-qm", "attributes"],
                       check=True, capture_output=True)
        files = self.prepare()["payload"]["files"]
        for name, content in expected.items():
            self.assertEqual(bytes.fromhex(files[name]["contents"]), content)
            self.assertEqual((self.repo / name).read_bytes(), content)

    def test_replays_task_variants_and_protects_source_and_acceptance(self):
        manifest = self.prepare()
        runner = TaskRunner()
        results = ie.run(manifest, runner, execute=True)
        report = ie.compare(manifest, results)
        self.assertEqual(report["arms"]["original"]["accepted"], 0)
        self.assertEqual(report["arms"]["revised"]["accepted"], 3)
        self.assertEqual(report["verdict"], "inconclusive")
        self.assertFalse(report["automatic_promotion"])
        self.assertIn("Always answer zero.", (self.repo / "AGENTS.md").read_text())
        self.assertFalse((self.repo / "answer.txt").exists())
        self.assertTrue(all("Keep the other instruction." in text for text in runner.seen))
        self.assertEqual(len({row["acceptance_digest"] for row in results["rows"]}), 1)
        self.assertEqual(len({row["initial_candidate_digest"] for row in results["rows"]}), 2)

    def test_removal_is_one_paragraph_and_safety_never_auto_promotes(self):
        manifest = self.prepare(replacement="", safety_related=True)
        results = ie.run(manifest, TaskRunner(), execute=True)
        report = ie.compare(manifest, results)
        self.assertTrue(report["safety_related"])
        self.assertFalse(report["automatic_promotion"])
        with self.assertRaises(ie.ExperimentError):
            self.prepare(replacement="One.\n\nTwo.")
        with self.assertRaises(ie.ExperimentError):
            self.prepare(original="Always answer zero.\n\nKeep the other instruction.")

    def test_missing_and_drifted_identity_cannot_count_as_acceptance(self):
        manifest = self.prepare()
        results = ie.run(manifest, TaskRunner(), execute=True)
        for row in results["rows"]:
            row["result"]["metrics"].pop("cost_usd")
            row["result"]["identity_matches_declared"] = True
            row["result"]["observed_identity"] = {**self.options["identity"], "model": "different-model"}
        results["digest"] = ie.digest({key: results[key] for key in ("experiment_digest", "rows")})
        report = ie.compare(manifest, results)
        self.assertEqual(report["arms"]["revised"]["accepted"], 0)
        self.assertIsNone(report["arms"]["revised"]["cost_usd"])
        self.assertIn("revised.observed_identity", report["missing"])

    def test_refuses_unknown_paths_dirty_source_online_commands_and_unpinned_image(self):
        for changes in ({"instruction": "../AGENTS.md"}, {"agent_command": ["/usr/bin/codex"]},
                        {"identity": {**self.options["identity"], "image": "fixture:latest"}},
                        {"timeout": 99999}, {"repeats": 0}):
            with self.subTest(changes=changes), self.assertRaises(ie.ExperimentError):
                self.prepare(**changes)
        (self.repo / "task.txt").write_text("dirty")
        with self.assertRaises(ie.ExperimentError):
            self.prepare()

    def test_manifest_and_results_drift_refused(self):
        manifest = self.prepare()
        with self.assertRaises(ie.ExperimentError):
            ie.run(manifest, TaskRunner())
        manifest["payload"]["task"] = "Different task"
        with self.assertRaises(ie.ExperimentError):
            ie.run(manifest, TaskRunner(), execute=True)
        manifest = self.prepare()
        results = ie.run(manifest, TaskRunner(), execute=True)
        results["rows"].pop()
        with self.assertRaises(ie.ExperimentError):
            ie.compare(manifest, results)

    def test_resealed_unsafe_manifests_are_still_refused(self):
        for key, value in (("timeout", 0), ("repeats", 1000),
                           ("agent_command", ["/workspace/execute"]),
                           ("instruction", "../AGENTS.md"),
                           ("replacement", "First.\n\nSecond.")):
            with self.subTest(key=key):
                manifest = self.prepare()
                manifest["payload"][key] = value
                manifest["digest"] = ie.digest(manifest["payload"])
                with self.assertRaises(ie.ExperimentError):
                    ie.run(manifest, TaskRunner(), execute=True)

    def test_snapshot_and_candidate_symlinks_are_refused(self):
        (self.repo / "link").symlink_to(self.root / "verify.py")
        subprocess.run(["git", "-C", str(self.repo), "add", "link"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Test",
                        "-c", "user.email=test@example.invalid", "commit", "-qm", "link"],
                       check=True, capture_output=True)
        with self.assertRaises(ie.ExperimentError):
            self.prepare()
        with self.assertRaises(ie.ExperimentError):
            ie._candidate(self.repo)

    def test_container_separates_agent_and_verifier_and_bounds_execution(self):
        payload = self.prepare()["payload"]
        cell = self.root / "cell"
        cell.mkdir()
        ie._cell(payload, "original", cell)
        calls = []

        def process(argv, timeout, **kwargs):
            calls.append((argv, timeout))
            return {"exit_code": 0, "stdout": "actual output", "runtime_seconds": 1}

        with patch.object(ie, "_bounded_process", side_effect=process), \
                patch.object(ie.subprocess, "run"), \
                patch.object(ie.DockerRunner, "_local_endpoint", return_value="unix:///fixture.sock"):
            result = ie.DockerRunner(execute=True).run(payload, cell)
        runs = [argv for argv, _ in calls if "run" in argv]
        self.assertEqual(len(runs), 2)
        self.assertTrue(all("--network=none" in argv and "--pull=never" in argv for argv in runs))
        self.assertFalse(any("dst=/protected" in arg for arg in runs[0]))
        self.assertTrue(any("dst=/workspace,readonly" in arg for arg in runs[1]))
        self.assertIn("/protected/acceptance.py", runs[1])
        self.assertEqual(runs[1][-3:], ["python3", "/protected/acceptance.py", "/workspace"])
        self.assertEqual(result["agent"]["stdout"], "actual output")

    def test_explicit_scratch_root_isolated_and_cleaned(self):
        scratch = self.root / "scratch"
        scratch.mkdir(mode=0o700)
        manifest = self.prepare()
        runner = TaskRunner()
        results = ie.run(manifest, runner, execute=True, scratch_root=scratch)
        self.assertEqual(ie.compare(manifest, results)["arms"]["revised"]["accepted"], 3)
        self.assertTrue(all(path.parent == scratch.resolve() for path in runner.roots))
        self.assertEqual(len(set(runner.roots)), 6)
        self.assertEqual(list(scratch.iterdir()), [])
        self.assertFalse((self.repo / "answer.txt").exists())
        scratch.chmod(0o755)
        with self.assertRaises(ie.ExperimentError):
            ie.run(manifest, runner, execute=True, scratch_root=scratch)
        scratch.chmod(0o700)
        link = self.root / "scratch-link"
        link.symlink_to(scratch)
        with self.assertRaises(ie.ExperimentError):
            ie.run(manifest, runner, execute=True, scratch_root=link)

    def test_docker_endpoint_remote_refusal_and_local_pinning(self):
        for endpoint in ("tcp://remote:2376", "ssh://remote", "unix://relative"):
            with patch.dict(os.environ, {"DOCKER_HOST": endpoint, "DOCKER_CONTEXT": ""}), \
                    self.assertRaises(ie.ExperimentError):
                ie.DockerRunner(execute=True)._local_endpoint()
        local_socket = socket.socket(socket.AF_UNIX)
        self.addCleanup(local_socket.close)
        endpoint = self.root / "docker.sock"
        local_socket.bind(str(endpoint))
        with patch.dict(os.environ, {"DOCKER_HOST": "unix://" + str(endpoint), "DOCKER_CONTEXT": ""}):
            runner = ie.DockerRunner(execute=True)
            selected = runner._local_endpoint()
        with patch.dict(os.environ, {"DOCKER_HOST": "tcp://remote:2376"}):
            self.assertEqual(runner._local_endpoint(), selected)
        with patch.dict(os.environ, {"DOCKER_CONTEXT": "remote-context", "DOCKER_HOST": selected}), \
                patch.object(ie, "_bounded_process", return_value={"exit_code": 0, "stdout": '"ssh://remote"'}), \
                self.assertRaises(ie.ExperimentError):
            ie.DockerRunner(execute=True)._local_endpoint()

    def test_resealed_result_binding_drift_is_refused(self):
        manifest = self.prepare()
        for field in ("acceptance_digest", "initial_candidate_digest"):
            with self.subTest(field=field):
                results = ie.run(manifest, TaskRunner(), execute=True)
                results["rows"][0][field] = "0" * 64
                results["digest"] = ie.digest({key: results[key] for key in ("experiment_digest", "rows")})
                with self.assertRaises(ie.ExperimentError):
                    ie.compare(manifest, results)

    def test_incomplete_execution_does_not_count_as_acceptance(self):
        manifest = self.prepare()
        for phase in ("agent", "verification"):
            for flag in ("timed_out", "output_truncated"):
                with self.subTest(phase=phase, flag=flag):
                    results = ie.run(manifest, TaskRunner(), execute=True)
                    for row in results["rows"]:
                        row["result"][phase][flag] = True
                    results["digest"] = ie.digest({key: results[key] for key in ("experiment_digest", "rows")})
                    report = ie.compare(manifest, results)
                    self.assertEqual(report["arms"]["revised"]["accepted"], 0)
                    self.assertIn("revised.complete_execution_output", report["missing"])

    def test_malformed_metrics_degrade_without_identity_confirmation(self):
        payload = self.prepare()["payload"]
        cell = self.root / "cell"
        cell.mkdir()
        ie._cell(payload, "original", cell)
        (cell / "repo" / ".agentos-observation.json").write_text("[]")
        with patch.object(ie.DockerRunner, "_invoke", return_value={"exit_code": 0}):
            result = ie.DockerRunner(execute=True).run(payload, cell)
        self.assertEqual(result["metrics"], {})
        self.assertIsNone(result["observed_identity"])
        self.assertIn("JSON object", result["metrics_error"])

    def test_output_and_time_bounds_have_no_success_verdict(self):
        overflow = ie._bounded_process([sys.executable, "-c", "print('x'*10000)"], 5, limit=100)
        self.assertTrue(overflow["output_truncated"])
        self.assertIsNone(overflow["exit_code"])
        self.assertLessEqual(len(overflow["stdout"]), 100)
        timeout = ie._bounded_process([sys.executable, "-c", "import time; time.sleep(10)"], .05)
        self.assertTrue(timeout["timed_out"])
        self.assertIsNone(timeout["exit_code"])
        closed = ie._bounded_process([sys.executable, "-c",
                                     "import os,time; os.close(1); os.close(2); time.sleep(10)"], .05)
        self.assertTrue(closed["timed_out"])

    def test_cli_prepares_private_manifest_and_refuses_unapproved_execution(self):
        cli = Path(__file__).resolve().parents[1] / "tools" / "instruction_experiments.py"
        paths = {}
        for key, value in (("old", self.options["original"]), ("new", self.options["replacement"]),
                           ("task", self.options["task"]), ("criteria", "answer.txt contains 42"),
                           ("identity", json.dumps(self.options["identity"])),
                           ("command", json.dumps(self.options["agent_command"]))):
            paths[key] = self.root / (key + ".txt")
            paths[key].write_text(value)
        output = self.root / "experiment.json"
        command = [sys.executable, str(cli), "prepare", "--repo", str(self.repo),
                   "--instruction", "AGENTS.md", "--acceptance-file", str(self.verifier),
                   "--acceptance-criteria", str(paths["criteria"]), "--output", str(output)]
        for key in ("old", "new", "task", "identity"):
            command.extend(["--" + key, str(paths[key])])
        command.extend(["--agent-command", str(paths["command"])])
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        refused = subprocess.run([sys.executable, str(cli), "run", "--experiment", str(output),
                                  "--output", str(self.root / "results.json")],
                                 capture_output=True, text=True, timeout=10)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("opt-in", refused.stderr)
        scratch = self.root / "cli-scratch"
        scratch.mkdir(mode=0o700)

        class FixtureRunner(TaskRunner):
            def __init__(self, execute=False):
                super().__init__()
                self.execute = execute

        main = runpy.run_path(str(cli))["main"]
        result_path = self.root / "cli-results.json"
        with patch.object(ie, "DockerRunner", FixtureRunner):
            result = main(["run", "--experiment", str(output), "--output", str(result_path),
                           "--execute", "--scratch-root", str(scratch)])
        self.assertEqual(result, 0)
        self.assertEqual(list(scratch.iterdir()), [])
        self.assertEqual(result_path.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
