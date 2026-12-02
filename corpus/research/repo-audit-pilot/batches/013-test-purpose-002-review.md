---
title: Test purpose review 013-test-purpose-002
source: repo
fetched: 2026-11-09
kind: research
corpus_status: current
applies: planning, review
---

# Scope

30 individually reviewed test or fixture paths at frozen source a107f1d6af1a493eb01e59f67cd8278fd26aa1ca. Full reads and targeted source evidence are distinguished below. Test names and entry indexes guided selection; selected implementation and assertion bodies substantiate each role. No tests were run.

| Path | Source read | Inspected responsibility |
| --- | --- | --- |
| `tests/test_attention_tool.py` | Class inventory and selected assertion bodies [[66, 102]] | Require repository-scoped stable keys, required context and labels while fake subprocesses prevent real GitHub effects. |
| `tests/test_audit_package.py` | Class inventory and selected assertion bodies [[44, 103]] | Separate modified bytes, omitted files, signature failures and stale packages; redacted sharing copies preserve the original. |
| `tests/test_auto_merge.py` | Class inventory and selected assertion bodies [[1189, 1215], [2824, 2851]] | Require one merge receipt and idempotent final state, and park after a second stale-base gate result rather than retry indefinitely. |
| `tests/test_backlog.py` | Class inventory and selected assertion bodies [[51, 84]] | Preserve immutable revision history and refuse stale-digest or repository-changing revisions without writes. |
| `tests/test_backlog_reads_native.py` | Class inventory and selected assertion bodies [[126, 166]] | Require constant statement count as history grows and exclude Brain history from eligibility hydration. |
| `tests/test_backup_restore.py` | Class inventory and selected assertion bodies [[74, 110]] | Verify snapshot integrity and count differences while preserving source bytes and the writable original graph. |
| `tests/test_backups.py` | Class inventory and selected assertion bodies [[301, 347]] | Require graph, policy, operational and run-artifact manifests with digests and explicit credential-reenrollment notes. |
| `tests/test_best_of_n.py` | Class inventory and selected assertion bodies [[228, 266], [377, 410]] | Select deterministically with fake scorers and preserve live-owner cohorts during reconciliation. |
| `tests/test_block_remedy.py` | Class inventory and selected assertion bodies [[84, 109], [168, 197]] | Bind the exact reply draft to a Decision, reject tampering and prevent repeated approval from invoking another reply. |
| `tests/test_blocker_severity.py` | full [[1, 26]] | Allow wording-only light signals even with docs_only=False, fail ambiguous concerns to behavioral and let enforcement markers dominate. |
| `tests/test_brain.py` | Class inventory and selected assertion bodies [[237, 260], [3029, 3041]] | Bind prompts to current state and target scope; paused or completed goals produce no provider turn. |
| `tests/test_brain_autopilot.py` | Class inventory and selected assertion bodies [[2032, 2087]] | Require the answered card to name all-queued scope and protected-path authority before adopting those wider actions. |
| `tests/test_brain_binding_root.py` | full [[1, 75]] | Prefer an enrolled current root or registered present checkout, while preserving explicit fallback and legacy graph behavior. |
| `tests/test_brain_browser.py` | Class inventory and selected assertion bodies [[17, 51], [97, 116]] | Close browsers before native services and attach the image belonging to selected controls rather than the latest unrelated session. |
| `tests/test_brain_browser_native.py` | Class inventory and selected assertion bodies [[211, 248], [270, 292]] | Deduplicate admitted jobs and refuse foreign/stale observations or paused/restarted gesture authority. |
| `tests/test_brain_canary.py` | Class inventory and selected assertion bodies [[199, 224]] | Require exactly five queued same-repository targets and the recognized standing-intent Goal instead of an untrusted copied Memory. |
| `tests/test_brain_continuation_autonomy.py` | full [[1, 38]] | Keep both light and enforcement continuation paths ask-first even when the declared severity is light. |
| `tests/test_brain_continuation_native.py` | Class inventory and selected assertion bodies [[97, 145]] | Settle authorized actions before another model turn and defer later instructions once until their blocking authorization resolves. |
| `tests/test_brain_continuity.py` | Class inventory and selected assertion bodies [[150, 186], [188, 229]] | Drop process-local sessions on provider replacement while preserving Goal, branch, memory and authorization facts in the graph. |
| `tests/test_brain_delegation.py` | Class inventory and selected assertion bodies [[44, 82], [2190, 2242]] | Reject malformed dependencies without creating Ideas and prevent a retry binding from claiming a different action or approving a Mission. |
| `tests/test_brain_engine_health_summary.py` | full [[1, 44]] | Treat available Fly engines as healthy without local canaries and let parked-host facts override a passing local result. |
| `tests/test_brain_eval.py` | Class inventory and selected assertion bodies [[29, 81]] | Require eight deterministic cases and invalidate recorded results when governance identity changes or is incomplete. |
| `tests/test_brain_gate.py` | Class inventory and selected assertion bodies [[101, 134], [561, 597]] | Resolve evidence only under its bound root and permit repair proposals only from complete verdicts; incomplete evidence requests reobservation. |
| `tests/test_brain_landing_native.py` | Class inventory and selected assertion bodies [[187, 222], [1097, 1109]] | Allow unrelated progress while a gate waits and reject a forged merged job result lacking a valid landing receipt. |
| `tests/test_brain_maintenance.py` | Class inventory and selected assertion bodies [[181, 205], [401, 419]] | Refuse paused, superseded, revoked or foreign scope; preserve zero fix budgets and High Assurance owner merge authority. |
| `tests/test_brain_maintenance_native.py` | Class inventory and selected assertion bodies [[225, 280]] | Recheck grants after gate/ready/issue boundaries and require zero provider mutations after authority changes. |
| `tests/test_brain_plane.py` | Class inventory and selected assertion bodies [[106, 134], [206, 232]] | Require Brain drivers to run in their plane, propagate worker readiness and respawn Brain without unnecessarily closing admission. |
| `tests/test_brain_planning_capabilities.py` | Class inventory and selected assertion bodies [[24, 59], [89, 105]] | Reject reviewer/executor conflicts and changed phase choices that attempt to reuse an existing Goal binding. |
| `tests/test_brain_planning_native.py` | Class inventory and selected assertion bodies [[77, 89], [2365, 2396]] | Roll back Mission and Decision publication atomically and prevent revoked principals or foreign/private records from entering delegated planning. |
| `tests/test_brain_product.py` | Class inventory and selected assertion bodies [[73, 126]] | Keep merge, deployment and completion distinct and prioritize unanswered authorization without hiding active work behind retrospective ratification. |


# Limits

The existing record schema and reference paths were checked when each record was written. The optional purpose reader and corpus metadata parser validate finished shards. These are intended executable specifications, not passing-test or complete behavioral-coverage claims.
