"""Native executor-ledger identity, atomicity and historical attachment proof."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from agentos.bundles import EXECUTOR_DECISION_LEDGER_SCHEMA
from agentos.storage.database import StorageError
from agentos.storage.graph import GraphStore
from tools.postgres_core_proof import rejected


def exercise_executor_ledger(service, reading, other):
    import psycopg

    graph = service.graph
    mission = graph.put_node("Mission", {"goal": "executor ledger fixture"}, {"creator": "fixture"})
    def run(label):
        node = graph.put_node("Run", {"prompt_ref": {"fixture": label}}, {"creator": "fixture", "mission": mission.id})
        graph.put_edge(mission.id, node.id, "executed_as")
        return node
    def record(node, *, target=service, text="Implemented the approved change"):
        return target._record_executor_decision_ledger(mission.id, node, text, changed=True)

    native = run("new")
    before = graph.mutation_token()
    rejected(psycopg.errors.InsufficientPrivilege, lambda: record(native, target=reading))
    assert graph.mutation_token() == before
    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(lambda _: record(native), range(4)))
    assert len({node.id for node in results}) == 1
    ledger = results[0]
    assert ledger.payload["ledger_source"] == "harness_default"
    assert dict(ledger.payload["executor_prompt_ref"]) == {"fixture": "new"}
    before = graph.mutation_token()
    assert record(native, text="different later response").id == ledger.id
    assert graph.mutation_token() == before

    detached = run("detached")
    first = graph.put_node("Evidence", {"schema": EXECUTOR_DECISION_LEDGER_SCHEMA, "run": detached.id},
                           {"creator": "fixture", "mission": mission.id})
    latest = graph.put_node("Evidence", {"schema": EXECUTOR_DECISION_LEDGER_SCHEMA, "run": detached.id},
                            {"creator": "fixture", "mission": mission.id})
    # A different project's matching body cannot become this Run's evidence.
    other.put_node("Evidence", {"schema": EXECUTOR_DECISION_LEDGER_SCHEMA, "run": detached.id}, {"creator": "fixture"})
    assert record(detached).id == latest.id
    linked = [node.id for _, node in graph.neighbors(detached.id, edge_type="produced")]
    assert linked == [latest.id] and first.id not in linked

    rollback = run("rollback")
    original = GraphStore.put_edge
    def fail_edge(transaction, src, dst, kind, **options):
        if src == rollback.id:
            raise RuntimeError("fixture failed ledger attachment")
        return original(transaction, src, dst, kind, **options)
    before = graph.mutation_token()
    with patch.object(GraphStore, "put_edge", new=fail_edge):
        rejected(RuntimeError, lambda: record(rollback))
    assert graph.mutation_token() == before
    assert record(rollback).payload["run"] == rollback.id

    foreign = other.put_node("Run", {}, {"creator": "fixture", "mission": mission.id})
    from agentos.graph import GraphError
    rejected(GraphError, lambda: record(foreign))
    unlinked = graph.put_node("Run", {}, {"creator": "fixture", "mission": mission.id})
    rejected(StorageError, lambda: record(unlinked))
    mismatched = run("mismatch")
    wrong = graph.put_node("Evidence", {"schema": EXECUTOR_DECISION_LEDGER_SCHEMA, "run": native.id}, {"creator": "fixture"})
    graph.put_edge(mismatched.id, wrong.id, "produced")
    before = graph.mutation_token()
    rejected(StorageError, lambda: record(mismatched))
    assert graph.mutation_token() == before
