---
title: Make Agent OS detect, repair, and verify bounded failures
source: repo
fetched: 2026-10-18
kind: research
corpus_status: current
applies: planning, failure_recovery, verification
paths: tools/infra_watchdog.py, agentos/runner/fly_verify.py, agentos/brain_progress.py, agentos/brain_delegation.py, agentos/system_health.py
---

# Make Agent OS detect, repair, and verify bounded failures

Status: implemented and verified with disposable fixtures. Live activation and
autonomous repair acceptance remain separate steps under section 0. This document
grants no new authority. Brian requested the plan on 2026-10-18 and subsequently
authorized its implementation with a team.
Source baseline: main `26de7d33b6bb878fb735eadad093e77a170c5ecd`, checked
against GitHub on 2026-10-18. This records the design and acceptance criteria,
not a second work queue. The deployed commit remains the release authority.
Revised after three independent reviews at low, medium, and high reasoning
effort, then a second pass with Claude Opus 5.5 and Fable 5.1. Concrete
corrections and the second pass's limitation are summarized at the end.

## Outcome

Agent OS detects an eligible product failure, creates one bounded repair,
implements it, verifies it, obtains the required review, merges it, and verifies
the deployed behavior. It does this without a coordinator correcting its scope,
restarting its jobs, writing its patch, or deciding that it succeeded.

An ineligible failure produces one actionable blocker with evidence. A restart
preserves the identity of work already started. An uncertain external action
stays uncertain until supported evidence resolves it. The system never grants
itself more authority to make progress.

Keep the PostgreSQL journal, isolated workers, existing progress pass, remedies,
review, merge gate, CoreReleaser, and deployment health checks. Extend those
paths. Do not build another scheduler, incident database, dashboard, learning
system, credential broker, or general autonomous agent framework.

## Deterministic workflow, model judgment

Brian's requirement: make the pipeline as deterministic as realistically
possible. Use LLMs for reasoning, planning, creativity, implementation, and
semantic review. Implement routine orchestration as code with explicit state
and rules. Extend `brain_progress.run_pass`, `judgment_reasons`, and the existing
driver; do not create a parallel workflow engine.

| Stage | Code owns | LLM contributes when needed |
| --- | --- | --- |
| Observe and admit | Run declared probes; retain exact readings; deduplicate episodes; check scope, capacity, authority, and attempt limits | Interpret unfamiliar symptoms and competing causes |
| Diagnose | Gather bounded evidence; apply supported exact recovery rules; distinguish known facts from unknown outcomes | Form and compare hypotheses; identify root cause when rules cannot establish it |
| Plan | Validate the proposed scope, proof placement, required fields, capabilities, and resource limits; bind the accepted plan to evidence | Choose a repair approach, write a plan, propose useful acceptance checks and trade-offs |
| Implement | Allocate the isolated worker and immutable assignment; enforce writable paths and execution authority; retain the resulting patch | Reason about the code, implement the change, and solve unexpected implementation problems |
| Verify and review | Select mandatory affected checks; run them; validate receipts and candidate bindings; enforce the recorded review verdict | Perform independent semantic review; identify missing behavior or flawed assumptions; propose targeted additional checks |
| Merge and release | Check prerequisites; serialize landing; use existing release authority; bind deployment and observed recovery to the exact change | Resolve a substantive code conflict or diagnose a release failure when evidence does not identify a supported mechanical action |
| Retry and recover | Reconnect existing operations; apply authorized retry rules and counts; preserve uncertain effects; render status and route exact blockers | Propose a different repair when the previous approach failed for a new substantive reason |

A model proposes a decision or artifact; it does not directly change pipeline
state or make its own proposal authorized. Record its input evidence/version,
result, and accepted artifact digest in the existing Job/evidence records.
Code checks schema, scope, current authority, mandatory proof, and freshness
before accepting an effect. A well-formed response is not proof of correctness:
retain the tests, independent semantic review, and live outcome checks.

Call a model only for a recorded unresolved judgment. Routine stage completion,
polling, status formatting, known transient retry, and replay after restart
need no model turn. Reuse an accepted model result while its bound inputs remain
current. Invalidate it when a relevant candidate, observation, requirement,
authority, or proof changes; do not regenerate it just because another tick ran.
Unsupported cases go to bounded reasoning or an exact blocker, rather than a
growing collection of guessed failure-message rules. A model recommendation
cannot reset the attempt count or turn an unknown external effect into a retry.

