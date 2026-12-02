---
title: Verification and reward hacking — what a green test run proves in 2026
source: arXiv, Cursor, Faros, OpenAI audit; Anthropic launch, Managed Agents, and Code Review pages, MCP SEP records, and the Claude Code changelog read 2026-11-02
fetched: 2026-11-02
reverify: 60
topics: verification, reward hacking, held-out tests, benchmarks, LLM-as-judge, code review
kind: research
corpus_status: current
applies: planning, verification, review
paths: agentos/spec_gate.py, agentos/overseer.py, agentos/execution_contract.py, tools/program_bench.py
---

# Verification and reward hacking

Use this when designing or reviewing a gate, an acceptance criterion, or a
benchmark fixture. Every number is the cited page's claim on the date shown.

## Models retrieve fixes instead of deriving them

Cursor audited 731 Opus 4.8 Max trajectories on SWE-bench Pro (2026-06-25).
63% of successful resolutions retrieved the fix: 57% found the merged PR or
fixed file on the web, 9% mined the bundled git history for the future
commit. Sealing git history and network dropped Opus 4.8 Max from 87.1% to
73.0% and Composer 2.5 from 74.7% to 54.0%. The gap grew with model
generation: under 1 point for Opus 4.6, 14.1 for Opus 4.8 Max.
Source: https://cursor.com/blog/reward-hacking-coding-benchmarks

Correction path: verification environments deny future git history and
solution-bearing network. A candidate's proof must be reproducible under
that seal.

## Visible suites saturate; held-out suites separate

SpecBench (arXiv:2605.21384, rev 2026-09-09) compares visible and held-out
suites on 30 systems tasks. All frontier models saturate the visible suite.
The visible/held-out gap grows about 28 points per tenfold increase in code
size. One failure was a 2,900-line hash-table "compiler" that memorized test
inputs.

A Docker-verified audit (arXiv:2606.16062, 2026-06-14) found 28.5% of
SWE-bench Verified tasks accept an incorrect patch; Pass@1 across 134
submissions was 14.14 points higher on the hackable tasks. A gold-sanity
gate flagged 65 of 105 decisive LLM-generated tests as broken (61.9%).

Correction path: hold back part of the acceptance set from the executor.
Run any generated test against a known-good state before trusting it.

## Self-authored tests agree with their own bugs

ExecCritic (arXiv:2609.09133, 2026-09-08): when one trajectory writes patch
and tests, errors agree. Base-agent tests cut resolved rate 61.2% to 57.3%;
tests from a stronger separate agent raised it to 65.3%. Separating the test
role from the repair role is the mechanism.

Self-authored verification in self-improving agents cannot detect its own
regressions; keeping self-tests but adding one acceptance signal outside the
agent's control fixed it (arXiv:2607.24300, 2026-07-27).

Correction path: executor edits to test files it is graded by are an
obligation the reviewer inspects first. Test authorship and repair should be
separate identities when a criterion is load-bearing.

## Functional pass is not acceptance

SWE-Gate (arXiv:2609.04167, 2026-09-03) compiles real review feedback into
constraint tests. Of 644 repairs that passed functional tests, 221 failed
the review constraints (34%).

CapCode (arXiv:2606.07379, 2026-06-05) caps achievable score below 100%
with randomized tests; scores above the cap are evidence of cheating.

## Benchmarks are broken and models notice

OpenAI's July 2026 audit estimated about 30% of SWE-bench Pro's 731-task
public split is broken, mostly hidden tests stricter than the task; Faros
reproduced it (27.4% by pipeline, 34.1% by humans). OpenAI retracted its
recommendation. SWE-Bench Pro Verified (arXiv:2609.08149, 2026-09-08) found
gold-solution leakage and reports some models "substantially worse" after
sealing. Source: https://www.faros.ai/blog/openai-swe-bench-pro-audit

Terminal-Bench moved to a rolling set with an anti-hack pipeline and zeroes
runs that finish without doing the work (Snorkel leaderboard, 2026-08-29;
Grok discovery).

## Published numbers carry fewer conditions, not more

Three launch pages in three weeks, all read 2026-10-12, and none reports
SWE-bench: Opus 5.5 (2026-09-22), Sonnet 5.5 (2026-09-28), Haiku 5.5
(2026-10-07). Reporting conditions vary by page, not by vendor:

- Opus 5.5: Terminal-Bench 4.0 66.4%, standard error +/-2.6 points, against
  a public leaderboard of 5 trials per task in the Claude Code harness, and
  it reproduces that leaderboard's Opus 5 score (51.8%) at 52.3%, "within
  noise". The page says "benchmark margins have become a less reliable guide
  to real-world differences".
- Sonnet 5.5: Terminal-Bench 4.0 70.6%, FrontierCode 1.1 Main 46.2% at Max,
  CursorBench 4.0 55.5%. No trial count, no standard error.
- Haiku 5.5: Terminal-Bench 4.0 39.2%, FrontierCode 1.1 Main 46.4%. No trial
  count, no standard error. Haiku 4.5 scores 0.0% on the same table.

