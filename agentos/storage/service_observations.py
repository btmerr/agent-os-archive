"""Native operational observations retained as scoped immutable graph facts."""

import traceback

from agentos.workflow import ObservedEvent
from .database import StorageError, require_project
from .graph import NODE_COLUMNS


def _name(name):
    if not isinstance(name, str) or not 1 <= len(name) <= 128:
        raise ValueError("storage.counter_name_invalid")


def increment(transaction, name, **detail):
    _name(name)
    event = transaction.put_node("Event", {"kind": "service.counter_incremented", "name": name, **detail},
                                 {"creator": str(transaction.scope.principal)})
    if detail.get("mission"):
        transaction.put_edge(detail["mission"], event.id, "produced")
    return event


def counter(graph, name):
    """Count native increments only; legacy counter baselines need explicit import."""
    _name(name)
    from .query_documents import available, read_scope
    with read_scope(graph) as conn:
        indexed = available(conn, graph.scope, graph.project, 'Event')
        document = 'query_payload' if indexed else "convert_from(payload,'UTF8')::jsonb"
        narrowing = ("AND query_kind=md5('service.counter_incremented') AND query_name=md5(%s) " if indexed else '')
        return conn.execute("SELECT count(*) AS n FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
                            "AND type='Event' " + narrowing + f"AND {document}->>'kind'='service.counter_incremented' "
                            f"AND {document}->>'name'=%s",
                            (graph.scope.workspace, graph.project, *([name] if indexed else []), name)).fetchone()["n"]


def dispatch_failure_code(exc):
    """A StorageError's message is its stable secret-free code; any other
    exception's message may carry private detail, so only its code or type."""
    return (str(exc) if isinstance(exc, StorageError) else str(getattr(exc, "code", type(exc).__name__)))[:120]