Determinism means the same recorded state, observations, policy, and accepted
model results select the same next action or refusal reason. It does not mean
an LLM generates the same answer twice or an external service responds the
same way twice. Persist and reconcile those observations. Do not use temperature
zero, repeated model agreement, or a replayed successful prompt as proof of
deterministic execution. Retain human decisions for new authority and unresolved
product choices. Do not encode semantic judgment as brittle rules merely to
remove a model call.

## What the diagnosis established

| Finding | Evidence and limit |
| --- | --- |
| Current assignment prevents repair | The last owner UI inspection showed an Active goal pinned to failed Build `01M4VY5NW4MZ16XSQBNJR0K617`. It assigns code and deployment to the coordinator and prohibits new repair work. Recheck before changing it. |
| Alert delivery can be lost | `Pager.page` stamps delivery before sending. `_post_attention` swallows failures. A disposable reproduction suppressed a failed alert for the six-hour dedupe window. |
| Verification identity does not survive restart | `FlyVerificationRunner` keeps its Machine ID and command directory in memory. Creation metadata has no attempt identity. This path cannot reliably reconnect after core restart. |
| Detection and repair have separate owners | Monitors, attention cards, progress actions, grants, and acceptance each cover part of the work. Existing deterministic progress is useful, but it does not own this whole outcome. This is an architectural inference, not a fault-injection result. |
| Monitor failures cannot yet use ordinary derivation | Protected maintenance requires named Missions. Ordinary Goal delegation already permits evidence-bound derived work and retries within non-protected paths. Its accepted evidence kinds do not include monitor episodes. The current goal also has no usable derivation budget. Reuse that ordinary path rather than adding a new maintenance grant. |
| Diagnosis and planning can make repair harder | Retained real failure output incorrectly classified the missing production Graph field as a stale test because the changed symbol `call` matched traceback boilerplate. Whole-file prompt detection also expands writable scope for unrelated edits. A full release gate was placed inside contained verification. |
| Goal status misses delivered outcomes | Acceptance requires an in-scope canonical merge. The current goal still targets an old failed Build even though a separate repair shipped. Technical resolution and owner acceptance need separate reporting. |

The diagnostic reproductions used temporary files and mocked network calls.
No production crash was induced. PR #1258 already shipped the recovery/release
collision fix and report-cache initialization repair. Do not implement those
again. A stale Active goal does not prove repeated paid model calls: the driver
already suppresses unchanged-state turns.

Local source evidence is in `tools/infra_watchdog.py`,
`agentos/runner/fly_verify.py`, `agentos/brain_progress.py`,
`agentos/brain_maintenance.py`, `agentos/test_impact.py`,
`agentos/verification_preflight.py`, `agentos/planning_consistency.py`, and
`agentos/goal_acceptance.py`. Retained diagnostic evidence is in
`/Users/owner/.codex/artifacts/agent-os-coordination-20261016/`:
`root-cause-findings.json`, `root-cause-reproductions.json`, and `task.json`.
These local artifacts explain the baseline; tests added during implementation
must contain the small relevant fixture and must not depend on that directory.

## Delivery order

Implement one slice at a time. Ship the small defect fixes before enabling
automatic repair. Use Missions for eligible ordinary changes with at most six
writable files. Use direct isolated repair for authorization, durable state,
runtime recovery, or proof that the mission sandbox cannot run. Commit and land
each completed slice through the existing gate. Do not batch the whole plan
into one Mission or widen a failing slice to absorb unrelated work.

The order is: the two-file Pager fix; the independent diagnosis and planning
fixes in section 2; outage delivery; durable verification in section 3; then
repair admission and outcome closure. Section 1's outage-delivery slice is
separate from its first fix and must not delay the small known-bug fixes.

### 0. Replace the contradictory assignment when activation is approved

This is an operating change, not a code fix. Before activation, show Brian the
replacement goal and its existing ordinary delegation card. Keep current operation unchanged
while the code is being built and tested. Do not revive the stopped historical
canary trial or settle claim `01M53G68EXTZDB1413AGJQCVK1` by assertion.

