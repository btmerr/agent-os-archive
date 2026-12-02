"""Public native recovery choices, and recovery at interrupted journal writes.

A local journal write is retried only when its transaction provably rolled
back before any downstream callback ran: the failure was raised inside the
transaction body (or before it opened) and is a transient contention error.
A failure at the commit boundary is uncertain; it is reobserved, never
assumed absent and never replayed. Every other failure keeps its original
meaning, so fencing, authority and binding rejections still propagate.
"""

from collections import OrderedDict
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import re
import sys
import threading
import time
import traceback

from agentos.delivery_cards import interruption_copy
from agentos.errors import ServiceError
from agentos.ids import utc_now

MAX_JOURNAL_ATTEMPTS = 3
ROLLED_BACK, UNCERTAIN, COMMITTED = "rolled_back", "uncertain", "committed"
SELECTION_EVENTS = frozenset({"verification.test_impact_selected", "verification.test_impact_blocked"})
MANIFEST_EVENT = "manifest.observed"
INTERRUPTED = "pipeline.journal_write_interrupted"
RESUMED = "recovery.pipeline_resumed"
PIPELINE_STATES = ("VERIFYING", "REVIEWING")
# The facts that make one interruption report differ from the last one.
EVIDENCE = ("stage", "outcome", "committed", "uncertain", "attempts", "retry_budget_exhausted", "error")
_TRANSIENT = frozenset({"LockNotAvailable", "SerializationFailure", "DeadlockDetected", "PoolTimeout"})
_LIMIT = 4096
_lock = threading.Lock()
# Process-wide, keyed by operation identity, so a duplicate request or a
# fresh bound service shares the attempts already spent instead of refilling.
_attempts: OrderedDict = OrderedDict()
# Interruptions this process observed but could not journal, by mission.
_unrecorded: OrderedDict = OrderedDict()
# Owner resumes still running after their answer returned.
_resumes: set = set()


class JournalWriteInterrupted(ServiceError):
    """A journal write did not complete; ``recovery`` states what is known."""

    def __init__(self, stage, outcome, *, attempts, error, exhausted=False):
        self.outcome = outcome
        self.recovery = {
            "stage": stage, "outcome": outcome,
            "committed": False if outcome == ROLLED_BACK else None,
            "uncertain": outcome == UNCERTAIN, "attempts": attempts,
            "max_attempts": MAX_JOURNAL_ATTEMPTS, "retry_budget_exhausted": exhausted,
            "error": error, "restart_observed": False,
        }
        super().__init__("pipeline.journal_write_interrupted", self.recovery)


def sanitized(exc):
    from agentos.flight_recorder import redact
    code = getattr(exc, "code", None)
    text = f"{type(exc).__name__}: {code if isinstance(code, str) else exc}"
    return redact(" ".join(text.split()))[:300]


#: Delays between attempts of a write that ``retrying`` repeats.
RETRY_DELAYS = (2.0, 10.0)
_sleep = time.sleep
#: SQLSTATEs a later attempt can clear: statement timeout, serialization
#: failure, deadlock, lock not available.
_TRANSIENT_SQLSTATES = frozenset({"57014", "40001", "40P01", "55P03"})


def retrying(call):
    """Run ``call``, repeating it after a transient database failure.

    A dead Driver advance's recovery write hit its own statement timeout and
    the Build sat VERIFYING for 95 minutes until the stall sweep found it,
    holding the core release (2026-11-14).
    """
    for delay in (*RETRY_DELAYS, None):
        try:
            return call()
        except Exception as error:
            sqlstate = str(getattr(error, "sqlstate", "") or "")
            if delay is None or not (sqlstate in _TRANSIENT_SQLSTATES or transient(error)):
                raise
            _sleep(delay)


def transient(exc):
    """Contention that a later attempt of the same rolled-back write may clear."""
    from .database import commit_order_busy
    return commit_order_busy(exc) or type(exc).__name__ in _TRANSIENT


def _spend(key, binding=None):
    """Admit one attempt of ``key`` as ``(used, error, uncertain)``, else None.

    An attempt is spent only when a write may follow: an uncertain or
    exhausted operation is admitted for observation alone. Success forgets
    its own entry, so every remembered operation is still unfinished: in
    flight, rolled back, rejected, uncertain or exhausted. Forgetting one
    would hand it a fresh budget, so nothing is evicted; at capacity a new
    operation is refused before it writes anything. The first admission pins
    ``binding``; a later one under any other binding is refused unspent.
    """
    with _lock:
        entry = _attempts.get(key)
        if entry is None:
            if len(_attempts) >= _LIMIT:
                return None
            entry = (0, None, False, binding)
        used, error, uncertain, original = entry
        if original != binding:
            raise ServiceError("pipeline.journal_binding_changed", key)
        if used < MAX_JOURNAL_ATTEMPTS and not uncertain:
            _attempts[key] = (used + 1, error, uncertain, original)
        return used, error, uncertain


def _original(key):
    """The binding ``key`` was first admitted under, while it is unfinished."""
    with _lock:
        entry = _attempts.get(key)
        return entry[3] if entry is not None else None


def _settle(key, error=None, *, uncertain=False):
    """Forget a durable ``key``, or keep the latest error; uncertainty is sticky."""
    with _lock:
        if error is None:
            _attempts.pop(key, None)
        elif key in _attempts:
            used, prior, was_uncertain, binding = _attempts[key]
            # The uncertain commit's own error stays the evidence for it.
            _attempts[key] = (used, prior if was_uncertain and not uncertain else error,
                              was_uncertain or uncertain, binding)


def _observe(reobserve):
    """One authoritative read; a failed read is never evidence either way."""
    if reobserve is None:
        return None
    try:
        return reobserve()
    except Exception:
        traceback.print_exc()  # An inconclusive read keeps the outcome uncertain.
        return None


def journal_write(graph, write, *, stage, key, revalidate=None, reobserve=None, binding=None):
    """Run ``write(tx)`` in one transaction with at most three total attempts.

    Only a failure raised before the commit boundary is positive evidence of
    a rollback, and only that admits another bounded attempt; ``revalidate``
    re-reads current authority and bindings before it and raises to stop.
    After an unresolved commit the operation is uncertain for good: every
    later call only reobserves authoritative state through ``reobserve``,
    which returns the exact durable record or None. Remaining attempts, a
    missing record, a failed read or elapsed time never authorize a write.
    """
    while True:
        admitted = _spend(key, binding)
        if admitted is None:
            raise JournalWriteInterrupted(stage, ROLLED_BACK, attempts=0, error="journal retry capacity reached")
        used, error, uncertain = admitted
        if uncertain or used >= MAX_JOURNAL_ATTEMPTS:
            stored = _observe(reobserve) if uncertain else None
            if stored is not None:
                _settle(key)
                return stored
            raise JournalWriteInterrupted(stage, UNCERTAIN if uncertain else ROLLED_BACK, attempts=used,
                                          error=error, exhausted=used >= MAX_JOURNAL_ATTEMPTS)
        if used and revalidate is not None:
            revalidate()
        nested = bool(getattr(getattr(graph, "database", None), "transaction_active", False))
        reached_commit = False
        try:
            with graph.transaction() as tx:
                value = write(tx)
                reached_commit = True
            _settle(key)
            return value
        except Exception as exc:
            if reached_commit:
                stored = _observe(reobserve)
                if stored is not None:
                    _settle(key)
                    return stored
                _settle(key, sanitized(exc), uncertain=True)
                raise JournalWriteInterrupted(stage, UNCERTAIN, attempts=used + 1, error=sanitized(exc),
                                              exhausted=used + 1 >= MAX_JOURNAL_ATTEMPTS) from exc
            if nested or not transient(exc):
                raise
            _settle(key, sanitized(exc))
            if used + 1 >= MAX_JOURNAL_ATTEMPTS:
                raise JournalWriteInterrupted(stage, ROLLED_BACK, attempts=used + 1,
                                              error=sanitized(exc), exhausted=True) from exc


def _pipeline_row(service, run_id):
    run = service.graph.get(run_id)
    mission_id = run.provenance.get("mission") if run is not None else None
    return service._maybe_mission_row(mission_id) if mission_id else None


def _require_unchanged(service, run_id, expected):
    """Stop a retry when the run's mission was cancelled, superseded or moved."""
    current = _pipeline_row(service, run_id)
    if (expected is not None and (current is None or current["state"] not in PIPELINE_STATES
            or current.get("run_id") != run_id
            or current.get("workflow_version") != expected.get("workflow_version"))):
        raise ServiceError("pipeline.journal_binding_changed", run_id)


def _event_write(run_id, kind, detail):
    def write(tx):
        node = tx.put_node("Event", {"kind": kind, "at": utc_now(), **detail}, {"creator": "agentos"})
        tx.put_edge(run_id, node.id, "produced")
        return node
    return write


