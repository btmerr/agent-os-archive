# Recommended execution roadmap

Status: **retired historical roadmap**

This sequence applied to the July review snapshot. It is not a current plan;
use the live graph and the planning sources in `docs/BACKLOG.md`.

The numbering is the recommended dependency-aware order. Do not run all tasks in parallel.

## Phase 0 — Contract and freeze

Task count: **5**

- `AOSV1-001` — Adopt the canonical product positioning (P0)
- `AOSV1-002` — Write the formal Agent OS threat model (P0)
- `AOSV1-003` — Create a precise security and integrity claim lexicon (P0)
- `AOSV1-004` — Codify non-regression invariants (P0)
- `AOSV1-005` — Enforce the feature freeze and release-gate process (P0)

## Phase 1 — Stop-ship safety and correctness

Task count: **42**

- `AOSV1-006` — Define the RuntimeProvider interface (P0)
- `AOSV1-007` — Implement the first OCI sandbox runtime (P0)
- `AOSV1-008` — Implement explicit readable and writable mount policy (P0)
- `AOSV1-009` — Enforce default-deny network egress (P0)
- `AOSV1-010` — Build the model API and secrets broker (P0)
- `AOSV1-011` — Enforce non-root execution and resource quotas (P0)
- `AOSV1-012` — Bound logs and guarantee process-tree cleanup (P0)
- `AOSV1-013` — Move verification into the isolated runtime (P0)
- `AOSV1-014` — Define and enforce the Grok containment policy (P0)
- `AOSV1-015` — Define and enforce the Hermes containment policy (P0)
- `AOSV1-016` — Implement explicit trusted-host and isolated operating modes (P0)
- `AOSV1-017` — Create the runtime conformance and escape test suite (P0)
- `AOSV1-018` — Define the engine capability manifest schema (P0)
- `AOSV1-019` — Add capability-based mission admission (P0)
- `AOSV1-020` — Implement the ACP client foundation (P0)
- `AOSV1-021` — Add structured ACP integrations for primary engines (P0)
- `AOSV1-022` — Harden the legacy CLI fallback contract (P0)
- `AOSV1-023` — Normalize structured run and permission events (P0)
- `AOSV1-024` — Verify provider, model, auth, and reviewer independence (P0)
- `AOSV1-025` — Classify usage completeness and add adapter conformance diagnostics (P0)
- `AOSV1-026` — Define the legal mission transition table (P0)
- `AOSV1-027` — Implement the transactional workflow reducer (P0)
- `AOSV1-028` — Add mission ownership epochs and worker leases (P0)
- `AOSV1-029` — Make admission, lease acquisition, and run creation atomic (P0)
- `AOSV1-030` — Persist durable path leases and engine quotas (P0)
- `AOSV1-031` — Implement a durable transactional outbox (P0)
- `AOSV1-032` — Build restart-safe effect workers and persistent idempotency (P0)
- `AOSV1-033` — Rebuild startup reconciliation and pipeline recovery (P0)
- `AOSV1-034` — Add concurrency, race, and crash-fuzz testing (P0)
- `AOSV1-035` — Migrate mutable operational tables to rebuildable projections (P0)
- `AOSV1-036` — Decompose MissionService into explicit domains (P0)
- `AOSV1-037` — Generate a complete changed-file manifest (P0)
- `AOSV1-038` — Hash file contents and handle binary/generated artifacts (P0)
- `AOSV1-039` — Make Git inspection fail closed (P0)
- `AOSV1-040` — Implement deterministic complete diff chunking (P0)
- `AOSV1-041` — Define file-anchored and chunk-anchored reviewer verdicts (P0)
- `AOSV1-042` — Aggregate complete review coverage before approval (P0)
- `AOSV1-043` — Bind review receipts to exact evidence and identities (P0)
- `AOSV1-044` — Add deterministic policy checks before model review (P0)
- `AOSV1-045` — Attest the verification environment and command execution (P0)
- `AOSV1-046` — Enforce reviewer tiers and fallback semantics at runtime (P0)
- `AOSV1-047` — Build the complete-review operator experience (P0)

## Phase 2 — Proof, provenance, and enforcement

Task count: **24**

