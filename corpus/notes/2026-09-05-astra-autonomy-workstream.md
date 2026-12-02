# Astra review and autonomy improvement workstream

Owner: Codex, at Brian's request, 2026-09-05.
Branch: `codex/astra-autonomy-improvements`.
Worktree: `/Users/owner/.codex/worktrees/agent-os-astra-autonomy`.
Starting main: `cd28e0cc21ebeaf0a40141c8f2a275baa7604960`.

## Goal and completion

Current scope, superseding trial execution below: Brian stopped the trials on
September 5 and then requested completion of everything except the trials.
Retain the frozen artifacts and existing direct results. Do not submit native
attempts, concurrent-delivery trials, or failure scenarios without new approval.
Claude confirmed that Goal-acceptance stages 1–2 and the redundant-start repair
are not started, remain in its lane, and have not been handed off. Its next
expected work date is September 6; this is intent, not completion evidence.

Complete the approved review, five improvements, four initial comparative
attempts, parallel-delivery trial, and two isolated failure scenarios. Merge
focused changes and verify applicable live behavior. Report failed trials and
unknown measurements honestly. Never change acceptance to manufacture success.

## Ownership and coordination

Claude's `claude/brain-autopilot` session owns Brain, delegation, canary, and
Goal-acceptance stages 1–2 until it explicitly hands them off. Codex owns
diagnostics, cost/timeline reports, receipt investigation, trial evaluation,
and one owner-recovery measurement improvement. Agree before overlapping edits.
Shared handoff: `/Users/owner/.local/state/agent-os-v1/operator/astra-workstream-handoff.md`.
Claude acknowledged through the shared file after Brian passed its path.
Claude retains Brain/delegation/canary and Goal-acceptance stages 1–2, to follow
its active claude-recall zero-touch trial. Codex claimed scoreboard.py and its
tests for recovery measurement; no service producer edit is needed.

One writer per file. At most two workers/reviewers alongside the coordinator.
Use the existing landing lock. Check current main and Claude's branch before
landing. Never restart or change Claude's active work to clear an experiment.

## Implementation and proof

1. **Astra review:** trace a successful, failed, and genuinely stalled mission
   using current source and recorded events. Audit encountered instructions.
   Keep at most three additional findings with reachable conditions, consequence,
   decisive evidence, smallest repair, and a disproof. Independently adjudicate
   once; implement only confirmed repairs. No arbitrary file-size cleanup.
2. **Cost report:** read-only CLI text/JSON, mission id and optional graph path;
   reuse usage normalization and lineage. Separate planning, execution attempts,
   and review; include source ids, known totals, coverage, and unknowns. Do not
   change the scoreboard's existing execution-only metric. Test missing prices,
   retries, deduplication, and fixture reconciliation.
3. **Timeline report:** use existing events/analytics for planning, observed
   capacity waits, execution, verification, review, and delivery. Preserve
   attempts, unknown causes, and unfinished intervals. Distinguish elapsed time
   from concurrent activity. Test overlap, retry, absent timestamps, and ongoing
   activity. No new HTTP API, UI, or database migration for either report.
4. **Receipt investigation:** correct the previous invalid loader target; compare
   isolated and grouped receipt tests. Inspect dependency identity and leaked
   state. Repair only a proven cause, preserving rejection checks. One bounded
   diagnostic pass may end inconclusive with commands and retained evidence.
5. **Acceptance:** coordinate existing queued Goal-acceptance stages 1–2 with
   Claude; no duplicate Ideas. Verify bound-commit execution, interrupted jobs,
   no duplicate effects, and failed/missing proof separate from merged state.
6. **Recovery effort:** count accepted explicit owner-requested pipeline recovery
   once using its existing action/event boundary. Separate internal actions and
   transport retries; preserve historical unknowns. Coordinate service/scoreboard
   ownership. Do not infer human minutes from elapsed timestamps.

## Trials

Freeze the harness revision, common source snapshot, specs, and independent
acceptance checks before model attempts. Use private disposable repositories
without runtime state, credentials, or private logs. Run cost and timeline once
each through Agent OS and a direct CLI: four attempts, same Astra model,
reasoning, tools, specs, and checks. Verify model-setting support first; never
silently substitute. Keep generated candidates isolated and grade before merging
the chosen implementation. Count Codex rescue work as operator intervention.

Record correctness, elapsed time, operator minutes, interventions, observed
usage, cost coverage, scope violations, and initial setup separately. Preserve
failures and incomplete attempts; no unrecorded reruns. Publish the four-attempt
comparison before follow-on tests. It is directional, not statistical proof.