def _manifest_binding(service, run_id, detail):
    """Everything one manifest publication is bound to, read from current state."""
    from agentos.ids import content_digest
    row = _pipeline_row(service, run_id) or {}
    approval, lookup = None, getattr(service, "_delivery_approval", None)
    mission = service.graph.get(row["mission_id"]) if row.get("mission_id") else None
    if mission is not None and lookup is not None:
        approval = lookup(row["mission_id"], dict(mission.payload))
    scope = getattr(service.graph, "scope", None)
    return {
        "mission": row.get("mission_id"), "run": run_id, "state": row.get("state"),
        "run_bound": row.get("run_id") == run_id, "workflow_version": row.get("workflow_version"),
        "epoch": getattr(getattr(service, "registry", None), "epoch", None),
        "scope": [str(value) if value is not None else None for value in
                  (getattr(scope, "workspace", None), getattr(service.graph, "project", None))],
        "authority": approval.id if approval is not None else None,
        "authority_digest": approval.payload.get("digest") if approval is not None else None,
        "authority_base": approval.payload.get("base_commit") if approval is not None else None,
        "base_commit": detail.get("base_commit"), "head_commit": detail.get("head_commit"),
        "manifest_digest": detail.get("manifest_digest"), "payload_digest": content_digest(detail),
    }


def _manifest_refusal(service, run_id, detail, bound):
    """Why the bound publication may not be written or reused, else None.

    Checked before the first write, before every later attempt and before a
    stored record is accepted. A missing binding is never permission: the
    current approval must be present, unrevoked and for this base, Mission,
    Run and stage must be bound, every binding must be unchanged, and the
    run's candidate must still produce the identical manifest.
    """
    from agentos.access_broker import grant_revoked
    from agentos.manifest import ManifestError, generate_manifest, validate_manifest
    current = _manifest_binding(service, run_id, detail)
    if not bound["mission"] or not bound["run_bound"] or bound["state"] not in PIPELINE_STATES:
        return "unbound"
    changed = next((field for field in bound if current.get(field) != bound[field]), None)
    if changed is not None:
        return changed
    if (bound["authority"] is None or bound["authority_base"] != bound["base_commit"]
            or grant_revoked(service.graph, bound["authority"])):
        return "authority"
    try:
        validate_manifest(detail.get("manifest"), bound["manifest_digest"],
                          base_commit=bound["base_commit"], head_commit=bound["head_commit"])
        run = service.graph.get(run_id)
        allocation = (run.payload.get("allocation") or {}) if run is not None else {}
        worktree = allocation.get("worktree_path")
        fresh = (generate_manifest(worktree, bound["base_commit"], "HEAD")
                 if worktree and allocation.get("base_commit") == bound["base_commit"] else None)
    except (ManifestError, TypeError, AttributeError):
        return "candidate"
    if fresh is None or fresh.digest != bound["manifest_digest"] or fresh.to_dict() != detail.get("manifest"):
        return "candidate"
    return None


@contextmanager
def _manifest_snapshot(service, bound):
    """Validate the database epoch in the same snapshot as publication reuse."""
    from .graph import GraphStore
    from .pipeline_choices import require_epoch
    graph = service.graph
    with graph.database.read_snapshot(graph.scope) as conn:
        require_epoch(GraphStore(conn, graph.scope, graph.project, project_only=True), bound["epoch"])
        yield


def publish_manifest(service, run_id, detail):
    """Publish the pre-verification manifest once, under its exact bindings.

    Every binding is validated before the first write and again inside the
    write transaction. The Event and its ``produced`` edge commit in one
    graph transaction that also checks the native worker fence. The operation is identified by its Run and stage
    alone, so a duplicate call or a fresh bound service continues it under
    the bindings it was first admitted with; a continuation under any other
    binding is refused without a write or a fresh budget. A proven rollback
    may retry within the shared budget after revalidation; an unresolved
    commit is settled only by the identical, linked, still-authorized
    record. Nothing downstream runs until this returns the durable record.
    """
    from agentos.ids import content_digest
    from .pipeline_choices import require_epoch
    key = f"manifest:{run_id}:{detail.get('stage') or 'pre_verification'}"
    original = _original(key)
    bound = original or _manifest_binding(service, run_id, detail)
    published = {**detail, "publication": bound}

    def write(tx):
        if hasattr(tx, "conn"):
            require_epoch(tx, bound["epoch"])
        # The write boundary itself: every binding and the authority are read
        # again inside this transaction, so a change after the checks above
        # rolls the publication back instead of committing it.
        refusal = _manifest_refusal(service, run_id, detail, bound)
        if refusal is not None:
            raise ServiceError("pipeline.journal_binding_changed", f"manifest:{refusal}")
        stored = lookup()
        return stored if stored is not None else _event_write(run_id, MANIFEST_EVENT, published)(tx)

    def lookup():
        return next((node for node in service.graph.produced_events(run_id, kind=MANIFEST_EVENT)
                     if content_digest({k: v for k, v in node.payload.items() if k != "at"})
                     == content_digest({"kind": MANIFEST_EVENT, **published})), None)

    def reobserve():
        # Only the exact linked record under unchanged authority settles; an
        # unreadable, absent or mismatched observation leaves it unresolved.
        try:
            with _manifest_snapshot(service, bound):
                stored = lookup()
                return stored if stored is not None and _manifest_refusal(
                    service, run_id, detail, bound) is None else None
        except Exception:
            traceback.print_exc()
            return None

    def revalidate():
        refusal = _manifest_refusal(service, run_id, detail, bound)
        if refusal is not None:
            raise ServiceError("pipeline.journal_binding_changed", f"manifest:{refusal}")

    if original is not None and original.get("payload_digest") != content_digest(detail):
        raise ServiceError("pipeline.journal_binding_changed", "manifest:candidate")
    refusal = _manifest_refusal(service, run_id, detail, bound)
    if refusal is not None:
        raise ServiceError("pipeline.journal_binding_changed" if original is not None
                           else "pipeline.manifest_publication_refused", f"manifest:{refusal}")
    # Authoritative state is read first: the exact durable record spends
    # nothing and is never published again.
    stored = reobserve()
    if stored is not None:
        _settle(key)
        return stored
    return journal_write(service.graph, write, stage="manifest_publication", key=key,
                         revalidate=revalidate, reobserve=reobserve, binding=bound)


def record_event(service, run_id, kind, detail):
    """Append one run Event; selection and manifest records are recoverable."""
    if kind == MANIFEST_EVENT:
        return publish_manifest(service, run_id, detail)
    write = _event_write(run_id, kind, detail)
    if kind not in SELECTION_EVENTS:
        with service.graph.transaction() as tx:
            return write(tx)
    expected = _pipeline_row(service, run_id)
    from agentos.ids import content_digest
    key = content_digest({"run": run_id, "kind": kind, "detail": detail,
                          "version": (expected or {}).get("workflow_version")})

    def reobserve():
        return next((node for node in service.graph.produced_events(run_id, kind=kind)
                     if {k: v for k, v in node.payload.items() if k != "at"} == {"kind": kind, **detail}), None)
    return journal_write(service.graph, write, stage="verification_selection", key=f"event:{key}",
                         revalidate=lambda: _require_unchanged(service, run_id, expected), reobserve=reobserve)


VERIFICATION_OPERATION_EVENTS = frozenset({
    "verification.operation.intent", "verification.operation.machine", "verification.operation.result",
    "verification.command.intent", "verification.command.result",
    "verification.operation.dispatch", "verification.command.dispatch",
    "verification.operation.cleanup",
})
REDELIVERY_RESERVED = "verification.redelivery.reserved"
REDELIVERY_PREPARED = "verification.redelivery.prepared"


@contextmanager
def _verification_records(graph):
    """Observe under the native writer lock, without appending a record."""
    from .database import require_project
    from .graph import GraphStore
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project, write=True)
        yield GraphStore(conn, graph.scope, graph.project, project_only=True)


def _read_through_contention(reobserve):
    """Repeat the read before a write while contention cancels it.

    The read takes the writer lock and changes nothing, so repeating it is
    safe. On 2026-11-10 one cancelled wait for that lock dropped a finished
    command's result: the Build sat in VERIFYING until the hourly stall sweep.
    """
    for attempt in range(1, MAX_JOURNAL_ATTEMPTS + 1):
        try:
            return reobserve()
        except Exception as exc:
            if attempt == MAX_JOURNAL_ATTEMPTS or not transient(exc):
                raise


def _verification_write(graph, write, *, stage, key, body, reobserve, revalidate, preread=None):
    """Reuse exact committed records before admitting a bounded journal attempt.

    ``preread`` may look for the committed record without the writer lock:
    a miss only reaches ``write``, which checks again under the lock.
    """
    original = _original(key)
    if original is not None and original != body:
        raise ServiceError("verification.operation_record_conflict")
    stored = _read_through_contention(preread or reobserve)
    if stored is not None:
        _settle(key)
        return stored
    return journal_write(graph, write, stage=stage, key=key, revalidate=revalidate,
                         reobserve=reobserve, binding=body)


def _cleanup_confirmed(data, machine):
    identity = machine.payload.get("data", {}).get("machine_id")
    return (isinstance(identity, str) and bool(identity) and isinstance(data, dict)
            and data.get("machine_id") == identity and data.get("confirmed_absent") is True)


OPERATION_RECORDS = ("verification.operation.dispatch", "verification.operation.machine",
                     "verification.operation.result", "verification.operation.cleanup",
                     "verification.command.dispatch", "verification.command.result")
IMMUTABLE_BINDING = ("scope", "mission", "run", "principal", "host", "epoch", "authority", "authority_digest",
                     "authority_base", "base_commit", "head_commit", "manifest_digest")


def _current_image(service):
    from agentos.runner.fly_verify import CheckCellError, _worker_image
    try:
        return _worker_image(service.state_root)
    except CheckCellError:
        return None


