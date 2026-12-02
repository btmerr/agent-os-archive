---
title: Agent OS multi-user identity and governance implementation plan
source: repo
kind: research
corpus_status: current
applies: planning
---

# Agent OS Multi-User Identity, Authorization, Approval, and Audit Plan

Status: implementation started on 2026-09-30. Multi-user admission remains closed;
this document does not authorize production credential or database migration.

Recovered from the completed plan in “Design Agent OS Login and RBAC” (task
`01a0eed7-1175-72e2-940f-6be4bbcc6c3c`). That task proposed this filename but
never wrote it. The 2026-09-29 adversarial review preserves the locked product
choices below. This explicit requested path is retained; retrieval metadata
marks it as research rather than a shipped contract.

## Summary

Build a self-hosted governance system before adding paid identity or compliance vendors. The original plan used `db25cb63`; this review inspected local and remote main at `e25b4edbf613e7d6ae3a0e64e00b210c5245a152`. Implementation must refresh that baseline and preserve the existing workspace isolation, PostgreSQL row-level security, exact mission approval binding, append-only graph, journal, effect outbox, and receipts.

Locked product decisions:

- Owner-issued invitations and passwordless passkeys. No passwords or email service.
- Web, Agent API/CLI, and iPhone/iPad migrate together.
- One installation supports multiple isolated workspaces.
- Built-in roles plus custom roles drawn from a closed permission catalog.
- Risk-based approvals: one independent human for high-risk actions; two independent human approvers for critical actions. Independence is measured by person, not account or device. One-person operation requires break-glass for actions whose review requirements cannot be met.
- Audit every mediated human and agent action, including denied attempts. Mouse movement and raw OS syscalls are outside the claim.
- Audit records and referenced evidence are retained indefinitely by default.
- Early releases use signed local checkpoints and an offline verifier. External identity providers, WORM storage, and managed compliance integrations arrive later.
- A workspace is archived, never deleted. Personal profile data remains separate from immutable actor IDs.

## Implementation checkpoint — 2026-09-30

Phase 0 landed through PR #1170 at
`0fc2e215f867cc21b13bcf2e7dec871e7a0b6a68`. It includes the closed 45-action
catalog, strict authorization and audit contracts, grant-ceiling and human
sponsorship checks, admission requirements, and mandatory guarded review.
High Assurance remains intact. The 19-module landing gate and eight private
acceptance cases passed. These contracts do not yet supply a login service.

Brian approved continued implementation and the two adversarial reviewers on
2026-09-30. Work remains isolated from the shared main checkout. Phases 1–8
remain in scope; Phase 9 is optional. No production account, token, grant,
authentication mode, or database has changed. The extension stays out of ordinary
server startup until the complete admission gates pass.

Phase 0's exact-commit private acceptance receipt remains at
`/Users/owner/.codex/artifacts/identity-governance/phase0/proof-0fc2e215f867/report.json`.
Attention item `btmerr/jamburgr#732` is resolved.

### Phase 0 authority and entry-point inventory

This inventories dispatch classes and existing authority to migrate. It is not
a claim that every route is already mapped to the new permission catalog.
Phase 3 must enumerate individual route/tool/command registrations and fail
admission on any unclassified action. Denied requests with unresolved or
cross-scope identity use a secret-free installation `auth.denied` event; they
must not fabricate successful workspace/project action envelopes.

| Entry point | Sources and symbols | Existing authority to preserve or retire |
| --- | --- | --- |
| Browser and Agent API | `agentos/server.py`: `_GET_ROUTES`, `_POST_ROUTES`, `do_GET`, `do_POST`, `_agent_auth`, `_owner_actor`; `agentos/storage/http_contexts.py`: `RequestContexts`; `agentos/storage/http_authority.py`: `ProjectPrincipals` | Bearer scope/owner flag, configured Tailscale identity, current membership and request actor. Include imperative dispatch outside route tables. |
| GitHub webhook | `agentos/server.py:_post_github_webhook`; `agentos/github_app.py`: `verify_webhook_signature`, `GitHubWebhookReceiver.accept` | HMAC plus delivery identity; runs before ordinary browser identity/CSRF checks. |
| Notification callback | `agentos/server.py:_post_act_capability`; `agentos/storage/action_consume.py`; `agentos/storage/action_capabilities.py` | `/act/` nonce capability plus current membership; separate ingress before ordinary identity/CSRF. |
| CLI service commands | `agentos/cli.py`: `_main`, `build_service` | Direct service calls for approval, execution, retry, cancellation and planning. HTTP middleware cannot protect these alone. |
| Host credential administration | `agentos/storage/cli_principals.py:open_principals`; `agentos/storage/bearer.py:CredentialAdmin` | Administrative DSN, host configuration, owner marking, rotation and revocation. Keep installation authority separate from workspace roles. |
| MCP | `agentos/mcp.py`: `handle`, `call_tool`, `_request_for` | Tool registry and `AGENTOS_AGENT_TOKEN` forwarding into Agent API. |
| Native and device registration | `apps/ios/AgentOS/API/APIClient.swift`; `apps/ios/AgentOS/Push/PushRegistration.swift`; `agentos/server.py:_post_push_devices` | Stored bearer, device/account association and notification callbacks. |
| Worker startup and recovery | `agentos/worker.py`; `agentos/storage/worker_projects.py`; `agentos/storage/dispatch_worker.py` | Host/project selection, worker leases, startup canaries, reconciliation, queued dispatch and retries. |
| Timers and background work | `agentos/server.py:Driver.run`; `agentos/storage/notification_schedules.py` | Scheduled cleanup, canaries, GitHub deferrals and notification delivery without an active request. |
| Brain and delegation | `agentos/brain_driver.py`; `agentos/brain.py`; `agentos/brain_delegation.py`; `agentos/brain_trust.py` | Brain actor, owner-channel inference, goal grants and recorded approvals. Retire local-part person matching. |
| Local and remote execution | `agentos/runner/executor.py:LocalExecutor.launch`; `agentos/runner/remote.py:SSHTransport` and `main` | Host SSH authority, remote command ingress, containment profile and launch request. |
| Durable effects | `agentos/workflow_effects.py:WorkflowEffectDriver`; `agentos/service.py:_execute_workflow_effect`; `agentos/storage/effect_queue.py`; `agentos/storage/effects.py` | Intent, workflow version, claim token, lease and replay/reconciliation state. |
| External delivery and notifications | `agentos/storage/delivery_execution.py`; `agentos/storage/delivery_merge.py`; `agentos/merge_grant.py`; `agentos/storage/notification_delivery.py`; `agentos/access_broker.py` | File-backed merge grants, provider credentials, decision bindings, notification attempts and broker grants. |
| Landing, deployment and recovery | `tools/operator.py:land`; `agentos/deploy.py:deploy_once`; `agentos/cli.py` deploy/restore branches | Host authority, landing lock, release gates, service credentials and restore operations. |

### Phase 1 persistence checkpoint

Implementation is isolated in
`/Users/owner/.codex/worktrees/agent-os-identity-recovery-integration-20260930`,
branch `codex/identity-recovery-integration`. This integrates PR #1171 onto current
main after the landing tool reported a progress-record conflict. The earlier
worktree and commits remain intact. The opt-in extension
adds accounts, credentials, sessions, challenges, typed principals, groups,
immutable role versions and an installation security journal. The host bootstrap
adapter stages enrollment and records service-attributed mutations. Runtime
connections cannot read credential or administration tables.

Recovery now replays committed authority changes and compares every current
row. It verifies schema, table/column permissions, security-function ownership,
and workspace references. Private credential values remain commitments in
immutable history; mutable profile text is outside authority verification.
An explicitly supplied installation head can establish freshness relative to
that head. Without one, freshness remains unknown. The unpublished v1 extension
is refused rather than silently promoted to stronger v2 guarantees.

