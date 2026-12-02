---
title: Benchmark hygiene for the Program benchmark
source: 2026-09-11 improvement landscape research
fetched: 2026-09-11
topics: benchmark, program bench, reward hacking, fixtures
kind: research
corpus_status: current
---

# Benchmark hygiene for the Program benchmark

Status: **dormant and not queued**

## Outcome

Before the long-horizon Program benchmark is used to compare engines or
policies, add three hygiene checks to its fixture pipeline:

1. **Hackability audit.** For each fixture, attempt a deliberately wrong
   patch (revert, stub, hard-coded expected value). A fixture whose tests
   accept it is marked hackable and excluded from headline scores.
2. **Gold-sanity gate.** Any generated or augmented test must pass on the
   known-good state before it is admitted to a fixture.
3. **Review-constraint tests.** Where a fixture derives from a real change
   with review feedback, compile at least one constraint from that feedback
   into an executable check, separate from the functional tests.

Optionally, a capped randomized suite whose ceiling is below 100%, so a
score above the cap flags cheating.

## Boundaries

- Fixture-side only. No change to engines, routing, or gates.
- Publish the hackable-fixture list with the benchmark results.
- Do not use public SWE-bench Pro instances without the September re-clean.

## Adjacent queued work

`tools/program_bench.py` and the queued long-horizon Program benchmark
`01M0XM6YJ1Q7V54BDHZ15BGD7Q` supply the fixtures. The Software Quality
Bench pilot (idea 06) is a separate real-repo pilot; this is fixture
hygiene.

Primary evidence:
[Auditing Reward Hackability](https://arxiv.org/abs/2606.16062),
[SWE-Bench Pro Verified](https://arxiv.org/abs/2609.08149),
[Faros on the OpenAI audit](https://www.faros.ai/blog/openai-swe-bench-pro-audit),
[SWE-Gate](https://arxiv.org/abs/2609.04167),
[CapCode](https://arxiv.org/abs/2606.07379).

## Evidence update 2026-09-28

Reporting conditions are now part of a published coding number, which gives
this idea a concrete minimum. The Claude Opus 5.5 page (2026-09-22, read
2026-09-28) reports Terminal-Bench 4.0 at 66.4% with a standard error of
+/-2.6 points over 5 trials per task in the Claude Code harness at xhigh
effort, and Terminal-Bench-Science 0.1 at 58.7% over 3 trials per task. It
reports no SWE-bench number at all.

So the hygiene work gains a fourth requirement beside hackability audits,
capped tests, and review-constraint tests: every fixture result records
trial count, standard error, harness, and effort level. A single-run score
without them cannot be compared across runs or models, which is most of what
a benchmark is for. The absence of SWE-bench from a frontier launch page is
also a reason not to anchor the Program benchmark's design on it.

## Evidence update 2026-10-05

The fourth requirement added last week stands, but the reason for it is
stronger than "the vendor does this now". Claude Sonnet 5.5's launch page
(2026-09-28, read 2026-10-05) reports effort level and nothing else: no
trial count and no standard error anywhere on the page, six days after the
Opus 5.5 page reported both. Its GDPval-AA, AA-Briefcase, and Chartography
rows are third-party runs carrying disclosed caveats, one of them a
pre-release deployment bug affecting structured outputs. It reports no
SWE-bench number, which does hold the earlier observation.

So reporting conditions are not a trend a reader can rely on, and the
requirement is a defense rather than a convention to follow: every fixture
result records trial count, standard error, harness, and effort level,
because the source a comparison is drawn against may carry none of them.

One addition to the hygiene list itself. The same page's footnote 2 reports
the model scoring lower on FrontierCode at Max effort than at Xhigh, because
at Max it more often ran a review skill across many subagents, producing a
timeout or out-of-scope edits in two examined cases; the benchmark
"penalizes out-of-scope changes, even if they are high-quality or helpful."
A fixture result should therefore record the effort level *and* a
scope-adherence measure — how much of the diff the fixture's criteria asked
for — because a higher score with a wider diff is not a better result on a
merge-readiness fixture, and a score that moves with effort in the wrong
direction is a signal the fixture is measuring the scaffold rather than the
model.

## Evidence update 2026-10-12

The 2026-09-28 update read one launch page as a new reporting norm. It was
one page. The Sonnet 5.5 (2026-09-28) and Haiku 5.5 (2026-10-07) pages, read
2026-10-12, report point scores with no trial count and no standard error:
Terminal-Bench 4.0 at 70.6% and 39.2%, FrontierCode 1.1 Main at 46.2% at Max
and 46.4%. Neither reports SWE-bench, as Opus 5.5 did not. So the four
conditions stay a requirement this benchmark imposes on itself; they cannot
be assumed of a number it is compared against.

One practice on the Opus 5.5 page is worth copying directly: it reproduces
the public leaderboard's score for a previous model in its own setup and
reports both figures, 51.8% against 52.3%, "within noise". A fixture that
re-runs a known baseline each time it runs can tell a harness change from a
model change. The same family of pages also shows why the harness belongs in
the record: Haiku 4.5 scores 0.0% on Terminal-Bench 4.0 beside Haiku 5.5's
39.2%, which is a model-and-harness fact, not a capability scale.

Add effort level to the recorded conditions for a second reason. The Sonnet
5.5 page states that at Max effort the model scored lower than at Xhigh on
FrontierCode, because it more often ran a review skill that fanned out across
subagents and produced timeouts and out-of-scope edits. A fixture that does
not record effort cannot see that shape at all.

## Evidence update 2026-10-19

Add the child's exit status to what a fixture records, for a reason this window
supplies directly. `claude plugin eval` passed runs the API had refused until
2.1.299 (2026-10-14); a run that ends on an API error now scores 0 without
grading and makes the suite exit 1. In 2.1.301 (2026-10-15) workflow agents
that skipped their step were found to leave the run still reporting success.

A fixture that reads a reported score, or a summary line, cannot tell a pass
from a refused or skipped run, and the two defects above show a vendor's own
harness getting that wrong in both shapes. So the recorded conditions should
carry a third outcome beside pass and fail — infrastructure refusal — and the
verdict should come from the process status, as the Agent OS execution contract
already requires of proof lanes.

Two further conditions for the same table. The effort level already on the list
keeps the prompt cache on Opus 5.5, Sonnet 5.5, Haiku 5.5 and Fable 5.1 with an
API key or subscription but not on Bedrock, Google Cloud's Agent Platform or a
Claude apps gateway, so the provider belongs beside the effort level. And
automatic model fallback on a safety-classifier flag re-runs a request on
another model and continues the session there, so a fixture that records the
model it chose rather than the model that answered can be wrong without any
error being reported.