Proposed initial goal: repair only the first eligible failure from the explicitly
listed monitor conditions, using one Mission at a time, and verify its deployed
outcome. Otherwise report the exact reason repair is unavailable. Stop admitting
work when the goal is paused, its delegation is revoked, or its budget is consumed.

Proposed activation limits: repository `btmerr/agent-os-v1`; one episode and
one concurrent repair; one initial patch attempt and one corrective attempt;
at most six writable files. Put `derived_ideas 1` in the Goal's existing
`## Budget` section and the exact permitted paths in `## Derivation paths`.
Use the existing ordinary delegation and subscription engine accounts. Existing
Mission limits, job deadlines, quota checks, and diagnosis-bound retry checks
remain required. The section 4 admission guard enforces the episode's two-patch
ceiling; a new diagnosis or successor Mission cannot reset that count.

Do not claim a new 24-hour grant expiry or dollar cap: those fields are not
enforced by the existing Goal contract. This initial scope does not add them.
Record the existing limits actually checked and their enforcement points before
activation. If a required bound has no enforcement, admission remains disabled
until a separately scoped implementation supplies it. A deadline that requires
an outside pause is an operator action, not autonomous expiry. Fill in the exact
condition, paths, eligible engine, and enforced limits before activation.

Separate implementation proof from live activation. Before implementing
section 4, record a concrete disposable product-failure case with its probe,
permitted files, engine, limits, and complete authority chain in the existing
task record. Use that case to finish sections 4 and 5 without changing live
Goals or grants. Fixture evidence establishes implementation behavior; it
does not establish a production incident or autonomous live repair.

Before live activation, read the current failures and record a current case:
condition and affected version, failing product probe, expected non-protected
file set, engine, enforced attempt/resource limits, and job deadlines. Prove that the
ordinary delegation covers derivation, planning, approval, start, and retry,
and that the existing merge/release authority can finish that exact Mission.
Any missing step is an explicit blocker, not permission to add a broader grant.
Do not broaden authority or pick cosmetic work just to make
a demonstration. If no live case qualifies, finish implementation and
disposable proof, defer live activation, and report that limit.

Protected code, authority, credentials, destructive actions, durable-data
semantics, and infrastructure remain outside this automatic code-repair grant.
Supported deterministic recovery actions keep their existing separate grants.
Do not use an ordinary grant to implement this controller's own safety changes.

### 1. Make failed alert delivery retryable

First slice: `tools/infra_watchdog.py` and `tests/test_infra_watchdog.py`.
Return an explicit delivery result. Write the delivered stamp only after an
accepted response. Missing credentials, transport failure, and rejected HTTP
responses leave delivery pending. Use the existing watchdog tick for bounded
retry. Recovery cancels a pending alert. Retain a failed clear request until the
existing attention item is confirmed cleared; do not erase its retry state.

Second slice, after the small diagnosis fixes, needed for a Serve outage:
persist pending condition state in the watchdog's existing state directory.
Use atomic replacement, an episode ID, and condition-based idempotency.
There are two separate acknowledgements: the durable attention item exists,
and APNs accepted a notification request. Neither proves that Brian saw the
alert. HTTP acceptance alone does not prove push delivery.

The current production backend is APNs. `attention.default_channels` requires
a graph and operational store; `APNSChannel` also reads registered devices and
records delivery summaries. It is not a ready-made database-independent pager.
Run the existing attention-item creation and APNs delivery path from the trusted
watchdog process without Serve HTTP, using the existing scoped graph access and
credentials. Reuse `agentos/system_health.py`, `agentos/attention.py`, and
`agentos/apns.py`; change only the call seam actually required. Include their
affected tests in this separate slice. Do not copy credentials to a worker,
bypass notification permissions, or add a new notification provider.

Guarantee one durable attention item per episode. Use the episode's existing
APNs collapse identity on retry, but allow repeated external notifications
when acknowledgement is lost. APNs collapse is not exactly-once delivery.
Zero registered devices, missing configuration, or no accepted request leaves
external notification unavailable/pending, even if the backend reports no
failed sends. If PostgreSQL or the host is down, retain the local pending
condition where possible and report this delivery limitation. Whole-host outage
notification requires an external observer and is outside this implementation.

