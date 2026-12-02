# Task index

Status: **retired historical index**

These packets are evidence from the July review, not executable backlog.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.

There are **100 individual task packets**. Each includes scope, acceptance criteria, verification, dependencies, guardrails, suggested implementation areas, and traceability to the review.

## E00 — Product contract and governance

Define exactly what Agent OS is, what it promises, what must never regress, and what work is frozen until the trust foundation is real.

- [AOSV1-001 — Adopt the canonical product positioning](tasks/E00-product-contract-and-governance/AOSV1-001-adopt-the-canonical-product-positioning.md) — P0; dependencies: none
- [AOSV1-002 — Write the formal Agent OS threat model](tasks/E00-product-contract-and-governance/AOSV1-002-write-the-formal-agent-os-threat-model.md) — P0; dependencies: AOSV1-001
- [AOSV1-003 — Create a precise security and integrity claim lexicon](tasks/E00-product-contract-and-governance/AOSV1-003-create-a-precise-security-and-integrity-claim-lexicon.md) — P0; dependencies: AOSV1-002
- [AOSV1-004 — Codify non-regression invariants](tasks/E00-product-contract-and-governance/AOSV1-004-codify-non-regression-invariants.md) — P0; dependencies: AOSV1-002
- [AOSV1-005 — Enforce the feature freeze and release-gate process](tasks/E00-product-contract-and-governance/AOSV1-005-enforce-the-feature-freeze-and-release-gate-process.md) — P0; dependencies: AOSV1-002, AOSV1-003, AOSV1-004

## E01 — Real runtime isolation

Replace provider-specific soft boundaries with one disposable runtime boundary that covers execution and verification.

- [AOSV1-006 — Define the RuntimeProvider interface](tasks/E01-real-runtime-isolation/AOSV1-006-define-the-runtimeprovider-interface.md) — P0; dependencies: AOSV1-002, AOSV1-004
- [AOSV1-007 — Implement the first OCI sandbox runtime](tasks/E01-real-runtime-isolation/AOSV1-007-implement-the-first-oci-sandbox-runtime.md) — P0; dependencies: AOSV1-006
- [AOSV1-008 — Implement explicit readable and writable mount policy](tasks/E01-real-runtime-isolation/AOSV1-008-implement-explicit-readable-and-writable-mount-policy.md) — P0; dependencies: AOSV1-006, AOSV1-007
- [AOSV1-009 — Enforce default-deny network egress](tasks/E01-real-runtime-isolation/AOSV1-009-enforce-default-deny-network-egress.md) — P0; dependencies: AOSV1-006, AOSV1-007
- [AOSV1-010 — Build the model API and secrets broker](tasks/E01-real-runtime-isolation/AOSV1-010-build-the-model-api-and-secrets-broker.md) — P0; dependencies: AOSV1-008, AOSV1-009
- [AOSV1-011 — Enforce non-root execution and resource quotas](tasks/E01-real-runtime-isolation/AOSV1-011-enforce-non-root-execution-and-resource-quotas.md) — P0; dependencies: AOSV1-007, AOSV1-008, AOSV1-009
- [AOSV1-012 — Bound logs and guarantee process-tree cleanup](tasks/E01-real-runtime-isolation/AOSV1-012-bound-logs-and-guarantee-process-tree-cleanup.md) — P0; dependencies: AOSV1-007, AOSV1-011
- [AOSV1-013 — Move verification into the isolated runtime](tasks/E01-real-runtime-isolation/AOSV1-013-move-verification-into-the-isolated-runtime.md) — P0; dependencies: AOSV1-007, AOSV1-008, AOSV1-009, AOSV1-010, AOSV1-011, AOSV1-012
- [AOSV1-014 — Define and enforce the Grok containment policy](tasks/E01-real-runtime-isolation/AOSV1-014-define-and-enforce-the-grok-containment-policy.md) — P0; dependencies: AOSV1-006, AOSV1-007
- [AOSV1-015 — Define and enforce the Hermes containment policy](tasks/E01-real-runtime-isolation/AOSV1-015-define-and-enforce-the-hermes-containment-policy.md) — P0; dependencies: AOSV1-006, AOSV1-007
- [AOSV1-016 — Implement explicit trusted-host and isolated operating modes](tasks/E01-real-runtime-isolation/AOSV1-016-implement-explicit-trusted-host-and-isolated-operating-modes.md) — P0; dependencies: AOSV1-002, AOSV1-003, AOSV1-006, AOSV1-007
- [AOSV1-017 — Create the runtime conformance and escape test suite](tasks/E01-real-runtime-isolation/AOSV1-017-create-the-runtime-conformance-and-escape-test-suite.md) — P0; dependencies: AOSV1-007, AOSV1-008, AOSV1-009, AOSV1-010, AOSV1-011, AOSV1-012, AOSV1-013, AOSV1-014, AOSV1-015, AOSV1-016