Disposable dump/restore proof covers restored passkeys and recovery codes,
repeated restoration, concurrent fencing, legacy bearer history, rollback,
pending effects, and projects with no active writer. Recovery suspends accounts,
rotates the generation, revokes all five credential classes, fences legacy
bearers and core work, and verifies runtime denial. Projects lacking a writer
context are reported as incomplete while the installation barrier stays closed.
External effects still require reconciliation. Restore never starts workers or
authorizes activation.

The focused seven-module storage, backup, recovery, architecture and structure
proof passed 138 tests using `tools/operator.py prove` with real exit status zero.
Both adversarial reviewers approved their corrected scopes. Their findings
produced regressions for concurrent report consistency, repeat restoration,
missing writer contexts, column privileges and function ownership. The persistence
and recovery changes landed at `21fc481a674d704925f3570b4e567fd21d4eceb0` after
the impacted nine-module local landing gate passed. Listed deploy-context proofs
are separate from that local gate and are not claimed here as executed.

Four independently authored real-PostgreSQL acceptance groups passed on that
exact commit, including dump/restore, credential fencing, privilege mutations,
replay mismatches and explicit freshness. The suite and SHA-bound report are in
`/Users/owner/.codex/artifacts/identity-governance/phase1/`. That direct database
run is not a registered protected receipt. The existing public JSON probe now
also exposes production storage projection, transition replay and event
validation for the separate private-oracle protected checks. Inspect the report's
candidate and verdict before reusing proof. Production installation remains
disabled.

### Phase 2 authentication adapter checkpoint

Work is isolated in
`/Users/owner/.codex/worktrees/agent-os-passkey-adapter-20260930`, branch
`codex/identity-passkey-adapter`, initialized from main `6aca8202` before edits.
The candidate adds a lazy, exactly pinned Duo Labs `webauthn==3.0.1` protocol
adapter and staged PostgreSQL authentication services. No public login route or
ordinary startup path constructs these services. They return authentication
facts; workspace authorization and production admission remain separate gates.

Implemented: first-account host staging, real user-verifying discoverable
passkey registration, login, recent-authentication-bound credential addition,
opaque web sessions, inactivity/absolute expiry, logout, passkey revocation,
single-use recovery codes, and restricted five-minute recovery sessions.
Recovery replacement revokes old passkeys, codes, sessions and challenges.
Signature verification precedes counter-risk classification. Suspicious counts
record a denial and require recovery or additional proof; zero/zero remains valid.

An explicit v2-to-v3 migration adds settings, session-evidence and bounded rate
buckets. It retains old row projections and journal bytes. Authentication audit
records distinguish the recording service, proven account, subject and unresolved
attempt. Denials and rate reservations commit independently of failed issuance;
credential/session issuance and its audit remain atomic. Restore still revokes
credentials, blocks runtime and never activates workers.

Both adversarial reviewers approved corrected code scopes. Their new regressions
cover stale enrollment authorization at final commit, denied starts whose audit
would otherwise roll back, and a concurrent restore during schema upgrade.
Real cryptographic and disposable PostgreSQL tests additionally cover challenge
and recovery races, old-key rejection, account suspension, audit rollback,
privacy, legacy recovery, and an actual v3 dump/restore. The eight-module focused run passed 111 tests through `tools/operator.py prove`
with real exit status zero. Exact-commit private acceptance artifacts are retained under
`/Users/owner/.codex/artifacts/identity-governance/phase2/`; inspect their actual
candidate/verdict before claiming a completed landing.

Dependency handling: the reviewed-mission route was attempted with a bounded
spec. Admission first required the structure-baseline path; after correction,
submission failed with connection closure and PostgreSQL statement timeout.
No matching mission appeared in the checked mission lists and no run was started.
The current AGENTS direct-work exception for security boundaries and wedged gates
is used for guarded operator landing with independent review and protected
acceptance. No mission-service setting or policy was changed. There were zero
additional human touches. Five packages were added to the dedicated test interpreter: the pinned
optional package and four dependencies. The same versions were added to the
verification runner's existing attested Python user-site; no resolver or sandbox
policy was changed. Existing dependencies were not upgraded. Production schema installation and login remain disabled.

The authentication adapters landed at `3e4d7bc69ebf4cedb1e3da1b0f276399230a59af`.
The unchanged independent database suite and 12-case registered protected suite
both passed on that composed commit. The protected receipt confirms read-only
candidate execution, unchanged Git state, Seatbelt containment and a private
oracle outside the allowed read paths.

A packaging follow-up in
`/Users/owner/.codex/worktrees/agent-os-passkey-packaging-20260930`, branch
`codex/identity-auth-gate-dependency`, pins the same optional dependency in the
Linux gate image. Its image checks also found `test_execution_admission` missing
from main's canonical test registry; the existing test is now included once.
The landing gate then encountered another newly landed, unregistered module,
`test_runtime_resources`; it is also included in the existing lane. Integration
is in `/Users/owner/.codex/worktrees/agent-os-passkey-packaging-integration-20260930`,
branch `codex/identity-auth-gate-integration`. No test assertion, runtime policy
or production login gate was weakened. Actual Linux image execution could not
start because the existing Docker container storage is full; no unrelated image,
container, cache or service was removed or restarted. Mac proof remains separate
from that unavailable Linux observation.

### Owner enrollment and browser access checkpoint

The owner-enrollment candidate is in
`/Users/owner/.codex/worktrees/agent-os-owner-enrollment-20260930`, branch
`codex/identity-owner-enrollment`, based on `7b8dc2e4`.
It implements explicit `auth init` and `auth recover` host commands, durable
private signing material, separately exported recovery/signing backups, a
signed installation-head checkpoint, v4 owner state, and ten-minute one-use
owner links that create five-minute browser ceremonies. Host recovery rotates
the offline proof, revokes credentials, and leaves the replacement account
and installation blocked pending reconciliation; it does not reopen product
access or issue a normal session.

The HTTP gateway is optional and disabled by default. It runs outside native
project-context dispatch on exact routes only, using a dedicated non-owner
PostgreSQL role with no workspace privileges. The role ceiling and memberships
are verified both at admission and in v4 recovery metadata. Sessions now enforce
that their backing credential belongs to the account. The gateway requires
actual TLS or explicit host-configured loopback HTTPS proxy trust, fixed origin,
Secure/HttpOnly/Strict host cookies, and browser-bound CSRF proof. It never maps
an auth cookie into the legacy owner or a project context.

The current fixture proofs passed 36 focused backend/CLI/HTTPS tests and a real
headless Chromium flow using only a virtual authenticator and disposable native
PostgreSQL. Screenshots cover desktop/mobile enrollment, recovery codes, ready
state and recovery failure under
`/Users/owner/.codex/artifacts/identity-governance/owner-enrollment/browser-third/`.
This is worktree evidence, not exact-commit or deployed proof. The browser test
used a fresh profile and pinned only its generated local TLS certificate; no
real passkey, user browser profile or system trust store changed.

Both adversarial reviewers approved the bounded owner-recovery and HTTP role
boundaries. Role membership, flags and direct ACL expansion reject admission.
Real CLI recovery/current-kit resume and v4 native dump/restore tests pass; the
restore preserves portable catalog commitments and leaves old credentials
fenced. The host backup inventory now includes private online auth material.
New modules, tests and browser proof are registered with the release gates.

Focused identity, CLI, HTTPS, host-backup and restore behavior passes. The server
integration stays within existing complexity ceilings. Native-proof mappings,
architecture coverage and the structure ratchet pass after binding the new
modules to the real v4 restore/recovery test. Evidence logs are
`/tmp/owner-final-focused.log`, `/tmp/owner-gate-fixes.log`, and the final
`/tmp/owner-final-registry.log`; earlier failures in the first two logs were
corrected and rerun. The restore test performs offline owner recovery and
current-kit resume on the restored database, preserves the signer, and confirms
the source installation remains active.

