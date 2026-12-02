---
title: Checkpoint 4 Graphmart maintenance verification
source: repo
fetched: 2026-11-07
kind: research
corpus_status: current
topics: Graphmart, scheduled reports, freshness, alert recovery
applies: verification, failure_recovery
paths: agentos/storage/report_walks.py, agentos/pulse.py, tools/infra_watchdog.py
---

# Checkpoint 4: daily refresh and alert-recovery checks passed

The next daily reports-plane walk completed successfully, produced a changed
factory report and is served by Pulse. The deployed alert-recovery fix and
focused failure/recovery checks also pass. This closes the bounded checkpoint
for one routine cycle; it is not a claim of indefinite reliability, source-input
freshness or an observed real notification-delivery cycle. No scheduler,
service, policy, report or production state was changed during verification.

## Final follow-up: November 9, 17:32 UTC

The retained factory status records a successful walk from
`2026-11-09T01:05:10.956264Z` to `2026-11-09T01:17:55.914595Z`, with no error.
Its start is 3.27 seconds after the previously computed normal due time.
`Walker.run_due` selects due walks, and `Walker.run` writes this status. The
reports plane is running as process 738. These observations support the normal
scheduled cycle. Claude confirms it did not manually refresh the report; no
separate scheduler-trigger receipt or factory log line was available.

- New output: `factory-2026-11-09.json`, 1,894,886 bytes, SHA-256
  `ea6216fe8896d627a503a2a8083d755210f56fe6f900f82e2a0d4bdb9ee79238`.
- Report generation time: `2026-11-09T01:12:15.954322Z`. All 19 required
  sections are present. The temporary mart is absent after the walk.
- Pulse API: HTTP 200 and ready. The observed output age was about 16.3 hours.
- Deployed commit: `ea3be75c15ddb7c2dae29a54bd06d837be0ec58f`; ancestry check
  confirms `cc10e98cfa1b01adbf9d8c980349f4d5719ecd1a` is included.
- A read-only deployed classifier probe returns `hold`, `hold`, and `None`
  for unavailable observation, stale/running refresh, and ready output.
  Source hashes for the classifier, evaluator and pager dispatch match the
  tested checkout. No live page or clear action was invoked.
- All 38 selected disposable checks passed in 5.399 seconds, actual child
  exit 0. They cover daily/hourly timing, restart persistence, failed refresh,
  missing/stale output, alert retention, failed delivery/clear and restart retry.
  The named factory condition uses the existing pager and recovery runbook.

The earlier 5:20 PM follow-up was missed when Codex reached its usage limit.
The November 9 observation uses retained status and report evidence; it does
not pretend that Codex watched the run at 01:05 UTC. Actual notification
send/clear delivery remains unobserved, as previously disclosed. Output age is
still distinct from source-input freshness; no new input watermark proof is
claimed. The one-time follow-up is retired after this report is published.

Evidence and full child results:
`/Users/owner/.codex/artifacts/repo-audit-checkpoint4-final-20261109/`.

## Follow-up: November 8, 19:25 UTC

The alert-clearing defect is repaired by `cc10e98c` and deployed in
`93ad7a673c7919ba0111cff2d148cc795952c198`. Ancestry and exact watchdog-file
identity were checked. A read-only call to the deployed classifier returns
`hold`, `hold`, and `None` for unknown observation, stale/running refresh,
and a ready report respectively. No live alert was sent or cleared.

The updated focused tests pass: 27 report/plane/freshness checks and 11 pager
routing, failed-send and failed-clear/restart checks, each through operator
proof with `REAL_EXIT=0`. These are disposable proofs, not an observed factory
notification delivery. The earlier defect description below is historical.

The report still has the same digest and 01:05 UTC successful walk. It remains
ready, at about 18.4 hours old, with the reports process running. No daily
cycle has occurred yet; its due time remains November 8 at 5:05 PM Pacific.
A one-time follow-up is registered for **5:20 PM Pacific today**, after the
normal run is due, to collect that evidence and finish or state the remaining
gap. Automation ID: `finish-checkpoint-4-after-daily-refresh`.

Checkpoint 4 remains incomplete until the normal cycle is observed. Source
input freshness and actual factory-notification delivery are not newly proven.
Fresh raw evidence: `/Users/owner/.codex/artifacts/repo-audit-checkpoint4-followup-20261108/`.

## Live evidence

Observation at 2026-11-08 05:13 UTC:

- Infra API returned HTTP 200. Deployed commit was
  `a6fb6fc93cdf10bda66a439070cd81d2b9807af2`, containing both the Graphmart/core
  reports repair `d619c52d` and job-budget repair `5940136d` (ancestry checked).
