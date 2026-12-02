---
title: Agent OS recurring failures and automation audit
source: local Claude transcript snapshot and Agent OS source
fetched: 2026-10-14
topics: autonomy, operator effort, session logs, recovery, notifications, mcp
kind: research
corpus_status: historical
applies: planning, failure_recovery
paths: agentos/cli.py, agentos/brain.py, agentos/attention.py, tools/graphmart.py
signals: storage.writer_handed_over
---

# Agent OS recurring failures and automation audit

> Historical record, 2026-11-04. This is a point-in-time study. Its re-check date passed without a re-check, so read it as what was true when it was written.

Reliable, goal-scoped progress updates are the strongest automation candidate
in the inspected Claude history. Forty-nine human requests concern status or
progress, including 38 single-word status requests. Requests to explain decisions, recover goal entry, review research,
and continue authorized work recur too. These patterns describe demand and
operator friction; they do not establish that every associated failure remains
in current Agent OS.

One current defect was reproduced and repaired in this candidate: the MCP
transport refused to launch from a host whose local graph had been handed to
the core. The client now forwards to its explicitly configured API without
opening local native storage. Local writer fencing and remote authorization
remain enforced. The repair is a Codex operator action, not an autonomous
Agent OS recovery.

## Scope and evidence

The window is 2026-09-30 19:34:49 UTC through 2026-10-14 19:34:49 UTC, fourteen
days. The source revision is `82413d7815d1dc6b44ba5f461fd25bde5ef3b8a3`.

| Measure | Result |
| --- | ---: |
| Agent OS related top-level transcript files catalogued on jammy | 225 |
| Files inspected after the modification-time prefilter | 170 |
| Message IDs retained within the window | 51,114 |
| Duplicate message copies removed | 30,824 |
| Conflicting copies of a message ID | 0 |
| Natural-language requests explicitly marked with human origin | 225 |
| Sessions containing those human requests | 4 |
| Other text prompts excluded from human-request counts | 329 |
| Failed tool records following a human request | 407 |

Each source was read only up to its captured byte length. The audit did not
write, resume, message, stop, or restart the active Claude session. Hashes of
the captured prefixes, message IDs, timestamps, and source line references
are retained in the private local audit directory:
`~/.codex/artifacts/session-friction-audit-20261014/`.

Human origin comes from `origin.kind=human`, not `role=user`, `userType=external`,
or `promptSource=sdk`. All three of the latter also occur on generated Agent OS
prompts or tool results. Generated compaction summaries, sidechains, metadata,
notifications, and slash-command output were excluded. Quoted pasted handoffs,
code blocks, and blockquotes were removed from thematic matching in three
requests, while retaining their original source records. Subagent files were
not part of the human-request catalogue. Sources on other hosts, records
without durable IDs, and requests whose human origin could not be established
remain outside these counts.

The thematic counts below overlap. A failed tool record is not automatically
a product defect or a human rescue. Some records are expected negative tests,
searches with no result, intermediate test failures, or correct policy refusals.
Distinct request episodes bound repeated tool attempts but do not measure
person-hours.

## Existing analytics and current state

The audit reuses the existing graph, graph mart, and read-side projections.
It adds no analytics database, refresh job, or parallel backlog.

- The current core backlog read returned 41 queued Ideas. After the MCP fix,
  a second authenticated read returned 49 at 2026-10-14 19:48:40 UTC: eight
  additions and no removals between these snapshots. These are observations,
  not a fixed queue size or evidence that the queue is stalled.
- A thirty-Mission read timed out during the audit. Its result is unavailable;
  it is not an empty Mission list, an autonomy verdict, or proof of a particular
  performance root cause.
- The retained factory report generated 2026-10-09 22:49:55 UTC covers the
  preceding seven days. Its existing autonomy projection reports 11 eligible
  merged Missions, 15 post-approval interventions, and zero Missions untouched
  after approval. That is historical evidence through October 9, not the
  October 14 core's current autonomy score.
