---
title: Repository audit execution checklist
source: repo
fetched: 2026-11-07
topics: repository audit, file purpose, incremental delivery, pilot, coordination
kind: research
corpus_status: current
applies: planning, execution, verification, review
paths: corpus/research/2026-11-07-agent-codebase-audit-proposal.md
---

# Repository audit execution checklist

Brian authorized execution on November 7, 2026: create the complete checklist,
begin and coordinate with Claude. On November 8 he directed continuous
completion of the remaining work, gaps and file definitions. Report progress
at meaningful steps; the earlier checkpoint pauses are superseded.

**Completion: full file-purpose coverage and optional maintenance integration, with the qualification limits below.**
The 22-file catalog, lookup and committed-change advisory are implemented.
The comparison stopped after 26 valid sessions: 25 accepted outcomes and one
incorrect assisted answer. The planned 48-session study remains incomplete.
No new workflow gate or runtime policy was enabled. On November 8 Brian chose
to proceed with the full file-purpose audit while keeping assistance optional.

This is an evidence checklist for the accepted
[audit plan](../research/2026-11-07-agent-codebase-audit-proposal.md).
The existing graph remains authoritative for Builds, requirements, and their
runtime status. This checklist does not enqueue future steps or give an agent
permission to advance past a requested pause.

## Reporting and completion rule

At each checkpoint, report the delivered behavior, actual proof, failures or
uncertainty, changed files, current owner boundaries, and next bounded step.
Continue the accepted work after each report. Keep independent writers and
runtime ownership coordinated. Stop for an actual authority limit or a material
decision, rather than requesting permission again at every batch.

## Research already completed

- [x] Inspect current repository structure and retain the full baseline path census.
- [x] Research repository comprehension, documentation, context, coordination, and verification techniques.
- [x] Obtain an independent proposal review and incorporate its four substantive findings.
- [x] Make a specific purpose for every tracked file a required final deliverable.
- [x] Test local session-log analysis and phrase families with positive and negative controls.
- [x] Require measured benefit and preservation of successful work before promoting any new blocking check.

Evidence: the linked proposal, its
[independent review](../reviews/2026-11-07-agent-codebase-audit-proposal.md),
and the [log-analysis trial](../research/2026-11-07-session-log-analysis-pilot.md).
Research completion is not implementation completion.

## Checkpoint 0 Coordination and regression baseline

- [x] Create an isolated pilot worktree at `d619c52ddd8f00c575aad34812a963a753e1110c`.
- [x] Send the scope and file-ownership note to the active Claude session.
- [x] Read Claude's explicit ownership response and confirm it directly.
- [x] Check the actionable backlog for overlapping audit work. The read returned 46 rows; a queued reports/test migration overlaps future test files and must be rechecked before editing them.
- [x] Freeze six regression cases covering planning, late failure/recovery, and maintenance.
- [x] Inspect the selected fixtures and confirm that the tests use temporary state, mocks, or scripted transports without production effects.
- [x] Run all 15 selected checks through `tools/operator.py prove` and retain the real child exit codes.
- [x] Freeze six separate future agent-task briefs and rubrics; keep them outside participant input and record their digest.
- [x] Record what this baseline proves and what remains untested.

| Case | Current behavior preserved | Checks | Result |
| --- | --- | ---: | --- |
| P1 | The unconfirmable-criteria check rejects unsupported criteria without flagging ordinary criteria | 2 | Pass |
| P2 | Qualified proof routes work; proofs with no suitable host are refused early | 2 | Pass |
| L1 | Trusted proof survives metadata changes/deletion; valid same-change tool coverage works | 3 | Pass |
| L2 | Valid retained candidates resume without rerunning the engine; mismatched candidates remain refused | 2 | Pass |
| M1 | Factory refresh cadence, failure retry, and restart scheduling work in fixtures | 2 | Pass |
| M2 | Old reports are stale/reportable; fresh reports remain usable and quiet | 4 | Pass |

**Result: 6/6 cases and 15/15 checks passed.** All six runner exits and child
exits were zero. The six invocations took 52.174 seconds in total; the retained-
candidate recovery case accounted for 48.396 seconds. These are local fixture
results, not deployed behavior or evidence that the new catalog improves agents.

Artifacts:

