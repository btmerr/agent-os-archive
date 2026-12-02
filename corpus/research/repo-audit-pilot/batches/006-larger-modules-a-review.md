---
title: Batch 006 larger modules A source-purpose review
source: repo
fetched: 2026-11-08
kind: research
corpus_status: current
applies: planning, review
---

# Scope and result

Read all 39 assigned sources in full: 13,298 lines. The reviewed source base is
`4359ddac0430b3767538f55b5f435b4c4d75ce9f`. Later workspace commits contain
other audit artifacts; this shard retains the frozen source meaning and hashes.

The companion catalog accepts 33 primary-purpose records covering 11,377 lines.
Six declaration gaps covering 1,921 lines remain pending. Zero assigned files
remain unread. Accepted purpose records establish the inspected responsibility,
not a functional, security or live-operation verdict.

Canonical purpose, owner and proof fields remain unchanged and resolve through
`meaning_source: architecture_modules`. The records add concrete supporting
roles, lifecycle, direct relationships, actual source symbols and byte bindings.
Only this shard's catalog and review note were written. No earlier artifact,
index, inventory, source or governance file was edited.

Review began at 2026-11-08 22:19:11 UTC. All assigned source reads were complete
by 22:21:44 UTC. Further time went to selected caller/test evidence, explicit
declaration comparisons, catalog authoring and validation. The ten-minute bound
was a measurement limit, not a reduction of the larger audit's scope.

# Pending declaration gaps

## A01: Worker compatibility rationale assumes core-only releases

`agentos/runner/worker_contract.py` (274 lines) says a release rebuilds only the
core. The compatibility checker itself is present and matches its main role,
but that unconditional rationale is stale. The inspected
`CoreReleaser._check_worker_images` calls `worker_release.refresh` when the
candidate is known and `deploy.core_release_worker_images` is enabled.
The complete `worker_release.py` source builds, smokes and repins worker images.
The policy declaration defaults to false.

Reconcile the purpose to distinguish the default core-only path from opt-in
worker rebuilding. No current policy value, image or release was queried.

## A02: Corrective replanning performs more than rendering

`agentos/corrective_replan.py` (281 lines) declares matching failures and
rendering one bounded planning turn. `attempt` also constructs `Planner`,
invokes `Planner.reply` and adopts the returned successor through
`service._absorb_planner_view`. The verification/executor helpers can first
record a FAILED workflow transition. This is an automatic corrective planning
and adoption path, not merely a remedy-text renderer.

Reconcile the declaration with those effects and the existing catalog,
protected-path and one-turn eligibility checks. This audit ran no planning turn.

## A03: Universal approval-binding wording omits explicit legacy behavior

`agentos/approval_binding.py` (291 lines) says every action-authorizing card is
bound to a policy version and revalidated fail-closed. `require_answerable`
returns when a card has no binding. `require_launch` can synthesize a
`legacy_binding` with an empty policy digest; `revalidate` checks policy only
when that recorded digest is nonempty.

The selected existing tests explicitly allow unbound cards to be answerable
and legacy Answers to launch within their creation-based TTL. These are
implemented compatibility paths, not a new defect inferred by this review.
The declaration needs to distinguish strict current bindings from those
exceptions. No approval behavior or test was executed.

## A04: Run retry is not limited to local stopped Runs

`agentos/storage/run_retry.py` (308 lines) declares reapproval of a stopped
local Run. Its current docstring and `placed_outcome` support SSH/Fly Runs and
adopted remote candidates. `binding` and `observe` also handle confirmed
pre-executor failures with no Run; `retry` can hand off pipeline recovery.

Reconcile the canonical scope with local, remote/prepared and no-Run recovery
paths. The review did not poll a host, reapprove a mission or start work.

## A05: Remedy cards intentionally exclude some blocks

`agentos/block_remedy.py` (376 lines) says it attaches a remedy to every review
or overseer block. `offer` returns no card for infrastructure-only rejecting
reviews. `draft` returns no draft without a planning Conversation or findings.
`is_block` also limits eligible states and markers.

The selected existing infrastructure-block test asserts that no card is
offered. Reconcile the declaration with eligible substantive blocks that have
a corrective planning path. The source exclusions are observed; their runtime
coverage was not tested here.

