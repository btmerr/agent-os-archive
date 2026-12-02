"""Landing mutex: flock truth, crash safety, reentrancy, contention.

flock exclusion is per open-file-description, so cross-process behavior is
proven with real child processes, not threads.
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from tests.support import wait_until
from pathlib import Path

from agentos import landing
from agentos.landing import (
    LandingBusy,
    LandingMutex,
    acquire,
    held,
    lock_path,
    probe,
    status,
)

_HOLD_CHILD = """
import sys, time
sys.path.insert(0, {repo!r})
from agentos import landing
handle = landing.acquire(
    {identity!r}, state_root={root!r}, owner={{"kind": "operator"}},
    blocking=False)
assert handle is not None, "child failed to acquire"
print("HELD", flush=True)
time.sleep({hold_seconds})
handle.release()
print("RELEASED", flush=True)
"""

_REPO = Path(__file__).resolve().parents[1].as_posix()


def _spawn_holder(root: Path, identity: str, hold_seconds: float):
    child = subprocess.Popen(
        [sys.executable, "-c", _HOLD_CHILD.format(
            repo=_REPO, identity=identity, root=root.as_posix(),
            hold_seconds=hold_seconds)],
        stdout=subprocess.PIPE, text=True)
    line = child.stdout.readline().strip()
    child.stdout.close()
    if line != "HELD":
        child.kill()
        raise AssertionError(f"holder child did not acquire: {line!r}")
    return child


class LandingLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.identity = "https://github.com/example/repo"

    def test_acquire_release_roundtrip_records_owner(self):
        handle = acquire(self.identity, state_root=self.root,
                         owner={"kind": "operator", "verb": "landclean"},
                         blocking=False)
        self.assertIsNotNone(handle)
        record = json.loads(lock_path(self.root, self.identity).read_text())
        self.assertEqual(record["kind"], "operator")
        self.assertEqual(record["identity"], self.identity)
        self.assertEqual(record["pid"], os.getpid())
        self.assertTrue(probe(self.root, self.identity)["held"])
        handle.release()
        handle.release()  # idempotent
        probed = probe(self.root, self.identity)
        self.assertFalse(probed["held"])
        self.assertTrue(probed["record_stale"])

    def test_invalid_owner_kind_is_refused(self):
        with self.assertRaises(ValueError):
            acquire(self.identity, state_root=self.root,
                    owner={"kind": "gremlin"}, blocking=False)

    def test_nonblocking_contention_with_a_real_child_process(self):
        child = _spawn_holder(self.root, self.identity, hold_seconds=8)
        try:
            self.assertIsNone(acquire(
                self.identity, state_root=self.root,
                owner={"kind": "mission"}, blocking=False))
            with self.assertRaises(LandingBusy) as caught:
                with held(self.identity, state_root=self.root,
                          owner={"kind": "mission"}, blocking=True,
                          timeout=0.6):
                    pass
            self.assertTrue(caught.exception.holder.get("held"))
            self.assertEqual(
                caught.exception.holder["record"]["kind"], "operator")
        finally:
            child.kill()
            child.wait()

    def test_blocking_acquire_wins_after_holder_releases(self):
        child = _spawn_holder(self.root, self.identity, hold_seconds=1.2)
        try:
            handle = acquire(self.identity, state_root=self.root,
                             owner={"kind": "mission"}, blocking=True,
                             timeout=10)
            self.assertIsNotNone(handle)
            handle.release()
        finally:
            child.wait()

    def test_sigkilled_holder_releases_and_status_stays_truthful(self):
        child = _spawn_holder(self.root, self.identity, hold_seconds=60)
        self.assertTrue(probe(self.root, self.identity)["held"])
        os.kill(child.pid, signal.SIGKILL)
        child.wait()
        wait_until(
            lambda: not probe(self.root, self.identity)["held"],
            describe="SIGKILLed holder's lock release")
        probed = probe(self.root, self.identity)
        self.assertFalse(probed["held"])
        self.assertTrue(probed["record_stale"])
        self.assertFalse(probed["owner_pid_alive"])
        handle = acquire(self.identity, state_root=self.root,
                         owner={"kind": "deploy_drift"}, blocking=False)
        self.assertIsNotNone(handle)
        handle.release()

    def test_lock_file_is_never_recreated(self):
        first = acquire(self.identity, state_root=self.root,
                        owner={"kind": "operator"}, blocking=False)
        inode = os.stat(lock_path(self.root, self.identity)).st_ino
        first.release()
        second = acquire(self.identity, state_root=self.root,
                         owner={"kind": "mission"}, blocking=False)
        self.assertEqual(
            os.stat(lock_path(self.root, self.identity)).st_ino, inode)
        second.release()

    def test_mutex_is_reentrant_and_excludes_other_processes(self):
        mutex = LandingMutex(self.identity, self.root)
        self.assertTrue(mutex.acquire(blocking=False))
        self.assertTrue(mutex.acquire(blocking=False))  # reentrant
        self.assertTrue(probe(self.root, self.identity)["held"])
        mutex.release()
        self.assertTrue(probe(self.root, self.identity)["held"])
        mutex.release()
        self.assertFalse(probe(self.root, self.identity)["held"])

        child = _spawn_holder(self.root, self.identity, hold_seconds=8)
        try:
            self.assertFalse(mutex.acquire(blocking=False))
        finally:
            child.kill()
            child.wait()

    def test_with_statement_never_runs_unlocked(self):
        # The adversarial review's blocking finding: a flock timeout inside
        # __enter__ must raise, never silently run the body unlocked.
        child = _spawn_holder(self.root, self.identity, hold_seconds=8)
        mutex = LandingMutex(self.identity, self.root)
        body_ran = False
        try:
            with self.assertRaises(LandingBusy) as caught:
                import unittest.mock as mock
                with mock.patch.object(
                        landing, "DEFAULT_OPERATOR_TIMEOUT_SECONDS", 0.4):
                    with mutex:
                        body_ran = True
            self.assertFalse(body_ran)
            self.assertTrue(caught.exception.holder.get("held"))
        finally:
            child.kill()
            child.wait()

    def test_release_of_unacquired_mutex_raises(self):
        mutex = LandingMutex(self.identity, self.root)
        with self.assertRaises(RuntimeError):
            mutex.release()

    def test_raising_flock_acquire_never_leaks_the_rlock(self):
        import unittest.mock as mock
        mutex = LandingMutex(self.identity, self.root)
        with mock.patch.object(
                landing, "acquire", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                mutex.acquire(blocking=False)
        # The RLock must have been released on the raise: a normal acquire
        # from ANOTHER thread (which cannot reenter a leaked RLock) works.
        import threading
        outcome = {}

        def other_thread():
            outcome["ok"] = mutex.acquire(blocking=False)
            if outcome["ok"]:
                mutex.release()

        worker = threading.Thread(target=other_thread)
        worker.start()
        worker.join(timeout=5)
        self.assertTrue(outcome.get("ok"))

    def test_real_flock_errors_surface_instead_of_reading_as_busy(self):
        import unittest.mock as mock
        bad = OSError()
        bad.errno = 9  # EBADF — not contention
        with mock.patch.object(
                landing.fcntl, "flock", side_effect=bad):
            with self.assertRaises(OSError):
                acquire(self.identity, state_root=self.root,
                        owner={"kind": "operator"}, blocking=False)

    def test_status_probes_a_recordless_lock_truthfully(self):
        # A lock whose narrative write was lost must still report held-ness
        # from the flock itself, not from a recomputed identity path.
        child = _spawn_holder(self.root, self.identity, hold_seconds=8)
        try:
            path = lock_path(self.root, self.identity)
            with open(path, "r+", encoding="utf-8") as f:
                f.truncate(0)
            rows = status(self.root)
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["held"])
            self.assertIsNone(rows[0]["record"])
        finally:
            child.kill()
            child.wait()

    def test_status_lists_locks_and_degrades_on_garbage(self):
        handle = acquire(self.identity, state_root=self.root,
                         owner={"kind": "interactive"}, blocking=False)
        (self.root / landing.LANDING_DIR_NAME / "junk.lock").write_bytes(
            b"\xff\xfe not json")
        rows = status(self.root)
        by_identity = {row.get("identity"): row for row in rows
                       if "identity" in row}
        self.assertTrue(by_identity[self.identity]["held"])
        # Garbage narrative degrades to a free row keyed by filename —
        # never an exception out of status().
        junk = by_identity["junk"]
        self.assertFalse(junk["held"])
        self.assertIsNone(junk["record"])
        handle.release()

    def test_unresolvable_root_gets_a_stable_refusal_identity(self):
        with tempfile.TemporaryDirectory() as raw:
            first = landing.repository_identity_for_root(raw, self.root)
            second = landing.repository_identity_for_root(raw, self.root)
        self.assertEqual(first, second)
        self.assertTrue(first.startswith("!unresolved:")
                        or first.startswith("/") or "://" in first)


class DoctorLandingSectionTest(unittest.TestCase):
    def test_landing_section_shows_holder(self):
        from agentos.doctor import _landing_section
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            handle = acquire(
                "https://github.com/example/repo", state_root=root,
                owner={"kind": "operator", "verb": "landclean"},
                blocking=False)
            section = _landing_section(root)
            handle.release()
        rows = section["locks"]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["held"])
        self.assertEqual(rows[0]["record"]["kind"], "operator")


if __name__ == "__main__":
    unittest.main()