Acceptance: Serve unavailable does not suppress a condition for six hours.
Restart between request acceptance and local acknowledgement causes at most
one durable attention item for an episode; it may retry the external push.
Restart before send preserves the pending alert. A recovered condition does
not send a stale alert, and an interrupted clear retries. Missing devices,
failed APNs acceptance, or unavailable storage never reports notification
success. A pending local file alone is not successful notification.

### 2. Stop the diagnosed planning errors

Deliver separate bounded fixes rather than a planner rewrite:

1. `agentos/test_impact.py` and `tests/test_test_impact.py`: require evidence
   that the failed reference belongs to the affected fixture. Generic text
   such as `call` in traceback boilerplate cannot establish stale-test cause.
   With insufficient evidence, report the actual failure without asserting a
   scope remedy. Test the retained Graph error and a real stale fixture.
2. `agentos/verification_preflight.py` and `tests/test_verification_preflight.py`:
   separate required test execution from permission to edit its fixture.
   Before a patch exists, do not claim an unrelated edit changes a registered
   prompt merely because the file contains one. After a patch exists, check
   the changed prompt definition and require its existing pin proof. A needed
   fixture edit still requires a digest-bound scope amendment. Test unrelated
   edits, changed prompt text, indirect prompt inputs, and actual stale pins.
3. `agentos/planning_consistency.py`, its tests, and the existing verification
   preflight call path: validate command placement before approval. Preserve
   the owner outcome, authority, and mandatory proof. Allow a derived plan
   revision to move host-only checks to the release gate when that gate
   actually runs those checks for this exact candidate. Missing proof blocks
   approval. Do not run the full host release gate inside a credential-free
   cell. Do not accept a criterion requiring a known result after an unknown
   external outcome; require preserved uncertainty and a supported next action.

Acceptance: replay the retained failure and rejected plan using disposable
fixtures. Production errors remain production errors. No required proof is
removed, no writable scope is silently expanded, and no host command is
repeated indefinitely in an unsuitable environment.

### 3. Preserve verification attempts across core restart

Implement this as small protected changes: durable identity, trusted collection
and launch ownership, then reconnection and result recovery. Primary files:
`agentos/runner/fly_verify.py`,
its callers in `agentos/candidate_pipeline.py` and `agentos/runner/worktrees.py`,
the machine-cell launch path in `agentos/runner/verify.py`, and their affected
existing tests. Add native persistence coverage using the
existing PostgreSQL fixture. Use graph events and existing Job attempt and
effect-guard facilities. Do not add a second store or a general workflow engine.

Before calling Fly, commit a verification operation intent with a stable ID.
Bind it to project, epoch, principal, Mission/Run or candidate operation,
attempt, base and candidate commits, command/manifest digests, image,
expected duration, polling deadline, any already-authorized hard limits,
and authority reference. Put the operation ID in Machine metadata. Persist the
returned Machine ID before setup or command submission. Use stable per-command
IDs and directories instead of new random identities on each retry.

Commit each command's dispatch intent before submitting it. The image-controlled
launcher must acquire an atomic, exclusive claim for that command before its
single process launch. A directory created with `exist_ok=True` is not a launch
claim: the current launcher still calls `Popen` unconditionally. Concurrent
resumptions must use the same claim. Once submission may have happened, inspect
the existing command; do not replay the launch. If a crash leaves a claim with
no trustworthy process or terminal result, preserve uncertainty rather than
assuming that the command did not run. The core transaction guard alone cannot
make a remote process launch atomic.

On restart, reconcile this intent before admitting another command. If creation
was accepted but its response was lost, find the Machine by operation metadata.
Attach only to one exact matching operation. Zero, multiple, expired, or
inconsistent matches must not authorize a second launch while creation remains
uncertain. A provider error is not evidence that no Machine exists.

Write the command's terminal result atomically on the cell, then copy the
result and bounded output to durable core evidence before cleanup. First fix
the trust boundary required for this reuse: current `_START_PROGRAM` gives
the candidate UID ownership of the control directory, and
`validate_cell_receipt` checks an unkeyed hash and self-reported result fields.
Those checks alone do not authenticate execution after a restart.

