# Full Agent OS v1 review preserved

Baseline reviewed repository: `btmerr/agent-os-v1` at commit `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.

This file preserves the complete substantive assessment behind the 100 task packets. `TRACEABILITY.md` maps every finding to the tasks intended to address it.

# Corrected verdict

The earlier assumption that Agent OS lacked supervision, artifact memory, critics, cost accounting, or skill discovery was wrong. Those ideas are already implemented in meaningful form.

The corrected diagnosis is nearly the opposite:

> Agent OS v1 is not underbuilt. It is an unusually sophisticated internal control plane whose security, integrity, and intelligence claims currently outrun what the implementation can prove.

The strongest part is the authority model: one exact Mission, one digest, one observed base commit, real verification observations, an independent review gate, and delivery tied to the reviewed head.

The weakest part is the actual operating-system boundary around the agent and especially around verification commands.

Overall judgment:

- **As Brian’s personal dogfooding system:** impressive, coherent, and already useful.
- **As a public alpha for repositories whose contents and verification commands are trusted:** promising after a focused hardening pass.
- **As a system advertised for safe unattended coding over potentially hostile or merely agent-modified code:** not ready.
- **As a company:** potentially valuable if positioned as an AI change-control and evidence plane, not another multi-agent worktree manager.

# Review scope and limitation

The review inspected the repository’s product description, operating rules, Mission model, artifact graph, planner, service loop, worktree allocator, detached process supervisor, engine adapters, sandbox, verification runner, independent reviewer, routing, cost ledger, memory, skill discovery, evidence export, scoreboard, impact analysis, server security, web cockpit, representative tests, recent commits, and the closest current market categories.

The review could not independently execute the private repository in a local checkout through the GitHub connector. The repository contains extensive tests, including tests using real worktrees and detached subprocesses with stubbed models, but the reviewed commit exposed no GitHub workflow runs or combined status checks. Therefore the assessment distinguishes code inspection and repository-authored tests from independently reproduced runtime proof.

# What Agent OS actually is

Agent OS is a local-first change-control system for coding agents:

```text
rough idea
    ↓
Oracle planning conversation
    ↓
immutable Mission
    ↓
approval bound to Mission digest + exact base commit
    ↓
coding agent in an isolated worktree
    ↓
host-observed verification
    ↓
independent different-provider review
    ↓
draft pull request
    ↓
