"""Ordinary owner-requested PR composition and one merge invocation."""

import os
import time

from .database import StorageError
from .delivery_attempts import held
from .delivery_repository import observed_fields
from .delivery_settlement import record_binding
from agentos.runner.deliver import DeliveryPreflightRefused
from agentos.workflow_profiles import guarded as guarded_mode


#: A guarded-lane reverify that reds while the host is saturated (parallel
#: gate lanes churning the same machine, 2026-08-09 residual) earns its one
#: recomposition only after the load has dropped, bounded so a busy host can
#: delay the second attempt but never park the delivery.
REVERIFY_LOAD_WAIT_SECONDS = 300
REVERIFY_LOAD_POLL_SECONDS = 15


def _host_load():
    try:
        return float(os.getloadavg()[0]), float((os.cpu_count() or 1))
    except (OSError, AttributeError, TypeError, ValueError):
        return None, None


def wait_for_host_load(sleep=time.sleep):
    """Wait (bounded) for the 1-minute load to fall under the deploy gate's
    ceiling; return the evidence recorded on the retried gate receipt."""
    from agentos.deploy import HOST_LOAD_PER_CPU
    load, cpus = _host_load()
    if load is None:
        return {"observed": False}
    ceiling = HOST_LOAD_PER_CPU * cpus
    waited = 0.0
    while load > ceiling and waited < REVERIFY_LOAD_WAIT_SECONDS:
        sleep(REVERIFY_LOAD_POLL_SECONDS)
        waited += REVERIFY_LOAD_POLL_SECONDS
        load = _host_load()[0] or 0.0
    return {"observed": True, "ceiling": round(ceiling, 2), "load_1m": round(load, 2),
            "waited_seconds": int(waited), "bound_seconds": REVERIFY_LOAD_WAIT_SECONDS}


def compose(service, delivery, remote, approver):
    from .delivery_execution import composition_inputs, observe_open

    inputs, blocked = composition_inputs(service, delivery, remote)
    if blocked is not None:
        return blocked
    lane = service._recorded_lane(delivery.mission.id, payload=delivery.mission.payload)
    guarded = guarded_mode(str(lane["workflow_mode"]))
    commands = [list(argv) for argv in delivery.mission.payload.get("verification_commands") or []] if guarded else None
    reverify_wait = None
    # The composition replays a guarded mission's commands only when that is
    # more than a repeat of its passed verification (agentos.verdict_reuse).
    from agentos.verdict_reuse import verified_facts
    facts = verified_facts(service.graph, delivery.run.id, delivery.pr.payload["head_commit"]) if commands else None
    for attempt in (1, 2):
        from agentos.protected_acceptance import composition_verifier
        gate = remote.prospective_merge_gate(delivery.record, base=inputs["base"], candidate=inputs["candidate"],
                                             verification_commands=commands,
                                             **({"verified": {"candidate": inputs["candidate"], "facts": facts}}
                                                if commands else {}),
                                             **composition_verifier(service,delivery.mission,delivery.run,reviewed_head=delivery.record.head_commit))
        proof = service._record_prospective_merge_gate(delivery.run, delivery.pr,
            {"effect": "prospective_merge_gate", "run": delivery.run.id, "url": delivery.record.url,
             "delegated_by": approver, "attempt": attempt,
             **({"reverify_wait": reverify_wait} if reverify_wait else {}), **gate})
        if gate.get("disposition") == "green":
            return proof, None
        retryable = guarded and gate.get("disposition") in {"verification_failed", "stale_inputs"}
        if not retryable or attempt == 2:
            return proof, {"merged": False, "reason": gate.get("disposition"), "evidence": gate,
                           "blocker": "recompose_reverify" if retryable else "composition_gate"}
        # A terminal provider observation outranks a second composition test.
        if not observe_open(service, delivery, remote, record_outcome=False):
            return proof, {"reobserve": True}
        if gate.get("disposition") == "verification_failed":
            # Per-command stdout/stderr tails of the red run are already on
            # the attempt-1 receipt; the retry waits for a quieter host.
            reverify_wait = wait_for_host_load()
        inputs = remote.resolve_merge_inputs(delivery.record)
    raise StorageError("storage.delivery_composition_exhausted")


def require_call(service, delivery, remote, claim, expected_base, *, automatic=False, before_provider=False):
    from .delivery_execution import require_maintenance
    require_maintenance(service, delivery,
        gate=service.graph.require(claim['payload']['gate_id']) if before_provider else None)
    from agentos.protected_acceptance import require_suite
    require_suite(service,dict(delivery.mission.payload))
    identity = remote.observe_repository_identity(delivery.record)
    with service.graph.transaction() as tx:
        _, run, pr = held(tx, claim, phase="issued")
        gate = tx.require(claim["payload"]["gate_id"])
        if (run.id != delivery.run.id or run.digest != delivery.run.digest or pr.id != delivery.pr.id
                or gate.payload.get("base") != expected_base):
            raise StorageError("storage.delivery_binding_mismatch")
        record_binding(tx, run.id, delivery.record)
        observed_fields(tx, pr, identity)
    if automatic and service.merge_grants.automatic(delivery.record.repository) is None:
        raise StorageError("storage.delivery_merge_grant_stale")


class MergeNotCalled(Exception):
    """A failure raised before the only merge call, which therefore never ran."""

    def __init__(self, error):
        super().__init__(str(error))
        self.error = error


def merge(service, delivery, remote, *, expected_base, claim, automatic=False):
    # Marking a draft ready and requesting its merge are one owner-requested
    # operation. The caller issues the durable intent before either mutation.
    # A failure before the merge call (including a lost ready response) is
    # marked so the caller can settle it; anything raised by or after the
    # merge call leaves the intent unsettled.
    try:
        require_call(service, delivery, remote, claim, expected_base, automatic=automatic, before_provider=True)
        service._gh_ready(remote, delivery.record)
        require_call(service, delivery, remote, claim, expected_base, automatic=automatic)
    except DeliveryPreflightRefused:
        raise
    except Exception as error:
        raise MergeNotCalled(error) from error
    return remote.merge_exact_head_once(delivery.record, expected_base=expected_base)
