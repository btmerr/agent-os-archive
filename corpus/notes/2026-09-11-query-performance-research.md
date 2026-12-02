# Database performance: research applied to Agent OS

Researched 2026-09-11 against PostgreSQL 18 and Agent OS `ba1e44b8`. This informs the authorized repair of the eight findings in the comprehensive query review. Recommendations below are design decisions, not claims that the repairs are already implemented.

The durable fix is to make interactive reads proportional to the requested result and incremental maintenance proportional to affected records. Keep immutable graph history as evidence. Maintain indexed current state for product reads. Check both read cost and the write cost introduced by each projection.

Local corpus retrieval found this direction in the original database migration plan and the July 31 backend review. Current code already provides ordered journal positions, atomic transactions, projection generations, and scoped access. The missing part is adoption across product paths.

## What the research adds

| Technique | Evidence | Application here |
| --- | --- | --- |
| Separate evidence storage from query storage | Microsoft's [CQRS pattern](https://learn.microsoft.com/en-us/azure/architecture/patterns/cqrs) permits separate read/write models in one database. | Maintain current mission, Work, policy, receipt, and activity facts in Postgres. Reuse the existing journal and projection code. |
| Incremental view maintenance | [DBSP, VLDB 2023](https://arxiv.org/abs/2203.16684) derives incremental computations for rich queries. The [PODS 2024 survey](https://arxiv.org/abs/2404.17679) explains update/query cost tradeoffs and fine-grained bounds. | Apply changes to the affected entity or group. Checkpoint the applied position in the same transaction. Replay and duplicate delivery must yield the same answer. A graph relationship change may affect multiple Work records; incremental does not mean constant work for every change. |
| Choose incremental versus rebuild by actual work | [Enzyme, SIGMOD 2026](https://arxiv.org/html/2603.27775v2) describes cost-based refresh planning and batching for analytical pipelines. | Use small updates during normal operation and an explicit rebuild for initial backfill or recovery. Measure maintenance fanout. Do not turn every read or periodic tick into a rebuild. Enzyme's Spark-scale performance results do not predict our latency. |
| Index the filter and the ordering | PostgreSQL documents [multicolumn indexes](https://www.postgresql.org/docs/18/indexes-multicolumn.html) and [ordered limited reads](https://www.postgresql.org/docs/18/indexes-ordering.html). | Lead with workspace/project and the lookup discriminator, then the existing stable ordering key. A receipt miss and latest policy lookup should seek directly into their matching range. Test absent values as well as recent hits. |
| Page keys before loading objects | PostgreSQL explains that [OFFSET still computes skipped rows](https://www.postgresql.org/docs/18/queries-limit.html). | Use the existing cursor contract, a matching index, and page-size-plus-one selection. Batch the selected IDs' facts. Preserve snapshot and lineage semantics when Work membership changes between pages. |
| Cache without a refresh stampede | Amazon's [caching experience](https://aws.amazon.com/builders-library/caching-challenges-and-strategies/) covers cold caches, expiration, and request coalescing. | One refresh per scoped key; bounded entries; project/domain revisions; explicit source position and age. A cold read must be bounded too. A summary may disclose stale data; command authorization must revalidate current facts. |
| Bound waiting as well as execution when a caller has an explicit deadline | Psycopg exposes [pool acquisition timeout and maximum waiting requests](https://www.psycopg.org/psycopg3/docs/api/pool.html). PostgreSQL has [statement, lock, and transaction timeouts](https://www.postgresql.org/docs/18/runtime-config-client.html). | An explicit caller deadline should include pool waits and all SQL, rather than resetting for each statement. A timeout is failure containment, not a performance improvement. This repair imposes no new fixed HTTP deadline; existing database protections remain. |

## Concrete repair choices

### 1. Keep queryable fields beside the original bytes

`node_reads.py` repeatedly converts `payload` and `provenance` from bytea into JSONB. Receipts, event kinds, engines, policy keys, and run identities need indexed lookup fields. Preserve original payload bytes, content digests, chain hashes, and ordering. Use maintained typed columns or a narrow derived table; do not replace authoritative bytes with normalized JSON.

PostgreSQL's [JSON documentation](https://www.postgresql.org/docs/18/datatype-json.html) distinguishes reparsing text from queryable JSONB and notes that JSONB changes representational details. A general GIN index can support appropriate containment queries, but it does not supply latest-first B-tree ordering. Use a small measured set of indexes for actual predicates. Keep fallback semantics for missing keys, JSON null, nested paths, and non-string values.

In our inspected database, `convert_from` is STABLE. Do not label a wrapper IMMUTABLE merely to force an expression index. A derived lookup table also avoids breaking existing positional inserts into `graph_nodes`.

**Disposable implementation finding:** an expression index over `md5(query_payload->>'kind')` was not used as a narrowing condition under the real RLS policy; the absent-key proof inspected all 482 fixture Events. The repair therefore stores scalar query keys as generated columns over the derived JSONB document and indexes those columns. Plain key equality can narrow before the exact JSON comparison. Hash keys only select candidates; exact comparisons remain mandatory. These hashes are lookup aids, not integrity hashes. Explicit column lists preserve imports and original graph writes.

For known finite groups such as engines or registered policy keys, use maintained heads or indexed per-key seeks. `DISTINCT ON` returning six rows is not proof that it reads only six rows.

### 2. Make mission and Work collection cost bounded

Select the page in SQL. Fetch selected nodes, settlement, recovery, admission, and run facts in batches inside one short scoped snapshot. Use counts or existence checks when callers need numbers or booleans. Do not load produced Event objects just to count them. Keep blob reads outside database transactions and read only the required tail where the artifact interface allows it.

Maintain Work membership/activity facts from affected relationships, including supersession and mission bindings. Cursor continuation must retain its defined boundary. A process cache of the entire Work graph does not solve cold or invalidated reads.

The implemented Work read model fetches incremental graph inputs and prepares sorted Work references outside HTTP requests. Indexed dependency positions exclude unrelated history. Cold or evicted cursor snapshots return explicit temporary unavailability while rebuilding; cached pages hydrate only selected mission facts. Relevant changes still recompute the bounded membership map with the existing binding-first resolver. This avoids duplicating its semantics; it is not a claim of constant-cost membership maintenance. The existing small Work fixture does not justify a separate durable index service.

Keep mission inclusion semantics while optimizing counts. The current graph-node join excludes mission rows without canonical nodes; removing it without preserving that condition changes behavior. A current-count projection needs atomic updates and rebuild equivalence. An indexed aggregate over current mission rows may be sufficient if measured cheaply, even though it is not constant-time.

### 3. Separate integrity observation from execution authority

Summary reads should consume a scoped background integrity observation with verification time, covered position, and stale/unavailable status. Execution and resource-reclamation decisions retain their exact verification requirements.

A verified prefix plus newly checked records proves append progress under the append-only assumption. It does **not** prove that old stored bytes have not since been altered by a privileged actor. Preserve full audit/recovery verification and never relabel a cached observation as a fresh full proof. This follows Agent OS invariant INV-008, including its documented tamper-detection limit.

### 4. Maintain reports instead of rebuilding them on HTTP requests

Use current usage aggregates and versioned, scoped report results. Update affected groups from new or superseding evidence. Publish completed results atomically; report coverage and age. Time-window expiration is itself an input: a days-based report can change even without a new journal entry. Include the time window and extractor version in cache identity.

PostgreSQL's ordinary [REFRESH MATERIALIZED VIEW](https://www.postgresql.org/docs/18/sql-refreshmaterializedview.html) executes the backing query again. `CONCURRENTLY` improves reader availability; it does not make arbitrary refreshes incremental. The existing temporary SQLite analytical export can remain an explicit analytical operation, but should leave the interactive request path.

### 5. Shorten the notification claim transaction

Find indexed eligible candidates before acquiring the workspace write-order lock. Inside the transaction, revalidate the exact candidate, epoch, current schedule, cancellation, and attempt state before recording the claim. Batch only where existing semantics permit it. Provider calls remain outside the transaction; ambiguous dispatches remain fenced.

PostgreSQL permits [SKIP LOCKED for queue-like consumers](https://www.postgresql.org/docs/18/sql-select.html), but it yields an inconsistent view and does not remove a separate shared lock. Agent OS deliberately serializes journal commits through the workspace head. Preserve that order and reduce work while holding it. Do not introduce an alternate lock order to claim a speedup.

### 6. Measure through the real access policy

Explain repaired queries using the runtime role, real workspace/project context, and representative values. An owner-role plan can hide RLS overhead. Preserve project and endpoint visibility on derived tables and recheck authorization before returning cached data.

PostgreSQL's [RLS guidance](https://www.postgresql.org/docs/18/ddl-rowsecurity.html) discusses both policy cost and concurrent permission-change races. Supabase documents a useful [statement-local initPlan optimization](https://supabase.com/docs/guides/database/postgres/row-level-security): wrap row-independent helper calls in a SELECT. Apply only where the result truly does not depend on the row; do not cache grants across requests or weaken the existing revocation locks. First measure whether policy work remains significant after reducing rows visited.

## Preventing the same failures from returning

Add focused behavioral checks to the existing test paths, using small disposable Postgres fixtures:

- Keep page size fixed while adding unrelated Event/Receipt history. Assert bounded materialization and query counts, and inspect SQL plans for the hot lookup cases. Runtime wall-clock measurements supplement these checks; they are noisy on shared hosts.
- Cover recent hits, absent keys, old matches, many matching history records, tied sort keys, and late/superseding evidence. One fast latest hit is insufficient evidence.
- Assert summary/readiness requests cannot call full graph verification, whole-graph export, or synchronous report refresh. Execution verification remains covered separately.
- Compare incremental results with a clean rebuild after updates, replay, rollback, restart, and duplicate input. Check source-position and generation handling.
- Exercise revoked principals, inaccessible projects, stale cache reads, competing claims, cancellation, and ambiguous dispatch. Performance changes must preserve these results.
- Observe both request cost and added write cost: query count, execution/fetch time, rows, pool waits, lock waits, projection lag, and WAL growth. Use the diagnostics already landed in `ba1e44b8`.

[EXPLAIN ANALYZE with BUFFERS](https://www.postgresql.org/docs/18/using-explain.html) distinguishes returned rows from rows visited, loop amplification, sort work, and buffer activity. Use it on disposable writes or read-only live probes. Plans can change with statistics; do not assert that every sequential scan is a defect.

[pg_stat_statements](https://www.postgresql.org/docs/18/pgstatstatements.html) is useful for cumulative database cost, but it requires preload configuration and a server restart. It is not installed here. The newly landed application metrics plus bounded plan probes are sufficient for these repairs; no new telemetry platform is needed.

## Techniques considered but not needed for this repair

`pg_ivm` now supports PostgreSQL 18 and immediate maintenance. Its [maintainer documentation](https://github.com/sraoss/pg_ivm) also describes view locking, query restrictions, bulk-update overhead, and owner-based RLS behavior; policy changes can require a refresh. Existing application projections fit our authorization and replay contracts more directly, so do not add the extension during this repair.

DBSP, factorized IVM, and Enzyme are valuable design references. Adopting their engines, adding a streaming platform, sharding, graph-database migration, read replicas, or blanket partitioning is not justified by the current evidence. The database has tens of thousands of graph records; the confirmed failures are work amplification and unindexed access paths.

No design guarantees that all future queries remain fast. The practical lasting protection is efficient shared read primitives, explicit maintenance/freshness semantics, and tests that catch work growing with irrelevant history. This requires no 1,000-project load test.

## Private-copy rehearsal

A read-only dump of the actual schema-28 database was restored into a disposable PostgreSQL cluster: 68,688 graph nodes, 72,631 edges, 1,002 missions and 14,019 journal records. The schema-29 upgrade took 18.7 seconds and verification of the original graph hashes passed. No live schema or service changed during this rehearsal.

| Operation | Observed elapsed time |
| --- | ---: |
| Missing receipt | 1.0 ms |
| Mission count | 1.9 ms |
| Latest canaries / policy | 1.6 / 1.3 ms |
| 20 mission summaries | 230 ms |
| 20 cached Work items | 128–190 ms |
| Portfolio | 443 ms |
| Cached usage report | 0.7 ms |

These are local observations, not latency guarantees. Work's initial build took 2.5 seconds outside HTTP. A cold HTTP read returns a pending response while that work runs. Profiling also found that the latest 100 Decision records included large answered records: eliminating those before Python decoding reduced a cached Work page from roughly 2.4 seconds. The existing latest-100 window, exact option checks and subsequent decision resolution remain intact.
