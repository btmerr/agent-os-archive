# Local database performance diagnostics

Implementation source map, written before implementation. The accepted plan and
completed independent review are preserved beside this note.

The `doctor` CLI is the local operator entry point. Neither HTTP doctor route
receives these observations. Reading the cache requires the private runtime
configuration's exact workspace, principal and project and a fresh database
access check. A project owner is not automatically a local operator.

| Group | Source and meaning |
| --- | --- |
| Queries | Shared Psycopg client and named server cursors. Cumulative execute calls (one call per executemany batch), failures, elapsed time and max; fetch calls, failures, elapsed time and rows actually handed to Python. Execute excludes later fetch/materialization and transaction context manager wire commands. Constant SQL templates have opaque SHA-256 identities; dynamic/composed SQL uses `other`. No SQL, values, exception text, cursor names or result bodies are retained. |
| Pool | `ConnectionPool.get_stats()`: connection gauges and cumulative request wait/error counters, separately for each pool incarnation. Includes diagnostic acquisitions. In-use is pool size minus available; pool size can include connections being established. |
| Locks | Sample of current own-role sessions in this database waiting on locks. `pg_locks.waitstart` supplies age; missing wait-start is unknown. At most 32 sessions; counts describe the bounded sample. Application SQLSTATE 55P03 and 57014 counts are separate lock-unavailable and query-canceled observations, not a count of all waits. |
| Rows/bytes | Database tuple counters and block counters from `pg_stat_database`; blocks times `block_size` are logical block bytes read/hit, not result bytes or physical device I/O. Cursor result rowcount and affected rowcount are separate from fetched rows. |
| Lag | One repeatable-read observation of workspace journal head and active projection generation/checkpoint/version/error. Missing checkpoint gives unknown lag. Current portfolio reads use authoritative Mission rows directly. Projection freshness is position-based; no invented wall-clock checkpoint timestamp. |
| Pending effects | Counts and maximum age since intent for visible authorized projects, by pending/claimed/ambiguous state. Intent age comes from source journal `recorded_at`. Expired claims are counted without changing them. Claim age is unknown; renewable lease expiry is not its start. |
| Storage | `pg_database_size(current_database())`, cluster-wide `pg_stat_wal.wal_bytes`, and free bytes on the local state filesystem (`statvfs`, no paths exported). Generated WAL is not retained WAL. Retained WAL is unavailable with existing privileges and is not probed. |

Serve's existing worker-supervisor loop and worker heartbeat publication schedule
asynchronous snapshots, at most once per minute per pool. They do no collection
or history I/O inline. The Database owns and cancels/joins its collector before
closing the pool. Worker project services share the same collector. Serve is the
sole designated shared-counter source; worker publishes only its own query/pool
figures. Readers select one serve source and never sum database counters.
Each snapshot includes its process PID, pool incarnation and validated build
commit. Query labels are capped at 96 including `other`, with ten slow and ten
frequent entries; the underlying aggregates include labels outside those lists.

Each database observation retains the existing principal/project access checks
and their share locks, then sets the transaction read-only. Pool acquisition is
limited to 50 ms and each statement to 250 ms. A group that exceeds that bound
is unknown. Shared PostgreSQL counters include other clients and diagnostic
activity; the application query aggregates exclude the collector's statements.

Each group carries source, scope, observation time, sample interval, availability
and reset identity. Counters are cumulative, gauges current, growth explicitly
an interval delta. A restart, reset, backward counter, unknown value or
incompatible scope starts a new baseline. Database size may legitimately shrink.
Snapshots can fail or become stale without changing application readiness.

The local `database-performance` directory contains only `history.json`, `.lock`
and the bounded atomic publication scratch file `.next`, all mode 0600 under a
0700 directory. History holds at most 1,440 samples, 24 hours, four pool
incarnations, 8 MiB serialized, and 32 KiB per sample. Publication uses at most
16 MiB including scratch. Stale incarnations are retired during publication.
Symlinks and unsafe ownership/modes are refused. Corrupt regular history can be
replaced with a fresh baseline. History is disposable local data.

## Focused proof

`tools/postgres_performance_proof.py --postgres-bin <PostgreSQL 18 bin>` uses a
fresh socket-only cluster and no production configuration. It covers successful
and failed execute/fetch, named cursors and custom row factories, exact delayed
query attribution, pool exhaustion, real advisory lock waits, source journal
ages, checkpoint gaps, database/generated-WAL growth, denied statistics, counter
resets, read-only rejection, secret sentinels, cached-access revocation, request
path separation, cancellation and join-before-pool-close. Run with the installed
Psycopg 3.3.5 / pool 3.3.1 runtime.

The portable `test_database_performance` suite covers fixed label/top-list caps,
concurrent updates, history age/sample/byte/process/file limits, out-of-order
publication, malformed/private/symlink files, shared-source selection, async
scheduling and failed thread startup. Existing storage/worker/doctor regressions
and all 22 checks in `tools/postgres_core_proof.py` passed, including rollback,
nested scope rejection, pool identity reset and effect fencing.

The small interleaved overhead observation uses three batches of 100 ordinary
fixture SELECT/fetch calls for each cursor type. Representative medians were 1.54 ms plain
and 2.07 ms measured per batch (about 5.3 microseconds added per call). Earlier
observations varied with host load. This is an overhead observation, not a load
test or a tight timing gate. Instrumented fixture readiness met the existing
100 ms contract. Live verification remains a separate release requirement.

Source semantics: [PostgreSQL statistics](https://www.postgresql.org/docs/18/monitoring-stats.html),
[lock waits](https://www.postgresql.org/docs/18/view-pg-locks.html),
[Psycopg cursors](https://www.psycopg.org/psycopg3/docs/api/cursors.html),
and [pool statistics](https://www.psycopg.org/psycopg3/docs/advanced/pool.html#pool-stats).
