"""Disposable planning worker concurrency, evidence and uncertainty checks."""

from concurrent.futures import ThreadPoolExecutor
import threading
import time
from unittest.mock import patch

from agentos.storage.blobs import BlobStore
from agentos.storage.database import StorageError
from agentos.storage.jobs import JobStore
from agentos.storage.planning_attempt import PlanningAttempt
from agentos.storage.planning_worker import PlanningWorker
from tools.postgres_core_proof import rejected


def exercise_worker(service, root):
    graph = service.graph
    blobs = BlobStore(root / "bodies")
    jobs = JobStore(graph.database, blobs)
    calls = []

    def handler(bound, request, job_id, stream):
        calls.append(job_id)
        stream.write_bytes(b"first frame\n")
        time.sleep(3.2)
        event = bound.put_node("Event", {"kind": "worker-fixture", "request": request}, {"creator": "fixture"})
        stream.write_bytes(b"first frame\nlast frame\n")
        return {"event_id": event.id}

    worker = PlanningWorker(graph.database, blobs, graph.scope, graph.project,
                            handlers={"fixture": handler}, stream_root=root / "worker-streams", lease_seconds=3)
    jobs.accept(graph.scope, graph.project, job_id="worker-race", kind="fixture", request={"owner": "exact bytes"})
    def run():
        try:
            return worker.run("worker-race", expected_version=0)
        except StorageError as exc:
            if str(exc) != "storage.job_claim_refused":
                raise
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run(), range(2)))
    assert len(calls) == 1 and len([result for result in results if result]) == 1
    current = jobs.get(graph.scope, graph.project, "worker-race")
    assert current["status"] == "done" and current["current_attempt"] == 1
    assert current["version"] >= 5
    assert blobs.read_json(current["result_ref"]) == next(result for result in results if result)
    assert blobs.read(current["attempts"][0]["stream_ref"]) == b"first frame\nlast frame\n"
    rejected(StorageError, lambda: worker.run("worker-race", expected_version=current["version"]))
    assert len(calls) == 1
    exercise_worker_failure(worker, jobs, graph, blobs)
    assert not any(thread.name.startswith("planning-lease-") for thread in threading.enumerate())


def exercise_worker_failure(worker, jobs, graph, blobs):
    def failure(bound, request, job_id, stream):
        stream.write_bytes(b"provider may have received this request\n")
        raise ValueError("fixture response lost")
    worker.handlers["failure"] = failure
    jobs.accept(graph.scope, graph.project, job_id="worker-failure", kind="failure", request={})
    rejected(ValueError, lambda: worker.run("worker-failure", expected_version=0))
    failed = jobs.get(graph.scope, graph.project, "worker-failure")
    assert failed["status"] == "error" and failed["attempts"][0]["error_code"] == "worker_outcome_unknown"
    assert blobs.read_json(failed["attempts"][0]["error_ref"])["detail"] == "fixture response lost"
    assert blobs.read(failed["attempts"][0]["stream_ref"]) == b"provider may have received this request\n"
    rejected(StorageError, lambda: jobs.retry(graph.scope, graph.project, "worker-failure",
                                             expected_version=failed["version"], reason="cannot infer retry safety"))
    jobs.accept(graph.scope, graph.project, job_id="unknown-handler", kind="not-configured", request={})
    rejected(StorageError, lambda: worker.run("unknown-handler", expected_version=0))
    assert jobs.get(graph.scope, graph.project, "unknown-handler")["status"] == "queued"
    jobs.accept(graph.scope, graph.project, job_id="worker-renewal-failure", kind="fixture", request={})
    with patch.object(PlanningAttempt, "renew", side_effect=StorageError("fixture renewal failed")):
        rejected(StorageError, lambda: worker.run("worker-renewal-failure", expected_version=0))
    assert jobs.get(graph.scope, graph.project, "worker-renewal-failure")["status"] == "running"
    assert jobs.expire(graph.scope, graph.project) == 1
    assert jobs.get(graph.scope, graph.project, "worker-renewal-failure")["attempts"][0]["error_code"] == "worker_outcome_unknown"
