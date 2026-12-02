# Agent OS Fly.io execution migration

Status: adversarially reviewed architecture amendment, 2026-08-20

**Private-core revision, 2026-09-24:** PostgreSQL is already authoritative.
The immediate work is relocating the primary service to a persistent Linux
host while retaining owned execution and local disaster recovery. Follow
[Persistent Linux core](../plans/2026-09-24-persistent-linux-core.md) and
[Backup and local recovery](../plans/2026-09-24-agent-os-backup-and-local-recovery.md)
for that move. They supersede this document's cloud-only rollback, deletion
of local execution/SSH, and assumption that another SQLite import is needed.
The larger service-split and elastic-worker architecture below remains
historical/future design, not a prerequisite or current implementation claim.

## Summary

Move Agent OS authority and Linux-capable execution to Fly.io while retaining
a pool of owned Macs for Xcode, simulators, Apple signing, and model clients
that cannot authenticate safely on Linux.

- Run the control API, scheduler, graph writer, recovery loop, and delivery
  services in Fly.
- Preserve the already-deployed PostgreSQL authority during host relocation;
  the SQLite-to-PostgreSQL design below records the earlier migration.
- Store immutable source, candidate, log, and evidence bundles in Tigris.
- Run each bounded agent loop, task shard, verification shard, and review
  attempt in a fresh Fly Machine.
- Accept all authorized jobs into a durable queue without a static Agent OS
  fleet ceiling. Launch only at capacity currently advertised by Fly,
  providers, and owned Macs.
- Preserve optimistic parallelism for ordinary repository work. Serialize only
  protected, unknown, or explicitly exclusive resources.
- Keep the current Mac release gate authoritative until the cloud gate proves
  exact-head equivalence.
- Keep consumer vocabulary and the six Build states unchanged.
- Keep the initial control surfaces private through Tailscale or another
  authenticated private network.
- Preserve the currently authorized Brain policy; hold producers only during
  rehearsal/cutover and restore automation under the accepted authority.

The execution guarantee is:

- attempts execute at least once;
- only one attempt result becomes authoritative;
- consequential external effects are fenced or idempotent where supported;
- ambiguous external success becomes an explicit recovery state;
- Agent OS does not promise distributed exactly-once compute, provider charges,
  or third-party effects.

“Arbitrary parallelism” applies to Fly-eligible Linux work. Xcode, signing,
physical devices, subscription-only sessions, provider quotas, Fly capacity,
and finite approved task graphs remain bounded resources.

## Architecture and contracts

### Cloud authority

Deploy these separately:

- **Control API:** client reads, decisions, approvals, and projections.
- **Graph writer:** the only role allowed to append authoritative graph facts.
- **Scheduler/reconciler:** durable launch intents, placement, attempts,
  cancellation, and orphan cleanup.
- **Model broker:** provider calls under one-attempt limits; no reusable
  credentials reach workers.
- **Artifact relay:** bounded source download and candidate/evidence upload.
- **GitHub fetch service:** read-only GitHub App.
- **GitHub delivery service:** separate write-capable App and no arbitrary Git
  command surface.
- **Webhook ingress:** public HMAC-only route isolated from browser and Agent API
  ingress.

The immediate private topology is one LAX core Machine/volume plus qualified
local recovery copies and an independent backup repository. The former
multiple-control-instance/SJC proposal is a later expansion. It is not a
substitute for the required restore onto jammy or jamburgr.

### Postgres authority

This is a lossless authority-backend cutover, not a graph epoch cut.

- Preserve the SQLite file as an independently verifiable historical archive.
- Import every node, edge, ID, timestamp, canonical payload/provenance byte
  string, digest, payload-chain value, envelope commitment, asserted-edge
  commitment, and chain tip.
- Add an explicit append ordinal and one `graph_tail` row per workspace and
  graph epoch.
- Serialize appends by locking `graph_tail` with `SELECT … FOR UPDATE`.
- Commit graph facts, operational projection changes, causal Events, edges,
  and outbox entries in one Postgres transaction.
- Store canonical committed JSON as text. JSONB may be a generated query
  projection but cannot replace committed bytes.