def _image_changed(intent, current_image):
    old_image = intent.payload["data"].get("image")
    return bool(current_image is not None and isinstance(old_image, str)
                and re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", old_image) and old_image != current_image)


def _supervisor_state(service, run_id):
    """The registry's answer for the Run's supervisor: True live, False gone, None unreadable."""
    try:
        handle = service.registry.get(run_id)
        return handle is not None and handle.supervisor_alive() is not False
    except Exception:
        return None


def _supervisor_live(service, run_id):
    """Only a registry without the Run, or with its supervisor gone, proves no live writer."""
    # An unreadable or fenced registry is not evidence of absence.
    return _supervisor_state(service, run_id) is not False


def open_recovery_card(service, row):
    """The unanswered recovery card of this exact pipeline episode and version, or None.

    Startup reconciliation offers it only for a pipeline it found
    interrupted; a resume starts a new episode and an advance a new version.
    """
    from .database import require_project
    from .delivery_settlement import related
    from .graph import GraphStore
    from .pipeline_choices import cards, episode
    graph = service.graph
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        return next((card for card in cards(tx, episode(tx, row))
                     if card.payload.get("run_id") == row["run_id"]
                     and card.payload.get("pipeline_stage") == row["state"]
                     and card.payload.get("workflow_version") == row["workflow_version"]
                     and [node.id for node in related(tx, card.id, "decides")] == [row["mission_id"]]
                     and not related(tx, card.id, "answers", "in")), None)


#: An operation result names here the dispatched commands whose cell was
#: found deleted before they reported: nothing can still run them.
LOST_COMMANDS = "lost_command_keys"


def _lost_commands(result):
    data = result.payload.get("data") if result is not None else None
    lost = data.get(LOST_COMMANDS) if isinstance(data, dict) else None
    return frozenset(lost) if isinstance(lost, list) and all(isinstance(key, str) for key in lost) else frozenset()


def _cell_lost(tx, run_id, identity, old):
    """This operation's cell is deleted with a command unreported: reconnecting can never finish it."""
    return any(node.payload.get("operation_id") == identity and node.payload.get("binding") == old
               and node.payload.get("command_id") is None and _lost_commands(node)
               for node in tx.produced_events(run_id, kind="verification.operation.result"))


def _cell_gone(tx, run_id, identity, old):
    """This operation's cell is deleted: a command was lost, or its cleanup is confirmed.

    A resumed pipeline must not reconnect to it. Reconnecting to a finished
    and cleaned operation asked the provider for the deleted cell and failed
    with check_cell.machine_lost on every retry (2026-11-11).
    """
    return _cell_lost(tx, run_id, identity, old) or any(
        node.payload.get("operation_id") == identity and node.payload.get("binding") == old
        and node.payload.get("command_id") is None
        and isinstance(node.payload.get("data"), dict) and node.payload["data"].get("confirmed_absent") is True
        for node in tx.produced_events(run_id, kind="verification.operation.cleanup"))


def _operation_settled(prior, identity, old, live):
    """Every dispatched effect of one earlier operation has a durable outcome.

    A confirmed cleanup settles it. So does a restart between its last
    command result and its own result: with no live supervisor for the Run,
    every dispatched command already has its exact terminal record. A
    command the result declares lost is settled by the confirmed cleanup
    alone: its only cell is deleted.
    """
    from agentos.ids import content_digest
    def exact(kind, command_id=None):
        rows = [node for node in prior[kind] if node.payload.get("command_id") == command_id]
        return rows[0] if (len(rows) == 1 and rows[0].payload.get("binding") == old
                           and isinstance(rows[0].payload.get("data"), dict)
                           and (command_id is not None or rows[0].payload.get("command_key") is None)) else None
    dispatched, machine, result, cleanup = (exact(kind) for kind in OPERATION_RECORDS[:4])
    cleaned = bool(dispatched and machine and result and cleanup
                   and _cleanup_confirmed(cleanup.payload.get("data"), machine))
    interrupted = bool(dispatched and not prior["verification.operation.result"]
                       and not prior["verification.operation.cleanup"]
                       and (machine or not prior["verification.operation.machine"]))
    lost = _lost_commands(result) if cleaned else frozenset()
    for claim in prior["verification.command.dispatch"]:
        key, command_id = claim.payload.get("command_key"), claim.payload.get("command_id")
        terminal = exact("verification.command.result", command_id)
        if not (isinstance(key, str) and claim.payload.get("binding") == old
                and command_id == content_digest({"operation": identity, "command": key})
                and (key in lost or (terminal is not None and terminal.payload.get("command_key") == key))):
            return False
    return cleaned or (interrupted and not live())


def _require_operations_settled(service, tx, run_id, history):
    """Refuse while any listed (intent, identity, binding) operation's outcome is unknown."""
    events = {kind: tx.produced_events(run_id, kind=kind) for kind in OPERATION_RECORDS} if history else {}
    for intent, identity, old in history:
        prior = {kind: [node for node in events[kind] if node.payload.get("operation_id") == identity]
                 for kind in OPERATION_RECORDS}
        if not any(prior.values()):
            continue  # No durable dispatch ever authorized an external action.
        if not _operation_settled(prior, identity, old, lambda: _supervisor_live(service, run_id)):
            raise ServiceError("verification.operation_previous_unknown", intent.id)


def require_resumable_verification(service, tx, run_id):
    """Refuse a pipeline resume, before any resume record, while earlier verification is unknown.

    The resumed pipeline may reconnect to an operation with the newest
    manifest's immutable binding under this worker and the same image, so
    only the other operations must be settled first.
    """
    from agentos.ids import content_digest
    intents = tx.produced_events(run_id, kind="verification.operation.intent")
    if not intents:
        return
    manifests = sorted(tx.produced_events(run_id, kind=MANIFEST_EVENT), key=lambda node: (node.created_at, node.id))
    publication = manifests[-1].payload.get("publication") if manifests else None
    principal = str(getattr(getattr(service.graph, "scope", None), "principal", ""))
    current = ({**publication, "epoch": service.registry.epoch, "host": str(service.registry.host),
                "principal": principal} if isinstance(publication, dict) else None)
    current_image = _current_image(service)
    history = []
    for intent in intents:
        old, identity = intent.payload.get("binding"), intent.payload.get("operation_id")
        if (not isinstance(old, dict) or not isinstance(identity, str) or not isinstance(intent.payload.get("data"), dict)
                or identity != content_digest({key: old.get(key) for key in ("scope", "run", "manifest_id")})):
            raise ServiceError("verification.operation_previous_unknown", intent.id)
        if (current is not None and old.get("manifest_id") in {node.id for node in manifests}
                and all(old.get(key) == current.get(key) for key in IMMUTABLE_BINDING)
                and not _image_changed(intent, current_image) and not _cell_gone(tx, run_id, identity, old)):
            continue  # Reconnection to this exact operation never creates a replacement.
        history.append((intent, identity, old))
    _require_operations_settled(service, tx, run_id, history)


def require_resumable_run(service, run_id, *, choice="resume"):
    """``require_resumable_verification`` in its own transaction; other choices need nothing."""
    if choice == "resume":
        with service.graph.transaction() as tx:
            require_resumable_verification(service, tx, run_id)


def record_resume(service, run_id):
    """Record a pipeline resume only when the verification it restarts can dispatch.

    The caller resumes verification in this same call, so a refusal must come
    before the resume record, never after it.
    """
    require_resumable_run(service, run_id)
    service._event(run_id, RESUMED, {})


def _prior_verification_binding(service, tx, current, manifest):
    """Keep immutable operation identity across workflow re-entry, never across changed authority.

    Current admission is already checked. Historical publications are checked
    again with only their workflow position adjusted in a temporary copy.
    Other operations must be fully settled before this candidate gets authority.
    """
    from agentos.ids import content_digest
    from agentos.manifest import validate_manifest
    current_image = _current_image(service)
    run_id = current["run"]
    intents = tx.produced_events(run_id, kind="verification.operation.intent")
    immutable = IMMUTABLE_BINDING
    matches, history, seen = [], [], set()
    for intent in intents:
        old, identity = intent.payload.get("binding"), intent.payload.get("operation_id")
        if (not isinstance(old, dict) or not isinstance(identity, str)
                or any(old.get(key) is None for key in (*immutable, "manifest_id"))
                or any(not isinstance(old.get(key), str) or not old[key] for key in
                       ("principal", "host", "authority", "authority_digest", "authority_base", "base_commit",
                        "head_commit", "manifest_digest", "manifest_id"))
                or type(old.get("epoch")) is not int or old["epoch"] < 0
                or old["scope"] != current["scope"] or old["run"] != run_id or old["mission"] != current["mission"]
                or intent.payload.get("command_id") is not None or intent.payload.get("command_key") is not None
                or not isinstance(intent.payload.get("data"), dict) or identity in seen
                or identity != content_digest({key: old[key] for key in ("scope", "run", "manifest_id")})):
            raise ServiceError("verification.operation_history_invalid", intent.id)
        seen.add(identity)
        origin = tx.get(old["manifest_id"])
        publication = origin.payload.get("publication") if origin is not None else None
        if (origin is None or origin.type != "Event" or not isinstance(publication, dict)
                or origin.payload.get("kind") not in {MANIFEST_EVENT, REDELIVERY_PREPARED}
                or not tx.has_asserted_edge(run_id, origin.id, "produced")
                or old != {**publication, "manifest_id": origin.id, "principal": old["principal"], "host": old["host"]}):
            raise ServiceError("verification.operation_history_invalid", intent.id)
        detail = {key: value for key, value in origin.payload.items() if key not in {"kind", "at", "publication"}}
        if old.get("run_bound") is not True or old.get("payload_digest") != content_digest(detail):
            raise ServiceError("verification.operation_history_invalid", intent.id)
        validate_manifest(detail.get("manifest"), old["manifest_digest"],
                          base_commit=old["base_commit"], head_commit=old["head_commit"])
        if origin.payload["kind"] == REDELIVERY_PREPARED:
            _redelivery_origin(tx, old)
        elif old.get("state") not in PIPELINE_STATES:
            raise ServiceError("verification.operation_history_invalid", intent.id)
        elif all(old[key] == current[key] for key in immutable):
            adjusted = {**publication, "state": current["state"], "workflow_version": current["workflow_version"]}
            if (detail.get("manifest") != manifest.payload.get("manifest")
                    or _manifest_refusal(service, run_id, detail, adjusted) is not None):
                raise ServiceError("verification.operation_binding_changed", intent.id)
            if not _image_changed(intent, current_image) and not _cell_gone(tx, run_id, identity, old):
                matches.append((identity, old))
        history.append((intent, identity, old))
    if len(matches) > 1:
        raise ServiceError("verification.operation_identity_ambiguous")
    selected = matches[0][0] if matches else None
    # Reconnection to this exact operation never creates a replacement.
    _require_operations_settled(service, tx, run_id, [item for item in history if item[1] != selected])
    return matches[0][1] if matches else current


class VerificationOperation:
    """A native Run's manifest-bound records and exclusive dispatch claims.

    ``record`` acknowledges an immutable durable Event, including exact reuse.
    Neither that acknowledgment nor ``require_execution_authority`` proves an
    external action has not happened. Only a newly committed ``claim_dispatch``
    returns ownership; a reused claim or lost commit acknowledgment never does.
    This adapter does not settle overall pipeline recovery or support redelivery.
    """

    def __init__(self, service, run_id):
        from agentos.ids import content_digest
        self.service, self.run_id = service, run_id
        self.graph = service.graph
        self._outside_transaction()
        with self.graph.transaction() as tx:
            self.bound = self._binding(tx)
        self.operation_id = content_digest({key: self.bound[key] for key in ("scope", "run", "manifest_id")})

    def _outside_transaction(self):
        from .project_graph import ProjectGraph
        if not isinstance(self.graph, ProjectGraph):
            raise ServiceError("verification.operation_native_required")
        if self.graph.database.transaction_active:
            raise ServiceError("verification.operation_outer_transaction")
        if self.service.graph is not self.graph:
            raise ServiceError("verification.operation_binding_changed", "graph")

    def _binding(self, tx):
        from .startup_reconcile import bound_run, pipeline_owner
        from .pipeline_choices import ensure_not_deferred
        row = _pipeline_row(self.service, self.run_id)
        if not row or row.get("run_id") != self.run_id or row.get("state") not in PIPELINE_STATES:
            raise ServiceError("verification.operation_unbound")
        bound_run(tx, self.service, row)
        pipeline_owner(self.service, row, tx)
        ensure_not_deferred(tx, row)
        matches = []
        for event in tx.produced_events(self.run_id, kind=MANIFEST_EVENT):
            detail = {key: value for key, value in event.payload.items() if key not in {"kind", "at", "publication"}}
            published = event.payload.get("publication")
            if published and _manifest_refusal(self.service, self.run_id, detail, published) is None:
                matches.append((event, published))
        if len(matches) != 1:
            raise ServiceError("verification.operation_manifest_ambiguous")
        event, published = matches[0]
        if row["state"] == "VERIFYING":
            if not self.service._pipeline_candidate_matches(row):
                raise ServiceError("verification.operation_candidate_changed")
        else:
            # Normalization needs proof for its new head, which cannot yet
            # have a passed receipt. Its Run and clean head must still match.
            from agentos.runner.worktrees import WorktreeAllocation, WorktreeError
            try:
                run = tx.require(self.run_id)
                allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
                manager = self.service._recovery_worktree_observer(allocation)
                valid = (event.payload.get("stage") == "post_verification"
                         and (self.service._run_outcome(run) or {}).get("status") == "succeeded"
                         and not manager.is_dirty(allocation)
                         and manager.observe_head(allocation) == published["head_commit"])
            except (KeyError, TypeError, ValueError, OSError, WorktreeError):
                valid = False
            if not valid:
                raise ServiceError("verification.operation_candidate_changed")
        bound = {**published, "manifest_id": event.id, "principal": str(self.graph.scope.principal),
                 "host": str(self.service.registry.host)}
        return _prior_verification_binding(self.service, tx, bound, event)

    def _validate(self, tx):
        bound = self._binding(tx)
        if bound != self.bound:
            raise ServiceError("verification.operation_binding_changed")

    @contextmanager
    def _reading(self):
        """This worker's committed records, read without the workspace writer lock.

        A read permits no effect. Every record and dispatch claim still
        validates under the writer lock in its own transaction, so a read
        that misses a concurrent commit can only refuse or defer. Holding
        the lock for these reads stalled every other writer for the whole
        validation, many times per command (2026-11-11).
        """
        from .database import require_project
        from .graph import GraphStore
        from .startup_reconcile import require_epoch
        database = getattr(self.graph.database, "database", self.graph.database)
        with database.read_snapshot(self.graph.scope) as conn:
            require_project(conn, self.graph.scope, self.graph.project)
            require_epoch(conn, self.service)
            yield GraphStore(conn, self.graph.scope, self.graph.project, project_only=True)

    def require_execution_authority(self):
        """Check present authority; this does not authorize replay of an intent."""
        self._outside_transaction()
        with self._reading() as tx:
            self._validate(tx)
            if not self._records(tx, "verification.operation.intent", None):
                raise ServiceError("verification.operation_intent_required")

    def command_id(self, key):
        from agentos.ids import content_digest
        if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,120}", key):
            raise ServiceError("verification.operation_command_invalid")
        return content_digest({"operation": self.operation_id, "command": key})

    def _record_identity(self, kind, command_key):
        if not isinstance(kind, str) or kind not in VERIFICATION_OPERATION_EVENTS:
            raise ServiceError("verification.operation_event_invalid")
        command = kind.startswith("verification.command.")
        if command != (command_key is not None):
            raise ServiceError("verification.operation_command_invalid")
        return self.command_id(command_key) if command else None

    def _records(self, tx, kind, command_id):
        records = [node for node in tx.produced_events(self.run_id, kind=kind)
                   if node.payload.get("operation_id") == self.operation_id
                   and node.payload.get("command_id") == command_id]
        if len(records) > 1 or any(node.payload.get("binding") != self.bound for node in records):
            raise ServiceError("verification.operation_record_conflict")
        return records

    def _require_commands_settled(self, tx):
        """A new command cannot overlap an earlier command with an unknown result."""
        if any(node.payload.get("operation_id") == self.operation_id
               for kind in ("verification.operation.result", "verification.operation.cleanup")
               for node in tx.produced_events(self.run_id, kind=kind)):
            raise ServiceError("verification.operation_terminal")
        for claim in tx.produced_events(self.run_id, kind="verification.command.dispatch"):
            if claim.payload.get("operation_id") != self.operation_id:
                continue
            key = claim.payload.get("command_key")
            command_id = self.command_id(key)
            results = self._records(tx, "verification.command.result", command_id)
            if (claim.payload.get("binding") != self.bound or claim.payload.get("command_id") != command_id
                    or len(results) != 1 or results[0].payload.get("command_key") != key):
                raise ServiceError("verification.operation_prior_command_unknown", claim.id)

    def lookup(self, kind, *, command_key=None):
        """Return the one exact scoped record or None; absence permits no effect."""
        self._outside_transaction()
        command_id = self._record_identity(kind, command_key)
        with self._reading() as tx:
            self._validate(tx)
            records = self._records(tx, kind, command_id)
            return records[0] if records else None

    def record(self, kind, payload, *, command_key=None):
        if isinstance(kind, str) and kind.endswith(".dispatch"):
            raise ServiceError("verification.operation_claim_required")
        return self._persist(kind, payload, command_key=command_key)[0]

    def record_machine(self, payload):
        return self.record("verification.operation.machine", payload)

    def record_cleanup(self, payload):
        return self.record("verification.operation.cleanup", payload)

    def require_collection_authority(self):
        self.require_execution_authority()

    def claim_dispatch(self, *, command_key=None):
        """Return (Event, owned). Only owned=True permits this one dispatch.

        A fresh process sees any prior claim as unowned, even without a result.
        The caller must still recheck current authority before its provider call.
        """
        kind = "verification.operation.dispatch" if command_key is None else "verification.command.dispatch"
        return self._persist(kind, {}, command_key=command_key)

    def _persist(self, kind, payload, *, command_key):
        from agentos.ids import content_digest
        self._outside_transaction()
        command_id = self._record_identity(kind, command_key)
        reserved = set(self.bound) | {"kind", "at", "binding", "operation_id", "command_id", "command_key"}
        if not isinstance(payload, dict) or reserved.intersection(payload):
            raise ServiceError("verification.operation_payload_invalid")
        # Copy before admission so mutable caller data cannot change during a retry.
        data = json.loads(json.dumps(payload, allow_nan=False))
        body = {"operation_id": self.operation_id, "command_id": command_id,
                "command_key": command_key, "binding": self.bound, "data": data}
        key = f"verification:{self.operation_id}:{kind}:{command_id}"

        def exact(tx):
            if kind == "verification.operation.cleanup":
                machines = self._records(tx, "verification.operation.machine", None)
                if not machines or not self._records(tx, "verification.operation.result", None):
                    raise ServiceError("verification.operation_cleanup_prerequisite_missing")
                if not _cleanup_confirmed(data, machines[0]):
                    raise ServiceError("verification.operation_cleanup_unconfirmed")
            records = self._records(tx, kind, command_id)
            if records and content_digest({k: v for k, v in records[0].payload.items() if k not in {"at", "collection"}}) != content_digest({"kind": kind, **body}):
                raise ServiceError("verification.operation_record_conflict")
            return records[0] if records else None

        def write(tx):
            self._validate(tx)
            stored = exact(tx)
            if stored is not None:
                return stored, False
            if kind != "verification.operation.intent" and not self._records(tx, "verification.operation.intent", None):
                raise ServiceError("verification.operation_intent_required")
            prerequisite = {
                "verification.operation.machine": ("verification.operation.dispatch", None),
                "verification.operation.result": ("verification.operation.dispatch", None),
                "verification.command.dispatch": ("verification.command.intent", command_id),
                "verification.command.result": ("verification.command.dispatch", command_id),
            }.get(kind)
            if prerequisite and not self._records(tx, *prerequisite):
                raise ServiceError("verification.operation_intent_required")
            if kind == "verification.command.dispatch" and not self._records(tx, "verification.operation.machine", None):
                raise ServiceError("verification.operation_machine_required")
            if kind == "verification.command.dispatch":
                self._require_commands_settled(tx)
            return _event_write(self.run_id, kind, body)(tx), True

        def observe(tx):
            self._validate(tx)
            stored = exact(tx)
            if stored is None and kind == "verification.command.dispatch":
                self._require_commands_settled(tx)
            return (stored, False) if stored is not None else None

        def reobserve():
            # After an unresolved commit only the writer lock gives the outcome.
            self._outside_transaction()
            with _verification_records(self.graph) as tx:
                return observe(tx)

        def preread():
            self._outside_transaction()
            with self._reading() as tx:
                return observe(tx)

        return _verification_write(self.graph, write, stage="verification_operation", key=key, body=body,
                                   revalidate=lambda: self.lookup("verification.operation.intent"),
                                   reobserve=reobserve, preread=preread)