## E02 — Structured agent protocol and adapter capabilities

Make agent capabilities explicit, prefer ACP-style structured sessions, and fail closed when an engine cannot satisfy mission policy.

- [AOSV1-018 — Define the engine capability manifest schema](tasks/E02-structured-agent-protocol-and-adapter-capabilities/AOSV1-018-define-the-engine-capability-manifest-schema.md) — P0; dependencies: AOSV1-003, AOSV1-006
- [AOSV1-019 — Add capability-based mission admission](tasks/E02-structured-agent-protocol-and-adapter-capabilities/AOSV1-019-add-capability-based-mission-admission.md) — P0; dependencies: AOSV1-018
- [AOSV1-020 — Implement the ACP client foundation](tasks/E02-structured-agent-protocol-and-adapter-capabilities/AOSV1-020-implement-the-acp-client-foundation.md) — P0; dependencies: AOSV1-018
- [AOSV1-021 — Add structured ACP integrations for primary engines](tasks/E02-structured-agent-protocol-and-adapter-capabilities/AOSV1-021-add-structured-acp-integrations-for-primary-engines.md) — P0; dependencies: AOSV1-020
- [AOSV1-022 — Harden the legacy CLI fallback contract](tasks/E02-structured-agent-protocol-and-adapter-capabilities/AOSV1-022-harden-the-legacy-cli-fallback-contract.md) — P0; dependencies: AOSV1-018
- [AOSV1-023 — Normalize structured run and permission events](tasks/E02-structured-agent-protocol-and-adapter-capabilities/AOSV1-023-normalize-structured-run-and-permission-events.md) — P0; dependencies: AOSV1-020, AOSV1-021, AOSV1-022
- [AOSV1-024 — Verify provider, model, auth, and reviewer independence](tasks/E02-structured-agent-protocol-and-adapter-capabilities/AOSV1-024-verify-provider-model-auth-and-reviewer-independence.md) — P0; dependencies: AOSV1-018, AOSV1-023
- [AOSV1-025 — Classify usage completeness and add adapter conformance diagnostics](tasks/E02-structured-agent-protocol-and-adapter-capabilities/AOSV1-025-classify-usage-completeness-and-add-adapter-conformance-diagnostics.md) — P0; dependencies: AOSV1-017, AOSV1-018, AOSV1-021, AOSV1-022, AOSV1-023, AOSV1-024

## E03 — Transactional workflow correctness

Turn the mission lifecycle into a legal, transactional, restart-safe workflow with durable effects and explicit domain boundaries.