- Deny UPDATE and DELETE to the application role and add defensive triggers.
  Continue hash-chain verification; do not claim this prevents a privileged
  database owner from tampering.
- Resolve the Tier-1 dependency conflict before implementation. Either keep
  the enforcement core stdlib-only behind a narrow Postgres edge or obtain a
  new owner decision that permits one audited, exactly locked Psycopg 3 driver.
  Do not implement the Postgres protocol.
- Test against an ephemeral Postgres server already baked into the offline
  verification image.

### Durable objects

- Use private, digest-addressed Tigris objects for source bundles, candidates,
  bounded logs, prompts, and evidence.
- Upload to random staging keys, enforce size limits, verify checksums, then
  atomically commit the immutable object reference in Postgres.
- Treat presigned URLs as replayable bearer credentials until expiry, not
  one-use grants.
- Refuse overwrite and unsupported multipart paths.
- Encrypt sensitive prompts and logs and apply an explicit retention policy.
- Periodically anchor graph chain tips in a separately credentialed immutable
  object namespace.

### Execution contracts

Add versioned contracts:

- `ExecutionPlan`: finite approval-bound DAG, ordered join rules, authority
  digest, maximum fan-out, placement classes, and resource/cost envelope.
- `JobEnvelope`: workspace, repository, mission, run, job, attempt, role,
  engine, placement, exact base bundle, writable scope, image digest, network
  profile, resources, deadline, and recovery epoch.
- `LaunchIntent`: deterministic Machine name, target cell and region, job
  attempt, image, resource class, and creation status.
- `CandidateBundle`: canonical base, candidate Git objects or archive, tree,
  modes, symlinks, manifest, commit subject, and digest.
- `ExecutionReceipt`: image, placement, attempt, authority digest, fencing
  number, limits, result, object digests, observed cost, cancellation fence,
  and cleanup state.
- `RunnerRegistration`: device identity, public key, capabilities, expiring
  capacity, software version, heartbeat, and revocation.
- `EngineCertification`: exact CLI version, image or Mac runner version, auth
  mode, containment and network profiles, canary evidence, and expiry.

A job attempt is one bounded agent loop or one test/task shard. Do not create a
Machine for every conversational model turn inside an agent loop.

Use existing Event, Evidence, Review, and Receipt graph nodes. Keep detailed
job transitions in mutable operational tables.

### Fly worker cells and queueing

Start with four worker-cell apps: two in LAX and two in SJC.

- Give each cell a token bucket matching Fly’s documented per-app Machine API
  limits and honor `429` plus `Retry-After`.
- Record `LaunchIntent` before calling Fly.
- Derive the Machine name from workspace, job, and attempt. After an ambiguous
  create, reconcile that name before dispatching elsewhere.
- Maintain two never-used stopped Machines per certified image in each LAX
  cell for bursts. Destroy every Machine after its first untrusted job and
  replenish asynchronously.
- Create beyond the warm reserve whenever capacity is available. The reserve
  reduces latency; it is not a concurrency ceiling.
- Tag Machines with job, attempt, image, role, network profile, expiry, and
  recovery epoch.
- Request a documented organization-capacity increase before load acceptance.
  Cell sharding increases API throughput but does not bypass Fly organization
  or regional limits.
- Run every attempt with `restart=no`, no Fly Volume, and an ephemeral root
  filesystem.

### Linux containment prerequisite

Firecracker protects one Machine from Fly’s host and other customers. It does
not protect trusted code or credentials inside the same guest.

Before enabling any real engine on Fly:

- Use a digest-pinned, verified OCI image with a read-only root.
- Give the job dedicated writable workspace, scratch, provider-home, and cache
  mounts only.
- Run untrusted code under a distinct UID with empty supplementary groups.
- Drop all capabilities and apply `no_new_privs`, seccomp, PID/mount/user/IPC/
  network namespaces, cgroup CPU/memory/process/I/O limits, and `/proc`
  restrictions.
- Include no setuid binaries, Docker socket, host device, Fly API token,
  package credential, reusable model credential, or artifact-store key.
- Keep the trusted init/broker interface outside the untrusted namespace and
  protect its key, socket, and process state.
- Cancel by advancing the authority fence first, rejecting relay operations,
  then stopping the whole Machine.
