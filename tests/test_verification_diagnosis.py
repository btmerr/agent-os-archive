"""The verification failure rule table, on messages copied from real runs."""

import unittest

from agentos.verification_diagnosis import (
    CANDIDATE, ENVIRONMENT, NEXT_STEPS, PLATFORM, TAIL_LINES, UNKNOWN, classify, diagnose)

# Real paths are shortened; the state-root prefix is not what the rule matches.
SCRATCH = "/srv/agent-os/runs/01m3/verification/scratch-3be5-43ca/project"
PLATFORM_CASES = {
    "hard-link alias": (
        "cannot bind original candidate identity: candidate worktree has a hard-link alias: "
        "apps/control-center/node_modules/.pnpm/@esbuild+darwin-arm64@0.28.1/node_modules/"
        "@esbuild/darwin-arm64/esbuild\n", "candidate has a hard-link alias"),
    "ignored content": (
        "cannot bind original candidate identity: candidate worktree has ignored content "
        "outside exact HEAD: apps/control-center/dist-preview/\n"
        "cannot validate candidate identity: candidate worktree has ignored content outside "
        "exact HEAD: apps/control-center/dist-preview/\n",
        "candidate has ignored content outside HEAD"),
    "sandbox EPERM": (
        "✗ Build failed in 297ms\nerror during build:\nEPERM: operation not permitted, mkdir "
        f"'{SCRATCH}/apps/control-center/dist-preview'\n    at async mkdir "
        "(node:internal/fs/promises:1501:10)\n",
        "sandbox denied an operation in the verification copy"),
    "dependency preparation": ("dependency.preparation_failed:pnpm\n",
                               "dependency preparation failed"),
}
ENVIRONMENT_CASES = {
    "pnpm offline": (" ERROR  fetch failed\nFor help, run: pnpm help install\n",
                     "network fetch failed"),
    "provider usage limit": (
        "■ You've hit your usage limit. Upgrade to Pro or try again at 3:05 PM.\n",
        "provider usage limit reached"),
    "missing tool": ("sh: pnpm: command not found\n", "a required tool is missing"),
}
PYTEST_FAILURE = (
    "FAILED tests/test_orders.py::test_limit_order_rounds - AssertionError: "
    "assert 10.01 == 10.0\n1 failed, 511 passed in 4.21s\n")
TSC_FAILURE = (
    "src/App.tsx(42,7): error TS2322: Type 'string' is not assignable to type 'number'.\n"
    " ELIFECYCLE  Command failed with exit code 2.\n")


def failed(stderr="", stdout="", code=1, **extra):
    return {"argv": ["pnpm", "test"], "exit_code": code, "timed_out": False,
            "stderr_tail": stderr, "stdout_tail": stdout, **extra}


class ClassifierTest(unittest.TestCase):
    def test_platform_refusals(self):
        for name, (text, reason) in PLATFORM_CASES.items():
            with self.subTest(name):
                self.assertEqual(classify(failed(text, code=126)), (PLATFORM, reason))

    def test_environment_failures(self):
        for name, (text, reason) in ENVIRONMENT_CASES.items():
            with self.subTest(name):
                self.assertEqual(classify(failed(text)), (ENVIRONMENT, reason))
        self.assertEqual(classify(failed("", "boom", code=127))[0], ENVIRONMENT)

    def test_genuine_failures_are_candidate(self):
        self.assertEqual(classify(failed(stdout=PYTEST_FAILURE))[0], CANDIDATE)
        self.assertEqual(classify(failed(stdout=TSC_FAILURE, code=2))[0], CANDIDATE)
        # An unrelated "permission denied" in candidate output is not a sandbox refusal.
        self.assertEqual(classify(failed("PermissionError: operation not permitted: /srv/x"))[0],
                         CANDIDATE)

    def test_no_output_is_unknown(self):
        self.assertEqual(classify(failed()), (UNKNOWN, "no output recorded"))

    def test_receipt_error_counts_as_output(self):
        observation = failed(code=126, receipt={"result": {"receipt_error": "dependency.lock_missing"}})
        self.assertEqual(classify(observation)[0], PLATFORM)


class DiagnoseTest(unittest.TestCase):
    def test_platform_leads_and_passing_commands_are_skipped(self):
        text = PLATFORM_CASES["ignored content"][0]
        view = diagnose([failed(stdout=PYTEST_FAILURE), failed(text, code=126),
                         {"argv": ["true"], "exit_code": 0, "stdout_tail": "ok"}])
        self.assertEqual(view["category"], PLATFORM)
        self.assertEqual(view["summary"],
                         "Verification failed: platform (candidate has ignored content outside HEAD)")
        self.assertEqual(view["next_step"], NEXT_STEPS[PLATFORM])
        self.assertEqual([item["category"] for item in view["failures"]], [CANDIDATE, PLATFORM])
        self.assertEqual(view["failures"][1]["exit_code"], 126)
        self.assertEqual(view["failures"][1]["argv"], ["pnpm", "test"])

    def test_tail_is_bounded_and_redacted(self):
        lines = [f"line {index}" for index in range(100)] + ["token=ghp_abcdefghijklmnopqrstuvwxyz0123"]
        view = diagnose([failed(stdout="\n".join(lines))])
        tail = view["failures"][0]["output"][0]
        self.assertEqual(tail["stream"], "stdout")
        self.assertEqual(len(tail["tail"].splitlines()), TAIL_LINES)
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz0123", tail["tail"])
        self.assertIn("line 99", tail["tail"])

    def test_candidate_next_step_reuses_recovery_wording(self):
        view = diagnose([failed(stdout=PYTEST_FAILURE)])
        self.assertIn("Repair the retained candidate or create a corrected specification",
                      view["next_step"])

    def test_timed_out_counts_as_failed_and_nothing_failed_is_unknown(self):
        view = diagnose([failed(stdout="waiting", code=0, timed_out=True)])
        self.assertTrue(view["failures"][0]["timed_out"])
        self.assertEqual(diagnose([])["summary"],
                         "Verification failed: unknown (no failed command was recorded)")
        self.assertEqual(diagnose(None)["failures"], [])


if __name__ == "__main__":
    unittest.main()
