# Assurance Drag — Where Agent OS Gets in Its Own Way

**Status:** Historical diagnosis. Current code and the live graph supersede
its implementation observations; retain it for failure-pattern research only.

**Audit date:** 2026-07-22  
**Code baseline:** `242d021` (`docs: M5 Policy registry section in OPERATIONS.md`)  
**Scope:** Agent OS runtime, graph, tests, delivery, deployment, operating rules, recovery, security, UI proof, and the policy registry  
**Disposition:** diagnosis and verdict only; this document changes no policy, code, configuration, graph state, backlog, or operating behavior

## Executive diagnosis

**Assurance drag** is the cumulative friction created by mechanisms intended to make change safe and trustworthy. Agent OS has not failed because it has safety controls. It has failed because too many controls compose serially, overlap without one authoritative owner, report uncertain observations as hard facts, and restart expensive work after a late failure.

The real pipeline is not merely “plan, run, review.” It is a long assurance chain in which planning, approval, admission, containment, verification, review, delivery, merge, deployment, and UI proof can each invalidate the work that preceded it. A defect found near the end can require a revised spec, a new digest, new approval, a fresh run, the full suite again, a new independent review, exact-head redelivery, a merge gate, another deploy gate, a restart, and device proof. Each mechanism is locally defensible. Their serial composition is the system-level defect.

Agent OS therefore exhibits five different conditions that should not be conflated:

| Condition | Meaning | Default verdict |
|---|---|---|
| Essential safety | A control protects an identity, authority, containment, or recoverability boundary that cannot safely be inferred later. | **Keep** |
| Duplicated assurance | Two or more stages independently re-prove the same claim. | **Simplify** to one authoritative enforcement point |
| Broken safeguard | A control blocks work, lies, or fails open/closed because its observation or wiring is wrong. | **Replace** |
| Assurance theater | A visible control is non-binding, unwired, or incapable of supporting the claim its UI implies. | **Remove** or disable until real |
| Operational scar tissue | A rule encodes a real past failure but has accumulated after the underlying architecture changed. | **Simplify** and preserve only the surviving risk |

### Current evidence

The following observations were collected on July 22, 2026 against the `242d021` code and the live state it served. Commands that inspect the live state are intentionally distinguished from repository facts.

| Observation | Evidence | What it says about assurance drag |
|---|---|---|
| The canonical suite is green but far beyond its own budget. | `python3 -m unittest discover -s tests` ran **1,170 tests in 158.798 seconds**. The repository invariant says approximately `<60s`. The run also emitted expected-path tracebacks and `ResourceWarning`s for unclosed HTTP/database/socket resources. | The load-bearing proof is slow and noisy enough that real regressions are harder to distinguish from expected failure-path output. |
| The sharded deploy gate is much faster, but is a second definition of “the suite.” | `AGENTOS_GATE_LOAD_SCALING=0 python3 tools/test_gate.py` ran 98 modules successfully in **48.29 seconds**. A separate same-day run was **55.34 seconds**. | Sharding is useful, but the canonical command and deploy command now have different timing and execution semantics. |
| Runtime debris is retained indefinitely. | Doctor reported **101 worktrees**; the worktree root occupied about **1.1 GB**. Direct SQLite inspection found **443 terminal process rows**: 430 `finished`, 13 `stopped`, zero `running`. Doctor projects only the latest 50. | Recovery evidence has become retention debt, increasing scan cost and making “active” state harder to read. |
| The mission system has a large unfinished tail. | Direct mission-state aggregation found **27 unfinished non-cancelled missions**: 10 `DRAFT_READY`, 7 `FAILED`, 10 `RECOVERY_REQUIRED`. | The safety system is good at stopping but weak at converging or disposing of stopped work. |
| Read-side health projections are too expensive for routine use. | `/api/v1/doctor`: HTTP 200, approximately 287,899 bytes in **4.373s**. `/api/v1/cockpit/fleet`: HTTP 200, approximately 290,706 bytes in **5.149s**. | A health check that takes seconds and transfers hundreds of kilobytes becomes a source of UI latency and operator avoidance. |
| Engine health has contradictory authorities. | Doctor reported Grok, Kimi, and OpenCode `not_authenticated` and Hermes `authentication_unobservable`, while direct provider commands showed usable credentials; Grok successfully performed direct work. Fleet simultaneously hard-coded all engines as `available`. | Unknown and stale probes are being presented as health facts, while a separate projection asserts the opposite. |
| The retained iOS candidate spent heavily before a late size assertion stopped it. | Mission `01KY565JWN5K9PP0MYSQW1DE84` consumed three runs and approximately **4,501,260 observed tokens** before `test_agent_compact_missions_are_bounded_and_validated` found a 22,848-byte compact response against an 8,030.4-byte bound. | The earliest cheap contract check happened only after repeated expensive implementation and verification. |
| Recovery is unproven despite current backups. | Doctor showed eight current local/iCloud backups but `last_restore_drill: null` and warned that no successful restore drill has been recorded. | Backup presence is evidence of copies, not evidence of recovery. |
| GitHub capacity is not actually observed. | `github_quota` remained `unknown`. | An unknown advisory signal should not be allowed to masquerade as a reliable delivery gate. |

These measurements are snapshots, not permanent performance guarantees. Mission and graph counts change. The architectural conclusions do not depend on the counts remaining identical.

### Primary diagnosis

The core problem is **serially compounded assurance**:

1. The same correctness claim is checked in the mission spec, approval preflight, execution harness, verification suite, independent review, prospective merge gate, CI, deployment gate, and deployed proof.
2. Failure at a late stage invalidates earlier identity bindings and restarts the expensive portion of the chain.
3. Several controls have multiple sources of truth: code constants, `AGENTS.md`, skills, generated invariant documentation, mutable policy, environment variables, API projections, and operator convention.
4. Unknown observations often fail closed or appear as definitive red states, even when the system can run.
5. Evidence retention is append-oriented, but operational garbage collection is not designed with equal care.
6. Risk is weakly proportional. A small wording change can traverse much of the same machinery as a protected enforcement-layer change.

The goal of simplification is not “fewer tests” or “less safety.” It is one authoritative proof for each claim, gathered at the cheapest valid point, with downstream stages consuming that proof instead of recomputing it.

## Method and audit boundary

This audit cross-checks:

- the nine canonical invariants generated from `agentos/invariants.py` into `docs/INVARIANTS.md`;
- every enforcement category and trust boundary in `docs/SECURITY_THREAT_MODEL.md`;
- all 98 `tests/test_*.py` modules, grouped by mechanism family in the appendix;
- the operating rules in `.agents/skills/agentos-babysit/SKILL.md`, `.agents/skills/agentos-spec-authoring/SKILL.md`, `.agents/skills/agentos-deploy/SKILL.md`, and `.agents/skills/ui-surface-parity/SKILL.md`;
- current runtime state from doctor, fleet, mission, process, worktree, backup, and run artifacts;
- the policy registry introduced by commits `8e7bcfb` through `242d021`.

“Complete” here means every material assurance mechanism and enforcement family visible in those authorities is accounted for. It does not mean every helper function or individual unit test is narrated. Unrelated restrictions imposed by Codex, Claude, macOS, or provider platforms are excluded unless Agent OS explicitly relies on them.

Repository facts are cited as paths, symbols, and commands. Live facts are dated measurements. Interpretations are labeled **Inference** when they go beyond direct observation.

## Complete mechanism catalog

### Verdict key

- **Keep:** non-negotiable boundary; improve implementation without weakening the claim.
- **Simplify:** retain the claim but consolidate enforcement, scope, or proof.
- **Replace:** the present mechanism is misleading or structurally unable to provide the intended assurance.
- **Remove:** the mechanism provides no binding assurance or no longer protects a live risk.

### 1. Repository instructions, skills, ownership, and coordination

| Mechanism | Intended claim and enforcement | Friction, failure, and compounding | Verdict |
|---|---|---|---|
| Root and repository `AGENTS.md` rules | Establish durable owner intent and repository-specific constraints before any agent acts. Enforced socially by every coding agent. | The document mixes timeless safety boundaries, current incidents, live engine quotas, architecture history, UI doctrine, and operational handoffs. Stale operational facts can outlive the incident and conflict with code or live state. It duplicates skills, invariant docs, and policy. | **Simplify** into short non-negotiable rules plus links to authoritative operational sources. |
| Canonical claim lexicon | `docs/CLAIM_LEXICON.md` makes trust claims use consistent language. | Useful for precision, but it adds another required vocabulary layer and can turn wording consistency into a proxy for product truth. | **Keep**, but do not gate ordinary prose unless ambiguity affects a binding claim. |
| `agentos-spec-authoring` skill | Produces bounded ideas/specs that survive Oracle, approval preflight, drift checks, and review. Requires exact writable paths, universal verification tools, the canonical suite command, least network, envelope limits, and a preapproval checklist. | It encodes many real failures, but authors must predict downstream enforcement details before planning. This duplicates schema validation and approval preflight. Its ceilings, timeout floors, removed-line counting, and exact command rules increase authoring cost even for low-risk work. | **Simplify**: keep intent/schema guidance; move mechanical facts to one machine-readable validator. |
| `agentos-babysit` skill | Provides an end-to-end operator protocol for submit → plan → sanity gate → approve → start → watch → diagnose → recover. | The protocol exists because the pipeline does not converge reliably without a knowledgeable shepherd. It requires repeated polling, manual terminal classification, engine-specific scars, portfolio feeding, and selection among overlapping retry actions. | **Replace** the manual convergence burden with truthful state/recovery actions; retain a short exception runbook. |
| `agentos-deploy` skill | Makes deployment atomic and recoverable: gate, commit/push, defer if unsafe, restart, prove port owner and canonical doctor, roll back. | It carries login-session/keychain rules, exact command rules, one-deployer ownership, continuous-deploy coordination, dirty-checkout deferral, planning-job deferral, pinned binaries, restart proofs, and rollback. These are individually sensible but turn deployment into a fragile ceremony tied to one workstation session. | **Simplify** around one deploy transaction and one proof record; replace session-specific assumptions where possible. |
| `ui-surface-parity` skill | Ensures desktop web, mobile web/PWA, push cards, native iOS/iPadOS, and future macOS move together. Adds design authority, reference packs, direction exploration, browser sizes, legal-state proof, and physical-device proof. | A wording or state-token change can expand into a multi-surface design mission. The skill combines semantic parity, award-quality design workflow, device QA, and design research, so small UI changes inherit large proof obligations. | **Simplify** into risk tiers: semantic contract parity is binding; full art-direction and device proof apply only when the affected surface warrants them. |
| One shepherd / one merger / one deployer | Prevents concurrent sessions from pulling, merging, or restarting over one another; recorded in `corpus/notes/shepherd-2026-07-21.md`. | It protects a single mutable checkout and service, but creates a human mutex and makes unrelated work wait. The ownership note is itself a live lock record maintained in prose. | **Replace** with explicit machine ownership/leases or isolated deploy candidates; retain single-writer semantics for the final mutation. |
| Graph as coordination bus | Missions and writable-path leases coordinate work across sessions. | This is the right architectural authority, but direct work can still land outside the mission ledger, and prose ownership rules coexist with graph leases. | **Keep** as the one coordination authority; remove overlapping prose locks once equivalently enforced. |
| Mission envelope rule | Current cross-session rule: at most six writable files, 1,200 diff lines, one deliverable class. Runtime assessment is in `agentos/overseer.py:assess_envelope`; manifest measurement is in `agentos/manifest.py`. | A blunt size proxy is easy to enforce but does not equal risk. Removed lines and generated outputs can make harmless changes look large; a small enforcement change can be high-risk. Ceiling-amendment Decisions can add interruption rather than reduce risk. | **Replace** fixed global caps with risk/evidence envelopes; retain a hard runaway bound. |
| Engine usage austerity and fixed slots | Limits expensive or scarce providers; current instructions pin Claude to one slot while retaining it in rotation. | A temporary quota condition is embedded in durable repo instructions. Slot policy, authentication, routing, and provider quotas can disagree, causing queued or failed work even when another engine is usable. | **Replace** incident prose with observed capacity and owner-set routing policy. |
| “No direct edits under another lease” | Prevents humans/agents from invalidating candidate assumptions while a mission owns paths. | Necessary under current optimistic concurrency, but direct integration work has bypassed the mission ledger, producing two coordination systems. | **Keep** if all scoped work uses the graph; otherwise make external mutations visible to the same observer. |