Then run both tasks concurrently on a fresh target baseline, and run unavailable
dependency and denied-action scenarios on disposable targets. Check integration,
unrelated work preservation, latency, truthful diagnosis, and authorized recovery.
Never inject faults into production providers, credentials, hosts, or services.

## Landing

For each change use focused behavioral proof, `git diff --check`, and existing
required gates. Broaden only for concrete new concerns. Merge through locked
focused PRs; activation stays behind the canonical deployment gate. Verify live
behavior where applicable. Documentation/standalone CLI changes need no restart.
Do not declare the goal complete while implementation, trials, or the Claude
acceptance dependency remains open. Other origination/trust/sensor queue items
are outside this workstream.

## Evidence and status

| Item | Status | Evidence / next action |
| --- | --- | --- |
| Goal and fresh worktree | Complete | Created from cd28e0cc; Codex goal active |
| Claude ownership | Acknowledged | Shared note reserves Brain to Claude; scoreboard claimed by Codex |
| Astra mission review | Complete | One proven quota defect repaired; Brain finding handed off |
| Receipt investigation | Closed, inconclusive | Corrected mixed run passed twice; no speculative patch |
| Frozen trial specs and acceptance | Complete | Two specs and eight independent checks; implementation absent baseline |
| Cost and timeline implementations | Merged | PR #883, cbf5f1c0; shared snapshots, 10 product checks pass, real graph read proved |
| Recovery measurement | Merged, activation pending | PR #881 merged as dd48b1d1; 12 focused tests pass |
| Goal acceptance | Dependency, both queued in live graph | Claude owns stages 1–2; neither Idea has linked work in latest snapshot |
| Initial comparison | Two direct attempts complete | Both pass; Agent OS arms await live PR #882; see astra-trial-results note |
| Parallel / safe failure trials | Not started | Follow initial comparison |
| Merge and live verification | In progress | Quota PR #880 live on eb9b2244; later release gate still running |

Canonical `/api/v1/readiness` proved ready at 2026-09-05T18:37:17.671Z on
cd28e0cc, exact build, compatible schema, complete startup canaries, and six
healthy engines. `/readyz` is not the readiness endpoint.

### Review evidence

- OpenCode run 01m17gyzv6k6wa00veb0ext48h failed with MonthlyLimitError:
  "Your workspace has reached its monthly spending limit of $200". The quota
  classifier returned None. Another OpenCode attempt started 2.74 seconds after
  collection and failed the same way. One narrow signature plus actual provider
  frame and negative coverage fixes classification without changing cooldown or
  recovery authority. PR #880: 2a66b879, merged as eb9b2244. Three focused quota
  tests passed; root inspected the diff. Live activation remains pending.
- Successful mission 01M1MQVPTDVM61X5N1AT44SPG3 reached MERGED on September 3.
  Brain called start after approval had already launched it; action
  01M1MR19MEDM0KP0EQP9X7JFV0 incorrectly recorded continuation_failed. Exact
  refusal was run.state_invalid: RUNNING. Handed to Claude; no Brain edits.
- No active stalled mission was present. Historical run
  01m1fje7hq0k60w9rsvbfvzvkw ran 5408.567 seconds with an expected duration of
  1200. It exited with incomplete simulator proof, not a proven hang. Current
  supervisor deliberately treats that field as expected duration; the phrase
  "run continues to its budget" in service.py is misleading. No hard termination
  or retry-policy change is justified by this observation.

### Receipt diagnostic closure

The earlier loader WorktreeInspectionHardeningTests does not exist. Its current
target is WorktreeObservationFaultTests. Corrected mixed runs passed twice:
13 tests in 57.715 seconds and 13 tests in 51.109 seconds. No cause reproduced;
no receipt or test-isolation code was changed. Reproduction:

```sh
task_state=$(mktemp -d)
AGENTOS_STATE_ROOT="$task_state" PYTHONPATH="$PWD:$PWD/tests" python3 -m unittest -v \
  tests.test_git_inspection.WorktreeObservationFaultTests \
  tests.test_auto_merge.MechanicalRedeliveryBaselineConflictTest \
  tests.test_prospective_merge_gate.ExactHeadReceiptAdversarialTest.test_receipt_rejects_candidate_dependency_cwd_output_and_shape_drift
```

### Trial feasibility and frozen checks

The live planner's canonicalization assigns model and execution_effort from
compose_routing_decision, replacing fields in the imported spec. Explicit engine
selection does not pin a model. The analytics-read-side policy chooses Codex,
model=null, effort=high. The resolved CLI is 0.146.1; neither its bundled nor
refreshed catalog lists gpt-6-astra. No candidate attempt or provider charge was
started. Asked Brian to choose a supported Sol comparison or authorize adding
explicit model pinning and updating the CLI. Shared configuration is untouched.

