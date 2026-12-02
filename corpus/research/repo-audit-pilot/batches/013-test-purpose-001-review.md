---
title: Test purpose review 013-test-purpose-001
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
| `tests/fixtures/work_contract/eligibility.json` | Complete JSON read [[1, 57]] | Require an explicit approval Decision for Needs You and no current action after merge. |
| `tests/fixtures/work_contract/errors.json` | Complete JSON read [[1, 120]] | Cover absent records, invalid list limits, stale revision conflict and unauthenticated access. |
| `tests/fixtures/work_contract/lifecycle.json` | Complete JSON read [[1, 86]] | Retain pagination shapes and stable identifiers for empty collections and representative detail views. |
| `tests/gate_manifest.json` | Top-level structure/counts, first lane and hermetic/proof excerpts [] | Provide machine-readable selection inputs; an allowlist or historical timing is not a passing-test result. |
| `tests/governance_fixture.py` | full [[1, 42]] | Create a fresh schema per test and append credential staging provenance in the same control transaction. |
| `tests/governance_http_fixture.py` | full [[1, 64]] | Generate a private certificate, start the temporary server and close server, request contexts and jobs on exit. |
| `tests/governance_passkey_fixture.py` | full [[1, 49]] | Control origin, RP identity, user-verification and backup/count flags with an ephemeral EC key. |
| `tests/intent_trace_fixture.py` | full [[1, 106]] | Expose missing/browser criterion variants and one-shot stale-result or unavailable-followup refusals before successful retry. |
| `tests/native_case.py` | full [[1, 164]] | Reject missing native binaries and isolate each test's workspace, principal and projects without reading live DSNs. |
| `tests/support.py` | AST inventory and assertion/body excerpts [[85, 119], [152, 187], [202, 245], [357, 401]] | Preserve independent real-Git fixture copies and prove clone/copy fallback parity while diagnosing waits and leaked threads. |
| `tests/support_brain.py` | Class inventory and implementation excerpts [[12, 83], [85, 126]] | Bind scripted batch replies to observed world and Mission versions while keeping capabilities inert unless explicitly supplied. |
| `tests/support_scorer.py` | full [[1, 66]] | Convert selected grades to one-hot distributions and record prompts/results without a provider request. |
| `tests/test_acceptance_check.py` | Test inventory and assertion excerpts [[1, 14], [54, 98], [193, 217]] | Reject unsafe evidence URLs or missing bindings and distinguish required checks from proven enforcement using fake GitHub responses. |
| `tests/test_access_broker.py` | Class/test inventory and assertion excerpts [[141, 199], [784, 813]] | Require intent-first records, reconcile uncertain effects before retry and refuse changed candidate/repository bindings without another mutation. |
| `tests/test_acp_engine.py` | Class/test inventory and assertion excerpts [[245, 266], [309, 345]] | Verify ordered terminal events and reject permission/filesystem capabilities the headless driver does not grant. |
| `tests/test_adapters.py` | Class inventory and selected assertion bodies [[35, 70], [553, 590]] | Check isolation/network flags, fresh/resumed Codex state propagation and shared containment preparation with fixture executables. |
| `tests/test_admission_controller.py` | Class inventory and selected assertion bodies [[818, 859], [1081, 1110]] | Bind one slot-claim Evidence record to its assessment and ensure placement honors capacity before local preference. |
| `tests/test_admission_cross_process.py` | Class/test inventory and assertion excerpts [[133, 173]] | Race claims for one engine slot or protected path and require exactly one winner, then check persistence, release and recovery boundaries. |
| `tests/test_advisory_analytics.py` | Class/test inventory and assertion excerpts [[48, 79], [470, 487]] | Keep post-outcome labels out of features, withhold low-sample rates and attribute recovery episodes to recorded commands. |
| `tests/test_agent_protocol.py` | Class/test inventory and assertion excerpts [[214, 238], [323, 342]] | Require matching interrupt digest and exactly one permission reply; preserve in-doubt send outcomes without replay. |
| `tests/test_agent_tmux.py` | Class inventory and selected assertion bodies [[274, 289], [310, 331]] | Recover partial launcher failure without duplicates or resending startup input to existing windows. |
| `tests/test_analytics_refresh.py` | Class inventory and selected assertion bodies [[60, 87], [168, 205]] | Require fresh phase/index timestamps after rebuild while missing or stale artifacts remain advisory rather than command failures. |
| `tests/test_apns.py` | Class inventory and selected assertion bodies [[225, 275]] | Deduplicate scheduled channel sends and prune unregistered devices with provenance while redacting token/error material. |
| `tests/test_approval_binding.py` | Class inventory and selected assertion bodies [[108, 134]] | Reject expired/digest-changed authority and distinguish authorizing policy changes from cosmetic settings. |
| `tests/test_approval_laundering.py` | Class inventory and selected assertion bodies [[90, 122], [445, 457]] | Cover scope, arguments, time, tool, delegation and semantic substitutions, including post-review candidate edits. |
| `tests/test_architecture_contract.py` | Class inventory and selected assertion bodies [[345, 393]] | Treat unknown declarations explicitly and reject missing/stale/malformed module rows or absent focused proof references. |
| `tests/test_artifact_analytics.py` | Class inventory and selected assertion bodies [[69, 97], [149, 166]] | Expose node/depth truncation and exclude malformed, dangling and derived edges from asserted lineage impact. |
| `tests/test_artifact_identity.py` | Class inventory and selected assertion bodies [[207, 239], [392, 428]] | Bind descriptors and policy into the manifest digest and reject uncovered binary content while permitting bounded declared metadata. |
| `tests/test_assurance_suite.py` | Class inventory and selected assertion bodies [[47, 86], [632, 671]] | Fail skipped or below-floor attack coverage and refuse revoked, exposed or unproven protected suites and stale candidate reuse. |
| `tests/test_attention.py` | Class inventory and selected assertion bodies [[177, 211], [2168, 2198]] | Preserve complete consequence/goal context and make concurrent action taps yield one Answer plus a replay result. |


# Limits

The existing record schema and reference paths were checked when each record was written. The optional purpose reader and corpus metadata parser validate finished shards. These are intended executable specifications, not passing-test or complete behavioral-coverage claims.
