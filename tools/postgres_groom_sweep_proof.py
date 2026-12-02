"""Disposable native grooming sweep over a fixture seeded on the native graph."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos import queue_groom
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.groom_reads import load, batch_fingerprints
from agentos.storage.groom_auto_retire import retire_fork
from agentos.storage.identity import IdentityAdmin
from agentos.storage.jobs import JobStore
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.queue_groom import latest
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, restored_native_fixture, proof_cli


def fixture(graph):
    def node(kind, payload):
        return graph.put_node(kind, payload, {"creator": "fixture"})
    def idea(text, status="queued"):
        return node("Idea", {"text": text, "status": status, "repository_root": "/fixture"})
    queued, completed = idea("Already delivered fixture"), idea("Already delivered fixture", "planning")
    conversation = node("Conversation", {"turns": []})
    mission, run = node("Mission", {"goal": "fixture"}), node("Run", {})
    pr = node("PullRequest", {"number": 1})
    receipt = node("Receipt", {"effect": "merge", "run": run.id, "sha": "a" * 40})
    for source, target, relation in ((conversation, completed, "derived_from"), (conversation, mission, "proposes"),
        (mission, run, "executed_as"), (run, pr, "delivered_as"), (receipt, pr, "receipt_of")):
        graph.put_edge(source.id, target.id, relation)
    origin = idea("Fork fixture", "planning")
    heads = [idea("Fork fixture"), idea("Fork fixture")]
    for head in heads:
        graph.put_edge(head.id, origin.id, "supersedes")
    older, kept = sorted(heads, key=lambda node: (node.created_at, node.id))
    delivery = [idea("Create src/alpha.py"), idea("Create src/beta.py")]
    evidence = {"matched_idea_id": completed.id, "conversation_id": conversation.id, "mission_id": mission.id,
                "run_id": run.id, "merge_receipt_id": receipt.id, "merge_sha": "a" * 40}
    return evidence, origin, completed, queued, older, kept, delivery


class Probe:
    # Only idea-bound evidence qualifies a retirement suggestion
    # (2026-11-03): the delivery Ideas each have a commit naming them, and
    # their path evidence is supporting context only.
    def __init__(self, idea_commits=frozenset()):
        self.idea_commits = idea_commits

    def authority(self, root):
        return "b" * 40

    def idea_commit(self, root, authority, idea_id):
        return "c" * 40 if idea_id in self.idea_commits else None

    def path_delivered(self, root, authority, path, queued_at):
        return True

    def symbol_delivered(self, *args):
        return False

    def merged_pr_commit(self, *args):
        return None


def fork_guards(graph, blobs):
    def idea(text="Concurrent fork", root="/fixture"):
        return graph.put_node("Idea", {"text": text, "status": "queued", "repository_root": root}, {"creator": "fixture"})
    def forks():
        origin = idea()
        heads = [idea(), idea()]
        for head in heads:
            graph.put_edge(head.id, origin.id, "supersedes")
        return origin, sorted(heads, key=lambda node: (node.created_at, node.id))
    def retire(older, kept):
        return retire_fork(graph, older.id, kept.id, "fixture", same_repository=lambda a, b: a == b)
    def count_nodes():
        with graph.database.transaction(graph.scope, snapshot=True) as conn:
            return conn.execute("SELECT count(*) AS n FROM graph_nodes WHERE workspace_id=%s", (graph.scope.workspace,)).fetchone()["n"]
    origin, (older, kept) = forks()
    assert not retire(older, idea())  # unrelated equal text cannot authorize retirement
    different = idea("Different fork")
    graph.put_edge(different.id, origin.id, "supersedes")
    assert not retire(older, different)
    newest = idea()
    graph.put_edge(newest.id, origin.id, "supersedes")
    assert not retire(older, kept)  # finding became stale after a third head arrived
    original = GraphStore.put_edge
    def interrupted(tx, *args, **kwargs):
        original(tx, *args, **kwargs)
        raise RuntimeError("fixture interrupted after retirement edge")
    before = count_nodes()
    with patch.object(GraphStore, "put_edge", new=interrupted):
        rejected(RuntimeError, lambda: retire(older, newest))
    assert count_nodes() == before and not graph.neighbors(older.id, edge_type="supersedes", direction="in")
    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(lambda _: retire(older, newest), range(2)))
    assert sorted(outcomes) == [False, True]
    assert len(graph.neighbors(older.id, edge_type="supersedes", direction="in")) == 1
    assert not graph.neighbors(newest.id, edge_type="supersedes", direction="in")
    # Bloated payloads outside the matcher's keys never trip the observation
    # caps: a Mission with a 3 MB planning projection and 20 Receipts without
    # a merge effect load as a few hundred bytes or not at all.
    from agentos.storage import groom_reads
    heavy = graph.put_node("Mission", {"goal": "Heavy", "state": "FAILED", "planning_impact": {
        "architecture_projection": {f"m{i}": ["x" * 1000] * 100 for i in range(30)}}}, {"creator": "fixture"})
    for index in range(20):
        graph.put_node("Receipt", {"effect": "workflow_effect_delivery", "blob": "y" * 20000, "i": index}, {"creator": "fixture"})
    with patch.object(groom_reads, "observation_budget", return_value=256 * 1024):
        matches, pass_data = groom_reads.load(graph, canonical_repository_identity=lambda root: root)
    assert isinstance(matches, list) and "repository_key_for" in pass_data
    assert newest.id in pass_data["repository_key_for"]
    # The evidence groomer's native head query: queued heads only, superseded
    # and retired revisions excluded, under the page-size rule.
    from agentos import groom_evidence
    head_ids = {node.id for node in groom_evidence.queued_heads(graph)}
    assert newest.id in head_ids and origin.id not in head_ids and older.id not in head_ids, sorted(head_ids)
    _, (busy, keeper) = forks()
    JobStore(graph.database, blobs).accept(graph.scope, graph.project, job_id="fork-active-job", kind="plan", request={"idea_id": keeper.id})
    assert not retire(busy, keeper)
    _, (planned, keeper) = forks()
    conversation = graph.put_node("Conversation", {"turns": []}, {"creator": "fixture"})
    graph.put_edge(conversation.id, keeper.id, "derived_from")
    assert not retire(planned, keeper)


def exercise(service, reader, other, seeded, blobs):
    graph = service.graph
    evidence, origin, completed, queued, older, kept, delivery = seeded
    matches, pass_data = load(graph, canonical_repository_identity=str)
    assert [match["queued_idea_id"] for match in matches] == [queued.id], matches
    assert matches[0]["text"] == "Already delivered fixture"
    found = matches[0]["evidence"]
    assert {key: found.get(key) for key in evidence} == evidence, found
    assert found["matched_idea_lifecycle"]["root_id"] == completed.id, found
    ideas = {queued.id, completed.id, origin.id, older.id, kept.id} | {node.id for node in delivery}
    assert {key for key, node in pass_data["nodes"].items() if node["type"] == "Idea"} == ideas
    assert set(pass_data["repository_key_for"]) == ideas and len(set(pass_data["repository_key_for"].values())) == 1
    assert pass_data["actionable"] == sorted({queued.id, older.id, kept.id} | {node.id for node in delivery}), pass_data["actionable"]
    assert pass_data["component"][older.id] == pass_data["component"][kept.id] == {origin.id, older.id, kept.id}
    assert pass_data["component"][queued.id] == {queued.id} and pass_data["suggestion_keys"] == set()
    rejected(StorageError, lambda: load(reader.graph, canonical_repository_identity=str))
    with (patch("agentos.service.policy_mod.get_bool", return_value=True),
          patch.object(service, "_canonical_repository_identity", side_effect=str),
          patch.object(service, "_queue_groom_probe", return_value=Probe({node.id for node in delivery}))):
        service._run_queue_auto_groom()
        observed = latest(graph)
        assert observed["outcome"]["degraded"] == []
        assert {item["idea_id"] for item in observed["outcome"]["retired"]} == {queued.id, older.id}
        assert service.idea_queue.resolve_lifecycle(queued.id)[0].payload["status"] == "retired"
        assert not graph.neighbors(kept.id, edge_type="supersedes", direction="in")
        suggestions = observed["outcome"]["suggested"]
        assert len(suggestions) == 1 and set(suggestions[0]["idea_ids"]) == {node.id for node in delivery}
        opened, resolved = batch_fingerprints(graph)
        assert len(opened) == 2 and not resolved
        service.answer_decision(decision_id=suggestions[0]["decision_id"], choice="keep_all", approver="fixture")
        assert batch_fingerprints(graph) == (set(), opened)
        service._run_queue_auto_groom()
        assert len(latest(graph)["outcome"]["suggested"]) == 2  # established per-Idea fallback after keep-all
        service._run_queue_auto_groom()
        stable = latest(graph)
        assert stable["outcome"]["retired"] == stable["outcome"]["suggested"] == stable["outcome"]["degraded"] == []
        service._run_queue_auto_groom()
        assert latest(graph)["receipt_id"] == stable["receipt_id"]
        with patch("agentos.storage.groom_reads.batch_fingerprints", side_effect=StorageError("fixture observation unavailable")):
            service._run_queue_auto_groom()
        failed = latest(graph)["outcome"]
        assert failed["degraded"] and failed["suggested"] == []
        with patch("agentos.storage.groom_reads.observation_budget", return_value=0):
            rejected(StorageError, lambda: load(graph, canonical_repository_identity=str))
            service._run_queue_auto_groom()
        failed = latest(graph)["outcome"]
        assert failed["degraded"] and failed["retired"] == failed["suggested"] == []
        with patch("agentos.storage.query_pages.PAGE_SIZE", 1):
            matches, data = load(graph, canonical_repository_identity=str)
            assert isinstance(matches, list) and 'repository_key_for' in data
        with patch("agentos.service.policy_mod.get_bool", return_value=False):
            prior = latest(graph)
            service._run_queue_auto_groom()
            assert latest(graph) == prior
    guarded = graph.put_node("Idea", {"text": "guarded", "status": "queued", "repository_root": "/fixture"}, {"creator": "fixture"})
    JobStore(graph.database, blobs).accept(graph.scope, graph.project, job_id="groom-auto-busy", kind="plan", request={"idea_id": guarded.id})
    assert not service._groom_retire_if_actionable(guarded.id, "must not retire")
    assert not graph.neighbors(guarded.id, edge_type="supersedes", direction="in")
    fork_guards(graph, blobs)
    foreign = other.put_node("Idea", {"status": "queued"}, {"creator": "fixture"})
    with graph.database.transaction(graph.scope) as conn:
        GraphStore(conn, graph.scope, other.project).put_edge(foreign.id, guarded.id, "supersedes")
    rejected(StorageError, lambda: load(graph, canonical_repository_identity=str))


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-groom-sweep-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, private = scoped_identity(admin, "native grooming sweep")
        blobs = BlobStore(root / "bodies")
        host = IdentityAdmin(admin).host(scope.workspace, "fixture")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            seeded = fixture(ProjectGraph(database, scope, project))
            with mission_services(database, scope, reader, project, host, root) as (service, reading):
                exercise(service, reading, ProjectGraph(database, scope, private), seeded, blobs)
        finally:
            database.close()
        references = [{"sha256": path.name, "bytes": path.stat().st_size} for path in blobs.root.iterdir()]
        with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, references):
            pass
        return {"native_matcher_finds_merge_and_fork_fixture": True, "full_native_grooming_sweep": True,
                "merge_and_fork_retirement_and_batch_suggestions": True, "keep_all_fallback_and_stable_heartbeat": True,
                "bounded_reads_partial_scope_and_foreign_edges_refused": True,
                "active_planning_and_disabled_policy_prevent_retirement": True,
                "fork_findings_revalidated_concurrent_once_and_rollback": True,
                "cold_restore": True, "provider_called": False, "production_connected": False}


if __name__ == "__main__":
    proof_cli(prove, __doc__)