Cost spec: `2026-09-05-cost-trial-spec.md` beside this file. Timeline spec:
`2026-09-05-timeline-trial-spec.md`. Independent checks:
`tests/test_mission_cost_acceptance.py` and
`tests/test_mission_timeline_acceptance.py`. All eight baseline checks fail
explicitly because the candidate CLIs do not exist. Missing implementations
cannot pass the bad-input checks by accident. These are pending experiment
fixtures, not a passing product change; do not land them in main until the
implementation passes. Root inspected both specs and the fixture contracts.

Frozen SHA-256 values before any candidate attempt:

| File | SHA-256 |
| --- | --- |
| Cost spec | 36d819b17be1132092fffe8b496e9543c1e5cc6a910478a3c8b417c0c905d74b |
| Timeline spec | d0944a1c6f8b075655e221cb000c5bea8c5cd94ea7ca07c42ad4ddf267b29f9f |
| Cost acceptance | ca5c9fc1b6e9b94c555fe0a3f148c1cfe5e0c913042a1e20969c084097227297 |
| Timeline acceptance | 2c930740da628a8ad5ca1b597d4c1d17cb574d0670121f3c430c43e7e9f31993 |

### Recovery measurement: smallest implementation

The existing producer already records enough evidence. Use the coherent chain
Decision(kind=pipeline_recovery, run_id, pipeline_episode) --decides--> Mission,
Answer(choice=resume, approver, pipeline_episode, provenance.creator)
--answers--> Decision, and Run --produced--> pipeline.recovery_answered
Event(decision_id, choice, actor). Validate the bindings and count distinct
Decision IDs, not HTTP calls. Ignore recovery.pipeline_resumed and internal
actors. Conflicting or absent facts remain unknown, not attributed owner effort.
Historical coverage is unknown because there is no instrumentation-start marker.
The projection trusts the authenticated identity persisted at the action
boundary; it cannot re-authenticate historical actor strings.

Only scoreboard.py and its tests need change. This avoids adding another Event
kind or service branch. Claude has acknowledged; Codex claimed these files in
the shared note. Cover deduplication, non-resume/internal exclusions,
incoherent actor/mission/run binding, and historical unknowns with focused tests.

Implementation is in PR #881, commit 09a33157. It adds
director_effort.recovery_interventions with observed_count, mission_count,
by_actor, and unknown historical coverage. The prior unknown placeholder stays
compatible and now explains the actual coverage gap. Root reviewed the source
bindings against delivery.py/service.py and fixed malformed stage handling.
Twelve focused director-effort tests pass; git diff --check passes. Only
scoreboard.py and tests/test_scoreboard.py changed. No JS/Swift consumer of
these fields was found; no consumer state, action, push, or rendering changed.
PR #881 merged as dd48b1d1 after root verified its exact head and focused diff.
The existing #880 gate was still running; neither gate nor live service was
interrupted. Canonical deployment must prove and activate the newer commit
before the metric can be called live.

### Authorization and release repair

Brian authorized Astra execution pinning and the CLI upgrade. The host already
had CLI 0.153.4 installed by Claude; Codex verified that executable's version
and that its bundled catalog lists gpt-6-astra with high reasoning support.
No duplicate upgrade was performed. The model-choice blocker is cleared.

The #881 deployment failed the scoreboard structure ratchet. Codex extracted
the director-effort projection into agentos/director_effort.py, preserving
behavior and leaving the ceilings unchanged. Twelve director-effort tests and
all fourteen structure tests passed. Landclean also passed routing-ledger and
structure checks and pushed 5220bd2f13418cad6fdc01eb53a8acfa0f2db186 to main.
Claude was notified that its Astra planner landing can proceed. Deployment of
the repair and explicit Mission execution-model pinning remain to be verified
and completed before the comparative trials.

### Earlier blocking audit (resolved model decision; historical)

PR #882 merged as d9ccc3fc760f515cb11ebcf7c2d79443f3f6ddc3. Owner-authored
spec.model with explicit execution_engine=codex is now retained in Conversation,
the authoritative routing decision and approval digest, and executor argv.
Invalid inputs fail before graph writes; ordinary model proposals cannot set
the override. All 15 submit-spec tests passed, and one independent Astra review
found no actionable issue. No shared routing-policy or transport change.
Canonical deployment is still required before live Agent OS trials use the pin.

The explicit model decision has remained unanswered across four goal turns.
Both independent repairs are now merged; all remaining candidate work depends
on the controlled-model choice, Claude's retained acceptance work, or completion
of the running canonical release. No safe implementation step can clear those
dependencies. Goal is blocked pending Brian's choice of a supported Sol trial
or authorization for explicit Astra execution pinning and the CLI upgrade.
Do not silently substitute models or change shared configuration. Claude also
confirmed that CLI 0.146.1 rejected Astra as requiring a newer version.
The running release process is not cancelled or classified as failed.