class VerificationObservation:
    """Retain results for an existing operation without execution authority.

    The caller must authenticate the remote terminal record and output through
    the trusted collector/transport before calling ``record_result``. A graph
    digest proves record integrity, not remote execution or success. This API
    cannot create intents, dispatch, advance a Mission or settle recovery.
    Original approval/state/epoch remain historical evidence; access and the
    collecting service's epoch are checked now, without touching a worktree.
    """

    # Share only identity and immutable record lookup, never execution methods.
    _outside_transaction = VerificationOperation._outside_transaction
    command_id = VerificationOperation.command_id
    _record_identity = VerificationOperation._record_identity
    _records = VerificationOperation._records

    def __init__(self, service, run_id, operation_id):
        self.service, self.graph = service, service.graph
        self.run_id, self.operation_id = run_id, operation_id
        self._outside_transaction()
        with self._read() as tx:
            self.bound, self.intent = self._resolve(tx)

    @contextmanager
    def _read(self):
        from .database import require_project
        from .graph import GraphStore
        with self.graph.database.read_snapshot(self.graph.scope) as conn:
            require_project(conn, self.graph.scope, self.graph.project)
            yield GraphStore(conn, self.graph.scope, self.graph.project, project_only=True)

    def _resolve(self, tx):
        from agentos.ids import content_digest
        from agentos.manifest import validate_manifest
        from .startup_reconcile import require_epoch
        require_epoch(tx.conn, self.service)
        run = tx.get(self.run_id)
        if run is None or run.type != "Run":
            raise ServiceError("verification.observation_binding_invalid")
        intents = [node for node in tx.produced_events(self.run_id, kind="verification.operation.intent")
                   if node.payload.get("operation_id") == self.operation_id]
        if len(intents) != 1:
            raise ServiceError("verification.observation_intent_ambiguous")
        intent = intents[0]
        bound = intent.payload.get("binding")
        if (not isinstance(bound, dict) or bound.get("run") != self.run_id
                or bound.get("scope") != [str(self.graph.scope.workspace), str(self.graph.project)]
                or intent.payload.get("command_id") is not None or intent.payload.get("command_key") is not None
                or not all(bound.get(key) for key in ("manifest_id", "mission", "principal", "host", "authority"))):
            raise ServiceError("verification.observation_binding_invalid")
        identity = content_digest({key: bound[key] for key in ("scope", "run", "manifest_id")})
        manifest = tx.require(bound["manifest_id"])
        publication = manifest.payload.get("publication")
        if (identity != self.operation_id or run.type != "Run" or run.provenance.get("mission") != bound["mission"]
                or not tx.has_asserted_edge(bound["mission"], run.id, "executed_as")
                or manifest.type != "Event" or manifest.payload.get("kind") not in {MANIFEST_EVENT, REDELIVERY_PREPARED}
                or not tx.has_asserted_edge(run.id, manifest.id, "produced")
                or not isinstance(publication, dict)
                or bound != {**publication, "manifest_id": manifest.id, "principal": bound["principal"], "host": bound["host"]}):
            raise ServiceError("verification.observation_binding_invalid")
        if manifest.payload["kind"] == REDELIVERY_PREPARED:
            _redelivery_origin(tx, bound)
        detail = {key: value for key, value in manifest.payload.items() if key not in {"kind", "at", "publication"}}
        if bound.get("payload_digest") != content_digest(detail) or bound.get("run_bound") is not True:
            raise ServiceError("verification.observation_binding_invalid")
        validate_manifest(manifest.payload.get("manifest"), bound.get("manifest_digest"),
                          base_commit=bound.get("base_commit"), head_commit=bound.get("head_commit"))
        return bound, intent

    def _validate(self, tx):
        bound, intent = self._resolve(tx)
        if bound != self.bound or intent.id != self.intent.id:
            raise ServiceError("verification.observation_binding_invalid")

    def _record(self, tx, kind, command_key, *, required=False):
        records = self._records(tx, kind, self._record_identity(kind, command_key))
        if required and not records:
            raise ServiceError("verification.observation_record_missing", kind)
        node = records[0] if records else None
        if node is not None and node.payload.get("command_key") != command_key:
            raise ServiceError("verification.operation_record_conflict")
        return node

    def lookup(self, kind, *, command_key=None):
        self._outside_transaction()
        with self._read() as tx:
            self._validate(tx)
            return self._record(tx, kind, command_key)

    def require_collection_authority(self):
        from .database import writer_snapshot
        from .graph import GraphStore
        self._outside_transaction()
        with writer_snapshot(self.graph.database, self.graph.scope, self.graph.project) as conn:
            self._validate(GraphStore(conn, self.graph.scope, self.graph.project, project_only=True))

    def record_machine(self, payload):
        """Retain one metadata-authenticated create result, never create a cell."""
        return self._retain("verification.operation.machine", payload, command_key=None)

    def record_result(self, payload, *, command_key=None):
        """Append already-authenticated evidence, or return its exact prior record.

        A revoked approval or a completed/superseded Mission does not discard
        evidence. Current native writer access and worker fencing still apply.
        """
        kind = "verification.operation.result" if command_key is None else "verification.command.result"
        return self._retain(kind, payload, command_key=command_key)

    def record_cleanup(self, payload):
        """Record trusted confirmation that the exact bound Machine is absent.

        The caller must authenticate metadata/absence through the provider;
        an unknown DELETE response is not confirmation. This only records an
        observation after the operation result, and never performs deletion.
        """
        return self._retain("verification.operation.cleanup", payload, command_key=None)

    def _retain(self, kind, payload, *, command_key):
        from agentos.ids import content_digest
        self._outside_transaction()
        command_id = self._record_identity(kind, command_key)
        reserved = set(self.bound) | {"kind", "at", "binding", "operation_id", "command_id", "command_key", "collection"}
        if not isinstance(payload, dict) or reserved.intersection(payload):
            raise ServiceError("verification.operation_payload_invalid")
        body = {"operation_id": self.operation_id, "command_id": command_id, "command_key": command_key,
                "binding": self.bound, "data": json.loads(json.dumps(payload, allow_nan=False))}

        def exact(tx):
            self._validate(tx)
            machine = self._record(tx, "verification.operation.machine", None,
                                   required=kind != "verification.operation.machine")
            identity = (body["data"].get("machine_id") if kind == "verification.operation.machine"
                        else machine.payload.get("data", {}).get("machine_id"))
            if not isinstance(identity, str) or not identity:
                raise ServiceError("verification.observation_machine_invalid")
            self._record(tx, "verification.operation.dispatch", None, required=True)
            if command_key is not None:
                self._record(tx, "verification.command.intent", command_key, required=True)
                self._record(tx, "verification.command.dispatch", command_key, required=True)
            if kind == "verification.operation.cleanup":
                self._record(tx, "verification.operation.result", None, required=True)
                if not _cleanup_confirmed(body["data"], machine):
                    raise ServiceError("verification.operation_cleanup_unconfirmed")
            stored = self._record(tx, kind, command_key)
            if stored is not None and content_digest({k: v for k, v in stored.payload.items() if k not in {"at", "collection"}}) != content_digest({"kind": kind, **body}):
                raise ServiceError("verification.operation_record_conflict")
            return stored

        def write(tx):
            stored = exact(tx)
            if stored is not None:
                return stored
            collection = {"principal": str(self.graph.scope.principal), "host": str(self.service.registry.host),
                          "epoch": self.service.registry.epoch, "intent_event": self.intent.id}
            return _event_write(self.run_id, kind, {**body, "collection": collection})(tx)

        def reobserve():
            self._outside_transaction()
            with _verification_records(self.graph) as tx:
                return exact(tx)

        key = f"verification-collection:{self.operation_id}:{kind}:{command_id}"
        return _verification_write(self.graph, write, stage="verification_collection", key=key, body=body,
                                   revalidate=lambda: self.lookup("verification.operation.intent"),
                                   reobserve=reobserve)


