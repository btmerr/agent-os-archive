---
title: Agent OS small-team collaboration specification and staged delivery program (PX04)
source: repository synthesis at 7334280222d6 with corpus references linked inline
fetched: 2026-10-30
reverify: 30
topics: collaboration, team, invitations, authorization, roles, review-threads, notifications, stale-actions, access-removal, ios, web, planning
kind: research
corpus_status: current
applies: planning
---

# Small-team collaboration for Agent OS

## Purpose

PX04 asks for a small team (an owner plus a few teammates) to share one workspace: invite a reviewer, give each person a role, work on the same Work, see who must decide next, review the exact result, and keep going after someone else acts. The delivery document's Team and attention row says to reuse E05 governance, E18 handoff, the C02 journey and C05 notifications, and to "add only uncovered collaboration UI" ([delivery](2026-09-30-agent-os-product-experience-delivery.md)).

This is a planning document. It retains the PX04 proposal from candidate `b1908c34a4dc2778fbea83f428769e40f5e9e19c`, synthesised at `7334280222d6`, with cited paths rechecked on the supplied base `fba85d808e7f46c4180b5a5a0233c223e0ed6bb7`. It maps each journey step to existing code, states the behavior web and iOS must show, and stages the uncovered work as five missions. **It claims no tested multi-user behavior.** Today the governance modules are pure decisions over supplied facts, and production multi-user admission stays closed until the governance plan gates pass. Every collaboration behavior below is a requirement a later mission must prove.

Two rules apply to every stage:

1. No new roles, permissions, comment or review store. Roles and permissions come from the governance catalog and invitation role versions. Comments, assignments, handoffs and Ask for changes are C06 review-thread events.
2. The server decides. A client may hide a control, but the server-side check is what allows or refuses an action, and every refusal returns a named code that both clients render.

## Existing basis

| Reference | What it gives | Limit |
| --- | --- | --- |
| `agentos/governance_invitations.py`, `tests/test_governance_invitations.py` | Owner-issued workspace invitations as pure decisions: `issue`, `redeem`, `revoke`. Only the SHA-256 commitment of the secret is stored. Named refusals include `revoked`, `consumed`, `expired`, `workspace_mismatch`, `issuer_membership_stale` and `person_already_member`. Every call returns an audit record. | Reads no storage; receives an injected clock. No web or iOS acceptance screen exists. |
| `agentos/governance_authorization.py`, `agentos/governance_catalog.py`, `tests/test_governance_authorization.py` | `authorize(subject, action, resource, context)` over a current authority snapshot. Covers installation, workspace and project scopes, risk, quorum and required capabilities. `can_grant` caps what a role may hand out. | Allow means the snapshot permits the action. The consuming transaction must still bind current versions atomically. Not yet wired into Work or review routes. |
| `agentos/storage/governance_identity.py`, `agentos/storage/governance_auth_sessions.py`, `agentos/governance_http.py` | Typed identity bootstrap, passkey sessions and the auth-only gateway. | The gateway never selects a project or grants owner scope. |
| `agentos/roles.py`, `agentos/role_presets.json` | Agent execution and review role presets. | These are agent roles, not people's workspace roles. Do not reuse them as team roles. |
| `agentos/work_product.py`, `agentos/storage/work_reads.py`, `tests/test_work_product_api.py` | Product Work projections. A Work keeps its root Idea identity, and saved revisions are successor Ideas linked with `supersedes`. | Revision writes already accept an actor and expected digest; authenticated team attribution, assignee and next-decision-owner projections remain gaps. |
| `agentos/web/work.js`, `agentos/web/work-reviews.js`, `agentos/web/work-agent-review.js` | Web Work surface and result review. | Single-owner wording; no teammate attribution. |
| `agentos/review_threads.py`, `tests/test_review_threads.py` | C06 line-anchored review threads on the exact candidate diff. States are `open`, `outdated`, `addressed` and `resolved`. Only the owner resolves or reopens; a mark naming a previously recorded older head is refused. Rejecting every non-current head still needs proof. The store is append-only. | First slice: the author is free text, there is no assignee, and there is no Ask for changes event. |
| `agentos/approval_binding.py`, `tests/test_approval_binding.py` | Action-bound approvals: digest, expiry and policy refusals, `approval.authority_revoked`, and `decision.already_answered` for a closed card. | The answering principal is the single owner today. |
| `agentos/idempotency.py`, `tests/test_idempotency.py`, `apps/ios/AgentOS/API/MutationKeys.swift` | Replay-safe mutation keys. A repeated request returns the recorded response, and an interrupted one returns an honest ambiguous result. | iOS pending intent keys survive response loss. Team-scoped replay and cross-person effect exclusion still need proof. |
| `agentos/attention.py`, `agentos/notification_state.py`, `agentos/notification_decision.py`, `agentos/storage/notification_delivery.py`, `tests/test_attention.py`, `tests/test_state_notifications.py` | C05 notifications: Decision to channel to Receipt, quiet hours, digest routing and state payloads. `already_answered` maps to HTTP 409 in `agentos/server.py`. | One recipient. No per-person routing and no "answered by a teammate" copy. |
| `apps/ios/AgentOS/Store/AppStore.swift`, `apps/ios/AgentOS/Models/Models.swift`, `apps/ios/AgentOS/Screens/ConsumerViews.swift`, `apps/ios/AgentOS/Push/PushRegistration.swift` | iOS state, `agentos://decision/<id>` and `agentos://mission/<id>` deep links, Build review sheet and push registration. | Existing answered-elsewhere refresh is generic. Team membership invalidation and cached-view removal need explicit proof. |