Latest live observation at 2026-09-05T18:45:02.815Z still served cd28e0cc while
the canonical gate for eb9b2244 was running. Dependencies and all six canaries
were healthy, but readiness returned 503 because its 278.211ms observation
exceeded the latency SLO. This is not proof of activation or a provider outage.
No restart, gate bypass, or latency-threshold change was made. Recheck canonical
attestation and readiness before claiming the quota repair is live.

### Authorized trial execution: current evidence

Release 7328dde9 finished red on corpus retrieval and hermetic registration,
not the repaired capture test. PR #885 merged as
767b217bc52c2c68ef27182f4c6ec0e875180133: the fixed corpus evaluation now uses
September 5, matching the refreshed CLI documents; all cases and thresholds
remain unchanged. A short Agent API overview restores canonical-contract
retrieval. test_brain_autopilot remains in the full suite but is no longer
classified hermetic after its new state-root fixture. Five focused corpus and
marker checks plus six manifest checks passed, including future-source
exclusion, clock independence, and missing-excerpt rejection. Canonical
deployment and the native trials remain unproven.

Further release repair: d9ccc3fc finished red on the already-fixed map and
MachineCellVerificationLifecycleTests returning empty stdout. The latter
passed once in isolation, but a deterministic delayed-pump test reproduced
actual evidence loss: finish closed the capture reader before its drain thread
ran. PR #884 (7328dde9e492ac2c60db024ecf5cfa8c37865f3b) drains available bytes
within the capture limit before closing, then joins before reading/hashing.
Three deterministic drain checks, machine-cell receipt, runaway-output receipt,
14 structure checks, and six manifest checks passed. No ceiling was raised.
The same PR registers the three report test modules omitted from #883, which
otherwise caused a later candidate to fail gate inventory immediately.
Both were Codex integration omissions; the capture race was proven separately.
Native trials still await canonical activation of this repaired main.

Release correction: the 5220bd2f gate finished red because the extraction
omitted director_effort.py from architecture_modules.json. All local shards
passed; Fly reported architecture_contract.module_map_missing_modules for that
exact path. A 22-line module entry fixed the omission. All 13 focused
architecture-contract tests passed, and landclean's structure lane passed.
Correction 4a6fa9bd0e67383bb3784ba5cd9b8b9e7243bda4 is on origin/main.
The deployer had already selected d9ccc3fc before this landing; that older
candidate does not contain the correction. No running gate was interrupted.
Wait for exact activation of 4a6fa9bd or a verified descendant before native
trials. This was an integration omission in Codex's extraction, not a Fly fault.

Brian's authorization resolves the historical model blocker above. The installed
CLI is 0.153.4. The explicit execution pin is merged in PR #882 but not yet live.
At 2026-09-05T20:50:59.495Z readiness was ready on eb9b2244, with all six engine
canaries healthy. The canonical gate for 5220bd2f remains in progress; no restart
or bypass was performed.

Trial root: /Users/owner/.local/state/agent-os-v1/analytics/astra-trials-WvIHay.
All four candidate checkouts start at seed
718e7892bf0cd35ff822b12e19a538eaca367034. Frozen inputs and submission bodies are
under frozen/. Two direct attempts run Astra/high on CLI 0.153.4, without network,
user rules or production remotes. Their execution overlaps, so elapsed-time
comparisons must disclose concurrent host load. Private Agent OS target repos
have Actions disabled. Neither native mission has been submitted: wait for the
live execution pin and verify the imported routing decision before approval.

The direct timeline attempt exited zero after 206.516 seconds, without rescue
or rerun. Root independently ran its five frozen acceptance tests: all passed.
Only tools/mission_timeline.py and tests/test_mission_timeline.py were added;
git diff --check passed. This is fixture success, not a live product claim or
complete code review. The CLI rejects nonempty WAL files through the existing
read-only opener. The direct cost attempt subsequently exited zero after
370.236 seconds. Root ran all three frozen acceptance tests successfully.
Both candidates preserved frozen test hashes and added only permitted files.
The partial comparison is saved in 2026-09-05-astra-trial-results.md.

Evaluation limitation to adjudicate after initial attempts: the cost fixture
hashes SQLite SHM sidecar bytes while its writer remains open. Ordinary SQLite
readers can change coordination bytes without changing durable graph data.
The frozen requirement may therefore reward unnecessary custom WAL parsing.
Do not alter the frozen tests mid-attempt or ship such a parser solely because
it passes. Record any later protocol correction and rerun explicitly.
