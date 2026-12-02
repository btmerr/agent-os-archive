"""Native prompt capture: redaction, scope, atomic references and missing bytes."""

from unittest.mock import patch

from agentos.storage.artifact_recorder import NativeArtifactRecorder, verify_artifacts
from agentos.storage.blobs import BlobStore
from agentos.storage.database import StorageError
from agentos.storage.graph import GraphStore
from tools.postgres_core_proof import rejected


def exercise_artifacts(admin, service, reading, other, root):
    graph = service.graph
    blobs = BlobStore(root / "bodies")
    def verify():
        with admin.transaction():
            return verify_artifacts(admin, graph.scope.workspace, blobs)
    run = graph.put_node("Run", {}, {"creator": "fixture"})
    recorder = NativeArtifactRecorder(graph, blobs)
    capture = recorder.capture_for(run.id)
    secret_shape = "ghp_" + "x" * 24
    for _ in range(3):
        capture(None, "review.analysis", f"fixture {secret_shape}", {"head_commit": "a" * 40, "private_extra": secret_shape})
    recorder.close()
    facts = graph.produced_events(run.id, kind="artifact.captured")
    assert len(facts) == 1
    fact = facts[0]
    assert fact.payload["redacted"] and secret_shape not in str(fact.payload)
    assert recorder.load(fact.payload["digest"]) == "fixture [REDACTED]"
    assert recorder.load(fact.payload["source_digest"]) == "fixture [REDACTED]"
    assert recorder.counters() == {"recorded": 3, "written": 3, "dropped": 0}
    capture(None, "review.analysis", "closed capture")
    assert recorder.counters()["dropped"] == 1
    capture(None, "review.analysis", None)
    assert recorder.counters()["dropped"] == 2

    before = graph.mutation_token()
    for denied in (reading.graph, other):
        restricted = NativeArtifactRecorder(denied, blobs)
        restricted.capture_for(run.id)(None, "review.analysis", "unaccepted fixture capture")
        restricted.close()
        assert restricted.counters() == {"recorded": 1, "written": 0, "dropped": 1}
    assert graph.mutation_token() == before
    private = NativeArtifactRecorder(other, blobs)
    assert private.load(fact.payload["digest"]) is None
    private.close()

    original_edge = GraphStore.put_edge
    def fail_edge(transaction, src, dst, kind, **options):
        if src == run.id:
            raise RuntimeError("fixture capture reference failure")
        return original_edge(transaction, src, dst, kind, **options)
    failed = NativeArtifactRecorder(graph, blobs)
    with patch.object(GraphStore, "put_edge", new=fail_edge):
        failed.capture_for(run.id)(None, "review.gate", "fixture rolled-back capture")
        failed.close()
    assert failed.counters()["dropped"] == 1 and graph.mutation_token() == before
    assert len(graph.produced_events(run.id, kind="artifact.captured")) == 1
    assert verify() >= 1
    path = blobs.path(fact.payload["body_ref"]["sha256"])
    parked = path.with_suffix(".fixture-missing")
    path.rename(parked)
    try:
        assert recorder.load(fact.payload["digest"]) is None
        rejected(StorageError, verify)
    finally:
        parked.rename(path)
    assert not list(root.rglob("artifacts.db"))