- That retained report also contains notification lifecycle and recovery-burden
  projections. Notification delivery is observed separately from later human
  responses; delivery alone does not establish usefulness or reduced effort.
- Current source retains `factory_analytics.recovery_burden`,
  `notification_efficacy`, `knowledge_analytics.context_accounting`, the Context
  Bill, and `tools/brain_zero_touch_report.py`. These remain the measurement
  paths for subsequent fixes and automation qualification.

## Ranked failure and friction findings

### 1 Remote inspection fails after a local writer handover

**Status: current defect reproduced; fixed in this candidate.**

The audit's normal `tools/mcpcall.py list_queued_ideas` invocation exited before
JSON-RPC with `storage.writer_handed_over`, despite an explicit remote
`AGENTOS_BASE_URL`. In `agentos/cli.py`, local handover and native configuration
checks ran before the pure MCP transport dispatch. This contradicted the
existing transport contract in `docs/MCP.md`.

This exact error was found during current-state reconciliation, not counted as
a recurring historical error in the captured transcripts. Its impact is clear:
it blocks the remote inspection path needed to answer recurring status and
backlog requests after moving the writer to the core.

The regression fixture contains a handover marker and an invalid local native
configuration. Before the fix, both transport cases failed with exit 2. After
the fix, the client sends one authenticated request to the explicitly configured
fixture API. A remote 403 remains a tool-call rejection. The handover marker's
destination is ignored, and the local files stay unchanged. Local `serve`,
`worker`, and state-permission repair remain refused with both valid and
unreadable markers. A read-only call from the candidate also reached the real
core backlog successfully.

### 2 Goal entry and visible state repeatedly need diagnosis

**Status: repeated user-visible symptoms; current root causes need separate qualification.**

On October 7, Brian reported unanswered Needs You cards and goal entry that
did not seem to work. On October 13, he reported stale iOS data, an empty
backlog, and repeated Save actions with no visible result. These are distinct
user-visible episodes, not one generic database diagnosis.

Keep regression coverage for request acceptance, persisted goal identity,
project binding, visible feedback, and stale or unavailable projections. Match
each historical symptom to its actual repair before proposing more code. The
current successful backlog reads rule out calling today's queue empty; they
do not prove every goal-entry or iOS path healthy.

### 3 Operator command and permission friction is frequent

**Status: confirmed tool friction; many refusals correctly enforce boundaries.**

There are 231 failure-bearing tool records with permission or worktree-refusal
signals across 83 human-request episodes on 11 days. Examples include commands
whose repository scope could not be verified and attempts refused by Claude's
auto-mode classifier. These counts are triage signals, not 231 bugs or 83
manual interventions.

Improve small, structured operator commands and early scope checks. Preserve
valid refusals. Do not automate repeated attempts to obtain a denied permission,
copy historic broad approvals, disable isolation, or reinterpret a classifier
refusal as authorization. The MCP repair removes an unrelated local-storage
check from a transport; it does not override a tool permission decision.

### 4 Proof and runtime environment churn consumes repeated effort

**Status: recurring failure-bearing records; separate real regressions from controls.**

Ninety-five failed tool records contain test or proof-failure signals across
31 human-request episodes on 11 days. Twelve contain missing-file or runtime
signals across nine episodes on seven days. Some are intermediate failures or
deliberately broken fixtures, so these are not distinct defect counts.

Historical examples include a response-shape fixture unable to import Agent OS,
a temporary script missing on another host, and structure-ratchet failures.
Reuse `tools/operator.py prove`, exact paths, installed runtime qualification,
and the existing release-impact map. Preserve the real child exit status.
The active Claude session is already repairing the nightly candidate-folder
and dispatch issues requested on October 14; this worktree does not duplicate
or intervene in that work.

### 5 Conversation continuity can obscure ongoing work

**Status: one observed episode; not established as an Agent OS code defect.**

On October 14, Brian repeatedly asked about an active Claude conversation that
had vanished. A session-management tool also reported that a routed message
had shown no sign of starting within twenty seconds. That report did not prove
whether the destination was stopped, waiting for approval, or slow.

