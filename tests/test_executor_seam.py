from __future__ import annotations

import unittest

from pathlib import Path
from unittest import mock

from agentos.runner.adapter import PreparedRun
from agentos.runner.executor import Executor, LocalExecutor
from agentos.runner.process import ProcessHandle, RunPaths
from agentos.runner.worktrees import WorktreeAllocation
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


class LocalExecutorTest(unittest.TestCase):
    def test_exact_delegation(self):
        executor = LocalExecutor()
        handle = mock.Mock(spec=ProcessHandle)
        expected = object()
        kwargs = {
            "run_node_id": "run", "run_dir": Path("/tmp/run"),
            "argv": ["engine", "--flag"], "cwd": Path("/tmp/worktree"),
            "prompt": "prompt", "environment": {"KEY": "value"},
            "timeout_seconds": 12.5, "poll_interval_seconds": 0.4,
            "stdin_mode": "devnull", "setup_artifacts": ("config",),
        }
        with mock.patch("agentos.runner.executor.process.launch", return_value=expected) as launch:
            self.assertIs(executor.launch(**kwargs), expected)
        launch.assert_called_once_with(**kwargs)

        handle.supervisor_alive.return_value = True
        self.assertTrue(executor.supervisor_alive(handle))
        handle.supervisor_alive.assert_called_once_with()
        executor.cancel(handle)
        handle.cancel.assert_called_once_with()
        executor.cancel(handle, force=True)
        handle.kill_supervisor.assert_called_once_with()

    def test_protocol_has_exact_execution_operations(self):
        operations = {
            name for name, value in Executor.__dict__.items()
            if callable(value) and not name.startswith("_")
        }
        self.assertEqual(
            operations,
            {"launch", "matching_supervisors", "supervisor_alive", "cancel"},
        )


class _Adapter:
    stdin_mode = "devnull"
    setup_artifacts = ("adapter-config",)
    credential_environment_keys = ("PROVIDER_TOKEN",)

    def __init__(self):
        self.environment_values = {
            "PATH": "/usr/bin:/bin",
            "ADAPTER_SETTING": "preserved",
            "PROVIDER_TOKEN": "secret-value",
            "PYTHONDONTWRITEBYTECODE": "adapter-value",
        }
        self.environment_for_run_args = None

    def build_argv(self, **kwargs):
        raise AssertionError("service must consume PreparedRun")

    def environment(self):
        raise AssertionError("service should prefer environment_for_run")

    def environment_for_run(self, *, run_dir, network):
        self.environment_for_run_args = (run_dir, network)
        return self.environment_values

    def prepare_run(self, context):
        environment = dict(self.environment_for_run(
            run_dir=context.run_dir, network=context.network))
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        return PreparedRun(
            ("/bin/true", "--existing"), environment,
            self.stdin_mode, self.setup_artifacts,
        )


class _FakeExecutor:
    def __init__(self):
        self.calls = []
        self.handle = None

    def launch(self, **kwargs):
        self.calls.append(("launch", kwargs))
        self.handle = ProcessHandle("pending", 123, RunPaths(kwargs["run_dir"]))
        return self.handle

    def supervisor_alive(self, handle):
        self.calls.append(("supervisor_alive", handle))
        return True

    def matching_supervisors(self, **kwargs):
        self.calls.append(("matching_supervisors", kwargs))
        return []

    def cancel(self, handle, *, force=False):
        self.calls.append(("cancel", handle, force))
        if not force:
            raise RuntimeError("graceful failed")


class ServiceExecutorTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.fake = _FakeExecutor()
        self.factory = mock.Mock(return_value=self.fake)
        self.adapter = _Adapter()
        self.service = self.make_service(
            engines={"fake": self.adapter}, executor_factory=self.factory,
        )

    def test_factory_once_and_service_launch_contract(self):
        self.factory.assert_called_once_with()
        self.assertIs(self.service.executor, self.fake)
        # An APPROVED workflow row gives the launch a cursor to compute.
        mission = self.mission("executor-seam", goal="test")
        self.advance(mission.id, ("APPROVED", "approve"))
        allocation = WorktreeAllocation(
            run_id="alloc", repository_root=self.root.as_posix(),
            base_commit="0" * 40, branch_name="agentos/test",
            worktree_path=self.root.as_posix(), created_at="now",
        )
        with mock.patch.object(self.service, "_set_state"):
            self.service._launch_engine(
                mission_id=mission.id,
                payload={"engine": "fake", "limits": {"timeout_seconds": 42}},
                allocation=allocation, prompt="hello",
            )
        name, kwargs = self.fake.calls[0]
        self.assertEqual(name, "launch")
        self.assertEqual(kwargs["argv"], ["/bin/true", "--existing"])
        self.assertEqual(kwargs["prompt"], "hello")
        self.assertEqual(kwargs["environment"], {
            "PATH": "/usr/bin:/bin",
            "ADAPTER_SETTING": "preserved",
            "PROVIDER_TOKEN": "secret-value",
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        self.assertEqual(
            self.adapter.environment_values["PYTHONDONTWRITEBYTECODE"],
            "adapter-value",
        )
        self.assertEqual(
            self.adapter.environment_for_run_args,
            (Path(kwargs["run_dir"]), False),
        )
        self.assertEqual(kwargs["timeout_seconds"], 42.0)
        self.assertEqual(kwargs["stdin_mode"], "devnull")
        self.assertEqual(kwargs["setup_artifacts"], ("adapter-config",))
        self.assertEqual(
            kwargs["credential_environment_keys"], ("PROVIDER_TOKEN",))

    def test_default_factory_creates_local_executor(self):
        service = self.make_service()
        self.assertIsInstance(service.executor, LocalExecutor)

    def test_liveness_and_both_teardown_paths_use_executor(self):
        handle = mock.Mock(spec=ProcessHandle)
        self.assertTrue(self.service.executor.supervisor_alive(handle))
        try:
            self.service.executor.cancel(handle)
        except RuntimeError:
            self.service.executor.cancel(handle, force=True)
        self.assertEqual(
            self.fake.calls,
            [("supervisor_alive", handle), ("cancel", handle, False),
             ("cancel", handle, True)],
        )


if __name__ == "__main__":
    unittest.main()
