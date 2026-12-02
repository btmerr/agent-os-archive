# Codex repository review — 2026-07-20

## Executive verdict

Agent OS has unusually strong integrity machinery and a serious evidence culture,
but it is not release-hardened yet. The main blocker is concrete: the live Agent
API cannot deliver missions to the native app within the app's timeout. Scale,
effect delivery, verification containment, recovery proof, and proof freshness
also fall short of the repository's current operating claims.

The system is credible today as a single-user control plane for trusted
repositories, primarily through the desktop cockpit. It should not yet be treated
as a hardened boundary for hostile repositories, multitenancy, or a dependable
native-mobile operating path.

## Review scope and method

- Reviewed clean local checkout `4945ca15ee8a` on 2026-07-20.
- Inspected the deployed cockpit and APIs at `127.0.0.1:4747` using live state.
- Ran the canonical suite exactly: `python3 -m unittest discover -s tests`.
- Ran `python3 -m compileall -q agentos tools`, `git diff --check`, doctor, graph
  counts, storage measurements, frontend static gates, and responsive browser
  proof at 1440x900 and 390x844.
- Inspected the native iOS proof matrix, including dense and accessibility-size
  screenshots.
- `origin/main` advanced during the review to `03d5464`. That commit adds
  documentation-claim verification and does not address the findings below.
- No repository files were modified during the review itself.

## Prioritized findings

### P0 — The native missions surface is effectively broken on live data

