"""CLI proof over private disposable exports; native queue writes are injected."""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import maintenance

ROOT = Path(__file__).resolve().parents[1]


def observations():
    base = {"source_tree": "a" * 40, "environment": "fixture-runtime-v1",
            "test_id": "tests.test_example", "source_ref": "evidence:fixture"}
    return {"records": [{**base, "run_id": "1", "outcome": "pass"},
                        {**base, "run_id": "2", "outcome": "fail", "failure_kind": "assertion"}]}


class MaintenanceToolTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "input.json"

    def write(self, value):
        self.path.write_text(json.dumps(value))

    def invoke(self, command):
        return subprocess.run([sys.executable, "-B", str(ROOT / "tools/maintenance.py"),
                               command, "--input", str(self.path)],
                              capture_output=True, text=True, timeout=15)

    def test_each_report_cli_returns_machine_readable_data_without_state_changes(self):
        inputs = {"ci": {"runs": [], "opportunities": [], "window_days": 7},
            "flakes": observations(), "models": {"records": []},
            "retirement": {"candidates": [], "as_of": "2026-10-16T00:00:00Z"},
            "feedback": {"reviews": []}}
        for command, value in inputs.items():
            with self.subTest(command=command):
                self.write(value)
                result = self.invoke(command)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(json.loads(result.stdout)["schema"].startswith("agentos.maintenance-"))
                self.assertEqual(json.loads(self.path.read_text()), value)
                self.assertEqual(list(Path(self.temp.name).iterdir()), [self.path])

    def test_invalid_json_nonfinite_and_missing_fields_have_nonzero_exit(self):
        for body in ["{broken", '{"window_days":NaN}', '{"runs":[]}']:
            self.path.write_text(body)
            result = self.invoke("ci")
            self.assertEqual(result.returncode, 2)
            self.assertIn("maintenance refused", result.stderr)

    def test_queue_defaults_to_native_request_preview_without_calling_server(self):
        self.write(observations())
        output = StringIO()
        with patch.object(maintenance, "queue_request", side_effect=AssertionError("live write")), redirect_stdout(output):
            code = maintenance.main(["queue-proposal", "--input", str(self.path), "--group", "0",
                                     "--repo-root", str(ROOT)])
        self.assertEqual(code, 0)
        request = json.loads(output.getvalue())
        self.assertEqual(request["tool"], "queue_idea")
        self.assertFalse(request["starts_planning"])
        self.assertFalse(request["approves_work"])
        self.assertIn("Retain assertions", request["arguments"]["text"])

    def test_input_symlinks_and_special_files_are_refused_without_blocking(self):
        self.write({"reviews": []})
        link = Path(self.temp.name) / "link.json"
        link.symlink_to(self.path)
        with self.assertRaises(OSError):
            maintenance.read_input(link)
        fifo = Path(self.temp.name) / "input-fifo"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(ValueError, "regular_input_required"):
            maintenance.read_input(fifo)

    def test_explicit_queue_calls_existing_tool_once_without_retries(self):
        self.write(observations())
        with patch.object(maintenance, "queue_request", return_value={"idea_id": "fixture"}) as queue, redirect_stdout(StringIO()):
            code = maintenance.main(["queue-proposal", "--input", str(self.path), "--group", "0",
                                     "--repo-root", str(ROOT), "--execute"])
        self.assertEqual(code, 0)
        self.assertEqual(queue.call_count, 1)

    def test_instruction_cli_is_reachable_without_running_an_agent(self):
        result = subprocess.run([sys.executable, "-B", str(ROOT / "tools/maintenance.py"),
                                 "instructions", "--help"], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("prepare", result.stdout)
        self.assertIn("compare", result.stdout)
