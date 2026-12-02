---
title: Agent OS Android supervision and return-to-work qualification specification (PX09)
source: repository synthesis at 5638c6fd3216195f55f7987a2e6c6772224e6852
fetched: 2026-10-30
reverify: 30
topics: android, supervision, return-to-work, accessibility, continuity
kind: research
corpus_status: current
applies: planning
---

# PX09 Android supervision and return to work

## Qualified target

This specifies the proposed Android qualification target; it does not claim an Android app has been built or tested. The minimum is Android 11 (API 30). The bounded version set is Android 11–16 (API 30–36); later releases require another qualification. Exercise every major version with disposable emulator images, and the minimum and latest versions with already available physical hardware before claiming device support.

Supported classes are touch phones with compact windows (320–599 dp wide), and tablets or unfolded foldables with medium/expanded windows (600–1280 dp wide). Phone portrait and landscape, tablet rotation, split screen down to 320 dp, and fold/unfold transitions must retain the selected object and unfinished text. Use a baseline phone with 4 GB RAM and a tablet/foldable with 6 GB RAM for performance measurements. Final device model names belong in the later device report.

Android below API 30, versions above API 36, Wear OS, Android TV, Android Auto, ChromeOS desktop/keyboard operation, rooted or modified ROMs, and vendor background-delivery guarantees are explicitly unqualified. Mobile web remains a separate surface. Emulator results alone do not qualify physical-device behavior. Full IDE editing and offline agent execution are outside the supervision experience.

## Shared contract conformance

Reuse the existing product-contract reference set: `01M3SYT8F59P3N4RDR423VRMSM`, `01M3T43P96XN1KEJ3NW6CP9W3A`, `01M3T43DMDVT5BYCED02DTGJKJ` and `01M3SYPPJBYHXYKZWWK8P87GQG`. E18 handoff dependency `01M3TCDWT3J85P2TP87V578XFS` supplies the shared attention and return context. These are upstream references, not new implementations or claims that their pending work has shipped.

The wire reference is [AGENT_API](../../docs/AGENT_API.md); the product reference is [the shared experience specification](2026-09-30-agent-os-product-experience-specification.md). Android consumes their existing projections and authenticated operations:

| Surface | Reused contract and Android obligation |
| --- | --- |
| Work | Bounded Work list/detail, revision and shared handle action; retain stable Work IDs, exact revision digests and server-projected next actions. Use the documented native Agent API counterparts. |
| Build | Paginated Builds and Build detail, source Work, result/evidence and explanation; preserve canonical state and distinguish checked results from deployed results. |
| Library | Permission-scoped material search/detail and source/version links; retain provenance and freshness, and show unavailable material truthfully. |
| Decision | Open Decisions, `/api/agent/v1/decisions/{id}/packet` and the existing answer route; display consequences, options, binding and expiry before an explicit answer. The server derives the actor and revalidates authority. |
| E18 handoff | Semantic notification version 2, stable Decision/mission targets, return summary and server-owned action context; reuse `agentos://decision/<id>` and `agentos://mission/<id>`, and refresh the target before offering action. |

Keep Work / Builds / Library navigation and Needs you as a filtered attention view. Do not duplicate lifecycle mappings, permissions, decision validation, retries or history storage on the client. Use current bounded reads, cursors, typed errors and documented idempotency behavior; never invent wire fields. Existing push registration is APNs-specific and is not an Android transport. Android push delivery needs a separately approved extension; replayed notification payloads can qualify navigation before that exists.

## Platform qualification

Each fixture uses a disposable workspace and synthetic content, with no live approval, real notification recipient or production mutation. Record OS/API, window dimensions, font settings, app build and fixture version with each observation. Run all rows at the minimum and latest OS and across phone and tablet/foldable classes; repeat navigation checks at intermediate major versions.

| Capability | Pass condition | Disposable fixture |
| --- | --- | --- |
| TalkBack | A user can traverse Work → Build → evidence → Decision and return using spoken labels, roles and state. Focus order follows reading order; dialogs receive and restore focus; refresh announces one concise change without stealing focus or repeatedly reading the page. Every consequential choice speaks its consequence. | `AX-reader`: long-title Work, one open Decision, result links and a reconnect update; traverse with TalkBack on phone and tablet and keep the spoken/focus transcript. |
| Text scaling | At 100%, 150% and 200% system font scale, with largest display size, titles, consequences, errors and buttons remain readable without clipping or overlapping. Content scrolls vertically; every action remains reachable at 320 dp and after rotation. | `AX-large`: long synthetic names, multiline consequences and an error dialog at all three scales; retain captures and traversal notes. |
| Touch targets | Every interactive target is at least 48 × 48 dp with non-overlapping hit bounds; adjacent approve/defer choices remain distinct. One tap activates only its intended control. | `AX-touch`: dense Needs you list and adjacent Decision choices, with measured hit-bound overlay and edge-tap observations. |
| Back navigation | Gesture and three-button Back dismiss keyboard, then sheet/detail, then return to the prior list/filter/scroll position. Predictive Back where available agrees with the destination. Leaving unfinished input offers keep/discard; Back never answers a Decision or stops a Build. | `NAV-back`: filtered Work list, scrolled Build evidence, open sheet and unsent text; exercise both Back modes, rotation and process recreation. |
| Deep links | Cold and warm links open the exact authorized object after authentication, retain a sensible Back path, and show resolved/missing/access-denied states explicitly. Malformed or wrong-workspace links reveal no restricted content and never execute an answer. | `NAV-links`: synthetic open, answered, deleted and forbidden IDs plus malformed links; record destination IDs and server read results. |
| Notifications | Permission grant, denial and later disablement leave in-app Needs you usable. Tap opens the exact freshly read target; duplicate or late delivery creates no answer and no duplicate attention row. Lock-screen text hides sensitive project/evidence content. | `ATTN-replay`: replay BLOCKED, NEEDS-YOU and FYI payloads, then answer elsewhere before replay; exercise permission states and cold start without a push service account. |

