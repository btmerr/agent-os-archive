---
title: Runtime and test purpose review 007 shard 006
source: repo
fetched: 2026-11-08
kind: research
corpus_status: current
applies: planning, review
---

# Scope

Assigned paths 151–180 individually reviewed at a107f1d6af1a493eb01e59f67cd8278fd26aa1ca: 5 accepted and 25 exact canonical corrections. Pending candidate records remain in the private runtime-tests-canonical-proposals.json.

Source excerpts and Python entry inventories establish purpose only. Full files are explicitly marked; large service modules use public-entry inventories and selected responsibility boundaries. No runtime containment, provider or passing-test claim is made.

| Path | Status | Source read | Inspected responsibility |
| --- | --- | --- | --- |
| `agentos/runner/claude.py` | pending_canonical | AST inventory and excerpts [[81, 142]] | Build safe-mode streaming argv and apply shared write containment before returning one coherent PreparedRun. |
| `agentos/runner/codex.py` | pending_canonical | AST inventory and excerpts [[226, 290]] | Consume the service-selected execution mode, reject malformed resume inputs and isolate session/tool state before returning launch facts. |
| `agentos/runner/deliver.py` | pending_canonical | AST inventory and excerpts [[783, 825], [1449, 1499]] | Verify private repository/origin/base identity, retain candidate-specific PR state and enforce exact reviewed head when requesting squash merge. |
| `agentos/runner/egress.py` | accepted | AST inventory and excerpts [[271, 301], [471, 501]] | Run an authenticated per-run CONNECT allowlist proxy with explicit manifest and log lifetime alongside the kernel loopback-only boundary. |
| `agentos/runner/executor.py` | pending_canonical | AST inventory and excerpts [[36, 81], [238, 280]] | Keep local launch/cancel delegation separate from locked dependency installation using explicit offline posture and source-preserving preparation records. |
| `agentos/runner/fly_exec.py` | accepted | AST inventory and excerpts [[659, 686], [1019, 1034], [1538, 1593]] | Enforce Fly placement/cost/lease bounds and durable request identity for Mission and Oracle execution while transferring verified candidate artifacts. |
| `agentos/runner/fly_gate.py` | pending_canonical | AST inventory and excerpts [[1354, 1420]] | Register every observed Machine before further effects, retry creation only when no Machine was observed and refuse to hide remote assertion failures behind fallback. |
| `agentos/runner/fly_verify.py` | accepted | AST inventory and excerpts [[369, 390], [656, 690], [909, 943]] | Run exact candidate verification in a disposable credential-free check cell and validate returned observation, output, containment and candidate bindings. |
| `agentos/runner/github_git.py` | pending_canonical | full [[1, 68]] | Preserve only required gh login settings and use absolute private HOME/XDG locations so credential state does not resolve into a repository. |
| `agentos/runner/grok.py` | pending_canonical | AST inventory and excerpts [[116, 168], [170, 210]] | Use shared write containment and require an observed EndTurn terminal reason rather than treating text or zero exit as completion. |
| `agentos/runner/hermes.py` | pending_canonical | full [[1, 140]] | Declare uncontained write/read/egress posture and leave model/network flags unsupported rather than claiming recovered capabilities. |
| `agentos/runner/kimi.py` | pending_canonical | AST inventory and excerpts [[61, 116]] | Build stream-json argv and return contained PreparedRun facts while parsing observed session and usage events. |
| `agentos/runner/linux_cell.py` | pending_canonical | AST inventory and excerpts [[382, 454]] | Bind read-only image and input artifacts, unprivileged identity, resource ceilings and isolated namespaces before producing runc-shaped data. |
| `agentos/runner/linux_sandbox.py` | accepted | AST inventory and excerpts [[184, 242], [540, 566], [951, 995]] | Construct Linux write and network boundaries, establish observed containment on workers and manage identity-bound execution and verification rules. |
| `agentos/runner/muse.py` | pending_canonical | AST inventory and excerpts [[128, 184]] | Bootstrap a private Muse configuration home and combine prompt-file/model argv with the shared PreparedRun contract. |
| `agentos/runner/opencode.py` | pending_canonical | AST inventory and excerpts [[46, 83], [147, 183]] | Disable shared plugins, updates and sharing in a private configuration while applying the shared write sandbox. |
| `agentos/runner/process.py` | pending_canonical | AST inventory and excerpts [[585, 640]] | Reject reused supervisor artifacts and separate credentials from persisted request environment before spawning the detached controller. |
| `agentos/runner/remote.py` | pending_canonical | AST inventory and excerpts [[879, 925], [1040, 1081]] | Prove host containment before transferring payloads and verify candidate bundle heads and ancestry before importing a remote result. |
| `agentos/runner/sandbox.py` | pending_canonical | AST inventory and excerpts [[151, 198], [321, 358]] | Keep reads explicitly uncontained, optionally restrict sockets to loopback and reject dependency aliases escaping the candidate copy. |
| `agentos/runner/spawngate.py` | pending_canonical | full [[1, 58]] | Persist the successful launch timestamp under flock; hold the remaining gap if timestamp persistence fails. |
| `agentos/runner/supervisor.py` | pending_canonical | AST inventory and excerpts [[33, 92], [135, 176]] | Validate launch inputs, manage the provider process group and write exit before outcome while retaining observation-only legacy expected-duration semantics. |
| `agentos/runner/usage.py` | pending_canonical | full [[1, 73]] | Prefer explicit integer totals, then input/output sums, retain zero as observed and exclude booleans from token numbers. |
| `agentos/runner/verify.py` | pending_canonical | AST inventory and excerpts [[3001, 3027], [3697, 3765], [4164, 4223]] | Bind clean candidate/Git/runtime facts, use private scratch and retain explicit failed receipt construction rather than promoting model claims to proof. |
| `agentos/runner/worktrees.py` | pending_canonical | AST inventory and excerpts [[404, 443], [494, 541]] | Reject unsafe allocation paths, verify post-create state and materialize only a clean exact candidate descended from the bound base. |
| `agentos/scoreboard.py` | pending_canonical | AST inventory and excerpts [[178, 235], [300, 328]] | Delegate native reads to the stored report while legacy computation derives conservative completion/cost cohorts from bundles and settlement facts. |
| `agentos/scoreboard_autonomy.py` | accepted | AST inventory and excerpts [[486, 530]] | Summarize capped recent Mission outcomes, owner touches, delivery latency, nightly gates and estimated Fly costs in 24-hour and seven-day windows. |
| `agentos/scout.py` | pending_canonical | full [[1, 205]] | Revalidate at recording, override caller Mission identity and require both valid retained Evidence and observed unchanged commit/tree state. |
| `agentos/seam_trace.py` | pending_canonical | AST inventory and excerpts [[53, 143]] | Emit only into an active sink, suppress tracing failures and expose truncation/malformed counts when constructing optional lane evidence. |
| `agentos/server.py` | pending_canonical | Public entry inventory and excerpts [[1360, 1380], [3965, 4008], [4449, 4520], [4726, 4780]] | Route each authentication class explicitly, derive Agent API actor identity from credentials and reserve mutations before dispatch while background workers own execution progress. |
| `agentos/service.py` | pending_canonical | Public entry inventory and excerpts [[1081, 1116], [1297, 1350], [5169, 5211], [7099, 7139], [11623, 11663], [14482, 14512]] | Bind component services to the same graph, validate approval contracts, dispatch eligible work and reconcile attempts/effects behind the startup canary barrier. |


# Validation and limits

The existing optional purpose reader and corpus metadata parser validate accepted records. Every pending candidate also passes the existing record schema validator and every relationship/evidence path exists. No suites or live actions were run.
