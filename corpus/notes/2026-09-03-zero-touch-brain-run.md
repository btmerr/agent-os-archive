# 2026-09-03 zero-touch Brain run on a foreign repo

Status: PASS on the third attempt, same day. Evidence below is the output of
`python3 tools/brain_zero_touch_report.py --goal 01M1MQM4XB3DK2WPRE3CF1BGZB`
against the live graph, plus the GitHub record.

## The test

One owner authorization, then nothing: the Operator Brain plans a queued
idea on a brand-new private repository (`btmerr/claude-recall`, a Python
stdlib CLI that indexes Claude Code transcripts), approves the resulting
spec, and shepherds it to MERGED with no owner answer of any kind. Guarded
lane (contained verification and binding review), codex execution, claude
review, delegation contract 2.

## Result

- Owner touches after the authorize answer: 0.
- Brain actions: plan_queued (goal_delegated), approve (goal_delegated),
  three report_only.
- Mission 01M1MQVPTDVM61X5N1AT44SPG3: SPEC_READY 23:00:31Z -> APPROVED
  (operator-brain) -> RUNNING -> VERIFYING 23:03:51Z -> REVIEWING 23:04:26Z
  -> DRAFT_READY 23:06:59Z -> MERGED 23:07:12Z, every actor a machine.
- PR https://github.com/btmerr/claude-recall/pull/1 merged as d7c4b1d4.
- Authorize to MERGED: 12 minutes.

## What had to be fixed in Agent OS first (all landed the same day)

1. Brain-planned missions were never bound to their goal: a durable planning
   job records only `result.job_id`, and the delegation code looked for
   `result.mission_id`, so delegated approval had never fired on an
   async-planned mission (0102caf8).
2. The one delegation Decision now also covers planning the named Ideas and
   budgeted retries, with negative-path tests and an after-the-fact audit
   in the canary and scoreboard (0102caf8, 05733efd, 4c0ff9cd).
3. A grant authorized after an ask-first card had already opened parked the
   Brain forever. The harness now withdraws the covered card and carries out
   its proposal itself; owner-answered cards are never overwritten
   (8797c2d8, b30b4294, baae7fcc, cb3bbaae). Attempts one and two failed on
   exactly this.
4. tools/brain_zero_touch_report.py is the read-only evidence tool.

## Observed on the delivered tool

`recall` indexes real transcripts (2,410 sessions) and searches them. A
hyphenated query without quotes fails on FTS5 syntax (`zero-touch` reads as
a column filter); quoting works. Candidate for the next idea.

## Open follow-ups

- The graduation canary's pass contract still expects five owner approval
  touches; under delegation it can never pass. Needs an owner ruling.
- Delegated effects earn no trust-ledger credit by design; revisit if the
  ledger should learn from audited delegated outcomes.
status: PASS  goal: 01M1MQM4XB3DK2WPRE3CF1BGZB
delegation: 01M1MQM9E81E728WPZNH9WRG6E authorized by legacy-agent (answer 01M1MQQNQ8EE80DH0BHSJVZTWD, contract 2)
ideas: 01M1MCJFXM2HCT4D8T4VYAV44C, 01M1MQR9FVFXB7X06MQCJ6W563, 01M1MRDF3FZWQDHFBJV3K7T5F1
missions: 01M1MQVPTDVM61X5N1AT44SPG3
owner touches after authorize: 0 (related: 0)
brain actions: 5
  2026-09-03T22:55:38.792Z plan_queued mode=goal_delegated status=success grant=plan_queued mission=None idea=01M1MCJFXM2HCT4D8T4VYAV44C
  2026-09-03T22:56:24.907Z report_only mode=do_and_report status=success mission=None idea=None
  2026-09-03T23:00:34.063Z approve mode=goal_delegated status=success grant=mission_approval mission=01M1MQVPTDVM61X5N1AT44SPG3 idea=None
  2026-09-03T23:01:43.024Z report_only mode=do_and_report status=success mission=01M1MQVPTDVM61X5N1AT44SPG3 idea=None
  2026-09-03T23:05:37.730Z report_only mode=do_and_report status=success mission=01M1MQVPTDVM61X5N1AT44SPG3 idea=None
transitions:
  2026-09-03T23:00:31.015Z 01M1MQVPTDVM61X5N1AT44SPG3 SPEC_READY -> APPROVED (approve) actor=operator-brain
  2026-09-03T23:00:33.585Z 01M1MQVPTDVM61X5N1AT44SPG3 APPROVED -> RUNNING (launch) actor=agentos
  2026-09-03T23:03:51.987Z 01M1MQVPTDVM61X5N1AT44SPG3 RUNNING -> VERIFYING (verify_begin) actor=agentos
  2026-09-03T23:04:26.702Z 01M1MQVPTDVM61X5N1AT44SPG3 VERIFYING -> REVIEWING (review_begin) actor=agentos
  2026-09-03T23:06:59.536Z 01M1MQVPTDVM61X5N1AT44SPG3 REVIEWING -> DRAFT_READY (delivered) actor=agentos
  2026-09-03T23:07:12.806Z 01M1MQVPTDVM61X5N1AT44SPG3 DRAFT_READY -> MERGED (merge_finalized) actor=agentos
outcomes:
  01M1MQVPTDVM61X5N1AT44SPG3: MERGED pr=https://github.com/btmerr/claude-recall/pull/1 merge=d7c4b1d429596b4763df182783615b3db8dadc99