### 2. Idea intake, planning, schema, routing, and cost

| Mechanism | Intended claim and enforcement | Friction, failure, and compounding | Verdict |
|---|---|---|---|
| Idea nodes and queued backlog | The graph is the authoritative backlog; `list_queued_ideas` exposes actionable intent and retire/close removes dead work from projections without deleting history. | Durable intent is valuable, but every rough thought can become graph permanence and later planning context. `docs/BACKLOG.md` remains a pointer, adding a second discovery hop. | **Keep** graph authority; **simplify** intake so low-confidence notes need not become workflow obligations. |
| Oracle planning | Converts owner intent into a structured Mission with scope, success criteria, writable paths, verification, limits, and routing. Implemented across `agentos/oracle/`, planning jobs, and service APIs. | It is asynchronous, not restart-safe in every edge case, and can itself require monitoring. A detailed schema forces decisions before code discovery, so later discoveries invalidate approval. | **Simplify**: bind intent and safety-critical bounds early; defer implementation-detail fields until after cheap repository inspection. |
| Planning interviews and Decisions | Ask the owner when missing judgment would materially change the mission. Implemented by `agentos/oracle/planner.py:_interview_question_batch` and covered by `tests/test_planning_interview.py`. | Correct when judgment is genuinely required, but interview, checkpoint, continuation, and approval Decisions overlap as interruption channels. | **Simplify** to one decision object with explicit reason, deadline, default, and blocked value. |
| Prior-art and Memory retrieval | `agentos/memory.py:prior_art`, corpus search, co-occurrence, and history prevent repeated mistakes and inform planning. | Retrieval grows with accumulated artifacts and can inject stale scars into new specs. Multiple retrieval products duplicate context and add planning latency. | **Simplify** around relevance, recency, and supersession; one retrieval bundle per planning attempt. |
| Corpus and skill scan | `tools/corpus.py`, `agentos/skillscan.py`, and JIT corpus rules provide local evidence before web research and detect relevant skills. | Valuable offline grounding, but it adds mandatory search and staleness checks even when the task is already well specified. | **Keep** as optional evidence for uncertain domains; avoid a universal gate. |
| Mission schema | A Mission records repository/base, goal, included/excluded scope, writable paths, commands, criteria, limits, engine, and evidence expectations. | The schema is trying to be intent, execution contract, security policy, cost budget, and test plan at once. Any field drift can invalidate digest approval. | **Simplify** into immutable intent/bounds plus derived execution plan; only security- or outcome-relevant changes should require reapproval. |
| Mission sanity gate | The babysit protocol checks planning status, scope, criteria, writable paths, commands, size, and feasibility before approval. | Human/agent review repeats what schema validation and preflight later check. | **Remove** as a separate gate once the planner returns explicit validation findings; retain human review for judgment. |
| Model/effort routing | `agentos/routing.py`, `agentos/routing_ledger.py`, `agentos/routing_policy.json`, `MissionService.engine_mix_options`, and owner directives select an engine and effort based on task/risk. | Static capabilities, live authentication, slot capacity, quotas, and outcome history are separate inputs with inconsistent freshness. Protected-path lists differ between enforcement sites. | **Replace** with one authoritative capability/health/capacity record consumed by routing and Fleet. |
| Engine slots and admission capacity | Per-engine caps prevent local overload and provider thrash. | Static slots can strand work on a dead or quota-limited engine while capacity elsewhere is idle. A provider may be “kept in rotation” by policy even when it cannot execute. | **Simplify**: owner eligibility remains binding; admission uses observed usable capacity. |
| Outcome routing ledger | `agentos/routing_ledger.py` compares completion, cost, and quality outcomes. Subscription engines use imputed rate-card cost when observed cost is absent. | This repaired AR-6’s zero-dollar-as-infinite-cheapness defect, but imputation is still an estimate and many records remain `unknown_cost_records`. Precision implied by $/merged-PR tables exceeds the input quality. | **Keep** outcome history; label observed versus imputed cost and avoid deterministic routing on weak samples. |
| Provider usage and quota accounting | `agentos/usage.py`, provider adapters, and GitHub quota collection aim to prevent exhaustion. | Token and dollar semantics vary by provider; historical runs can report enormous observed token totals with unknown cost. GitHub quota is currently unknown. | **Replace** hard decisions based on unknown telemetry with explicit “unobserved” advisory status and bounded fallback behavior. |
| Routing directives | Owner-specified engine/model/effort wins over automation. | Essential authority, but can conflict with health and cause predictable failure if the chosen engine is unusable. | **Keep**, with an immediate truthful feasibility warning rather than silent rerouting or late failure. |

### 3. Preflight, binding, Decisions, and approval

| Mechanism | Intended claim and enforcement | Friction, failure, and compounding | Verdict |
|---|---|---|---|
| Verification-command preflight | `agentos/verification_preflight.py` rejects non-universal tools, non-canonical full-suite spellings, vacuous negations, unsafe paths, and malformed commands before approval. | It catches cheap failures early, but embeds platform and repository policy in command syntax. It duplicates later command execution and docs instructions. Past CI broke because a macOS shell assumption passed locally. | **Keep** deterministic command validation; **simplify** to capability-based commands and one canonical suite identity rather than exact textual spelling. |
| Tests-directory writable-path warning | Preflight warns when verification and writable scope create unsafe or broad access. | It catches one collision pattern but does not fully explain queue/admission effects. | **Keep** as a planning diagnostic, not an approval blocker unless containment is actually violated. |
| Complete mission digest binding (INV-001) | `agentos/mission.py:mission_digest`, approval records, and invariant tests bind the complete mission content to approval. | Any material or incidental mission mutation forces reapproval. The broad schema makes harmless planning refinements expensive. | **Keep** the cryptographic identity; narrow the approved payload to owner intent, risk, bounds, and acceptance claims. |
| Exact base commit binding (INV-002) | Approval names the repository base so work cannot silently execute against different code. | Active repositories make bases stale quickly. Unrelated commits cause invalidation or merge recovery even when semantic inputs are unchanged. | **Keep** exact identity; add a cheap, explicit “base changed but scoped inputs unchanged” rebind path with owner-visible evidence. |
| Approval invalidation | A changed mission or base invalidates prior approval. | Correct for security-relevant changes, excessive for derived fields or unrelated base drift. It is the primary entry into replan → reapprove loops. | **Simplify** invalidation by signed field class and scoped repository impact. |
| Approval Decision | A durable Decision records owner authorization. | Approval is mixed with interviews, continuation, checkpoint, and ceiling amendment in the same attention economy. | **Keep** owner authorization; make the reason and changed risk legible, and batch low-risk approvals. |
| Mid-run judgment checkpoints | Checkpoint thresholds raise Decisions and never cancel; untruncated line delta drives thresholds. | Prevents silent scope expansion, but interrupts work based on size proxies after execution cost has already been paid. | **Replace** routine size checkpoints with predeclared risk events; keep interrupts for new authority or containment expansion. |
| Envelope ceiling amendment | Crossing graduated size bands requests owner authorization rather than imposing a hard cliff. | Better than automatic cancellation, but adds another reauthorization layer that can be triggered by generated or deletion-heavy diffs. | **Simplify** around semantic blast radius. |
| Overrides and continuation Decisions | Owner can authorize proceeding after blocker severity, fix-budget exhaustion, or changed conditions. | Several continuation concepts exist with different commands and effects. Recovery hints can disagree with actual blocked reason. | **Replace** with one typed continuation action that states exactly which failed claim is being waived or retried. |
| One-digest approval UI across surfaces | Web/iOS decision cards must render the exact decision and deep link to it. | Necessary for informed consent, but parity proof can delay backend fixes. | **Keep** semantic identity; UI art-direction proof should be proportional. |

### 4. Admission, containment, execution, and supervision

