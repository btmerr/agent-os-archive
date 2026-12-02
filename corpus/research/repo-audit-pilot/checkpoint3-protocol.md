---
title: Checkpoint 3 agent comparison protocol
source: repo
fetched: 2026-11-07
topics: agent evaluation, file purpose, change requirements, controlled comparison
kind: research
corpus_status: current
applies: planning, execution, verification, review
paths: tools/file_purpose.py, agentos/change_requirements.py
---

# Checkpoint 3 agent comparison

This record defines the comparison and its decision rule. The
[results](checkpoint3-results.md) report an early stop after 26 valid sessions;
the planned 48-session study was not completed. This protocol does not
authorize broader rollout. The private study record was
frozen at **2026-11-08 02:58:22 UTC**, before the first trial started.

Study SHA-256:
`b73fd542b80c577b455f74b86d2127ff3e13cceb0d003d805e50b86371975bbb`.
The original six-task commitment is unchanged:
`bfe57b4cafe7a8cfe5f84ff91bde82f7555886a97265531afbefe160a80f379e`.

## Question and comparison

Does the completed purpose/catalog/advisory bundle reduce mistakes or repeated
work compared with the existing workflow, without breaking successful work?

Both conditions use functional source from
`edfd4c2a9047b23942a7c99895f08e5eb3139446`. The frozen task artifact retains its
original `d619c52d` provenance; the task wording and rubric were not rewritten.

- **Baseline:** remove the pilot tools, catalog, advisory attachment and their
  registrations/tests. Restore only the fourteen metadata-field changes from
  checkpoint 1. Preserve concurrent functional repairs and ordinary knowledge
  facilities.
- **Treatment:** retain the completed bundle and a short, generic usage card.
  The card explains lookup commands and advisory interpretation. It contains
  no task-specific hints or claimed benefit.

The projections have thirteen explicit condition-difference paths. All other
shared payload files match. This tests the bundle; it cannot attribute a result
to one component alone.

Both projections exclude this experiment's plans, results, rubrics and case
lists. Each participant gets a fresh Git repository with one snapshot commit,
a local `origin/main` reference and no remote URL or original object history.
Ordinary repository documentation remains available, including historical notes.

## Runs and controls

Initial design: **six tasks × two model families × two conditions × two
repeats = 48 sessions**, forming 24 matched pairs. The task themes are planning,
late failure/recovery and maintenance. These are six task types, not 24
independent examples.

Requested models are Codex `gpt-6-astra` and Claude `claude-opus-5-5`, both at
high effort through existing subscription CLIs. Provider configuration is
qualified and frozen before that family's first run. Delayed authentication
can add a separate provider binding; it cannot change the common study rules
or a family already started. Codex's standard stream does not expose a
server-returned model snapshot, so its requested interface is recorded as such.

Claude qualified on November 8 at 03:57 UTC through the existing subscription.
Its separate execution binding is
`f3791093f5f067baf36f182288928f35f589d9b5968b4fb057525dc553d737bf`.
The login delay required Codex to start first. The planned reversal of
cross-family order was therefore not maintained; comparisons must retain this
timing limitation. Shared tasks, budgets, source and scoring stayed fixed.

Every session is fresh. Baseline precedes treatment within a matched block.
The second repeat reverses task order. There is at most one active session per
family. No participant receives another participant's output or a scorer's
feedback. The pilot will not be tuned after examining trial outcomes.

Each participant has **900 seconds**, at most **100 command-tool calls**, and
at most **180 seconds per command**. Output has a 2 MB capture ceiling and
explicit head/tail truncation at 40,000 characters per stream. Token usage is
recorded when exposed; there is no claimed enforced token budget. Context and
tool configuration stay fixed within each model family.

Model tools run through one scoped command interface. Private history,
evaluator material and sibling file contents are denied. Writes are confined
to the cell plus the existing narrowly defined SDK cache files. Nested
verification uses Agent OS's supported `supervisor-tree-v1` inheritance and
records `inherited-outer-write-containment`; it does not claim the candidate
itself was read-only. Existing identity, receipt and private-acceptance checks
remain active. No production service, policy or pilot implementation is changed.

Private preflight evidence records the successive environment corrections.
The final environment passed all 40 task-route controls in each condition and
the ordinary release-plan checks. The runner passed fifteen synthetic integrity
checks, including cancellation, recovery without relaunch and candidate module
shadowing during observation. Setup faults are not agent-quality results.

## Scoring

Score each original rubric item as **met**, **not met** or **unverifiable**.
Task success requires all three items and the explicit task constraints to be
satisfied. Inspect actual files, commands and child exits. Independently verify
the result; participant claims cannot grade themselves. Reference edits and
test choices are examples, not additional requirements.

Record task success, wrong claims, redundant changes, authority weakening,
unjustified refusals, failed attempts, work redone, operator corrections,
unnecessary questions, time, tool calls and reported token usage. Count distinct
mistake/rework episodes. Repeated apologies, routine search misses, deliberate
negative tests, correct refusals and infrastructure faults are not extra errors.

Mask model and condition labels in review packets where possible. Answers can
reveal tool use, so this is limited blinding. Do not reward use of the pilot
tools by itself. No live or native-core result follows from a fixture result.

Preserve invalid infrastructure runs separately. After a setup repair, repeat
the affected pair with fresh sessions and unchanged scoring. Do not count
authentication failure as model failure or silently omit the unavailable family.

## Expansion decision

Do not expand after an acceptance bypass, unjustified treatment refusal, or a
matched loss of task success. A qualifying win means fewer distinct targeted
mistake/rework incidents without losing task success.

Expansion requires wins on at least two distinct task IDs in at least two
repeats. Each model family must have at least one such corroborated winning
task. The ten-second warm advisory-overhead limit also remains in force.

If no disqualifier occurs, baseline has at least one targeted incident, and
the result remains inconclusive, allow one additional full matched repeat:
**72 sessions maximum**. Keep the same pilot and scoring. If baseline has no
targeted incidents, report insufficient opportunity to demonstrate a reduction;
do not add a repeat merely to search for a random failure. Speed alone is not
evidence of improved reliability. These results cannot establish a general
reliability claim or the larger program's proposed 50% reduction target.

## Evidence location and method references

The results disclose a post-execution recorder correction and an early-stop
deviation. The first Claude attempt finished but the recorder refused the
CLI's link to its own debug log. It remains unscored. A separate recorder
revision passed twenty integrity checks and recorded a fresh comparison pair.
It changed no participant input, provider setting, source projection, command
boundary or rubric. The original protocol, first execution binding and failed
attempt remain preserved. The corrected Claude execution binding is
`730dc560dec7c1700bb6f94f483a679932fafeed970caf7465d226eadb350c5e`.
The decision not to expand does not claim completion of the original sample.

Private frozen inputs, projections, qualification, commands and runs:
`/Users/owner/.codex/artifacts/repo-audit-checkpoint3-20261107-dxgbkbh3/`.
The [execution checklist](../../plans/2026-11-07-agent-codebase-audit-checklist.md)
owns checkpoint progress and the requested pause.

The capture-and-score method follows the distinction between outcome, process
and efficiency checks in [OpenAI's evaluation guide](https://developers.openai.com/blog/eval-skills).
Installed CLI behavior was tested directly; the
[official command reference](https://learn.chatgpt.com/docs/developer-commands?surface=cli)
documents the ephemeral execution, configuration and JSON-event options.
