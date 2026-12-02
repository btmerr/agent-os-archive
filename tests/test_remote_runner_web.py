import unittest
from contextlib import redirect_stdout
import io
from pathlib import Path
from unittest import mock

from tools import verify_remote_runner_browser

ROOT = Path(__file__).resolve().parents[1]

class RemoteRunnerWebContractTest(unittest.TestCase):
    def test_browser_request_cannot_succeed_with_only_source_observations(self):
        output = io.StringIO()
        with mock.patch("sys.argv", ["proof", "--browser"]), redirect_stdout(output):
            self.assertEqual(verify_remote_runner_browser.main(), 2)
        self.assertIn("unavailable", output.getvalue())

    def test_production_ui_exposes_host_and_structured_health(self):
        js = (ROOT / "agentos/web/app.js").read_text()
        css = (ROOT / "agentos/web/style.css").read_text()
        self.assertIn("execution_host", js)
        self.assertIn("renderHostHealth", js)
        self.assertIn("host-health-row", css)
        self.assertIn("max-width: 999px", css)

    def test_external_proof_runner_has_required_fixtures_and_viewports(self):
        script = (ROOT / "tools/verify_remote_runner_browser.py").read_text()
        for value in ("local", "remote-running", "remote-queued", "unreachable-host",
                      "1440x900", "390x844", "observations"):
            self.assertIn(value, script)

if __name__ == "__main__": unittest.main()
