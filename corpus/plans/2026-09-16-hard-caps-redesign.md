---
title: Hard caps and limits: inventory and redesign (2026-09-16)
source: repo
fetched: 2026-09-16
topics: limits, page caps, statement budget, ratchets, storage, product api
---

# Hard caps and limits: inventory and redesign

Brian asked on 2026-09-16 for every hard cap in the codebase and a better
design, after the Library tab failed on one: the native store refuses any
page above 1000 nodes, and two reads on the Library route asked for one
unbounded page. This note inventories the caps by family, says which ones
have already caused failures, and proposes one design rule per family.

## What went wrong, concretely

| Date | Cap | Failure |
| --- | --- | --- |
| 2026-09-10 onward | native page cap 1000 (`storage.invalid_page_size`) | Library route 500 (memories over 1,931 Memory nodes; visuals scan over 55,000 Events and Receipts). Fixed by paging, PR #1028. |
| 2026-09-16 | same cap | calibration harvest could not scan adjudications, PR #1021. |
| 2026-09-14 to 16 | 5 s statement budget, 4.5 s lock timeout | reply jobs lost, delivery ticks cancelled, one Brain sense failure under a full gate. |
| 2026-09-12, 2026-09-16 | mission-get census ceiling 317 | main red for a day after PR #1016 added one `payload.get("repository")`; found only when the module was selected. |
| 2026-09-15 | near-clone line ceiling 9231 | mission 4's candidate refused; mission 5b spent its last hour fighting 9247 vs 9231. |
| 2026-09-16 | wedged-idle 3 windows of 15 s | false alarms on every long model turn. |

Two kinds of cap are mixed together here. Storage caps protect the database
from one caller reading everything. Ratchet caps protect the codebase from
growing worse. Both fail the same way: the number is a constant, the caller
has no way to ask for the right thing, and the failure surfaces as an
exception far from the cause.

## Inventory

### 1. Storage page caps (the family that broke the Library)

Every native read is bounded by a literal:

- `ProjectGraph.nodes_of_type`, `repository_memories`, `mission_rows`,
  `jobs`, `graph_window`, `storage/graph.py` traversals: page 1 to 1000
  (`storage.invalid_page_size`, `storage.mission_page_required`).
- `node_reads.select` and `brain_reads`: materialization cap 10,000
  (`storage.graph_materialization_limit`).
- `Database.transaction`: `statement_timeout_ms` 1 to 5000, lock timeout
  statement minus 500 ms, pool timeout capped by the same budget.
- "Probe" reads that raise instead of paging when a set exceeds 1000:
  watchdog missions and decisions, startup reconcile, failed recovery,
  launch recovery, unpark, notification pending and schedule, engine reroute,
  groom open decisions and observations, pipeline choices and restart
  history, planning job history, mission receipts, idea lifecycle, graph
  traversal, approved missions, impact dossier (23 distinct error codes).
- Source captures for backups and exports: 10,000 rows or 64 MiB
  (security, bookkeeping, credential, policy staging).
- Event anchors 10,001; conversation lineage 10,000; connector pending 100;
  job recoveries and github ledgers pages 100.

Against those caps, 91 call sites still ask for one page of 100,000 or
2,147,483,647 nodes (`rg 'limit=(100000|2_147_483_647|1_000_000)' agentos`).
Most sit behind an `isinstance(graph, ProjectGraph)` branch that routes the
native store to a bounded query, but not all: `mission_queries.memories`,
`library_product.list_visuals` and `service.raw_memories` had no branch and
failed live until PR #1028. The others are one refactor away from the same
failure, because nothing checks the pairing.

### 2. Time and load budgets