Keep approved Agent OS work and its progress visible independently of one
conversation. Retained Jobs, goal state, and delivery receipts are the proper
authority. A conversation disappearing must not turn into a claim that its
jobs completed or failed. Do not patch the Claude app or restart its session
as part of this Agent OS repair.

## Ranked automation candidates

| Rank | Recurring request family | Verified human requests | Days | Bounded candidate |
| --- | --- | ---: | ---: | --- |
| 1 | Status and progress | 49 | 11 | A factual brief for the currently authorized Goal, with meaningful changes, blockers, freshness, and next action |
| 2 | Explain decisions and blockers | 12 | 8 | Explain the exact needed answer, safe default, checked evidence, and route back through existing attention handling |
| 3 | Research and prioritization | 9 | 6 | Turn requested research into source-linked, deduplicated proposals against the current graph backlog |
| 4 | Autonomous queue operation | 8 | 4 | Qualify the existing standing-goal and progress paths; recover only already-authorized safe cases |
| 5 | Provider and model setup | 7 | 4 | Observe availability and propose qualified routes while retaining capability floors and owner-controlled login |

Four explicit continue or finish requests span three days. Short acknowledgments
and genuine consent replies are not treated as missing autonomy. Fourteen
goal or approval-related requests include both complaints and legitimate
decisions. Both groups need surrounding context before any action is automated.

The current queue already includes E14 Review-to-reusable workflow
(`01M3SYW2DMBD2294ZPMXGPN21R`) and E26 Evaluated harness improvement
(`01M3SYX8D86MS90P8Q1JAC249G`). These are relevant existing homes for procedure
extraction and matched evaluation. E19 Review-capacity-aware queue, E09 Durable
tool interrupts, and E24 Recoverable operation are related scopes, not blanket
prerequisites or completed features. No duplicate Ideas were created.

## Selected candidate Goal progress brief

### Outcome

For one currently authorized Goal in one repository, Brian receives a short,
factual update without asking for status. Each update states what changed,
what remains blocked, whether Brian must act, and the next permitted action.
It distinguishes active work from heartbeat-only activity and missing evidence.

The source history includes an explicit request for updates at least every
thirty minutes on October 6 and a request for frequent updates and stall
supervision on October 13. These establish the candidate's value. They are
historical evidence, not a new standing grant or an activated schedule.

### Existing components to reuse

- `OperatorBrain.progress_digest` already identifies semantic changes using
  goal identity, scoped Missions, planning jobs, queued work, delivery, gate
  state, engine health, diagnoses, and holds. Its normalization excludes
  timestamps and presentation events from manufacturing progress.
- The existing native notification machinery owns reservation, dispatch,
  delivery receipts, deduplication, and recovery epochs. Use it instead of a
  new transport or a chat transcript as the delivery ledger.
- `monitor_registry` supplies observation scope, last-run proof, missing-result
  behavior, and bounded authority. Register and qualify the brief there.
- Existing graph-mart notification and recovery measures, Context Bill, and
  owner-touch reporting provide the evaluation inputs. Preserve unknown usage
  and distinguish human requests from operator or machine prompts.

A complete goal-scoped progress-brief delivery path was not qualified in this
audit. Verify existing behavior first and add only the missing path.

### Trigger and authority

Observe the existing scoped Goal state after a progress pass. Prepare an update
when its semantic digest changes or an explicitly configured maximum update
interval is reached. Thirty minutes is the initial evaluation candidate, not
a timer enabled by this audit.

Bind observation and delivery to the current workspace, principal, repository,
Goal revision, and configured recipient. Recheck that scope before delivery.
Pausing, replacing, completing, or revoking the Goal stops its brief. Respect
notification preferences and existing channel configuration.

The brief can observe and report. It cannot approve work, expand a grant,
restart a service, recover an uncertain external effect, or select a new task
outside the Goal. Existing Brain recovery may proceed under its own current
authority. An owner-blocking state follows the existing attention path with
the exact needed answer; a generic status update is not an approval card.

### Data and failure behavior