## Resilience and authority matrix

Pair every client observation with a disposable server record from the same scenario. Retain request correlation IDs, redacted responses, before/after canonical state and Answer/job/effect counts. Client screenshots alone cannot establish rejection. The rows below are required future observations, not measured passes. E18 dependency `01M3TCDWT3J85P2TP87V578XFS` and the shared references above remain authoritative.

| Condition / fixture | Client behavior | Matching server-side proof |
| --- | --- | --- |
| Offline/reconnect / `R-offline` | Show offline and last-sync time; allow bounded cached reading and local draft editing. Disable consequential actions and never queue an approval. After reconnect, fetch current permissions and snapshots, recover missed changes, then restore selection and reconcile the draft. A lost answer response shows unknown outcome until reconciled. | Disconnect before submit and during response delivery. Compare Answer/job counts; an unsent answer creates none. Reconcile any accepted answer through canonical state and its receipt; a documented same-key retry creates no second effect. Record snapshot/cursor recovery with missed events. |
| Stale Decision or changed Work / `R-stale` | Remove the outdated action, show what changed and require review of the fresh binding. Do not silently resubmit the old choice. | Change revision/digest after the card is read; submit the old binding. Keep the typed conflict/refusal and demonstrate no Answer or execution against the changed revision. Work handle uses the documented `409 work.revision_conflict`. |
| Expired Decision / `R-expired` | Show expired and disable answering, including after backgrounding and clock changes. Refresh from the server; client time alone never grants validity. | Advance the disposable server clock beyond the binding expiry. Retain packet expiry/answerable state, rejected submission and unchanged Answer/effect count. |
| Answered elsewhere / `R-other` | On refresh or notification tap, show Already resolved and the available outcome; remove old choices and update Needs you. | A second authorized fixture session answers first. The old open-detail read returns `404 decision_detail_unavailable`; a subsequent old answer is refused without another Answer or effect. |
| Revoked access / `R-revoke` | On denial, hide restricted detail, remove its cached content and notification previews, clear actions and ask for authorized sign-in where appropriate. Offline caches never imply current authority; require online reauthorization before reopening protected detail after process restart. | Revoke fixture membership/session while detail is open. Record denial of reads and writes, no protected response payload and no new Answer/effect. Repeat with a deep link and a previously loaded Decision. |
| Duplicate-tap rejection / `R-double` | Disable the choice while submitting. Two taps and a lost-response retry remain one logical operation; no second success message or speculative local state. | Race two submissions, then replay the same documented idempotency key. Retain replay or conflict responses and exactly one accepted Answer and at most one downstream action/job. A competing different choice must be refused, not overwrite the first. |

If a shared server operation cannot supply the paired evidence, record the gap against that upstream contract and hold the affected Android action. Do not compensate with local authorization logic or assert exactly-once behavior for an external system without its own effect record.

## Core journey and continuity proof

The person returns to the same workspace and project, opens Needs you, reads the return summary, follows a Build back to its Work revision, inspects the result and evidence, and reviews an open Decision. After one explicit authorized choice, they see its recorded outcome and the next useful action. They can find a Library source and return to the same Work without losing list position or draft text.

Use one synthetic project shared by Android, web and iOS sessions. Keep a journey transcript with workspace/project/Work/Build/Decision IDs, revision digest, source version and server timestamps. Start on web, continue on Android, answer on iOS, then return to Android through an old link. All three must show the same recorded outcome and source relationships; Android must explain that the old choice is resolved. Repeat with disconnection, rotation, fold/unfold and process recreation. Preserve draft, filters and position without restoring an old permission or answer button. Sign-out removes protected cached material.

Keep redacted screen recordings or captures beside the matching server responses and state comparisons in the later evidence collection. Report missing observations plainly. Existing iOS captures are historical references; they do not demonstrate Android behavior and are not changed by this work.

## Responsiveness budgets

These are proposed client targets, separate from agent completion time. Measure input-to-visible response with a monotonic client clock over 100 repetitions after 10 warmups on each baseline class, reporting p50, p95 and worst case, OS, hardware, build and dataset. Use 20 projects, each with 500 Work records, 2,000 Builds and 10,000 history events; the Library has 5,000 materials across the workspace. Paginate server data and state the cached subset: 100 Work, 100 Builds, 500 history events and 200 material summaries for the active project.