- Prove denial of filesystem read/write escape, process and namespace escape,
  supervisor access, IPC, IPv4/IPv6 bypass, DNS bypass, fork bombs, detached
  descendants, and late publication.
- Validate that Fly exposes every required kernel feature. If exact
  production-image containment cannot pass, Fly execution remains unavailable.

### Attempt enrollment and fencing

Fly does not provide workload attestation suitable for Agent OS receipts. Use
controller-observed enrollment without claiming hardware attestation.

- The root supervisor generates a per-boot key inaccessible to the untrusted
  job.
- The controller independently reads the Machine configuration and image
  digest through the Machines API.
- The controller sends a fresh challenge and validates the supervisor response.
- Mint a short-lived attempt certificate bound to workspace, job, attempt,
  Machine ID, image digest, plan digest, network profile, recovery epoch, and
  monotonic fencing number.
- Require mTLS for relay and broker operations.
- Transactionally reject stale or lower fencing numbers for provider calls,
  artifact finalization, callbacks, and result publication.
- Accept one payload per `(job, attempt, result kind)` and immutable digest.
  Record conflicting second payloads as security events.
- Give workers no Fly API token.

### Network and model brokerage

- Place workers on a custom execution 6PN separate from the control plane.
- Give worker apps no public service or public IP.
- Install app-wide default-deny network policy before starting Machines.
- Configure in-guest IPv4 and IPv6 firewall rules before dropping
  network-administration capabilities.
- Permit only exact artifact/model relay addresses.
- Do not offer a generic `CONNECT` proxy, arbitrary redirect following,
  caller-selected upstream, or caller-controlled Host routing.
- The model broker terminates the request and calls the provider itself. It
  enforces engine, model, endpoint, body size, token budget, call count,
  deadline, and per-attempt cost.
- Certify every engine’s endpoint and redirect behavior. Engines that require
  raw credentials or undocumented side traffic stay unavailable on Fly.
- Separate package access from model access.

### Provider and Mac placement

Use two explicit execution modes:

- `fly_direct`: the provider supports a brokered or delegated Linux path that
  passes certification.
- `owned_macos`: the whole model session runs on a Mac under the existing
  Seatbelt contract.

Remove the generic subscription `connector_session` filesystem/tool forwarding
design. A subscription CLI must not own an agent loop on a credential-bearing
Mac while proxying arbitrary tools to Linux.

An engine-specific response-only bridge may be added later only if it proves
that:

- the CLI cannot invoke local tools or inspect unrelated files;
- all tools execute in the approved Linux workspace;
- signing and general Keychain access remain unavailable;
- the vendor permits the authentication and brokerage model.

Engines without delegable authentication do not participate in Fly parallelism.

### Owned Mac pool

Enroll at least two Macs through outbound mTLS.

- Advertise expiring capacity by engine/auth mode, Xcode/SDK version, simulator
  runtime, architecture, device, signing identity, and resource class.
- Hot-reload registrations and park failing host/engine pairs immediately.
- Use the exact real containment/auth path for canaries.
- Lease physical devices, signing identities, mutable simulators, and other
  exclusive resources.
- Give each job isolated worktrees, DerivedData, and simulator destinations.
- Reject late results after lease expiry, revocation, placement change, or
  cancellation fencing.
- Separate subscription-model/Xcode accounts from the signing account.
- If production signing is needed, dedicate one Mac or OS account to signing
  only.
- Bind signing authorization to artifact digest, candidate, plan, bundle ID,
  entitlements, profile, expiry, and approving actor.
- Independently verify the returned signature, entitlements, certificate
  chain, and artifact digest.

Two Macs increase capacity; they do not create independent trust.

### GitHub authority

- Use separate read-only fetch and write-capable delivery GitHub Apps.
- Install each only on required repositories and grant minimum permissions.
- Keep the delivery App key behind a sign-only service rather than a readable
  Fly environment value.
- Workers receive no GitHub credential and cannot push.
- The delivery request binds repository, base, reviewed candidate, plan,
  verification, review, approval, branch, and one external-effect key.
- Reconcile branch and PR state after ambiguous GitHub responses.
- Preserve exact-head authority through final re-observation before delivery.

### Task DAG and composition