- [AOSV1-026 — Define the legal mission transition table](tasks/E03-transactional-workflow-correctness/AOSV1-026-define-the-legal-mission-transition-table.md) — P0; dependencies: AOSV1-004
- [AOSV1-027 — Implement the transactional workflow reducer](tasks/E03-transactional-workflow-correctness/AOSV1-027-implement-the-transactional-workflow-reducer.md) — P0; dependencies: AOSV1-026
- [AOSV1-028 — Add mission ownership epochs and worker leases](tasks/E03-transactional-workflow-correctness/AOSV1-028-add-mission-ownership-epochs-and-worker-leases.md) — P0; dependencies: AOSV1-027
- [AOSV1-029 — Make admission, lease acquisition, and run creation atomic](tasks/E03-transactional-workflow-correctness/AOSV1-029-make-admission-lease-acquisition-and-run-creation-atomic.md) — P0; dependencies: AOSV1-027, AOSV1-028
- [AOSV1-030 — Persist durable path leases and engine quotas](tasks/E03-transactional-workflow-correctness/AOSV1-030-persist-durable-path-leases-and-engine-quotas.md) — P0; dependencies: AOSV1-029
- [AOSV1-031 — Implement a durable transactional outbox](tasks/E03-transactional-workflow-correctness/AOSV1-031-implement-a-durable-transactional-outbox.md) — P0; dependencies: AOSV1-027
- [AOSV1-032 — Build restart-safe effect workers and persistent idempotency](tasks/E03-transactional-workflow-correctness/AOSV1-032-build-restart-safe-effect-workers-and-persistent-idempotency.md) — P0; dependencies: AOSV1-031
- [AOSV1-033 — Rebuild startup reconciliation and pipeline recovery](tasks/E03-transactional-workflow-correctness/AOSV1-033-rebuild-startup-reconciliation-and-pipeline-recovery.md) — P0; dependencies: AOSV1-027, AOSV1-028, AOSV1-030, AOSV1-031, AOSV1-032
- [AOSV1-034 — Add concurrency, race, and crash-fuzz testing](tasks/E03-transactional-workflow-correctness/AOSV1-034-add-concurrency-race-and-crash-fuzz-testing.md) — P0; dependencies: AOSV1-029, AOSV1-030, AOSV1-031, AOSV1-032, AOSV1-033
- [AOSV1-035 — Migrate mutable operational tables to rebuildable projections](tasks/E03-transactional-workflow-correctness/AOSV1-035-migrate-mutable-operational-tables-to-rebuildable-projections.md) — P0; dependencies: AOSV1-027, AOSV1-033
- [AOSV1-036 — Decompose MissionService into explicit domains](tasks/E03-transactional-workflow-correctness/AOSV1-036-decompose-missionservice-into-explicit-domains.md) — P0; dependencies: AOSV1-026, AOSV1-027, AOSV1-029, AOSV1-031, AOSV1-033, AOSV1-035

## E04 — Complete verification and review

Make every verification and review verdict complete, reproducible, exact-head-bound, and fail closed on missing evidence.