Source candidate `90f202ff8e9154c26c887f0b29afc079dcdb85df` passed real
Chromium enrollment/login/recovery and second-passkey preservation, five
independent PostgreSQL/HTTPS groups, and eleven protected signature/CSRF cases.
The protected receipt is valid and records unchanged candidate/Git state.
Reports are under `owner-enrollment/browser-90f202ff/`,
`owner-enrollment/backend-report-90f202ff.json`,
`owner-enrollment/protected-proof-90f202ff8e91/`, and
`owner-add-passkey-90f202ff/` within the identity-governance artifact root.

Landing waited behind PR #1180, then reported a docs-only composition conflict.
The integration candidate is in
`/Users/owner/.codex/worktrees/agent-os-owner-integration-20260930`, branch
`codex/identity-owner-integration`, based on `fedf818b4`. It preserves both the
new Linux core operations section and the owner-passkey section. The source
worktree remains untouched. Rebind focused and exact-candidate acceptance to
this integration commit, then land through the normal serialized gate. Existing Docker storage exhaustion is not repaired
or bypassed by this work. No production initialization or enrollment ran.

Still required before Phase 2 is complete: governed invitations, credential
management settings, CLI device authorization, native PKCE callback and rotating
refresh credentials, and two-human cross-workspace surface proof. Continue the remaining authorization, approval, audit, worker and
migration phases before enabling multi-user entry. Phase 9 remains optional.

## Findings resolved in this revision

These are plan defects and implementation requirements, not claims that the
proposed controls already exist.

| Finding | Failure in the original plan | Required correction |
| --- | --- | --- |
| R1 — Release order | Login invites users before full authorization; core cutover follows vendor work. | Develop behind a gate; finish core cutover in Phase 8; make Phase 9 optional. |
| R2 — Identity and recovery | Multiple accounts can appear to be independent people; a recovery operator can take over another user's authority. | Canonical person links, constrained recovery, separate account and workspace authority. |
| R3 — Escalation | A role editor can assign built-in privileges or manufacture its own reviewers. | Explicit grant authority, approval under the old policy, no self-authorization through membership changes. |
| R4 — Approval lifetime | A satisfied request can resume after revocation, target drift, or stale authentication. | Recheck at effect dispatch; immutable command and version binding; explicit execution deadline. |
| R5 — Audit scope | A workspace journal cannot safely record unresolved login attempts or deployment-wide account changes. | Separate installation security journal with restricted access and linked workspace events. |
| R6 — Cryptographic claims | A first checkpoint cannot prove a later export is complete; a signer can attest false actors. | Explicit trusted checkpoint inputs and separate integrity, completeness, attribution, and freshness verdicts. |
| R7 — Audit availability | Disk exhaustion or signing failure blocks the same actions needed to recover; verification audits itself recursively. | Bounded inputs, storage admission, reserved incident capacity, and a narrow host recovery path. |
| R8 — Migration | Removing legacy login does not define schema rollback, authority restore, or queued-work fencing. | Rehearsed migration, compatible safe rollback, restored credentials fenced, no legacy reopening. |
| R9 — Worker isolation | Recording shell launches alone does not establish visibility into child file/network access. | Broker enforcement and containment proof; explicitly report unsupported runtime coverage. |
| R10 — Evidence export | Evidence digests alone cannot verify evidence bytes or establish full history. | Complete and scoped export modes with explicit proof limits and independently supplied trust anchors. |

## Existing implementation to preserve

The review checked code, not production behavior. The native PostgreSQL path
already has explicit provider/subject links, transaction-local workspace scope,
current membership checks, credential hashes and expiry, revocation, rotation,
restore fencing, and notification-action membership checks. Extend these rather
than build a parallel authorization store.

- Identity and membership: `agentos/storage/schema.py`,
  `agentos/storage/identity.py`, `agentos/storage/database.py`.
- Request binding and bearer lifecycle: `agentos/storage/http_contexts.py`,
  `agentos/storage/http_selection.py`, `agentos/storage/http_authority.py`,
  `agentos/storage/bearer.py`, `agentos/storage/action_schema.py`.
- Ordered audit source: `agentos/storage/journal.py`,
  `agentos/storage/catalog.py`.
- Migration hazards: `agentos/brain_delegation.py:same_person` currently compares
  identity-string local parts; `owner_channel_for` uses a device owner flag.
  `agentos/merge_grant.py` uses a file-backed grant with string attribution.
  All need explicit migration coverage before multi-user enforcement.
- Reconcile stale residual-risk text in `docs/SECURITY_THREAT_MODEL.md`
  against the native credential implementation during implementation.

## Delivery dependencies and first usable release

Phases describe implementation order, not permission to expose partial controls.
The first non-owner production invitation is blocked until Phases 0–8 pass.
Phase 2's two-user proofs run on disposable fixtures while deployed operation
remains in the existing private-owner mode. Phase 4 collaboration stays behind
the same gate until authorization, approvals, delegation, audit proof, and
recovery are enforced. No new user reaches a route still protected only by
legacy owner assumptions.

Phase 8 is the complete self-hosted release. Phase 9 is an optional extension.
No identity vendor, new company account, external witness, or paid service is
required for the self-hosted release. An owner may save public checkpoints on an
already controlled independent device at no vendor cost.

Each phase ends with an implementation record containing changed contracts,
migration version, affected paths, negative-path evidence, and remaining gates.
Split executable work into bounded changes after inspecting current code; this
plan is not itself a mission specification or a grant.

## Phased Implementation

### Phase 0 — Freeze contracts and protect the migration

- Add versioned contracts for principals, permissions, authorization results, approval requirements, audit events, and signed checkpoints.
- Define one `authorize(subject, action, resource, context)` interface. All new enforcement calls this interface; no route creates private permission logic.
- Define “mediated action” as every authenticated request, authorization result, sensitive read, tool call, shell command, file/network/secret operation mediated by Agent OS, approval, policy change, and external effect.
- Classify actions as low, medium, high, or critical. Store the action catalog as closed, versioned authority.
- Add release protections for auth, authorization, policy, approval, journal, signing, session, and migration files. These changes always use the guarded lane, independent review, negative-path tests, and protected acceptance.
- Add feature states `legacy`, `shadow`, and `enforced` for authentication and authorization. These are migration controls, not permanent bypasses. The mode is installation-owned, audited, and unavailable to tenant administrators or request parameters.
- Freeze an action-to-capability matrix with scope, allowed principal kinds, risk floor, approval requirements, step-up, audit class, and break-glass eligibility. Cover HTTP, CLI, MCP, push, timers, Brain, workers, and host administration; route coverage alone is insufficient.
- Fix policy precedence: non-overridable safety and isolation rules, then installation minimums, workspace restrictions, and project restrictions. Lower scopes may tighten rules. Unknown or conflicting requirements deny. Version every policy input.
- Inventory legacy bearers, owner-channel inference, merge grants, background credentials, and request paths before defining their replacement. Use a documented module mapping from `agentos/architecture_modules.json`.

Exit criteria:

- Contracts validate independently.
- Unknown actions, permissions, principal kinds, policy fields, and event versions fail closed.
- No user-visible authentication behavior changes yet.

### Phase 1 — Generalize identity and create the audit spine

Extend the current PostgreSQL model without rewriting existing history.