- 5 s statement budget for every caller, planning jobs included.
- Deploy gate host-load deferral 1.5 per CPU, 15 min max (#1009);
  re-verify load wait 300 s (#1020).
- Wedged-idle: 3 windows of 15 s, no stdout and no CPU (`service.py`,
  `runner/process.py`).
- Watchdog: heartbeat 300 s, red park 1800 s, orphan 6 h, canary 24 h,
  rescue window 14 days and 3 pages.
- Quota cooldown 60 min, quota age 24 h; canary age 24 h.
- Event long-poll 32 concurrent, cockpit change wait 25 s.

### 3. Product and API page sizes

- Product APIs: default 50, max 100 (`product_core`); memories 500;
  repositories 200; portfolio 500 rows and 3,650 days; event page 100
  default, 500 max; visual history page 200; work cursor 2,048 bytes;
  request body 1,000,000 bytes; push title 48 and body line 120 chars.

### 4. Content and prompt sizes

- Corpus chunk 3,500 chars, packet 4,800 chars and 4 chunks, snippet 64
  tokens; observations 60,000 chars (sense loop); Brain message 1,200 chars;
  planner memory context 20, sense budget 4; capture 1 MiB; Fly timing
  12,000 and report 16,000 bytes; groom heads 500; queue-groom outcome 4 MiB;
  GitHub observation 1 MiB; execution capabilities 64.

### 5. Structure and shape ratchets (tests that fail on a number)

- `test_mission_contract`: mission-get census ceiling 317 (base 333).
- `test_structure_ratchet_lane` with `tools/slopcheck_baselines.json`:
  per-hotspot lines of code and high-complexity mass, repository near-clone
  lines (9231), ledger size caps (128 records, 128 KiB, 16 KiB baselines).
- Prompt registry pins (sha256 per template), invariant document rendered
  byte for byte, response-shape fixtures, settings category test.
- Move-proof novel lines 40; impact node cap 500 and depth 12.

### 6. Policy-driven limits (already adjustable, but static per deploy)

- `graph.window_max`, `graph.window_default`, `admission.max_concurrent_per_repo`
  (3), `AGENTOS_REPO_SLOTS`, engine slots, fix budget, `limits.max_diff_lines`
  and `max_files` per mission, timeouts per mission.

## Why the caps keep failing

1. The cap and the caller disagree and nothing checks the pair. A reader
   written against SQLite asks for "everything"; the native store has a
   page contract; the mismatch is discovered by a user.
2. The cap is a constant, not a budget. 5 s is right for a delivery tick
   and wrong for a planning job; 1000 nodes is right for a page and wrong
   for a scan. One number serves both, so one of them fails.
3. The failure is an exception with no remedy attached. `invalid_page_size`
   says what was refused, not what to do; the route turns it into a 500
   with an empty detail.
4. Ratchets fail late. The census and the near-clone ceiling are checked by
   test modules the gate selects by impact, so a landing that crosses one is
   discovered a day later when something else selects the module.
5. Probes that raise on overflow (the 23 `*_limit` codes) assume the set
   stays small. Several of those sets grow without bound (decisions,
   receipts, notifications), so the raise is a deferred outage.

## Implementation contract after review

The inventory above records the diagnosis. The implementation is one change
covering all six rules and the review corrections, rather than a zero-violation
gate landed ahead of the callers it would reject. The current machine-readable
inventory is `python3 -B -m agentos.limit_inventory --check`.

### Rule 1. Distinguish bounded pages from complete scans

`Graph.iter_type`, `ProjectGraph.iter_type` and `node_reads.iter_select`
provide complete typed scans. Native pages use a fixed publication horizon and
keyset continuation in the requested order. They release page read connections
before yielding, or inherit a caller-owned transaction when one exists. The
archived SQLite implementation retains its existing single-read semantics.

Oversized node, filtered-selector, Event and receipt scans migrate together.
Bounded product/history views can stop an iterator early. Complete projections
that need to revisit records materialize deliberately. Report wrappers preserve
caching and usage normalization when they consume an iterator.

The AST check targets the actual graph APIs and their imported selector aliases.
A graph page remains at most 1000 nodes; the filtered materializer retains its
explicit complete-or-refuse probe contract. HTTP status values, permission bits
and unrelated `limit` arguments are not violations. The inventory states which
source constructs it covers; it does not claim every literal is an operating cap.

### Rule 2. Bound transactions by caller

Interactive statements default to 5 seconds, job statements to 30 seconds with
20-second lock waits, and report snapshots to 60 seconds. The settings are
registered operating policies. Planning workers and Brain turns select the job
class; calibration, grooming, portfolio and scoreboard reports select reports.
Nested defaults inherit the current transaction. Explicit nested calls cannot
increase its budget, and report domain writes are refused. Explicit cooperative
read deadlines remain stricter. A timeout never certifies an unknown job outcome
as safe to replay.

### Rule 3. Resume maintenance and complete authoritative checks

Maintenance pages record their query binding, finite horizon, continuation and
remainder in append-only receipts after processing. Unfinished pages repeat;
concurrent/stale checkpoints cannot overwrite newer progress. Moving clock
parameters do not restart every sweep at page one. Watchdog mission/reminder
pages, failed recovery and grooming use this contract.

Pagination does not authorize a partial lifecycle decision. Idea families,
recovery cards, active capacity, receipt relations, conversation lineages and
other complete predicates use complete scoped queries in the caller's
transaction, transferring results through server cursors. Grooming selects a
page of work but finds the newest card from the complete family before deciding
which page members to withdraw. A late live claim or conflicting head still
refuses the operation.

Notification attempts/delivery receipts retain their existing queue-continuation
role. Full eligibility checks do not forget old attempts when history grows.
Startup and complete projections finish their required reads before publishing
results. Visual graph responses instead expose truthful truncation.

Retain explicit safety and format bounds: closed import/recovery inventories,
artifact/parser limits, constrained page APIs and bounded resource pools do not
become partial authority. Complete grooming observations have an adjustable byte
budget; exhausting it refuses the whole observation and never retires from a
partial result. Rolling usage observations expire by time, rather than failing
merely because a window contains more than 10,000 events.

### Rule 4. Make operating limits visible without changing old contracts

The policy registry includes product page defaults/maxima, memory results,
portfolio rows/history, incoming request bytes, new corpus packet construction,
sense requests/observation text, visual-history versions, graph display edges,
complete-observation bytes, transaction budgets and detector windows. Existing
policy limits remain available. Descriptions explain units and consequences.

Operating limits fit within fixed page/format bounds where applicable. Saved
corpus requests and execution/artifact decoding continue using their original
contracts after a setting changes. Protocol values and file permissions remain
constants. There is no global numeric-literal ban.

### Rule 5. Prove the exact composition before landing

The canonical fastlane landing paths run the focused gate, including the
Mission-get census and the hermetic structure ratchet. PR landing creates a
private merge commit, verifies it, checks that its tree and push destination did
not change, and uses a normal fast-forward push of that exact commit. A race
refuses; it never silently recomposes after proof. Merge commits preserve PR
ancestry. Gate-bypass flags and `landclean` override reasons are refused.

`python3 -B -m agentos.limit_inventory --update-census` prepares a decreasing
Mission-get baseline before commit and refuses to raise it. No gate rewrites the
candidate it is supposed to verify. Structure-debt authorization remains the
existing reviewed mechanism; this change does not invent a bypass.

### Rule 6. Use observed wait state and commit-specific grace

Idle sampling defaults to three 60-second windows. Recognized Codex/Claude
stream boundaries suppress this advisory during observed engine waits; Codex
tool-execution frames do not disguise a stalled tool as a provider wait. Unknown
stream formats use the timing rule rather than inventing a wait state. The
advisory never cancels or fails a run.

Silent-park grace is both temporal and commit-bound: two distinct observations
and 120 seconds by default. A different commit, a running gate or a resolved
condition resets the episode. Existing notification actions and authorization
bindings remain the source of truth on every surface.

## Verification and release boundary

Native tests use disposable PostgreSQL. Required scenarios include multiple
pages and project isolation; publications during a scan; long writer contention
and nested-budget refusal; large families with a late conflict/live job; the
newest grooming card outside the current page; checkpoint retry/restart; explicit
truncation; unchanged saved-request decoding; and the real inventory CLI.

Disposable Git tests cover a red gate, candidate/remote mutation, moved PR head,
main push race, and the exact proved commit reaching the remote. No production
service, database, provider credentials or hosting configuration is changed by
these proofs. This work is submitted as one PR; deployment is separate.