- [AOSV1-037 — Generate a complete changed-file manifest](tasks/E04-complete-verification-and-review/AOSV1-037-generate-a-complete-changed-file-manifest.md) — P0; dependencies: AOSV1-004, AOSV1-013
- [AOSV1-038 — Hash file contents and handle binary/generated artifacts](tasks/E04-complete-verification-and-review/AOSV1-038-hash-file-contents-and-handle-binary-generated-artifacts.md) — P0; dependencies: AOSV1-037
- [AOSV1-039 — Make Git inspection fail closed](tasks/E04-complete-verification-and-review/AOSV1-039-make-git-inspection-fail-closed.md) — P0; dependencies: AOSV1-037
- [AOSV1-040 — Implement deterministic complete diff chunking](tasks/E04-complete-verification-and-review/AOSV1-040-implement-deterministic-complete-diff-chunking.md) — P0; dependencies: AOSV1-037, AOSV1-038, AOSV1-039
- [AOSV1-041 — Define file-anchored and chunk-anchored reviewer verdicts](tasks/E04-complete-verification-and-review/AOSV1-041-define-file-anchored-and-chunk-anchored-reviewer-verdicts.md) — P0; dependencies: AOSV1-040
- [AOSV1-042 — Aggregate complete review coverage before approval](tasks/E04-complete-verification-and-review/AOSV1-042-aggregate-complete-review-coverage-before-approval.md) — P0; dependencies: AOSV1-040, AOSV1-041
- [AOSV1-043 — Bind review receipts to exact evidence and identities](tasks/E04-complete-verification-and-review/AOSV1-043-bind-review-receipts-to-exact-evidence-and-identities.md) — P0; dependencies: AOSV1-024, AOSV1-037, AOSV1-038, AOSV1-042
- [AOSV1-044 — Add deterministic policy checks before model review](tasks/E04-complete-verification-and-review/AOSV1-044-add-deterministic-policy-checks-before-model-review.md) — P0; dependencies: AOSV1-037, AOSV1-038
- [AOSV1-045 — Attest the verification environment and command execution](tasks/E04-complete-verification-and-review/AOSV1-045-attest-the-verification-environment-and-command-execution.md) — P0; dependencies: AOSV1-013, AOSV1-037, AOSV1-038
- [AOSV1-046 — Enforce reviewer tiers and fallback semantics at runtime](tasks/E04-complete-verification-and-review/AOSV1-046-enforce-reviewer-tiers-and-fallback-semantics-at-runtime.md) — P0; dependencies: AOSV1-024, AOSV1-041, AOSV1-042, AOSV1-043
- [AOSV1-047 — Build the complete-review operator experience](tasks/E04-complete-verification-and-review/AOSV1-047-build-the-complete-review-operator-experience.md) — P0; dependencies: AOSV1-037, AOSV1-038, AOSV1-040, AOSV1-041, AOSV1-042, AOSV1-043, AOSV1-044, AOSV1-045, AOSV1-046

## E05 — Evaluation and proof of value

Measure whether Agent OS actually improves correctness, review quality, cost, latency, and human attention versus direct agents.

- [AOSV1-048 — Define the evaluation record and metric schema](tasks/E05-evaluation-and-proof-of-value/AOSV1-048-define-the-evaluation-record-and-metric-schema.md) — P1; dependencies: AOSV1-004
- [AOSV1-049 — Build a representative real-task corpus](tasks/E05-evaluation-and-proof-of-value/AOSV1-049-build-a-representative-real-task-corpus.md) — P1; dependencies: AOSV1-048
- [AOSV1-050 — Add adversarial repository and planted-defect evaluations](tasks/E05-evaluation-and-proof-of-value/AOSV1-050-add-adversarial-repository-and-planted-defect-evaluations.md) — P1; dependencies: AOSV1-048
- [AOSV1-051 — Run repeated stochastic trials](tasks/E05-evaluation-and-proof-of-value/AOSV1-051-run-repeated-stochastic-trials.md) — P1; dependencies: AOSV1-049, AOSV1-050
- [AOSV1-052 — Establish direct-agent baselines and system ablations](tasks/E05-evaluation-and-proof-of-value/AOSV1-052-establish-direct-agent-baselines-and-system-ablations.md) — P1; dependencies: AOSV1-051
- [AOSV1-053 — Measure human attention and post-merge outcomes](tasks/E05-evaluation-and-proof-of-value/AOSV1-053-measure-human-attention-and-post-merge-outcomes.md) — P1; dependencies: AOSV1-048, AOSV1-049
- [AOSV1-054 — Standardize cost, latency, reliability, and policy metrics](tasks/E05-evaluation-and-proof-of-value/AOSV1-054-standardize-cost-latency-reliability-and-policy-metrics.md) — P1; dependencies: AOSV1-025, AOSV1-048, AOSV1-051
- [AOSV1-055 — Create release thresholds and continuous evaluation CI](tasks/E05-evaluation-and-proof-of-value/AOSV1-055-create-release-thresholds-and-continuous-evaluation-ci.md) — P1; dependencies: AOSV1-051, AOSV1-052, AOSV1-053, AOSV1-054