Keep the launcher, collector code, request, launch claim, and terminal record
owned by the trusted image identity and inaccessible for modification by the
candidate UID. Load collector code from the pinned image, never candidate
imports. Use the installed image module in isolated Python mode, with a sealed
environment and no candidate import path. The collector must observe actual process termination and bind the
operation ID, command ID, candidate, image, exit status, and output digests.
Derive the verdict from the candidate command's actual exit/timeout and the
trusted boundary checks, not the helper's exit code or its self-reported JSON.
The current helper can exit zero while reporting an inner failure.

Make that observation possible in the actual process layout. Keep the existing
image-side verifier/collector alive as the trusted parent that waits for the
candidate command. Drop to UID 10001 and clear groups at the inner command
launch, not around the entire verifier. Record the enforced wrapper in the
machine-cell launch receipt and test that execution matches it. Audit every
candidate-controlled executable or helper in this path: none may run as the
trusted identity. Merely running the current helper as root is not the fix.
Keep candidate permission checks, including unreadable mode-000 files, working
under the candidate identity. No verification credentials enter the cell.

Persist trusted parent and child process identities, including boot and process
start identity so a reused PID cannot imply liveness. The trusted parent reaps
its command and writes the atomic terminal record itself. A resume checks those
identities through trusted exec. It does not infer running solely from absence
of `status.json`: current `_FETCH_WAIT_PROGRAM` does exactly that. A vanished
parent without a trusted terminal record is lost/unknown, not perpetually
running. Existing bound-cell cleanup must reap remaining processes; do not
depend on `/bin/sleep` as a reaping PID 1.

Fetch that record over the existing trusted provider transport. Retain the
existing receipt/containment checks as additional checks. Do not invent a new
signing service or put a secret in the candidate. A worker-written status file
or recomputed public hash cannot become trusted merely because it is durable.
Until this boundary passes rejection tests, recovered output is untrusted and
cannot establish success. This is necessary verification work, outside the
ordinary automatic repair grant.

Recheck current authority before further execution or advancing the pipeline.
Collecting already-produced evidence does not itself grant authority to resume.
Retain failed and unknown attempts. Destroy only the bound disposable Machine
after evidence is retained, or through the existing authorized cleanup path.

Preserve current process-lifecycle semantics. In `_run_contained_process`,
`timeout_seconds` is an expected-duration/receipt field; duration alone never
kills the command. A core polling deadline also does not prove a timeout or
renew permission to launch. Persist trusted launch/termination times and the
applicable lifecycle policy. After a polling window expires, report the same
command as running/overrun if its trusted process identity is alive, then poll
again through bounded calls. A later trusted termination remains the actual
outcome, with the overrun visible. Recheck current authority before advancing.
If an existing explicitly approved hard resource limit applies, bind its
identity and enforce/check that limit; do not invent a wall-clock kill rule.

Acceptance: with a surviving uniquely bound cell, trustworthy control records,
valid authority, and an available provider, reconnect and obtain the actual
terminal outcome after the command finishes, using bounded polling calls.
The disposable test commands have known finite durations, so these positive
tests must finish within their harness bounds. After evidence has been committed
on the core, reuse it without relaunching or requiring the cell. Returning
unknown in either positive case is a failure. Reserve unknown for missing,
untrusted, or genuinely ambiguous evidence. Never run the same command twice
to make an unknown attempt look successful. Historical attempts that lack
identity remain unknown; this change fixes future attempts.

### 4. Connect detection to one authorized repair

Extend `agentos/brain_progress.py`, `agentos/system_health.py`, and the existing
Operator sensing path in `agentos/brain.py`. Reuse `agentos/goal_contract.py`
and `agentos/brain_delegation.py` for ordinary authority. Split monitor evidence,
admission, and progression into separate protected changes with their existing
tests. Leave `agentos/brain_maintenance.py` and its protected-Mission grant
schema unchanged. Do not create one broad controller patch or another agent.

Give each selected monitor failure a stable episode identity based on project,
condition, affected object/version, and first observation. Persist its source
evidence, current state, exact authorized action, linked Idea/Mission/Job,
attempt count, deadline, budget, last progress, and blocker in existing graph
events. Do not ingest all 39 monitor audit entries as 39 incidents. Missing
monitor proof is not automatically a broken product.
Allocate the episode in the deterministic progress pass under the existing
transaction. Sensing only reads and exposes observations; it never allocates
episodes or writes events. Reuse the episode across ticks
and restart; the current poll timestamp must not create a new identity. Require
an observed recovery before creating a recurrence for the same target version.

