---
title: Test purpose review 013-test-purpose-003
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
| `tests/test_brain_progress.py` | Class inventory and selected assertion bodies [[133, 176]] | Retry transient turn failure without a new wake, stop after bounded exhaustion and resume only after new progress. |
| `tests/test_brain_read_models_native.py` | Class inventory and selected assertion bodies [[489, 526]] | Keep every phase of one sense on the same database snapshot and expose newly committed Idea revisions only on the next sense. |
| `tests/test_brain_recovery.py` | Class inventory and selected assertion bodies [[149, 192], [1045, 1060]] | Recognize verification environment failures separately from assertion failures and keep historical semantic suggestions from auto-dispatching. |
| `tests/test_brain_report_startup.py` | full [[1, 14]] | Run only --help in a child and require the Goal argument to be advertised. |
| `tests/test_brain_scope_narrowing_native.py` | Class inventory and selected assertion bodies [[136, 169], [200, 215]] | Refuse publication after pause or lease expiry and roll back composed proof changes instead of deleting required obligations. |
| `tests/test_brain_semantic_recovery_native.py` | Class inventory and selected assertion bodies [[126, 165], [538, 547]] | Expose exact rejected-review bindings to the model, allow report-only inspection and stop resumed investigations under a paused Goal. |
| `tests/test_brain_senses.py` | Class inventory and selected assertion bodies [[151, 187], [542, 572]] | Reject traversal/symlink escapes, mark data untrusted and preserve valid JSON/omission accounting when context budgets fill. |
| `tests/test_brain_server.py` | Class inventory and selected assertion bodies [[157, 173], [1378, 1407]] | Keep Goal scope identical between status/thread and run the resident driver only after a new digest or explicit wake. |
| `tests/test_brain_thread_projection.py` | Class inventory and selected assertion bodies [[27, 67]] | Read only relevant repository/role/epoch cards and reflect newly appended Answers on the next thread view. |
| `tests/test_brain_tools.py` | Class inventory and selected assertion bodies [[115, 153]] | Send full context once per turn, append only new observations and reconstruct after failed resume without spending extra senses. |
| `tests/test_brain_transport_failover.py` | Class inventory and selected assertion bodies [[70, 103], [126, 151]] | Switch only to an eligible alternate when unpinned, retain the selected transport in graph history and page instead of switching when pinned. |
| `tests/test_brain_transport_health.py` | Class inventory and selected assertion bodies [[31, 64], [104, 130]] | Separate quota/auth/transport from reasoning failures and reset consecutive failures on a passed turn. |
| `tests/test_brain_trust.py` | Class inventory and selected assertion bodies [[164, 190], [208, 220]] | Reject changed world/version/eligibility bindings and require an owner channel rather than machine or unmarked answers. |
| `tests/test_brain_zero_touch_report.py` | Class inventory and selected assertion bodies [[294, 326], [338, 353]] | Require merged covered Missions and zero related owner touches; unrelated touches remain disclosed but do not fail the cohort. |
| `tests/test_browser_evidence_native.py` | Class inventory and selected assertion bodies [[45, 103]] | Keep screenshot bytes out of graph text and refuse changed Goal/principal/project/build authority or corrupted image data. |
| `tests/test_browser_http_native.py` | Class inventory and selected assertion bodies [[101, 124], [775, 787]] | Serve registered static bytes without bound-service construction and recover lost response evidence from one recorded Answer without replay. |
| `tests/test_browser_proof_timing.py` | Class inventory and selected assertion bodies [[107, 147]] | Record phase/case timings for fixture suites and retain interrupted rows, samples and cleanup facts after deadlines. |
| `tests/test_browser_sessions.py` | Class inventory and selected assertion bodies [[20, 61], [112, 125]] | Refuse missing current authority before launch and reject arbitrary scripts, selectors, foreign origins and malformed controls. |
| `tests/test_browser_sessions_native.py` | Class inventory and selected assertion bodies [[157, 169], [199, 235]] | Block stale controls, foreign side channels and changed authority; keep an uncertain POST from executing a second time. |
| `tests/test_build_delivery.py` | Class inventory and selected assertion bodies [[52, 87], [157, 165]] | Record observed published bytes once, reject stale/reader/changed-target actions and require verified independent review before merge. |
| `tests/test_build_explanation.py` | Class inventory and selected assertion bodies [[94, 131], [149, 158]] | Keep unknown costs distinct from zero and expose failed pre-landing gates with the recorded safe next action. |
| `tests/test_build_product.py` | Class inventory and selected assertion bodies [[46, 97]] | Map every canonical state and reserve Needs You for a live Decision; require full exact specification disclosure. |
| `tests/test_build_reconciliation.py` | Class inventory and selected assertion bodies [[175, 215]] | Keep absent facts unknown, invalidate stale proof despite merge and resolve redacted open effects only with matching receipts. |
| `tests/test_builds_api.py` | Class inventory and selected assertion bodies [[87, 120]] | Confirm acceptance only for the current canonical Run, head and manifest; stale or superseded evidence remains unrecorded. |
| `tests/test_bundles.py` | Class inventory and selected assertion bodies [[191, 241], [2059, 2083]] | Resolve current Conversation and approval history and keep zero-denominator calibration rates unavailable rather than zero. |
| `tests/test_capability_manifest.py` | Class inventory and selected assertion bodies [[57, 92], [130, 147]] | Require one capability per authority dimension and never weaken requested hard guarantees into advisory requests. |
| `tests/test_change_requirements.py` | Class inventory and selected assertion bodies [[154, 186], [592, 613]] | Report consumer/docs/proof/generated obligations while unavailable metadata leaves the original gate selection and refusals unchanged. |
| `tests/test_changed_manifest.py` | Class inventory and selected assertion bodies [[128, 136], [1733, 1748]] | Bind manifest digests to exact commits and keep lifecycle reducer verbs out of the extracted candidate pipeline. |
| `tests/test_checkpoint_delta.py` | Class inventory and selected assertion bodies [[113, 150], [154, 176]] | Reuse unchanged or moved members by digest, reject changed source seals and assemble an exact verified private target. |
| `tests/test_checkpoint_review.py` | Class inventory and selected assertion bodies [[376, 418], [988, 1011]] | Avoid model calls below the configured floor and distinguish completed on/off-track judgment from unavailable transports. |


# Limits

The existing record schema and reference paths were checked when each record was written. The optional purpose reader and corpus metadata parser validate finished shards. These are intended executable specifications, not passing-test or complete behavioral-coverage claims.