- Every approved DAG is finite and carries bounded fan-out and resources. There
  is no global Fly job-count ceiling.
- Preserve optimistic concurrency for ordinary overlapping paths.
- Serialize only protected enforcement paths, unknown or empty scopes, signing
  identities, devices, and other declared exclusive resources.
- Bind every node to an exact base bundle.
- A dependent node runs against the exact composed head of its dependencies.
- Independent siblings share their parent base.
- Represent combination as an explicit join node. Record every input commit
  and digest.
- Apply outputs in approved order. Never resolve conflicts heuristically.
- A conflict produces a typed recovery or successor plan.
- Per-node tests are advisory. Run fresh binding verification and independent
  review on the final combined candidate.
- Re-observe the final tree, plan digest, source head, and approval immediately
  before delivery.

### Control-surface security and parity

For the single-owner first release:

- Expose web, iOS, TUI, MCP, and Agent API only through an authenticated private
  network.
- Replace the current shared indefinite bearer with scoped, expiring device
  credentials and revocation.
- Keep GitHub webhook ingress separately routed and HMAC-only.
- Before any public control-plane access, require OIDC or passkeys, short-lived
  sessions, CSRF protection, scoped API credentials, mutation permissions,
  rate limits, and immutable actor audit records.
- State explicitly that compromise of the cloud controller or graph-writer
  role is a root-authority compromise unless owner approvals later gain
  external device signatures.

Preserve consumer states:

- `Building`
- `Needs you`
- `Ready to review`
- `Finished`
- `Couldn’t finish`
- `Stopped`

Add one versioned shared projection fixture covering queueing, Fly provisioning,
provider cooldown, waiting for a Mac, cancellation, partial evidence, stale
state, regional recovery, review readiness, and terminal failure. Clients never
derive Build state independently.

Routine scaling, retries, or provisioning do not earn push interruption.

## Implementation program

### 1. Authority amendment and platform falsification

- Adopt this document as an amendment to the approved commercial roadmap.
- Confirm Fly organization capacity, Machine limits, API throttling, LAX/SJC
  availability, Managed Postgres recovery behavior, Tigris semantics, provider
  terms, and expected costs.
- Prove the full Linux containment boundary with the exact production image.
- Prove controller-observed Machine enrollment and stale-fence rejection.
- Demonstrate connector or broker → Fly execution → clean verification →
  GitHub App draft PR.
- Exit only with measured launch, cancellation, orphan, ambiguous-create,
  credential, and egress results.

### 2. Contracts and deterministic simulator

- Land the contracts, reducers, launch intents, fencing, placement, and backend
  interface.
- Build hermetic fake Fly, provider, GitHub, object-store, Postgres, and Mac
  services.
- Exercise timeout, replay, rate-limit, duplicate, late-result, cancellation,
  and ambiguous-effect cases.
- Add a mechanical sunset for every temporary backend seam when it lands.
- Do not create a second production authority.

### 3. Postgres equivalence and disaster recovery

- Implement graph-tail serialization, operational tables, transactional outbox,
  object references, and lossless importer.
- Repeatedly import production snapshots without changing live authority.
- Prove 100 concurrent writers preserve one valid chain and equivalent
  projections.
- Provision SJC recovery services and document whether database recovery is
  restore-based or provider-managed; do not imply automatic regional failover
  without proof.
- Treat RPO ≤5 minutes and RTO ≤60 minutes as targets until a full drill proves
  them.
- On restore, enter a higher operator-controlled recovery epoch, revoke every
  old certificate/session/grant, and reconcile Fly, GitHub, Tigris, Macs,
  provider calls, and notifications before dispatch resumes.

### 4. One-cell Fly execution

- Activate one LAX worker cell with durable queueing, token-bucket launch
  control, deterministic Machine identity, reconciliation, fencing,
  cancellation, upload, and reaping.
- Prove ambiguous create, lost API response, controller restart, OOM resize,
  capacity denial, and delete failure converge to one accepted result and zero
  unexplained Machines.

### 5. Linux execution, verification, review, and delivery

- Separate execution, clean verification, and independent review into distinct
  Machines.
