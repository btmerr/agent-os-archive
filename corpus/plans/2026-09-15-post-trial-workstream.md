---
title: Post-trial workstream (2026-09-15)
source: repo
fetched: 2026-09-15
topics: workstream, standing goal, autonomy trial, backlog
---

# Post-trial workstream

Objective: fewer false completion claims, fewer abandoned good candidates,
less owner intervention. The harness value trials
(`corpus/notes/2026-09-14-harness-value-trials.md`) and their three
follow-up rounds fixed the harness-level causes measured on 2026-09-14;
this workstream carries the remaining queued work through the Brain as a
standing Goal, and doubles as the fourth measurement: what the guarded
lane delivers with zero owner touches on the repaired build.

## Scope, in delivery order

| # | Idea | Verdict on codex's 2026-09-15 list | Smallest useful change | Proof |
|---|---|---|---|---|
| 1 | 01M2K2EQPDC8FPE61Z8ZWS8N5G | change: adapter half only | export the per-run scratch state root from the OpenCode adapter like the six others | `tests.test_adapters` under the operator prove tool |
| 2 | 01M21AE76P1FPY3GEAZ8863NND | keep, reproduce first | skip a recovery proposal whose diagnosis and proposal digest match a rejected grant; durable in the graph | brain-recovery native proof, `tests.test_brain_recovery` |
| 3 | 01M21VDTQFMY0XMM91G9RXNXZD | keep, review with 2 | settle a FAILED head whose permitted recovery is exhausted and has no successor, exactly once, evidence preserved | native proof: settles once, live successors untouched |
| 4 | 01M24VHCQA7Z7VJQRN8GXCD4ZE | verify before changing | none until a proof shows a gap: scorer/transport failure on a retained candidate must be `retry_pipeline`-eligible without a new coding run | extend the failed-pipeline or dispatch-retry proof |
| 5 | 01M26TFAVD315WSKZXBQRVHSBV | keep | harvest the first versioned cases from `corpus/research/2026-09-14-seeded-defect-corpus/` (17 seeded defects with known lines, 17 clean controls, per-arm verdicts), held-out split by PR | calibration test plus a generated report of missed defects, false blocks, review time |

Excluded from the Goal, with reasons:

- 01M2K2KBNG4B9SC0WDKNE3F68A (criterion-evidence confirmation): a guarded
  rerun of the same spec is in flight on the build with the in-lane ratchet
  (mission 01M2K2ZN5QKTZVKS9Q7SXXBSY9); whichever of it and PR #976 passes
  lands, the other closes. Re-queue only if both fail.
- 01M2K2FMVQ9KCNP3HHTKF3CT2B and 01M2K2GQRM56WJG3RCJ8JBQ9BM (resource
  management): the disk floor and index eviction exist; the deploy driver has
  no load deferral but the test gate already scales by load. Measure first.
- `test_test_impact` reclassification (part of item 1's Idea text): it spawns
  git four times; non-hermetic is the correct classification.
- Slot raises: the trial queue waits were writable-path leases on
  `agentos/service.py`, not slots.

## The standing Goal

Set from the cockpit's Operator Goal Thread (owner identity), then
`/delegate-approvals`, then authorize the resulting Decision in the cockpit.
The Brain's repository is already `btmerr/agent-os-v1` (assignment of
2026-09-09).

```text
/goal Deliver the post-trial workstream: Ideas 01M2K2EQPDC8FPE61Z8ZWS8N5G, 01M21AE76P1FPY3GEAZ8863NND, 01M21VDTQFMY0XMM91G9RXNXZD, 01M24VHCQA7Z7VJQRN8GXCD4ZE and 01M26TFAVD315WSKZXBQRVHSBV, in that order, one mission each. Prove native-store changes on disposable PostgreSQL. Change nothing for an Idea whose proof already passes; record the proof instead. Merge only through a green deploy gate.
## Acceptance
["python3", "-m", "unittest", "tests.test_structure_ratchet_lane", "-v"]
## Budget
derived_ideas 2
## Derivation paths
agentos/runner/opencode.py, agentos/brain_recovery.py, agentos/brain_delegation.py, agentos/calibration.py, tests/test_adapters.py, tests/test_brain_recovery.py, tests/test_brain_delegation.py, tests/test_calibration.py
```

## Measurement

Score each mission the way the trials did: hidden-acceptance where one
exists, mergeability (own tests, drift gate, in-lane ratchet, deploy gate),
owner touches by kind, and stage timing from the lineage events. Read the
run with `python3 tools/brain_zero_touch_report.py --goal GOAL_ID --json`.
Statement timeouts and lock waits from the PostgreSQL log over the same
window are the harness-side check.

## Owner steps

1. Authorize the delegation Decision the `/delegate-approvals` message
   creates (cockpit, one click). Nothing runs before that.
2. Answer any owner card the Brain raises; each one counts as a touch.

## Progress (2026-09-15 20:20Z)

- Item 1 (01M2K2EQ): delivered by the Brain as PR #986, merged 64f594d2 after
  a red composition gate on `test_opencode` (2 owner touches). Idea close-out
  waits on the Brain's next turn.
- OpenCode routing tier (owner spec): PR #987 merged 8eca5907, zero touches.
- Item 2 (01M21AE7): planned twice (the first spec failed the spec gate and
  the refusal froze the family until PR #993); mission 01M2KGWFKN ran 53 min
  on claude and FAILED at 23:12Z when the binding review could not confirm
  five of six criteria. Zero touches. The Brain's recovery is pending.
- Item 3 (01M21VDT): planned and approved by the Brain without a touch after PR #999
  (mission 01M2M357HQ, running from 03:16Z 2026-09-16).
- Items 4 and 5: not started.
- Evidence-based backlog groomer live (PRs #998, #1000, #1001, #1002): 8 Ideas
  assessed and 2 retired with citations in its first hour; 20 queued heads remain.
- Harness fixes landed from this run: PRs #988, #990, #991, #992, #993,
  #995, #996 (live at b9bf635e).
- Backlog pass 2026-09-16 01:00Z: six August Ideas retired with citations;
  22 queued heads remain.
- Waiting on the owner: the Brain's authorization card for the superseding
  build of item 2, three ratification cards, two acknowledgements.
- New follow-ups queued from this round: Idea 01M2KBJ7YWXKP4R5C4HSCXEXNX
  (architecture projection by digest); native remote dispatch for jamburgr.
