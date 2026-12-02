# Database performance diagnostics

Status: independently reviewed; corrections incorporated. Requested by Brian on 2026-09-11. Review agent approved the approach subject to the scope, lock-age and cross-restart history corrections recorded below. Implementation is authorized in a separate task.

## Outcome

Complete the performance-observability sentence in the accepted database plan: query latency/frequency, pool and lock waits, rows/bytes processed, journal/projection lag, oldest pending effects, database size and WAL growth. Add one compact `database_performance` section to the existing operator diagnostics and a bounded local history. Keep normal application requests and readiness cheap.

The operating database migration is already delivered. This is a bounded diagnostics addition. No enterprise load tests, new monitoring service, paid infrastructure, provider/model trials, Agent OS repair missions, or reconstruction of retired worktrees. Brian explicitly retired the three obsolete recovery worktrees; do not reopen them. Do not bundle unrelated deep-doctor omissions into this work.

## Existing integration points

- `agentos/storage/database.py`: bounded Psycopg pool, scoped/nested transactions, query timeouts and access checks. Preserve these semantics.
- `agentos/storage/diagnostics.py`: current native shallow/deep doctor composition.
- `agentos/storage/runtime_health.py`: compact readiness; no historical metric collection here.
- `agentos/storage/journal.py`, `projections.py`, `effects.py`, `schema.py`: authoritative positions, checkpoints and effect state.
- Existing service/worker lifecycle and private state directory: own the collector and its shutdown. Reuse an appropriate existing background loop; do not install another daemon or timer service.
- `tools/postgres_rehearsal.py`: socket-only disposable PostgreSQL fixtures and scoped identities.
- `tools/operator.py`, `tools/test_gate.py`, `.claude/skills/agentos-deploy/SKILL.md`: normal proof, landing and release path. Current runner changes through `defae64b3c37354e21abd46b9f8e84ea7c868814` are pushed; their separate release verification belongs to the original task.

## Measurement contract

Every group records source, scope, observation time, sample interval, reset identity and availability. Missing or denied observations are unknown, never zero. Distinguish cumulative counters, current gauges and interval deltas. A reset/restart yields a new baseline, not negative growth. Avoid per-Mission or unbounded query labels.

| Group | Required observations | Semantics |
| --- | --- | --- |
| Queries | Calls, failures, total/mean/max duration grouped by stable operation/query-template identity; bounded top slow/frequent list | Cover SQL issued through the shared runtime database, including failures. Do not record raw SQL, parameter values, result contents or credentials. Name execute timing separately from fetch/materialization if not included. Use bounded aggregates, not raw spans or invented percentiles. |
| Pool | Connections in use/available, waiters, acquire wait time/count, acquisition timeouts | Reuse Psycopg pool counters where possible. Per-process pools remain separately identified; do not silently present serve-only observations as the whole application. |
| Locks | Observed blocked sessions and lock wait age; timeout counts when observed by application | Read bounded PostgreSQL activity/lock metadata, without query text. These are sampled current waits, not a historical exact count of every wait. |
| Rows/bytes | PostgreSQL tuple/block counters and application row counts where cheaply available | Label fetched/returned/affected rows and logical block bytes accurately. Do not call result size scan volume or cache hits physical disk reads. No EXPLAIN ANALYZE on application queries or payload serialization just to count bytes. |
| Lag | Source journal head, active projection checkpoint, position lag and freshness/error | Read one consistent scoped observation. Do not report zero for a missing checkpoint; direct authoritative reads are identified as such. No projection rebuild or graph mutation. |
| Pending work | Counts and oldest age for pending/claimed/ambiguous effects, including expired claims | Age uses the established durable source/claim timestamps. Measurement never claims, retries, fences or executes effects. |
| Storage | Database bytes, WAL bytes generated/retained where observable, free disk and growth over valid intervals | Distinguish WAL generation from retained files. Never recursively scan arbitrary paths or export host paths. Use an existing qualified local observation or PostgreSQL statistics with least privilege. |

Stable query identities should come from known parameterized SQL templates or explicit bounded operation names, not a homegrown SQL parser. Prefer instrumentation at the shared Psycopg connection/cursor boundary so all native domain stores are covered, including named server cursors used by usage and replay reads. Instrumenting only Connection.execute is insufficient. Preserve normal cursor behavior, transaction scope, exceptions, streaming and timeouts. Unknown/dynamic identities use a bounded fallback.

Verified runtime capabilities: pg_stat_database counters, pg_stat_wal.wal_bytes, own-role pg_stat_activity lock metadata, pg_database_size(current_database()), and Psycopg pool.get_stats are available. pg_stat_statements is absent; pg_read_all_stats is not granted; pg_ls_waldir() execution is denied. Deliver with existing privileges: measure generated WAL and leave retained WAL explicitly unavailable. No extension, grant or restart is needed or authorized for this feature. Do not automatically ask for elevated privileges to fill optional retained-WAL detail.