| Mechanism | Intended claim and enforcement | Friction, failure, and compounding | Verdict |
|---|---|---|---|
| Per-repository optimistic admission cap K | `MissionService._admission_blocker`, `AGENTOS_REPO_SLOTS`, and policy determine concurrent missions. RUNNING, VERIFYING, and REVIEWING consume capacity; fix runs re-enter without new admission. | This repaired the old pessimistic repo-wide lease bottleneck, but static caps still ignore host/provider load and retained states can consume attention. Policy and environment offer overlapping control. | **Keep** bounded concurrency; select one configuration authority and expose why every mission is waiting. |
| Pessimistic rollback mode | `AGENTOS_ADMISSION=pessimistic` retains the old path-overlap admission behavior as a rollback. | A useful emergency lever can become permanent shadow architecture and doubles the states/tests operators must reason about. | **Remove** after optimistic admission has a proven rollback at the release level. |
| Writable-path containment (INV-004) | Mission writable paths are enforced externally by the harness/overseer; a write outside bounds is a hard mechanical stop. | This is a core safety boundary. Friction comes from requiring exact paths before discovery and from path-list drift. The new policy can set `scope.writable_path_enforcement` false, contradicting the invariant. | **Keep** non-disableable containment; allow a bounded scratch/discovery phase that cannot deliver changes. |
| Protected enforcement paths | Routing and admission elevate or serialize changes to service/transitions/workflow/invariants/graph. | The protected lists disagree: `agentos/routing.py` and service admission cover different files. New `agentos/policy.py`, its mutation routes, and `tools/test_gate.py` were not consistently classified. | **Replace** with one canonical protected-resource registry owned by the invariant/security layer. |
| Isolated worktrees | `agentos/runner/worktrees.py` gives each mission a separate candidate checkout and supports exact-head restore/redelivery. | Isolation is valuable, but **101 retained worktrees** and about **1.1 GB** show cleanup is not converging. Stale bases increase merge/recovery cost. | **Keep** isolation; add lifecycle-based retention and evidence extraction, not indefinite working copies. |
| Local engine adapters | Codex, Claude, Grok, Kimi, OpenCode, and Hermes adapters normalize provider commands and outputs. | CLI contracts, auth commands, stream formats, exit meanings, login sessions, and binaries differ. Adapter-specific scars leak into skills and doctor. | **Replace** ad hoc probes with a versioned adapter contract: execute, observe auth, observe quota, cancel, and classify failure. |
| Remote host runners | `agentos/runner/remote.py` and iOS/web specializations move execution to capable hosts while retaining mission bounds. | Adds SSH/host identity, synchronization, path mapping, tool availability, cleanup, and result-transfer failure modes. Remote proof can be stale relative to local delivery. | **Keep** where platform build proof requires it; simplify to signed input/output manifests and host capability discovery. |
| Sandboxing | `agentos/runner/sandbox.py` and per-engine launch construction restrict filesystem/process access. | Essential boundary, but engine-specific implementation and platform differences create inconsistent guarantees. | **Keep** and make the effective sandbox profile an artifact, not an implicit adapter detail. |
| Network bounds | Mission specs declare least network; runner/adapters constrain network where supported. | Provider execution itself requires network, and enforcement varies by host/engine. A declared list can imply stronger isolation than exists. | **Replace** absolute-looking declarations with enforced capabilities and explicit residual exposure. |
| Mission size envelopes | `agentos/overseer.py:assess_envelope`, manifest line/file counts, and checkpoints prevent runaway work. | File/line limits are crude risk surrogates and can trip after useful work. They compound with protected paths, review tier, timeout, and writable paths. | **Replace** with a hard resource ceiling plus risk-based evidence requirements. |
| Changed manifest | `agentos/manifest.py:ChangedManifest` records exact files/diff measures for verification, review, and delivery. | This is a useful shared fact, but downstream stages sometimes independently re-run Git inspection rather than consume one signed manifest. | **Keep** as the authoritative change fact; stop recomputing it downstream. |
| Mechanical bounds stop | Writable-path violation is the only intended mechanical mid-run cancellation; judgment checkpoints do not cancel. | Correct separation of containment from judgment. False path classification, generated files, or tool pollution can still destroy an expensive run. | **Keep**, with a pre-run write simulation and explicit ignorable tool outputs. |
| Tool-pollution ignore globs | Policy allows known harmless files such as lockfiles or `.DS_Store` outside writable paths. | Necessary for noisy tools, but arbitrary `scope.tool_pollution_ignore` globs can be broadened to `*`, effectively defeating containment while the UI still says it is on. | **Replace** with a closed, typed set of harmless artifacts; never a general glob override. |
| Spawn stagger and supervisor | `agentos/runner/spawngate.py`, `agentos/runner/supervisor.py`, and the process registry prevent launch storms and track subprocesses. | Useful during execution, but the registry now contains **443 terminal rows** and doctor exposes a confusing 50-row projection. | **Keep** live supervision; compact terminal records into run evidence and remove them from the operational table. |
| Cancellation | Supervisor/adapters stop a live process and state transitions record cancellation. | Provider cancellation semantics differ; a stopped process does not always reveal whether remote work continued. Cancellation can leave worktrees/process rows retained. | **Simplify** around an acknowledged cancellation receipt and bounded cleanup. |
| Service reconciliation and dispatch convergence | Driver startup, five-second tick, approval/start, and settle hooks converge bare `APPROVED` and queued missions. Covered by `tests/test_dispatch_convergence.py` and `tests/test_service_loop.py`. | This repairs AR-1’s fire-once/silent-stranding defect. The repeated triggers are appropriate idempotence, but old runbook warnings and recovery assumptions can remain. | **Keep** convergence; remove stale claims that bare approvals are still fire-once. |
| Legal transition table | `agentos/transitions.py` defines allowed workflow moves and stable error codes; `agentos/workflow.py` also defines event/reducer semantics used by service state wiring. | Parallel transition/reducer concepts increase conceptual surface. Historical docs describe earlier unwired states. | **Keep** one authoritative transition function; remove parallel state semantics and stale future-tense documentation. |

### 5. Verification, tests, CI, and proof

| Mechanism | Intended claim and enforcement | Friction, failure, and compounding | Verdict |
|---|---|---|---|
| Canonical full suite | The exact command `python3 -m unittest discover -s tests` is the repository-wide regression claim and is required in mission specs. | At **1,170 tests / 158.798s**, it violates its own `<60s-ish` invariant. It emits enough expected tracebacks and resource warnings to erode signal. It is often run by the candidate, review/fix cycle, CI, and deploy process. | **Replace** the implementation of the gate: one canonical suite identity, deterministic sharding/caching, clean output, and a measured budget. Do not weaken the correctness claim. |
| Deploy sharding | `tools/test_gate.py` divides 98 test modules among four workers and enforces shard and wall-clock timeouts. | It reached **48.29s** with load scaling disabled, but it is a separate runner from the canonical command and therefore a second execution definition. Worker failures can surface late/noisily. | **Simplify** by making the canonical suite invoke the same deterministic runner everywhere. |
| Load-scaled gate timeout | `gate.wall_clock_seconds`, `gate.load_scaling`, environment variables, `load_scale_factor()`, and `effective_wall_clock_timeout()` increase the allowable time under host load. | It prevents false red during contention, but it can turn a performance invariant into “whatever this laptop can currently finish.” A default-on mutable scale factor redefines success rather than improving speed. | **Remove** from the release verdict. Record host load diagnostically; keep a fixed performance SLO and separately classify infrastructure contention. |
| Per-mission verification commands | A mission proves its own success criteria in the candidate environment. | Correctly scoped checks are valuable, but specs routinely include the full suite, so even narrow work pays repository-wide cost. Commands are then repeated later. | **Simplify** into impacted deterministic checks plus a shared exact-head full-suite receipt before merge. |
| Verification facts over narration (INV-003) | Runner exit codes, manifests, test output, and observed files override a model’s textual claim. | This is foundational and prevents persuasive false success. Friction occurs only when observations are noisy, stale, or produced by inconsistent runners. | **Keep**; improve observation quality rather than accepting narration. |
| CI | GitHub Actions independently proves the delivered branch on Ubuntu. Platform findings must be set-based because binaries differ. | Necessary independent environment, but it can rerun the same suite after local candidate verification and prospective merge gating. macOS-only command assumptions once broke every PR. | **Keep** one independent clean-environment proof; consume exact-head receipts and avoid redundant local full-suite reruns when identity matches. |
| Docs-consistency gate | `tests/test_docs_consistency.py` requires MCP/API surface changes to update corresponding documentation. | It prevents contract drift, but path containment means a mission touching routes can fail late if `docs/` and the test were omitted from writable paths. It makes documentation scope a mechanical execution prerequisite. | **Keep** contract consistency; detect required doc paths during planning/preflight rather than after implementation. |
| iOS compilation and contract tests | `tests/test_ios_contract.py`, remote iOS runner, Xcode/xcodegen rules, and device build prove native code and API contracts. | Requires a capable Apple host, generated project discipline, signing/install context, and often a second execution environment. API payload issues can emerge only after expensive native work. | **Keep** platform compilation; move API size/schema checks to cheap server contract tests before native runs. |
| Design token/theme drift gate | `tools/gen_ios_tokens.py`, `docs/design/DESIGN_SYSTEM.md`, and `tests/test_ios_theme.py` keep generated Swift tokens aligned with design authority. | Prevents visual drift but makes design-doc edits code-generating events and can fail unrelated UI work on generated output. | **Keep** for token changes; do not run or require regeneration for unrelated backend work. |
| Browser interaction proof | Browser scripts and proof artifacts demonstrate responsive layout, navigation, and real rendered states. The spec skill correctly says screenshots are evidence, not verification commands. | Browser proof is essential for UX behavior but often sits beside unit tests, parity checks, visual reference workflow, and device proof. It can become a universal ceremonial artifact. | **Simplify** to affected workflows and representative states; use contract tests for state vocabulary. |
| Physical-phone acceptance | Brian’s phone is the final gate for shipped mobile UI. | It catches real device/network/rendering failures, but it is a scarce manual bottleneck and cannot be required for every non-mobile release. | **Keep** for mobile release candidates and device-specific defects; not for unrelated missions. |
| Repeated verification after fix/review/delivery | Fix loops verify candidate changes; review examines verified head; merge and deploy gates prove integration. | Each head change legitimately invalidates prior proof, but identical heads are often re-proved because receipts are stage-local rather than reusable. | **Replace** stage-local repetition with content-addressed proof receipts keyed by code head, environment, command identity, and dependency inputs. |
| Suite time invariant | `AGENTS.md` and deploy policy require green and approximately `<60s`. | The invariant is currently broken while gates continue to operate. Mutating the timeout through policy hides rather than repairs the breach. | **Keep** the budget as an SLO; classify current state as degraded and prevent timeout expansion from claiming compliance. |

### 6. Review, verdicts, and fix loops

| Mechanism | Intended claim and enforcement | Friction, failure, and compounding | Verdict |
|---|---|---|---|
| Independent review (INV-005) | `agentos/overseer.py`, `agentos/bundles.py`, and routing select a different engine/vendor first; fallback is recorded. | This protects against correlated model error, but review can fail because the reviewer is unavailable, not because the change is bad. Same-vendor and provider fallbacks enlarge the state machine. | **Keep** independence for meaningful-risk changes; use deterministic review or sampled audit for low-risk changes. |
| Reviewer eligibility rules | Grok and Kimi never review; Kimi is mechanically ineligible and Grok narration is not treated as a verdict. | Encodes observed provider limitations, but capability truth is scattered between instructions, routing, adapter code, and policy. | **Keep** the constraint in one capability registry; remove duplicated prose. |
| Reviewer fallback chain | Tries independent providers and records last-resort same-vendor use. | Avoids deadlock, but each unavailable reviewer adds latency and failure classification. A fallback can reduce independence while preserving the appearance of the same gate. | **Simplify**: decide required independence before dispatch and surface inability immediately. |
| Verdict extraction/parsing | `agentos/oracle/transport.py:extract_json` and `agentos/overseer.py:_parse_review_verdict` distinguish approval, blockers, and invalid “disapproval without blockers.” | Necessary because provider output is not reliably structured. Parser repair and narration handling consume retries and can misclassify sound analysis. | **Replace** with adapter-enforced structured output where supported and a deterministic invalid-response state, not semantic guessing. |
| Review bundle | Mission, digest, base/head, verification, manifest, and evidence are packaged for the reviewer. | Correct context improves review, but bundles can become very large and repeat information already in graph artifacts. | **Keep** a content-addressed, minimal bundle whose references resolve to immutable artifacts. |
| Shadow review | `overseer.shadow_review` uses OpenCode/Gemini Flash on non-high-risk missions and records a non-binding `shadow: true` Review; scoreboard measures precision and owner Decision controls promotion. | It consumes time/tokens and adds another verdict-like artifact that intentionally decides nothing. Until sample size and promotion criteria matter, it is assurance theater for the current change. | **Remove** from the critical path; if retained as research, run asynchronously and outside mission completion. |
| Changed-manifest review | Review is scoped to exact observed changes rather than agent narration. | Strong fact, but review may re-inspect Git and recompute file lists. | **Keep** one signed manifest and reuse it. |
| Auto-fix loop | Reviewer blockers trigger bounded repair runs, currently two by invariant and `fix.max_auto_runs`. | Each fix can repeat verification and review. The new policy permits values from 0 to 20, contradicting the fixed budget and allowing runaway cost. | **Keep** a small hard budget; make the safety ceiling non-mutable. |
| Infrastructure-failure accounting | Infra failures do not consume the two mission fix runs and are excluded from unattended failure rate. | Correctly avoids blaming a mission for platform failure, but classification can be disputed or gamed, and it adds a branch to every recovery path. | **Keep** the distinction; use adapter-observed failure codes rather than model interpretation. |
| Severity-based continuation | `agentos/blocker_severity.py` and continuation Decisions allow owner judgment after non-critical blockers or fix exhaustion. | Useful autonomy valve, but can become yet another approval after review. Blocked reason, recovery hint, and available action can disagree. | **Simplify** to one truthful continuation contract tied to the exact blocker set. |
| Exact review binding | Delivery must match the reviewed candidate head (INV-006). | Essential. Friction arises when mechanical metadata changes require redelivery or re-review even though reviewed content is unchanged. | **Keep** exact content identity; distinguish content-affecting from delivery-only commits if cryptographically provable. |