def unresolved_verification_operations(service, only_run=None):
    """Inventory Run-linked operations needing evidence or confirmed cell cleanup.

    ``only_run`` limits the inventory to that Run's operations.

    The existing indexed Event-kind cursor pages one project in a consistent
    read snapshot. Mission state is deliberately irrelevant to collection.
    A retained result without cleanup is marked cleanup_only; no inventory row
    grants dispatch authority. Malformed ownership/duplicates remain unknown.
    """
    from agentos.ids import content_digest
    from .database import require_project
    from .graph import GraphStore, project_neighbors
    from .project_graph import ProjectGraph
    from .startup_reconcile import require_epoch
    graph = service.graph
    if not isinstance(graph, ProjectGraph):
        raise ServiceError("verification.operation_native_required")
    if graph.database.transaction_active:
        raise ServiceError("verification.operation_outer_transaction")
    pending, seen = [], set()
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        require_epoch(conn, service)
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        intents = (tx.iter_events(kind="verification.operation.intent") if only_run is None
                   else tx.produced_events(only_run, kind="verification.operation.intent"))
        for intent in intents:
            bound = intent.payload.get("binding") or {}
            if not isinstance(bound, dict):
                raise ServiceError("verification.observation_binding_invalid")
            run_id, operation_id = bound.get("run"), intent.payload.get("operation_id")
            owners = [node for _, node in project_neighbors(conn, graph.scope, graph.project, intent.id,
                                                           edge_type="produced", direction="in")]
            if (len(owners) != 1 or owners[0].type != "Run" or owners[0].id != run_id
                    or bound.get("scope") != [str(graph.scope.workspace), str(graph.project)]
                    or not bound.get("manifest_id") or not operation_id
                    or intent.payload.get("command_id") is not None or intent.payload.get("command_key") is not None
                    or operation_id != content_digest({key: bound[key] for key in ("scope", "run", "manifest_id")})
                    or (run_id, operation_id) in seen):
                raise ServiceError("verification.observation_binding_invalid")
            seen.add((run_id, operation_id))
            def records(kind):
                matches = [node for node in tx.produced_events(run_id, kind=kind)
                           if node.payload.get("operation_id") == operation_id
                           and node.payload.get("binding") == bound and node.payload.get("command_id") is None
                           and node.payload.get("command_key") is None]
                if len(matches) > 1:
                    raise ServiceError("verification.operation_record_conflict")
                return matches
            results, cleanups = records("verification.operation.result"), records("verification.operation.cleanup")
            machines = records("verification.operation.machine") if cleanups else []
            cleaned = bool(results and cleanups and machines and _cleanup_confirmed(cleanups[0].payload.get("data"), machines[0]))
            if not cleaned:
                pending.append({"run_id": run_id, "operation_id": operation_id, "intent_event": intent.id,
                                "cleanup_only": bool(results)})
    return pending