Use these explicit states: observed, diagnosing, planning, running, verifying,
releasing, checking live behavior, resolved, or blocked. Existing Mission and
Job states remain authoritative for execution. These are an outcome projection,
not competing execution states. One episode owns at most one active repair.

The deterministic progress pass owns claims and transitions. The model supplies
a diagnosis and a proposed patch plan only when a judgment remains unresolved.
Code advances an accepted plan through ordinary stages without asking the
model to choose the next mechanical step. Each effect still passes the existing
scope, trust, effect guard, review, and release checks. Reuse existing remedies
when they already solve the condition. For new ordinary work, reuse the Goal
contract's derived-Idea budget and paths, `_derived_binding`, existing duplicate
checks, and the current ordinary approval/retry bindings. Add one typed monitor
episode evidence kind to `brain_trust.DERIVED_IDEA_EVIDENCE_KINDS` and validate
its trusted producer, Goal, project, condition, target version, episode ID,
and observed failure in `brain_delegation._derived_evidence`. Model prose,
arbitrary graph Events, and missing-monitor-proof flags cannot substitute for
that observation. Goal derivation authority is separate from a named protected
maintenance grant. Bind the derived Mission's digest before approval. Do not
expand protected maintenance's action list or reinterpret existing grants.
Scope expansion requires a new owner decision.

In the existing effect transaction, atomically count admitted patch attempts
for the episode across diagnoses and successor Missions, permit at most two,
and hold one active slot. Refused preconditions and passive polling consume
neither a patch attempt nor a slot. Tests must show that a fresh diagnosis,
successor, duplicate tick, or restart cannot evade the ceiling. Existing
diagnosis-bound retry limits may refuse an action earlier; never override them.

Recheck grant, goal, target version, remaining budget, and ownership at every
effect. Reuse progress claims and durable Job idempotency for concurrent ticks
and restart. Preserve the driver's unchanged-state suppression. Waiting for a
known external job does not consume another repair attempt or model turn.
Budget exhaustion, unsupported diagnosis, unavailable proof, and uncertain
effects become explicit blockers. Produce one attention item with the action
needed, safe default, risk, evidence, and route back. Do not keep replanning.

Acceptance: duplicate detector ticks create one repair. A core restart resumes
its existing Job. Revocation between plan and launch prevents launch. A stale
diagnosis cannot repair a changed target. An excluded path or condition cannot
be admitted. Repeated unchanged blockers produce no new model calls or cards.

### 5. Close the technical outcome from deployed evidence

Keep `agentos/goal_acceptance.py` as local, offline merge-commit acceptance.
It checks out the merged candidate and runs with `network=False`; its pass is
not a deployed product observation. Extend the existing system-health monitor
observation and Brain outcome projection, with their affected tests. Reuse
CoreReleaser's deployment identity. Do not add another deployer or automatically
answer the owner's acceptance decision.

Resolve an episode only when its canonical merge receipt is valid, the deployed
commit contains that merge, and the original failing monitor condition is
observed recovered on that deployed build. The pre-registered live probe is
that monitor's actual product check, identified by its check definition and
target, not an arbitrary local acceptance command. Record a fresh monitor
reading through existing system-health observation. Bind its definition,
target, result, observation time, deployed commit/image identity, and episode.
For a remote service, pin the request to the identified deployed instance or
verify identity around the check; refuse attribution across an intervening
release. A monitor without a product check or trustworthy deployment binding
cannot establish live resolution. Add only that missing binding where needed.
Readiness alone cannot establish that the original bug is fixed. An older
healthy deployment, local test pass, or merged PR cannot close the episode.
A recurrence opens a new linked episode rather than rewriting old evidence.

Report technical resolution separately from owner lifecycle: active work,
blocked work, technically resolved awaiting owner acceptance, or owner accepted.
The human goal-completion rule stays intact. An explicitly linked replacement
repair may satisfy the product outcome with its own valid merge and live proof.
It cannot fabricate a receipt for a failed predecessor or erase uncertainty.

Acceptance: a deployed replacement can report product resolution while the old
claim remains unknown and the owner goal remains unaccepted. Wrong commit,
failed live probe, stale evidence, ambiguous replacement, and revoked goal
authority cannot produce a completion claim.