## Team journey

The server-side checks below are required integration behavior, not claims that the current routes already enforce governance. Each step names the existing code, the server-side check that allows or refuses it, and the disposable-identity proof a later mission must run. A disposable identity is a test person, account and workspace created inside AGENTOS_STATE_ROOT for one test and thrown away afterward. It is never a real person or a real invitation.

| Step | Existing code | Server-side check | Disposable-identity proof |
| --- | --- | --- | --- |
| 1. Invitation | `agentos/governance_invitations.py` `issue` | The issuer holds a current membership, and the role version is at or below the issuer's grant ceiling (`can_grant`). | Owner A issues an invitation for role version R to disposable person B. The stored row holds only the commitment, and an over-ceiling role is refused with an audit. |
| 2. Reviewer entry | `agentos/governance_invitations.py` redeem plus `agentos/storage/governance_auth_sessions.py` | The secret matches, the invitation is not expired, revoked or consumed, the workspace matches, and the person is not already a member. | B redeems once and receives a membership. A second redemption returns `consumed`; separate fixtures prove expiry, revocation, wrong workspace, bad secret, stale issuer membership and duplicate person refusal. A session alone grants no product access. |
| 3. Workspace | `agentos/governance_catalog.py` workspace scope | `authorize` with workspace scope for each workspace read. | B sees only workspace W. A request for disposable workspace W2 is refused with a named code. |
| 4. Project | `agentos/governance_authorization.py` project scope | `authorize` with project scope. No project is selected by the gateway. | B, granted project P only, lists P. A Work in project Q is refused, not hidden by the client alone. |
| 5. Role | Invitation role version and catalog permissions | `authorize` reads the role version current at request time. | B as reviewer can comment but cannot approve a delivery. After A changes B's role version, the next request uses the new grant. |
| 6. Shared Work | `agentos/work_product.py` | Read and revise actions are authorized per Work, and a revision binds the Work's current head using the existing expected digest; `agentos/storage/http_authority.py` supplies current project membership checks. | A and B open the same Work and see the same revision. Each saved revision records its author person. |
| 7. Next decision owner | `agentos/attention.py` Decisions | The answering principal must hold the decision's required capability and current assignment; assignment never grants a capability. An unassigned decision remains explicitly unassigned and uses existing owner escalation. | The Work shows "Waiting on B". A cannot answer a decision held for review capability unless A holds it too and is eligible for that assignment. An unassigned fixture shows owner escalation without silently assigning B. |
| 8. Exact result review | `agentos/review_threads.py` and `agentos/web/work-reviews.js` | Comments bind the exact head and line hash, and a mark naming an older head is refused. | B comments on head H1. After H2 the thread shows `outdated` and is never reattached to other lines. |
| 9. Continuing after a teammate acts | `agentos/approval_binding.py` `decision.already_answered` | The answer is consumed once. A later answer is refused at execution time. | A answers; B's stale screen then submits and receives `already_answered`, sees "Answered by A" and continues from the new state. |

## Attribution and handoff

Comments, assignments, handoffs and Ask for changes reuse C06 review threads, with no second comment or review store. Assignment and handoff are proposed C06 event types, not existing features. They refer to Work, decision and candidate identities; Work-wide events may have no line anchor, while line comments retain their exact anchor. Each is an event appended to the existing review-thread log for the same Work and candidate head:

- **Comment**: the current C06 `comment` row. The `author` becomes the authenticated person id from the session, never a free-text name taken from the request.
- **Assignment**: a thread event naming an assignee person who holds review capability in the project. Assigning someone who lacks it is refused by the server-side check.
- **Handoff**: an assignment event with a short note. The previous assignee stays in the history; nothing is overwritten.
- **Ask for changes**: a review outcome on the head under review that becomes revision text through the existing `feedback` path. It does not approve, and only the person who asked or the owner can withdraw it.

Every event shows who acted and when on web and iOS. The Work shows the next decision owner for each actionable decision, derived from its newest eligible assignment or required decision. Multiple independent decisions stay separate; a summary never silently collapses their owners. Attribution is recorded by the server, and a client may not supply or change it.

## Concurrency and stale actions

- **Two-editor conflicts.** When A and B edit the same Work from the same head, the first save wins through the existing expected-digest revision check; the uncovered work is team authorization and conflict presentation. The second save names an old head and is refused with a conflict code. The client keeps B's draft, shows A's revision and offers to reapply. There is no silent last-writer-wins.
- **Duplicate-effect refusal.** Every mutation carries a mutation key (`agentos/idempotency.py`). A repeated key returns the recorded result, and a second person trying the same one-time effect (approve, merge, launch) is refused because the effect is consumed once. An interrupted request reports an ambiguous result until reconciled; a transport retry reuses the same key. A key reused with different intent is refused. Cross-person duplicate-effect refusal must be atomic on the target effect, independent of mutation keys, and append no second Answer, launch or merge receipt.
- **Answered-elsewhere eligibility.** Before showing or running an action, the server re-reads eligibility and atomically binds current authority, target digest and consumed state at execution. A successful read is never a promise that a later write remains eligible. A decision answered by a teammate on another device returns `decision.already_answered`, and the client replaces the control with "Answered by <person>" instead of an error. Thread marks naming an older head stay refused, as today.

## Access removal

Revoking an unconsumed invitation prevents entry; it does not remove an already redeemed membership. Membership removal and role downgrade are separate existing-governance operations. The next request is checked against the current grant and authority epoch, including after a read/write race:

- **Deep links.** An `agentos://decision/<id>` or `agentos://mission/<id>` link on iOS, and a web URL to a Work, Build or thread, are authorized when opened. Without access the client shows a neutral "You no longer have access" screen that reveals no title, body or diff.
- **Cached views.** On web and iOS, cached Work, review and decision views are cleared or marked unavailable the next time the server refuses them, on foreground refresh, and on workspace/account switch. Offline cached views are labelled stale and cannot submit actions; removed scopes must lose cached titles, bodies, diffs and draft previews. The server cannot erase pixels already seen on a disconnected device, so immediate remote erasure is not claimed. Pending actions from a cached view are refused at execution with the applicable named authorization refusal (including `approval.authority_revoked` for bound approvals) and never queued for automatic replay. A downgrade that retains read access keeps readable content but removes forbidden actions and pending writes.
- **Notifications.** Queued notifications for a removed person are dropped before delivery, and a push already shown opens the same no-access screen.

## Notifications

C05 notification coordination routes each Decision to its next decision owner, not to everyone. Assignment, handoff, Ask for changes and "answered by a teammate" are new notification kinds on the existing channel path (`agentos/attention.py` to Receipt). They use the existing quiet hours and digest rules in `agentos/notification_decision.py`. A notification links to the exact Work, Build or thread, and opening it re-runs the access check. When a decision is answered elsewhere, other recipients' pending notifications for it are withdrawn or shown as resolved. Recipient eligibility is rechecked at reservation and immediately before delivery, reusing `agentos/storage/notification_decisions.py` and `agentos/notification_digest.py`. Handoff suppresses the prior assignee's pending prompt. Deduplicate by decision/event and recipient; provider delivery ambiguity follows the existing single-attempt receipt semantics. Already delivered pushes cannot be recalled reliably, and their deep links must reauthorize without revealing removed content.

## Client coverage

Web and iOS must show the same behavior for every row above. Both render the same named refusal codes, attribution ("by <person>"), the next decision owner, the conflict recovery, the answered-elsewhere state and the no-access screen. The iOS contract fixtures (`apps/ios/AgentOSContractTests/Fixtures`, checked by `tests/test_ios_contract.py`) gain the new payloads in the same mission that adds them on the server. For each journey row, pair owner A and reviewer B, switch devices after B acts, and compare response payloads and socket-free rendered markup. iOS decoder fixtures must cover conflict, outdated anchor, answered elsewhere, removed access and downgraded read-only access; subsequent simulator/device checks prove navigation, background/foreground cache clearing and push opening. No browser or device observations are claimed by this planning document. Desktop web stays the wide-screen target. Native Mac and Android are covered by their own specifications and are not prerequisites here.