- [Frozen baseline cases](../research/repo-audit-pilot/baseline-cases.v1.json)
- [Observed baseline results](../research/repo-audit-pilot/baseline-results.v1.json)
- [Reserved task commitment](../research/repo-audit-pilot/reserved-tasks.v1.json)
- Private detailed logs and reserved rubrics:
  `/Users/owner/.codex/artifacts/repo-audit-phase0-20261107-n5dri72t/`

The six future tasks have not run. Their fixture/command preflight is required
before model trials. Existing regression tests are development controls; they
must not be presented as held-out agent performance.

## Checkpoint 1 First file-purpose catalog

- [x] Re-read current main, relevant graph work, and Claude's active ownership before edits.
- [x] Select about 15–30 files around Graphmart and the required planning/proof paths; list dependencies outside the selected set.
- [x] Read each selected file and its relevant callers, tests, documentation, and runtime contracts.
- [x] Define one specific, evidence-supported purpose and supporting requirement/role per file.
- [x] Record ownership, lifecycle, dependencies, generated/upstream provenance, and relevant proof.
- [x] Keep existing field authorities; expose one unified view without duplicating independently editable facts.
- [x] Implement a bounded purpose/dependency lookup using existing repository facilities.
- [x] Demonstrate missing, duplicate, stale, and unsupported records while preserving valid records.
- [x] Check that the original regression baseline still passes where affected.
- [x] Package the working lookup and evidence for normal landing; pause after the delivery result.

Delivered in the checkpoint 1 candidate:

- A [22-file catalog](../research/repo-audit-pilot/file-purpose-catalog.v1.json):
  eight records resolve existing module facts; fourteen own supplemental facts.
- A [read-only lookup](../../tools/file_purpose.py) with text/JSON output,
  source and meaning bindings, direct relationships, feature provenance,
  diagnostics, and explicit partial scope.
- Fourteen source-evidenced field corrections across seven existing module
  records. The module inventory and existing proof lists are unchanged.
- Twenty-seven focused fixture tests. The final relevant proof run passed
  **117 tests**, and the checkpoint 0 replay passed **15/15**.
- Independent review found two issues: a malformed record hid valid results,
  and unknown proof metadata could misrender or crash. Both were corrected;
  the reviewer confirmed the five original reproductions now pass.
- The full working-tree inspection reported 22 matching review bindings with
  no catalog diagnostics in about 0.1 seconds locally.

The code landed at `74fe9c916a9178b37886f07f846e9f80d0836d1e` through the normal
operator path. All 16 local landing lanes passed. Fly preparation was unavailable,
so that path explicitly deferred `test_release_gate`, `test_server`, and
`test_test_impact` to the deployment gate. Those native checks are not claimed
passed here. Inspection of the published checkout still reports 22 matching
review bindings and no catalog diagnostics. No live deployment is claimed.

Claude's concurrent handoff-summary landing subsequently changed the architecture
map and server evidence. The lookup identified three affected review inputs.
Codex inspected that diff, confirmed the selected purposes, Pulse route and
reports-plane integration were unchanged, and refreshed only those bindings
against `720f8381`. The catalog again reports 22 current bindings. This was a
real concurrent-change detection and revalidation, not an automatic restamp.

See [usage](../research/repo-audit-pilot/README.md) and
[checkpoint evidence](../research/repo-audit-pilot/checkpoint1-evidence.json).
The evidence records a SQLite cleanup warning from the baseline replay and
the limits of the measurements. These results do not establish better agent
outcomes, full semantic correctness of the 22 files, or live runtime health.
Two source-documentation mismatches remain visible in the catalog's limits;
their runtime/runbook files remain in Claude's lane.

The new lookup, its tests, catalog, and usage document have explicit purposes
in their docstrings/usage documentation. They are not counted among the 22
pre-existing reviewed files. Whole-repository coverage still includes them.

## Checkpoint 2 Change requirements in observation mode

- [x] Use the existing changed-file manifest and impact planner.
- [x] Define relation triggers, required actions, source reasons, proof stages, and completion evidence.
- [x] Cover add/edit/rename/copy/delete, generated artifacts, schemas, documentation, and runtime resources.
- [x] Preserve trusted obligations when candidate metadata is removed or rewritten.
- [x] Recompute against the composed candidate; preserve unaffected evidence and expose incomplete impact coverage.
- [x] Test mixed artifact changes and concurrent schema/consumer changes.
- [x] Show valid changes do not gain unjustified obligations or broad-suite fallbacks.
- [x] Measure added warm-check latency against the agreed pilot budget.
- [x] Package the advisory result and evidence for normal landing, then pause after the delivery report.