def redelivery_retry_blocked(graph, run_id, reviewed_head):
    return any(node.payload.get("attempted_head") == reviewed_head
               and node.payload.get("verification_interrupted") is not True
               for node in graph.produced_events(run_id, kind="delivery.baselines_conflict_resolution"))


def redelivery_has_prepared(graph, run_id, reviewed_head):
    return any((node.payload.get("publication") or {}).get("reviewed_head") == reviewed_head
               for node in graph.produced_events(run_id, kind=REDELIVERY_PREPARED))


def _redelivery_origin(tx, bound):
    reservation = tx.get(bound.get("reservation_id") or "")
    if (reservation is None or reservation.type != "Event" or reservation.payload.get("kind") != REDELIVERY_RESERVED
            or bound.get("operation_kind") != "redelivery"
            or not tx.has_asserted_edge(bound["run"], reservation.id, "produced")
            or any(bound.get(key) != value for key, value in reservation.payload.get("binding", {}).items())):
        raise ServiceError("verification.redelivery_binding_changed")
    return reservation


class RedeliveryVerification:
    """One approved prospective candidate, retained until its result is durable.

    The merge grant's complete file content is hashed; that file does not keep
    an Answer ID. This adds no grant or authority store. A reused unprepared
    reservation never grants composition ownership, even after a restart.
    """

    _outside_transaction = VerificationOperation._outside_transaction

    def __init__(self, service, run_id, record, inputs, manager, observe_inputs):
        self.service, self.graph, self.run_id = service, service.graph, run_id
        self.record, self.inputs, self.manager = record, dict(inputs), manager
        self.observe_inputs = observe_inputs
        self.reservation = self.prepared = None

    def _remote_current(self):
        self._outside_transaction()
        if self.observe_inputs() != self.inputs or self.inputs.get("candidate") != self.record.head_commit:
            raise ServiceError("verification.redelivery_inputs_changed")

    def _current(self, tx):
        from agentos.access_broker import grant_revoked
        from agentos.ids import content_digest
        from agentos.mission_contract import mission_contract
        from .startup_reconcile import bound_run
        from .pipeline_restart import require_settled
        row = _pipeline_row(self.service, self.run_id)
        if not row or row.get("run_id") != self.run_id or row.get("state") != "DRAFT_READY":
            raise ServiceError("verification.redelivery_run_changed")
        run = bound_run(tx, self.service, row)
        require_settled(tx, self.run_id)
        mission = tx.require(row["mission_id"])
        approval = self.service._delivery_approval(mission.id, dict(mission.payload))
        grant = self.service.merge_grants.automatic(self.record.repository)
        if approval is None or grant is None or grant_revoked(self.graph, approval.id):
            raise ServiceError("verification.redelivery_authority_changed")
        allocation = run.payload.get("allocation") or {}
        original = Path(str(allocation.get("worktree_path") or ""))
        if (mission_contract(mission.payload).repository.slug != self.record.repository
                or allocation.get("repository_root") != str(self.manager.repository_root)
                or self.service._approved_review_head(run.id) != self.record.head_commit
                or self.manager._git(original, "rev-parse", "HEAD") != self.record.head_commit
                or self.manager._git(original, "status", "--porcelain", "--untracked-files=all")):
            raise ServiceError("verification.redelivery_candidate_changed")
        scope = [str(self.graph.scope.workspace), str(self.graph.project)]
        slot = content_digest({"scope": scope, "run": run.id, "reviewed_head": self.record.head_commit})
        suffix = slot.split(":", 1)[1]
        self.worktree = self.manager.allocation_root / f"redelivery-{suffix}"
        self.ref = f"refs/agentos/redelivery/{suffix}"
        if self.worktree.is_symlink() or self.worktree.resolve().parent != self.manager.allocation_root:
            raise ServiceError("verification.redelivery_path_changed")
        return {"scope": scope, "run": run.id, "mission": mission.id, "state": row["state"],
                "workflow_version": row["workflow_version"], "principal": str(self.graph.scope.principal),
                "host": str(self.service.registry.host), "epoch": self.service.registry.epoch,
                "authority": approval.id, "authority_digest": approval.payload["digest"],
                "authority_base": approval.payload["base_commit"], "merge_grant_digest": content_digest(grant),
                "reviewed_head": self.record.head_commit, "canonical_base": self.inputs["base"],
                "candidate_commit": self.inputs["candidate"], "repository": self.record.repository,
                "pr_url": self.record.url, "pr_number": self.record.number, "head_branch": self.record.head_branch,
                "base_branch": self.record.base_branch, "retained_ref": self.ref,
                "worktree_path": str(self.worktree), "slot": slot}

    def _reserved(self, tx, bound):
        records = [node for node in tx.produced_events(self.run_id, kind=REDELIVERY_RESERVED)
                   if node.payload.get("slot") == bound["slot"]]
        if len(records) > 1 or any(node.payload.get("binding") != bound for node in records):
            raise ServiceError("verification.redelivery_binding_changed")
        return records[0] if records else None

    def _prepared(self, tx):
        records = [node for node in tx.produced_events(self.run_id, kind=REDELIVERY_PREPARED)
                   if (node.payload.get("publication") or {}).get("reservation_id") == self.reservation.id]
        if len(records) > 1:
            raise ServiceError("verification.redelivery_binding_changed")
        return records[0] if records else None

    def _validate(self, tx):
        if self._reserved(tx, self._current(tx)) != self.reservation:
            raise ServiceError("verification.redelivery_binding_changed")

    def reserve(self):
        self._remote_current()
        with _verification_records(self.graph) as tx:
            bound = self._current(tx)
        body = {"slot": bound["slot"], "binding": bound}
        def write(tx):
            if self._current(tx) != bound or redelivery_retry_blocked(self.graph, self.run_id, self.record.head_commit):
                raise ServiceError("verification.redelivery_binding_changed")
            stored = self._reserved(tx, bound)
            return (stored, False) if stored else (_event_write(self.run_id, REDELIVERY_RESERVED, body)(tx), True)
        def reobserve():
            self._remote_current()
            with _verification_records(self.graph) as tx:
                if self._current(tx) != bound:
                    raise ServiceError("verification.redelivery_binding_changed")
                stored = self._reserved(tx, bound)
                return (stored, False) if stored else None
        self.reservation, owned = _verification_write(self.graph, write, stage="redelivery_reservation",
            key=f"redelivery:{bound['slot']}", body=body, reobserve=reobserve, revalidate=self._remote_current)
        with _verification_records(self.graph) as tx:
            self._validate(tx)
            self.prepared = self._prepared(tx)
        if not owned and self.prepared is None:
            raise ServiceError("verification.redelivery_preparation_unknown")
        return owned, self.prepared

    def _retained(self, head):
        git = self.manager._git
        if (self.worktree.is_symlink() or self.worktree.resolve().parent != self.manager.allocation_root
                or git(self.manager.repository_root, "rev-parse", self.ref) != head
                or git(self.worktree, "rev-parse", "HEAD") != head
                or git(self.worktree, "status", "--porcelain", "--untracked-files=all")
                or git(self.worktree, "rev-list", "--parents", "-n", "1", head).split()
                   != [head, self.inputs["candidate"], self.inputs["base"]]):
            raise ServiceError("verification.redelivery_candidate_changed")

    def prepare(self, head, evidence):
        from agentos.ids import content_digest
        from agentos.manifest import generate_manifest, manifest_observation_payload
        self._remote_current()
        self._retained(head)
        detail = manifest_observation_payload(generate_manifest(self.worktree, self.inputs["base"], head), {})
        detail["redelivery_evidence"] = json.loads(json.dumps(evidence, allow_nan=False))
        publication = {**self.reservation.payload["binding"], "reservation_id": self.reservation.id,
                       "operation_kind": "redelivery", "run_bound": True, "base_commit": self.inputs["base"],
                       "head_commit": head, "manifest_digest": detail["manifest_digest"], "payload_digest": content_digest(detail)}
        body = {**detail, "publication": publication}
        def exact(tx):
            self._validate(tx)
            self._retained(head)
            stored = self._prepared(tx)
            if stored and content_digest({k: v for k, v in stored.payload.items() if k not in {"kind", "at"}}) != content_digest(body):
                raise ServiceError("verification.redelivery_binding_changed")
            return stored
        def write(tx):
            return exact(tx) or _event_write(self.run_id, REDELIVERY_PREPARED, body)(tx)
        def reobserve():
            self._remote_current()
            with _verification_records(self.graph) as tx:
                return exact(tx)
        self.prepared = _verification_write(self.graph, write, stage="redelivery_preparation",
            key=f"redelivery-prepared:{self.reservation.id}", body=body, reobserve=reobserve, revalidate=self._remote_current)
        return self.prepared

    def __call__(self):
        return ProspectiveVerificationOperation(self)

    def result_retained(self):
        from agentos.ids import content_digest
        if self.prepared is None:
            return False
        operation = content_digest({"scope": self.prepared.payload["publication"]["scope"],
                                    "run": self.run_id, "manifest_id": self.prepared.id})
        try:
            self._retained(self.prepared.payload["head_commit"])
            from .startup_reconcile import require_epoch
            with _verification_records(self.graph) as tx:
                require_epoch(tx.conn, self.service)
            return VerificationObservation(self.service, self.run_id, operation).lookup("verification.operation.result") is not None
        except Exception:
            return False  # Missing, unreadable or fenced evidence never authorizes cleanup.


