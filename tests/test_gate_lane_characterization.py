"""Hermetic characterization of the gate-only composition surfaces
tests/test_server.py otherwise pins alone: server startup/shutdown's
cooccurrence rebuild lifecycle and a planning job's stream_path exposure.

Every assertion here mirrors an existing gate-only or already-hermetic pin
(cited on each test) but runs contained: the detached worker-plane child
process is never spawned, no live state-root policy reads (every
`policy_api.get_bool` key `serve()` consults is pinned, the 5d4ed73
`_unsplit_policy` pattern), and no `MissionService`/HTTP listener stand-up.
Proven at the deploy gate via tools/test_gate.py CANONICAL_LANES, not by
this mission's own verification_commands.
"""

from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agentos import policy as policy_api
from agentos.cooccurrence import schedule_rebuild, shutdown_rebuild
from agentos.server import serve


class CooccurrenceStartupShutdownLaneTest(unittest.TestCase):
    """Mirrors tests/test_server.py:66-112 (startup gating) and :341-377
    (shutdown join call), contained: the real worker-plane subprocess
    (`_WorkerSupervisor._spawn`) and the real Operator Brain (`BrainRuntime`)
    are both stubbed out, so nothing beyond `serve()`'s own composition
    logic runs."""

    @staticmethod
    def _pinned_policy(*, brain_enabled: bool):
        """Pin every policy key `serve()` consults for composition — not
        just runtime.split. brain.enabled falling through to the live
        state-root override is exactly the drift 5d4ed73 fixed for
        tests/test_server.py; this mirror pins it too."""
        real_get_bool = policy_api.get_bool

        def pinned(key):
            if key == "runtime.split":
                return False
            if key == "brain.enabled":
                return brain_enabled
            return real_get_bool(key)

        return mock.patch(
            "agentos.server.policy_api.get_bool", side_effect=pinned)

    def _serve_once(self, *, brain_enabled: bool):
        service = mock.Mock()
        service.graph = mock.Mock()
        service.state_root = Path("state")
        service.run_startup_canaries.return_value = {}
        server = mock.Mock()
        server.serve_forever.side_effect = RuntimeError("stop")

        with self._pinned_policy(brain_enabled=brain_enabled), \
                mock.patch("agentos.server.BackupScheduler"), \
                mock.patch("agentos.server.threading.Thread"), \
                mock.patch("agentos.server._WorkerSupervisor"), \
                mock.patch("agentos.server.BrainRuntime"), \
                mock.patch("agentos.server.schedule_rebuild") as rebuild, \
                mock.patch("agentos.server.shutdown_rebuild") as shutdown, \
                mock.patch("agentos.server.Jobs"), \
                mock.patch("agentos.server.make_handler"), \
                mock.patch("agentos.browser_http.install_serving_runtime"), \
                mock.patch("agentos.server.ThreadingHTTPServer",
                           return_value=server):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                serve(service)
        return service, rebuild, shutdown

    def test_startup_schedules_one_rebuild_when_brain_enabled(self):
        service, rebuild, shutdown = self._serve_once(brain_enabled=True)
        rebuild.assert_called_once_with(service.graph)
        shutdown.assert_called_once_with(service.graph)

    def test_startup_skips_rebuild_when_brain_disabled(self):
        service, rebuild, shutdown = self._serve_once(brain_enabled=False)
        rebuild.assert_not_called()
        shutdown.assert_called_once_with(service.graph)


class CooccurrenceShutdownJoinTest(unittest.TestCase):
    """Mirrors tests/test_server.py:456-491: the real cooccurrence worker
    lifecycle, no serve() involved — already hermetic in its source, just
    not previously pulled into a contained-safe module of its own."""

    def test_shutdown_joins_and_prevents_relaunch(self):
        entered = threading.Event()
        release = threading.Event()
        # The worker lifecycle only keys on the graph; rebuild is patched out,
        # so a plain object stands in and no graph.sqlite3 file is needed.
        # The worker sets are WeakSets, and a bare object() is not
        # weak-referenceable, so the key is an empty class's instance.
        class GraphKey:
            pass

        graph = GraphKey()

        def blocking_rebuild(_graph):
            entered.set()
            release.wait()

        with mock.patch(
                "agentos.cooccurrence.rebuild_cooccurrence",
                side_effect=blocking_rebuild):
            worker = schedule_rebuild(graph)
            self.assertIsNotNone(worker)
            self.assertTrue(entered.wait(1))
            stopped = threading.Event()
            failure = []

            def stop():
                try:
                    shutdown_rebuild(graph)
                except BaseException as exc:
                    failure.append(exc)
                finally:
                    stopped.set()

            closer = threading.Thread(target=stop)
            closer.start()
            time.sleep(.02)
            self.assertFalse(stopped.is_set())
            release.set()
            closer.join(1)
            self.assertEqual(failure, [])
            self.assertTrue(stopped.is_set())
            self.assertFalse(worker.is_alive())
            self.assertIsNone(schedule_rebuild(graph))


if __name__ == "__main__":
    unittest.main()
