from __future__ import annotations

import tempfile
import threading
import time
import unittest

from pathlib import Path
from unittest import mock
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.runner.adapter import AdapterError, PreparedRun
from agentos.runner.claude import ClaudeAdapter
from agentos.runner.process import ProcessHandle, RunPaths
from agentos.runner.spawngate import gated_spawn
from agentos.runner.worktrees import WorktreeAllocation
from agentos.service import ServiceError
from tests.factories import NativeGraphCase


class SpawnGateTest(unittest.TestCase):
    def test_concurrent_spawns_have_minimum_adjacent_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            count = 6
            gap = 0.04
            barrier = threading.Barrier(count)
            observed: list[float] = []
            failures: list[BaseException] = []

            def worker() -> None:
                try:
                    barrier.wait()
                    gated_spawn(
                        state_root=root, engine_id="claude", gap_seconds=gap,
                        spawn=lambda: observed.append(time.monotonic()),
                    )
                except BaseException as exc:
                    failures.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(count)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5)
            self.assertFalse([thread for thread in threads if thread.is_alive()])
            self.assertFalse(failures)
            timestamps = sorted(observed)
            self.assertEqual(len(timestamps), count)
            for earlier, later in zip(timestamps, timestamps[1:]):
                self.assertGreaterEqual(later - earlier, gap)

    def test_launch_failure_propagates_without_recording_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(RuntimeError, "launch failed"):
                gated_spawn(
                    state_root=root, engine_id="claude", gap_seconds=10,
                    spawn=lambda: (_ for _ in ()).throw(RuntimeError("launch failed")),
                )
            started = time.monotonic()
            self.assertEqual(
                gated_spawn(
                    state_root=root, engine_id="claude", gap_seconds=10,
                    spawn=lambda: "ok",
                )[0],
                "ok",
            )
            self.assertLess(time.monotonic() - started, 1)

    def test_open_failure_propagates_without_spawn(self):
        called = False

        def spawn() -> None:
            nonlocal called
            called = True

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "agentos.runner.spawngate.Path.open", side_effect=OSError("denied")
        ):
            with self.assertRaisesRegex(OSError, "denied"):
                gated_spawn(
                    state_root=Path(tmp), engine_id="claude", gap_seconds=.01,
                    spawn=spawn,
                )
        self.assertFalse(called)

    def test_lock_failure_propagates_without_spawn(self):
        called = False

        def spawn() -> None:
            nonlocal called
            called = True

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "agentos.runner.spawngate.fcntl.flock", side_effect=OSError("lock failed")
        ):
            with self.assertRaisesRegex(OSError, "lock failed"):
                gated_spawn(
                    state_root=Path(tmp), engine_id="claude", gap_seconds=.01,
                    spawn=spawn,
                )
        self.assertFalse(called)

    def test_claude_opts_in(self):
        self.assertEqual(ClaudeAdapter.spawn_stagger_seconds, 3.0)


class _Adapter:
    def __init__(self):
        self.prepare_contexts = []

    def build_argv(self, **kwargs):
        raise AssertionError("service must consume PreparedRun")

    def environment(self):
        raise AssertionError("service must consume PreparedRun")

    def prepare_run(self, context):
        self.prepare_contexts.append(context)
        return PreparedRun(
            argv=("/bin/true",), environment={"PATH": "/usr/bin:/bin"},
            spawn_gap_seconds=float(
                getattr(self, "spawn_stagger_seconds", 0.0)),
        )


class ServiceSpawnGateTest(NativeGraphCase):
    def launch_fixture(self, engine, adapter):
        service = self.make_service(engines={engine: adapter})
        mission = self.mission(f"mission-{engine}", goal="test")
        self.advance(mission.id, ("APPROVED", "approve"))
        allocation = WorktreeAllocation(
            run_id="alloc", repository_root=self.root.as_posix(),
            base_commit="0" * 40, branch_name="agentos/test",
            worktree_path=self.root.as_posix(), created_at="now",
        )
        return service, mission, allocation

    def test_ungated_adapter_launches_directly_and_run_records_zero_wait(self):
        adapter = _Adapter()
        service, mission, allocation = self.launch_fixture("plain", adapter)

        def fake_launch(**kwargs):
            return ProcessHandle("pending", 123, RunPaths(kwargs["run_dir"]))

        with mock.patch.object(service.executor, "launch", side_effect=fake_launch) as launch_mock, \
             mock.patch("agentos.service.gated_spawn") as gate_mock, \
             mock.patch.object(service, "_set_state"):
            run = service._launch_engine(
                mission_id=mission.id, payload={"engine": "plain"},
                allocation=allocation, prompt="hello",
            )
        self.assertEqual(launch_mock.call_count, 1)
        gate_mock.assert_not_called()
        self.assertEqual(run.payload["spawn_gate_wait_seconds"], 0.0)
        self.assertEqual(len(adapter.prepare_contexts), 1)
        context = adapter.prepare_contexts[0]
        self.assertEqual(context.worktree, self.root)
        self.assertEqual(context.prompt_path.read_text(), "hello")

    def test_rendered_prompt_is_durably_recorded_on_the_run_node(self):
        # The supervisor deletes run_dir/prompt when the run ends; the Run
        # node payload is the corpus's durable copy of what the engine was
        # actually told. Analytics and any future training join on it.
        adapter = _Adapter()
        service, mission, allocation = self.launch_fixture("plain", adapter)

        def fake_launch(**kwargs):
            return ProcessHandle("pending", 123, RunPaths(kwargs["run_dir"]))

        with mock.patch.object(service.executor, "launch",
                               side_effect=fake_launch), \
             mock.patch.object(service, "_set_state"):
            run = service._launch_engine(
                mission_id=mission.id, payload={"engine": "plain"},
                allocation=allocation, prompt="exact rendered prompt")
        self.assertEqual(run.payload["prompt"], "exact rendered prompt")

    def test_gate_wait_is_recorded_on_run(self):
        adapter = _Adapter()
        adapter.spawn_stagger_seconds = 3.0
        service, mission, allocation = self.launch_fixture("claude", adapter)

        def fake_launch(**kwargs):
            return ProcessHandle("pending", 123, RunPaths(kwargs["run_dir"]))

        # The native process registry binds the handle to the Run's own
        # run_dir, so the stubbed gate still spawns through the fake launch.
        with mock.patch.object(service.executor, "launch", side_effect=fake_launch), \
             mock.patch(
            "agentos.service.gated_spawn",
            side_effect=lambda **kwargs: (kwargs["spawn"](), 1.25),
        ) as gate_mock, mock.patch.object(service, "_set_state"):
            run = service._launch_engine(
                mission_id=mission.id, payload={"engine": "claude"},
                allocation=allocation, prompt="hello",
            )
        self.assertEqual(run.payload["spawn_gate_wait_seconds"], 1.25)
        self.assertEqual(gate_mock.call_args.kwargs["gap_seconds"], 3.0)

    def test_adapter_preparation_failure_is_typed_before_spawn(self):
        adapter = _Adapter()
        service, mission, allocation = self.launch_fixture("plain", adapter)
        with mock.patch.object(
            adapter, "prepare_run",
            side_effect=AdapterError("run.sandbox_unavailable", "/sandbox"),
        ), mock.patch.object(service.executor, "launch") as launch_mock:
            with self.assertRaises(ServiceError) as raised:
                service._launch_engine(
                    mission_id=mission.id, payload={"engine": "plain"},
                    allocation=allocation, prompt="hello",
                )
        self.assertEqual(raised.exception.code, "run.sandbox_unavailable")
        launch_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
