# Review-to-task traceability

Every review finding below maps to at least one task. This file is the omission check.

## F01

Agent OS should be positioned as a verified AI change-control plane, not as another generic multi-model coding harness.

**Tasks:** `AOSV1-001`

## F02

The one-digest approval model, exact base commit, observed facts, and exact-head delivery are core strengths that must not regress.

**Tasks:** `AOSV1-004`, `AOSV1-043`, `AOSV1-061`, `AOSV1-066`, `AOSV1-068`, `AOSV1-072`, `AOSV1-073`, `AOSV1-080`

## F03

The append-only typed artifact graph and causal provenance model are core strengths and the likely long-term substrate.

**Tasks:** `AOSV1-003`, `AOSV1-004`, `AOSV1-016`, `AOSV1-035`, `AOSV1-057`, `AOSV1-063`, `AOSV1-072`, `AOSV1-078`, `AOSV1-090`

## F04

The local-first cockpit, attention queue, mobile/desktop parity, receipts, and read-only GET architecture are meaningful current strengths.

**Tasks:** `AOSV1-004`, `AOSV1-023`, `AOSV1-047`, `AOSV1-053`, `AOSV1-081`, `AOSV1-084`

## F05

Current security and bounded-execution claims are stronger than the implementation can prove.

**Tasks:** `AOSV1-002`, `AOSV1-003`, `AOSV1-006`, `AOSV1-007`, `AOSV1-008`, `AOSV1-016`, `AOSV1-017`, `AOSV1-019`, `AOSV1-044`, `AOSV1-050`, `AOSV1-066`, `AOSV1-086`, `AOSV1-090`

## F06

Mission network=false currently disables selected agent web tools but does not enforce OS-level network denial.

**Tasks:** `AOSV1-002`, `AOSV1-003`, `AOSV1-009`, `AOSV1-017`

## F07

The current macOS sandbox leaves reads, keychain access, execution, and broad host visibility available.

**Tasks:** `AOSV1-002`, `AOSV1-003`, `AOSV1-008`, `AOSV1-010`, `AOSV1-017`, `AOSV1-062`

## F08

Grok and Hermes do not currently have equivalent hard containment and must not be presented as safely bounded unattended executors.

**Tasks:** `AOSV1-002`, `AOSV1-003`, `AOSV1-014`, `AOSV1-015`, `AOSV1-016`, `AOSV1-017`

## F09

Verification commands currently execute agent-modified code directly as the host user and represent the largest concrete escape path.

**Tasks:** `AOSV1-002`, `AOSV1-007`, `AOSV1-011`, `AOSV1-012`, `AOSV1-013`, `AOSV1-017`, `AOSV1-045`, `AOSV1-050`

## F10

Mission state transitions are not enforced through compare-and-swap or a legal transition reducer.

**Tasks:** `AOSV1-026`, `AOSV1-027`, `AOSV1-028`, `AOSV1-033`, `AOSV1-034`, `AOSV1-035`

## F11

Admission, leases, engine capacity, polling, retry, cancellation, and terminal transitions have concurrency race exposure.

**Tasks:** `AOSV1-027`, `AOSV1-028`, `AOSV1-029`, `AOSV1-030`, `AOSV1-033`, `AOSV1-034`, `AOSV1-074`

## F12

External effects and idempotency need a durable outbox and restart-safe workers rather than process-local coordination alone.

**Tasks:** `AOSV1-031`, `AOSV1-032`, `AOSV1-033`, `AOSV1-034`, `AOSV1-084`

## F13

The independent reviewer can currently approve a truncated diff and therefore incomplete evidence.

**Tasks:** `AOSV1-037`, `AOSV1-038`, `AOSV1-040`, `AOSV1-041`, `AOSV1-042`, `AOSV1-047`, `AOSV1-050`

## F14

A git diff failure can be converted into an empty review input instead of a blocking failure.

**Tasks:** `AOSV1-037`, `AOSV1-039`, `AOSV1-050`

## F15

The current hash chain does not commit provenance, node metadata, timestamps, types, or asserted edges and is not externally signed or anchored.

**Tasks:** `AOSV1-002`, `AOSV1-003`, `AOSV1-043`, `AOSV1-056`, `AOSV1-057`, `AOSV1-058`, `AOSV1-059`, `AOSV1-060`, `AOSV1-061`, `AOSV1-062`, `AOSV1-063`