## E06 — Provenance v2 and external verification

Upgrade the graph and evidence packs from local corruption detection to externally verifiable, signed, schema-stable evidence.

- [AOSV1-056 — Commit the complete artifact envelope](tasks/E06-provenance-v2-and-external-verification/AOSV1-056-commit-the-complete-artifact-envelope.md) — P1; dependencies: AOSV1-004
- [AOSV1-057 — Commit asserted edges and relationship metadata](tasks/E06-provenance-v2-and-external-verification/AOSV1-057-commit-asserted-edges-and-relationship-metadata.md) — P1; dependencies: AOSV1-056
- [AOSV1-058 — Add Merkle checkpoints and a compatibility migration](tasks/E06-provenance-v2-and-external-verification/AOSV1-058-add-merkle-checkpoints-and-a-compatibility-migration.md) — P1; dependencies: AOSV1-056, AOSV1-057
- [AOSV1-059 — Sign and externally anchor checkpoints](tasks/E06-provenance-v2-and-external-verification/AOSV1-059-sign-and-externally-anchor-checkpoints.md) — P1; dependencies: AOSV1-058
- [AOSV1-060 — Build the standalone evidence verifier](tasks/E06-provenance-v2-and-external-verification/AOSV1-060-build-the-standalone-evidence-verifier.md) — P1; dependencies: AOSV1-056, AOSV1-057, AOSV1-058, AOSV1-059
- [AOSV1-061 — Define evidence-pack v2 and stable schemas](tasks/E06-provenance-v2-and-external-verification/AOSV1-061-define-evidence-pack-v2-and-stable-schemas.md) — P1; dependencies: AOSV1-056, AOSV1-057, AOSV1-060
- [AOSV1-062 — Add selective disclosure, redaction, and secret scanning](tasks/E06-provenance-v2-and-external-verification/AOSV1-062-add-selective-disclosure-redaction-and-secret-scanning.md) — P1; dependencies: AOSV1-061
- [AOSV1-063 — Create provenance tampering tests and claims guidance](tasks/E06-provenance-v2-and-external-verification/AOSV1-063-create-provenance-tampering-tests-and-claims-guidance.md) — P1; dependencies: AOSV1-056, AOSV1-057, AOSV1-058, AOSV1-059, AOSV1-060, AOSV1-061, AOSV1-062

## E07 — Repository policy and GitHub enforcement

Move security and delivery policy into repository-owned configuration and publish evidence as native GitHub checks.

- [AOSV1-064 — Define the repository-owned policy schema](tasks/E07-repository-policy-and-github-enforcement/AOSV1-064-define-the-repository-owned-policy-schema.md) — P1; dependencies: AOSV1-002, AOSV1-004
- [AOSV1-065 — Implement policy loading, validation, and explanation](tasks/E07-repository-policy-and-github-enforcement/AOSV1-065-implement-policy-loading-validation-and-explanation.md) — P1; dependencies: AOSV1-064
- [AOSV1-066 — Make repository policy authoritative over missions](tasks/E07-repository-policy-and-github-enforcement/AOSV1-066-make-repository-policy-authoritative-over-missions.md) — P1; dependencies: AOSV1-065
- [AOSV1-067 — Implement protected-path and evidence-based risk rules](tasks/E07-repository-policy-and-github-enforcement/AOSV1-067-implement-protected-path-and-evidence-based-risk-rules.md) — P1; dependencies: AOSV1-064, AOSV1-065
- [AOSV1-068 — Bind effective policy and exceptions into mission authority](tasks/E07-repository-policy-and-github-enforcement/AOSV1-068-bind-effective-policy-and-exceptions-into-mission-authority.md) — P1; dependencies: AOSV1-064, AOSV1-065, AOSV1-066, AOSV1-067
- [AOSV1-069 — Replace the static risk and routing shortcut safely](tasks/E07-repository-policy-and-github-enforcement/AOSV1-069-replace-the-static-risk-and-routing-shortcut-safely.md) — P1; dependencies: AOSV1-067
- [AOSV1-070 — Publish Agent OS evidence as a native GitHub check](tasks/E07-repository-policy-and-github-enforcement/AOSV1-070-publish-agent-os-evidence-as-a-native-github-check.md) — P1; dependencies: AOSV1-031, AOSV1-032, AOSV1-043, AOSV1-060, AOSV1-061, AOSV1-068
- [AOSV1-071 — Add branch-protection, policy-lint, and approval integration](tasks/E07-repository-policy-and-github-enforcement/AOSV1-071-add-branch-protection-policy-lint-and-approval-integration.md) — P1; dependencies: AOSV1-064, AOSV1-065, AOSV1-066, AOSV1-068, AOSV1-070