- Activate the fetch and delivery GitHub App services.
- Certify engines individually.
- Exit after repeated exact-head runs survive callback duplication, base
  movement, token expiry, result replay, and ambiguous PR creation without
  duplicate authoritative delivery.

### 6. Mac specialty pool

- Enroll and certify at least two Macs.
- Activate Xcode, simulator, device, signing, and non-delegable model placement.
- Prove concurrent compatible Xcode work, pinned signing, hot capability
  updates, Mac loss at every stage, revocation, stale capability, and
  late-result rejection.

### 7. Parallel DAG and final composition

- Activate bounded task graphs, dependency-base binding, join nodes,
  optimistic ordinary overlap, and exclusive-resource leases.
- Verify final combined candidates afresh.
- Exit when 1,000 queued jobs remain responsive, authorized Fly capacity runs
  concurrently, conflicts become typed recovery, and no stale node or sibling
  result can publish into a successor plan.

### 8. Distributed release-gate equivalence

- Keep the current Mac exact-main release gate authoritative.
- Run the cloud Linux gate beside it for the same exact commits.
- Bind every shard to source commit/tree, gate manifest, policy digest,
  dependency lock, test-image digest, and environment contract.
- Run the complete canonical Linux lane set plus every required Apple lane.
  Impact selection may add mission checks but cannot reduce the release gate.
- Preserve no-elapsed-time-verdict doctrine.
- Inject missing, late, duplicate, and inconsistent shard results; aggregation
  must fail closed.
- Promote cloud gating only after a substantial exact-commit sample produces
  equivalent verdicts.
- Retire Mac continuous-deploy authority in the same change that promotes the
  cloud gate.

### 9. Product surfaces, cost, and operations

- Ship the shared projection, private-cloud authentication, Settings health,
  connected Macs, worker cells, provider state, costs, pause, stop, and
  recovery controls.
- Require a per-run and monthly cost ceiling with an explicit `unlimited`
  choice. Select `unlimited` for the single-owner maximum-throughput
  deployment.
- Even in unlimited mode, enforce finite per-attempt CPU, memory, duration,
  provider-call, and output bounds plus an anomaly circuit breaker.
- Track Fly compute, stopped rootfs, Postgres, Tigris, egress, provider usage,
  and unknown costs separately.
- Prove parity across desktop, compact web, iPhone, iPad, push, and TUI.

### 10. Production rehearsal and backend cutover

This phase is amended for the existing PostgreSQL system:

- Rehearse the complete PostgreSQL, artifact, configuration, and repository
  restore before touching production authority.
- Prove Linux startup and all required remote execution roles using
  non-production targets.
- Prove complete Linux-Machine/volume loss followed by local restore on
  each owned recovery host, without reading the failed provider instance.
- Fence every current writer and external-effect producer, capture a final
  coordinated recovery point, and activate one hosted authority.
- Switch configured client endpoints and verify the requested product
  outcome against the hosted release.
- After hosted writes begin, failback uses their latest qualified recovery
  state and a fresh writer fence. Never reactivate an old SQLite archive or
  the stale pre-cutover local PostgreSQL copy.
- Retain local execution, SSH placement where authorized, and a complete
  local standby core/recovery kit. Disable old primary auto-start writers,
  not the ability to recover on an owned host.
- Enforce stale-generation rejection, restore completeness, and truthful
  backup watermarks in the affected mechanical checks.

## Acceptance and operations

### Required correctness tests

- At-least-once attempt execution and at-most-one accepted result.
- Stale fencing rejection at provider call, upload, callback, publication,
  delivery, and cancellation boundaries.
- External success before receipt persistence for Machine, GitHub, provider,
  notification, and object-store effects.
- Lossless graph import and commitment equivalence.
- Final combined-candidate verification and review.
- Exact-head delivery and base-movement recovery.
- Mac lease expiry, revocation, signing validation, and late-result refusal.
- Database restore followed by fenced reconciliation before dispatch.
- Cloud release-gate equivalence and failure-closed aggregation.

### Required containment attacks

- Read and write escape.
- Namespace, process, IPC, socket, and supervisor escape.
- Credential and bootstrap inspection.
- Direct IPv4/IPv6 and DNS egress.
- Proxy bypass, redirects, DNS rebinding, request smuggling, and replay.
- Fork, process, storage, output, and provider-spend bombs.
- Cross-job, cross-run, and stale-attempt access.
- Candidate tampering, hooks, filters, submodules, LFS, symlinks, modes, and
  executable attributes.