## F16

MissionService has accumulated too many responsibilities and should be decomposed into explicit workflow and effect domains.

**Tasks:** `AOSV1-035`, `AOSV1-036`

## F17

The engine adapter seam is too thin; important capabilities and safety properties are implicit and provider-specific.

**Tasks:** `AOSV1-006`, `AOSV1-010`, `AOSV1-014`, `AOSV1-015`, `AOSV1-018`, `AOSV1-019`, `AOSV1-020`, `AOSV1-022`, `AOSV1-023`, `AOSV1-024`, `AOSV1-025`, `AOSV1-046`, `AOSV1-064`, `AOSV1-065`, `AOSV1-082`, `AOSV1-088`

## F18

ACP or an equivalent structured agent protocol should become the preferred integration seam, with legacy CLI adapters as fallbacks.

**Tasks:** `AOSV1-018`, `AOSV1-020`, `AOSV1-021`, `AOSV1-022`, `AOSV1-023`, `AOSV1-024`, `AOSV1-088`

## F19

Current routing is a static default table, and the risk heuristic incorrectly makes the Agent OS home repository low risk by default.

**Tasks:** `AOSV1-025`, `AOSV1-054`, `AOSV1-067`, `AOSV1-069`, `AOSV1-092`, `AOSV1-093`

## F20

Prior-art memory is deterministic lexical retrieval with limited scale and silent error suppression, not yet organizational memory.

**Tasks:** `AOSV1-094`

## F21

Skill discovery is repeated-token clustering and does not yet extract, validate, generate, or benchmark executable skills.

**Tasks:** `AOSV1-095`

## F22

Current impact analysis is artifact-graph closure, not source dependency or runtime blast-radius analysis.

**Tasks:** `AOSV1-096`

## F23

The scoreboard measures operational telemetry, not true task success, escaped defects, reverts, or human attention saved.

**Tasks:** `AOSV1-025`, `AOSV1-048`, `AOSV1-049`, `AOSV1-051`, `AOSV1-052`, `AOSV1-053`, `AOSV1-054`, `AOSV1-055`, `AOSV1-077`, `AOSV1-083`, `AOSV1-092`, `AOSV1-093`, `AOSV1-097`, `AOSV1-100`

## F24

Multi-agent launch, worktrees, task boards, dependency chains, remote control, PR creation, CI loops, and phone monitoring are becoming commodity features.

**Tasks:** `AOSV1-001`, `AOSV1-052`, `AOSV1-077`, `AOSV1-083`

## F25

The defensible wedge is the combination of exact authority, mandatory independent recorded review, causal provenance, and exact-head delivery.

**Tasks:** `AOSV1-001`, `AOSV1-004`, `AOSV1-024`, `AOSV1-043`, `AOSV1-046`, `AOSV1-047`, `AOSV1-060`, `AOSV1-061`, `AOSV1-068`, `AOSV1-070`, `AOSV1-076`, `AOSV1-089`

## F26

A real runtime boundary must cover mounts, read/write policy, network egress, secrets, non-root execution, resource limits, process cleanup, and verification.

**Tasks:** `AOSV1-002`, `AOSV1-006`, `AOSV1-007`, `AOSV1-008`, `AOSV1-009`, `AOSV1-010`, `AOSV1-011`, `AOSV1-012`, `AOSV1-013`, `AOSV1-014`, `AOSV1-015`, `AOSV1-017`, `AOSV1-086`, `AOSV1-099`

## F27

The workflow needs transactional transitions, durable ownership, leases, outbox effects, restart recovery, and race testing.

**Tasks:** `AOSV1-012`, `AOSV1-026`, `AOSV1-027`, `AOSV1-028`, `AOSV1-029`, `AOSV1-030`, `AOSV1-031`, `AOSV1-032`, `AOSV1-033`, `AOSV1-034`, `AOSV1-035`, `AOSV1-036`, `AOSV1-075`, `AOSV1-079`

## F28

Review must be complete and fail closed through a full manifest, hashes, deterministic chunks, coverage aggregation, and exact binding.

