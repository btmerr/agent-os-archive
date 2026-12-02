---
title: Runtime and test purpose review 007 shard 010
source: repo
fetched: 2026-11-08
kind: research
corpus_status: current
applies: planning, review
---

# Scope

Assigned paths 256–285 individually reviewed at a107f1d6af1a493eb01e59f67cd8278fd26aa1ca. All 30 accepted records describe test harnesses, historical snapshots or fixture contracts.

Large JSON fixtures were inspected through structure, named cases, expected outcomes and selected complete input cases. This does not claim every scalar or historical expectation was independently verified. Historical fixtures remain valid supporting specifications. No test or fixture process was executed.

| Path | Source read | Inspected responsibility |
| --- | --- | --- |
| `tests/canvas_revision_fixture.py` | full [[1, 130]] | Compute fixture revision metadata with the real canvas change helper and expose a loopback-only history-seeding endpoint. |
| `tests/factories.py` | AST inventory and excerpts [[27, 110], [132, 172], [186, 225]] | Centralize cleanup order and real native workflow/job setup while scripted planning turns preserve explicit requirement coverage. |
| `tests/fixtures/acp_scripted_runtime.py` | full [[1, 133]] | Write one fixture output file and received-message log, emit scripted updates and optionally request client permission without network access. |
| `tests/fixtures/architecture_contract/cases.json` | Complete JSON parsed and read [[1, 72]] | Contrast view-to-artifact allowed imports, artifact-to-view forbidden imports and undeclared relationships, plus active/expired/removed exceptions. |
| `tests/fixtures/architecture_half_life/README.md` | full [[1, 20]] | Document why the added view-layer import violates dependency direction and how durable Decision or missing linkage changes interpretation. |
| `tests/fixtures/architecture_half_life/clean.py` | full [[1, 12]] | Supply the nonviolating baseline import set; this source is fixture input rather than an importable standalone implementation. |
| `tests/fixtures/architecture_half_life/degrading.json` | Complete JSON parsed and read [[1, 17]] | Expect degrading and identify the second Mission as the contributing change. |
| `tests/fixtures/architecture_half_life/stable.json` | Complete JSON parsed and read [[1, 21]] | Keep all revisions on the clean source baseline so no drift is inferred from history alone. |
| `tests/fixtures/architecture_half_life/superseded.json` | Complete JSON parsed and read [[1, 18]] | Expect superseded and retain the exact Decision identity rather than labeling the change unexplained degradation. |
| `tests/fixtures/architecture_half_life/uncertain.json` | Complete JSON parsed and read [[1, 21]] | Exercise visible uncertain evidence when graph linkage is incomplete instead of silently dropping the snapshot. |
| `tests/fixtures/architecture_half_life/violating.py` | full [[1, 13]] | Add exactly import agentos.server to the clean import set for deterministic dependency-direction drift. |
| `tests/fixtures/blocked_explanations.json` | JSON case inventory, all expected mappings and initial input excerpts [] | Cover authentication, quota, scope, stale approval, verification, offline delivery, uncertain effects and unknown causes without inventing retry authority. |
| `tests/fixtures/capability_manifest/cases.json` | JSON structure, all case expectations and initial 1900 serialized characters [] | Distinguish mechanical enforcement, advisory hostname/package limits and unsupported ambient credentials across Seatbelt, Fly, Linux and Xcode cases. |
| `tests/fixtures/completion_certificate/cases.json` | JSON case inventory, complete expected certificates and initial input excerpt [] | Keep candidate readiness separate from complete proof and identify the precise rerun or deferred obligation for missing or stale facts. |
| `tests/fixtures/control_evidence_result.json` | Complete JSON parsed and read [[1, 33]] | Bind two synthetic Builds and three controls to evidence references; self-review remains the one unmet control. |
| `tests/fixtures/corpus_retrieval_cases.json` | JSON case inventory and initial 1900 serialized characters; later path sets not read individually [] | Exercise doctrine and procedure selection across security, planning, review, deployment, tools and product research using dated fixture expectations. |
| `tests/fixtures/decomposition_preview/cases.json` | JSON case inventory, all expectations, initial case excerpt and complete shared-schema case [] | Bind proposed child scopes and shared obligations to expected order and parallel/serialized pairs. |
| `tests/fixtures/delegation_frontier_cases.json` | Complete JSON parsed and read [[1, 147]] | Contrast owner-directed divergence, incomplete cost, cheaper observed execution and explicit decline without a live graph. |
| `tests/fixtures/execution_contract/local_v1.json` | All top-level fields indexed; complete envelope/intent and initial candidate/receipt excerpts [] | Bind JobEnvelope, LaunchIntent, receipt and CandidateBundle identities; placement remains local and candidate bytes have a digest/size. |
| `tests/fixtures/execution_contract/ssh_v1.json` | All top-level fields indexed; complete envelope/intent and initial candidate/receipt excerpts [] | Change the candidate handoff to branch/base/head identity while retaining the fixture local envelope and receipt placement; this is not proof of a deployed SSH run. |
| `tests/fixtures/kimi_run_cases.json` | Complete JSON parsed and read [[1, 1]] | Specify session, event, token, final-message and error observations while leaving unreported cost null. |
| `tests/fixtures/kimi_stream_provider_error.jsonl` | full [[1, 3]] | Retain the provider_error shape and nine-token usage for adapter error normalization. |
| `tests/fixtures/kimi_stream_success.jsonl` | full [[1, 7]] | Exercise tolerant stream parsing while retaining final completion text and 154 observed tokens. |
| `tests/fixtures/procedure_replay.json` | Complete JSON parsed and read [[1, 45]] | Retain the original merged source lineage while status remains proposed; the fixture itself grants no replay authority. |
| `tests/fixtures/program_bench/cases.json` | All case identities/expectations indexed; complete first long-horizon and first maintenance case read [] | Separate scripted hidden-verifier outcomes from historical maintenance observations; include restart, provider switch, base drift, conflicting children and incomplete completion cases. |
| `tests/fixtures/program_conflicts/cases.json` | All case identities/classifications plus initial 1700 source characters [] | Cover shared paths, consumers, generated/schema/test/symbol facts, incomplete dossiers and protected scopes without converting advisory disjointness into integration authority. |
| `tests/fixtures/program_product/cases.json` | All case expectations plus initial source excerpt and complete stale/base-change case [] | Exercise all child states and stale/missing/failed evidence, including exact invalidation after a base change. |
| `tests/fixtures/program_reducer/cases.json` | All case expectations and initial 1700 source characters; later input fact tables not fully read [] | Require all prerequisites, postconditions and final proof; preserve running children under invalidation and expose exact affected descendant closure. |
| `tests/fixtures/response_shape_contract.json` | Top-level response inventory, entry counts, initial 1700 characters and fleet sample; consumer assertion inspected [] | Compare complete captured response shapes against a checked-in schema-like fixture and retain route-twin parity. |
| `tests/fixtures/scorer_replay.json` | Source note, case count, criterion keys, initial 1700 characters and last case; replay assertion inspected [] | Keep historical eight-observation criterion data to prove verdict compatibility without replaying provider requests. |


# Validation and limits

The existing optional reader and corpus metadata parser validate this shard. All referenced proof modules exist. The SSH wire fixture changes candidate handoff shape while its envelope/receipt placement remains local; no live SSH execution is claimed.