class ProspectiveVerificationOperation(VerificationOperation):
    """Dispatch under the exact reserved redelivery authority and candidate."""

    def __init__(self, factory):
        self.factory = factory
        super().__init__(factory.service, factory.run_id)

    def _outside_transaction(self):
        super()._outside_transaction()
        self.factory._remote_current()

    def _binding(self, tx):
        from agentos.manifest import generate_manifest
        factory = self.factory
        factory._validate(tx)
        prepared = factory._prepared(tx)
        if prepared is None:
            raise ServiceError("verification.redelivery_preparation_unknown")
        published = prepared.payload["publication"]
        factory._retained(published["head_commit"])
        observed = generate_manifest(factory.worktree, published["base_commit"], published["head_commit"])
        if observed.digest != published["manifest_digest"] or observed.to_dict() != prepared.payload["manifest"]:
            raise ServiceError("verification.redelivery_candidate_changed")
        return {**published, "manifest_id": prepared.id}


REDELIVERY_WORKTREE_REMOVED = "verification.redelivery.worktree_removed"
SETTLED_STATES = frozenset({"MERGED", "CANCELLED", "ALREADY_SATISFIED"})


def _settled_redelivery(service, binding):
    """The repository root and folder of one settled Build's reservation, else None."""
    run_id, slot, path = (binding.get(key) for key in ("run", "slot", "worktree_path"))
    if not all(isinstance(value, str) and value for value in (run_id, slot, path)):
        return None
    folder = Path(path)
    run = service.graph.get(run_id)
    if (run is None or not folder.is_absolute() or not folder.exists()
            or (_pipeline_row(service, run_id) or {}).get("state") not in SETTLED_STATES):
        return None
    allocation = run.payload.get("allocation") or {}
    root, original = allocation.get("repository_root"), allocation.get("worktree_path")
    if not isinstance(root, str) or not root or not isinstance(original, str) or not original:
        return None
    # The redelivery manager allocates beside the run's own worktree.
    if (folder.is_symlink() or folder.resolve().parent != Path(original).resolve().parent
            or folder.name != f"redelivery-{slot.split(':', 1)[-1]}"):
        return None
    return Path(root), folder


def reclaim_settled_redelivery_worktrees(service):
    """Remove each settled Build's redelivery worktree; its retained ref stays.

    Every reservation is read before any git call or write, so the Event
    cursor is closed first. Only a folder still present, bound to a MERGED,
    CANCELLED or ALREADY_SATISFIED Mission and named for its slot directly in
    the run's allocation root is removed. A failure is logged and the sweep
    continues; the next pass sees the same reservation again.
    """
    from agentos.runner.worktrees import WorktreeManager
    reservations = list(service.graph.iter_events(kind=REDELIVERY_RESERVED))
    removed = []
    for reservation in reservations:
        binding = reservation.payload.get("binding")
        try:
            target = _settled_redelivery(service, binding) if isinstance(binding, dict) else None
            if target is None:
                continue
            root, folder = target
            result = WorktreeManager._run_git(root, "worktree", "remove", "--force", str(folder))
            if result.returncode != 0 or folder.exists():
                print(json.dumps({"redelivery_worktree_remove_failed": str(folder),
                                  "error": " ".join((result.stderr or "").split())[:300]}),
                      file=sys.stderr, flush=True)
                continue
            record_event(service, binding["run"], REDELIVERY_WORKTREE_REMOVED, {
                "worktree_path": str(folder), "slot": binding["slot"], "retained_ref": binding.get("retained_ref")})
            removed.append(str(folder))
        except Exception as exc:
            print(json.dumps({"redelivery_worktree_reclaim_failed": reservation.id, "error": sanitized(exc)}),
                  file=sys.stderr, flush=True)
    return removed


def persist_review(service, run, payload, provenance, *, review_id):
    """Save the returned review exactly once under its original bindings."""
    from agentos.ids import content_digest
    expected = _pipeline_row(service, run.id)

    def write(tx):
        review = tx.put_node("Review", payload, provenance, node_id=review_id)
        tx.put_edge(run.id, review.id, "reviewed_by")
        return review

    def reobserve():
        # Only the identical, linked record is reused; anything else stays uncertain.
        stored = service.graph.get(review_id)
        linked = any(node.id == review_id for _, node in service.graph.neighbors(
            run.id, edge_type="reviewed_by", direction="out"))
        return stored if (linked and stored.type == "Review"
                          and stored.digest == content_digest(payload)) else None
    return journal_write(service.graph, write, stage="review_persistence", key=f"review:{review_id}",
                         revalidate=lambda: _require_unchanged(service, run.id, expected), reobserve=reobserve)


def interrupted(service, mission_id, run, exc):
    """Expose an interrupted pipeline write and the existing owner choice."""
    details = dict(exc.recovery)
    row = None
    try:
        row = service._mission_row(mission_id)
        if row.get("run_id") != run.id or row["state"] not in PIPELINE_STATES:
            return None  # Cancellation or supersession already decided this run.
        details.update(workflow_version=row.get("workflow_version"),
                       next_action="Answer the pipeline recovery choice: resume once, keep paused, or abandon.")
        current = (interruption_hint(service, row) or {}).get("interruption") or {}
        if current.get("recorded") is False or any(current.get(field) != details.get(field) for field in EVIDENCE):
            # Changed evidence is appended, never overwritten; a duplicate
            # report of the same unresumed interruption adds nothing.
            with service.graph.transaction() as tx:
                _event_write(run.id, INTERRUPTED, {"recovery": details, "stage": row["state"],
                                                   "automatic_action": False})(tx)
        decision, _ = service.delivery._pipeline_recovery_decision(
            {**row, "interruption": details}, observed_at=int(time.time()))
        service._set_blocked(mission_id, interruption_copy(details))
        return decision
    except Exception as error:
        traceback.print_exc()
        details.update(recorded=False, record_error=sanitized(error))
        with _lock:
            _unrecorded[mission_id] = {**details, "run_id": run.id}
            while len(_unrecorded) > _LIMIT:
                _unrecorded.popitem(last=False)
        return None