- Process 739 runs `python3 -B -P -m agentos.storage.report_walks`.
- Factory status is `ok`, started at epoch `1794099488.7687254` and finished
  at `1794099907.68594`: November 8, 00:58:08 to 01:05:07 UTC.
- `/api/v1/pulse` returned HTTP 200 and `ready`. The report was generated
  at `2026-11-08T01:02:59.635117Z`, about 4.2 hours before observation.
- Its 19 sections contain useful output: the seven-day window includes
  175 deployments and 274 merged missions. These are report values, not an
  independent audit of their statistical accuracy.
- `factory-2026-11-08.json` is 1,787,621 bytes; SHA-256 is
  `8d9162ec12be1b2788ff8293f892bca1bef17f596e8003c7342231cd291e6ed5`.
  The transient `graphmart.sqlite3` is absent, as intended after refresh.
- The current watchdog reports no factory finding. Its snapshot timestamp
  was `1794114781.4418354`, shortly before the observation.

Claude confirmed the 01:05 UTC success was an unattended scheduled retry
following the earlier statement-timeout failure, not a manual refresh.
The existing implementation/release narrative remains in
[the knowledge-system plan](../../plans/2026-11-07-repo-knowledge-system.md).
Claude also confirmed that no live factory-report alert had fired: the prior
manually generated report stayed younger than the 36-hour limit. Therefore
there is no observed live notification-delivery/clear cycle to claim.

The deployed cadence is 86,400 seconds after success, with a 3,600-second
failure retry. The next normal refresh is due **2026-11-09 01:05:07 UTC**, or
**November 8 at 5:05 PM Pacific**. Its completion and new output must be
observed before routine maintenance is accepted. No manual refresh or changed
clock was used to substitute for that observation.

## Disposable proof and concrete gap

At source revision `08060e364`, 23 existing focused tests passed through
`tools/operator.py prove`, with `REAL_EXIT=0`:

- `tests.test_report_walks.FactoryWalkTest`
- `tests.test_report_walks.ServeStartsNoWalkTest`
- `tests.test_pulse`
- `tests.test_infra_watchdog.FactoryReportTest`
- `tests.test_feature_status.LiveCheckTest`

These cover plane startup, factory success/failure cleanup, hourly retry,
restart persistence, useful/stale/missing report output, refresh suppression
and the existing alarm mapping. Fixtures use temporary files, fake graphs and
mocked operations. No live failure was injected.

Three additional isolated mock checks reproduced the existing alert behavior:

| Observation | Existing action |
|---|---|
| Report ready | Clear factory-report alert |
| Observation failed (`None`) | Clear factory-report alert |
| Report still stale, refresh running | Clear factory-report alert |

All three checks passed with `REAL_EXIT=0`; that confirms the defect rather
than proving the requirement is met. `evaluate_factory_report` returns `None`
for all three cases. `page_findings` interprets a false-valued finding as
`pager.clear`. The pager's clear path withdraws the attention condition.
Relevant `infra_watchdog.py`, `pulse.py` and `report_walks.py` files match the
observed deployed commit exactly.

Thus alert suppression and confirmed recovery are conflated. An existing
alert can be withdrawn while observation is unavailable or while the report
is still stale. This fails the checkpoint's requirement to clear only after
recovery evidence. Also, a missing scheduler is not directly identified by
these report-age checks while an existing report remains fresh.

The delivery path names the `factory_report` condition, the infra watchdog as
source and the recovery runbook; live successful delivery remains unproven.
The concrete gap was handed to Claude, retaining its runtime repair ownership.
No competing repair, new gate or production fault injection was started.

## Freshness limit and remaining work

Output age is calculated from `generated_at`. It does not establish source
input freshness, ingestion completeness, or an independently checked source
watermark. A new report over old inputs can appear fresh. A quiet watchdog
also does not establish health when observation failed.

The final follow-up above addresses the following checkpoint steps:

1. Observe the next normal scheduled refresh and a changed, valid report.
2. Repair and verify the distinction between suppressing an alert and clearing
   a recovered condition, coordinated with Claude.
3. Recheck the deployed behavior and document notification delivery evidence
   without manufacturing a production failure.
4. Retain the input-freshness limitation unless separately proven.

Raw live API/status captures, report digest, probe source and full proof logs:
`/Users/owner/.codex/artifacts/repo-audit-checkpoint4-20261108/`.
The private probe was removed from the worktree after its run. This checkpoint
publishes verification findings only. Brian subsequently authorized the full
audit with optional assistance and no new blocking rules; checkpoint 3's
negative promotion result remains unchanged.
