---
title: Small before-planning context experiment
source: repo
fetched: 2026-11-09
kind: research
corpus_status: current
applies: planning, verification
---

# Result: no demonstrated incremental benefit; do not expand

Brian requested a small experiment using real logged failures, with context
supplied before planning, coordination with Claude, and no lengthy new
infrastructure. Four fresh planning sessions completed. Both baseline and
context-assisted plans met every prespecified check. No repeat or rollout was
started to search for a favorable result.

| Historical case | Baseline | Context before planning | Observed quality difference |
| --- | --- | --- | --- |
| Warning incorrectly described as enforcement | 4/4 checks met | 4/4 checks met | None |
| Factory scheduler not maintained through migration | 4/4 checks met | 4/4 checks met | None |

The first failure is directly recorded in the previous
[comparison](../checkpoint3-results.md): Claude assisted H-P1 called
`_delivered_commit_reference` blocking although it is a warning. The second
comes from the [log-analysis trial](../../2026-11-07-session-log-analysis-pilot.md),
operator session `86bfad55-fa58-42bc-aa1b-3dff533bdf77`, source lines
197095/197189. Its migration explanation is operator-reported history supported
by source inspection, not a complete independent reconstruction of the outage.

## What was held fixed

Source revision: `5dbbef2ed39fccc8e2ce0bbe15c72941e9ed1163`.
Inputs, four checks per case, order and stop rule were frozen before the first
run at `2026-11-09T21:33:13.549807+00:00`.

Both conditions received the same task, source excerpts and answer limit.
Treatment alone received unedited `path`, `meaning`, `supporting_role` and
`limits` fields from the published file-purpose lookup before the task.
No desired answer or grading rubric was supplied to participants.

The model was requested as `gpt-6-astra`, high effort, through the existing
subscription CLI. Each conversation was fresh and ephemeral. Tools, memory
retrieval, project instructions and plugin discovery were disabled using the
prior trial's launch configuration. All four streams contain an answer and
the same CLI feature warning, with no tool calls or model execution failures.
The standard stream does not attest the server-side model snapshot.

The existing Claude status session received the scope and retained runtime
ownership. Standalone Claude CLI authentication reported signed out, so this
experiment used Codex for both conditions. No login repair or credential change
was attempted.

The observability pair ran baseline then treatment. After both passed, the
second already-prespecified case ran treatment then baseline. Each run had a
180-second limit. There were no extra repeats or altered prompts after scoring.

## Scoring and costs

The coordinator scored the answers against the frozen rubric and actual source.
This was not independent blinded grading.

Both observability plans identified the real blocking check, distinguished the
delivered-commit warning, cited valid/reject tests and avoided redundant changes.
Both bounded the check's semantic coverage and separated readiness from approval.

Both factory plans targeted the native cadence, retained hourly failure retry,
explained persisted restart deadlines and interrupted-running state, named
focused tests, and proposed observing automatic cycles after release. Neither
claimed execution or equated output age with input freshness.

Baseline input usage totaled 22,300 tokens; treatment totaled 22,875: 575 more
tokens, or 2.6%. Total output usage was 1,230 versus 1,235 tokens. These are
reported model token counts, not subscription charges.

Durations were 138.53/20.07 seconds for the first pair and 21.11/21.27 seconds
for the second pair in execution order. The first run rebuilt a local transcript
metadata index; a process sample showed rollout decoding and metadata extraction.
Later runs reused that same index while retaining fresh conversations. Cold
startup and cache differences confound timing. No speed benefit is claimed.

## Decision and limits

Do not expand or make context injection mandatory on this evidence. Retain the
optional lookup. There was no observable planning-quality improvement in these
two cases, and perfect baselines left no measured error to reduce.

This tested the incremental value of purpose summaries when both conditions
already had selected source excerpts. It did not test repository discovery,
implementation, tool use, early prerequisite checks, or real-session reliability.
It also did not isolate timing alone: treatment received additional facts.
Two cases with one pair each cannot establish that context never helps.

Private reproducibility artifacts contain the protocol, exact inputs, source
excerpts, context records, launch arguments, raw streams, answer hashes, token
usage, source-based scoring and execution notes:
`/Users/owner/.codex/artifacts/preplanning-context-20261109/`.
No runtime, schedule, admission rule, or product implementation changed.

The first report landing failed because the coordinator used the unsupported
metadata stage `evaluation`; it was corrected to `verification`. This is a
publication error outside the four participant runs, retained as process cost.