## E08 — Typed mission DAGs and integration work

Support decomposed work without timid MVP shrinkage by using independently verifiable child missions and an integration mission.

- [AOSV1-072 — Design parent intent and child-mission relationships within the taxonomy cap](tasks/E08-typed-mission-dags-and-integration-work/AOSV1-072-design-parent-intent-and-child-mission-relationships-within-the-taxonomy-cap.md) — P2; dependencies: AOSV1-004, AOSV1-026
- [AOSV1-073 — Add the decomposition planner contract](tasks/E08-typed-mission-dags-and-integration-work/AOSV1-073-add-the-decomposition-planner-contract.md) — P2; dependencies: AOSV1-072
- [AOSV1-074 — Validate DAG dependencies, path conflicts, and integration assumptions](tasks/E08-typed-mission-dags-and-integration-work/AOSV1-074-validate-dag-dependencies-path-conflicts-and-integration-assumptions.md) — P2; dependencies: AOSV1-030, AOSV1-072, AOSV1-073
- [AOSV1-075 — Implement child approval, DAG scheduling, and failure propagation](tasks/E08-typed-mission-dags-and-integration-work/AOSV1-075-implement-child-approval-dag-scheduling-and-failure-propagation.md) — P2; dependencies: AOSV1-027, AOSV1-029, AOSV1-030, AOSV1-031, AOSV1-072, AOSV1-073, AOSV1-074
- [AOSV1-076 — Create the explicit integration mission](tasks/E08-typed-mission-dags-and-integration-work/AOSV1-076-create-the-explicit-integration-mission.md) — P2; dependencies: AOSV1-037, AOSV1-042, AOSV1-043, AOSV1-073, AOSV1-074, AOSV1-075
- [AOSV1-077 — Build DAG supervision, evidence, and evaluation](tasks/E08-typed-mission-dags-and-integration-work/AOSV1-077-build-dag-supervision-evidence-and-evaluation.md) — P2; dependencies: AOSV1-048, AOSV1-052, AOSV1-072, AOSV1-073, AOSV1-074, AOSV1-075, AOSV1-076

## E09 — Interactive supervision and attention

Give the operator precise, append-only intervention controls without turning supervision into permission spam.

