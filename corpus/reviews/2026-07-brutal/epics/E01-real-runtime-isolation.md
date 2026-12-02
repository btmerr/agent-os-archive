# E01 — Real runtime isolation

Replace provider-specific soft boundaries with one disposable runtime boundary that covers execution and verification.

- Phase: **1**
- Default priority: **P0**
- Task count: **12**

## Exit criteria

- Every task in this epic is complete or explicitly superseded.
- The canonical test suite remains green.
- Relevant release gates have observed evidence.
- No task weakened the baseline invariants.

## Tasks

- [AOSV1-006](../tasks/E01-real-runtime-isolation/AOSV1-006-define-the-runtimeprovider-interface.md) — Define the RuntimeProvider interface (P0)
- [AOSV1-007](../tasks/E01-real-runtime-isolation/AOSV1-007-implement-the-first-oci-sandbox-runtime.md) — Implement the first OCI sandbox runtime (P0)
- [AOSV1-008](../tasks/E01-real-runtime-isolation/AOSV1-008-implement-explicit-readable-and-writable-mount-policy.md) — Implement explicit readable and writable mount policy (P0)
- [AOSV1-009](../tasks/E01-real-runtime-isolation/AOSV1-009-enforce-default-deny-network-egress.md) — Enforce default-deny network egress (P0)
- [AOSV1-010](../tasks/E01-real-runtime-isolation/AOSV1-010-build-the-model-api-and-secrets-broker.md) — Build the model API and secrets broker (P0)
- [AOSV1-011](../tasks/E01-real-runtime-isolation/AOSV1-011-enforce-non-root-execution-and-resource-quotas.md) — Enforce non-root execution and resource quotas (P0)
- [AOSV1-012](../tasks/E01-real-runtime-isolation/AOSV1-012-bound-logs-and-guarantee-process-tree-cleanup.md) — Bound logs and guarantee process-tree cleanup (P0)
- [AOSV1-013](../tasks/E01-real-runtime-isolation/AOSV1-013-move-verification-into-the-isolated-runtime.md) — Move verification into the isolated runtime (P0)
- [AOSV1-014](../tasks/E01-real-runtime-isolation/AOSV1-014-define-and-enforce-the-grok-containment-policy.md) — Define and enforce the Grok containment policy (P0)
- [AOSV1-015](../tasks/E01-real-runtime-isolation/AOSV1-015-define-and-enforce-the-hermes-containment-policy.md) — Define and enforce the Hermes containment policy (P0)
- [AOSV1-016](../tasks/E01-real-runtime-isolation/AOSV1-016-implement-explicit-trusted-host-and-isolated-operating-modes.md) — Implement explicit trusted-host and isolated operating modes (P0)
- [AOSV1-017](../tasks/E01-real-runtime-isolation/AOSV1-017-create-the-runtime-conformance-and-escape-test-suite.md) — Create the runtime conformance and escape test suite (P0)