@contextmanager
def interruption(service, mission_id, run):
    """Turn an interrupted pipeline write into its owner-visible recovery."""
    try:
        yield
    except JournalWriteInterrupted as exc:
        interrupted(service, mission_id, run, exc)


def interruption_hint(service, row, default=None):
    """The run's newest unresumed journal interruption, else ``default``."""
    if row.get("state") not in PIPELINE_STATES or not row.get("run_id"):
        return default
    order = (lambda node: (node.created_at, node.id))
    events = service.graph.produced_events(row["run_id"], kind=INTERRUPTED)
    resumed = service.graph.produced_events(row["run_id"], kind=RESUMED)
    newest = max(events, key=order, default=None)
    details = None
    if newest is not None and not any(order(node) > order(newest) for node in resumed):
        details = dict(newest.payload.get("recovery") or {})
    elif not resumed:
        memo = _unrecorded.get(row["mission_id"])
        details = dict(memo) if memo and memo.get("run_id") == row["run_id"] else None
    if not details:
        return default
    return {"recommended_action": None, "label": "Pipeline interrupted",
            "reason": interruption_copy(details), "interruption": details}


def respond(service, mission_id, action, *, record=None):
    """The response after ``action`` committed; a failed projection keeps it visible."""
    try:
        if record is not None:
            record()
        return service.show(mission_id)
    except Exception as exc:
        return committed_view(service, mission_id, action, exc)


def committed_view(service, mission_id, action, exc):
    details = {"stage": f"{action}_response", "outcome": COMMITTED, "committed": True,
               "uncertain": False, "action": action, "error": sanitized(exc), "restart_observed": False,
               "next_action": f"Reload this Build's status. The {action} action is already "
                              "recorded and must not be repeated."}
    try:
        row = service._mission_row(mission_id)
    except Exception as read_error:
        row = {}
        details.update(state_read_error=sanitized(read_error))
    return {"mission_id": mission_id, "state": row.get("state"), "run_id": row.get("run_id"),
            "workflow_version": row.get("workflow_version"), "blocked_reason": row.get("blocked_reason"),
            "response_interrupted": details}


def approved_response(service, transition, decision_id, approver):
    """Finish only after this caller's approval transaction returned successfully."""
    try:
        if decision_id:
            try:
                service._record_decision_memory(service.graph.require(decision_id), "approve", approver)
            except Exception:
                traceback.print_exc()
        service._run_effects(transition)
        service._withdraw_advanced_pipeline_recovery_decisions(transition.mission_id)
        return service.show(transition.mission_id)
    except Exception as exc:
        return committed_view(service, transition.mission_id, "approve", exc)


def offer(persistence, coordinator, row, *, observed_at):
    from . import pipeline_choices
    decision, created = pipeline_choices.offer(coordinator.graph, row,
        expected_epoch=persistence.registry.epoch, observed_at=observed_at)
    if created:
        try:
            coordinator.notifier.notify(decision)
        except Exception:
            pass  # The durable card remains available if notification fails.
    return decision, created


def fallback(service, row, reason):
    hint = interruption_hint(service, row)
    if hint:
        row = {**row, "interruption": hint["interruption"]}
    decision, created = service.delivery._pipeline_recovery_decision(row, observed_at=int(time.time()))
    if hint:
        service._set_blocked(row["mission_id"], hint["reason"])
    return {"mission": row["mission_id"], "run": row["run_id"], "state": row["state"],
        "action": "decision_requested" if created else "decision_already_recorded",
        "decision_id": decision.id, "reason": reason}


def _resume(bound, mission_id, row, claim):
    from .pipeline_restart import finish
    bound.retry_pipeline(mission_id, _expected_row=row)
    finish(bound, {"mission": mission_id, "run": row["run_id"], "receipt_id": claim.id})


RESUME_FAILED = "The resumed pipeline stopped with an internal error; see the server log. " \
    "Its outcome is unknown, so it will not run again by itself."
_CODE = re.compile(r"[a-z][a-z0-9_]*(\.[a-z0-9_]+)+")


#: Frames of the call path a failure log keeps, innermost last.
_PATH_FRAMES = 16


def _log_failure(event, mission_id, exc):
    """Log a stable code, the exception type, file:line and the call path;
    never the message text.

    The last frame alone named only transitions.py:300 when a second advance
    re-entered verification for Builds 01M6WQ0RY8 and 01M6WRVYAW after
    538f7c06 (2026-11-08), which left the caller unknown."""
    from .database import StorageError
    code = getattr(exc, "code", None)
    if not isinstance(code, str) and isinstance(exc, StorageError):
        code = str(exc)  # StorageError text is its stable code.
    frames = traceback.extract_tb(exc.__traceback__)
    print(json.dumps({event: mission_id, "code": code if isinstance(code, str) and _CODE.fullmatch(code) else None,
                      "exception": type(exc).__name__,
                      "at": f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else None,
                      "path": [f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
                               for frame in frames[-_PATH_FRAMES:]]}),
          file=sys.stderr, flush=True)


def _block_failed_resume(bound, mission_id, run_id):
    """Show the fixed failure text only on the same run and workflow version, under one lock."""
    from .delivery_decisions import mission_row
    from .mission_blockers import set_blocked_in
    with bound.graph.transaction() as tx:
        current = mission_row(tx, mission_id, run_id)
        if current["state"] in PIPELINE_STATES:
            # set_blocked_in locks the row and refuses any version but this one.
            set_blocked_in(tx.conn, tx.scope, tx.project, mission_id, RESUME_FAILED,
                           expected_version=current["version"])


def _resume_later(bound, mission_id, row, claim, release_lock):
    """Run one claimed owner resume after its answer has returned.

    The claim committed with the Answer. A failure or a restart before its
    result is written leaves the claim without an outcome: it is never
    replayed, and a later resume is refused while that outcome is unknown.
    """
    from .service_launch import close_bound_service
    try:
        _resume(bound, mission_id, row, claim)
    except Exception as exc:
        _log_failure("pipeline_resume_failed", mission_id, exc)
        try:
            _block_failed_resume(bound, mission_id, row["run_id"])
        except Exception as error:
            _log_failure("pipeline_resume_blocker_failed", mission_id, error)
    finally:
        release_lock.close()
        try:
            close_bound_service(bound)
        finally:
            with _lock:
                _resumes.discard(threading.current_thread())


def settle_resumes(timeout=None):
    """Wait for answered resumes that are still running; True when none remain."""
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        with _lock:
            running = [worker for worker in _resumes if worker.is_alive()]
        if not running:
            return True
        for worker in running:
            worker.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
            if worker.is_alive():
                return False


def answer(service, *, decision, mission_id, choice, approver, background=False):
    """Record the owner's choice; ``background`` returns before a resume finishes."""
    from . import pipeline_choices
    from .pipeline_restart import require_candidate
    from .service_launch import bound_service, close_bound_service
    from .startup_reconcile import epoch_graph, pipeline_owner
    if not mission_id:
        raise ServiceError("pipeline_recovery.mission_missing")
    if choice == "resume" and not service.startup_canaries_ready:
        raise ServiceError("startup_canaries_not_ready")
    row = service._mission_row(mission_id)
    # Epoch-fenced collaborators prevent a recovery between validation and
    # callback execution from reactivating this service's authority.
    bound = bound_service(service, service._native_reconcile.__self__, epoch_graph(service), executor=service.executor)
    release_lock = ExitStack()
    try:
        with bound.graph.transaction() as tx:
            pipeline_choices.validate_card(tx, decision, row, choice, service.registry.epoch)
            if choice == "resume":
                # A refusal leaves no Answer, recovery_answered or resume record.
                require_resumable_verification(bound, tx, row["run_id"])
        if choice == "resume":
            pipeline_owner(bound, row)
            require_candidate(bound, row, row)
            from agentos.deploy import DeployConfig, await_core_release, deployment_transaction
            config = DeployConfig(Path.cwd(), Path(sys.executable), bound.state_root)
            release_lock.enter_context(deployment_transaction(config, shared=True))
            if not await_core_release(bound.state_root, timeout_seconds=0):
                raise ServiceError("retry_pipeline.core_release_pending")
        result, claim = pipeline_choices.answer(bound.graph, decision, row, choice, approver,
            expected_epoch=service.registry.epoch, host=service.registry.host)
        try:
            bound._record_decision_memory(decision, choice, approver)
        except Exception:
            traceback.print_exc()
        if result is not None:
            bound._run_effects(result)
        if claim is not None and background:
            worker = threading.Thread(target=_resume_later, args=(bound, mission_id, row, claim, release_lock),
                                      name=f"pipeline-resume-{mission_id}", daemon=True)
            with _lock:
                _resumes.add(worker)
            try:
                worker.start()
            except BaseException:
                with _lock:
                    _resumes.discard(worker)
                raise
            bound = None  # The resume thread owns the service and release lock.
            release_lock = None
            return respond(service, mission_id, "pipeline_resume")
        if claim is not None:
            _resume(bound, mission_id, row, claim)
        return respond(bound, mission_id, f"pipeline_{choice}")
    finally:
        if release_lock is not None:
            release_lock.close()
        if bound is not None:
            close_bound_service(bound)