## Staged missions

Each mission is one approved outcome. Files under each mission are proposed scope; new files do not exist yet. This document authorizes none of these implementation edits. Each proof uses disposable identities and AGENTOS_STATE_ROOT; no invitation is sent. Client payload fixtures and socket-free rendering checks accompany each changed response; mission 5 closes the combined iOS journey with simulator/device evidence.

1. **Workspace entry and the role/access view.** Integrate invitation redemption and current authorization into workspace and project reads, and add a members-and-roles view showing each person's role version and access.
   - Files: `agentos/server.py`, `agentos/governance_invitations.py`, `agentos/storage/http_authority.py`, `agentos/web/team-access.js`, `apps/ios/AgentOS/Screens/TeamAccessView.swift`, `tests/test_team_access.py`.
   - Focused proof: `python3 -m unittest tests.test_team_access`. Disposable identities cover steps 1–5 with every named refusal.
   - Dependency: none. The governance plan gates must allow multi-user admission in a test state root.
2. **Attribution, assignment and Ask for changes on C06 threads.** Extend `agentos/review_threads.py` events with session-derived authors, assignment, handoff and Ask for changes. No new store is added.
   - Files: `agentos/review_threads.py`, `agentos/web/work-reviews.js`, `apps/ios/AgentOS/Screens/ConsumerViews.swift`, `tests/test_review_threads.py`.
   - Focused proof: `python3 -m unittest tests.test_review_threads`, including a refused assignment to a person without review capability.
   - Dependency: mission 1.
3. **Conflict, duplicate-effect and stale-eligibility behavior.** Retain head-bound Work saves; integrate team conflict recovery, atomic cross-person duplicate-effect refusal and answered-elsewhere rendering.
   - Files: `agentos/work_product.py`, `agentos/approval_binding.py`, `agentos/web/work-api.js`, `apps/ios/AgentOS/Store/AppStore.swift`, `tests/test_team_concurrency.py`.
   - Focused proof: `python3 -m unittest tests.test_team_concurrency`. Two disposable editors cover the conflict, a repeated effect and `already_answered`.
   - Dependency: mission 1.
4. **Access removal for deep links and cached views.** Authorize on open, show the no-access screen, clear the cache and refuse cached pending actions.
   - Files: `agentos/server.py`, `agentos/web/work.js`, `apps/ios/AgentOS/Models/Models.swift`, `apps/ios/AgentOS/Store/AppStore.swift`, `tests/test_team_access_removal.py`.
   - Focused proof: `python3 -m unittest tests.test_team_access_removal`. Separate fixtures prove invitation revocation prevents entry, membership removal denies deep links/cached actions, and downgrade preserves allowed reads while refusing forbidden writes; cover a removal racing execution and offline-to-foreground cache clearing on both clients.
   - Dependency: missions 1 and 3.
5. **C05 notification coordination and iOS parity.** Route to the next decision owner, add assignment and answered-elsewhere notification kinds, drop notifications for removed people, and add iOS contract fixtures for every new payload.
   - Files: `agentos/attention.py`, `agentos/notification_state.py`, `agentos/storage/notification_decisions.py`, `agentos/storage/notification_delivery.py`, `agentos/notification_digest.py`, `apps/ios/AgentOS/Push/PushRegistration.swift`, `apps/ios/AgentOSContractTests/Fixtures`, `tests/test_team_notifications.py`, `tests/test_ios_contract.py`.
   - Focused proof: `python3 -m unittest tests.test_team_notifications tests.test_ios_contract`.
   - Dependency: missions 2, 3 and 4.

## Owner decisions

- D1: which existing workspace role versions and catalog permissions are exposed at launch. This proposal adds no role or permission definitions; any catalog expansion needs separate approval.
- D2: whether a non-owner may resolve a C06 thread, or only the owner as today.
- D3: the invitation time-to-live if it differs from the 72-hour default.
- D4: when multi-user admission opens outside test state roots. This stays closed until the governance plan gates pass.

## Out of scope

- Sending invitations, onboarding real users, contacting customers, pricing or naming.
- A new roles, permissions, comment or review store.
- Native Mac, Android, and real-time co-editing or presence.
- Changing code, docs or other corpus documents in this planning step.