The existing `plan_release_impact` now attaches `change_requirements` to its
ordinary result. `tools/release_gate.py --plan` carries that field without a
new execution path. The adapter reads the manifest's exact committed base and
head. Its errors remain advisory. The original selected checks, missing-proof
reasons and blocking decisions are preserved.

The report names direct follow-up actions, source records, proof references,
review or operational stages, and completion evidence. It keeps base facts
when candidate metadata removes them. It distinguishes changed input bytes
from changed review claims, so unchanged verified evidence remains reusable
and a digest update alone cannot close a review.

The implementation landed at `0359c5114a8f045f66114cb07ae74ef5a4f09b91`.
All 18 local landing lanes passed. The standard runner deferred
`test_test_impact` and `test_workflow_profiles` to deployment because Fly
preparation was unavailable. Those gate-context runs are not claimed passed.
The separate local `test_test_impact` run is included in the proof below.

**The main local proof run passed 229 tests**, including 28 new disposable-Git cases
and the normal release-plan transport. **All 15 frozen baseline checks passed.**
Independent review found two issues: legacy catalog labels caused false
operational advice, and digest-only restamps could hide review work. Both were
fixed; the reviewer confirmed seven targeted reproductions now pass. The four
incorrect current catalog labels were corrected, and older base revisions
remain supported. No broader second review was performed.

The first landing was refused by the existing Mission-field census: two
catalog `limits` reads raised its count from 315 to 317. The catalog now
validates its required field and reads normalized facts directly. The census
and its ceiling are unchanged. **All 41 follow-up checks passed**, covering
29 catalog cases and all 12 Mission-contract checks. The next checkpoint
must include the existing release-wide checks early with its focused proof.

Added advisory time across three fixed historical manifests was **1.28–2.73
seconds per warm run**, below the predeclared ten-second budget. This measures
the added committed-file reads and JSON validation, not behavioral tests or
agent performance. All 22 purpose lookup records have matching reviewed
bindings after the integration update.

At the start of this checkpoint, Claude reported a real checkpoint-1 regression
from PR #1617's gate. The exact traceback showed Python importing
`tools/operator.py` instead of the standard library module during CLI startup.
The initial stale-binding explanation was wrong. Codex reproduced the failure
with `python3 -S`, fixed startup and strengthened the test. The repair landed
separately at `095ced23e07a774b874fce0b1de256540c3c2770`; 27 focused tests and
all seven selected landing lanes passed. Catalog freshness remained advisory.

See [usage and relation rules](../research/repo-audit-pilot/README.md) and
[checkpoint 2 evidence](../research/repo-audit-pilot/checkpoint2-evidence.json).
The evidence records the SQLite cleanup warning from the baseline replay.
Coverage remains the selected catalog and its direct relationships. Unknown
paths and limits are explicit. These results do not establish complete impact
coverage, improved agent outcomes, or live runtime health. Checkpoint 3 has not
started.

Claude's concurrent PR #1617 merge changed `spec_gate.py` and its tests while
landing composed this candidate. The lookup identified the affected record.
Codex inspected the diff, updated the limitation describing test-pass claims,
and refreshed the source and test evidence. The 15 baseline checks and the
three new criterion-proof controls passed on the published composition.
All 22 review bindings are current after that narrow update.

## Checkpoint 3 Agent comparison

- [x] Preflight every reserved task and its disposable execution environment before any model run.
- [x] Preserve the frozen tasks; retire any used for tuning into the development set and replace them before evaluation. No task was used for tuning.
- [x] Run the current-workflow condition before exposing its participants to the treatment. Every participant was fresh.
- [x] Run fresh sessions using the new catalog/assistance on matching revisions and budgets. Completed 26 of 48 planned sessions; the early stop is explicit below.
- [x] Include the actual supported model families; record versions and tools available. Full Codex sample and one Claude pair; not complete cross-family coverage.
- [x] Keep evaluator rubrics and verdicts outside participant input and writable scope.
- [x] Compare correct outcomes, failed attempts, rework, operator corrections, unnecessary questions, and time for the executed sample.
- [x] Inspect false positives and successful recoveries as well as failures.
- [ ] Revise the bounded pilot if it adds failures or unjustified refusals; do not expand to compensate.
- [x] Publish paired results with uncertainty and an expansion decision, then pause.

