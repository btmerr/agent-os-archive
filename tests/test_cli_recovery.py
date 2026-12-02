import unittest
from pathlib import Path


class CliRecoveryContractTest(unittest.TestCase):
    def test_retry_is_distinct_cli_spelling(self):
        source = (Path(__file__).parents[1] / "agentos" / "cli.py").read_text()
        self.assertIn('sub.add_parser("retry"', source)
        self.assertIn('service.retry_run(args.mission_id)', source)
        self.assertIn('sub.add_parser("run"', source)

    def test_override_reason_flag_is_available(self):
        source = (Path(__file__).parents[1] / "agentos" / "cli.py").read_text()
        self.assertIn('"--preflight-override-reason"', source)


if __name__ == "__main__":
    unittest.main()