Lock wait age must use a qualified lock wait-start source when available. Otherwise report first-observed duration as a lower bound, or unknown. Query/transaction age is not lock wait age. Effects lack creation/claim timestamp columns: use the source journal recorded_at and call it age since intent. Claim age requires the actual claim journal event; lease_until is a renewable expiry, not a start time.

## Implementation sequence

1. Confirm APIs, actual installed Psycopg/PostgreSQL capabilities, lifecycle ownership and existing operator/HTTP authorization. Write a short field-to-source mapping before coding. Reuse current helpers. Inspect applicable invariants for instrumentation at the database/access boundary.
2. Add bounded in-memory query/pool aggregates and read-only scoped database measurements. Use only fixed labels or a capped map with an explicit overflow bucket. Keep collectors' own SQL distinct so monitoring does not inflate application-query figures. Never emit connection DSNs or exception strings.
3. Add a background snapshot publisher. Before coding, name its lifecycle owner: serve and worker are separate processes, and multi-project worker services share a database. Use one collector per pool, and never block worker heartbeat. Default to one sample per minute and at most 24 hours/1,440 samples, with explicit total byte and namespace/file-count caps across process restarts. Safely retire stale process incarnations. Each process owns its aggregates; designate a single source for shared PostgreSQL counters instead of summing duplicated serve/worker observations. Readers aggregate only compatible scopes/windows. Files are mode 0600 under a private state directory, published atomically. Refuse symlinks; tolerate corrupt/missing prior snapshots and transient database failure without changing application health. Stop and join before pools close. Data remains local and disposable.
4. Integrate `database_performance` into local operator doctor output with latest values, top bounded query rows, and recent growth. Database/cluster/pool totals and workspace journal/projection positions are local-operator information. A project owner is not a host operator. Both HTTP doctor routes share agent_doctor_projection; do not add global values to shared shallow diagnostics or leak them through that projection. Existing project-facing output may include only truly scoped values with current authorization rechecked before cached reads. Journal heads and projection generations are workspace-wide, not project-only. No new shared API/panel is required.
5. Run focused unit and disposable native proofs. Fix failures, document exact field meanings/availability, commit and land through the normal gates. Use Fly for portable checks and the existing Mac path only where genuinely native; do not run a second full gate alongside the release driver.
6. Verify the landed live revision: doctor exposes fresh metrics from ordinary activity; consecutive scheduled samples produce valid deltas; readiness stays within its existing contract; no secrets or new repeated exceptions appear. No synthetic large workload or provider call. Record completion against the original plan's metrics sentence and publish a concise result in the new task.

## Required proof

- A delayed fixture query changes only its measured aggregate; successful and failed calls are counted, parameters and distinctive secret sentinel strings are absent from output and history.
- A disposable exhausted pool records waiting/timeout; two disposable connections exercise a lock wait. The observer remains read-only, bounded and independently cancellable.
- Fixture rows, logical block counters, database growth, a journal/checkpoint gap, and old pending/claimed/ambiguous effects produce correctly labeled observations. Missing projection, permissions and counter resets yield explicit unknown/reset states.
- A reader cannot see another project's metrics. Revocation takes effect despite a populated cache. Cluster/host statistics are not exposed through an ordinary project endpoint.
- Metric/history label, byte, sample and total process-file caps work across restarts; malformed/symlink files are rejected safely; concurrent publication does not mix samples or double-count shared database counters; shutdown drains the collector before database closure.
- Prove the request path does not execute collection or history scans. Compare instrumented versus uninstrumented ordinary disposable work to identify material overhead; use structural assertions and report timings, not a flaky tight wall-time test or a load program.
- Existing transaction rollback, nested-scope rejection and pool identity-reset coverage still pass after instrumentation.

## Completion and ownership

The implementation task owns this diagnostics change, its focused fixes, tests, landing and live proof. It must preserve unrelated work and other release owners. Do not modify or interrupt the original task's active gate, automation, or worktree. Start from an isolated project worktree based on current main. Read current repository instructions; no gate overrides, failure-latch clearing, empty trigger commits or new spend.

All seven groups must have defined fields, meaningful proof and explicit production availability. An unavailable mandatory source is a clearly reported residual item, not a silently completed checkbox. Treat unknown values honestly; ask only if a genuinely new authority decision is necessary after completing everything independent of it. Use the existing approved local runtime privileges wherever possible.

Brian requested this work in a separate task so it does not interrupt the original conversation. Keep progress and questions there. Make routine implementation choices autonomously and continue until the authorized outcome is verified. Do not send progress back to the original task unless explicitly requested.