**Tasks:** `AOSV1-024`, `AOSV1-037`, `AOSV1-038`, `AOSV1-039`, `AOSV1-040`, `AOSV1-041`, `AOSV1-042`, `AOSV1-043`, `AOSV1-044`, `AOSV1-045`, `AOSV1-046`, `AOSV1-047`, `AOSV1-076`

## F29

Agent OS needs a controlled evaluation program with real tasks, adversarial tasks, repeated trials, baselines, ablations, and outcome metrics.

**Tasks:** `AOSV1-048`, `AOSV1-049`, `AOSV1-050`, `AOSV1-051`, `AOSV1-052`, `AOSV1-053`, `AOSV1-054`, `AOSV1-055`, `AOSV1-077`, `AOSV1-083`, `AOSV1-093`, `AOSV1-094`, `AOSV1-095`, `AOSV1-096`, `AOSV1-097`

## F30

Provenance v2 should commit the full envelope and edges, support signed checkpoints, external verification, stable schemas, and redacted export.

**Tasks:** `AOSV1-038`, `AOSV1-043`, `AOSV1-045`, `AOSV1-056`, `AOSV1-057`, `AOSV1-058`, `AOSV1-059`, `AOSV1-060`, `AOSV1-061`, `AOSV1-062`, `AOSV1-063`, `AOSV1-070`, `AOSV1-091`, `AOSV1-098`, `AOSV1-099`, `AOSV1-100`

## F31

Repository-owned policy and native GitHub checks should enforce protected paths, network, verification, review, and delivery rules.

**Tasks:** `AOSV1-019`, `AOSV1-044`, `AOSV1-064`, `AOSV1-065`, `AOSV1-066`, `AOSV1-067`, `AOSV1-068`, `AOSV1-070`, `AOSV1-071`, `AOSV1-098`, `AOSV1-099`

## F32

Large work should be represented as a typed dependency DAG with independently verified children and an explicit integration mission.

**Tasks:** `AOSV1-072`, `AOSV1-073`, `AOSV1-074`, `AOSV1-075`, `AOSV1-076`, `AOSV1-077`

## F33

Interactive supervision should support pause, resume, steer, answer, request evidence, checkpoint, fork, reroute, escalate, compare, and terminate.

**Tasks:** `AOSV1-023`, `AOSV1-078`, `AOSV1-079`, `AOSV1-080`, `AOSV1-081`, `AOSV1-082`, `AOSV1-083`, `AOSV1-084`

## F34

The product needs portable macOS/Linux runtime support, simple packaging, engine/auth detection, a demo mission, and first success in under fifteen minutes.

**Tasks:** `AOSV1-007`, `AOSV1-021`, `AOSV1-022`, `AOSV1-085`, `AOSV1-086`, `AOSV1-087`, `AOSV1-088`, `AOSV1-089`, `AOSV1-090`, `AOSV1-091`

## F35

Routing should become evidence-driven only after the evaluation dataset is trustworthy, with hard budgets and uncertainty made explicit.

**Tasks:** `AOSV1-025`, `AOSV1-048`, `AOSV1-051`, `AOSV1-054`, `AOSV1-067`, `AOSV1-069`, `AOSV1-092`, `AOSV1-093`, `AOSV1-097`

## F36

Memory, skills, impact analysis, and scoreboards should become outcome-aware intelligence only after safety and evaluation foundations exist.

**Tasks:** `AOSV1-094`, `AOSV1-095`, `AOSV1-096`, `AOSV1-097`

## F37

Team and enterprise controls should come after the single-user trust model is real.

**Tasks:** `AOSV1-071`, `AOSV1-098`, `AOSV1-099`, `AOSV1-100`

## F38

Nonessential expansion should be frozen until the stop-ship safety, correctness, completeness, and evaluation gates are satisfied.

**Tasks:** `AOSV1-005`, `AOSV1-055`, `AOSV1-091`

## F39

The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

**Tasks:** `AOSV1-003`, `AOSV1-005`, `AOSV1-008`, `AOSV1-009`, `AOSV1-013`, `AOSV1-016`, `AOSV1-017`, `AOSV1-027`, `AOSV1-034`, `AOSV1-039`, `AOSV1-042`, `AOSV1-050`, `AOSV1-055`, `AOSV1-059`, `AOSV1-060`, `AOSV1-063`, `AOSV1-090`, `AOSV1-091`