### 7. Pull requests, merge, receipts, and supersession

| Mechanism | Intended claim and enforcement | Friction, failure, and compounding | Verdict |
|---|---|---|---|
| PR delivery | `agentos/runner/deliver.py` creates or recovers draft PRs and records exact base/head. Only the repo-scoped grant for `btmerr/agent-os-v1` permits auto-merge. | GitHub auth/quota/network become another failure domain after candidate success. PR metadata or branch races can force recovery. | **Keep** exact delivery identity; make provider failure resumable without re-running candidate work. |
| Delivery binding (INV-006) | The delivered head must be the exact independently reviewed head. `tests/test_delivery_binding.py` and artifact identity tests enforce it. | Non-negotiable trust boundary. It compounds with any post-review mechanical change. | **Keep**. |
| Merge mutex / one merger | Prevents concurrent merges and centralizes CI-flake evidence. | Human serialization protects main but queues unrelated ready work and embeds ownership in a note/session. | **Replace** with an atomic merge queue enforcing the same exact-head and required-check contract. |
| Prospective merge gate | `agentos/runner/deliver.py:GitHubDraftRemote.prospective_merge_gate`, invoked by `MissionService.merge_delivered`, proves the candidate against current target before merge. | Detects real integration failures but repeats verification already done on the candidate and may go stale immediately as main moves. | **Keep** only integration-sensitive/impacted proof; let CI/merge queue own the one current-main full proof. |
| Merge-conflict recovery | Worktree/delivery code can restore candidate head, rebase/merge, and redeliver without manual surgery. | Better than operator worktree surgery, but any content-changing resolution invalidates review and can restart the chain. | **Keep** mechanical recovery; make the invalidated proof set explicit and minimal. |
| Mechanical redelivery | Restores an exact known candidate/delivery head when PR mechanics failed without code change. | Valuable reuse, but several commands (`retry_run`, `retry_pipeline`, delivery retry/redelivery) are hard to choose. | **Keep** capability; present one state-derived “resume delivery” action. |
| GitHub quota handling | Observes API limits to avoid failing delivery and merge operations. | Current status is `unknown`; if treated as a gate, unknown state can stop work without evidence. | **Replace** with direct observation at the operation boundary and graceful retry; advisory elsewhere. |
| Auto-merge grant | Repository-scoped owner grant permits automatic merge only for Agent OS. | Correct authority boundary, but rules are duplicated in instructions, service logic, and delivery behavior. | **Keep** in one signed repository policy source. |
| Idempotent receipts (INV-007) | `Receipt` artifacts and operation keys make notifications, delivery, and other effects safe to retry. | Essential in principle; some effects still rely on process-local coordination or separate state. Receipts add graph volume and can be emitted for routine transitions. | **Keep** authoritative effect receipts; aggregate non-authoritative telemetry. |
| Merge/delivery receipts | Record PR creation, head/base, and merged outcome for replay. | Useful durable evidence; repeated retries can clutter projections if receipt supersession is unclear. | **Keep**, with one logical operation timeline. |
| Supersession | New nodes correct or replace old artifacts without mutation/deletion. Revised specs and missions supersede prior ones. | Preserves history but makes ordinary correction expensive and projections dependent on correct chain traversal. Ten `DRAFT_READY`, seven `FAILED`, and ten `RECOVERY_REQUIRED` missions remain operationally unfinished even when equivalent work may have landed elsewhere. | **Keep** append-only correction; add explicit closure/reconciliation when outside work satisfies intent. |

### 8. Deployment and restart

| Mechanism | Intended claim and enforcement | Friction, failure, and compounding | Verdict |
|---|---|---|---|
| Continuous deploy observer | LaunchAgent `com.brian.agentos.continuous-deploy` observes main, gates, restarts, and proves the live service. | A single laptop checkout, LaunchAgent, logs, login context, and service process form the release platform. Earlier detached-candidate handling required a regression fix. | **Replace** laptop-session coupling with an isolated deploy checkout and durable transaction state; keep automatic convergence. |
| Dirty-checkout deferral | Refuses to update/restart when the canonical checkout contains uncommitted files. | Protects user work, but unrelated dirty design/research files caused indefinite deferral of already merged code. It serializes deployment behind every local edit in one checkout. | **Replace** with a dedicated clean deploy worktree. Never discard user changes. |
| Non-main/diverged/head checks | Prevent deploying an unintended branch or stale/diverged repository. | Essential in a shared checkout; mostly unnecessary in a dedicated content-addressed deploy candidate. | **Keep** exact target identity; simplify the surrounding ceremony. |
| Planning-job deferral | Avoids restart while Oracle planning work could be disrupted. | Protects non-restart-safe planning by making deployment wait for unrelated planning activity. | **Replace** planning with restart-safe durable jobs; then remove deploy coupling. |
| Fixed gate before deploy | No restart on a red or slow gate; actual exit status must be checked, not a piped command’s status. | A real scar from a red gate deployed through piped `grep`. The rule is sound, but full test repetition and mutable/load-scaled timing dilute it. | **Keep** one fixed, exact-head deploy receipt. |
| Login-session/keychain requirement | Provider CLIs and credentials must run from the authenticated GUI/login context. | Makes one macOS user session part of production architecture and complicates unattended restarts. | **Replace** with explicit service credentials or a narrowly defined keychain service contract. |
| Pinned binaries and environment line | Deploy skill pins executable paths and the served environment to prevent PATH/version drift. | Improves repeatability but hard-codes workstation topology and requires manual updates per provider. | **Simplify** through versioned capability discovery and recorded binary digests. |
| One restart owner | Prevents a second session restarting during verification or device testing. | Correct with a single mutable service, but a human lock creates queueing and handoff risk. | **Replace** with service-level deploy mutex and immutable candidate IDs. |
| Port-owner proof | After restart, confirm the expected process owns port 4747. | Cheap, direct evidence that a process is listening; it does not prove the correct build or health. | **Keep** as one component of a single deployment attestation. |
| Canonical doctor proof | After restart, run doctor against the live service. | Doctor currently takes ~4.4 seconds, transfers ~288 KB, and reports misleading auth states. Using it as canonical proof imports those lies into deployment success. | **Replace** with a small build-id/readiness endpoint plus targeted critical probes. |
| Rollback | Restore prior revision/service if gate or post-restart proof fails. | Essential, but rollback confidence is weakened by untested state restoration and single-host assumptions. | **Keep** code rollback; couple it to a verified compatible state snapshot. |

### 9. Graph, evidence, projections, cost, and notifications

| Mechanism | Intended claim and enforcement | Friction, failure, and compounding | Verdict |
|---|---|---|---|
| Append-only graph (INV-008) | `agentos/graph.py` exposes no update/delete API; corrections are new nodes with `supersedes`; hash chaining detects tampering. | This is the system’s core evidence model. Cost comes from permanent low-value artifacts, increasingly complex projections, and expensive traversals. | **Keep** authoritative append-only artifacts; apply retention/compaction to operational telemetry that is not an authoritative graph claim. |
| Hard-capped taxonomy (INV-009) | Node types are closed; `Memory` was the only post-v1 addition; existing edge types are reused. | Prevents ontology sprawl, but forces semantically distinct concepts into existing types/edges and can complicate projections. | **Keep** the cap as a deliberate schema boundary; evaluate semantic pressure explicitly rather than growing ad hoc types. |
| Hash-chain verification | Node hashes link graph history and restore verification checks the chain. | Detects post-hoc tampering but, per the threat model’s residual risks, local chain storage is not an external signature/anchor and does not prove all provenance fields. | **Keep**, but state the narrower claim accurately; do not present it as complete tamper-proof audit. |
| Artifact identity | Digests and content identities bind Mission, Spec, Review, delivery, and evidence relationships. | Essential trust spine. Multiple digest types and bundle identities can be hard to debug when one relation is missing. | **Keep** and expose one identity trace per mission. |
| Evidence packs | `agentos/evidence.py:evidence_pack` assembles facts for humans/reviewers. | Useful read model, but can duplicate review bundles, replay, mission detail, and proof cards. | **Simplify** all read models to references over one evidence index. |
| Replay | `agentos/replay.py`, CLI/API/MCP reconstruct mission history. | Valuable diagnosis; inference is harder when outside work or partial transition records break the ledger. Large histories cost time/data. | **Keep**, with explicit gaps and outside-ledger reconciliation. |
| Impact analysis / subgraph / graph explorer | `agentos/impact.py`, `/api/v1/subgraph`, graph window, and explorer show relationships and blast radius. | Multiple graph projections can each compute large neighborhoods. The iOS mission found oversized mission projections and a broken `#graph` activation path. | **Simplify** around bounded server-side projections and shared routing semantics. |
| Scoreboard | Aggregates completion, unattended rate, engine performance, failure classes, cost, and shadow precision. | Valuable product feedback, but depends on accurate outcome, infra classification, cost, and engine identity. Unknown/imputed values can look precise. | **Keep** with provenance/uncertainty displayed for every metric. |
| Cost accounting | Usage records distinguish observed and imputed cost; routing ledger consumes them. | Repaired the worst $0 comparison, but many records remain unknown and token definitions differ. | **Simplify** to comparable units and confidence bands; never rank “unknown” as zero. |
| State notification receipts | Terminal transitions emit deduplicated notifications and receipts; routine events batch. | Prevents floods and duplicate effects, but every routine effect adds graph/process work. Notification policy, web cards, push cards, and native rendering add parity obligations. | **Keep** idempotent attention effects; aggregate routine telemetry outside authoritative artifact types. |
| Notification deduplication and attention policy | `agentos/attention.py`, ntfy/APNs, quiet/batch rules, and deep links prevent repeated interruption and route Decisions. | Multiple channels and card renderers can disagree; changes require surface parity proof. A previous flood fix itself became stranded in `RECOVERY_REQUIRED`. | **Simplify** to one semantic notification payload rendered by channels. |
| Doctor | Aggregates graph, backups, engines, processes, repository, quota, and warnings. | It is a giant synchronous projection: ~288 KB and 4.373s. Stale/invalid adapter probes produce false negatives; a latest-50 process slice hides 443 terminal rows. | **Replace** with fast readiness plus asynchronous, timestamped diagnostics by subsystem. |
| Fleet | Shows engines/capacity/queue. | It hard-codes `health: available` while doctor reports several engines unauthenticated, creating two incompatible truths. Its payload is ~291 KB and took 5.149s. | **Replace** with the same authoritative observed engine record used by admission/routing. |

### 10. Recovery, self-healing, retention, backups, and cleanup

