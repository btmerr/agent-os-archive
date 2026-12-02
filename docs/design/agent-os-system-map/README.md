# Agent OS system map

![Agent OS state machine, operating modes, and control methods](agent-os-system-map.svg)

This map explains the current Agent OS control loop. It separates four things
that the product surfaces often place together:

1. **Entry methods** create Work, plan an Idea, or import a complete spec.
2. **Assurance mode** is pinned by the approval Answer.
3. **Canonical Mission state** changes only through the workflow reducer.
4. **Product state** is a read-only projection for Work, Builds, Library, and
   History.

The map was audited from `origin/main` at `c137aa14c81cc6a7894df8ebed433118cf36f50a`
on 2026-08-12. The transition counts come directly from
[`agentos/transitions.py`](../../../agentos/transitions.py) and
[`agentos/workflow.py`](../../../agentos/workflow.py): 13 states, 55 legal
state pairs, and 35 triggers. The command/observation partition has no gaps.

## Read the map

The common Mission path is:

```text
SPEC_READY → APPROVED → RUNNING → VERIFYING → REVIEWING → DRAFT_READY → MERGED
```

`WAITING`, `FAILED`, `RECOVERY_REQUIRED`, and `RECOMPOSE_BLOCKED` are explicit
side states. `MERGED`, `ALREADY_SATISFIED`, and `CANCELLED` are final. The
reducer rejects every attempt to leave a final state.

Oracle planning and editable Work happen before the canonical Mission. A
complete owner spec can use `submit_spec` and enter at `SPEC_READY` without an
Oracle turn. Agent API, MCP, TUI, web, and iOS are transports and projections;
they do not create separate state machines.

Brain is a separate operator method, not a Mission assurance mode. It remains
off by default. When enabled, Assistant is report-only. Operator owns one
scoped assignment and routes privileged proposals through human authorization.

## Assurance modes

| Mode | What happens |
| --- | --- |
| `guarded` | The default. Approval preflight, contained execution, contained verification, exact candidate binding, a binding review selected independence-first, and draft delivery run. |
| `fast` outside `workflow.guarded_paths` | The same blocking approval preflight runs. Execution remains write-contained. Agent OS records Evidence that verification and review were skipped, advances through the same canonical `VERIFYING` and `REVIEWING` states, and delivers a draft. |
| `fast` on a guarded path | The Mission takes the full guarded lane. |

The approval Answer stores the selected lane. Retries and pipeline resumes use
that recorded lane instead of a later policy value. The continuous-deploy
candidate gate runs in both modes.

`brain.mode=interactive|monitor` controls when an enabled Brain responds. It
does not change Mission assurance or grant action authority.

The API/worker process split is not a mode. The retired `runtime.split` switch
no longer exists. `serve` always supervises a worker child that owns canaries,
reconciliation, dispatch, and the Driver loop.

## Exact transition ledger

The SVG keeps the common path readable. This ledger is the exhaustive reducer
contract. Each item is `target ← trigger(s)`.

| Source | Legal exits |
| --- | --- |
| `SPEC_READY` | `APPROVED ← approve`; `CANCELLED ← cancel` |
| `APPROVED` | `APPROVED ← admission`; `RUNNING ← launch`; `RECOVERY_REQUIRED ← launch_failed`; `CANCELLED ← cancel` |
| `RUNNING` | `RUNNING ← reconcile`; `VERIFYING ← verify_begin`; `WAITING ← amendment_requested`; `FAILED ← provider_failed`; `RECOVERY_REQUIRED ← path_violation, hard_violation, supervisor_lost, inspection_failed`; `CANCELLED ← cancel, run_cancelled` |
| `VERIFYING` | `VERIFYING ← retry_pipeline`; `RUNNING ← fix_run`; `REVIEWING ← review_begin`; `WAITING ← amendment_requested`; `FAILED ← verify_infra_fail, verification_failed, no_changes, already_satisfied_claim_rejected`; `RECOVERY_REQUIRED ← fix_exhausted, launch_failed, hard_violation, candidate_changed, inspection_failed`; `CANCELLED ← cancel`; `ALREADY_SATISFIED ← already_satisfied` |
| `REVIEWING` | `VERIFYING ← retry_pipeline`; `RUNNING ← fix_run`; `WAITING ← deliver_wait, delivery_blocked, amendment_requested`; `DRAFT_READY ← delivered`; `FAILED ← review_infra_fail, verify_infra_fail, verification_failed, overseer_blocked`; `RECOVERY_REQUIRED ← overseer_blocked, fix_exhausted, launch_failed, hard_violation, candidate_changed, delivery_failed, inspection_failed`; `CANCELLED ← cancel` |
| `WAITING` | `VERIFYING ← amendment_approved, retry_pipeline`; `WAITING ← amendment_requested, delivery_blocked`; `DRAFT_READY ← delivered`; `FAILED ← provider_failed, amendment_rejected`; `RECOVERY_REQUIRED ← fix_exhausted, hard_violation, candidate_changed, delivery_failed, inspection_failed`; `MERGED ← merge_finalized`; `CANCELLED ← cancel` |
| `FAILED` | `APPROVED ← retry_run, amendment_approved`; `RUNNING ← retry_run`; `VERIFYING ← retry_pipeline`; `WAITING ← amendment_requested, deliver_wait, delivery_blocked`; `FAILED ← retry_run, provider_failed`; `DRAFT_READY ← retry_pipeline, delivered`; `RECOVERY_REQUIRED ← retry_pipeline, fix_exhausted, hard_violation, candidate_changed, delivery_failed`; `CANCELLED ← cancel` |
| `RECOVERY_REQUIRED` | `APPROVED ← retry_run, amendment_approved`; `RUNNING ← retry_run`; `VERIFYING ← retry_pipeline`; `WAITING ← amendment_requested, delivery_blocked`; `DRAFT_READY ← retry_pipeline, delivered`; `RECOVERY_REQUIRED ← retry_pipeline, hard_violation, candidate_changed, delivery_failed`; `FAILED ← retry_run, provider_failed`; `CANCELLED ← cancel` |
| `DRAFT_READY` | `MERGED ← merge_finalized`; `RECOMPOSE_BLOCKED ← verification_failed`; `CANCELLED ← cancel, delivery_closed, merge_finalized` (the last trigger is historical replay) |
| `RECOMPOSE_BLOCKED` | `DRAFT_READY ← retry_pipeline`; `CANCELLED ← cancel` |
| `MERGED` | Final; no exits. |
| `ALREADY_SATISFIED` | Final; no exits. |
| `CANCELLED` | Final; no exits. |