**Decision: do not expand.** The
[results and limitations](../research/repo-audit-pilot/checkpoint3-results.md),
[session table](../research/repo-audit-pilot/checkpoint3-session-results.csv),
and [frozen protocol](../research/repo-audit-pilot/checkpoint3-protocol.md)
record the evidence. All 24 Codex outcomes passed; the assisted condition had
one recovered test-selector mistake while baseline had zero targeted incidents.
In the Claude pair, baseline passed and the assisted answer incorrectly called
a non-blocking warning an enforced block. That answer failed an original
criterion despite passing tests.

The matched task-success loss disqualifies expansion. Also, zero baseline
incidents in both Codex repeats make the required two-repeat wins unattainable
with only one extra repeat allowed. The remaining 22 Claude sessions cannot
change that promotion decision. Early stopping was not predeclared; this is
a disclosed deviation, not a claim that all 48 sessions ran. An earlier Claude
attempt is retained but unscored because the recorder failed after execution.

Independent verification covered all 26 valid submissions with 28 isolated
commands and 286 passing tests. One answer's interpretation was still wrong.
The coordinator's setup and recording defects are recorded separately from
model mistakes. No pilot code was tuned using these answers. Further pilot
revision is unperformed; a single observed loss does not establish its cause.
At that comparison checkpoint, expansion remained held. Brian later authorized
the full purpose audit with optional assistance; the comparison result remains
unchanged.

## Checkpoint 4 Maintained Graphmart operation

- [x] Reuse Claude's implementation and release evidence; do not start a competing repair.
- [x] Verify the deployed commit contains the required repair.
- [x] Verify the running reports plane, useful output, consumer response, and source/report freshness evidence with the stated input-freshness limit.
- [x] Prove startup, missing/stale report, failure and recovery transitions in disposable environments.
- [x] Observe the next normal scheduled refresh after deployment through retained plane status and changed output.
- [x] Verify the accountable recovery route and that clearing requires recovery evidence in the deployed classifier and disposable pager proof.
- [x] Distinguish output freshness from input-data freshness and record any remaining gap.
- [x] Publish the maintained-operation result and continue the accepted full audit.

[Checkpoint 4 findings](../research/repo-audit-pilot/checkpoint4-results.md):
the November 9 walk started at 01:05:10 UTC and finished successfully at
01:17:55 UTC, producing a changed report. Pulse returns HTTP 200 and ready.
Deployed `ea3be75c` contains the alert-recovery repair. Its read-only classifier
probe retains alerts on unknown/stale-running observations and clears on ready.
All 38 focused disposable checks pass with actual exit 0.

This proves one normal refresh and the tested recovery behavior. The start time
matches the due time within 3.27 seconds; no separate trigger receipt was
available. Actual notification delivery/clear and independent source-input
freshness remain unproven. No live failure was injected or manual refresh run.
The delayed observation occurred at 17:32 UTC after Codex's usage-limit
interruption; it is not presented as continuous monitoring. Runtime ownership
remains with Claude. The broader audit remains unfinished and continues under
Brian's November 8 instruction without checkpoint pauses.

## Checkpoint 5 Exhaustive audit in bounded batches

- [x] Record Brian's option 2: complete the full file-purpose audit with optional assistance and no new blocking rules; retain the negative comparison result.
- [x] Cover every tracked source, test, fixture, tool, configuration, container, schema, web/native file, document, plan, research record, generated artifact, license and asset in the closure snapshot.
- [x] Give each path a specific purpose and disposition, with explicit source-read limits and no invented unknown-owner assignment to a person.
- [x] Record relevant direct producers, consumers, dependencies, effects, recovery and proof references. Preserve the original pilot's stronger valid relationships.
- [x] Reconcile purpose claims against source and selected tests; separately reproduce and repair concrete behavior defects.
- [x] Inspect exact duplicates and retirement candidates, preserving distinct consumers, licenses and historical evidence rather than deleting by age or byte equality.
- [x] Repair justified defects with focused negative and valid controls; share duplicated installer rollback without changing schedules or authority.
- [x] Reconcile concurrent source changes and later additions against the original baseline; update hashes only after source review.
- [x] Report meaningful progress and continue under Brian's continuous-completion instruction.

The original baseline has 2,681 paths. All are accounted for. The closure index
also includes the new shared installer helper and the audit's own bookkeeping.
Live counts and uncovered paths are computed by the lookup from the observed Git
inventory; the inventory's recorded counts are a dated audit snapshot.

