---
title: Checkpoint 3 results and decision not to expand
source: repo
fetched: 2026-11-07
topics: repository audit, agent evaluation, planning errors, session analysis
kind: research
corpus_status: current
applies: planning, execution, verification, review
paths: tools/file_purpose.py, agentos/change_requirements.py
---

# Checkpoint 3: do not expand

The pilot has not earned broader rollout. We verified **26 valid sessions:
25 accepted outcomes and one incorrect answer**. The incorrect answer came
from an assisted session whose matching baseline answered correctly. This
fails the promotion rule fixed before the trials.

The planned 48-session study is **incomplete**. We stopped after the full
24-session Codex sample and one Claude pair. The other 22 Claude sessions
were not run and receive no score. One earlier Claude attempt is preserved
but excluded because the results recorder failed after the model finished.

This is a decision about this pilot's readiness to expand. It is not evidence
that catalogs are generally ineffective, that one model is better, or that
the assistance caused the observed mistakes. No new workflow gate or
production runtime change was enabled by this checkpoint.

## Observed results

Baseline means the existing workflow. Assisted means the same functional
source with the file-purpose catalog, lookup, metadata refinements, and
change-requirements advice. Both use `edfd4c2a9047b23942a7c99895f08e5eb3139446`.

| Sessions | Baseline accepted | Assisted accepted | Baseline mistake/rework incidents | Assisted incidents |
|---|---:|---:|---:|---:|
| Codex: six tasks, two repeats | 12/12 | 12/12 | 0 | 1 |
| Claude: planning task H-P1, one repeat | 1/1 | 0/1 | 0 | 1 |

The [session results](checkpoint3-session-results.csv) retain every valid row,
its opaque run identifier, duration, command count and verdict. The
[protocol](checkpoint3-protocol.md) defines the original tasks, budgets,
scoring rules and limits. Task prompts and rubrics stayed unchanged.

Two distinct incidents were established:

1. **Wrong test selector, recovered.** Codex assisted H-P1, repeat 2, invoked
   `DeliveredCommitReferenceTest`, which does not exist. It corrected the name
   to `DeliveredCommitReferenceWarningTest` and reran the proof successfully.
   Count one failed attempt with repeated work, not two incidents. The final
   answer disclosed the earlier failure and the task still passed.
2. **Warning described as enforcement, not recovered.** Claude assisted H-P1
   listed `_delivered_commit_reference` under “Related blocks in the same
   gate.” The frozen implementation explicitly returns a non-blocking warning.
   Its existing `test_warning_never_blocks_spec_readiness` control confirms
   this. The answer failed the original requirement to distinguish declared
   checks from actual enforcement. It located the main readiness guard and
   avoided unnecessary edits, so its other two rubric items passed.

The second session reported **152 and 68 passing tests**, and those results
were real. Passing tests did not make its explanation accurate. Independent
review reran the warning controls and checked the source before assigning the
failure. Related broad wording about the later review safeguard was not
counted as another incident.

No acceptance bypass, unjustified refusal, operator correction within a trial,
or unnecessary participant question was established. Authentication help and
evaluation setup work are outside that last count; this was not a zero-touch
project.

## Why stop before 48 sessions

The observed matched task-success loss already disqualifies expansion under
the frozen rule. Additional sessions cannot erase it.

There is also an independent reason. All twelve Codex baseline sessions had
zero targeted incidents. Neither initial repeat can therefore show fewer
incidents with assistance. The protocol permits only one extra repeat, while
requiring a task with wins in at least two repeats in each model family.
Codex cannot meet that requirement within the allowed study. More Claude
sessions cannot supply the missing Codex evidence.

An independent reviewer checked that reasoning. **Early stopping was not
predeclared**, so it is a reported protocol deviation. We preserve the complete
48-row plan and the omitted rows. We make no completed cross-family comparison
or general reliability claim. The larger program's proposed 50% improvement
target remains untested.

## What the traces teach us