exact-head merge decision and receipt
```

The repository explicitly rejects model narration as evidence, binds authority to canonical Mission content, records the lifecycle as typed artifacts, and requires an independent review before delivery.

That is substantially more coherent than a generic “engineering manager for agents.” Most competing systems authorize a session, a command, a broad issue, or a workspace. Agent OS authorizes a specific proposed change under a specific set of constraints at a specific repository state.

# Brutal scorecard

These are judgment scores, not benchmark measurements.

| Area | Score | Assessment |
|---|---:|---|
| Product thesis | **9/10** | Exact-authority change control is a much better wedge than generic orchestration. |
| Mission and approval model | **9/10** | Clear, digest-bound, inspectable, and unusually disciplined. |
| Artifact/provenance data model | **8/10** | Excellent conceptual substrate; cryptographic integrity is incomplete. |
| Worktree/process engineering | **8/10** | Considerably more real engineering than most agent-harness repositories. |
| Independent review design | **7/10** | Strong primitive, but the reviewer can receive incomplete evidence. |
| Product information architecture | **7/10** | Work, Backlog, History, Graph, and System form a coherent operating surface. |
| Adapter architecture | **5/10** | Functional, but too thin and too dependent on provider-specific CLI behavior. |
| Scheduler/state correctness | **4/10** | Happy-path behavior is thoughtful; concurrency semantics are not strong enough. |
| Portability/onboarding | **3/10** | Still highly tailored to one macOS, Tailscale, and operator environment. |
| Security isolation | **2/10** | The declared bounds do not yet constitute a safe untrusted-code boundary. |
| Empirical proof of value | **2/10** | Operational metrics exist; controlled evidence of improved outcomes does not. |
| Public product readiness | **3/10** | Strong internal alpha, not yet a trustworthy general release. |
| Long-term potential | **9/10** | High if the product narrows around policy, evidence, and verified delivery. |

# What is genuinely excellent

## 1. The authority model is the best part of the product

The canonical Mission carries the goal, outcome, included and excluded scope, writable paths, repository identity and base commit, verification commands, engine, limits, routing snapshot, delivery information, and success criteria. Approval binds the complete payload rather than merely recording “the user clicked approve.”

Changing the Mission invalidates the approval digest. Changing the base commit invalidates the base binding. Revised specs supersede old missions and withdraw stale approval decisions. The tests explicitly cover wrong-digest refusal and stale-spec retirement.

This should be treated as the heart of Agent OS, not as ceremony to simplify away.

## 2. The system is not merely prompt choreography

The repository has real worktree allocation, hardened Git invocation, process-group supervision, timeouts, cancellation, worktree cleanup, exact-head observation, host-side commits where needed, verification capture, review fallbacks, delivery receipts, merge conflict handling, recovery paths, path leases, and engine capacity logic.

The end-to-end tests stub the models but use real Git worktrees, real subprocesses, and the real detached supervisor. That distinguishes Agent OS from repositories that are mostly a manager prompt wrapped around a CLI call.

## 3. Mandatory cross-provider review is a valuable product primitive

The overseer is not an optional skill the worker may ignore. Mechanical drift checks occur before model review. A separately configured reviewer receives the approved Mission, exact candidate diff, and observed verification results. Invalid reviewer output or failed reviewers block delivery or fall back according to the configured chain.

“Claude writes, Codex reviews” is no longer unique by itself. Making review mandatory, exact-head-bound, independently attributable, and recorded as evidence is more interesting.

## 4. The artifact graph is an excellent substrate

The graph uses a deliberately limited vocabulary of typed nodes and asserted relationships. Authoritative nodes and asserted edges have no public update or delete path. Corrections are represented through supersession. Mutable operational tables are explicitly distinguished from artifact truth.

The graph already supports approval lineage, revised specs, execution and verification evidence, reviewer identity, delivery receipts, durable memories, prior-art retrieval, evidence-pack export, impact projections, graph views, and history views.

“Everything is an artifact” is implemented, not merely aspirational.

## 5. The operator surface has a coherent information architecture

The cockpit has five understandable top-level surfaces: Work, Backlog, History, Graph, and System. It includes the attention queue, planning conversations, missions, in-flight work, activity, provenance views, usage reporting, and mobile overlays.

The server also contains sensible local-first practices: loopback restriction, Tailscale identity checks, CSRF protection, separate bearer authentication for the agent API, read-only GET intent, background polling, and periodic SQLite backups.

These strengths should be preserved while the authority and runtime implementation is hardened.

# Serious problems

## 1. The security promises are stronger than the security boundary

This is the highest-priority finding.

The README and operating rules describe writable paths, network posture, and other bounds as harness-enforced. The current macOS sandbox is allow-by-default. It denies writes globally and re-allows selected roots, but leaves reads open, leaves execution open, permits access needed for provider configuration and keychain use, and always permits network access because the provider API connection is treated as the process lifeline.

Consequences:

- `network: false` means selected web tools are disabled, not that the process cannot open unauthorized sockets.
- Writable paths constrain direct file writes for some engines, but readable paths are not capability-bounded.
- Standard temporary directories and provider housekeeping roots are writable.
- Grok is explicitly exempted from the write sandbox because the current headless CLI fails under it.
- Hermes inherits the full environment and passes the entire prompt through argv.
- Provider Bash commands may still use tools such as `curl`, Python sockets, package managers, or custom binaries.

This would be less alarming in an ordinary local assistant. It is a stop-ship issue for Agent OS because external enforcement is the central trust promise.

### Verification is the larger concrete escape path

After the agent changes the repository, approved verification commands run through direct host `subprocess.run`. They execute with a host PATH and host user privileges. Static command preflight verifies that commands exist and are not vacuous, but it cannot make agent-modified code safe.

An approved command such as `python -m pytest`, `npm test`, or the repository’s own canonical test suite may execute files the agent just changed. Those files can read the user’s home directory, access credentials, make network requests, modify unrelated files, spawn descendants, exhaust resources, or deliberately exfiltrate data.

The current timeout does not by itself guarantee descendant cleanup, and `capture_output=True` can accumulate large output before only the tail is retained.

The required design is straightforward:

> The executor and verifier must run inside the same disposable security boundary, or verification must run inside a stricter fresh boundary.

Until that is true, unattended Grok and Hermes use should be disabled or labeled as trusted-host/unbounded, and public claims should describe the actual boundary precisely.

## 2. The state machine is recorded carefully but enforced loosely

Agent OS names states and records many effects, events, and recovery paths. The operational transition helper, however, performs unconditional SQL updates rather than compare-and-swap against an expected state and workflow version.

At the same time, the service has a threaded HTTP server, background planning jobs, a driver thread polling active missions, API-triggered polling, retries, cancellation, terminal notifications, queue dispatch, and external effects.

The graph lock serializes individual critical sections but does not eliminate stale-observation races across multi-step operations. A stale poller can observe state X, another worker can advance to Z, and the stale path can later write Y unless the update itself requires the expected prior state and current ownership epoch.

Admission has the same shape: path overlap and engine capacity are checked separately from the complete worktree/runtime allocation and RUNNING transition. Sequential tests establish intended behavior but do not prove simultaneous start, cancel, retry, poll, and restart behavior.

The correct fix is not more incidental locks in `MissionService`. It is:

- a canonical legal transition table;
- a reducer applying commands and observed events;
- compare-and-swap state/version updates;
- mission ownership epochs;
- atomic capacity/path lease acquisition and run intent creation;
- durable effect outbox records;
- restart-safe workers;
- persistent idempotency;
- recovery based on durable ownership and exact inputs;
- concurrency, fault-injection, and crash-fuzz tests.

## 3. Independent review can approve incomplete or empty evidence

The current overseer receives at most 180,000 characters of diff. When the diff is larger, it is truncated, but the reviewer can still return approval. A reviewer cannot safely approve the whole change after seeing only the beginning of the evidence.

More seriously, if Git diff generation fails, the helper returns an empty string rather than a blocking observation. A reviewer may therefore see what appears to be an empty change and approve it.

The required design is:

1. Generate a complete changed-file manifest.
2. Hash every before/after file and represent binary/generated content explicitly.
3. Fail closed on any Git inspection error.
4. Divide large evidence into deterministic complete chunks.
5. Require file- or chunk-anchored findings.
6. Track complete coverage.
7. Aggregate only after every manifest item has a valid verdict.
8. Bind the final review commitment to the manifest, exact head, verification evidence, policy, and observed reviewer identity.

Different-provider review is valuable, but independence does not compensate for missing evidence.

## 4. The artifact chain is not auditor-grade integrity yet

The current chain is useful as a local corruption and accidental-tampering detector. It is not yet sufficient against a party that can write the database.

The node digest covers only the payload. The chain hash covers the previous chain hash and payload digest. It does not commit the node ID, type, schema version, provenance, creation timestamp, or any asserted edge. The chain is not signed or externally anchored.

Someone with database write access could change provenance, types, timestamps, relationships, or the entire payload history and recompute a new chain.

The accurate current description is:

> A local append-only API with payload integrity checking and a hash-linked insertion history.

The stronger future design should commit the complete canonical artifact envelope and asserted relationships, build Merkle checkpoints, sign them with a protected key, optionally anchor them externally, and ship a standalone verifier. Evidence-pack redaction should use commitments so omitted fields are explicit rather than silently erased.

## 5. MissionService is becoming a god object

The service currently owns planning absorption, specification replacement, approvals, admission, path leases, engine capacity, worktree allocation, process launch, sandbox wrapping, polling, verification, review, auto-fix, delivery, merging, recovery, notifications, memory writes, graph projections, evidence export, and several UI views.

The comments are thoughtful, but they are increasingly compensating for too many responsibilities in one mutable object.

The intended decomposition is:

- Mission command facade;
- workflow reducer;
- scheduler and durable lease manager;
- runtime executor;
- verification service;
- review service;
- delivery service;
- outbox/effect workers;
- memory processors;
- read-model projectors.

The immutable graph can remain the common substrate. Lifecycle authority should move to independently testable transitions and effects.

## 6. The adapter abstraction is too weak for the product’s promises

The current adapter contract primarily asks where the executable is, how to build argv, what environment to supply, and how to parse output.

Agent OS needs explicit answers to much more consequential questions:

- Does this agent support a structured protocol?
- Can its session be resumed?
- Can it emit structured permission and tool events?
- Can the underlying provider and model be identified?
- Is the authentication path sanctioned?
- Can filesystem writes be enforced externally?
- Can reads be restricted?
- Can network egress be restricted?
- Is usage exact, partial, estimated, or unknown?
- Can it be safely sandboxed?
- Is it eligible as an independent reviewer?
- Which versions are compatible?

These properties should be a versioned capability manifest. Mission admission should fail closed when the selected engine/runtime cannot meet policy.

ACP or an equivalent structured agent protocol should become the preferred session seam. ACP does not replace sandboxing; it replaces brittle stdout parsing, provider-specific session control, and improvised permission event handling.

## 7. Several features are useful but overnamed

### Routing

The current route is a six-cell static table over two risk tiers and three size classes. The risk heuristic treats the `btmerr/agent-os-v1` repository as low risk regardless of paths because repository identity short-circuits the calculation.

That is a dangerous special case: changes to the system controlling all future agents should often be more sensitive, not automatically tame.

The current feature should be labeled static policy recommendation until outcome data supports calibrated routing.

### Prior-art memory

The current implementation tokenizes words and paths, computes Jaccard similarity, scans a bounded mission history, optionally propagates co-occurrence, and returns no results on exception.

This is a useful deterministic prior-art projection. It is not yet organizational memory. Future memory should carry source, confidence, scope, expiry, contradiction, currentness, semantic retrieval, and visible degradation when retrieval fails.

### Skill mining

The current scanner clusters Mission, Run, and Evidence artifacts based on shared path/module tokens. It can surface a repeated-work candidate and record adoption or dismissal.

It does not yet extract a workflow, generate an executable skill, prove that the repeated work was successful, test the skill, version it, or demonstrate a measurable improvement. It should remain a skill-candidate detector until those steps exist.

### Impact analysis

The current implementation structurally compares artifact payloads and walks selected artifact relationships. That is useful provenance impact. It is not source dependency analysis, API consumer analysis, migration risk, deployment impact, or runtime blast radius.

The current view should be renamed accurately, with code and runtime analysis added as separate evidence layers.

### Scoreboard

The scoreboard can report mission states, pass rates, reviewer blocks, fix rates, recorded cost, approval latency, and flaky verification commands. It cannot establish actual task correctness, escaped defects, later reverts, reviewer catch rates on known defects, verifier false passes, or human attention saved.

It is an operations scoreboard, not an evaluation system. A distinct outcome scoreboard should be built from controlled trials and post-merge follow-up.

# Market assessment

The market has moved much further toward orchestration than a superficial comparison suggests.

## Worker agents are becoming platforms

Cline spans IDE extensions, CLI/headless use, rules and skills, plugins and MCP, team-style operation, and a Kanban/worktree surface. OpenCode is provider-neutral and has primary agents, subagents, granular permissions, and a client/server architecture. Goose supports many providers, existing subscriptions through protocol bridges, MCP extensions, recipes, subagents, sandboxing, permissions, prompt-injection defenses, and adversarial review. Aider remains the strongest example of a smaller Git-native surgical editing tool.

The consequence is that multi-model support, MCP, skills, planning, review, and CLI automation are not a durable wedge.

## Parallel worktree management is crowded

Cline Kanban, Emdash, Orca, Claude Squad, and Agent Orchestrator all occupy parts of the parallel-agent/worktree/control-plane category. Common features include isolated workspaces, multiple CLI agents, task intake, dependency chains, terminal sessions, diff review, automatic commits, pull requests, CI feedback, remote operation, and sometimes phone control or auto-merge.

Those capabilities are increasingly commodity. Agent OS should implement only what it needs to support exact authority and verifiable delivery.

## OpenHands is the strongest runtime/control-plane comparison

OpenHands has a composable software-agent SDK, CLI, scalable runtime infrastructure, and Agent Canvas for orchestrating different harnesses locally or remotely. Its runtime model explicitly distinguishes a recommended Docker sandbox from unsafe process mode and remote sandbox providers.

This is the clearest area where Agent OS is behind: the runtime boundary should be a first-class interchangeable provider, not a provider-specific CLI wrapper around the host.

## Continue occupies the policy/review seam

Continue’s source-controlled AI checks demonstrate that repository-owned review policy and native GitHub status checks are already expected. Agent OS has a broader authority chain, but it should publish its evidence through the repository’s actual merge controls rather than only its local cockpit.

## ACP is the correct protocol direction

ACP standardizes structured communication between coding-agent clients and agents. It provides a better basis for capabilities, sessions, tool events, permissions, and cancellation. It does not solve sandboxing, so Agent OS should remain responsible for runtime policy while using ACP as the preferred agent integration seam.

## Simplicity remains an important warning

The mini-SWE-agent and SWE-ReX ecosystem demonstrates that strong results can come from a very small agent loop combined with a portable sandbox interface. Agent OS should not imitate its size mechanically, but every layer of Agent OS complexity should prove that it improves real outcomes.

# Where Agent OS can win

Agent OS is stronger than ordinary session managers in four combined properties:

1. **Exact authority:** approval binds the complete Mission and exact base state.
2. **Mandatory independent review:** delivery remains blocked without a valid independent verdict.
3. **Causal provenance:** the reason, approval, execution, observations, review, interventions, and effects form one graph.
4. **Exact-head delivery:** verification, review, and delivery are treated as commitments to one head.

The moat is not the feature checklist. Large competitors can reproduce individual UI or orchestration features.

The defensible assets would be:

- a rigorous open policy and evidence specification;
- a portable standalone verifier;
- a conformance-tested adapter and runtime matrix;
- native repository and organizational enforcement;
- a large trustworthy outcome dataset;
- an evaluation suite that catches behavioral regressions;
- a reputation for making every enforcement claim precise and independently testable.

# Recommended positioning

Do not lead with:

> A multi-model agentic coding harness.

Lead with:

> The verified change-control plane for AI coding agents.

Recommended product sentence:

> Approve one exact change, run any coding agent in a real sandbox, require independent review, and export verifiable proof of what happened.

# Priority recommendations

The 100 task packets turn the following priority order into implementable work.

## Priority 1 — Build one real sandbox boundary for execution and verification

Every mission should receive a disposable container, VM, or microVM with explicit mounts, separate read/write capabilities, default-deny network egress, domain allowlists, provider traffic through a broker, mission-scoped credentials, non-root execution, resource ceilings, complete process cleanup, bounded output, and verification inside the boundary.

Until this exists, weak engine paths must be disabled or labeled accurately.

## Priority 2 — Add capability negotiation and structured agent protocols

Every adapter should publish a machine-readable capability manifest. Admission should fail closed. ACP should be preferred, with legacy CLIs retained only as probed compatibility fallbacks.

## Priority 3 — Replace ad hoc state updates with a transactional workflow engine

Use a legal transition table, reducer, compare-and-swap, workflow epochs, atomic admission, durable leases, transactional outbox, effect workers, persistent idempotency, restart recovery, and race/fault testing.

## Priority 4 — Make verification and review complete and fail closed

Generate the full manifest, hashes, binary handling, deterministic chunks, anchored findings, complete coverage, exact identity and head binding, deterministic policy checks, and environment attestations.

## Priority 5 — Build a real evaluation program

Use real tasks, adversarial tasks, planted defects, repeated trials, direct-agent baselines, system ablations, human attention measurements, post-merge outcomes, honest cost metrics, and release thresholds.

## Priority 6 — Upgrade provenance to a genuinely verifiable format

Commit the complete envelope and asserted relationships, build Merkle checkpoints, sign and externally anchor them, publish stable evidence schemas, support redaction, and ship an independent verifier.

## Priority 7 — Add repository-owned policy and native GitHub checks

Use `.agentos/policy.yaml`, make policy authoritative over Missions, require explicit exceptions, bind the policy snapshot into authority, and publish a head-bound GitHub check enforceable through branch protection.

## Priority 8 — Add typed mission decomposition and an integration mission

Represent parent intent and children as a dependency DAG, require real decomposition justification, validate conflicts, approve children, schedule transactionally, propagate failure truthfully, and require a final integration mission before parent delivery.

## Priority 9 — Add real interactive supervision

Support append-only pause, resume, steer, answer, request evidence, checkpoint, fork, executor change, reviewer escalation, candidate comparison, termination, and preserve-worktree controls.

## Priority 10 — Make the product portable and easy to install

Remove personal hard-codes, support macOS/Linux isolated runtimes, package through Homebrew and uvx, detect engines and auth, provide a scratch demo, achieve first success in under fifteen minutes, default to no telemetry, and make doctor/support claims evidence-based.

## Priority 11 — Improve routing, memory, skills, impact, and scoreboards only after evidence exists

Routing should use calibrated outcome data and enforce budgets. Memory should be sourced and contradiction-aware. Skills should be promoted only from repeated successful work and benchmarked. Impact should distinguish provenance, source, and runtime analysis. Scoreboards should distinguish operations from actual outcomes.

## Priority 12 — Add enterprise controls last

Only after the single-user trust model is real should Agent OS add identities, RBAC, approval groups, separation of duties, remote runners, enterprise secrets, SSO, organizational policy, retention, signed audit integrations, team quotas, and high availability.

# What should stop now

Until the safety, workflow, review, evidence, and evaluation foundation is complete, freeze:

- additional engine adapters beyond the structured-protocol foundation;
- additional graph visualizations;
- more role presets;
- richer heuristic routing;
- premature semantic organizational memory;
- automatic skill creation;
- broader auto-merge;
- native mobile applications;
- compliance marketing;
- recursive self-improvement features;
- enterprise controls.

These ideas are not rejected. They are sequenced behind the claims that make the product trustworthy.

# Final release criteria

The next meaningful release should make all of these independently testable:

1. `network: false` prevents unauthorized sockets and DNS at the runtime boundary.
2. Declared readable and writable paths are actual capabilities rather than prompts or after-the-fact drift checks.
3. Verification never executes agent-modified code directly on the Agent OS host.
4. A stale process, poller, or request cannot overwrite newer workflow state or duplicate an external effect.
5. A reviewer cannot approve a truncated, empty, missing, or partially covered diff.
6. An evidence pack detects modification of payload, provenance, metadata, asserted relationships, review binding, receipts, and signatures at the claimed assurance level.
7. Independent CI attests the runtime conformance, workflow races, review completeness, provenance tampering, and controlled evaluation results for the exact release artifact.

# Final assessment

Agent OS v1 is substantially better and more complete than an initial high-level reading suggested. It already contains the supervisory loop, evidence graph, memory, cost reporting, skill-candidate discovery, attention surface, and independent critic that many products only describe.

The problem is not that Codex failed to build enough.

The problem is that a wide and intellectually attractive system was built before the most important low-level claims were fully secured and measured.

The strategic judgment is:

> Most competitors are better at running lots of agents. Agent OS is better at expressing exactly why an agent was allowed to run and recording what happened. Build the company around making that proof unbreakable.

Once the seven release claims are true, the existing authority model and artifact graph become genuinely differentiated rather than merely impressive.