def record_dispatch_failure(graph, mission_id, code, reason):
    """Record one dispatch failure; False when nothing new was written.

    A new failure also prints the handled exception's traceback: the server
    log the dispatch-failure reason points the operator at."""
    with graph.transaction() as transaction:
        row = transaction.conn.execute("SELECT state,version,blocked_reason FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                                       (graph.scope.workspace, graph.project, mission_id)).fetchone()
        if row is None or row["state"] not in {"APPROVED", "RECOVERY_REQUIRED"}:
            return False
        if row["state"] == "APPROVED" and row["blocked_reason"] == reason:
            return False  # the same failure every dispatch tick is one fact, not thousands of events
        # A launch failure already recorded RECOVERY_REQUIRED with its cause.
        # Preserve that recovery transition rather than invent another trigger.
        if row["state"] == "APPROVED":
            transaction.apply_workflow(ObservedEvent(mission_id=mission_id, to_state="APPROVED", trigger="admission",
                expected_version=row["version"], blocked=reason, detail={"dispatch_failure": code}))
        increment(transaction, "dispatch_failures", mission=mission_id, code=code, workflow_version=row["version"])
    traceback.print_exc()
    return True


def record_executor_ledger(graph, mission_id, run_id, payload):
    """Append or reattach one scoped executor ledger under the writer lock."""
    from agentos.bundles import EXECUTOR_DECISION_LEDGER_SCHEMA, executor_decision_ledger
    from agentos.graph import _node
    from .graph import project_neighbors
    from .query_documents import available

    with graph.transaction() as transaction:
        run = transaction.require(run_id)
        mission = transaction.require(mission_id)
        if (run.type != "Run" or mission.type != "Mission" or run.provenance.get("mission") != mission_id
                or not transaction.has_asserted_edge(mission_id, run_id, "executed_as")
                or payload.get("run") != run_id or payload.get("schema") != EXECUTOR_DECISION_LEDGER_SCHEMA):
            raise StorageError("storage.executor_ledger_binding_mismatch")
        linked = [node for _, node in project_neighbors(transaction.conn, graph.scope, graph.project,
                  run_id, edge_type="produced") if node.type == "Evidence"]
        existing = executor_decision_ledger(linked)
        if existing is not None:
            if existing.payload.get("run") != run_id:
                raise StorageError("storage.executor_ledger_binding_mismatch")
            return existing
        # Preserve legacy detached evidence without scanning all Evidence nodes
        # into the service. The existing newest-node selection remains exact.
        # The run discriminator reaches this run's few nodes by index: decoding
        # all 17,280 Evidence payloads took 5.1 s on the core and hit the
        # statement timeout under load, killing the pipeline (2026-10-31).
        indexed = available(transaction.conn, graph.scope, graph.project, "Evidence")
        row = transaction.conn.execute(
            f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Evidence' "
            + ("AND query_run=md5(%s) " if indexed else "")
            + "AND convert_from(payload,'UTF8')::jsonb->>'schema'=%s "
            "AND convert_from(payload,'UTF8')::jsonb->>'run'=%s ORDER BY created_at DESC,id DESC LIMIT 1",
            (graph.scope.workspace, graph.project, *((run_id,) if indexed else ()),
             EXECUTOR_DECISION_LEDGER_SCHEMA, run_id)).fetchone()
        ledger = _node(row) if row else transaction.put_node(
            "Evidence", payload, {"creator": "agentos", "mission": mission_id})
        transaction.put_edge(run_id, ledger.id, "produced")
        return ledger


def retain_choices_audit(graph, mission_id, identity, *, payload=None):
    """Find, reattach or append advisory evidence for one exact candidate."""
    from psycopg.types.json import Jsonb
    from agentos.bundles import EXECUTOR_DECISION_LEDGER_SCHEMA
    from agentos.choices_auditor import CHOICES_AUDIT_SCHEMA
    from agentos.graph import _node
    from .graph import project_neighbors

    keys = {"run_id", "decision_ledger_id", "decision_ledger_digest", "base_commit", "head_commit", "manifest_digest"}
    if set(identity) != keys or any(not isinstance(value, str) or not value for value in identity.values()):
        raise ValueError("storage.choices_audit_identity_invalid")
    with graph.transaction() as transaction:
        run = transaction.require(identity["run_id"])
        ledger = transaction.require(identity["decision_ledger_id"])
        mission = transaction.require(mission_id)
        if (run.type != "Run" or mission.type != "Mission" or run.provenance.get("mission") != mission_id
                or not transaction.has_asserted_edge(mission_id, run.id, "executed_as")
                or ledger.type != "Evidence" or ledger.payload.get("schema") != EXECUTOR_DECISION_LEDGER_SCHEMA
                or ledger.payload.get("run") != run.id or ledger.digest != identity["decision_ledger_digest"]
                or not transaction.has_asserted_edge(run.id, ledger.id, "produced")):
            raise StorageError("storage.choices_audit_binding_mismatch")
        linked = [node for _, node in project_neighbors(transaction.conn, graph.scope, graph.project,
                  run.id, edge_type="produced") if node.type == "Evidence"
                  and node.payload.get("schema") == CHOICES_AUDIT_SCHEMA
                  and all(node.payload.get(key) == value for key, value in identity.items())]
        if linked:
            return max(linked, key=lambda node: (node.created_at, node.id))
        row = transaction.conn.execute(
            f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Evidence' "
            "AND convert_from(payload,'UTF8')::jsonb @> %s ORDER BY created_at DESC,id DESC LIMIT 1",
            (graph.scope.workspace, graph.project, Jsonb({"schema": CHOICES_AUDIT_SCHEMA, **identity}))).fetchone()
        if row is not None:
            audit = _node(row)
        elif payload is None:
            return None
        else:
            if (payload.get("schema") != CHOICES_AUDIT_SCHEMA or payload.get("read_only") is not True
                    or payload.get("non_binding") is not True
                    or any(payload.get(key) != value for key, value in identity.items())):
                raise StorageError("storage.choices_audit_binding_mismatch")
            binding = payload.get("binding_review")
            if binding:
                review = transaction.require(binding["id"])
                if (review.type != "Review" or review.digest != binding["digest"]
                        or not transaction.has_asserted_edge(run.id, review.id, "reviewed_by")
                        or any(review.payload.get(key) != binding.get(key)
                               for key in ("reviewer_engine", "head_commit", "manifest_digest"))
                        or any(binding.get(key) != identity[key] for key in ("head_commit", "manifest_digest"))):
                    raise StorageError("storage.choices_audit_review_mismatch")
            audit = transaction.put_node("Evidence", payload, {"creator": "choices-auditor", "mission": mission_id})
        transaction.put_edge(run.id, audit.id, "produced")
        return audit
