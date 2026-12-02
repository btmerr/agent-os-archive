---
title: Verification horizon and structured disagreement lab
source: 2026-08-25 multi-model harness research
fetched: 2026-08-25
topics: verification, code review, disagreement, calibration
kind: research
corpus_status: current
---

# Verification horizon and structured disagreement lab

Status: **dormant and not queued**

## Outcome

Extend the frozen reviewer-calibration corpus with two offline experiments.

First, compare the current independent review with a minimal reviewer-critic
protocol. Freeze the candidate while a reviewer writes numbered findings and
a critic challenges unsupported acceptance, unsupported rejection, missing
evidence, and severity. The critic and reviewer may exchange review text. They
cannot edit the candidate. A fresh executor sees only the stabilized findings
if a later repair experiment is run.

Second, measure each verifier's horizon. Run held-out and semantics-preserving
perturbation cases, then compare verifier scores with executable proof, owner
adjudication, and later escaped-defect evidence. Report calibration drift,
false consensus, signal saturation, and cases where adding review makes the
answer more confident but not more correct.

## Boundaries

- Start offline. Do not add another live review round or blocking gate.
- Keep hidden defects and adjudications out of model inputs.
- Disagreement must cite exact files, lines, commands, observations, or
  invariant clauses. Style opposition is not evidence.
- Bound the inner loop. Non-convergence is an explicit result, not a reason to
  keep spending.
- One final Agent OS authority remains. Reviewer or critic agreement does not
  merge code.
- Promote a mechanism only if held-out defect recall improves without an
  unacceptable false-block, cost, or latency increase.
- Retire or downgrade a verifier signal when its observed calibration decays.

## Adjacent queued work

The cumulative finding frontier `01M0XM6XGNTG9VXRZN2E0ARQZN`, completion
obligations, risk-selected review lenses, and current reviewer-calibration
work provide the facts and corpus. This lab tests a review protocol and signal
honesty; it does not duplicate those production contracts.

Primary evidence:
[Adversarial Review](https://arxiv.org/abs/2608.18167),
[LLM-as-a-Verifier](https://arxiv.org/abs/2607.05391), and
[The Verification Horizon](https://arxiv.org/abs/2606.26300).

## Evidence update 2026-09-11

LLM reviewers systematically reject correct code, and asking them to explain
and propose a fix makes it worse; running both original and proposed fix
against tests separates style from defect
([arXiv:2603.00539](https://arxiv.org/abs/2603.00539)). A four-tool field
test found 93.4% of findings caught by exactly one tool (Grok discovery).
Self-authored verification cannot see its own regressions without one
external acceptance signal ([arXiv:2607.24300](https://arxiv.org/abs/2607.24300)).
These sharpen the calibration corpus: measure false rejection, not only
missed defects, and keep one executable signal outside every reviewer.

## Evidence update 2026-10-12

A vendor now ships the separate-reviewer half of this lab as a product
feature. Managed Agents take an outcome with a required rubric and provision
a grader that "uses a separate context window to avoid being influenced by
the main agent's implementation choices", scores each criterion, and returns
its explanation to the agent for the next iteration (Managed Agents docs,
read 2026-10-12). Separate context is therefore the commodity; what this lab
still has to measure is calibration — false rejection, and whether a
disagreement between reviewers predicts a real defect.

Review fan-out has a measured cost as well. The Sonnet 5.5 page states its
Max-effort FrontierCode score fell below its Xhigh score partly because it
more often ran a code-review skill that splits review across many subagents,
and that produced a timeout or edits beyond the task's scope in two examined
cases. More reviewers is not free, and the loss shows up as out-of-scope
edits rather than as missed defects. Any structured-disagreement design here
should bound how much the review step may change the diff.

One vendor's PR reviewer also declines the gate outright: findings "don't
approve or block your PR", and its check run "always completes with a neutral
conclusion so it never blocks merging through branch protection rules"
(Code Review docs, read 2026-10-12). Advisory review is the industry default;
the binding verdict is the Agent OS-specific part of this lab.

## Evidence update 2026-10-26

A vendor published the fail-closed reading of a missing verdict, which is
this brief's core rule arriving from outside. Anthropic's Code Review puts a
machine-readable severity line in its check run — an HTML comment,
`<!-- bughunter-severity: {"nit":1,"normal":2,"pre_existing":0} -->` — and
tells an operator to take the counts "from the last line only", to read
`normal` as the Important findings, and, when the line is missing, to "treat
that as no verdict rather than as zero findings". A failed, timed-out,
canceled or superseded review has no line, "and some completed reviews have
none either" (pull-request docs, read 2026-10-26). A second case needs the
title, not the counts: `Code review not repeated — earlier findings still
open` means an earlier result was kept while Important findings remain open.

Two more facts bear on the horizon this brief measures. The review's own
authority file is unreachable from the change under review: `REVIEW.md` is
read "from the base or default branch and never from the pull request's own
changes". And the review pipeline's verification stage "checks the candidate
findings against the code and filters out false positives" while working
"without building or running your code" — a second read, not an executed
check, so it addresses the Jin and Chen over-rejection result only partly.
The disagreement structure Agent OS can still claim as its own is a verdict
bound to an exact commit with executed proof behind it.

Managed Agents' grader was re-read on 2026-10-26 and is unchanged: a
required markdown rubric, a grader in "a separate context window to avoid
being influenced by the main agent's implementation choices", and its
explanation handed back to the agent for the next iteration. The executor
still sees the rubric, so the held-back criterion remains the distinguishing
property of brief 15, not of the platform.

## Evidence update 2026-11-02

**A standards body now gates a requirement on an executed test.** SEP-2484
(Final, Process, created 2026-03-27; read 2026-11-02 from the MCP
specification repository) adds a conformance requirement to the
Accepted-to-Final transition: a Standards Track SEP that changes observable
protocol behaviour cannot be marked Final until "a conformance scenario
covering its normative requirements" is merged into the conformance
repository. Its motivation is stated as drift — "the specification is written
in English" and "every translation is an opportunity for drift" — and
SEP-1730 ties SDK tiers to the same suite, Tier 1 at a 100% pass rate and
Tier 2 at 80%. Implementations cite passing those scenarios as evidence.

This bears on the second experiment here, verifier horizon. It is an outside
precedent for the measurement this brief proposes: the project treats an
English requirement with no executed scenario as not final, which is the same
claim as "a verifier's agreement is not proof". Cite it in the write-up rather
than re-deriving it.

**The vendor's reviewer was not bound to the commit it reviewed.** Until
2.1.312 (2026-10-27) Claude Code's Code Review could review "an outdated
commit, or none at all, when GitHub delivered a push event late"; it "now
reviews the pull request's current commit" (changelog read 2026-11-02). Two
related changes: a review whose session fails to start on a transient fault is
retried once and the check run says so, and the check run now says no further
automatic review will start when the model still cannot analyze a change on
the automatic retry (both 2.1.311, 2026-10-26).

Reading for the reviewer-critic protocol: a disagreement record is only
interpretable if both parties were looking at the same bytes. The protocol
here freezes the candidate while reviewer and critic exchange text, which is
the right shape — but the frozen candidate's exact commit belongs in the
record of every finding, because a production reviewer has just been observed
failing exactly there. The four-stage find/verify/rank/post pipeline and its
"verification step checks the candidate findings against the code and filters
out false positives", which works "without building or running your code",
were re-read 2026-11-02 and are unchanged.