- Add deployment-wide `auth_accounts`. An account is a login identity and can link to a separate principal in each workspace.
- Extend principals with `kind = human | service | agent_workload`. Human principals link to existing people; services and workloads do not pretend to be people. The current non-null `person_id` schema needs an explicit migration and kind-dependent constraints. Do not relabel historical machine entries as humans.
- Keep one canonical person ID per workspace across that person's accounts, credentials, and provider subjects. A uniqueness constraint prevents duplicate links; verified linking or merging is a governed identity change that invalidates affected pending approvals. Never match people by email local part or display name.
- Passkeys prove credential possession and user verification, not distinct natural people. Owner enrollment records the asserted person link and its assurance. Two secretly colluding or duplicate enrollments cannot be detected cryptographically; exports must disclose this limit.
- Add account-to-workspace-principal links, account status, invitations, passkey credentials, recovery codes, sessions, authentication challenges, and session revocations.
- Add workspace groups, group membership, role definitions, role bindings, and immutable role-definition versions.
- Preserve `provider + subject` identity binding. Email is profile data, never identity authority.
- Add the canonical audit event stream to the existing workspace journal. Each event contains workspace sequence, actor principal and kind, on-behalf-of chain, session/request/trace IDs, action, target, authorization result, policy digest, approval references, before/after digests, outcome, and sensitivity metadata.
- Record identity, role, group, policy, and audit administration changes in the same transaction as the state change. Supply the authenticated administrator as actor; preserve the actual recorder separately.
- Add an installation security journal for global accounts, credentials, login/recovery, bootstrap, and requests with no authorized workspace. Unknown actors remain unresolved and carry a server request ID; never invent a workspace membership to log a denial. Workspace logs receive only authorized, privacy-safe references.
- Installation account administration is separate from workspace administration. A workspace owner can revoke that workspace's memberships and sessions, but cannot take over an account, read other workspace memberships, or reset global credentials.
- Account-global changes and required workspace revocation markers commit atomically, or use an account authorization version checked synchronously before any access while projections catch up. A journal failure rolls back the authority mutation.
- Store secrets and raw session material only in mutable credential tables. Audit events contain fingerprints or content digests, never tokens or secret values.
- Keep old journal and graph records unchanged. Mark their assurance as legacy when exported.

Exit criteria:

- One account can hold different principals and roles in several workspaces.
- Cross-workspace foreign keys and row-level-security tests fail closed.
- Every identity administration mutation has an actor-bound journal event.
- Existing single-owner operation remains functional under `legacy`.

### Phase 2 — Self-hosted passkey login on every surface

Use `py_webauthn` for server-side WebAuthn verification. Do not implement WebAuthn cryptography directly.

Bootstrap and enrollment:

- Add `agentos auth init --origin <https-origin> --rp-id <domain>`. It stages the first owner, a ten-minute single-use bootstrap enrollment link, the local audit signing identity, and an offline recovery kit. It runs only through authenticated host administration on an uninitialized installation; atomic enrollment closes bootstrap permanently. Host access alone must not make a public HTTP bootstrap endpoint authoritative.
- Fix the HTTPS origin and relying-party ID before enrollment. Production rejects Host-header-derived configuration and untrusted forwarded identity headers. Later domain changes require a migration with re-enrollment and recovery proof.
- The kit contains recovery material and pinned public audit identity/checkpoints in clearly separate sections. It must not expose the online signing private key. Store a protected backup of required signing and evidence-encryption keys separately; prove recovery without silently minting a replacement identity.
- Add owner-only invitation creation in the CLI and web UI. Invitations are workspace-bound, proposed-role-bound, single-use, stored hashed, and expire after 24 hours. Privileged invitations require the same pre-change approval as granting that role. Recheck issuer authority, policy, and requested roles at atomic redemption.
- Possession of an invitation is the enrollment authority, not proof of an email identity. Owners deliver it through a trusted existing channel and record the intended person. Secret tokens are posted to exchange endpoints, never path/query parameters in server logs or referers. Use fragment-to-POST exchange, no third-party assets, no-referrer and no-store responses; generic errors prevent account enumeration.
- Enrollment registers a user-verifying discoverable passkey and issues ten single-use recovery codes. Recovery codes are high-entropy and stored with `scrypt`.
- Users may add multiple passkeys after fresh passkey verification.
- Recovery codes create a short-lived recovery-only session, consumed atomically, with no project access or approval power. Enrolling a new passkey revokes prior sessions and pending authentication challenges. Recovery revokes affected pending approvals and descendant delegations and cannot revive prior step-up.
- Account-compromise recovery fences prior passkeys, device credentials, and refresh families before activating replacements. Retaining a separately known-safe passkey requires fresh proof of that credential. Routine addition of a passkey is a separate ceremony and does not use the recovery bypass.
- Owner-assisted recovery can re-invite a person into that owner's workspace after governed membership revocation; it cannot reset a deployment-wide account. Global account recovery requires that account's recovery proof or the controlled installation recovery procedure. Record a new link explicitly if the old account cannot be recovered.
- Keep a second passkey or offline kit for loss of the sole owner's authenticator. Test last-owner lockout and concurrent recovery. Recovery never silently grants independent approval capability.
- Installation recovery requires both authenticated host access and the offline recovery secret. Keep its verifier outside tenant control. Consume and rotate it atomically, record an installation incident, fence existing authority, and enroll a new passkey before normal access. Store the replacement kit offline under the installation owner's custody. Bootstrap/recovery are explicit restricted protocols, not ordinary critical actions waiting on an impossible first quorum; no workspace data access or normal work runs inside them.

Sessions:

- Web uses opaque server sessions in `Secure`, `HttpOnly`, `SameSite=Strict` cookies. Sessions have a one-hour inactivity timeout and 24-hour overall timeout.
- Critical actions require a passkey assertion no older than 15 minutes. High-risk actions require one no older than one hour.
- Login, recovery, credential changes, and failed assertions use PostgreSQL-backed rate limits.
- Logout, recovery, suspension, role removal, and credential revocation invalidate affected sessions immediately.
- CSRF, origin, relying-party ID, challenge expiry, replay, credential binding, and user verification fail closed. Challenges are purpose-, session-, account-, and origin-bound, expire after five minutes, and are atomically single-use.
- Signature counters follow WebAuthn semantics: zero is valid for authenticators without counters. Non-increasing nonzero counters trigger a recorded risk decision and recovery or additional verification, not a blanket rejection of synced passkeys. Test backup flags and concurrent assertions. See [WebAuthn counter considerations](https://www.w3.org/TR/webauthn-3/#sctn-sign-counter).
- Use a host-only cookie such as `__Host-agentos-session`, `Path=/`, without `Domain`; rotate at authentication and privilege changes. Never place bearer or session secrets in browser storage. Apply CSRF to login, enrollment, recovery, and all cookie-authenticated mutations. Test Strict-cookie behavior in browser and native return flows.

Surface migration:

- Web adds sign-in, invitation enrollment, workspace selection, profile/passkey management, recovery, and session-expired states.
- CLI uses a self-hosted device-authorization flow: `agentos auth login --server <url>` opens the browser, requires a passkey, and returns a short-lived workspace-scoped credential to the CLI. Follow [RFC 8628](https://www.rfc-editor.org/rfc/rfc8628.html): separate device/user codes, explicit server/client/scope confirmation, bounded expiry, polling backoff, and atomic issuance. Headless devices display the verification URL and code; they cannot approve themselves.
- iPhone/iPad use `ASWebAuthenticationSession` with PKCE S256, random state, exact registered redirect/client binding, and a one-time callback code expiring after 60 seconds. Reject code reuse, wrong verifier, cross-client redemption, and changed callbacks. Confirm browser-session behavior in the shipped native configuration. Session secrets are stored in Keychain. The app no longer embeds a permanent owner bearer.
- Native/CLI access credentials expire after at most 15 minutes and reference a revocable server session. Refresh credentials are hashed at rest, rotate on use, detect replay, and cannot extend the one-hour inactivity or 24-hour session maximum. Every API request checks current account and workspace authority; bearer freshness alone is insufficient.
- Browser URLs carry the workspace slug. API and native requests carry an explicit workspace ID that is always checked against account membership.
- Static assets and unauthenticated readiness remain narrowly exempt. All semantic reads and mutations require authentication.

Exit criteria:

- On isolated fixtures, two invited humans can sign in, switch workspaces, and see only authorized projects on web and iOS. Production invitations stay gated until Phase 8.
- CLI actions identify the same human account without accepting caller-supplied actor fields.
- Recovery revokes prior sessions and requires a new passkey.
- The legacy Tailscale owner path and permanent iOS owner token are no longer needed for interactive access.

### Phase 3 — RBAC, groups, relationships, and custom roles

Create a closed permission catalog covering:

- Workspace administration.
- Identity, invitation, group, and role management.
- Project creation, membership, reading, and mutation.
- Work creation, editing, commenting, assignment, and subscription.
- Mission submission, approval, execution, cancellation, and delivery.
- Evidence and audit reading, verification, and export.
- Policy administration.
- Agent delegation.
- Secret use and administration.
- Exception and break-glass use.

Built-in workspace roles:

- Owner.
- Administrator.
- Security administrator.
- Compliance administrator.
- Auditor.
- Member.

Built-in project roles:

- Owner.
- Maintainer.
- Contributor.
- Reviewer.
- Viewer.

Authorization behavior:

- Roles grant permissions; users receive no direct permission grants.
- Bindings may target an account principal or group at workspace or project scope.
- Resource relationships such as creator, assignee, reviewer, and approver supplement roles.
- Relationships enable only catalogued collaboration actions within current workspace/project membership; assigning oneself to a resource cannot grant security administration or cross-project access.
- Custom roles may contain only permissions from the closed catalog. Reserved permissions for ownership transfer, audit retention/signing administration, and break-glass administration remain built-in only.
- Defining a role does not grant it. Each assignment, invitation, group change, resource reassignment, or custom-role edit requires an explicit grant ceiling for that scope and the pre-change policy's approval. Possessing a permission alone does not permit granting it. A change cannot use powers or approvers it creates to authorize itself.
- Separate access administration, security/compliance approval, audit reading/export, and installation signing/retention administration. Publish exact built-in role mappings before implementation; workspace Owner is not a global bypass. Preserve at least one recoverable workspace owner and require recipient acceptance for ownership transfer.
- Version account, membership, role, group, and policy authority. Cache keys include workspace, project, principal, and relevant versions. Role/group removal invalidates queued authorization decisions and descendant grants, not only the next HTTP request.
- The policy decision returns `allow`, `deny`, `require_approval`, or `require_step_up`, plus stable reason codes, obligations, and an evaluation digest.
- Every semantic read, route, service mutation, job, export, artifact fetch, and external-effect dispatch calls the centralized policy enforcement layer. PostgreSQL row-level security remains independent defense in depth.
- Inventory global configuration, repo registries, signing keys, engine credentials, and merge grants. Workspace roles cannot mutate installation resources or a different tenant's controls. Requests never get a database owner/bypass role. Host administration is separately authenticated and journaled.
- Use composite workspace/resource foreign keys and transaction-local database scope. Namespace blob access, caches, search, jobs, subscriptions, and notification tokens by tenant. Never disclose whether an unauthorized workspace resource exists through status codes, counts, timings, or stable secret-derived digests.
- Sensitive reads, audit exports, permission denials, and attempted cross-workspace access are audited.

Rollout:

- Run the new evaluator in shadow mode against current reader/writer/owner behavior.
- Block enforcement until every mismatch is classified.
- Enforce reads first, then ordinary mutations, then security administration.
- Retain legacy credential scope as an additional upper bound until every entry point has capability enforcement. Removing the shortcut never broadens an existing credential; convert or revoke it explicitly.

Exit criteria:

- A route-coverage test proves every semantic API action maps to a catalog action.
- Removing group membership or revoking a principal takes effect on the next request.
- No custom role can acquire a reserved permission.
- Search, lists, counts, and direct-resource reads return the same authorized set.

### Phase 4 — Shared work and collaboration

Extend existing Work products rather than create a second collaboration store.

- Workspace projects own Work, Builds, evidence, comments, and decisions. The creator does not own shared artifacts personally.
- Add append-only comments, revisions, assignments, mentions, subscriptions, and participant changes.
- Assignments may target a person, group, or agent workload.
- Concurrent edits use expected revision IDs. Conflicts create a visible newer revision or return a conflict; they never overwrite silently.
- Comments and revisions retain actor IDs and on-behalf-of chains.
- Add in-app and existing push notifications for mentions, assignments, approval requests, and decisions. Do not add email.
- Web and iOS expose the same membership, assignment, comment, decision, and permission states.
- No real-time collaborative text editing or presence cursors are included.

Exit criteria:

- Two users can share a project, comment, assign work, and receive decision notifications.
- A removed member loses access at the next server authorization point, including active stream refresh and queued notification delivery. Already delivered data cannot be recalled. Push payloads contain no sensitive work text and require current authorization when opened. Rebind device registrations after account/workspace switching.
- Search, attachments, comments, mentions, exports, and artifact links have the same read policy as their parent work. User content and model output cannot change roles or supply authoritative actor/delegation fields.
- Concurrent revision tests preserve both histories.

### Phase 5 — Policy-driven human approvals

Add immutable, versioned policy bundles with a small declarative schema. Do not embed arbitrary Python or introduce a general-purpose policy runtime.

Every approval request binds:

- Canonical action digest.
- Resource identity and expected version.
- Mission, base commit, candidate head, and evidence digests where applicable.
- Policy version and digest.
- Required approver capabilities and groups.
- Quorum and separation constraints.
- Authentication freshness.
- Expiration.
- Requester, executor, and delegation chain.

Default policy:

- Low-risk reads and collaboration need no approval.
- Medium-risk ordinary project mutations rely on authorization.
- High-risk actions require one human approver distinct from the requester and executor.
- Critical changes to identity, roles, policy, audit configuration, signing keys, secrets, production, destructive operations, automatic-delivery actions, and automatic-delivery authority require two distinct human approvers, both separate from the requester and human executor. At least one must hold the security-approval capability. The permission catalog distinguishes these changes from ordinary reads; routine secret use is separately classified. A standing merge or deployment grant does not exempt an individual critical action from quorum.
- Compute independence over canonical person IDs across accounts and devices. Include initiating people in service/agent delegation chains when excluding requester and executor. One person can satisfy at most one quorum seat even if they hold both security and compliance roles; role diversity is evaluated separately.
- The same closed risk catalog governs all surfaces. A caller cannot lower risk, omit a compliance tag, or bypass review through a different endpoint or an agent.
- Compliance-tagged resources additionally require a compliance approver.
- Agents and service principals can request work but can never satisfy a human requirement.
- High-risk approvals expire after 24 hours. Critical approvals expire after one hour.
- Membership, policy, evidence, resource, commit, or mission drift invalidates satisfaction before execution.

Flow:

- A request needing approval is journaled and returns `202` with an approval request ID. It performs no external effect.
- Decisions are append-only: approve, reject, expire, revoke, supersede, satisfy, execute.
- Persist the immutable command envelope, idempotency key, approval state, satisfaction event, and one outbox record transactionally. Resumption uses that exact envelope, not a rebuilt request or supplied actor. Quorum and terminal-state transitions lock/version the approval aggregate.
- Before dispatch, recheck current requester, executor, delegation, approver membership/capabilities, policy, target, evidence, mission and commit bindings under the same authority-version fence. Approval may remain historical while no longer permitting execution.
- Authentication freshness is checked when voting; each vote then has the stated approval lifetime. For interactive human requests, critical effect dispatch also requires requester step-up within 15 minutes (high-risk within one hour). Bind the assertion to the exact action and its authority scope. If it ages out while queued, pause for step-up.
- For service or workload requests, require current bounded delegation and a named authorized human sponsor's action-bound step-up within the same dispatch window. The sponsor is treated as a requester for separation of duties, not an extra approval vote. Genuinely unattended high/critical work waits for that sponsor and the required independent votes. Routine low/medium automation uses its scoped workload authority. Never borrow an owner's browser session or treat a machine credential as human step-up.
- Dispatch and revocation have a defined serialization point. If revocation commits first, dispatch fails. If an irreversible external action was already dispatched, record that ordering and reconcile its receipt; do not promise recall. Provider idempotency and claim fencing prevent duplicate dispatch where supported; unknown outcomes remain ambiguous.
- A changed precondition supersedes the request and requires a new approval.
- Break-glass requires workspace-owner permission, a new user-verifying passkey assertion bound to the exception digest, a reason, one bounded action/target, and at most one hour to consume it once. It creates immediate alerts and a retrospective decision card due within 24 hours. The scope, bypassed review obligations, actor, and receipt remain visible in exports.
- Break-glass may waive only explicitly listed human quorum obligations. It cannot waive tenant isolation, authentication, audit persistence, containment, exact mission/commit/evidence binding, or protected acceptance. It cannot grant arbitrary future break-glass powers.
- A solo owner's retrospective is labeled self-review, never independent review. An overdue retrospective blocks new exceptions for the same target until reviewed; recovery and revocation remain available through their separately specified path. No automatic renewal or blanket production exception.
- Distinguish workspace break-glass from installation recovery. A workspace owner cannot reset global accounts or signing trust. Host recovery requires the offline kit, explicit operator action, credential fencing, an incident record, and later reconciliation.
- A one-person workspace can perform critical work only through break-glass.

Exit criteria:

- Self-approval, agent approval, reused approval, expired approval, stale-role approval, and target-drift approval all fail.
- Quorum races cannot execute an effect twice.
- Existing mission digest and exact-base checks remain binding.
- Approval UI shows exactly what will happen, why review is required, and which evidence was reviewed.

### Phase 6 — Agent workload identity and complete mediated-action capture

- Mint a fresh agent workload principal and key for each run. Credentials are workspace-, project-, mission-, audience-, and expiry-bound; use at most 15-minute access leases and revalidate parent authority on renewal. Bind remote-worker credentials to that worker's key and audience.
- Every child grant is the intersection of parent scope, current policy, requested resources/actions, and remaining lifetime. Maintain parent links, reject cycles, and bound chain depth. Parent revocation cancels queued descendants and prevents their next brokered action.
- Record the human or service requester and complete delegation chain. Never attribute agent work directly to the human.
- Replace ambient long-lived agent authority with short-lived capability grants.
- Route Agent OS tools, shell launches, repository writes, network egress, secret retrieval, and external effects through audited brokers. Declare supported containment profiles for local macOS and remote/Linux workers. Remove ambient provider, Git, filesystem, and database credentials from workloads.
- A shell launch does not prove that every child file or network action was mediated. Deny bypasses with runtime containment or mark that profile unsupported for the coverage claim. Treat model-generated commands, prompts, retrieved content, and tool output as untrusted data. Missing containment prevents a governed run from starting.
- Before execution, record an intent event and authorization decision. After execution, record result, observed changes, receipts, and errors.
- A failed audit append prevents the mediated action from starting. Hold sensitive responses until the required read event is durable; audit output is allowlisted metadata, not raw secret-bearing commands or stdout.
- A crash after an external effect but before receipt creates `ambiguous`, triggers reconciliation, and never retries blindly.
- A shell command is one mediated action. Record a canonical command template plus secret references, working directory, containment profile, safe output digest, observed file delta, and brokered network events. Secret values never appear in argv audit text. Keep authorized evidence separately encrypted and classified after secret filtering; report omitted/redacted evidence. Do not claim syscall-level coverage.
- Service credentials become scoped, expiring, rotatable principals. Revoke any remaining shared `legacy-agent` credential identified by the migration inventory. Preserve native credential hashing, scope, expiry, and restore fencing already present.
- Add future-compatible delegation and actor claims matching OAuth token-exchange semantics without requiring an OAuth vendor.

Exit criteria:

- Every tool and external-effect adapter proves intent-before-effect and outcome-after-effect.
- No agent can widen its own grant, approve its own action, create membership, or alter policy.
- Audit coverage tests enumerate every registered tool and effect adapter.
- Killing the service at each effect boundary produces either no effect, one recorded receipt, or an explicit ambiguous state.

### Phase 7 — Local cryptographic audit proof and indefinite retention

- Keep the workspace journal as the commit-ordered source.
- Maintain a cumulative append-only Merkle tree per journal. Publish a checkpoint every 1,000 new events or five minutes, whichever comes first; freeze the checkpoint boundary independently of later export logging. Bind format version, installation/workspace, epoch, tree size, root, journal head, previous checkpoint, key ID, and recorded time.
- Specify canonical byte encoding, hash/domain separation, duplicate handling, empty trees, and consistency proof vectors. Use [RFC 9162](https://www.rfc-editor.org/rfc/rfc9162.html) algorithms as the reference construction, not as a claim to operate a certificate-transparency service.
- Sign checkpoints with Ed25519. Store the private key outside PostgreSQL with owner-only filesystem permissions; include key IDs and append-only rotation events.
- Export the public key fingerprint and first checkpoint in the owner recovery kit so an independent verifier can pin the audit identity.
- Store canonical event and checkpoint data as deterministic JSON. Reject ambiguous numbers, duplicate keys, and unsupported schema versions. Store large evidence separately, encrypted, compressed and content-addressed within a tenant namespace; the event contains its digest and classification. Do not expose global deduplication or low-entropy secret hashes across tenants.
- Use allowlisted event fields and secret references before persistence; scanners are defense in depth, not proof that arbitrary output is secret-free. A suspected secret in pre-effect input blocks dispatch with a safe error event. A secret discovered after execution quarantines output and records the effect as observed/ambiguous; it cannot undo the action or erase the receipt.
- Retain admitted audit events, checkpoints, and referenced evidence indefinitely. Set versioned request/event/evidence size limits, per-actor and tenant admission rates, storage forecasts, and a protected recovery reserve. Pause new effects before the reserve is threatened; never evict accepted history. Reject oversized evidence before execution. These are admission controls, not retention shortening.
- Unauthenticated request floods use bounded, secret-free ingress records and explicit aggregate throttle/drop counters outside tenant logs. Requests rejected before semantic admission do not carry authenticated actor claims. Never call sampled or dropped ingress attempts a complete per-request audit.
- Archive workspaces instead of deleting them. Profile erasure replaces display data while immutable events retain pseudonymous actor IDs.
- Add `agentos audit export` producing a deterministic ZIP for a fixed journal range and snapshot, with manifest, events JSONL, checkpoints, inclusion/consistency proofs, public keys, policy versions, approvals, identity/membership history, and authorized evidence bytes plus digests. Export authorization is rechecked at delivery.
- A complete workspace export requires workspace audit authority. A project-scoped/redacted export contains only authorized events and proofs, commits its selected range and omissions, and never claims complete workspace continuity. Missing or withheld evidence yields an explicit incomplete-evidence verdict.
- Treat exports as untrusted input: the verifier bounds entry counts, decompressed sizes, nesting and proof work; rejects traversal, symlinks, duplicate filenames and unsupported schemas; and never executes embedded content. Verification needs no network fetch of evidence URLs.
- Audit the export request, freeze the signed snapshot, then record export completion as a later event. Reproducing the same frozen snapshot yields the same archive; creating a new export adds new audit events.
- Add `agentos audit verify <export> --trust <pinned-identity> --checkpoint <trusted-checkpoint>` as a standalone verifier requiring no Agent OS database or running service. Trust inputs must come from the operator or an independent device, not the untrusted ZIP alone. Verify journal continuity, Merkle proofs, signatures, key rotation, policy/approval bindings, receipt commitments, and included evidence bytes.
- Report separate verdicts for cryptographic integrity, completeness through the supplied checkpoint, available evidence, recorded authorization consistency, and freshness. A public key plus the first checkpoint cannot detect a later valid-prefix truncation. Tests must include that attack and return freshness/completeness unknown without a later trusted checkpoint.
- A compromised signer or host can record false actors and construct future false events. An offline verifier detects alteration of committed attribution, not the real-world truth of a signed assertion or effects it never observed. Local-only proof does not establish independent non-equivocation or protect against a compromised host deleting the entire log.
- Owners save updated public checkpoints to an independently controlled device and retain the latest trusted tree size/head. Key rotation links old/new keys and checkpoints; lost or compromised keys require a declared trust discontinuity and independent re-pinning, never a silently clean verification.
- Audit service-mediated audit access, export, verification, key rotation, and recovery once per request. Internal audit appends and checkpointing do not recursively generate read events. An offline verifier is read-only and emits a local report; it cannot guarantee its invocation was recorded by the offline service.

Exit criteria:

- Detect mutation, insertion, deletion, reordering, attribution-field alteration, replaced policy, evidence mismatch, and signing-key substitution relative to trusted inputs. Detect prefix truncation only when it conflicts with a supplied later trusted checkpoint; report unverifiable origin/freshness honestly.
- A complete export verifies on a separate machine using the pinned public identity and an independently retained checkpoint, without contacting Agent OS. Test scoped exports separately.
- No product copy uses “tamper-proof.” The supported claim is “tamper-evident and independently verifiable from an exported checkpoint.”
- Scope that claim to recorded history through a trusted checkpoint. It does not mean independently witnessed completeness, non-repudiation by a human, or proof against a compromised host/signing key.
- Audit append/storage failure immediately blocks new effects and sensitive responses. Checkpoint publication has a ten-minute maximum lag; expose degraded status after the five-minute target and block normal semantic actions at the maximum. Known key compromise or signing failure blocks immediately. Alerts must have a path that does not depend on the failed tenant journal.
- Keep a narrow authenticated host recovery path for diagnostics, export of existing evidence, stopping workers, revoking credentials, and restoring storage/signing service. It cannot run normal workloads or delete history. Write incidents to the reserved local recovery log and reconcile them before reopening. If even that record cannot persist, allow only stopping execution and offline inspection; no successful audited-operation claim.
- Rehearse full-disk, slow-signer, unavailable-key, poisoned-output, and log-flood cases. Verify no accidental fail-open and no need to enable legacy login to recover.

### Phase 8 — Migration, enforcement, and removal of legacy paths

- Migrate the existing owner into an auth account linked to the current workspace principal.
- Convert named automation bearers into scoped service principals with explicit project bindings and expiry.
- Enroll web, CLI, and iOS sessions before enforcing the new login path.
- Run authentication and authorization in shadow mode and produce bounded mismatch reports against the existing private-owner workflow. Shadow denies never override legacy authority and shadow permits never authorize an action. Review every mismatch before enforcement.
- Rehearse expand/backfill/validate/enforce/contract migrations against disposable representative databases. Classify existing actors as verified human, service, or unresolved without inventing history. Global-account and workspace links require explicit evidence; reject ambiguous mappings.
- Before cutover, fence in-flight jobs and effects and identify unresolved provider outcomes. Drain or reconcile them, then resume only after current identity and approval checks. Copy file-backed merge grants into governed records only with an explicit current grantor, scope and approval; old attribution strings confer no authority.
- Enforce authentication, then read authorization, then mutation authorization, then approvals.
- Revoke the permanent iOS token, `legacy-agent`, loopback-owner inference, and Tailscale identity as authorization. Tailscale may remain a network transport only.
- Remove legacy code only after current web, CLI, MCP, iOS, push actions, and recovery paths pass.
- Perform full workspace and installation-journal exports and independent verification before and after cutover. Legacy records retain their actual lower assurance and never gain fabricated historical approvals.
- Produce a compatibility matrix for schema, server, workers, CLI/MCP, native client, push, and recovery versions. Each enforcement stage has an operator command, admission stop condition, measured fixture result, and rollback procedure.
- After multi-user admission, rollback may select only a compatible build that still enforces identity and authorization. If none exists, keep admission closed and repair forward. Never roll back to shared-owner credentials or drop security columns.
- Restore rehearsals fence all sessions, refresh families, invitations, recovery challenges, workload grants, queued approvals, and old worker leases using a new authorization epoch. Reconcile external effects and compare recovered journal heads with independently saved checkpoints before reopening. A database backup alone is not a proof of current revocation or current audit history.
- Verify live behavior on web and real/simulated iPhone: login, workspace switching, collaboration, denial, approval, break-glass, session revocation, audit export, and recovery.

Completion criteria:

- Every shipped surface uses individual identity.
- Every semantic action produces an actor-bound authorization and audit record.
- High- and critical-risk actions enforce the default quorum rules.
- Agents have separate workload identities and delegation chains.
- Cross-workspace access fails at the application and database layers.
- Legacy shared interactive credentials and owner inference are gone.
- A third party can verify a complete audit export against independently provided trust anchors without trusting the running Agent OS service. The result states the local-host trust limit.

### Phase 9 — External identity, provisioning, and independent witnesses

This phase begins only when a real customer, company, or compliance need justifies the operational cost.

Identity integration:

- Add a generic OIDC adapter with discovery, authorization code plus PKCE, issuer/audience/nonce validation, account linking, and step-up claim mapping.
- Add an inbound SCIM 2.0 service for users and groups. Provisioning changes still flow through Agent OS identity administration and audit transactions.
- Add SAML only through an identity broker. Do not implement SAML parsing directly.
- Keep local passkeys as a supported authentication and break-glass method.
- Receive deprovisioning and session-risk signals when the chosen provider supports them.
- Managed providers such as WorkOS may be added behind these interfaces later; no core policy, approval, or audit decision depends on them.

Audit witnesses:

- Add an `AuditWitness.publish(checkpoint) -> receipt` interface.
- Ship customer-configured adapters for S3 Object Lock, Google Bucket Lock, and a generic HTTPS/SCITT-compatible witness.
- Put the witness in a separate account or customer-controlled environment from Agent OS.
- Store witness receipts in the journal and include them in exports.
- Add SIEM export with redacted, stable event schemas. SIEM delivery is a projection, not the authoritative ledger.

Enterprise controls:

- Add configurable retention only as an explicit later policy. The existing indefinite records are never shortened retroactively.
- Add legal holds, data residency selection, customer-managed signing keys, access-review reports, and periodic entitlement certification.
- Publish control mappings to NIST and applicable regulatory requirements. Do not claim certification without an external assessment.

Exit criteria:

- Removing a user through SCIM revokes all sessions and access without deleting audit history.
- An exported checkpoint can be verified against a separately administered witness receipt.
- Identity-provider outage does not let sessions exceed their configured lifetime or bypass local authorization.

## Public Interfaces and Types

New principal-facing endpoints:

- `/api/auth/invitations/options` and `/verify` (secret token in a protected POST body)
- `/api/auth/login/options` and `/verify`
- `/api/auth/logout`, `/session`, `/recovery`
- `/api/v1/me`, `/workspaces`, `/sessions`, `/credentials`
- `/api/v1/groups`, `/roles`, `/role-bindings`
- `/api/v1/approvals` and `/approvals/{id}/decisions`
- `/api/v1/policies` and immutable policy versions
- `/api/v1/audit/events`, `/checkpoints`, `/exports`
- `/api/v1/service-principals` and `/delegations`

Behavioral API rules:

- Unauthenticated requests return `401`.
- Authenticated but disallowed requests return `403 authorization.denied` with a stable reason code. Resource lookups outside the caller's visible scope use a uniform not-found response, including lists and direct links, so the API does not reveal existence.
- Requests requiring step-up return `403 authentication.step_up_required`.
- Requests requiring approval return `202` with the immutable approval request reference.
- Caller-supplied actor, workspace membership, role, approval, or delegation claims are ignored.
- All mutations retain existing idempotency requirements. Keys bind workspace, principal, action, canonical request digest and target; replay with a changed body fails. Concurrent clients cannot duplicate approval or effect creation.
- Requests satisfying authentication and approval obligations still recheck authorization. `require_step_up` does not suppress a required approval, and `require_approval` does not grant the caller missing capabilities.
- Account selection and workspace selection do not silently reuse a global current-project value. Each request carries an authorized resource context; long-lived streams and workers revalidate it.
- Existing domain routes remain stable; authentication and authorization are added as shared middleware.

Core types:

- `AuthAccount`, `PasskeyCredential`, `RecoveryCode`, `Session`, `Invitation`.
- `Principal`, `AccountPrincipalLink`, `Group`, `RoleDefinition`, `RoleBinding`.
- `Permission`, `ActionDescriptor`, `AuthorizationDecision`.
- `PolicyBundle`, `PolicyVersion`, `ApprovalRequest`, `ApprovalRequirement`, `ApprovalDecision`.
- `DelegationGrant`, `WorkloadIdentity`.
- `AuditEvent`, `AuditCheckpoint`, `WitnessReceipt`, `AuditExportManifest`.

## Test and Verification Plan

- Authentication: WebAuthn origin/RP mismatch, challenge replay, expired/stolen/raced invite, valid zero counter, suspicious nonzero counter, missing user verification, recovery reuse, session fixation, CSRF, rate limiting, refresh replay, PKCE/callback substitution, credential revocation, and concurrent login.
- Authorization: complete route coverage, cross-workspace and cross-project denial, stale membership, custom-role reserved permissions, group removal, list/search leakage, and database row-level-security bypass attempts.
- Approval: self-approval, agent approval, quorum diversity, stale policy, changed target, expired authentication, reused approvals, concurrent final approval, break-glass, and retrospective review.
- Agent identity: delegation scope, token audience/expiry, principal separation, tool registry coverage, broker bypass attempts, and ambiguous-effect recovery.
- Audit: payload and metadata tampering, event deletion/insertion/reordering, truncation, key rotation, redaction failures, checkpoint lag, evidence mismatch, export reproducibility, and independent verification.
- Migration: current PostgreSQL data, owner principal, named bearers, graph chains, journal heads, iOS state, CLI state, and rollback from every enforcement stage.
- Product surfaces: responsive browser proof, compact web, iPhone and iPad simulator proof, accessibility text sizes, expired-session recovery, permission errors, approval inboxes, and offline/degraded states.
- Release: focused behavioral suites for each change, `git diff --check`, required protected acceptance, independent security review, and the existing deployment gate. Run Python unittest lanes through `tools/operator.py prove` after confirming disposable fixtures. Do not run full discovery as a substitute for selecting affected checks.
- The current task revises documentation only. Future implementation must include screenshots and interaction/error proof from the tested web/native build, deployed commit ancestry, and live endpoint verification before any live-completion claim. No production fault injection or credential changes are authorized by this plan.
- Security sign-off requires attack cases R1–R10 and the matrix below to pass; a schema-only or route-only test is insufficient.

### Required adversarial acceptance matrix

Run these with two isolated workspaces, overlapping account membership, two
different people with matching email local parts, and one person with multiple
accounts/devices. Include a least-privileged service and a delegated workload.
These are future implementation acceptance cases, not tests run by this review.

| Case | Attack or fault | Required observation | Phase gate |
| --- | --- | --- | --- |
| A1 | Admit an invite while one API, MCP, push, or worker path still uses legacy owner inference. | Production admission remains closed; the coverage gate identifies the path. | 0, 8 |
| A2 | Workspace A owner attempts account recovery for a user privileged in B. | No credential reset or access to B; only a governed A-local re-invitation is possible. | 1, 2 |
| A3 | Race bootstrap, invitation redemption, recovery code, native code exchange, or refresh reuse; sign in with a stolen passkey after recovery. | At most one accepted consumption; replay and old credentials are denied and attributable. | 2 |
| A4 | Same person votes through two accounts; service mediation hides requester; different people share an email local part. | One person counts once; requester chain is excluded; unrelated people stay distinct. | 1, 5 |
| A5 | Self-assign Owner, self-add to a reviewer group, edit an assigned role, or move a resource to obtain authority. | Pre-change grant ceiling and policy reject escalation; proposed authority cannot authorize itself. | 3, 5 |
| A6 | Swap workspace/project selectors with warm caches, pooled connections, identical resource names, search, attachment, export, or notification paths. | No cross-tenant bytes or existence disclosure; database and application both deny. | 1, 3, 4 |
| A7 | Revoke account, membership, approver, or parent grant before dequeue or effect dispatch. | No later effect passes the authority fence; a previously dispatched effect is reported and reconciled. | 3, 5, 6 |
| A8 | Concurrent final approvals, changed command body on retry, or crash after provider acceptance. | One durable command/effect identity; no blind replay; ambiguous outcomes stay visible. | 5, 6 |
| A9 | Reuse, delegate, widen, renew, or change a break-glass action; leave retrospective overdue. | One exact action only; invariant checks remain; overdue review blocks another exception for that target. | 5 |
| A10 | Failed login without a workspace; account suspension across workspaces; audit read attempts by a tenant owner. | Correct installation event, no invented actor or membership, atomic revocation, no global-log leakage. | 1, 2 |
| A11 | Return a signed old prefix, a divergent same-size tree, an unsigned tail, altered actor field, or substituted key. | Verdict reflects the supplied independent checkpoint; no false claim of current completeness or real-world attribution. | 7 |
| A12 | Export missing/redacted/corrupt evidence, forbidden project records, or a ZIP bomb/traversal payload. | Explicit scoped/incomplete verdict; no unauthorized bytes, code execution, or extraction escape. | 7 |
| A13 | Flood denied traffic, fill storage, fail signing, or emit a secret after an effect. | Admission stops before reserve exhaustion; safe recovery works; no secret leak, history deletion, or lost effect receipt. | 6, 7 |
| A14 | Restore stale DB/client/worker state or roll back an enforced build. | Credentials and leases stay fenced; no old quorum or owner bypass; recovery reports missing trusted history. | 8 |
| A15 | Shell subprocess reads an ambient secret or bypasses network/file brokers. | Containment denies it, or the profile is rejected before launch; audit coverage does not overclaim. | 6 |
| A16 | Sole owner loses all passkeys, or concurrent changes remove the last owner. | Offline recovery establishes a new passkey and fences old authority; no account or workspace is silently taken over. | 2, 5, 8 |
| A17 | Remove a member during a stream, delayed push, queued export, or long-running agent. | Next server release of data/effect is denied; previously delivered data is not falsely claimed recalled. | 3, 4, 6 |
| A18 | Request automatic delivery through a standing grant, service, or agent without fresh human sponsorship. | Critical action waits for sponsor step-up and two independent human votes; machine identity never satisfies either requirement. | 5, 6 |

## Assumptions and Defaults

- Early deployment is self-hosted behind HTTPS. `localhost` is allowed for development only.
- No passwords, email delivery, public signup, social login, paid identity provider, or paid audit service is added before Phase 9.
- Invitations are owner-issued and expire after 24 hours.
- Passkeys require user verification; recovery codes are single-use.
- Audit retention is indefinite by explicit owner choice. This accepts growing storage and privacy obligations.
- Audit authority covers mediated semantic actions, not mouse movements or raw syscalls.
- Static assets and narrowly scoped readiness checks are not semantic audit events.
- A one-person workspace uses bounded break-glass where independent high/critical review cannot be met; normal quorum is never silently weakened.
- Existing append-only history is never rewritten or backfilled with invented identity.
- External identity and witness integrations remain adapters. Agent OS retains authority over permissions, approvals, delegation, and audit truth.