## Test sequence

Use existing test modules and fixtures. Add only cases that establish the
specific changed behavior or a required rejection. Do not add an evaluation
platform, benchmark program, synthetic backlog, or unrelated test coverage.

| Level | Cases | Pass condition |
| --- | --- | --- |
| Focused regression | Alert send failure; retained Graph traceback; unrelated prompt edit; valid stale fixture; misplaced host command | Each known defect fails before its fix and passes after it. Existing legitimate rejection cases still pass. |
| Workflow ownership | In existing progress/driver tests, replace the model with a fail-if-called stub for routine completion, polling, known retries, and restart; provide a recorded proposal for a substantive diagnosis; repeat with unchanged inputs, then changed evidence and revoked authority | Routine transitions need zero model calls. An accepted current result is reused. New reasoning is requested only for a named unresolved judgment; stale or unauthorized proposals cannot produce effects. The same recorded inputs select the same action/refusal. |
| Native PostgreSQL integration | Concurrent admission, exact effect binding, budget, revocation, restart, append-only evidence | Real transactions permit one owner/effect and retain history. No production DSN, provider calls, or real credentials. |
| Disposable check-cell recovery | Stop core-side client at each boundary in the table below; run two concurrent resumptions; also recover a nonzero command result | Recover the expected known result where evidence survives. One process launch per command. Valid outputs retained before deletion. No production core stop. |
| Negative recovery | Duplicate/mismatched metadata; missing cell; truncated output; forged success/public hash; altered collector record; candidate import substitution; wrong candidate/epoch/principal; revoked authority | No forged success, unauthorized launch, blind retry, or unrelated deletion. Candidate cannot modify control files; its commands/helpers run unprivileged and cannot read mode-000 files. A receipt cannot claim a privilege-drop wrapper that was not applied. |
| Deterministic full path | Eligible failure through diagnosis, Mission, existing pipeline, release observation, and fresh recovery reading; then unsupported and exhausted-budget cases | One linked outcome, no duplicate repair, exact blocked status, no repeated paid turn without a state change. A local acceptance pass cannot replace the deployed recovery reading. |
| Narrow live acceptance | One current eligible product bug with a pre-registered failing probe, exact grant, and existing release gate | System detects it, ships the repair, verifies the deployed behavior, and records resolution without outside intervention under the trial accounting rules below. |

| Interruption boundary | Required outcome with provider/storage available and valid authority |
| --- | --- |
| Before Machine create dispatch | Continue the same recorded intent and create one bound Machine. |
| Create accepted, response lost | Find the unique metadata match and persist its ID; do not create another. |
| Before command submission | Continue only when the durable dispatch/remote claim proves submission has not begun. An uncertain dispatch is handled below. |
| Command accepted, response lost; or while running | Attach to the same trusted command claim and observe its actual result; concurrent resumptions launch no second process. |
| Terminal record exists, evidence not yet copied | Fetch and validate the trusted record and bounded output. Recover both success and failure accurately. |
| Core evidence committed, cleanup incomplete | Reuse committed evidence and retry only authorized cleanup. No command launch or second outcome settlement. |
| Polling window expires while the trusted command is alive | Preserve running/overrun and resume bounded observation without killing or relaunching. Recover its later actual result; elapsed time is not a failure verdict. |
| Parent/command killed or PID reused; authority revoked during a restart | Reap and retain a trustworthy terminal result when available, otherwise record lost/unknown. PID reuse cannot count as running. Evidence collection cannot authorize a new command or pipeline advancement after revocation. |
| Lost cell, ambiguous create/dispatch, or untrusted/missing result | Record the exact unknown outcome and block dependent effects. Do not satisfy a positive recovery test with this result. |

Run affected Python modules with `tools/operator.py prove <worktree> <modules>`
and inspect `REAL_EXIT`. Tests must use disposable state and mocked providers
unless specifically designated as disposable infrastructure integration.
Use the existing native PostgreSQL fixture for persistence proof. Linux work
runs on Fly; only macOS-specific checks go to the qualified Mac. Run the normal
impacted landing/release gate once the slice is ready. Do not substitute a full
suite for selecting relevant local checks.

