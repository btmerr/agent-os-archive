"""Fenced single-writer lease per workspace: one live holder, epoch on handoff.

Unlike the versioned `agentos/storage/*_schema.py` migrations, `install` here
is deliberately idempotent (`CREATE TABLE IF NOT EXISTS`, no `schema_versions`
row): it is not wired into the migration chain, and a future acquisition path
(stage 2c.2) is expected to call it opportunistically rather than once at
startup. The state machine itself is a pure decision over a plain lease row
and a timestamp, so `decide_acquire`, `decide_heartbeat`, and `check_epoch`
are exercised without a database connection; only `acquire` and `heartbeat`
touch `conn`, and they never import a driver module directly.
"""

import hashlib

LEASE_TIMEOUT_SECONDS = 300

DDL = """
CREATE TABLE IF NOT EXISTS agentos.workspace_writer_leases(
 workspace_id uuid PRIMARY KEY,
 holder_id text NOT NULL,
 host text NOT NULL,
 acquired_at double precision NOT NULL,
 heartbeat_at double precision NOT NULL,
 epoch bigint NOT NULL CHECK(epoch>=0)
);
"""
DIGEST = hashlib.sha256(DDL.encode()).hexdigest()


def install(conn):
    """Create `workspace_writer_leases` if it does not already exist."""
    conn.execute(DDL)


class LeaseHeldError(RuntimeError):
    """Refused: the recorded holder's heartbeat has not gone stale."""

    def __init__(self, holder_id, host):
        super().__init__(f"writer_fence.lease_held:{holder_id}:{host}")
        self.holder_id = holder_id
        self.host = host


class StaleEpochError(RuntimeError):
    """A caller's epoch no longer matches the recorded, fencing holder."""

    def __init__(self, epoch, current_epoch):
        super().__init__(f"writer_fence.stale_epoch:{epoch}!={current_epoch}")
        self.epoch = epoch
        self.current_epoch = current_epoch


def decide_acquire(row, *, holder_id, host, now):
    """Decide the outcome of an acquire attempt against `row` at time `now`.

    `row` is the current lease as a plain mapping with `holder_id`, `host`,
    `heartbeat_at`, and `epoch`, or `None` if the workspace has never had a
    lease. Returns the new lease row (a plain dict) on grant; raises
    `LeaseHeldError` naming the live holder's id and host on refusal.
    """
    if row is not None and now - row["heartbeat_at"] < LEASE_TIMEOUT_SECONDS:
        raise LeaseHeldError(row["holder_id"], row["host"])
    epoch = row["epoch"] + 1 if row is not None else 0
    return {
        "holder_id": holder_id, "host": host,
        "acquired_at": now, "heartbeat_at": now, "epoch": epoch,
    }


def check_epoch(row, epoch):
    """Require the caller's exact epoch, including rejection of future epochs."""
    if epoch != row["epoch"]:
        raise StaleEpochError(epoch, row["epoch"])


def decide_heartbeat(row, *, epoch, now):
    """Decide the outcome of a heartbeat at `now`; raises for a fenced epoch."""
    check_epoch(row, epoch)
    return {**row, "heartbeat_at": now}


def _fetch(conn, workspace_id):
    return conn.execute(
        "SELECT holder_id, host, acquired_at, heartbeat_at, epoch "
        "FROM agentos.workspace_writer_leases WHERE workspace_id=%s FOR UPDATE",
        (workspace_id,),
    ).fetchone()


def acquire(conn, workspace_id, *, holder_id, host, now):
    """Acquire a lease inside the caller's transaction; never overwrite a live holder."""
    first = decide_acquire(None, holder_id=holder_id, host=host, now=now)
    # A missing row cannot be locked by SELECT FOR UPDATE. The unique insert
    # serializes first acquisitions before any caller can receive epoch zero.
    inserted = conn.execute(
        "INSERT INTO agentos.workspace_writer_leases"
        "(workspace_id,holder_id,host,acquired_at,heartbeat_at,epoch) VALUES(%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT(workspace_id) DO NOTHING RETURNING epoch",
        (workspace_id, holder_id, host, now, now, first["epoch"]),
    ).fetchone()
    if inserted is not None:
        return first
    granted = decide_acquire(
        _fetch(conn, workspace_id), holder_id=holder_id, host=host, now=now)
    conn.execute(
        "UPDATE agentos.workspace_writer_leases SET holder_id=%s,host=%s,"
        "acquired_at=%s,heartbeat_at=%s,epoch=%s WHERE workspace_id=%s",
        (granted["holder_id"], granted["host"], granted["acquired_at"],
         granted["heartbeat_at"], granted["epoch"], workspace_id),
    )
    return granted


def heartbeat(conn, workspace_id, *, epoch, now):
    """Renew the workspace lease over `conn`, applying `decide_heartbeat`."""
    updated = decide_heartbeat(_fetch(conn, workspace_id), epoch=epoch, now=now)
    conn.execute(
        "UPDATE agentos.workspace_writer_leases SET heartbeat_at=%s WHERE workspace_id=%s",
        (updated["heartbeat_at"], workspace_id),
    )
    return updated