Read scope is explicit: large source, test and history files received structural
inventories and selected bodies; binary assets received format, provenance and
appropriate content inspection. This is complete file-purpose coverage, not a
claim of exhaustive line-by-line semantic or security certification. The first
33 purpose gaps were resolved, 151 canonical definitions were reconciled, and
the confirmed behavioral findings were repaired on main with focused proof.
No file was shown wholly unused in a way that justified deletion.

## Checkpoint 6 Ongoing maintenance and closure

- [x] Connect the full index to the existing optional lookup and committed-change advice, preserving ordinary proof selection and base obligations.
- [x] Compute current lookup coverage, feature labels and affected-change views from authoritative records; keep recorded census counts explicitly historical.
- [x] Keep all new advice nonblocking. Exercise valid/invalid inputs, preservation controls and lookup overhead; no blocking rollout was promoted.
- [x] Keep phrase and semantic session-log findings advisory until complete episodes and outcomes corroborate them.
- [x] Retain a reproducible session-analysis workflow with source bounds, speaker identity, deduplicated incidents, unanswered-question handling and successful controls in the linked trial and maintenance guide.
- [x] Check every tracked closure path for a valid current purpose binding, an explicit audit-metadata declaration or the exact instruction alias.
- [x] Resolve the confirmed in-scope defects with code and proof rather than documentation alone.
- [x] Report the actual 26-session comparison separately from functional and coverage results; the unfinished 48-session design and absence of measured agent benefit remain explicit.
- [x] Verify the requested live Graphmart cycle and deployed alert recovery, with input-freshness and real-notification limits retained.
- [x] Publish the full catalog, maintenance instructions, evidence and qualification limits through the existing landing path.

[Coverage and maintenance](../research/repo-audit-pilot/batches/README.md) is the
current entry point. The private task record retains exact proof logs, source
reconciliation, screenshots and the pushed publication identity. Source changes,
fixture proof, on-main publication and live behavior remain distinct claims.
The index does not silently approve stale evidence, execute its named tests or
turn generic links into stronger runtime obligations.

## Coordination agreement with Claude

The active Claude session acknowledged the coordination note and supplied an
explicit file list. Codex confirmed receipt directly; Brian did not need to
relay it. The messages identify Codex as their author and are coordination,
not new answers to Brian's pending operational decisions.

Codex owns this checklist, its audit proposal and log-analysis research,
`corpus/research/repo-audit-pilot/`, and the new lookup/test. Current worktree:
`/Users/owner/.codex-workspaces/worktrees/file-purpose-pilot-20261107`.

For checkpoint 1, Claude explicitly confirmed that
`agentos/architecture_modules.json`, `tests/gate_manifest.json`, and
`agentos/release_checks.py` had no in-flight edits from its lane. It accepted
either landing order through the existing lock. Codex changed only targeted
module facts and the lookup's normal proof registration in those files.
Two bounded agents inspected the 22 files and then wrote disjoint code/data
files. A third agent independently reviewed the finished implementation.

Coordination also exposed a valid-case problem in Claude's proposed preflight
rule: purpose-only edits to existing module rows need no new feature claim.
Claude acknowledged the over-block and added that control while narrowing its
candidate (`dcb36271`). Codex inspected the correction without editing Claude's
files. Its separate landing/proof remains Claude's responsibility.

Claude retains these active areas:

- `agentos/feature_registry.py`, `docs/FEATURES.md`, `tools/feature_status.py`, and their tests.
- `docs/runbooks/` and `tests/test_runbooks.py`.
- `tools/operator_core.py`, the core-sql/stack-dump/codex-login portions of `tools/operator.py`, and their tests.
- `AGENTS.md` and `CLAUDE.md` map changes.
- Graphmart, `agentos/graphmart_incremental.py`, the reports plane, core supervisor serve startup, watchdog factory-report checks, monitor registry, progress activity, and their tests.
- `corpus/plans/2026-11-07-repo-knowledge-system.md` and its associated knowledge research.
- The current iPad work, Swift files, UI tests, iOS proof captures/manifests, and supporting fixtures.
- Its already-authorized cards, merges, release, roadmap queueing, and Brain-resume actions.

Claude will record deployed commit, Pulse age, factory-report check, and reports-
plane evidence in the Progress section of its knowledge-system plan. Codex
will verify that evidence before claiming a live result. Reading those files
is permitted; writing overlapping files requires renewed coordination.

Each side uses the existing landing tool and lock. No service restart, policy
change, or intervention in the other's running work is part of this checkpoint.