| Mechanism | Intended claim and enforcement | Friction, failure, and compounding | Verdict |
|---|---|---|---|
| `retry_run` | `MissionService.retry_run`, API/MCP routes, and transition commands re-execute a failed run when the spec/base remain valid and the failure is transient or infrastructure-related. | Operators must know whether the candidate, review, delivery, or pipeline state is reusable. A wrong retry can throw away evidence or repeat millions of tokens. | **Simplify** behind a state-derived “resume from earliest invalid stage” action. |
| `retry_pipeline` | Restarts the pipeline when later-stage or orchestration state is invalid but the mission remains authoritative. | Its name does not reveal which stages or costs will repeat. Mission `01KY565JWN5K9PP0MYSQW1DE84` says “replan requested” while its recovery hint still says `retry_pipeline`. | **Replace** ambiguous hints with exact invalidated-stage and reusable-artifact facts. |
| Mechanical delivery retry/redelivery | Resumes PR creation or restores an exact delivery head without redoing execution. | Correct and high-value, but discoverability is buried among other retry verbs. | **Keep** capability; unify the operator surface. |
| Self-healing | Repair and retry logic in `agentos/service.py`, `agentos/workflow.py`, and `agentos/blocker_severity.py` classifies failure and selects bounded recovery behavior. | It can recover routine failures, but classification depends on noisy provider/test output and expands the state machine. Repeated automatic work can spend heavily before a cheap contract failure is exposed. | **Keep** only deterministic, bounded recovery; ask before semantic replanning or large repeated cost. |
| Fix-budget continuation | After two auto-fix runs, a durable Decision asks whether to continue, replan, or stop. | Correct spend brake, but creates stranded `RECOVERY_REQUIRED` missions when the owner does not resolve them. Policy currently makes the budget mutable up to 20. | **Keep** a hard small ceiling; make abandonment/closure a first-class resolution. |
| Revised-spec supersession | When the mission contract is wrong, a new mission/spec supersedes it. | Preserves audit integrity but forces reapproval and restarts the chain. Equivalent direct work may later land without closing the failed original. | **Keep** for changed intent/bounds; allow explicit “satisfied by artifact/commit” reconciliation. |
| Recovery actions projection | UI/API/MCP expose allowed actions based on state. | When blocked reason, hint, and actual legal action disagree, the product tells the operator to do the wrong thing. Multiple surfaces amplify the inconsistency. | **Replace** hand-authored hints with actions derived from one transition/recovery function. |
| Terminal process retention | Supervisor rows preserve process outcome and debugging context. | **443 terminal rows** remain despite zero running processes. Doctor’s 50-row slice neither cleans nor truthfully summarizes the registry. | **Replace** terminal rows with compact immutable run evidence; keep only live/recent operational records. |
| Worktree retention | Failed/recoverable candidates remain available for inspection and redelivery. | **101 worktrees**, about **1.1 GB**, show that “retain for recovery” lacks an expiry/closure policy. Stale candidates also confuse repository observation. | **Simplify**: retain by unresolved recovery need, archive exact patch/head evidence, then clean automatically. |
| Run artifact retention | Run directories preserve prompts, streams, test output, usage, and candidate facts. | High diagnostic value, but raw provider streams and repeated suites consume disk and slow scans. | **Keep** immutable outcome evidence; compress or expire bulky reproducible intermediates. |
| Backup creation and iCloud mirror | `agentos/backup.py`, scheduled snapshots, and mirror protect the graph/state root from local loss. | Eight fresh copies show the copy mechanism works. They add storage and monitoring, but the larger defect is not overhead—it is untested recovery. | **Keep**. |
| Restore drill | `agent-os restore --verify` restores to a temporary directory, checks SQLite integrity and graph chain, and never overwrites live state. | No successful drill has ever been recorded (`last_restore_drill: null`). The safety claim is therefore incomplete. | **Keep** and make a periodic successful drill the proof; do not add more backup indicators. |
| Doctor cleanup warnings | Reports stale worktrees, process state, backups, and other operational debt. | Diagnostic visibility without a safe converging cleanup action creates recurring manual work. Large synchronous scans slow every doctor call. | **Replace** with subsystem-specific maintenance jobs and summarized status. |
| Startup reconciliation | Server/service reconcile observed processes/runs after restart. | Necessary for crash recovery, but can scan retained debris and cannot repair every external effect without durable intent. | **Keep** for live ambiguity; pair authoritative effects with idempotent receipts/outbox semantics. |

### 11. Security, identity, request safety, and secret boundaries

| Mechanism | Intended claim and enforcement | Friction, failure, and compounding | Verdict |
|---|---|---|---|
| Tailscale identity | Web requests arriving through the tailnet carry `Tailscale-User-Login`; server identity gates restrict the operator surface. | Strong local-personal perimeter, but behavior differs between loopback and proxied access and is tied to tailnet configuration. | **Keep** authenticated identity; centralize loopback/proxy policy and log the effective actor. |
| Agent bearer authentication | `/api/agent/v1/*` requires a bearer token and records an agent actor. | Essential machine-client authority. Token provisioning/rotation adds setup friction; oversized agent projections make authenticated calls slow. | **Keep**; improve payloads separately. |
| Browser CSRF | Mutation routes require matching `agentos_csrf` cookie/header. Policy and Brain tests exercise it. | Correct browser protection. Duplicated route-specific checks risk omissions as new settings endpoints appear. | **Keep** in one middleware/enforcement point. |
| GitHub webhook signatures | Public webhook ingress validates HMAC before normal identity routing; docs-consistency tests assert route ordering. | Necessary public boundary. Ordering is brittle when encoded as source-text assertions in docs consistency. | **Keep** signature verification; replace textual-order tests with behavioral negative tests. |
| Idempotency keys | Agent mutations and external effects use operation identifiers/receipts to prevent duplicate state or side effects. | Essential for retries, but client requirements and process-local gaps can make “idempotent” inconsistent across routes/effects. | **Keep** and enforce durably at one mutation boundary. |
| Request validation | API/MCP/schema validation rejects malformed types, unknown keys, invalid state, and out-of-range policy values. | Cheap and valuable. Friction arises when web, agent API, MCP, and internal service repeat slightly different validation. | **Keep** one shared validator per domain object. |
| Secret handling | Tokens/topics/provider credentials remain in environment/keychain/state rather than mission text, graph, or logs. Redaction and least-network rules limit exposure. | Engine CLIs and run artifacts can still observe broad environment/session context; hard-coded login requirements make the boundary implicit. | **Keep**, with explicit per-engine secret injection and artifact redaction proof. |
| Per-engine containment | Threat-model matrix records which runner supplies filesystem, process, network, credential, and cancellation boundaries for each provider. | Honest documentation is valuable, but differences mean “sandboxed” is not one uniform claim. | **Keep** the matrix; expose the effective profile on each Run. |
| Repository trust boundary | Repository code and tests may be accidentally or maliciously hostile; the threat model distinguishes provider/model error from repo behavior. | Running repository tests necessarily executes repo code. A universal full suite increases exposure and cost even when a narrower proof would suffice. | **Keep** the distinction; isolate verification and grant only the capabilities the test plan requires. |
| Remote runner boundary | Remote host identity, transport, synchronized input, output manifest, and secrets form a separate boundary. | More moving parts and weaker observability than local execution. | **Keep** only for required platform capability; record host/digest and limit credentials. |
| Authentication probes | Doctor runs adapter-specific commands to infer login state. | Current commands/markers are stale: Grok, Kimi, and OpenCode were usable while doctor said not authenticated; Hermes is always unobservable. | **Replace** with adapter-versioned capability probes and timestamped outcomes. Never equate unobservable with unauthenticated. |
| Policy mutation authorization | Web policy changes require identity + CSRF; agent policy changes require bearer auth/idempotency; changes emit provenance Events. | The mutation boundary is authenticated, but authorization alone does not make every setting safe. It currently permits weakening invariant-like controls. | **Keep** authentication/provenance; remove unsafe mutability. |

#### Threat-model coverage

The categories in `docs/SECURITY_THREAT_MODEL.md` are all represented in the catalog:

| Threat-model category | Audit coverage | Residual assurance-drag conclusion |
|---|---|---|
| Trusted assets | Mission/spec/approval identity, repository/base/head, credentials, graph, receipts, backups, and deployment target. | Protect these with the small safety kernel; do not treat every operational projection as an equally trusted asset. |
| Adversaries | Malicious/accidental repository code, compromised or mistaken models/providers, unauthorized web/agent callers, hostile webhook input, local state tampering, and remote-host compromise. | Different adversaries require different controls; a universal full pipeline is not automatically stronger. |
| Trust boundaries | Human approval, web/agent ingress, runner sandbox, provider CLI, remote host, GitHub, graph/state root, and deployed service. | Each boundary needs one explicit enforcement point and one evidence artifact. |
| Per-phase boundaries | Intake/planning, approval, execution, verification, review, delivery, merge, deploy, and recovery. | Current phases independently re-establish facts; reusable content-addressed evidence should cross phase boundaries. |
| Per-engine containment matrix | Adapter, sandbox, credentials, network, output observation, and cancellation differences. | “Engine available/authenticated/sandboxed” must be qualified by capability and freshness, not flattened into one boolean. |
| Enforcement mapping | Digest/base checks, path bounds, transition checks, independent review, delivery binding, authentication, CSRF/HMAC, idempotency, append-only graph, backup/restore. | Mapping should point to one canonical code owner per claim; current protected-path/policy drift shows the danger of duplication. |
| Provider assumptions | CLI correctness, account state, quotas, structured output, cancellation, and vendor independence. | Observe assumptions at dispatch and classify unknown honestly. |
| Repository assumptions | Test commands, generated files, platform tools, Git behavior, and potentially hostile code. | Validate capability cheaply and isolate execution; do not encode local workstation accidents as permanent global policy. |
| Accidental versus malicious behavior | Facts override narration; containment does not trust a well-intentioned agent. | Preserve external bounds even when simplifying approval and proof depth. |
| Residual risks | Local hash chain lacks external anchoring; local operator/host compromise, provider behavior, remote runners, and secret-bearing sessions remain. | The audit does not claim simplification eliminates these; it requires naming them rather than compensating with unrelated gates. |

### 12. UI parity, design workflow, and device proof

| Mechanism | Intended claim and enforcement | Friction, failure, and compounding | Verdict |
|---|---|---|---|
| Cross-surface semantic parity | Desktop web, mobile web/PWA, push, native iOS/iPadOS, and future macOS use the same state names, actions, deep links, and decision meaning. | This is a real product contract, but “all surfaces move together” can force unrelated implementation work when a surface is absent or cannot express the same interaction. | **Keep** semantic parity; allow explicit capability differences and versioned fallbacks. |
| Design System 2.0 authority | `docs/design/DESIGN_SYSTEM.md` and generated tokens keep visual vocabulary coherent. | iOS is on 2.0 while web remains 1.x, so the policy tolerates a known transitional divergence while simultaneously calling single-surface change a defect. | **Simplify** by distinguishing semantic parity from visual-version parity. |
| Design token code generation | `tools/gen_ios_tokens.py` makes docs authoritative for Swift theme values and tests drift. | Strong for shared tokens, but generated-file churn expands writable paths and proof requirements. | **Keep** for token changes only. |
| Viewport matrix | Browser proof at desktop/mobile sizes catches layout overflow and interaction defects. | Representative viewports are useful; exhaustive state × viewport × surface matrices grow combinatorially. | **Simplify** using risk-based representative states plus automated layout invariants. |
| Native simulator proof | Compiles and exercises iOS state/action contracts without a physical device. | Requires Apple tooling/remote host but provides repeatable proof. | **Keep** for native changes. |
| Physical-phone proof | Validates tailnet, deep links, rendering, performance, push, and touch behavior on Brian’s real phone. | Highest-fidelity but slowest and manually scarce. It should not block backend-only changes. | **Keep** at mobile release/defect boundaries. |
| Push-card parity | ntfy/APNs cards are treated as UI surfaces and deep-link to durable Decisions/Missions. | Good attention UX, but every vocabulary/action change expands into channel payloads and native/web card tests. | **Simplify** around one semantic card schema and channel renderers. |
| Design reference library and atlas | Major UI work gathers reference packs and builds an inspectable atlas to ground quality. | Valuable for genuine redesigns; excessive for maintenance and small fixes. The dirty atlas/research work also demonstrated why deployment must not share the editing checkout. | **Keep** as a design-phase tool, never a universal release gate. |
| Three design directions / generated north stars | Major surfaces explore alternatives before implementation. | Reduces premature convergence but triples conceptual work and adds image artifacts before product behavior is proven. | **Keep** only for major art-direction decisions. |
| Figma workflow | Professional editable design source supports components, tokens, review, and design-to-code handoff. | Adds another source of truth if code, design docs, token generator, and Figma are all authoritative. | **Simplify**: choose authority per artifact class and make all others derived. |
| UI contract tests | Decision cards, panel parity, mobile overflow, render fields, settings, and graph window tests enforce shared surface behavior. | Useful deterministic safety, but coupled text/markup assertions can turn harmless presentation changes into broad failures. | **Keep** semantic/accessibility assertions; reduce brittle markup snapshots. |
| Graph WebView activation | iOS `GraphView` loads `#graph`; web routing recognizes decision/mission/node hashes but not graph activation, so renderer polling never reaches a graph canvas. | A concrete example where “surface exists” and unit/parity checks did not prove the end-to-end route contract. | **Replace** fragment convention with a tested named route shared by web and native. |

