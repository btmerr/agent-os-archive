---
title: Sealed acceptance and test-mutation interlock
source: 2026-09-11 improvement landscape research
fetched: 2026-09-11
topics: verification, reward hacking, held-out tests, obligations
kind: research
corpus_status: current
---

# Sealed acceptance and test-mutation interlock

Status: **dormant and not queued**

## Outcome

Make a green candidate harder to fake in three bounded steps, measured
offline first.

First, a **held-out acceptance set**. When an owner-approved spec names
acceptance tests, the planner may mark a subset as held-out. The executor
never sees them; the gate runs them on the exact candidate head. A candidate
that passes the visible set and fails the held-out set is recorded as
`proof.heldout_failed`, not as a flake.

Second, a **test-mutation interlock**. When the executor edits a file the
spec names as acceptance evidence, the execution contract records a
`test_mutation` obligation. The binding reviewer must inspect that diff
before any other finding and must state whether the change weakens an
assertion, narrows a fixture, or skips a case. An unconfirmed obligation
blocks delivery the same way an unconfirmed criterion does.

Third, a **sealed verification environment**. The verification lane denies
future git history beyond the candidate's base and denies network to
solution-bearing hosts during proof. Record the seal state in the proof
manifest so a later reader can tell sealed proof from unsealed.

## Boundaries

- Start with a shadow measurement on recent delivered missions: how often
  did the executor edit named test files, and what did review say about it.
- Do not add a generated-test path without a gold-sanity check: any test the
  executor writes must pass on the known-good state before it counts.
- Keep test authorship and repair as separate identities when a criterion is
  load-bearing. One trajectory writing both is the false-confidence case.
- The held-out set is owner or planner authored. A model does not choose
  what is held out from itself.
- No new review round. The interlock changes what the existing reviewer
  reads first.

## Adjacent queued work

`agentos/spec_gate.py` already requires every named test module to run.
`agentos/overseer.py` already blocks on an unconfirmed criterion. Completion
obligations and the cumulative finding frontier `01M0XM6XGNTG9VXRZN2E0ARQZN`
carry the facts. This idea adds a held-out split, one obligation type, and a
seal record; it does not redesign the gate.

Primary evidence:
[Cursor reward-hacking audit](https://cursor.com/blog/reward-hacking-coding-benchmarks),
[SpecBench](https://arxiv.org/abs/2605.21384),
[ExecCritic](https://arxiv.org/abs/2609.09133),
[Auditing Reward Hackability](https://arxiv.org/abs/2606.16062),
[SWE-Gate](https://arxiv.org/abs/2609.04167).

## Evidence update 2026-10-12

The seal, not the second reviewer, is now the distinctive part. Managed
Agents provision a grader in a separate context window for a required
rubric, and hand its per-criterion explanation back to the agent for the next
iteration (Managed Agents docs, read 2026-10-12). The executor sees the
rubric and optimizes against the grader's feedback, which is the exposure
ExecCritic and CapCode describe. This idea's held-out split and seal record
are what that design lacks, so the brief's value rose rather than fell.

Benchmark evidence for the seal did not advance: no vendor launch page in the
Opus 5.5, Sonnet 5.5 or Haiku 5.5 family reports a SWE-bench number, and
arxiv.org has been unreachable from the refresh container for three weeks, so
the sealed-versus-unsealed gap figures in this brief are unchanged and
unre-verified. A search lead worth checking when the host is reachable:
EvilGenie (arXiv:2511.21654) is reported to find only minimal benefit from
held-out tests against production coding agents, which would qualify the
held-out half of this interlock if it holds on the page.

## Evidence update 2026-10-19

Two engine defects in this window show the failure this interlock exists to
catch, arriving from the harness rather than from the executor (changelog read
2026-10-19). `claude plugin eval` passed runs that the API had refused; a run
ending on an API error now scores 0 without grading and makes the suite exit 1
(2.1.299, 2026-10-14). And workflow agents sometimes skipped their step while
the run still reported success, after reading a harness note that their task
text carries no user authority (fixed 2.1.301, 2026-10-15).

Neither is reward hacking. Both are a harness reporting acceptance for work
that was never executed, which is the same observable the sealed half of this
interlock has to distinguish from a genuine pass. So the interlock's contract
should state that a sealed acceptance set yields a verdict only from the
child's real exit status, and that an infrastructure refusal is a third outcome
beside pass and fail rather than either of them.

arxiv.org has been unreachable from the refresh container for four weeks, so
the sealed-versus-unsealed figures in this brief remain unre-verified. The
EvilGenie lead is older than it looked: v1 was submitted in November 2025 and
revised in May 2026, so it is not recent work, and its reported finding — that
held-out tests add little beyond an LLM judge on unambiguous cases — still
needs the page before it qualifies the held-out half of this interlock.

## Queued 2026-11-05

A reduced form of step two is queued as Idea `01M6MXXNHWDVK9KFEQK4FJ9FB0`:
an advisory `verification_test_edited` class in `agentos/review_drift.py`
that puts edits to the spec's own verification tests first in the reviewer's
drift record. It does not block. The held-out set, a blocking obligation, and
the sealed environment stay unqueued here.
