# Release gates

A public-safe release requires all seven claims below to be independently testable and green. Unit tests alone are insufficient.

## RG-1 — Real network denial

When a mission policy denies network access, unauthorized sockets, DNS, and direct egress fail at the runtime boundary. Tool-level web disablement is not sufficient.

Primary tasks: `AOSV1-009`, `AOSV1-017`.

## RG-2 — Real path capabilities

Declared readable and writable paths are runtime capabilities. The agent cannot read undeclared host secrets or write outside approved roots.

Primary tasks: `AOSV1-008`, `AOSV1-017`.

## RG-3 — No host verification of agent-modified code

Every verification command executes inside the approved disposable runtime or a stricter fresh runtime, never directly as the Agent OS host user.

Primary tasks: `AOSV1-013`, `AOSV1-017`, `AOSV1-045`.

## RG-4 — Race-safe workflow state

A stale poller, request, worker, or previous server process cannot overwrite a newer mission state or duplicate an external effect.

Primary tasks: `AOSV1-027` through `AOSV1-034`.

## RG-5 — Complete review evidence

A reviewer cannot approve a truncated, empty, missing, or partially covered diff. Every changed artifact is in the manifest and coverage set.

Primary tasks: `AOSV1-037` through `AOSV1-047`.

## RG-6 — Tamper-evident evidence

Modification of payload, provenance, node metadata, asserted relationships, review binding, receipts, or signatures is detectable by the standalone verifier. Strong claims require a valid signature and external anchor.

Primary tasks: `AOSV1-056` through `AOSV1-063`.

## RG-7 — Independent CI attestation

An independent CI environment runs the runtime conformance, workflow race, review-completeness, provenance-tampering, and controlled evaluation gates for the exact release artifact.

Primary tasks: `AOSV1-017`, `AOSV1-034`, `AOSV1-055`, `AOSV1-063`, `AOSV1-091`.