Read the Goal's existing bounded observations. Do not rescan every Mission or
call an unbounded historical report to produce a brief. Keep a reference to
the observation, its timestamp, semantic digest, and resulting notification
receipt on existing graph records. Do not create a second analytics store.

Use a deterministic template for routine updates. A missing or stale observation
produces an explicit unavailable state. A running process alone cannot support
"making progress." Delivery failure remains distinct from work failure. A
duplicate delivery request cannot create another notification for the same
qualified update. Never blindly replay a delivery with an uncertain outcome.

### Qualification and measurable benefit

Use disposable native fixtures for changed progress, unchanged progress,
overdue updates, stale or missing observations, one real blocker, and terminal
Goals. Verify that a brief, its receipt, and timestamp-only changes cannot
trigger another update. Cover duplicate requests, worker restart, channel failure, project
isolation, recipient mismatch, and revocation before delivery. Confirm no
execution or approval authority is added.

Then evaluate a bounded opt-in window against comparable active-Goal time.
Measure manual status requests per active-Goal hour, missed meaningful updates,
false stall alerts, notification delivery coverage, owner and operator touches,
and observed usage. The forty-nine historical requests are discovery evidence, not
that experiment's denominator. Reduced human intervention remains unmeasured.

The candidate is a concrete proposal. No live timer, notification recipient,
grant, autonomous recovery behavior, or background delivery was changed.

## Evidence index

The private source manifest maps these durable message IDs to captured file
prefixes and exact lines. Only short, nonsensitive excerpts are distilled here.

| Evidence | UTC timestamp | Message ID |
| --- | --- | --- |
| Request for status at least every thirty minutes | 2026-10-06 23:13:12 | `1a63c13d-45a4-4258-8174-79ddc517e53d` |
| Needs You and goal-entry complaint | 2026-10-07 00:03:40 | `fc820f31-7694-4941-883b-694fc2a09b18` |
| Empty backlog and stale iOS data complaint | 2026-10-13 03:03:02 | `5278abfc-cd2e-40b6-bc88-b75ffcee1e12` |
| Worktree isolation refusal | 2026-10-13 04:22:54 | `94322c0f-b648-41d5-b64d-bc9725e1a9cb` |
| Save action with no visible result | 2026-10-13 04:27:21 | `8c5158bf-0624-4d70-97df-842a3b3ba0f4` |
| Repeated Save complaint | 2026-10-13 04:46:33 | `c6d516ec-47e5-4595-97c0-31c3489c04c3` |
| Queue-drain progress request | 2026-10-13 16:58:52 | `94900b24-0c15-4784-af44-482f3e0c4d5a` |
| Autonomy-focused backlog prioritization | 2026-10-13 17:58:02 | `82484734-7e3a-4533-97ef-7ff257b3877a` |
| Frequent-update and stall-supervision request | 2026-10-13 21:41:22 | `c6469dfd-4517-4fcc-9a92-93182d099179` |
| Claude conversation disappearance complaint | 2026-10-14 18:13:19 | `66703cf5-4ac6-4453-969f-191bb6b8d4ca` |
| Active Claude nightly-folder and dispatch repair request | 2026-10-14 18:32:26 | `90519405-bb27-4bba-a969-7209ccae404e` |

## Repair verification

The before-fix three-case run failed on both MCP transport cases while local
writer rejection passed. The after-fix focused run passed 110 tests across MCP,
CLI recovery and conformance, native writer fencing, and the structure ratchet.
Another 69 corpus checks passed, for 179 focused checks in total.
The real read-only MCP backlog request succeeded from this candidate. Both
registered disposable PostgreSQL CLI proofs also passed: credential routing
and a real supervised service/worker startup across three fixture projects.
They reported zero provider calls or no production connection, as applicable.

The fix changes CLI dispatch only. It does not remove a writer marker, alter
credentials, choose a new remote destination, mutate the core, interrupt a
session, or qualify the automation proposal as deployed. There was no Agent OS
Mission for this direct safety-boundary repair; native mission owner-touch
count is not applicable. Codex performed the reproduction, patch, and checks.