### Required load and convergence proof

- Simulate 1,000 queued jobs without projection or scheduler starvation.
- Prove at least 100 concurrent Machines after Fly grants that capacity.
- Measure queue age, ready-to-claim, claim-to-start, provisioning failures,
  rate limiting, Machine and orphan age, attempts per accepted result,
  duplicate-compute cost, outbox age, Postgres lock waits, artifact latency,
  Mac leases, provider cooldown, and projection freshness.
- Do not describe four cells or 100 Machines as unlimited capacity.
- Page only for sustained convergence failure or a human-required consequence.

### Adversarial-review disposition

The revised plan resolves these review blockers:

- Firecracker is no longer treated as in-guest containment.
- Workload attestation is no longer claimed; enrollment is controller-observed
  and explicitly trust-bounded.
- Generic subscription-CLI forwarding is removed.
- Public-cloud use of the current shared bearer is prohibited.
- Immediate unbounded dispatch is replaced by an uncapped durable queue with
  real backpressure.
- Distributed exactly-once claims are removed.
- The SQLite migration is a lossless backend cutover, not an epoch cut.
- DAG composition uses explicit join nodes and final combined-candidate proof.
- Mac and provider capacity are stated as finite.
- Regional RPO/RTO values remain targets until drilled.
- The cloud release gate cannot weaken the canonical full release gate.
- Informational cost alerts are reconciled with explicit `unlimited` authority
  plus finite attempt bounds.

## Locked assumptions

- First deployment is single-owner and private-network-only.
- Primary region is LAX; SJC is overflow and disaster-recovery capacity.
- Provider inference remains provider-hosted.
- Fly parallelism covers only engines with certified delegated or brokered
  Linux authentication.
- Subscription-only engines run wholly on owned Macs.
- Xcode and Apple signing stay on owned Macs.
- At least two Macs are enrolled initially.
- GitHub App services replace local `gh` authority.
- Raw reusable model, repository, object-store, broker, Fly, and Apple
  credentials never enter worker Machines.
- The controller, graph writer, broker, and enrolled Macs are explicit
  trusted-computing-base members.
- The consumer vocabulary and six Build states remain unchanged.
- The single-owner deployment selects the explicit `unlimited` monthly budget
  option.
- Brain remains disabled until separately approved.

## Operator review (claude, 2026-08-20)

Verdict: architecturally sound and unusually honest — the correctness spine
(at-least-once attempts with at-most-one accepted result, fencing at every
boundary, a single graph-writer role, the transactional outbox, and
controller-observed enrollment that declines to claim attestation) is right,
and the adversarial dispositions hold. The concerns below are about
sequencing and payoff, informed by operating the current system through this
week's incidents.

1. **State the day-one `fly_direct` engine set honestly.** Under this plan's
   own certification rules, every currently configured engine (claude:
   keychain; codex: subscription CLI; grok/kimi/muse: local CLI auth) likely
   starts `owned_macos`. If the set is empty, the Fly execution tier idles
   while the Macs remain the bottleneck, and the plan's headline parallelism
   waits on provider auth changes outside our control.

2. **Prerequisite the service decomposition.** The cloud authority section
   assumes control API / graph writer / scheduler / broker / delivery as
   separate services; today they are one 12,800-line service module plus a
   worker, and the in-place decomposition program only started 2026-08-20
   (D1a merged the same day). Extract the boundaries locally first, where the
   deploy gate protects each step; lifting a monolith into distributed
   services multiplies exactly the seam-interaction failure class that
   produced most of this week's incidents.

3. **Invert the program around the credential-free win.** Verification and
   release-gate shards need no model credentials and no authority migration:
   digest-bound bundles in, results out. Phase 8's gate-beside-gate could run
   against today's SQLite authority with only the artifact relay and the
   containment proof built. That slice falsifies Fly viability cheaply,
   relieves a real current bottleneck (gate duration and single-slot deploy
   serialization), and leaves the Postgres cutover as a separately justified
   decision after Fly has proven itself. Recommended order: relay +
   containment falsification + Linux verification/gate shards first; the
   authority cutover phases (1–3, 10) afterwards, largely as written.

