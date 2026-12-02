"""Pure lease state-machine checks. No database, no socket, no network."""

import unittest

from agentos.storage.writer_fence import (
    LEASE_TIMEOUT_SECONDS, LeaseHeldError, StaleEpochError,
    check_epoch, decide_acquire, decide_heartbeat,
)


def lease(*, holder_id="holder-a", host="host-a", acquired_at=0.0, heartbeat_at=0.0, epoch=0):
    return {
        "holder_id": holder_id, "host": host,
        "acquired_at": acquired_at, "heartbeat_at": heartbeat_at, "epoch": epoch,
    }


class DecideAcquireTest(unittest.TestCase):
    def test_first_acquire_for_a_workspace_with_no_prior_lease_grants_epoch_zero(self):
        granted = decide_acquire(None, holder_id="holder-a", host="host-a", now=1000.0)
        self.assertEqual(granted, {
            "holder_id": "holder-a", "host": "host-a",
            "acquired_at": 1000.0, "heartbeat_at": 1000.0, "epoch": 0,
        })

    def test_second_acquire_is_refused_while_holder_heartbeat_is_within_timeout(self):
        current = lease(heartbeat_at=1000.0, epoch=3)
        now = 1000.0 + LEASE_TIMEOUT_SECONDS - 1
        with self.assertRaises(LeaseHeldError) as caught:
            decide_acquire(current, holder_id="holder-b", host="host-b", now=now)
        self.assertEqual(caught.exception.holder_id, "holder-a")
        self.assertEqual(caught.exception.host, "host-a")

    def test_acquire_at_exactly_the_timeout_boundary_is_granted(self):
        current = lease(holder_id="holder-a", host="host-a", heartbeat_at=1000.0, epoch=3)
        now = 1000.0 + LEASE_TIMEOUT_SECONDS
        granted = decide_acquire(current, holder_id="holder-b", host="host-b", now=now)
        self.assertEqual(granted["holder_id"], "holder-b")
        self.assertEqual(granted["epoch"], 4)

    def test_acquire_succeeds_once_heartbeat_is_older_than_the_timeout_and_fences_the_epoch(self):
        current = lease(holder_id="holder-a", host="host-a", heartbeat_at=1000.0, epoch=3)
        now = 1000.0 + LEASE_TIMEOUT_SECONDS + 1
        granted = decide_acquire(current, holder_id="holder-b", host="host-b", now=now)
        self.assertEqual(granted["holder_id"], "holder-b")
        self.assertEqual(granted["host"], "host-b")
        self.assertEqual(granted["acquired_at"], now)
        self.assertEqual(granted["heartbeat_at"], now)
        self.assertEqual(granted["epoch"], 4)

    def test_default_lease_timeout_is_300_seconds(self):
        self.assertEqual(LEASE_TIMEOUT_SECONDS, 300)


class CheckEpochTest(unittest.TestCase):
    def test_current_holder_epoch_returns_normally(self):
        check_epoch(lease(epoch=5), 5)

    def test_behind_epoch_raises_stale_epoch_error(self):
        with self.assertRaises(StaleEpochError) as caught:
            check_epoch(lease(epoch=5), 4)
        self.assertEqual(caught.exception.epoch, 4)
        self.assertEqual(caught.exception.current_epoch, 5)

    def test_future_epoch_is_not_a_current_lease(self):
        with self.assertRaises(StaleEpochError) as caught:
            check_epoch(lease(epoch=5), 6)
        self.assertEqual(caught.exception.epoch, 6)
        self.assertEqual(caught.exception.current_epoch, 5)


class DecideHeartbeatTest(unittest.TestCase):
    def test_current_holder_heartbeat_advances_heartbeat_at_and_keeps_epoch(self):
        current = lease(holder_id="holder-a", host="host-a", acquired_at=1000.0,
                         heartbeat_at=1000.0, epoch=3)
        updated = decide_heartbeat(current, epoch=3, now=1010.0)
        self.assertEqual(updated["heartbeat_at"], 1010.0)
        self.assertEqual(updated["epoch"], 3)
        self.assertEqual(updated["holder_id"], "holder-a")
        self.assertEqual(updated["host"], "host-a")

    def test_fenced_holder_heartbeat_fails_and_current_holder_is_unchanged(self):
        current = lease(holder_id="holder-b", host="host-b", acquired_at=2000.0,
                         heartbeat_at=2000.0, epoch=4)
        with self.assertRaises(StaleEpochError):
            decide_heartbeat(current, epoch=3, now=2010.0)
        # The decision function never mutates its input: the current holder's
        # epoch and heartbeat_at are exactly as recorded before the attempt.
        self.assertEqual(current["heartbeat_at"], 2000.0)
        self.assertEqual(current["epoch"], 4)

    def test_future_epoch_heartbeat_leaves_the_current_holder_unchanged(self):
        current = lease(heartbeat_at=1000.0, epoch=3)
        with self.assertRaises(StaleEpochError):
            decide_heartbeat(current, epoch=4, now=1010.0)
        self.assertEqual(current, lease(heartbeat_at=1000.0, epoch=3))


if __name__ == "__main__":
    unittest.main()