| Operation | p95 target | Conditions and visible outcome |
| --- | --- | --- |
| Navigate list/detail or Back | ≤200 ms cached; ≤1,000 ms fresh detail | Connected fixture with 100 ms round-trip latency and 10 Mbps throughput; acknowledge input within 100 ms and show loading if fresh data is pending. |
| Search Work or Library | ≤100 ms input echo; ≤300 ms cached results; ≤1,500 ms server results | Same dataset and network, measured from final keystroke including a maximum 150 ms debounce. Label result scope and pending remote results. |
| Navigate while disconnected | ≤200 ms cached destination; ≤300 ms unavailable notice for an uncached destination | No indefinite spinner or network-timeout wait; show offline and last-sync time. |
| Search while disconnected | ≤300 ms cached results or explicit unavailable notice | Search only the stated cached subset, label it partial, and never present it as the complete workspace. |
| Reconnect interaction | ≤100 ms input acknowledgement; ≤500 ms visible synchronizing state | Preserve navigation responsiveness while current state is fetched; apply refreshed action state within 1,000 ms of receiving the snapshot. |

Also report cold launch to usable cached navigation at p95 ≤2,000 ms and frame stalls over 100 ms during paging. Agent planning, execution, review, notification transport delay and eventual external effects have separate durations; none can be used to excuse slow navigation or search. Show Build progress from server facts without predicting a completion time.

## Staged delivery program

The following are proposed later mission names, sequenced around what the person can do. They require separate approval; this document delivers their specification only.

| Later mission | Delivered experience | Evidence kept |
| --- | --- | --- |
| PX09-A — Android native supervision build | A named native build, `Agent OS Android Supervision Preview 1`, lets the person browse Work, Builds and Library and read Needs you through the shared authenticated contract. It shows connection and permission failures honestly. | Build identifier, source revision, package identifier, artifact checksum, OS/device list and redacted journey/server records. This is an internally supplied preview, with no store submission. |
| PX09-B — Android accessibility and screenshot proof | The same preview supports TalkBack, large text, touch-safe choices, Back and exact-object links on phone and tablet/foldable layouts. The person can inspect full consequences without clipped text. | A named `PX09 Android Supervision Screenshot Set` tied to the tested build, with phone/tablet, large-text, offline, resolved and denied screens; accessibility transcripts and hit measurements accompany captures. No screenshot is generated in this specification mission. |
| PX09-C — Android decisions and return continuity | The person can answer an authorized current Decision once, recover from a lost response, and continue the same Work across Android, web and iOS. Notification taps use replayed payloads until Android delivery is separately approved and implemented. | The six resilience scenarios with paired server records, cross-platform ID/state comparisons, and responsiveness measurements. A missing Android push transport is reported explicitly. |
| PX09-D — Android install, update and state-preservation proof | A disposable device installs Preview 1, updates in place to a named successor `Agent OS Android Supervision Preview 2`, and retains the selected project, saved draft, filters and return position through restart. Expired or revoked sessions require fresh authorization. | A named `PX09 Android Install and Update Record` with both build checksums, install/update observations, before/after state comparisons, process-death and sign-out results, and a repeat of web/iOS continuity on Preview 2. Use already available hardware; record unavailable physical classes as unobserved. |

Android transport delivery, additional OS/device coverage and wider distribution each need their own later proposal. The sequence does not authorize service registration, account creation or purchases.

## Authority boundaries

This is a specification and a corpus presence check only. No Android source, Gradle project, Android directory, server change or native artifact is delivered here. No iOS app or existing screenshot changes are authorized.

No store publication, paid account or device purchase is authorized. No pricing, pilot, spend, public distribution, live notification send or credential change is approved. Later tests use disposable identities and synthetic projects. Device access, push providers and distribution remain owner choices; lack of hardware is recorded rather than solved by buying it.

Android never broadens the authenticated principal's authority. Server-side membership, current binding, expiry and single-answer rules apply to every tap, link and reconnect. Local drafts and cached views cannot authorize execution, approve extra cost or turn an uncertain result into success.

## Decision packet

The owner is asked to consider the bounded API 30–36 phone and tablet/foldable target, the four proposed later missions and the measurement targets. These are specification choices, not a decision to publish or fund Android. The alternative is to retain mobile web while gathering evidence of Android demand and maintenance capacity; no pricing or pilot is selected here.

Before selecting a native build mission, identify existing test hardware, confirm the supported version/window range and choose how internal preview files reach authorized testers. Before choosing Android push delivery, compare transport/privacy needs with the shared E18 behavior and identify any missing server support. Before wider distribution, examine accessibility observations, resilience records, performance results, installation history and the web/iOS continuity comparison.

At this stage there is no native build, Android screenshot set, physical-device observation or install/update result. Independent review of this specification is pending in the harness. Later reports must distinguish observed passes, failures and untested cases, and name the exact app build and server revision used. Owner confirmation and later live/device observations remain separate steps; nothing in this packet grants publication or spend authority.