- `AOSV1-048` — Define the evaluation record and metric schema (P1)
- `AOSV1-049` — Build a representative real-task corpus (P1)
- `AOSV1-050` — Add adversarial repository and planted-defect evaluations (P1)
- `AOSV1-051` — Run repeated stochastic trials (P1)
- `AOSV1-052` — Establish direct-agent baselines and system ablations (P1)
- `AOSV1-053` — Measure human attention and post-merge outcomes (P1)
- `AOSV1-054` — Standardize cost, latency, reliability, and policy metrics (P1)
- `AOSV1-055` — Create release thresholds and continuous evaluation CI (P1)
- `AOSV1-056` — Commit the complete artifact envelope (P1)
- `AOSV1-057` — Commit asserted edges and relationship metadata (P1)
- `AOSV1-058` — Add Merkle checkpoints and a compatibility migration (P1)
- `AOSV1-059` — Sign and externally anchor checkpoints (P1)
- `AOSV1-060` — Build the standalone evidence verifier (P1)
- `AOSV1-061` — Define evidence-pack v2 and stable schemas (P1)
- `AOSV1-062` — Add selective disclosure, redaction, and secret scanning (P1)
- `AOSV1-063` — Create provenance tampering tests and claims guidance (P1)
- `AOSV1-064` — Define the repository-owned policy schema (P1)
- `AOSV1-065` — Implement policy loading, validation, and explanation (P1)
- `AOSV1-066` — Make repository policy authoritative over missions (P1)
- `AOSV1-067` — Implement protected-path and evidence-based risk rules (P1)
- `AOSV1-068` — Bind effective policy and exceptions into mission authority (P1)
- `AOSV1-069` — Replace the static risk and routing shortcut safely (P1)
- `AOSV1-070` — Publish Agent OS evidence as a native GitHub check (P1)
- `AOSV1-071` — Add branch-protection, policy-lint, and approval integration (P1)

## Phase 3 — Operator scale and public usability

Task count: **20**

- `AOSV1-072` — Design parent intent and child-mission relationships within the taxonomy cap (P2)
- `AOSV1-073` — Add the decomposition planner contract (P2)
- `AOSV1-074` — Validate DAG dependencies, path conflicts, and integration assumptions (P2)
- `AOSV1-075` — Implement child approval, DAG scheduling, and failure propagation (P2)
- `AOSV1-076` — Create the explicit integration mission (P2)
- `AOSV1-077` — Build DAG supervision, evidence, and evaluation (P2)
- `AOSV1-078` — Define the intervention artifact and command model (P2)
- `AOSV1-079` — Implement pause, resume, terminate, and preserve-worktree controls (P2)
- `AOSV1-080` — Implement append-only steering and agent question answering (P2)
- `AOSV1-081` — Implement request-evidence and checkpoint controls (P2)
- `AOSV1-082` — Implement fork, executor change, and reviewer escalation (P2)
- `AOSV1-083` — Build candidate-run comparison and selection (P2)
- `AOSV1-084` — Upgrade attention, mobile parity, and intervention evidence (P2)
- `AOSV1-085` — Remove personal-machine assumptions and define configuration layering (P1)
- `AOSV1-086` — Support portable macOS and Linux isolated runtimes (P1)
- `AOSV1-087` — Ship Homebrew and uvx installation paths (P1)
- `AOSV1-088` — Detect engines, versions, authentication, and capabilities on first run (P1)
- `AOSV1-089` — Build a scratch-repository demo mission and sub-fifteen-minute onboarding (P1)
- `AOSV1-090` — Make operating mode, telemetry, support, and doctor behavior explicit (P1)
- `AOSV1-091` — Complete backup, restore, signed updates, release docs, and public-alpha gating (P1)

## Phase 4 — Outcome-aware intelligence

Task count: **6**

- `AOSV1-092` — Rename static routing and enforce hard mission budgets (P2)
- `AOSV1-093` — Build calibrated outcome-driven routing (P2)
- `AOSV1-094` — Upgrade memory into sourced, contradiction-aware organizational facts (P2)
- `AOSV1-095` — Create the skill promotion pipeline from successful work (P2)
- `AOSV1-096` — Separate artifact lineage impact from code and runtime blast radius (P2)
- `AOSV1-097` — Separate operational telemetry from the outcome scoreboard (P2)

## Phase 5 — Team and enterprise controls

Task count: **3**

- `AOSV1-098` — Add multi-user identity, RBAC, approval groups, and separation of duties (P3)
- `AOSV1-099` — Add remote runners, enterprise secrets, SSO, organization policy, and retention (P3)
- `AOSV1-100` — Add enterprise audit export, quotas, high availability, and deployment operations (P3)

## Suggested cut lines

- **Internal safety milestone:** tasks `AOSV1-001` through `AOSV1-047` complete.
- **Evidence-ready alpha:** tasks `AOSV1-048` through `AOSV1-071` complete and all release gates green.
- **Public usability milestone:** tasks `AOSV1-085` through `AOSV1-091` complete.
- **Advanced orchestration:** typed DAG and interactive supervision tasks are enabled only after the safety and evidence foundation.
- **Intelligence and enterprise:** phases 4 and 5 remain blocked until evaluation shows measurable value.