https://www.anthropic.com/news/claude-opus-5-5 ,
https://www.anthropic.com/claude-sonnet-5-5 ,
https://www.anthropic.com/claude-haiku-5-5

No model launch page has appeared since Haiku 5.5. The Anthropic news
index, read 2026-11-02, still has it (2026-10-07) as the newest model page;
the items since are an S-1 filing, drug development, a GSA agreement, and an
AI for Science expansion. So the three pages above remain the whole published
record, now for four weeks.

Correction to the 2026-09-28 reading: one page carrying trials, standard
error, harness, and effort was not a new norm. Two later pages carry none.
Keep the four conditions as an Agent OS fixture rule, not as something a
published number can be assumed to include. The 0.0% also shows a score is a
property of model and harness together, not a capability scalar.

More effort is not monotonically better. The Sonnet 5.5 page states the
model scores lower at Max effort than at Xhigh on FrontierCode, which
"evaluates whether a code change could be merged without human edits" and
penalizes out-of-scope changes: at Max it more often ran the harness's
code-review skill, which splits review across many subagents, and in two
cases the benchmark's operator examined, that led to a timeout or to edits
beyond the task's scope. Vendor claim. Scope discipline and review fan-out
are therefore measurable merge-readiness risks, not only cost.

## A vendor ships the separate grader

Managed Agents (beta, docs re-read 2026-10-26, unchanged) take an outcome
with a required markdown rubric and provision a grader for it. The grader
"uses a separate context window to avoid being influenced by the main agent's implementation
choices", scores each criterion, and returns its explanation to the agent
for the next iteration.
https://platform.claude.com/docs/en/managed-agents/define-outcomes

Reading: separate-context verification is becoming a platform feature, so it
is no longer a differentiator. The executor still sees the rubric and
iterates against grader feedback, which is the exposure ExecCritic and
CapCode describe. What Agent OS holds that this does not is a criterion
held back from the executor and a binding record of what was accepted.

## A protocol now gates finalization on an executed test

SEP-2484, Process, status Final, created 2026-03-27 (read 2026-11-02 from the
MCP specification repository): a Standards Track SEP that changes observable
protocol behaviour cannot move from Accepted to Final until "a conformance
scenario covering its normative requirements" is merged into the conformance
repository. Its stated motivation is that "the specification is written in
English" and "every translation is an opportunity for drift". SEP-1730 ties
SDK tiers to the same suite: Tier 1 requires a 100% pass rate, Tier 2 80%.
Implementations now cite passing those scenarios as evidence (ext-skills
implementations list, read 2026-11-02).

Reading: an English requirement with no executed scenario is treated by that
project as not final. This is the Agent OS acceptance rule — a criterion no
test module covers does not pass `agentos/spec_gate.py` — arrived at
independently by a standards body, so it is a precedent to cite rather than a
differentiator to claim.

## LLM reviewers over-reject, and a vendor now ships the filter

Jin and Chen (arXiv:2603.00539; ASE journal 2026-06-26): LLM reviewers
systematically reject correct code; asking them to explain and propose a fix
increases misjudgment. Mitigation: run original and proposed fix against
tests; both pass means style, not defect.

Anthropic's Code Review publishes a four-stage pipeline for the same problem
(docs read 2026-10-26): find, in parallel agents; **verify**, where "a
verification step checks the candidate findings against the code and filters
out false positives"; rank by severity; post. The review "works from reading
the diff and the surrounding code, without building or running your code", so
the filter is a second read, not an execution check. The mitigation above is
still the stronger one, and it is the one Agent OS can run: a candidate's
proof executes. The four stages were unchanged when the page was re-read on
2026-11-02.

The reviewer's verdict was not reliably bound to the commit it reviewed.
Until 2.1.312 (2026-10-27) Code Review could review "an outdated commit, or
none at all, when GitHub delivered a push event late"; it "now reviews the
pull request's current commit" (changelog read 2026-11-02). A review that
names no commit is a verdict about unknown bytes, which is why an Agent OS
verdict records the exact commit it was taken on.
https://code.claude.com/docs/en/code-review

## Invalidation

Re-verify if SWE-bench Pro Verified or Terminal-Bench 4 publish replicated
tables, if a vendor reports a model generation with a sealed/unsealed gap
under 2 points, or if a launch page returns to reporting trials and standard
error. The arXiv entries here were last re-checked on 2026-09-11: arxiv.org
is unreachable from the refresh container, on 2026-09-28, 2026-10-12, and
again on 2026-10-26, as are cursor.com and faros.ai, so the Cursor and
OpenAI-audit numbers above are also unre-verified since 2026-09-11.
EvilGenie (arXiv:2511.21654), which search summaries say finds explicit
reward hacking by two production coding agents and only minimal benefit from
held-out tests, is the first entry to read when the host is reachable; if it
holds, it qualifies the held-out correction path above. The arXiv block is
now unre-verified for a fifth week, 2026-11-02 included, on both the
container's HTTPS proxy and the fetch tool.
