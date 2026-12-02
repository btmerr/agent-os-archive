"""Owner reroute recovery on PostgreSQL, using disposable Git and no providers."""

import copy
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos import policy as policy_mod
from agentos.mission import mission_digest
from agentos.graph import GraphError
from agentos.service import ServiceError
from agentos.storage.database import Database, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.workflow import WorkflowStore
from agentos.storage.engine_reroute import answer, successor
from agentos.storage.blobs import BlobStore
from agentos.workflow import WorkflowCommand
from tools.postgres_approval_checks import exercise_approval
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import (native_fixture, scoped_identity, restored_native_fixture, proof_cli,
                                      mission_services, bound_approval)


def exercise_reroute(service, reading, other, payload):
    import psycopg

    graph = service.graph
    store = WorkflowStore(graph.database)
    capabilities = {
        "stub": {"state": "unhealthy", "reason_code": "canary_failed", "canary": {"error": "fixture unavailable"},
                 "quota": {}, "eligibility": {"automatic_routing": False}},
        "backup": {"state": "available", "reason_code": "available", "canary": {}, "quota": {},
                   "eligibility": {"automatic_routing": True}},
    }
    reason = service._engine_health_reason("stub", capability=capabilities["stub"])
    original_assessment = service._admission_assessment

    def assessment(*args, **kwargs):
        result = original_assessment(*args, **{**kwargs, "persist": False})
        return replace(result, blocker=reason) if args[2] == "stub" else result

    def create(label):
        body = copy.deepcopy(payload)
        body["engine"] = "stub"
        store.create(graph.scope, graph.project, mission_id=label, goal=body["goal"], key=label, mission_payload=body,
                     decision_id=bound_approval(graph, body))
        store.apply(graph.scope, graph.project, WorkflowCommand(label, "APPROVED", "approve", expected_version=0), key="approve:" + label)
        return graph.require(label)

    def reroute_offers(mission):
        return [node for _, node in graph.neighbors(mission.id, edge_type="decides", direction="in")
                if node.payload.get("kind") == "engine_reroute"]

    def offer(mission, now=None):
        row = service._mission_row(mission.id)
        now = datetime.fromisoformat(row["updated_at"]).timestamp() + 11 if now is None else now
        return service._maybe_offer_engine_reroute(mission.id, dict(mission.payload), row,
            blocker=reason, capabilities=capabilities, now=now)

    # The fixture's backup engine runs on a provider allowance like codex and
    # claude: since 98702d75 a reroute withholds an engine of unknown cost.
    # Stub only the reroute window: policy_mod is agentos.policy itself, and a
    # blanket get_int stub would also set the storage statement budgets
    # (database.budget.*) to 10 ms, so the second concurrent offer died with
    # LockNotAvailable on journal_heads (2026-09-16).
    with patch.object(policy_mod, "get_int", side_effect=lambda key, configured=policy_mod.get_int:
                      10 if key == "routing.reroute_decision_after_seconds" else configured(key)), \
            patch.object(service, "engines", {"stub": object(), "backup": object()}), \
            patch.dict("agentos.payment_routes._ENGINE_ROUTES", {"backup": "provider_allowance"}), \
            patch.object(service, "engine_capabilities", return_value=capabilities), \
            patch.object(service, "_admission_assessment", side_effect=assessment), \
            patch.object(service, "_spawn_local_candidate", side_effect=AssertionError("reroute must not dispatch")):
        mission = create("native-reroute")
        row = service._mission_row(mission.id)
        assert offer(mission, datetime.fromisoformat(row["updated_at"]).timestamp()) is None
        with ThreadPoolExecutor(max_workers=2) as workers:
            offers = list(workers.map(lambda _: offer(mission), range(2)))
        decision = next(item for item in offers if item)
        assert sum(item is not None for item in offers) == 1
        episode = decision.payload["reroute_episode"]
        before = graph.mutation_token()
        for target, error in ((reading.graph, psycopg.errors.InsufficientPrivilege), (other, GraphError)):
            rejected(error, lambda: answer(target, decision, mission.id, "reroute", "fixture", expected_version=1, episode=episode))
        rejected(StorageError, lambda: answer(graph, decision, mission.id, "reroute", "fixture", expected_version=0, episode=episode))
        with patch("agentos.storage.graph.GraphStore.put_edge", side_effect=RuntimeError("answer edge unavailable")):
            rejected(RuntimeError, lambda: answer(graph, decision, mission.id, "reroute", "fixture", expected_version=1, episode=episode))
        assert graph.mutation_token() == before
        service.answer_decision(decision_id=decision.id, choice="keep_waiting", approver="fixture")
        assert offer(mission, datetime.now().timestamp()) is None
        decision = offer(mission, datetime.now().timestamp() + 11)
        assert decision and decision.id not in [item.id for item in offers if item]
        assert dict(graph.require(mission.id).payload) == dict(mission.payload)
        assert service._mission_row(mission.id)["state"] == "APPROVED"

        # The recorded owner answer survives an interrupted successor transaction.
        with patch("agentos.storage.engine_reroute.record_creation", side_effect=RuntimeError("creation unavailable")):
            rejected(RuntimeError, lambda: service.answer_decision(decision_id=decision.id, choice="reroute", approver="fixture"))
        assert len(graph.neighbors(decision.id, edge_type="answers", direction="in")) == 1
        assert not [node for node in graph.nodes_of_type("Mission") if node.provenance.get("reroute_decision") == decision.id]
        assert service._mission_row(mission.id)["state"] == "APPROVED"
        build = lambda body: service._reroute_artifacts(body, decision, "backup", "fixture")
        before = graph.mutation_token()
        rejected(StorageError, lambda: successor(graph, decision, mission.id, "backup", "different-owner", build))
        rejected(psycopg.errors.InsufficientPrivilege, lambda: successor(reading.graph, decision, mission.id, "backup", "fixture", build))
        assert graph.mutation_token() == before
        with ThreadPoolExecutor(max_workers=2) as workers:
            successors = list(workers.map(lambda _: successor(graph, decision, mission.id, "backup", "fixture", build), range(2)))
        assert successors[0].id == successors[1].id
        result = service.answer_decision(decision_id=decision.id, choice="reroute", approver="fixture")
        adopted = graph.require(result["mission_id"])
        assert adopted.id == successors[0].id and result["state"] == "APPROVED" and result["run_id"] is None
        assert adopted.payload["engine"] == "backup"
        for field in ("repository", "goal", "outcome", "included_scope", "excluded_scope", "writable_paths",
                      "limits", "verification_commands", "execution_role"):
            assert adopted.payload.get(field) == mission.payload.get(field), field
        assert mission_digest(dict(adopted.payload)) != mission_digest(dict(mission.payload))
        approval = graph.require(service._mission_row(adopted.id)["decision_id"])
        approvals = graph.neighbors(approval.id, edge_type="answers", direction="in")
        assert len(approvals) == 1 and approvals[0][1].payload["digest"] == adopted.digest
        assert service._mission_row(mission.id)["state"] == "CANCELLED"
        before = graph.mutation_token()
        assert service.answer_decision(decision_id=decision.id, choice="reroute")["mission_id"] == adopted.id
        assert graph.mutation_token() == before

        stale = create("native-reroute-stale")
        stale_offer = offer(stale)
        old_row = service._mission_row(stale.id)
        cursor = service._cursor(stale.id)
        service._observe(stale.id, "APPROVED", trigger="admission", cursor=cursor)
        before = graph.mutation_token()
        assert service._maybe_offer_engine_reroute(stale.id, dict(stale.payload), old_row,
            blocker=reason, capabilities=capabilities, now=datetime.now().timestamp() + 20) is None
        rejected(ServiceError, lambda: service.answer_decision(decision_id=stale_offer.id, choice="reroute"))
        assert graph.mutation_token() == before
        service._withdraw_engine_reroute_decisions(stale.id, reason="fixture health recovered")
        rejected(ServiceError, lambda: service.answer_decision(decision_id=stale_offer.id, choice="reroute"))

        # A malformed historical offer cannot authorize different source content.
        invalid = create("native-reroute-invalid-binding")
        valid_offer = offer(invalid)
        bad_offer = graph.put_node("Decision", {**dict(valid_offer.payload), "original_mission_digest": "wrong"}, {"creator": "fixture"})
        graph.put_edge(bad_offer.id, invalid.id, "decides")
        before = graph.mutation_token()
        rejected(StorageError, lambda: service.answer_decision(decision_id=bad_offer.id, choice="reroute"))
        assert graph.mutation_token() == before

        public = create("native-reroute-public-start")
        assert service.start_run(mission_id=public.id)["state"] == "APPROVED"
        assert not reroute_offers(public)
        with patch("agentos.service.time.time", return_value=datetime.now().timestamp() + 11):
            assert service.start_run(mission_id=public.id)["state"] == "APPROVED"
        [public_offer] = reroute_offers(public)
        recovered = copy.deepcopy(capabilities)
        recovered["stub"].update(state="available", canary={}, eligibility={"automatic_routing": True})
        with patch.object(service, "engine_capabilities", return_value=recovered), \
                patch.object(service, "_admission_assessment", side_effect=original_assessment):
            assert service.start_run(mission_id=public.id)["state"] == "APPROVED"
        withdrawal = graph.neighbors(public_offer.id, edge_type="answers", direction="in")
        assert len(withdrawal) == 1 and withdrawal[0][1].payload["choice"] == "withdrawn"
        assert service._mission_row(public.id)["run_id"] is None

        orphan = create("native-reroute-orphan")
        orphan_offer = offer(orphan)
        def answer_once():
            try:
                return answer(graph, orphan_offer, orphan.id, "reroute", "fixture", expected_version=1,
                              episode=orphan_offer.payload["reroute_episode"])
            except StorageError:
                return None
        with ThreadPoolExecutor(max_workers=2) as workers:
            assert sum(item is not None for item in workers.map(lambda _: answer_once(), range(2))) == 1
        orphan_payload, _ = service._reroute_artifacts(dict(orphan.payload), orphan_offer, "backup", "fixture")
        graph.put_node("Mission", orphan_payload,
                       {"reroute_decision": orphan_offer.id, "rerouted_from": orphan.id, "creator": "fixture"})
        before = graph.mutation_token()
        rejected(StorageError, lambda: service.answer_decision(decision_id=orphan_offer.id, choice="reroute"))
        assert service._mission_row(orphan.id)["state"] == "APPROVED" and graph.mutation_token() == before


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-reroute-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, private = scoped_identity(admin, "engine reroute proof")
        host = IdentityAdmin(admin).host(scope.workspace, "fixture")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            with mission_services(database, scope, reader, project, host, root) as (owner, reading):
                payload = exercise_approval(owner, reading, root, admin=admin)
                exercise_reroute(owner, reading, ProjectGraph(database, scope, private), payload)
        finally:
            database.close()
        blobs = BlobStore(root / "bodies")
        references = [{"sha256": path.name, "bytes": path.stat().st_size} for path in blobs.root.iterdir()]
        with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, references):
            pass
        assert not list(root.rglob("*.db"))
        return {"one_offer_and_successor_under_concurrency": True, "keep_waiting_preserves_original_binding": True,
                "reroute_reapproves_exact_successor_and_cancels_predecessor": True,
                "reader_scope_stale_episode_and_wrong_digest_refused": True,
                "interrupted_answer_and_successor_recover_without_duplicates": True,
                "public_start_offers_then_withdraws_on_health_recovery": True,
                "cold_restore": True, "production_connected": False, "providers_invoked": False}


if __name__ == "__main__":
    proof_cli(prove, __doc__)
