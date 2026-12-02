"""The Work-browser fixture must hold immutable, validated configuration.

Contradictory CLI scenarios exit before a server starts, the resolved
FixtureConfig is frozen, and every FixtureServer owns its own FixtureRuntime
so sequential or concurrent scenario servers cannot leak state.
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib.util
import io
import sys
import threading
import unittest
from contextlib import redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_tool():
    spec = importlib.util.spec_from_file_location(
        "verify_work_browser", ROOT / "tools/verify_work_browser.py")
    module = importlib.util.module_from_spec(spec)
    # Registered so the dataclass machinery can resolve the module's
    # deferred annotations while the body executes.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


TOOL = load_tool()

#: Default argparse values mirroring the tool's CLI surface.
_DEFAULT_ARGS = {
    "out": None,
    "serve_only": True,
    "without_policy": False,
    "without_missions": False,
    "without_decisions": False,
    "empty_decisions": False,
    "decision_answer_result": "success",
    "quota_recovery_decision": False,
    "without_jobs": False,
    "failed_job": False,
    "job_retry_fails": False,
    "backlog": "available",
    "retire_result": "success",
    "repositories": "available",
    "repository_root": "/repos/ANOTHER-REPOSITORY",
    "empty_work": False,
    "work_create_result": "success",
    "empty_builds": False,
    "all_build_states": False,
    "canvas_save_result": "success",
}


def _args(**overrides):
    values = dict(_DEFAULT_ARGS)
    values.update(overrides)
    return argparse.Namespace(**values)


class ContradictoryScenarioTest(unittest.TestCase):
    """Each contradictory flag combination exits naming both flags."""

    #: (case name, argv after --serve-only, both flag spellings the error
    #: message must name).
    CASES = (
        ("decisions_empty",
         ["--without-decisions", "--empty-decisions"],
         ("--without-decisions", "--empty-decisions")),
        ("decisions_quota",
         ["--without-decisions", "--quota-recovery-decision"],
         ("--without-decisions", "--quota-recovery-decision")),
        ("decisions_answer",
         ["--without-decisions", "--decision-answer-result", "failure"],
         ("--without-decisions", "--decision-answer-result")),
        ("jobs_failed",
         ["--without-jobs", "--failed-job"],
         ("--without-jobs", "--failed-job")),
        ("jobs_retry",
         ["--without-jobs", "--job-retry-fails"],
         ("--without-jobs", "--job-retry-fails")),
        ("retry_without_failed",
         ["--job-retry-fails"],
         ("--job-retry-fails", "--failed-job")),
        ("builds_empty_all_states",
         ["--empty-builds", "--all-build-states"],
         ("--empty-builds", "--all-build-states")),
        ("backlog_empty_retire",
         ["--backlog", "empty", "--retire-result", "failure"],
         ("--backlog empty", "--retire-result")),
        ("backlog_unavailable_retire",
         ["--backlog", "unavailable", "--retire-result", "failure-once"],
         ("--backlog unavailable", "--retire-result")),
        ("repositories_unavailable_root",
         ["--repositories", "unavailable", "--repository-root", "/repos/X"],
         ("--repositories unavailable", "--repository-root")),
        ("missions_all_states",
         ["--without-missions", "--all-build-states"],
         ("--without-missions", "--all-build-states")),
        ("missions_empty_builds",
         ["--without-missions", "--empty-builds"],
         ("--without-missions", "--empty-builds")),
    )

    def test_each_contradiction_exits_naming_both_flags(self):
        for name, argv, named_flags in self.CASES:
            with self.subTest(case=name):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as raised:
                        TOOL.main(["--serve-only", *argv])
                self.assertEqual(raised.exception.code, 2)
                for flag in named_flags:
                    self.assertIn(flag, stderr.getvalue())

    def test_contradictions_reject_before_any_server_exists(self):
        for name, argv, _named_flags in self.CASES:
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    TOOL.FixtureConfig.from_args(self._namespace(argv))

    @staticmethod
    def _namespace(argv):
        overrides = {}
        flags = {
            "--without-decisions": ("without_decisions", True),
            "--empty-decisions": ("empty_decisions", True),
            "--quota-recovery-decision": ("quota_recovery_decision", True),
            "--without-jobs": ("without_jobs", True),
            "--failed-job": ("failed_job", True),
            "--job-retry-fails": ("job_retry_fails", True),
            "--empty-builds": ("empty_builds", True),
            "--all-build-states": ("all_build_states", True),
            "--without-missions": ("without_missions", True),
        }
        valued = {
            "--decision-answer-result": "decision_answer_result",
            "--backlog": "backlog",
            "--retire-result": "retire_result",
            "--repositories": "repositories",
            "--repository-root": "repository_root",
        }
        tokens = iter(argv)
        for token in tokens:
            if token in flags:
                key, value = flags[token]
                overrides[key] = value
            elif token in valued:
                overrides[valued[token]] = next(tokens)
        return _args(**overrides)


class FrozenConfigTest(unittest.TestCase):
    def test_valid_flags_resolve_to_a_frozen_config(self):
        config = TOOL.FixtureConfig.from_args(_args(
            without_jobs=True, backlog="empty", repositories="unavailable"))
        self.assertFalse(config.jobs_available)
        self.assertTrue(config.backlog_empty)
        self.assertTrue(config.backlog_available)
        self.assertFalse(config.repositories_available)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            config.jobs_available = True

    def test_defaults_match_the_cli_defaults(self):
        config = TOOL.FixtureConfig.from_args(_args())
        self.assertEqual(config, TOOL.FixtureConfig())
        with self.assertRaises(dataclasses.FrozenInstanceError):
            config.repository_root = "/repos/OTHER"


class ServerIsolationTest(unittest.TestCase):
    """Scenario servers never share configuration or runtime state."""

    def _server(self, config):
        server = TOOL.FixtureServer(
            ("127.0.0.1", 0), TOOL.Handler, config, TOOL.FixtureRuntime(config))
        self.addCleanup(server.server_close)
        return server

    def test_sequential_servers_are_fully_isolated(self):
        first_config = TOOL.FixtureConfig(quota_recovery_decision=True)
        first = self._server(first_config)
        first.runtime.retire_attempts += 1
        first.runtime.backlog_retired = True
        first.runtime.requests.append({"operation": "retire_idea"})
        first.runtime.work["status"] = "planning"
        first.runtime.policy["workflow.mode"]["value"] = "guarded"

        second_config = TOOL.FixtureConfig(backlog_empty=True)
        second = self._server(second_config)
        self.assertIsNot(first.config, second.config)
        self.assertIsNot(first.runtime, second.runtime)
        self.assertTrue(first.config.quota_recovery_decision)
        self.assertFalse(second.config.quota_recovery_decision)
        self.assertTrue(second.config.backlog_empty)
        self.assertEqual(second.runtime.retire_attempts, 0)
        self.assertFalse(second.runtime.backlog_retired)
        self.assertEqual(second.runtime.requests, [])
        self.assertEqual(second.runtime.work["status"], "note")
        self.assertEqual(
            second.runtime.policy["workflow.mode"]["value"], "fast")
        # The first server keeps its own mutations: nothing was shared.
        self.assertEqual(first.runtime.retire_attempts, 1)
        self.assertTrue(first.runtime.backlog_retired)

    def test_fresh_runtime_swap_leaves_other_servers_untouched(self):
        config = TOOL.FixtureConfig()
        server = self._server(config)
        other = self._server(TOOL.FixtureConfig(work_empty=True))
        server.runtime.decision_answers = 3
        other.runtime.decision_answers = 7
        server.runtime = TOOL.FixtureRuntime(server.config)
        self.assertEqual(server.runtime.decision_answers, 0)
        self.assertEqual(other.runtime.decision_answers, 7)


class RuntimeEventsTest(unittest.TestCase):
    EVENT_NAMES = (
        "note_route_started", "note_route_release", "note_route_completed",
        "library_route_started", "library_route_release",
        "library_route_completed",
    )

    def test_events_are_per_instance_objects(self):
        config = TOOL.FixtureConfig()
        first = TOOL.FixtureRuntime(config)
        second = TOOL.FixtureRuntime(config)
        for name in self.EVENT_NAMES:
            with self.subTest(event=name):
                first_event = getattr(first, name)
                second_event = getattr(second, name)
                self.assertIsInstance(first_event, threading.Event)
                self.assertIsNot(first_event, second_event)
                first_event.set()
                self.assertFalse(second_event.is_set())
                first_event.clear()

    def test_runtime_seeds_mutable_state_fresh_each_time(self):
        config = TOOL.FixtureConfig(repositories_empty=True)
        first = TOOL.FixtureRuntime(config)
        first.repositories_empty = False
        first.work_create_attempts_by_title["Title"] = 2
        second = TOOL.FixtureRuntime(config)
        self.assertTrue(second.repositories_empty)
        self.assertEqual(second.work_create_attempts_by_title, {})
        self.assertIsNot(first.policy, second.policy)
        self.assertIsNot(first.work, second.work)


if __name__ == "__main__":
    unittest.main()