- [AOSV1-078 — Define the intervention artifact and command model](tasks/E09-interactive-supervision-and-attention/AOSV1-078-define-the-intervention-artifact-and-command-model.md) — P2; dependencies: AOSV1-004, AOSV1-027, AOSV1-031
- [AOSV1-079 — Implement pause, resume, terminate, and preserve-worktree controls](tasks/E09-interactive-supervision-and-attention/AOSV1-079-implement-pause-resume-terminate-and-preserve-worktree-controls.md) — P2; dependencies: AOSV1-012, AOSV1-028, AOSV1-032, AOSV1-033, AOSV1-078
- [AOSV1-080 — Implement append-only steering and agent question answering](tasks/E09-interactive-supervision-and-attention/AOSV1-080-implement-append-only-steering-and-agent-question-answering.md) — P2; dependencies: AOSV1-023, AOSV1-027, AOSV1-078
- [AOSV1-081 — Implement request-evidence and checkpoint controls](tasks/E09-interactive-supervision-and-attention/AOSV1-081-implement-request-evidence-and-checkpoint-controls.md) — P2; dependencies: AOSV1-023, AOSV1-037, AOSV1-045, AOSV1-078
- [AOSV1-082 — Implement fork, executor change, and reviewer escalation](tasks/E09-interactive-supervision-and-attention/AOSV1-082-implement-fork-executor-change-and-reviewer-escalation.md) — P2; dependencies: AOSV1-019, AOSV1-024, AOSV1-028, AOSV1-043, AOSV1-046, AOSV1-078
- [AOSV1-083 — Build candidate-run comparison and selection](tasks/E09-interactive-supervision-and-attention/AOSV1-083-build-candidate-run-comparison-and-selection.md) — P2; dependencies: AOSV1-037, AOSV1-043, AOSV1-048, AOSV1-052, AOSV1-078, AOSV1-082
- [AOSV1-084 — Upgrade attention, mobile parity, and intervention evidence](tasks/E09-interactive-supervision-and-attention/AOSV1-084-upgrade-attention-mobile-parity-and-intervention-evidence.md) — P2; dependencies: AOSV1-031, AOSV1-032, AOSV1-047, AOSV1-078, AOSV1-079, AOSV1-080, AOSV1-081, AOSV1-082, AOSV1-083

## E10 — Portability, onboarding, and release engineering

Remove personal-machine assumptions and make a stranger reach a safe first mission in under fifteen minutes.

- [AOSV1-085 — Remove personal-machine assumptions and define configuration layering](tasks/E10-portability-onboarding-and-release-engineering/AOSV1-085-remove-personal-machine-assumptions-and-define-configuration-layering.md) — P1; dependencies: AOSV1-002
- [AOSV1-086 — Support portable macOS and Linux isolated runtimes](tasks/E10-portability-onboarding-and-release-engineering/AOSV1-086-support-portable-macos-and-linux-isolated-runtimes.md) — P1; dependencies: AOSV1-006, AOSV1-007, AOSV1-008, AOSV1-009, AOSV1-085
- [AOSV1-087 — Ship Homebrew and uvx installation paths](tasks/E10-portability-onboarding-and-release-engineering/AOSV1-087-ship-homebrew-and-uvx-installation-paths.md) — P1; dependencies: AOSV1-085, AOSV1-086
- [AOSV1-088 — Detect engines, versions, authentication, and capabilities on first run](tasks/E10-portability-onboarding-and-release-engineering/AOSV1-088-detect-engines-versions-authentication-and-capabilities-on-first-run.md) — P1; dependencies: AOSV1-018, AOSV1-021, AOSV1-022, AOSV1-024, AOSV1-025, AOSV1-085
- [AOSV1-089 — Build a scratch-repository demo mission and sub-fifteen-minute onboarding](tasks/E10-portability-onboarding-and-release-engineering/AOSV1-089-build-a-scratch-repository-demo-mission-and-sub-fifteen-minute-onboarding.md) — P1; dependencies: AOSV1-017, AOSV1-025, AOSV1-047, AOSV1-055, AOSV1-087, AOSV1-088
- [AOSV1-090 — Make operating mode, telemetry, support, and doctor behavior explicit](tasks/E10-portability-onboarding-and-release-engineering/AOSV1-090-make-operating-mode-telemetry-support-and-doctor-behavior-explicit.md) — P1; dependencies: AOSV1-003, AOSV1-016, AOSV1-017, AOSV1-025, AOSV1-085, AOSV1-088
- [AOSV1-091 — Complete backup, restore, signed updates, release docs, and public-alpha gating](tasks/E10-portability-onboarding-and-release-engineering/AOSV1-091-complete-backup-restore-signed-updates-release-docs-and-public-alpha-gating.md) — P1; dependencies: AOSV1-055, AOSV1-063, AOSV1-070, AOSV1-085, AOSV1-086, AOSV1-087, AOSV1-088, AOSV1-089, AOSV1-090