`fix_run`, `fix_exhausted`, and the `DRAFT_READY → CANCELLED` merge edge remain
only so the current epoch can replay historical graph rows. Live automation no
longer writes those recovery events.

The six command triggers are `approve`, `amendment_approved`,
`amendment_rejected`, `retry_run`, `retry_pipeline`, and `cancel`. The other 29
triggers are observed facts. `start_run` is a service method whose successful
launch records the `launch` observation; it is not a seventh reducer command.

## Projection boundary

The consumer Build ladder has six states: Building, Needs you, Ready to review,
Finished, Couldn’t finish, and Stopped. It does not replace the reducer.
`Needs you` comes from an unanswered Decision, not from a raw state name.

`CANCELLED` with a valid `superseded_by` reference displays as `SUPERSEDED` but
remains canonically `CANCELLED`. Current merge finalization writes canonical
`MERGED` with a merge Receipt; historical cancelled rows remain cancelled.
`ALREADY_SATISFIED` means the approved base passed the Mission’s verification
commands after a no-change completion claim. No candidate, pull request, or
merge is invented.

## Runtime and placement boundary

The thin API plane serves reads, writes, planning jobs, Brain, and backups. Its
supervised worker plane owns engine canaries, admission, dispatch, reconciliation,
and Mission driving.

Owner-managed SSH hosts can execute supported engines. The candidate returns to
a local review worktree. Remote verification receipts are not promoted, and
non-Darwin verification currently fails closed. This is why the map does not
show Linux or Fly as a current verification placement.

## Accuracy audit

The diagram work found and corrected these truth errors:

- The settings description and operations guide said fast mode skipped approval
  preflight. The implementation runs the blocking preflight for both lanes.
- The policy inventory listed five retired keys, including `runtime.split`, and
  omitted seven live keys. The inventory now matches the registry exactly.
- The service header and transition comments mixed pre-Mission planning states
  into the canonical reducer and still said `ALREADY_SATISFIED` had no writer.
- `agentos/mission.py` carried an unused second state inventory that disagreed
  with the reducer. It was removed.
- A Finished Build whose raw state was `ALREADY_SATISFIED` said its result was
  merged. It now says Agent OS verified that the outcome already held.

Two product questions remain visible rather than hidden:

1. The operational read projection still aliases `ALREADY_SATISFIED` to
   `MERGED` for some surfaces. Its outcome receipt and Build detail remain
   distinct, but the alias is truthful-display debt.
2. `ALREADY_SATISFIED` releases dispatch and retires its origin Idea, but emits
   no terminal notification, memory, or cooccurrence effect. A reducer test
   pins that behavior. Changing it needs an explicit product decision.

## Source authority

- State set, legal edges, and final-state law:
  [`agentos/transitions.py`](../../../agentos/transitions.py)
- Transaction, command/observation split, compare-and-swap, and effects:
  [`agentos/workflow.py`](../../../agentos/workflow.py)
- Approval preflight, lane pin, fast bypass, recovery, and delivery:
  [`agentos/service.py`](../../../agentos/service.py)
- Build projection:
  [`agentos/product_core.py`](../../../agentos/product_core.py) and
  [`agentos/build_product.py`](../../../agentos/build_product.py)
- Brain modes and default-off policy:
  [`agentos/policy.py`](../../../agentos/policy.py),
  [`agentos/brain.py`](../../../agentos/brain.py), and
  [`docs/OPERATIONS.md`](../../OPERATIONS.md)
- API and MCP methods:
  [`docs/AGENT_API.md`](../../AGENT_API.md) and [`docs/MCP.md`](../../MCP.md)