## A06: Landing jobs include execution as well as validation/reconciliation

`agentos/storage/landing_jobs.py` (391 lines) declares durable landing authority
validation and evidence reconciliation without replay. Its `execute` entry
point also calls `bound.merge_delivered` after validating native job identity,
current owner/Goal authority and exact candidate binding. It then classifies
merged versus unperformed or unsettled outcomes.

The reconciliation path remains read/evidence based and does not replay the
provider action. The declaration should separately name authorized landing
execution so a reader does not mistake the whole file for a validation-only
adapter. No merge or provider call occurred in this audit.

# Reviewed finding evidence hashes

- `agentos/runner/worker_contract.py`: `392ff83e266265cc8844f916fc5ac4d95f55366ee5f21d0d4fc7717d77157342`
- `agentos/corrective_replan.py`: `94184d96a777ac61abc0ed9239f3717e9486e18935bab42e44f44bbcc2c6352f`
- `agentos/approval_binding.py`: `b4c2a885bc383fd6b4aa813a38c09e69fa433d18bd886dc9bcee19c90834958e`
- `agentos/storage/run_retry.py`: `2dc98f2c7351f8f84dc43a812f90d15aa4106c5995adf577de233d1ee6ea75ac`
- `agentos/block_remedy.py`: `68492466dd7a60ccafa64633d416f64e350f214c9112688e159e80615bc99ae4`
- `agentos/storage/landing_jobs.py`: `df773ca82a4bc1770011c643880dd2feb8f1a0b8607feb02de4f97b24b3b30a7`
- `agentos/core_release.py`: `c435d725cafaa32d31325ce345443875c63b98b2fdd00f009e40d3b388deeca2`
- `agentos/worker_release.py`: `8c803f4ff20aa159edd444f5b27cb5285b7f96e11b8838dd9d5612e7a95d4ec6`
- `tests/test_approval_binding.py`: `cfa438dd0e58a2c5955e84f5c56fda82ff35607d2fd6bce04742084351eff810`
- `tests/test_block_remedy.py`: `dde4340daff3ef80fab7af628ede21babfe30286f1c63e2fe3a66bc73bc139fd`

# Accepted limits and evidence

The accepted records preserve distinctions between static reachability and
exploitability, manifest agreement and independent authentication, disposable
host checks and OS containment, image-byte validation and artifact authority,
proposal comparison and adoption policy, historical receipts and live proof,
and prepared admission artifacts versus runtime acknowledgment.

`decomposition_preview` was accepted as a projection of supplied child
proposals. Its supporting role and limit explicitly state that it evaluates
existing proposals rather than generating children from objective text.
`change_requirements` was accepted as advisory guidance over its original
partial catalog; it does not consume every supplementary audit batch or alter
proof admission.

Selected caller excerpts confirmed Program candidate use during launch,
policy-gated worker refresh and screenshot image validation. Selected test
source confirmed the approval compatibility and remedy exclusions above.
No tests were run. Extra excerpts are not counted as additional completed
module reviews, and observing an import does not imply review of the entire
dependency.

# Validation

The existing optional reader was used:

```sh
python3 tools/file_purpose.py --catalog corpus/research/repo-audit-pilot/batches/006-larger-modules-a.json --check --json
```

The initial inspection returned exit zero, 33 `current` records and zero
catalog diagnostics. A final inspection and corpus metadata check are recorded
below. Binding checks compare reviewed bytes and canonical meaning; they do
not establish functional correctness. Canonical test names remain references,
not new proof results.

No tests, source fixes, model calls, browser sessions, live service queries,
credential operations or provider actions were performed. No commit was made.
This batch introduces no blocking rule, required workflow or new audit tool.

Final validation completed at 2026-11-08 22:26:58 UTC: 467 seconds
(7 minutes 47 seconds) after review began. The final reader command exited
zero and reported 33 current records with zero diagnostics. The existing corpus
metadata parser also exited zero and returned source repo, kind research,
fetched 2026-11-08, applies planning/review and status current. No corpus index
was rebuilt. This shard stops after batch 006 pending the coordinator's next
assignment.