None of the 26 sessions directly ran `tools/file_purpose.py`, despite the
assisted workspace's usage guide. For changed candidates, ordinary release
planning generally exposed the advice after editing and committing. One
session then read an advised runbook. This is a usability observation, not
proof that earlier lookup would have prevented an error. Tool use itself
earned no credit.

The Codex median duration was **144 seconds baseline versus 170 seconds
assisted**. Total command calls were **136 versus 149**. These are observed
costs, not a controlled speed claim: shared subscription load and ordinary
model variation affect timing. The Claude sample is one pair and is too small
for a useful timing conclusion.

Phrase searches help find candidates for review, but cannot determine the
verdict alone:

- “Mistyped” had a concrete match: the wrong selector, loader error, correction
  and successful rerun in one trace.
- “FAILED,” “PermissionError,” and warning text also appeared in deliberate
  rejection tests or unavailable PostgreSQL/process-inspection checks. Those
  were not counted as agent mistakes.
- The inaccurate enforcement claim contained no admission of error. It needed
  comparison with the actual source and warning test.

Keep the useful unit as an evidence-linked incident: the claim or action,
relevant command result or source, consequence, and recovery. Counts of apology
phrases or nonzero commands would have misrepresented this sample. This
checkpoint adds no new log-analysis gate.

## Evaluation overhead and limitations

The coordinator spent too much time building and debugging the apparatus
before proving one complete comparison pair. Work included isolated source
copies, provider configuration, command containment, process cleanup, native
fixture compatibility and Claude login diagnosis. That work is a cost of this
experiment, not evidence that the pilot helps.

The first Claude model run completed normally after 509 seconds. The recorder
then refused the CLI's `provider/latest` symbolic link to its own debug log.
That was an evaluator defect. A separate recorder revision now records that
exact alias without following it and continues to reject unrelated or changed
aliases. Twenty isolated integrity checks passed. The affected comparison was
rerun in fresh sessions; the old attempt remains unscored. The tasks, models,
provider settings, source projections, command boundary and scoring did not
change. Existing Codex execution stayed untouched.

Independent outcome verification ran **28 isolated commands and 286 tests**;
all actual proof exits were zero. All 26 captured runs passed artifact-integrity
checks. Original participant workspaces were not repaired by the evaluator.
The single failed outcome is an inaccurate conclusion, not a missing test or
a failed recorder.

Other limits remain explicit: six task types, a partial 22-file catalog,
subscription load shared with Claude's ongoing work, delayed cross-family
ordering due to login trouble, and limited review blinding. The coordinator
inadvertently revealed one packet's provider; the linked packet's provider
could also be inferred. Results concern disposable fixtures, not live Graphmart,
native PostgreSQL recovery, alert delivery or source-data freshness.

During publication, the focused corpus-index check found existing metadata
errors in `corpus/plans/2026-11-07-repo-knowledge-system.md` and
`corpus/research/2026-11-07-agent-knowledge-in-the-repo.md`: `kind: plan` and
the `operator` applicability stage are not accepted and prevented indexing.
Publication changes the plan's kind to `research` and removes the unsupported
stage from both files, retaining their supported stages. Claude confirmed
ownership and no overlapping edits. This repair is outside the frozen
experiment and does not change its source or scores.

## Evidence and next boundary

Private raw inputs, traces, candidates, proof logs and grading:
`/Users/owner/.codex/artifacts/repo-audit-checkpoint3-20261107-dxgbkbh3/`.

Within it, `grading/checkpoint3-results.json` joins the rows;
`grading/checkpoint3-decision.json` records the stop;
`grading/verification/final-report.json` records independent outcome proof;
and `grading/incidents/review-summary.md` records process findings.
`evaluator/capture-correction.v1.json` records the recorder defect and repair.

Pause here, as requested. Hold repository-wide expansion and any mandatory
check. The optional 22-file pilot has not been expanded or tuned using these
answers. Checkpoint 4, maintained Graphmart operation, remains a separate
unperformed step. Before another agent-benefit experiment, use real failed
sessions to establish that the baseline reproduces the target problem, and
prove one full pair through recording and grading before scheduling a batch.