`GET /api/agent/v1/missions` builds up to 200 complete mission-detail objects by
calling `show()` once per mission
([server.py](../../agentos/server.py#L350)). Every `show()` independently verifies
the entire graph chain and performs several more projections
([service.py](../../agentos/service.py#L3156)). This turns a collection request
into repeated whole-graph verification plus N+1 graph reads.

Live measurement during the review:

- Response size: **5,511,103 bytes**
- Response time: **59.39 seconds**
- Graph chain size at that measurement: roughly 7,600 nodes

The iOS client times ordinary requests out after 30 seconds
([APIClient.swift](../../apps/ios/AgentOS/API/APIClient.swift#L32)). `refreshAll()`
then suppresses each collection failure with `try?`; if decisions succeeds while
missions fails, it clears `lastError` anyway
([AppStore.swift](../../apps/ios/AgentOS/Store/AppStore.swift#L91)). A clean app
launch can therefore show no missions without telling the operator why.

There is also an implicit latest-200 mission cap
([service.py](../../agentos/service.py#L3218)). The live database had 176 missions
at the end of review, so older history and repository choices will soon disappear
from iOS without an explicit pagination or truncation contract.

Recommended correction:

1. Make the collection endpoint a bounded, paginated summary projection.
2. Verify the graph chain once per request or use a cached health verdict.
3. Fetch full detail only from `/missions/{id}`.
4. Return pagination/truncation metadata.
5. Preserve and render per-resource refresh failures in iOS rather than treating
   any partial success as a healthy refresh.

### P1 — Event long-polling has an O(history x polling) path and a hard correctness ceiling

Every long-poll iteration loads the oldest 100,000 Event nodes, filters the
cursor in Python, and performs relationship lookups per matching Event
([server.py](../../agentos/server.py#L237)). The request repeats this every 100 ms
for up to 25 seconds ([server.py](../../agentos/server.py#L413)). The live graph
already contained **5,022 Event nodes**.

The 100,000-node limit is also a correctness bug. Because the query requests the
oldest 100,000 nodes before applying `id > since`, a client that advances beyond
that window will receive no later events. This contradicts the documented
exclusive-cursor contract in `docs/AGENT_API.md`.

Recommended correction:

- Apply `type = 'Event' AND id > ?`, ordering, association, and a bounded limit in
  SQL.
- Add the appropriate index/projection for Event-to-mission association.
- Return a continuation cursor and explicit truncation metadata.
- Replace 100 ms history rescans with a condition/event signal or adaptive poll.
- Add scale and boundary tests past the retained window, not only the current
  two-event happy path ([test_server.py](../../tests/test_server.py#L781)).

### P1 — Verification executes candidate-controlled code with full host authority

Verification uses plain `subprocess.run()` with the worktree as its current
directory and the host filesystem/network available
([verify.py](../../agentos/runner/verify.py#L67)). A command such as
`python3 -m unittest` imports candidate code, so the executor's write containment
does not protect the host during verification.

The threat model accurately discloses this as RR-003 and RR-011
([SECURITY_THREAT_MODEL.md](../../docs/SECURITY_THREAT_MODEL.md#L220)). The practical
boundary is therefore “trusted repositories and trusted verification inputs,”
not hostile-code containment. A prompt-injected or compromised candidate can
potentially read host-user secrets or use network access during the evidence
phase.

Recommended correction:

- Run verification inside the same or stronger OS-enforced filesystem boundary
  as execution.
- Disable network by default and grant it only for explicitly approved commands.
- Provide a narrowly mounted toolchain/cache rather than host-user access.
- Keep the current exact argv, timeout, output, digest, and manifest evidence
  recording inside that boundary.

### P1 — Committed workflow effects are not durably delivered

The reducer atomically commits authoritative workflow state, version, read
projection, causal Event, and effect intents. This is one of the repository's
strongest recent changes. However, it explicitly leaves durable effect delivery
for later work ([workflow.py](../../agentos/workflow.py#L24)).

After the commit, notification, failure memory, queued dispatch, and
co-occurrence rebuilding run once in the current process
([service.py](../../agentos/service.py#L4188)). A crash after the transition
commit can lose effects. Periodic dispatch partially repairs the queue case, but
there is no complete replay contract for terminal pushes, failure memories, or
derived-edge rebuilds.

Recommended correction: persist effect attempts in a durable outbox, claim them
with ownership/version checks, write idempotent delivery Receipts, and reconcile
unfinished effects at startup.

### P1 — Agent API idempotency has a concurrent check/execute/store race

The lock protects cache lookup
([server.py](../../agentos/server.py#L271)) and later result storage
([server.py](../../agentos/server.py#L283)), but not the service mutation between
them. Two concurrent POSTs with the same key can both miss and both execute.
Existing tests prove sequential replay only
([test_server.py](../../tests/test_server.py#L756)).

The documented process-local, 512-entry, restart-losing cache is a separate
known limitation; the concurrency race means the current “make retries safe”
language is too strong even within one server lifetime.

Recommended correction: atomically reserve a key as in-progress, make followers
await/replay the first result, bind the key to the route/body digest, and
ultimately persist it in the same authoritative transaction as the mutation.

### P1 — The deployment gate is green but violates its latency and lifecycle contracts

The canonical suite passed **887 tests in 94.09 seconds**, versus the repository's
`<60s-ish` operational invariant ([AGENTS.md](../../AGENTS.md#L75)). It also
emitted multiple unclosed SQLite/socket warnings and a background
`sqlite3.ProgrammingError` after a test had closed its graph.

Planning jobs launch untracked daemon threads
([jobs.py](../../agentos/oracle/jobs.py#L203)); there is no stop/join contract.
Server shutdown stops backups, signals the periodic driver, and shuts down the
HTTP server, but does not join job, resume, or co-occurrence workers
([server.py](../../agentos/server.py#L926)). Expected failure-path tracebacks are
also noisy enough to bury genuine lifecycle warnings.

Recommended correction:

- Track and cooperatively stop/join every background worker before closing graph
  storage.
- Make ResourceWarnings and unhandled thread exceptions fail focused lifecycle
  tests.
- Profile the slow modules and restore the real suite below the declared gate.
- Keep expected failure output captured so unexpected warnings remain visible.

### P2 — The global graph explorer lacks a real keyboard/screen-reader equivalent

The graph is a pointer-driven force canvas. Tooltip labels are disabled and node
selection is wired through `onNodeClick`
([app.js](../../agentos/web/app.js#L1604)). The canvas accessible label claims the
detail drawer and Activity feed are its text alternative, but the Graph surface
does not contain an equivalent artifact list or keyboard-addressable nodes
([index.html](../../agentos/web/index.html#L173)).

At 390x844 the deployed view rendered 1,500 artifacts and 790 links as an
illegible overview. The existing tests verify asset and markup strings, not
keyboard selection, equivalent data, focus behavior, or touch exploration
([test_graph_window.py](../../tests/test_graph_window.py#L170)).

Recommended correction: make the existing lineage-list pattern available as an
equivalent global list, keep filters and selected-node state synchronized, and
add browser tests for keyboard traversal, focus, reduced motion, narrow screens,
empty/error data, and the densest realistic graph.

### P2 — Recovery proof and on-disk retention are incomplete

Doctor reported eight healthy local backups and a current iCloud mirror, but no
successful restore drill. The code correctly exposes this warning
([doctor.py](../../agentos/doctor.py#L176)); until a restore is exercised, backup
recoverability remains an unproven claim.

Doctor also reported **148 retained worktrees consuming 1.4 GB**. The only
service cleanup call is the replacement of an old allocation during `retry_run`
([service.py](../../agentos/service.py#L2850)). Normal delivered and terminal
paths have no bounded retention policy.

Recommended correction:

- Run and record a real `agentos restore --verify` drill, then make freshness an
  operating gate.
- Preserve worktrees that remain necessary for recovery, but age/quota delivered
  and permanently terminal allocations after their durable evidence and remote
  branch are proven.
- Surface retained count, bytes, reason, and cleanup eligibility in doctor.

### P2 — Active documentation and visual proof have drifted from implementation

The cutover report says the sub-60-second suite was restored and workflow wiring
remained queued ([CUTOVER_REPORT.md](../notes/CUTOVER_REPORT.md#L33)). The current suite
is back near 95 seconds and the transactional workflow reducer is fully wired.
`AGENTS.md` also still describes AOSV1-027 wiring as queued.

The native app code and tests now require five tabs, including Graph
([RootTabView.swift](../../apps/ios/AgentOS/App/RootTabView.swift#L3)), while the
checked-in live proof still shows the previous four-tab app
(20-live-system-dark.png). The
proof matrix therefore no longer proves the shipped navigation or fifth-tab
behavior.

Recommended correction: separate historical cutover evidence from the current
operating guide, update active state pointers from graph/code truth, and
regenerate device/simulator proof whenever a shipped surface changes.

## What is working well

- The append-only graph was healthy at closeout: **7,851 nodes checked, 189
  grandfathered, no chain break**.
- Approval/base binding, exact-head evidence, independent-review selection, and
  delivery Receipts are thoughtfully fail-closed.
- The transactional reducer's compare-and-swap version model prevents stale
  workers from overwriting newer mission state, including ABA cases.
- Backup creation uses SQLite-safe snapshots, integrity checks, atomic
  publication, and mirroring.
- The test surface is broad, with meaningful regression coverage for state
  transitions, manifests, containment claims, delivery, mobile overflow, docs
  consistency, and recovery paths.
- Runtime packaging has no third-party Python dependencies.
- Responsive web mechanics were sound at 1440x900 and 390x844: no page-level
  horizontal overflow and mobile action targets were generally 44-48 points.
- The native Design System 2.0 direction is distinctive and operationally
  appropriate; its main current issue is proof freshness rather than generic
  visual quality.

## Recommended correction order

1. Replace the missions collection endpoint and expose partial refresh failures
   in iOS.
2. Fix event cursor querying and concurrent idempotency.
3. Add durable workflow-effect delivery.
4. Sandbox verification before broadening beyond trusted repositories.
5. Restore the suite budget, join background work, and run a real restore drill.
6. Add an accessible graph list and regenerate current native/device proof.
7. Establish worktree retention and refresh active operating documentation.

## Verification record

| Check | Result |
|---|---|
| `python3 -m unittest discover -s tests` | 887 tests, 94.09s, pass; lifecycle warnings observed |
| `python3 -m compileall -q agentos tools` | pass |
| `git diff --check` | pass |
| Graph chain | healthy; 7,851 checked, 189 grandfathered |
| Backups | 8 local; mirror current; no restore drill |
| Live Agent missions API | 5.51 MB, 59.39s |
| Live graph state | 176 missions, 5,022 Events |
| Retained worktrees | 148, 1.4 GB |
| Responsive web proof | 1440x900 and 390x844 |
| Graph proof | mobile live graph: 1,500 displayed artifacts, 790 links |

## Review note for a second reviewer

The highest-value independent checks are:

1. Reproduce the authenticated `/api/agent/v1/missions` timing and confirm the
   exact iOS empty-state behavior after the 30-second timeout.
2. Exercise two simultaneous POSTs with one Idempotency-Key against a disposable
   service state.
3. Simulate a crash after reducer commit but before each effect and inspect what
   startup reconciliation restores.
4. Threat-model candidate code executing during host-side verification.
5. Test the global graph using keyboard-only and VoiceOver, comparing what is
   available with the claimed text alternative.

