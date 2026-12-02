"""Host subprocess startup proof; imports no live graph or provider."""
from pathlib import Path
import subprocess
import sys
import unittest


class ReportStartupTest(unittest.TestCase):
    def test_direct_cli_starts_without_neighbor_shadowing_stdlib_operator(self):
        tool = Path(__file__).resolve().parents[1] / "tools/brain_zero_touch_report.py"
        result = subprocess.run([sys.executable, "-B", str(tool), "--help"],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--goal", result.stdout)
