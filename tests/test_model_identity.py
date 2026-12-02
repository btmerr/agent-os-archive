"""Hermetic proofs that a run records the model it launched with.

No provider calls, no network, no subprocess, and no import of
agentos.runner.process or any supervisor-spawning helper.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos.runner.adapter import StreamSummary
from agentos.runner.claude import ClaudeAdapter
from agentos.runner.hermes import HermesAdapter
from agentos.runner.opencode import OPENCODE_DEFAULT_MODEL, OpenCodeAdapter
from agentos.service import MissionService, ServiceError, _effective_model_stamp
from agentos.workflow_profiles import FAST, lane
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


FAKE = Path("/tmp/fake")


class _UsageStub:
    """parse_stream double; sets usage_unparsed so the engine gate is visible."""

    def parse_stream(self, stdout_text: str) -> StreamSummary:
        del stdout_text
        summary = StreamSummary(tokens=1, event_count=1)
        summary.usage_unparsed = "absent"
        return summary


class AdapterEffectiveModelTests(unittest.TestCase):
    def test_claude_explicit_else_configured_else_none(self):
        unset = ClaudeAdapter(executable=FAKE / "claude")
        self.assertIsNone(unset.effective_model(None))
        self.assertEqual(unset.effective_model("claude-opus-4"), "claude-opus-4")
        configured = ClaudeAdapter(
            executable=FAKE / "claude", model="claude-sonnet-4")
        self.assertEqual(configured.effective_model(None), "claude-sonnet-4")
        self.assertEqual(
            configured.effective_model("claude-opus-4"), "claude-opus-4")

    def test_opencode_explicit_else_configured_default(self):
        pin = OpenCodeAdapter(executable=FAKE / "opencode")
        self.assertEqual(pin.effective_model(None), OPENCODE_DEFAULT_MODEL)
        self.assertEqual(pin.effective_model("opencode/other"), "opencode/other")
        configured = OpenCodeAdapter(
            executable=FAKE / "opencode", model="opencode/glm-5.2")
        self.assertEqual(configured.effective_model(None), "opencode/glm-5.2")
        self.assertEqual(
            configured.effective_model("opencode/other"), "opencode/other")

    def test_hermes_explicit_else_configured_else_none(self):
        unset = HermesAdapter(executable=FAKE / "hermes")
        self.assertIsNone(unset.effective_model(None))
        self.assertEqual(unset.effective_model("nous-hermes"), "nous-hermes")
        configured = HermesAdapter(
            executable=FAKE / "hermes", model="hermes-default")
        self.assertEqual(configured.effective_model(None), "hermes-default")
        self.assertEqual(configured.effective_model("override"), "override")


class EffectiveModelStampTests(unittest.TestCase):
    def test_records_non_empty_string_from_any_adapter(self):
        claude = ClaudeAdapter(
            executable=FAKE / "claude", model="claude-sonnet-4")
        self.assertEqual(
            _effective_model_stamp(claude, None),
            {"effective_model": "claude-sonnet-4"})
        self.assertEqual(
            _effective_model_stamp(claude, "claude-opus-4"),
            {"effective_model": "claude-opus-4"})
        opencode = OpenCodeAdapter(executable=FAKE / "opencode")
        self.assertEqual(
            _effective_model_stamp(opencode, None),
            {"effective_model": OPENCODE_DEFAULT_MODEL})
        hermes = HermesAdapter(executable=FAKE / "hermes")
        self.assertEqual(
            _effective_model_stamp(hermes, "nous-hermes"),
            {"effective_model": "nous-hermes"})

    def test_omits_key_when_adapter_returns_none(self):
        claude = ClaudeAdapter(executable=FAKE / "claude")
        self.assertEqual(_effective_model_stamp(claude, None), {})
        hermes = HermesAdapter(executable=FAKE / "hermes")
        self.assertEqual(_effective_model_stamp(hermes, None), {})

    def test_omits_key_when_adapter_lacks_the_method(self):
        self.assertEqual(_effective_model_stamp(object(), "ignored"), {})

    def test_omits_key_for_empty_string(self):
        adapter = SimpleNamespace(effective_model=lambda model: model or "")
        self.assertEqual(_effective_model_stamp(adapter, None), {})
        self.assertEqual(_effective_model_stamp(adapter, ""), {})


class RunUsageEffectiveModelTests(NativeGraphCase):
    def setUp(self):
        super().setUp()
        stub = _UsageStub()
        self.service = self.make_service(
            engines={
                "claude": ClaudeAdapter(executable=FAKE / "claude", state_root_path=self.root),
                "opencode": stub,
                "kimi": stub,
            },
        )

    def _run(self, *, engine: str, **payload):
        run_dir = self.root / "runs" / engine
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "stdout").write_text("", encoding="utf-8")
        body = {"engine": engine, "run_dir": str(run_dir), **payload}
        return self.graph.put_node("Run", body, {"creator": "test"})

    def test_claude_usage_event_carries_run_payload_model(self):
        run = self._run(engine="claude", effective_model="claude-opus-4")
        event = self.service._record_run_usage(run)
        self.assertEqual(run.payload["effective_model"], "claude-opus-4")
        self.assertEqual(event.payload["effective_model"], "claude-opus-4")

    def test_usage_event_reads_payload_for_every_engine(self):
        run = self._run(engine="opencode", effective_model="opencode/glm-5.2")
        event = self.service._record_run_usage(run)
        self.assertEqual(event.payload["effective_model"], "opencode/glm-5.2")

    def test_missing_run_key_leaves_usage_model_unset(self):
        run = self._run(engine="claude")
        self.assertNotIn("effective_model", run.payload)
        event = self.service._record_run_usage(run)
        self.assertIsNone(event.payload["effective_model"])

    def test_local_launch_stamps_only_the_prepared_claude_effort(self):
        # Keep the real adapter, receipt, Run and usage writer; never launch a
        # provider. Existing adapter tests separately exercise the sandbox wrap.
        adapter = self.service.engines["claude"]
        adapter.spawn_stagger_seconds = 0
        worktree = self.root / "worktree"
        worktree.mkdir()
        payload = {"engine": "claude", "model": "claude-opus-5-5",
                   "execution_effort": "high", "writable_paths": ["src"],
                   "repository": {"root": str(worktree), "base_commit": "a" * 40},
                   "limits": {"timeout_seconds": 10}}
        mission = self.graph.put_node("Mission", payload, {"creator": "test"})
        allocation = SimpleNamespace(worktree_path=str(worktree), base_commit="a" * 40, to_dict=lambda: {})
        executor = mock.Mock()
        executor.launch.return_value = SimpleNamespace(supervisor_pid=123)
        with mock.patch.object(self.service, "executor", executor), mock.patch.object(
                MissionService, "_recorded_lane", return_value=lane(FAST, source="test")), \
                mock.patch.object(self.service, "_active_obligation_block", return_value=None), \
                mock.patch("agentos.runner.claude.apply_write_sandbox", side_effect=lambda argv, **kw: argv):
            _, launched, _ = self.service._spawn_local_candidate(
                mission_id=mission.id, payload=payload, allocation=allocation,
                prompt="fixture", run_id="effort-launch",
                run_extra={"effective_execution_effort": "low"})
            for index, invalid in enumerate(("", 0, "ultra")):
                with self.assertRaises(ServiceError) as refused:
                    self.service._spawn_local_candidate(
                        mission_id=mission.id, payload={**payload, "execution_effort": invalid},
                        allocation=allocation, prompt="fixture", run_id=f"invalid-{index}")
                self.assertEqual(refused.exception.code, "claude.effort_invalid")
        executor.launch.assert_called_once()
        self.assertEqual(launched["effective_execution_effort"], "high")
        actual_argv = executor.launch.call_args.kwargs["argv"]
        self.assertEqual(actual_argv[-2:], ["--effort", "high"])
        from agentos.execution_admission import _digest
        self.assertEqual(launched["execution_admission"]["argv_digest"], _digest(actual_argv))
        self.assertNotEqual(_digest(actual_argv), _digest(actual_argv[:-2]))
        run = self.graph.put_node("Run", launched, {"creator": "test", "mission": mission.id})
        self.assertEqual(self.service._record_run_usage(run).payload["effective_execution_effort"], "high")

    def test_old_claude_run_does_not_inherit_unapplied_mission_effort(self):
        mission = self.graph.put_node("Mission", {"execution_effort": "high"}, {"creator": "test"})
        run = self.graph.put_node("Run", {"engine": "claude"}, {"creator": "test", "mission": mission.id})
        self.assertIsNone(self.service._record_run_usage(run).payload["effective_execution_effort"])

    def test_usage_unparsed_stays_gated_to_evidence_engines(self):
        kimi = self.service._record_run_usage(self._run(engine="kimi"))
        claude = self.service._record_run_usage(self._run(engine="claude"))
        self.assertEqual(kimi.payload["usage_unparsed"], "absent")
        self.assertIsNone(claude.payload["usage_unparsed"])


if __name__ == "__main__":
    unittest.main()
