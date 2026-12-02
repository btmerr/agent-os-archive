from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agentos.runner import process
from agentos.runner.process import ProcessError, ProcessHandle, RunPaths


class _PollClock:
    def __init__(self, on_tick=None) -> None:
        self.now = 0.0
        self.ticks = 0
        self.on_tick = on_tick

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.ticks += 1
        if self.on_tick is not None:
            self.on_tick(self.ticks)


class ProcessWaitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.paths = RunPaths(Path(self.temporary.name))
        self.paths.request.write_text("{}", encoding="utf-8")
        self.handle = ProcessHandle(
            run_node_id="run-test",
            supervisor_pid=987654321,
            paths=self.paths,
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def write_outcome(self) -> dict[str, object]:
        outcome: dict[str, object] = {
            "status": "finished",
            "provider_group_dead": True,
        }
        self.paths.outcome.write_text(json.dumps(outcome), encoding="utf-8")
        return outcome

    def wait_with_clock(
        self,
        clock: _PollClock,
        *,
        supervisor_alive: bool,
        timeout_seconds: float = 0.05,
    ) -> dict[str, object]:
        with mock.patch.object(
                process.time, "monotonic", side_effect=clock.monotonic), \
                mock.patch.object(
                    process.time, "sleep", side_effect=clock.sleep), \
                mock.patch.object(
                    ProcessHandle, "supervisor_alive",
                    return_value=supervisor_alive):
            return self.handle.wait(timeout_seconds=timeout_seconds)

    def test_committed_outcome_returns_after_late_request_cleanup(self) -> None:
        expected: dict[str, object] = {}

        def advance_cleanup(tick: int) -> None:
            nonlocal expected
            if tick == 1:
                expected = self.write_outcome()
            elif tick == 3:
                self.paths.request.unlink()

        clock = _PollClock(advance_cleanup)

        actual = self.wait_with_clock(clock, supervisor_alive=True)

        self.assertEqual(actual, expected)
        self.assertEqual(clock.ticks, 3)

    def test_supervisor_death_does_not_discard_committed_outcome(self) -> None:
        expected = self.write_outcome()

        def finish_cleanup(tick: int) -> None:
            if tick == 2:
                self.paths.request.unlink()

        clock = _PollClock(finish_cleanup)

        actual = self.wait_with_clock(clock, supervisor_alive=False)

        self.assertEqual(actual, expected)
        self.assertEqual(clock.ticks, 2)

    def test_dead_supervisor_without_outcome_raises_at_deadline(self) -> None:
        clock = _PollClock()

        with self.assertRaises(ProcessError) as raised:
            self.wait_with_clock(
                clock, supervisor_alive=False, timeout_seconds=0.02)

        self.assertEqual(
            raised.exception.code, "wait.supervisor_died_without_outcome")
        self.assertEqual(clock.now, 0.02)

    def test_unremoved_request_with_outcome_raises_at_deadline(self) -> None:
        self.write_outcome()
        clock = _PollClock()

        with self.assertRaises(ProcessError) as raised:
            self.wait_with_clock(
                clock, supervisor_alive=False, timeout_seconds=0.02)

        self.assertEqual(
            raised.exception.code, "wait.supervisor_cleanup_incomplete")
        self.assertEqual(clock.now, 0.02)


if __name__ == "__main__":
    unittest.main()
