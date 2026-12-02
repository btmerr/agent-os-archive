"""The background write budget (agentos/storage/write_budget.py, idea 01M5X3C2NS)."""

import unittest
from unittest import mock

from agentos.storage import write_budget

MB = 1024 * 1024


class WriteBudgetTest(unittest.TestCase):
    def setUp(self):
        write_budget.reset()
        self.addCleanup(write_budget.reset)

    def test_a_writer_over_budget_is_skipped_and_one_under_runs(self):
        counter = {"bytes": 0}
        read = lambda: counter["bytes"]
        self.assertIsNone(write_budget.admit(now=0.0, read=read, budget=300 * MB))
        counter["bytes"] = 100 * MB
        self.assertIsNone(write_budget.admit(now=20.0, read=read, budget=300 * MB), "under budget runs")
        counter["bytes"] = 400 * MB
        skipped = write_budget.admit(now=40.0, read=read, budget=300 * MB)
        self.assertTrue(skipped.startswith(write_budget.EXCEEDED), skipped)
        self.assertIn("400 MB in the last minute", skipped)
        self.assertIsNone(write_budget.admit(now=120.0, read=read, budget=300 * MB),
                          "a minute later the window holds only recent writes")

    def test_an_unmeasurable_host_admits_every_unit(self):
        self.assertIsNone(write_budget.admit(now=0.0, read=lambda: None, budget=1))

    def test_proc_io_is_parsed_and_a_missing_file_reads_none(self):
        with mock.patch("builtins.open", mock.mock_open(read_data="rchar: 9\nwrite_bytes: 4096\n")):
            self.assertEqual(write_budget.process_write_bytes(), 4096)
        self.assertIsNone(write_budget.process_write_bytes("/nonexistent/io"))

    def test_the_policy_key_sets_the_budget(self):
        with mock.patch("agentos.policy.get_int", return_value=10) as get_int:
            self.assertEqual(write_budget.budget_bytes(), 10 * MB)
        get_int.assert_called_once_with(write_budget.POLICY_KEY)


if __name__ == "__main__":
    unittest.main()