4. **Decide, don't defer, two adoption inputs.** The Tier-1 Psycopg ruling
   shapes the backend interface and belongs before phase 2; and an
   order-of-magnitude monthly cost figure (Postgres + Tigris + four cells +
   warm reserves + egress, possibly idling against an empty fly_direct set)
   belongs before adopting the `unlimited` budget posture.

5. **Add per-phase kill criteria.** Phase 1's containment falsification exit
   is the right pattern; most later phases define success exits but not
   abort conditions.

6. **Evidence in favor, from this week:** DAG join nodes with fresh
   final-candidate verification address the composition-drift class observed
   three times in 36 hours; the GitHub fetch service removes the
   canonical-clone staleness chore (three occurrences in one day);
   deterministic Machine identity with reconcile-before-redispatch is the
   dispatch claim race fixed in #707. The plan aims at real wounds.

Minor gaps: notification delivery (ntfy/APNs single-attempt receipts) under
a recovery epoch is unaddressed; the mission-envelope treatment for building
a program of this size (program/move-class discipline) is unstated; "a
substantial exact-commit sample" for gate promotion deserves a number.

## Auth and secrets: field survey (claude, 2026-08-20)

Survey of comparable harnesses, folded into this plan's broker design.

**T3 Code** (open-source control plane; closest analog): provider CLIs own
their credentials locally — the orchestrator subprocesses them and never
resells tokens. Remote trust is Ed25519-signed activity proofs with
server-side replay guards (jti/nonce) and HTTP-layer scopes; environment
secrets are configured locally and never reach execution environments. For
its recent Linux support, headless/SSH auth uses device-code-style OAuth,
and its guidance for EPHEMERAL runners is to persist the provider CLI's
refreshed auth.json in cache/artifact storage between runs — or fall back
to API keys. That cached-token pattern is the reusable-credential-in-worker
antipattern this plan forbids; we should not copy it.

**Claude Code cloud**: user secrets support deny (never visible) or mask —
the sandbox receives a session-scoped sentinel and the egress proxy
substitutes the real value only on authenticated requests to allowed
domains; the guest never possesses the secret. Cloud sessions are microVMs
with allowlist-plus-proxy egress.

**OpenAI Codex cloud**: never touches local credentials or SSH keys; mints
scoped per-operation git tokens; sandbox network-isolated by default.

**Copilot agent, Cursor background agents, Aider, Windsurf**: documented as
having essentially no credential-exfiltration protection; review-based
trust only.

### The state-of-the-art pattern for ephemeral Linux instances

Workers receive identity, never credentials:

1. **Machine identity first**: controller-observed enrollment (this plan's
   attempt certificates) standing in for platform workload-identity
   federation, since Fly offers no attestation.
2. **RFC 8693 token exchange at the broker boundary**: the broker holds the
   only long-lived provider credential and exchanges it, immediately before
   each call, for an audience-restricted, scope-narrowed token of ~5-minute
   life carrying the owner as `sub` and the attempt as an `act` claim.
3. **Sender-constrain with DPoP (RFC 9449)** where providers support it, so
   an exfiltrated token is useless without the attempt's private key.
4. **Sentinel masking for third-party secrets** (adopt from Claude cloud):
   guests see session-scoped placeholders; the egress proxy substitutes
   real values only on authenticated requests to allowed destinations.
   This generalizes the model broker to arbitrary mission secrets.
5. **Per-operation GitHub App installation tokens** minted by the sign-only
   delivery service (already planned; Codex-validated).
6. **Subscription CLIs without delegable auth stay off ephemeral Linux.**
   The field's only workaround is caching refresh-token files into runners,
   which reintroduces durable credentials to untrusted guests. This plan's
   `owned_macos` placement is the correct answer, and the industry has not
   found a better one.

Plan deltas this survey motivates: adopt sentinel masking at the relay;
replace the shared bearer with per-device Ed25519-signed requests (t3code's
relay pattern) rather than only scoped expiring bearers; specify RFC
8693/9449 explicitly in the model-broker contract.