### 13. Policy registry

The policy registry introduced in commits `8e7bcfb` through `242d021` is itself an assurance mechanism: it aims to make scattered hard-coded knobs visible, typed, mutable, hot-reloaded, and provenance-recorded. Its central risk is that it turns constitutional safety claims and operational tuning knobs into visually equivalent settings.

| Mechanism | Intended claim and enforcement | Friction, failure, and compounding | Verdict |
|---|---|---|---|
| Typed registry and defaults | `agentos/policy.py` defines keys, types, defaults, bounds, categories, and descriptions. | Consolidation is good, but being listed implies a control is real and safe to change. Several entries have no enforcement consumer. | **Keep** for actual mutable operations; remove aspirational/unwired entries from the authoritative settings surface. |
| Persistent `policy.json` overrides | State-root overrides survive restart without code changes. | Creates runtime behavior that can differ from Git, invariant docs, and mission assumptions. Backup/restore and incident diagnosis must now include another authority. | **Simplify** to non-security operational tuning; version and display the effective policy digest on every run/deploy. |
| Hot reload | Threads call policy readers so changes take effect without restart. | Convenient, but a mission can begin under one policy and verify/deliver under another unless policy identity is bound to the run. | **Replace** ambient hot reload for mission semantics with snapshot-at-admission. Live tuning is acceptable only for non-semantic UI/interval settings. |
| `policy.changed` Event provenance | Every mutation appends actor, before/after, and source to the graph. | Good audit evidence, but an Event does not prevent an unsafe change and adds graph volume. | **Keep** for authoritative changes. |
| Settings web UI | `/settings` exposes categories, types, current/default values, reset, and risk copy. | It gives confidence and discoverability even when a control is unwired or invariant-breaking. A toggle labeled “enforced” can be pure theater. | **Replace** with only effective controls plus “diagnostic/not enforced” separation. |
| Web and agent policy APIs | `/api/v1/policy` and `/api/agent/v1/policy` share registry mutations with CSRF or bearer/idempotency controls. | Authentication is sound, but multiple clients broaden mutation surface. | **Keep** one service validator/authorization path. |
| Mutable `fix.max_auto_runs` | Allows 0–20 auto-fix runs. | Directly conflicts with the recorded invariant that fix budgets remain two. Raising it can multiply verification/review/token cost. | **Remove** mutability above the constitutional maximum; an owner continuation Decision is the safe exception path. |
| Mutable `gate.wall_clock_seconds` | Allows 10–3,600 seconds. | Makes a broken performance gate pass by moving the boundary. | **Replace** with a fixed SLO and a separate non-binding diagnostic timeout. |
| `gate.load_scaling` | Default-on scaling adjusts timeout to load average/core count. | Redefines success under contention and hides the canonical suite’s performance failure. | **Remove** from binding success. |
| Mutable `verify.scope` | Advertises `full` versus `relevant`. | At `242d021`, several policy keys, including this one, have no complete enforcement path. The UI suggests authority that the pipeline may ignore. | **Remove** until one verification planner consumes it and emits auditable proof. |
| Mutable writable-path enforcement | `scope.writable_path_enforcement` can be false. | Contradicts INV-004 and allows the central containment boundary to be disabled by an ordinary setting. | **Remove** mutability; containment is constitutional. |
| Mutable cross-vendor review | `review.cross_vendor_required` can be false. | Contradicts independence-first assurance while presenting it as routine tuning. Wiring is incomplete. | **Replace** with risk-tiered review policy that cannot waive required independence without a recorded exception Decision. |
| Mutable protected-path enforcement | `protected_paths.enforced` can be false. | Protected lists already drift, and the setting is not a single authoritative enforcement point. It can imply protection is active/inactive without affecting every path. | **Remove** until canonical protection exists; then make constitutional paths non-disableable. |
| Tool-pollution ignore setting | Arbitrary glob list can exempt out-of-scope files. | A value such as `*` can nullify containment while provenance merely records the weakening. | **Replace** with closed safe artifact types. |
| Interval/page/card settings | Driver/Brain intervals, page sizes, card counts, and graph windows are real operational/UI tuning knobs. | These are appropriate mutable settings, although extreme values can increase load. | **Keep** with safe bounds and effective-value observability. |
| Missing native parity | Native iOS settings currently manage server URL/token/connection, not the policy registry. | The new user-facing control plane shipped on web without native policy-management parity, conflicting with the surface-parity rule. | **Simplify** by declaring policy administration a desktop/operator capability unless mobile administration is truly required; do not duplicate it merely for formal parity. |
| Protected self-amendment | Policy code and settings can change enforcement behavior, but `policy.py` and `tools/test_gate.py` are not consistently included in canonical protected-path lists. | The control plane can amend its own assurance rules without automatically receiving the highest review tier. This is AR-9 in a new form. | **Replace** with one non-mutable protected-resource classification covering policy definition, mutation, and gate semantics. |

**Inference:** The registry’s largest danger is not runtime mutability alone. It is **category collapse**: UI density, polling intervals, resource budgets, verification policy, reviewer independence, and constitutional containment are displayed as peers. A typed setting with provenance looks governed even when it is unwired or unsafe. Provenance is evidence of a change, not authorization for the claim the change weakens.

## Canonical invariant cross-check

All nine canonical invariants remain valid trust goals. Assurance drag comes from surrounding duplication or from controls that contradict them—not from the invariants’ core claims.

| Invariant | Canonical claim | Current enforcement/evidence | Drag or gap | Verdict |
|---|---|---|---|---|
| **INV-001** | One complete Mission digest binds approval. | `agentos/invariants.py`, `agentos/mission.py:mission_digest`, approval artifacts, `tests/test_invariants.py`. | The “complete” payload contains derived details, so harmless changes force reapproval. | **Keep** digest identity; simplify approved field set. |
| **INV-002** | Approval binds the exact base commit. | Mission repository/base fields, pre-run Git checks, invariant tests. | Unrelated main movement invalidates work and triggers recovery. | **Keep** exact identity; add scoped unchanged-input rebinding evidence. |
| **INV-003** | Observed facts beat model narration. | Runner exit codes, Git inspection, manifests, structured extraction, verification artifacts. | Observations are sometimes noisy or contradictory (doctor versus Fleet). | **Keep**; establish one observation authority per fact. |
| **INV-004** | External bounds contain execution. | Sandbox, writable-path enforcement, network/limits, mission envelopes, path-violation stop. | Policy can disable writable-path enforcement or broadly ignore files; protected lists drift. | **Keep** and make non-disableable. |
| **INV-005** | Review is independence-first and recorded. | Reviewer routing, bundles, fallback record, review artifacts. | Unavailable reviewers block low-risk work; policy can imply the requirement is mutable; shadow review adds non-binding cost. | **Keep** for proportional risk; remove shadow review from critical path. |
| **INV-006** | Delivery is the exact reviewed head. | Artifact identity, delivery binding, PR head/base checks, mechanical restore/redelivery. | Any post-review change can re-trigger review; downstream stages recompute identity. | **Keep** and reuse one signed manifest/head receipt. |
| **INV-007** | Effects have idempotent receipts. | Receipt nodes, notification deduplication, delivery/create-or-recover, idempotency keys. | Process-local/external seams and receipt volume remain; retries are hard to choose. | **Keep** durable authoritative receipts; unify resume actions. |
| **INV-008** | Authoritative artifacts are append-only. | Graph insert-only API, supersession, hash chain, replay, restore verification. | Permanent routine telemetry and unresolved old artifacts burden projections. | **Keep** authoritative history; separate operational retention. |
| **INV-009** | Graph node taxonomy is hard-capped. | Closed node types in graph/schema; Memory’s recorded exception; invariant tests. | Reusing broad types can obscure semantics; expanding read models compensate. | **Keep**; improve schemas/projections without casual node-type growth. |

## Compounding failure patterns

### The real serial chain

```mermaid
flowchart LR
    A["Idea"] --> B["Oracle plan and prior art"]
    B --> C["Spec sanity and preflight"]
    C --> D["Digest and base-bound approval"]
    D --> E["Admission and engine capacity"]
    E --> F["Isolated execution"]
    F --> G["Verification"]
    G --> H["Independent review"]
    H --> I["Fix loop"]
    I --> G
    H --> J["Exact-head delivery"]
    J --> K["Prospective merge gate and CI"]
    K --> L["Merge"]
    L --> M["Deploy gate and restart"]
    M --> N["Live and device proof"]

    B -. "scope discovery" .-> B
    C -. "invalid command or path" .-> B
    D -. "base or content changed" .-> B
    E -. "engine, slot, or path blocker" .-> E
    F -. "bounds or provider failure" .-> B
    G -. "code failure" .-> I
    G -. "spec is wrong" .-> B
    H -. "blocker" .-> I
    J -. "head/base drift" .-> G
    K -. "integration failure" .-> I
    M -. "dirty host or slow/red gate" .-> M
    N -. "end-to-end defect" .-> B
```

The expensive path is not the happy-path arrows; it is the backward edges. A single late defect can produce:

> replan → new digest/base → reapproval → readmission → rerun → full verification → independent rereview → exact-head redelivery → prospective merge/CI → deploy gate → restart → device proof

The controls are not independently additive. They multiply because many backward edges invalidate the identity required by the next stage.

### Repeated full-suite execution

The full regression claim can be evaluated in all of these places:

1. the executor’s mission verification commands;
2. each auto-fix run after a blocker;
3. prospective merge verification against a moving main;
4. GitHub CI on the PR head;
5. the continuous/manual deploy gate after merge;
6. an operator’s diagnostic rerun when output is noisy or a stage times out.

Exact repetition is sometimes necessary after content changes. It is not necessary when the code head, test definition, dependencies, platform, and relevant environment are identical. Agent OS lacks a generally reusable proof receipt with all of those identities, so stages default to recomputation.

At 158.798 seconds for the canonical command, three unchanged-head repetitions cost almost eight minutes of serial wall clock before provider startup, review, merge, restart, or device proof. Four-shard execution reduces elapsed time but does not solve duplicate work or inconsistent runner semantics.

### Fail-closed unknown states

Unknown is sometimes the safest execution response, but it must not be displayed as a known negative:

- Doctor turned stale or unsupported auth probes into `not_authenticated` for providers that were usable.
- Hermes is hard-coded `authentication_unobservable`, while Fleet calls it `available`.
- GitHub quota is `unknown`, so it cannot honestly prove either capacity or exhaustion.
- A timed-out or slow gate does not distinguish code regression from an overloaded single host; load scaling then risks converting uncertainty into success by enlarging the limit.

