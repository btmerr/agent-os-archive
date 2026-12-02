---
title: Test purpose review 013-test-purpose-004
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
| `tests/test_checkpoint_upload.py` | Class inventory and selected assertion bodies [[173, 208]] | Require ciphertext on the wire bound to object digest and key. |
| `tests/test_checkpoint_upload_native.py` | Class inventory and selected assertion bodies [[84, 125]] | Round-trip a real disposable database export through encrypted fake object storage and verify reconstructed seals. |
| `tests/test_choices_auditor.py` | Class inventory and selected assertion bodies [[60, 90], [174, 209]] | Exclude executor/reviewer engines and preserve exact candidate, ledger and review bindings without approve/block authority. |
| `tests/test_chunking.py` | Class inventory and selected assertion bodies [[60, 113]] | Reconstruct exact diff bytes and reject altered, reordered, duplicated or omitted chunk coverage. |
| `tests/test_claims.py` | Class inventory and selected assertion bodies [[120, 151], [255, 273]] | Derive containment labels from adapter facts and reject invented hashes or missing divergence evidence. |
| `tests/test_claude_executor_context.py` | full [[1, 105]] | Require strict MCP isolation and preserve missing usage values as unknown. |
| `tests/test_cli_conformance.py` | Class inventory and selected assertion bodies [[89, 117], [199, 206]] | Require generated fresh/resumed flags to be documented without launching provider CLIs. |
| `tests/test_cli_recovery.py` | full [[1, 18]] | Keep retry_run separate from initial run dispatch. |
| `tests/test_cockpit_transport.py` | Class inventory and selected assertion bodies [[185, 217], [351, 380]] | Keep compact rows answerable but bounded and preserve last successful resources after partial read failure. |
| `tests/test_codex_session_resume.py` | Class inventory and selected assertion bodies [[94, 127], [273, 294]] | Keep context only for matching sessions and report specific fresh-fallback reasons for changed identity or model. |
| `tests/test_command_center.py` | Class inventory and selected assertion bodies [[161, 205], [238, 255]] | Keep compact views aligned with server fields and distinguish cold Mission read failure from a confirmed empty or stale collection. |
| `tests/test_connector_devices.py` | Class inventory and selected assertion bodies [[88, 146]] | Persist public metadata only and consume invalid signatures without permitting a later replay to activate the device. |
| `tests/test_containment_parity.py` | Class inventory and selected assertion bodies [[381, 429]] | Give every adapter a per-run state root outside the candidate and remove scratch state with its run directory. |
| `tests/test_context_accounting.py` | Class inventory and selected assertion bodies [[44, 79]] | Count UTF-8 bytes without inventing tokens, preserve required content even above budget and replace omitted optional text with retrieval references. |
| `tests/test_context_accounting_native.py` | full [[1, 51]] | Keep prompt bytes distinct from provider usage and refuse private-project or revoked-reader access. |
| `tests/test_continuous_deploy.py` | Class inventory and selected assertion bodies [[2026, 2051], [4307, 4335]] | Park the same red candidate until new input and preserve checkout/service state when assurance floors decrease. |
| `tests/test_control_evidence.py` | Class inventory and selected assertion bodies [[119, 153], [168, 189]] | Trace satisfied controls to exact records and reject missing, duplicate, truncated or inconsistent Build scope. |
| `tests/test_conversation_history.py` | Class inventory and selected assertion bodies [[18, 41], [54, 79]] | Require scoped causal links and roll back history and Mission projection together when adoption fails. |
| `tests/test_cooccurrence.py` | Class inventory and selected assertion bodies [[116, 145], [370, 429]] | Exclude repository-root-only overlap and below-threshold single tokens from creating spurious derived relationships. |
| `tests/test_cooccurrence_recovery_native.py` | Class inventory and selected assertion bodies [[67, 109]] | Retain original uncertain history, bind one reconciliation receipt and respect event scope and effect order. |
| `tests/test_core_fly.py` | Class inventory and selected assertion bodies [[35, 70], [287, 323]] | Require private Fly service topology and exact-digest registry polling with bounded retries and redacted evidence. |
| `tests/test_core_release.py` | Class inventory and selected assertion bodies [[536, 562], [710, 728]] | Build only after a green exact-candidate gate and avoid any image/watcher creation for red gates or active-work holds. |
| `tests/test_core_supervisor.py` | Class inventory and selected assertion bodies [[90, 142]] | Wait for each child's readiness before starting the next and stop children in reverse order on SIGTERM. |
| `tests/test_corpus.py` | Class inventory and selected assertion bodies [[113, 155], [1669, 1695]] | Require deterministic bounded retrieval with qualified excerpts and keep explicit journey/proof structure in planning documents. |
| `tests/test_creator_flow.py` | Class inventory and selected assertion bodies [[635, 687], [927, 975]] | Compare exact completion-certificate fixtures and confirm only recorded verification/review/PR facts while merge/deploy/acceptance stay absent. |
| `tests/test_credential_broker.py` | Class inventory and selected assertion bodies [[102, 157]] | Record intent before provider calls, cache exact success and reject unknown fields, changed bindings or revoked authority without new mutation. |
| `tests/test_credential_transport.py` | full [[1, 75]] | Remove declared secrets from public metadata, reject undeclared or argv-exposed values and require exact pipe payload keys. |
| `tests/test_criterion_proof.py` | Class inventory and selected assertion bodies [[73, 113]] | Admit only explicit bound command proof and decline wrong candidates, skipped tests, missing evidence or partial coverage. |
| `tests/test_database_budgets.py` | Class inventory and selected assertion bodies [[22, 53]] | Set transaction-local deadlines, prevent nested widening and keep pooled connections usable after refused report writes. |
| `tests/test_database_performance.py` | Class inventory and selected assertion bodies [[169, 226]] | Preserve every row under cursor interleaving, honor row formats and leave transaction ownership with the caller while closing owned cursors. |


# Limits

The existing record schema and reference paths were checked when each record was written. The optional purpose reader and corpus metadata parser validate finished shards. These are intended executable specifications, not passing-test or complete behavioral-coverage claims.
