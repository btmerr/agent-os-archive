---
title: Test purpose review 013-test-purpose-006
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
| `tests/test_evidence_pack.py` | Class inventory and selected assertion bodies [[115, 163]] | Retain approval/run/review/audit/receipt provenance and change the pack digest when linked evidence changes. |
| `tests/test_execution_admission.py` | Class inventory and selected assertion bodies [[66, 101], [153, 180]] | Require observed controls for High Assurance, refuse tampered profiles and keep credential values out of evidence. |
| `tests/test_execution_cell_unit.py` | Class inventory and selected assertion bodies [[127, 171]] | Bind envelope annotations, keep image/input mounts read-only and restrict writable locations without running a container. |
| `tests/test_execution_contract.py` | Class inventory and selected assertion bodies [[156, 190], [595, 627]] | Reject tampered/unknown nested fields and derive execution obligations from the approved contract without a second authority source. |
| `tests/test_executor_scratch_state.py` | Class inventory and selected assertion bodies [[162, 180], [188, 219]] | Clean run scratch without touching candidate/live-state stand-ins and keep scratch files outside Git status and manifests. |
| `tests/test_executor_seam.py` | Class inventory and selected assertion bodies [[19, 50], [128, 166]] | Forward launch/liveness/cancel parameters once and preserve adapter environment, stdin and credential-key declarations. |
| `tests/test_external_candidate.py` | Class inventory and selected assertion bodies [[112, 150], [241, 259]] | Refuse missing or mismatched external policy before execution and retain received claims as unverified inert text. |
| `tests/test_extract_json.py` | full [[1, 121]] | Preserve outer envelopes under supported escape repair, keep rejected excerpts redacted and exclude prior attempt bytes from current results. |
| `tests/test_factory_analytics.py` | Class inventory and selected assertion bodies [[191, 205], [455, 474]] | Keep zero-diff and missing-token denominators explicit and compute cache share only from measured rows. |
| `tests/test_failure_cause.py` | Class inventory and selected assertion bodies [[150, 190], [241, 257]] | Honor structured infrastructure/child outcomes over misleading stderr and default ambiguous evidence to command failure. |
| `tests/test_failure_index.py` | full [[1, 82]] | Match pasted failure text to retained recovery episodes, sanitize FTS syntax and atomically replace old index contents. |
| `tests/test_fastlane.py` | Class inventory and selected assertion bodies [[125, 152], [223, 249]] | Sync the registered server checkout when known, disclose fallback and preserve automatic routing unless a justified executor is supplied. |
| `tests/test_fastlane_tool.py` | Class inventory and selected assertion bodies [[2263, 2296]] | Refuse a push when the post-gate lock is busy and let newer failed rerun verdicts override previous passing lanes. |
| `tests/test_feature_registry.py` | full [[1, 87]] | Reject missing tests/docs, invalid owners/checks and newly unclaimed modules while keeping the rendered document exact. |
| `tests/test_feature_status.py` | Class inventory and selected assertion bodies [[30, 56], [83, 111]] | Distinguish on-main from deployed, failed checks from unreachable unknown state and retain offline rendering. |
| `tests/test_file_purpose.py` | Class inventory and selected assertion bodies [[104, 153], [392, 415]] | Resolve mapped meaning canonically, reject duplicated metadata and separate working-tree observation from review baseline. |
| `tests/test_findability.py` | Class inventory and selected assertion bodies [[112, 155]] | Find known titles beyond initial product pages and retain distinct IDs, facets and restorable filtered view state. |
| `tests/test_fix_budget_continuation.py` | full [[1, 64]] | Ignore historical max_fix_runs values at failure settlement and require removed auto-fix launcher methods to stay absent. |
| `tests/test_fleet.py` | Class inventory and selected assertion bodies [[70, 121]] | Require a passing canary bound to current registry identity and isolate/redact pair-specific parking failures. |
| `tests/test_findability.mjs` | JavaScript test inventory and selected assertion bodies [[21, 51], [319, 359]] | Keep duplicate titles distinguishable and preserve query, filters, loaded pages, selection and scroll across back/reload/forward. |
| `tests/test_flight_recorder.py` | Class inventory and selected assertion bodies [[30, 93]] | Deduplicate identical bytes, expose missing blobs and count drops rather than blocking a Mission on a full recorder queue. |
| `tests/test_fly_exec.py` | Class inventory and selected assertion bodies [[419, 451], [763, 802]] | Start/create only eligible workers, respect machine-minute ceilings and continue observing/cancelling existing work at the ceiling. |
| `tests/test_fly_exec_provision.py` | Class inventory and selected assertion bodies [[96, 143]] | Print commands without reading tokens in dry-run and emit stable loadable stopped-host entries without recreating existing resources. |
| `tests/test_fly_gate_unit.py` | Class inventory and selected assertion bodies [[224, 249], [1411, 1436]] | Retain unobservable running work without fallback/destruction and record every created Machine before boot. |
| `tests/test_fly_planning_turns.py` | Class inventory and selected assertion bodies [[181, 222]] | Persist launch-unknown before remote effects and collect after restart without launching or replaying the provider again. |
| `tests/test_fly_verify.py` | Class inventory and selected assertion bodies [[308, 344], [1402, 1441]] | Reject tampered candidates/weak boundaries and refuse untrusted, nonprivate or symlinked control records. |
| `tests/test_follow_through.py` | Class inventory and selected assertion bodies [[48, 104]] | Avoid duplicate active children, restart dead drainers and terminate only the owned process group on close. |
| `tests/test_gate.py` | Class inventory and selected assertion bodies [[157, 201]] | Abort silent shards with structured diagnostics even when CPU advances and preserve explicit failed/wedged module attribution. |
| `tests/test_gate_contracts.py` | Class inventory and selected assertion bodies [[128, 163], [430, 443]] | Bind planning obligations to contract content and add only the path named by recognized omission failures. |
| `tests/test_gate_fail_closed.py` | Class inventory and selected assertion bodies [[57, 97], [319, 352]] | Keep unavailable scorers/reviewers non-approving and reject skipped/empty release checks or unreadable authority. |


# Limits

The existing record schema and reference paths were checked when each record was written. The optional purpose reader and corpus metadata parser validate finished shards. These are intended executable specifications, not passing-test or complete behavioral-coverage claims.