**Inference:** The correct pattern is “unknown blocks only the operation whose safety depends on knowing.” Unknown GitHub quota need not block planning or execution; it can trigger direct observation/retry at delivery. Unknown provider auth should prevent dispatch to that provider only after an actual capability check, not mark the whole system unhealthy.

### Stale-base invalidation

Exact base binding and exact reviewed-head delivery are core safety properties. Their current granularity makes unrelated work expensive:

- approval binds the entire repository commit, not the scoped inputs the mission read;
- a long-running candidate starts farther behind main as other missions merge;
- prospective merge detects the drift late;
- conflict resolution or regenerated artifacts can change the reviewed head;
- a content change correctly invalidates review, while a mechanically provable non-content change often follows the same recovery path.

The simplification opportunity is not to abandon exact commits. It is to record scoped input identity and an invalidation map so the system can prove which assurance receipts remain valid after a new base.

### Overlapping sources of truth

| Claim | Current authorities that overlap | Observable consequence |
|---|---|---|
| Engine availability | adapter commands, doctor probes, Fleet hard-coding, slot policy, routing capabilities, owner directives, provider quota state | Doctor and Fleet contradict each other; routing can choose an unusable engine. |
| Performance gate | `<60s-ish` invariant, exact canonical suite, sharded deploy runner, policy wall-clock value, load scaling, environment override | The suite is objectively 158.8s while a mutable timeout can still produce green. |
| Protected enforcement code | `agentos/routing.py`, service admission prefixes, `AGENTS.md`, security docs, policy keys | New policy/gate code is not uniformly classified high risk. |
| Review requirement | canonical invariant, routing rules, reviewer eligibility, fallback chain, mutable policy, shadow review | Binding independence and non-binding review appear in the same lifecycle. |
| UI authority | design-system docs, generated tokens, web CSS/JS, SwiftUI, Figma/atlas, parity skill | A small semantic change can require multiple sources to move; web/iOS can still be on different visual generations. |
| Deployment ownership | shepherd note, one-deployer rule, LaunchAgent, canonical checkout state | Unrelated local edits can defer deployed convergence indefinitely. |
| Recovery action | mission state, blocked reason, recovery hint, transition legality, run artifacts, babysit runbook | `RECOVERY_REQUIRED` can advertise an action inconsistent with “replan requested.” |

### Misleading projections

Doctor and Fleet demonstrate how read models become assurance mechanisms accidentally. Both are projections, but operators and deployment proof treat them as truth. Their large payloads and synchronous scans also make the UI feel unhealthy even when the underlying graph is intact.

The same pattern appears in mission display states. Many database rows are `CANCELLED` while projections label outcomes such as merged or superseded. That is not mass deletion; it is a projection vocabulary layered over storage state. Without a single documented mapping, counts can sound alarming or reassuring depending on which layer is queried.

### Retention debt

Append-only evidence is not a mandate to preserve every mutable execution workspace and operational row forever. The graph needs durable identity and outcome. It does not need 101 live-format worktrees or 443 rows in an operational process registry when none is running. Retention debt produces three kinds of drag:

- routine probes scan more state and transfer larger projections;
- recovery choices are cluttered with artifacts that are no longer actionable;
- stale checkouts and processes create false ambiguity for reconciliation.

The graph should retain the immutable facts required for replay. Working copies, raw streams, and operational rows should have a lifecycle tied to unresolved recovery need.

## Case studies

### 1. Grok policy mission failed, while equivalent direct work later landed outside its mission ledger

Mission `01KY5Q5Z6F4NYS7G5Q0VT9WJTY` was explicitly routed to Grok for the M1 policy registry and ended `FAILED` with a provider failure. The observed provider reason was quota exhaustion (“free Grok Build usage limit”), while doctor later summarized Grok as `not_authenticated`. Those are different failure claims.

Equivalent policy-registry work subsequently landed through direct commits `8e7bcfb`, `62c4b7d`, `9ab8255`, `ad052ed`, and `242d021`; direct Grok work was usable at that time. The failed mission remained part of the failure ledger rather than being reconciled to the landed implementation.

This case exposes four compounding defects:

- provider quota and authentication were collapsed into a misleading health state;
- the pipeline could not reuse or reconcile equivalent work completed outside the mission;
- direct work bypassed mission approval/review/delivery evidence while changing the assurance control plane itself;
- failed mission accounting and repository reality diverged.

The lesson is not that direct work should silently bypass Agent OS. It is that the graph must recognize repository observations and allow an explicit “intent satisfied by this independently evidenced commit” resolution without falsifying the original failure.

### 2. The iOS mission spent roughly 4.5 million observed tokens before a payload bound stopped it

Mission `01KY565JWN5K9PP0MYSQW1DE84` targeted four concrete defects: missing burn data, a slow doctor projection, an oversized mission-list transfer, and a Graph WebView that did not activate its renderer. It reached `RECOVERY_REQUIRED` after three runs, approximately **4,501,260 observed tokens**, and a retained five-file candidate at `4868abd…` based on `bcb3b1…`.

The final run executed 1,128 tests in 144.752 seconds. Its decisive failure was cheap and specific: `test_agent_compact_missions_are_bounded_and_validated` measured a **22,848-byte** compact response against an **8,030.4-byte** maximum. The test correctly rejected the result. The drag was that this contract was discovered only after repeated agent execution and full verification.

The same mission’s UI defect was also a cross-surface contract mismatch: native `GraphView` loaded `#graph`, while web hash routing only activated decision/mission/node routes. Simulator/native existence and web graph existence were insufficient; the combined route did not work.

The recovery projection then compounded the problem: the blocked reason says “replan requested; create a superseding mission,” but the hint still suggests `retry_pipeline`. A truthful system should identify the reusable candidate, the failed payload claim, the invalid spec/approach, and the exact next action separately.

### 3. Engine doctor and Fleet contradict each other

On the same live system:

- doctor reported Grok, Kimi, and OpenCode `not_authenticated` and Hermes `authentication_unobservable`;
- correct provider-specific commands showed usable credentials for Grok, Kimi, and OpenCode;
- Fleet labeled every engine `available` with capacity;
- direct Grok work succeeded.

Doctor used stale/incorrect command or marker assumptions; Fleet did not consume doctor or an authoritative capability record. Both projections were slow and nearly 300 KB. An operator could therefore see a red system and a green fleet simultaneously, while routing relied on still other data.

This is a broken safeguard, not merely a cosmetic inconsistency. Health is an admission input. One versioned adapter capability result—status, reason, observed time, command/version, quota if known—must feed doctor, Fleet, routing, and admission.

### 4. Continuous deploy defers indefinitely on unrelated dirty design files

The deployer correctly refuses to mutate a dirty canonical checkout. During this audit window, the repository contained Brian’s unrelated design/research work, including the mission atelier atlas and design reset artifacts. Continuous deployment consequently deferred already merged service changes until another session performed controlled integration/restart.

The safeguard protects user work. The architecture makes it expensive by using the same checkout for active design and production deployment. One uncommitted image, research document, or design edit can hold the entire service at an old revision even when the deployed commit does not overlap those paths.

The fix direction is structural: a dedicated clean deployment worktree/content-addressed candidate. Weakening or deleting dirty files would violate the owner’s work and solve the wrong problem.

### 5. Load-scaled gate policy can redefine success instead of improving performance

At `242d021`, `tools/test_gate.py` computes an effective wall-clock timeout from the base policy and a default-on load factor derived from host load per CPU. `gate.wall_clock_seconds` is itself mutable from 10 to 3,600 seconds.

The sharded suite passed in 48.29 seconds with `AGENTOS_GATE_LOAD_SCALING=0`, so sharding is an actual performance improvement. Load scaling is different: it allows the same suite to take longer and still be called green. Under a four-times load factor, a 60-second promise can become a 240-second gate without any test getting faster.

Host contention should be observed and classified. It should not alter the product claim. Otherwise the assurance control protects the deploy process from a red result by weakening the definition of red.

## Verdict and simplification direction

### The smallest non-negotiable safety kernel

Agent OS can remove substantial drag without compromising its reason for existence. The irreducible kernel is:

1. **Digest and base binding:** owner authorization names immutable intent, risk/bounds, and repository identity.
2. **Write containment:** external enforcement prevents a run from writing outside authorized scope; it cannot be disabled by an ordinary setting.
3. **Legal state transitions:** one authoritative transition function prevents stale or illegal workflow mutation.
4. **Artifact identity:** mission, run, manifest, verification, review, delivery, and deployment receipts are content-addressed and causally linked.
5. **Exact-head delivery:** the delivered/merged content is exactly the content covered by required review and proof.
6. **Authentication and request integrity:** operator, agent, webhook, and external-effect authority are explicit; CSRF, HMAC, bearer identity, validation, and idempotency sit at one boundary each.
7. **Append-only authoritative evidence:** trust-relevant artifacts cannot be rewritten; correction is explicit supersession.
8. **Recoverable backups:** backups are current and regularly restored/verified, not merely counted.

Everything else—approval frequency, review depth, verification breadth, checkpoint interruption, UI proof, provider choice, and deployment ceremony—should be proportional to the actual risk and should consume evidence produced by this kernel.

### Proportional assurance

| Risk shape | Approval | Verification | Review | UI/deploy proof |
|---|---|---|---|---|
| Documentation/read-model wording with no authority or behavior change | Existing owner intent; no repeat approval for derived edits | Link/format/targeted docs checks | Optional sampled review | None beyond rendered/readability check |
| Low-risk isolated product behavior | One bound approval | Impacted tests; reusable exact-head suite receipt at merge | Deterministic or lightweight independent review | Affected surface/workflow only |
| Cross-surface/API contract | Explicit contract approval | Server contract + affected clients + integration proof | Independent review of contract and manifest | Representative web/native/push states |
| Protected enforcement, auth, containment, graph, delivery | Explicit high-risk approval tied to protected resource | Full deterministic security/regression proof in clean environment | Mandatory independent cross-vendor review | Exact-head merge/deploy attestation; targeted adversarial negative proof |
| Recovery/rollback/state migration | Explicit recovery authority | Restore/replay/integrity proof | Independent review of data compatibility | Live rollback or restore drill evidence |

This is a classification model, not a proposed new registry or implementation plan. Its purpose is to show that identical ceremony across all rows is neither necessary nor safer.

### One authoritative enforcement point per claim

The following consolidations provide the clearest target architecture:

| Claim | One authority | Consumers that should stop recomputing it |
|---|---|---|
| What changed | Signed changed manifest from the execution boundary | review, delivery, merge gate, evidence packs, UI |
| What code was proved | Content-addressed verification receipt including head, runner/test definition, platform, dependencies, and result | fix loop, review, CI/merge queue, deploy |
| Is an engine usable now | Versioned adapter capability observation with timestamp/reason | doctor, Fleet, routing, admission, notifications |
| Is a transition/action legal | One transition/recovery function | service, API, MCP, web/iOS actions, recovery hints |
| Which paths are constitutionally protected | One invariant/security-owned resource set | routing, admission, review tier, policy UI, CI |
| What policy governed a run | Snapshot policy digest bound at admission | execution, review, replay, scoreboard |
| Can this commit deploy | One deploy attestation for exact commit: fixed gate, compatibility, restart/build ID, readiness | LaunchAgent, operator UI, rollback logic |
| Has state been preserved recoverably | Last successful restore-drill receipt over a named backup | doctor, deployment readiness, operations UI |

### Mechanisms to remove or disable until they are truthful