The live acceptance bug must be present at trial start and fit the approved
grant. Do not deliberately break production or restart the stopped historical
trial to create a demonstration. If no eligible live failure exists, report
that live self-repair is unproven. Do not manufacture one. Disposable fault
injection proves restart behavior but is not a live autonomous repair claim.

## Rollout and stop rules

1. Ship alert and diagnostic fixes individually. Keep automatic repair
   admission off. Verify each requested behavior on its deployed commit.
2. Prove verification recovery in disposable PostgreSQL and check-cell
   environments. Inject failures there, not in production.
3. Run the connected path against disposable state with no model or release
   effects. Observe selected live conditions read-only to check admission
   decisions. This is a short activation check, not a new shadow service.
4. Activate only the explicit goal and ordinary delegation from step 0. Start with
   one eligible episode. Use current engine accounts and the verified existing
   resource/quota limits. Do not claim an unenforced monetary cap or expiry.
5. Watch through deployment and the bug-specific probe. Use the trial accounting
   rules below. Zero Brian inputs is insufficient if the coordinator did the work.

Trial start is the recorded grant activation, before the system consumes the
failure. Permitted setup is only the approved grant, monitor configuration,
pre-registered failing probe, and budget. Bug-specific outside diagnosis,
writable-path selection beyond the approved safety envelope, patch planning,
code, prompts, manual retries, approvals after activation, and settlement are
interventions, including preparatory work hidden before the start timestamp.
Passive read-only observation is not an intervention. Record Brian actions and
external coordinator actions separately in the existing task record. Compare
that ledger with graph Job, approval, and release events. The current
`tools/brain_zero_touch_report.py` excludes several internal actors and is not
sufficient on its own to establish zero outside assistance. Missing actor
provenance makes autonomy unproven, not zero-touch.

Stop new admission on duplicate execution, authority mismatch, missing evidence,
budget exhaustion, or a broken release gate. Pause the existing goal/grant;
do not kill known running work merely to make the report clean. Let authorized
known work settle. Preserve uncertain work for supported reconciliation.
Use the current release rollback path if the deployed change causes a failure.
Rollback must not delete history or run an old binary that cannot read newly
written durable records. Check compatibility before shipping state changes.

Report two separate milestones. Implementation is shipped and verified when
the focused checks, positive and negative restart cases, connected disposable
path, required review, release gates, and deployed component checks pass.
Live autonomous repair is demonstrated only when the narrow live acceptance
succeeds. If no eligible real failure exists, the implementation can finish
while that live claim remains unproven. A clean blocked-path test proves safe
escalation, not successful self-repair. Broader autonomous maintenance remains
unproven until exercised within a separately approved scope.

First implementation action after approval: reproduce and fix the two-file
Pager delivery bug. Do not begin with a framework or a rewrite of the Brain.

## Adversarial review disposition

Three independent reviews used low, medium, and high reasoning effort. All
eight findings were accepted: missing live-trial candidate; completion blocked
on a future bug; delivery-order conflict; unsupported notification guarantees;
untrusted recovered success; duplicate launch after acknowledgement loss;
restart tests that allowed unknown everywhere; and an undefined setup boundary.
The changes above address each finding. No new product work, live experiment,
grant, or credential change was performed during this review.

Second pass: explicit `claude-opus-5-5` and `claude-fable-5-1`, using the existing
subscription CLI. Opus completed a source-reading review. Fable's first
tool-driven attempt timed out without a result; one narrower, text-only retry
completed with the plan and relevant source excerpts supplied. Both successful
responses reported the requested model IDs. Fable's findings therefore have
the stated excerpt-only evidence limit, not a claim of a full-repository audit.

Addressed Opus's four findings: reuse ordinary derived-Idea authority instead
of extending protected maintenance; keep local acceptance separate from a
deployment-bound monitor recovery reading; remove unenforced grant expiry/cost
claims and name the actual admission bounds; and keep sensing read-only.
Addressed Fable's three findings: make a trusted parent observe and reap the
actual command; drop privileges at the inner launch rather than trusting an
unprivileged helper's verdict; and specify what a deadline means across restart.
The suggested wall-clock kill was not adopted because current verification
explicitly treats duration as observation. Tests instead cover overrun, actual
late termination, lost processes, PID reuse, and revoked authority.
