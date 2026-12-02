# 2026-09-07 test 3: "add dark mode to the web app", one press, merged

Status: idea 3 MERGED with zero touches on the idea or its mission. Two
harness repairs landed mid-attempt and one hung provider turn was waited
out; both are recorded below. Evidence is the zero-touch report against the
live graph plus the GitHub record and a fresh-clone test run.

## What happened (UTC)

- 04:33 owner pressed Resume on the Brain page, typed the idea in Work, and
  pressed Build once (Claude acted as the owner on his instruction).
- 04:35 attempt 1: the Brain's plan carried a `product_gate` frame; the gate
  demanded an owner-authority decision that only exists for Agent OS's own
  product work; the idea parked. Repair dd4f9544 (repository autopilot
  goals are exempt from that gate); deployed 05:08.
- 05:09 pause and resume (the documented attempt protocol) woke the Brain on
  the new build. 05:09:55 plan_queued under the grant; verification dry run
  at the base: PASS; the planner looked at the stylesheet, page, script, and
  web module (four senses) and asked no question; 05:12 SPEC_READY.
- 05:10 to 06:10 the Brain's next codex turn (gpt-6-astra) held its
  connection open with zero output. The watchdog only reported it. Repair
  16c7a87b (a stalled turn is terminated after the expected duration with no
  new output); its deploy at 06:10 restarted serve, and the new generation
  approved the spec at 06:11 under the grant.
- 06:11 RUNNING, 06:38 VERIFYING, 06:39 REVIEWING (guarded lane), 06:40
  DRAFT_READY, 06:40:24 MERGED. PR https://github.com/btmerr/claude-recall/pull/4,
  merge d4deacc: app.js, index.html, style.css; 11 tests green in a fresh
  clone.

## Report

`python3 tools/brain_zero_touch_report.py --goal 01M1S8CX2VSDJXC3KD32NMDZWX --expect-ideas 3`
reads FAIL overall because idea 1 (2026-09-05) had three owner touches and
the goal pause/resume commands count as touches. Lines that concern idea 3:

```
status: FAIL  goal: 01M1S8CX2VSDJXC3KD32NMDZWX
scope: repository_owner_queued  expected ideas: 3
delegation: 01M1SEWJKZ6NS9H1CW76EAEXR9 authorized by owner@example.com (answer 01M1SM295FB2Y0Q2PCDQ1QZ4R5, contract 2)
missions: 01M1SA1DQSSJ4T3MMX5K3AP47G, 01M1SNSY2Y87MC1V3A154CHJAH, 01M1X4F45B3JXB4ZEYGH9FDBKG
owner touches after authorize: 26 (related: 7)
  2026-09-07T04:33:55.243Z operator-brain resume -> operator_brain.goal_lifecycle/resume [goal_commands] mission=None idea=None
  2026-09-07T05:09:29.354Z operator-brain pause -> operator_brain.goal_lifecycle/pause [goal_commands] mission=None idea=None
  2026-09-07T05:09:30.437Z operator-brain resume -> operator_brain.goal_lifecycle/resume [goal_commands] mission=None idea=None
brain actions: 32
  2026-09-07T04:34:54.457Z report_only mode=do_and_report status=success mission=None idea=None
  2026-09-07T05:09:55.155Z plan_queued mode=goal_delegated status=success grant=plan_queued mission=None idea=01M1X29V66SS3X4H3DHSP7ZJWP
  2026-09-07T06:11:52.094Z approve mode=goal_delegated status=success grant=mission_approval mission=01M1X4F45B3JXB4ZEYGH9FDBKG idea=None
  2026-09-07T06:12:23.450Z report_only mode=do_and_report status=success mission=01M1X4F45B3JXB4ZEYGH9FDBKG idea=None
  2026-09-07T06:40:30.012Z report_only mode=do_and_report status=non_effect mission=01M1X4F45B3JXB4ZEYGH9FDBKG idea=None
  2026-09-07T06:40:58.100Z report_only mode=do_and_report status=success mission=None idea=None
  2026-09-07T06:11:44.820Z 01M1X4F45B3JXB4ZEYGH9FDBKG SPEC_READY -> APPROVED (approve) actor=operator-brain
  2026-09-07T06:11:48.645Z 01M1X4F45B3JXB4ZEYGH9FDBKG APPROVED -> RUNNING (launch) actor=agentos
  2026-09-07T06:38:27.687Z 01M1X4F45B3JXB4ZEYGH9FDBKG RUNNING -> VERIFYING (verify_begin) actor=agentos
  2026-09-07T06:39:00.263Z 01M1X4F45B3JXB4ZEYGH9FDBKG VERIFYING -> REVIEWING (review_begin) actor=agentos
  2026-09-07T06:40:12.740Z 01M1X4F45B3JXB4ZEYGH9FDBKG REVIEWING -> DRAFT_READY (delivered) actor=agentos
  2026-09-07T06:40:24.843Z 01M1X4F45B3JXB4ZEYGH9FDBKG DRAFT_READY -> MERGED (merge_finalized) actor=agentos
outcomes:
  01M1X4F45B3JXB4ZEYGH9FDBKG: MERGED pr=https://github.com/btmerr/claude-recall/pull/4 merge=d4deaccd0bf919acfe9034c8437b91c2d08ae00f
```

## What the harness learned

1. The product gate must not apply under a repository autopilot grant.
2. A provider turn needs a hard stall ceiling, not a report line.
3. The zero-touch report should score per idea; the goal-level FAIL hides a
   zero-touch idea behind an earlier idea's touches.