- Binding load-scaled success thresholds. Host load belongs in diagnosis, not the pass definition.
- Unwired policy settings and toggles that imply enforcement they do not control.
- Ordinary mutability for constitutional controls such as writable-path containment and fixed safety ceilings.
- Shadow review from the mission critical path; research scoring can be asynchronous.
- Fleet’s hard-coded `available` state and doctor’s stale auth commands.
- Arbitrary ignore globs capable of nullifying path containment.
- Prose-based live mutex ownership once a machine-enforced equivalent exists.
- Indefinite retention of terminal process rows and resolved worktrees.

### Highest-return simplifications

This ranking expresses likely drag reduction, not an implementation roadmap or authorization to change the system.

1. **Make the test proof fast, clean, singular, and reusable.** The 158.8-second canonical suite sits on almost every expensive loop. Unify it with deterministic sharding and carry exact-head receipts forward.
2. **Separate constitutional safety from mutable operations.** Invariant-breaking toggles and unwired controls create both danger and theater. A settings panel must not be able to redefine containment, review independence, or performance truth.
3. **Create one truthful engine capability record.** It removes contradictory doctor/Fleet states, prevents dead-engine dispatch, and makes quotas/auth/capacity explicit at the right boundary.
4. **Invalidate only the evidence a change actually invalidates.** Bind scoped inputs and reusable manifests so unrelated base movement or mechanical delivery recovery does not restart the entire pipeline.
5. **Decouple deployment from the working checkout and login ceremony.** A clean immutable deploy candidate eliminates dirty-file deferral without risking Brian’s work.
6. **Make recovery converge and clean up after itself.** One derived resume action, explicit satisfaction/closure, worktree/process retention rules, and proven restore drills shrink the unfinished tail.
7. **Make review, proof, and interruption proportional to risk.** Keep high assurance for enforcement/auth/graph/delivery; stop imposing redesign/device/full-review ceremony on isolated low-risk changes.
8. **Split readiness from diagnostics.** A tiny build/readiness proof should serve deployment and UI; expensive subsystem diagnostics should be asynchronous, timestamped, and honest about unknowns.

### Final verdict

Agent OS’s safety kernel is not the enemy. The drag comes from surrounding it with controls that:

- prove the same fact repeatedly instead of reusing immutable evidence;
- encode temporary incidents as permanent universal ceremony;
- treat unknown observations as authoritative negatives;
- offer mutable or visible controls that are not actually safe or wired;
- retain operational debris as if it were authoritative evidence;
- make low-risk and high-risk changes traverse nearly the same serial chain.

The system should remain strict about **identity, authority, containment, legality, exact delivery, and recoverability**. It should become aggressively economical about everything else. Safety is strongest when each claim has one owner, one proof, one clear failure, and one resumable recovery path.

No recommendation in this audit is implemented or authorized by this document.

## Evidence and source index

### Repository sources

- Invariants: `agentos/invariants.py`, `docs/INVARIANTS.md`, `tests/test_invariants.py`.
- Threat model: `docs/SECURITY_THREAT_MODEL.md`, `tests/test_threat_model.py`.
- Workflow: `agentos/service.py`, `agentos/transitions.py`, `agentos/workflow.py`, `agentos/server.py:Driver`, `tests/test_transitions.py`, `tests/test_workflow_reducer.py`, `tests/test_dispatch_convergence.py`.
- Planning/routing: `agentos/oracle/`, `agentos/routing.py`, `agentos/routing_policy.json`, `agentos/routing_ledger.py`, `MissionService.engine_mix_options` in `agentos/service.py`.
- Containment/execution: `agentos/runner/`, especially `sandbox.py`, `worktrees.py`, `remote.py`, `deliver.py`, `supervisor.py`, and `spawngate.py`; envelope assessment in `agentos/overseer.py`; manifests in `agentos/manifest.py`.
- Verification/review: `agentos/verification_preflight.py`, `agentos/overseer.py`, `agentos/bundles.py`, `agentos/manifest.py`, repair/recovery logic in `agentos/service.py`, `agentos/workflow.py`, `agentos/blocker_severity.py`, and `tools/test_gate.py`.
- APIs/security: `agentos/server.py`, `agentos/mcp.py`, GitHub/webhook and idempotency paths covered by `tests/test_server.py`, `tests/test_mcp.py`, `tests/test_github_app.py`, and `tests/test_docs_consistency.py`.
- Graph/read models: `agentos/graph.py`, `agentos/evidence.py`, `agentos/replay.py`, `agentos/impact.py`, `agentos/scoreboard.py`, `agentos/memory.py`, `agentos/projections.py`.
- Recovery/backups: recovery/retry paths in `agentos/service.py` and `agentos/workflow.py`; `agentos/backup.py`; CLI restore handling in `agentos/cli.py`.
- UI: `agentos/web/`, `apps/ios/`, `docs/design/DESIGN_SYSTEM.md`, `tools/gen_ios_tokens.py`.
- Policy: `agentos/policy.py`, policy routes in web/agent API, `agentos/web/app.js`, `tests/test_policy.py`, `tests/test_policy_api.py`, `tests/test_settings_page.py`.
- Operating rules: repository `AGENTS.md`; `.agents/skills/agentos-babysit/SKILL.md`; `.agents/skills/agentos-spec-authoring/SKILL.md`; `.agents/skills/agentos-deploy/SKILL.md`; `.agents/skills/ui-surface-parity/SKILL.md`.
- Prior system review: `corpus/reviews/2026-07-adversarial/SYNTHESIS.md`, `corpus/reviews/2026-07-adversarial/FINDINGS.json`.

### Reproduction commands for dated measurements

These commands describe the evidence collection boundary; their outputs are live-state snapshots and will change.

```sh
git show --stat --oneline 242d021
python3 -m unittest discover -s tests
AGENTOS_GATE_LOAD_SCALING=0 python3 tools/test_gate.py
python3 tools/mcpcall.py doctor
python3 tools/mcpcall.py list_missions '{"limit":500}'
python3 tools/mcpcall.py show_mission '{"mission_id":"01KY565JWN5K9PP0MYSQW1DE84"}'
python3 tools/mcpcall.py show_mission '{"mission_id":"01KY5Q5Z6F4NYS7G5Q0VT9WJTY"}'
du -sh ~/.local/state/agent-os-v1/worktrees ~/.local/state/agent-os-v1/runs
```

The process-state and mission-state totals were derived from read-only aggregation of `~/.local/state/agent-os-v1/graph.sqlite3`. HTTP size/latency measurements were taken against the live `/api/v1/doctor` and `/api/v1/cockpit/fleet` endpoints. Provider usability was checked with each current provider’s own read-only auth/capability command rather than doctor’s legacy probe.

## Appendix A — Test-module accountability by mechanism family

The suite contains 98 `tests/test_*.py` modules at the audited baseline. Every module is assigned below exactly once. Fixtures and `tests/support.py` are shared test infrastructure, not independent mechanism claims.

### A1. Invariants, workflow, artifact identity, and delivery integrity (15)

`test_artifact_identity.py`, `test_blocker_severity.py`, `test_bundles.py`, `test_changed_manifest.py`, `test_claims.py`, `test_delivery_binding.py`, `test_git_inspection.py`, `test_history.py`, `test_invariants.py`, `test_ledger_truth.py`, `test_roles.py`, `test_state_notifications.py`, `test_transitions.py`, `test_workflow_reducer.py`, `test_auto_merge.py`.

These tests cover the trust spine: identity, legal state, changed facts, exact delivery, receipts, claims, and repository-scoped merge authority.

### A2. Planning, Brain, prior art, routing, policy, and usage (22)

`test_backlog.py`, `test_brain.py`, `test_brain_continuation_autonomy.py`, `test_brain_server.py`, `test_cooccurrence.py`, `test_engine_mixer.py`, `test_planning_interview.py`, `test_planning_jobs.py`, `test_policy.py`, `test_policy_api.py`, `test_positioning.py`, `test_prior_art.py`, `test_routing.py`, `test_routing_ledger.py`, `test_routing_policy.py`, `test_skillscan.py`, `test_usage.py`, `test_fix_budget_continuation.py`, `test_checkpoint_review.py`, `test_queue_legibility.py`, `test_mission_collection.py`, `test_projection_references.py`.

These tests cover intake, owner judgment, autonomous continuation, context retrieval, model choice/cost, mutable policy, and queue/projection semantics.

### A3. Engines, execution, containment, concurrency, and remote hosts (17)

`test_adapters.py`, `test_executor_seam.py`, `test_grok.py`, `test_hermes.py`, `test_kimi.py`, `test_opencode.py`, `test_mission_envelopes.py`, `test_parallel.py`, `test_remote_runner.py`, `test_remote_runner_ios.py`, `test_remote_runner_web.py`, `test_sandbox.py`, `test_spawn_stagger.py`, `test_supervisor.py`, `test_worktrees.py`, `test_engine_health.py`, `test_dispatch_convergence.py`.

These tests cover provider contracts, health/circuit behavior, external bounds, worktree isolation, admission/convergence, process lifecycle, and platform-capable remote execution.

### A4. Verification, review, repair, redelivery, and recovery (13)

`test_extract_json.py`, `test_mechanical_redelivery.py`, `test_prospective_merge_gate.py`, `test_recovery.py`, `test_recovery_actions.py`, `test_retry_run.py`, `test_self_healing.py`, `test_shadow_review.py`, `test_verification_preflight.py`, `test_replay.py`, `test_cli_recovery.py`, `test_repository_observation.py`, `test_service_loop.py`.

These tests cover command validity, verdict parsing, exact-head reuse, integration proof, restart/observation convergence, action selection, and bounded repair.

### A5. Server, MCP, GitHub, deployment, docs, and security boundaries (10)

`test_continuous_deploy.py`, `test_docs_consistency.py`, `test_github_app.py`, `test_github_quota.py`, `test_mcp.py`, `test_server.py`, `test_threat_model.py`, `test_apns.py`, `test_command_center.py`, `test_fleet.py`.

These tests cover ingress/identity, public webhook and GitHub behavior, quota observation, deployment gating/restart, contract documentation, push delivery, and operational projections.

### A6. Graph, memory, evidence, analytics, and bounded read models (9)

`test_evidence_pack.py`, `test_graph.py`, `test_impact.py`, `test_memory.py`, `test_scoreboard.py`, `test_scoreboard_continuation.py`, `test_subgraph.py`, `test_chunking.py`, `test_corpus.py`.

These tests cover append-only storage, taxonomy/edges, evidence packaging, replay/impact, prior knowledge, metrics, corpus chunking/search, and bounded/reference-correct projections.

### A7. Web, mobile, native iOS, and settings surfaces (10)

`test_decision_card_detail.py`, `test_decision_card_ios.py`, `test_decision_card_web.py`, `test_graph_window.py`, `test_ios_contract.py`, `test_ios_theme.py`, `test_mobile_overflow.py`, `test_panel_parity.py`, `test_render_fields.py`, `test_settings_page.py`.

These tests cover semantic card parity, layout, native contracts/theme generation, graph rendering windows, settings, and platform-specific proof surfaces.

### A8. Backup and restore (2)

`test_backup_restore.py`, `test_backups.py`.

These tests prove snapshot integrity, mirroring, and the non-destructive restore-verification path. They do not substitute for a successful live restore drill receipt.

### Accountability note

Some modules legitimately span families—for example the Brain server, remote runners, replay, mission collections, and projection-reference tests. For accountability, each module is assigned to one primary family above; the family counts sum to exactly 98. The authoritative inventory is the filenames returned by:

```sh
find tests -maxdepth 1 -name 'test_*.py' -print | sort
```

To avoid misleading precision, the catalog evaluates mechanism coverage rather than equating one file with one assurance control.