## E11 — Outcome-aware routing, memory, skills, and impact

Only after trustworthy evidence exists, turn static heuristics into calibrated organizational learning.

- [AOSV1-092 — Rename static routing and enforce hard mission budgets](tasks/E11-outcome-aware-routing-memory-skills-and-impact/AOSV1-092-rename-static-routing-and-enforce-hard-mission-budgets.md) — P2; dependencies: AOSV1-025, AOSV1-054, AOSV1-069
- [AOSV1-093 — Build calibrated outcome-driven routing](tasks/E11-outcome-aware-routing-memory-skills-and-impact/AOSV1-093-build-calibrated-outcome-driven-routing.md) — P2; dependencies: AOSV1-048, AOSV1-049, AOSV1-051, AOSV1-052, AOSV1-053, AOSV1-054, AOSV1-055, AOSV1-092
- [AOSV1-094 — Upgrade memory into sourced, contradiction-aware organizational facts](tasks/E11-outcome-aware-routing-memory-skills-and-impact/AOSV1-094-upgrade-memory-into-sourced-contradiction-aware-organizational-facts.md) — P2; dependencies: AOSV1-048, AOSV1-055, AOSV1-063
- [AOSV1-095 — Create the skill promotion pipeline from successful work](tasks/E11-outcome-aware-routing-memory-skills-and-impact/AOSV1-095-create-the-skill-promotion-pipeline-from-successful-work.md) — P2; dependencies: AOSV1-048, AOSV1-052, AOSV1-055, AOSV1-094
- [AOSV1-096 — Separate artifact lineage impact from code and runtime blast radius](tasks/E11-outcome-aware-routing-memory-skills-and-impact/AOSV1-096-separate-artifact-lineage-impact-from-code-and-runtime-blast-radius.md) — P2; dependencies: AOSV1-037, AOSV1-048, AOSV1-055, AOSV1-067
- [AOSV1-097 — Separate operational telemetry from the outcome scoreboard](tasks/E11-outcome-aware-routing-memory-skills-and-impact/AOSV1-097-separate-operational-telemetry-from-the-outcome-scoreboard.md) — P2; dependencies: AOSV1-048, AOSV1-053, AOSV1-054, AOSV1-055

## E12 — Team and enterprise controls

Add multi-user governance, remote execution, organizational controls, and enterprise operations only after the personal trust loop is proven.

- [AOSV1-098 — Add multi-user identity, RBAC, approval groups, and separation of duties](tasks/E12-team-and-enterprise-controls/AOSV1-098-add-multi-user-identity-rbac-approval-groups-and-separation-of-duties.md) — P3; dependencies: AOSV1-059, AOSV1-061, AOSV1-064, AOSV1-066, AOSV1-070, AOSV1-071
- [AOSV1-099 — Add remote runners, enterprise secrets, SSO, organization policy, and retention](tasks/E12-team-and-enterprise-controls/AOSV1-099-add-remote-runners-enterprise-secrets-sso-organization-policy-and-retention.md) — P3; dependencies: AOSV1-010, AOSV1-017, AOSV1-059, AOSV1-064, AOSV1-071, AOSV1-098
- [AOSV1-100 — Add enterprise audit export, quotas, high availability, and deployment operations](tasks/E12-team-and-enterprise-controls/AOSV1-100-add-enterprise-audit-export-quotas-high-availability-and-deployment-operations.md) — P3; dependencies: AOSV1-055, AOSV1-059, AOSV1-060, AOSV1-061, AOSV1-070, AOSV1-091, AOSV1-098, AOSV1-099
