"""Disposable delivery intent, lease, uncertain-outcome and restart cases."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from functools import partial as bind
import time
from unittest.mock import patch

from agentos.storage import delivery_attempts as attempts
from agentos.storage import delivery_call
from agentos.storage import delivery_main_recovery as main
from agentos.storage.database import StorageError
from agentos.storage.delivery_recovery_cards import offer
from agentos.storage.recovery import fence_project
from agentos.workflow import WorkflowCommand
from tools.postgres_core_proof import rejected
from tools.postgres_delivery_main_cases import main_cases, quiet_main_cases


def attempt_cases(service, reader, partial, writer, draft, store):
    import psycopg

    graph = service.graph
    reserve_attempt = bind(attempts.reserve, expected_epoch=service.registry.epoch)
    repository = {"provider": "github", "provider_repository_id": "123", "repository": "fixture/repo"}
    record_inputs = bind(attempts.record_inputs, repository=repository)
    def fixture(label, mode="merge"):
        run, pr, record, _ = draft(label)
        review = graph.put_node("Review", {"approve": True, "head_commit": record.head_commit}, {"creator": "fixture"})
        graph.put_edge(run.id, review.id, "reviewed_by")
        card, _ = offer(graph, label, run.id, record, mode=mode, live={"state": "OPEN"})
        return run, pr, record, card
    def gate(run, pr, **extra):
        proof = graph.put_node("Receipt", {"effect": "prospective_merge_gate", "run": run.id,
            "disposition": "green", "base": "a" * 40, "candidate": pr.payload["head_commit"], **extra}, {"creator": "fixture"})
        graph.put_edge(proof.id, pr.id, "receipt_of")
        return proof
    def cancel(label):
        row = service._mission_row(label)
        return store.apply(graph.scope, graph.project, WorkflowCommand(mission_id=label, to_state="CANCELLED",
            trigger="cancel", expected_version=row["workflow_version"]), key=label + ":cancel")

    label = "attempt-reservation"
    run, pr, record, card = fixture(label)
    before = graph.mutation_token()
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reserve_attempt(reader.graph, card, label, approver="fixture"))
    rejected(StorageError, lambda: reserve_attempt(partial, card, label, approver="fixture"))
    append = attempts.append
    def interrupted(*args, **kwargs):
        append(*args, **kwargs)
        raise RuntimeError("fixture interrupted after intent journal")
    with patch.object(attempts, "append", new=interrupted):
        rejected(RuntimeError, lambda: reserve_attempt(graph, card, label, approver="fixture"))
    assert graph.mutation_token() == before and not graph.neighbors(card.id, edge_type="answers", direction="in")
    def reserve(_):
        try:
            return reserve_attempt(graph, card, label, approver="fixture")
        except StorageError as exc:
            return str(exc)
    with ThreadPoolExecutor(max_workers=2) as workers:
        claimed = list(workers.map(reserve, range(2)))
    busy = service.merge_delivered(label, delegated_by="fixture")
    assert busy["reason"] == "merge_in_progress" and busy["phase"] == "reserved" and busy["attempt_age_seconds"] >= 0, busy
    claims = [item for item in claimed if isinstance(item, dict)]
    assert len(claims) == 1, claimed
    claim = claims[0]
    old_claim = claim
    claim = delivery_call.renew(graph, claim, lease_seconds=3600)
    assert claim["version"] > old_claim["version"]
    rejected(StorageError, lambda: attempts.abort_unissued(graph, old_claim))
    assert len(graph.neighbors(card.id, edge_type="answers", direction="in")) == 1
    bad = gate(run, pr, disposition="red")
    inputs = record_inputs(graph, claim, {"base": "a" * 40, "candidate": record.head_commit})
    before = graph.mutation_token()
    rejected(StorageError, lambda: attempts.issue(graph, claim, bad, inputs))
    rejected(StorageError, lambda: cancel(label))
    assert graph.mutation_token() == before
    with patch.object(attempts, "append", new=interrupted):
        rejected(RuntimeError, lambda: service._record_observed_merge(run, pr, record, "c" * 40))
    assert graph.mutation_token() == before and service._receipt_for(run.id, "merge") is None
    proof = gate(run, pr)
    rejected(StorageError, lambda: attempts.issue(graph, claim, proof, inputs))
    commits = {"base": "a" * 40, "candidate": record.head_commit}
    before = graph.mutation_token()
    for identity in (None, {}, {**repository, "provider_repository_id": "999"},
                     {**repository, "provider_repository_id": 123}, {**repository, "repository": "fixture/other"},
                     {**repository, "provider": "other"}):
        rejected(StorageError, lambda: attempts.record_inputs(graph, claim, commits, repository=identity))
    assert graph.mutation_token() == before
    # Pre-binding observations and fabricated IDs cannot authorize a new call,
    # even when their base, reviewed head and creation order are otherwise right.
    for extra in ({}, {**repository, "provider_repository_id": "999"}):
        invalid = graph.put_node("Event", {"kind": "delivery.merge_inputs_observed", "run": run.id,
            "pr_id": pr.id, **commits, "read_only": True, **extra}, {"creator": "fixture"})
        graph.put_edge(run.id, invalid.id, "produced")
        before = graph.mutation_token()
        rejected(StorageError, lambda: attempts.issue(graph, claim, proof, invalid))
        assert graph.mutation_token() == before
    moved = record_inputs(graph, claim, {"base": "e" * 40, "candidate": record.head_commit})
    rejected(StorageError, lambda: attempts.issue(graph, claim, proof, moved))
    inputs = record_inputs(graph, claim, {"base": "a" * 40, "candidate": record.head_commit})
    forged = deepcopy(claim)
    forged["payload"]["token"] = "wrong"
    rejected(StorageError, lambda: attempts.issue(graph, forged, proof, inputs))
    def issue(_):
        try:
            return attempts.issue(graph, claim, proof, inputs)
        except StorageError as exc:
            return str(exc)
    with ThreadPoolExecutor(max_workers=2) as workers:
        issued = list(workers.map(issue, range(2)))
    assert sum(isinstance(item, dict) for item in issued) == 1, issued
    rejected(StorageError, lambda: attempts.abort_unissued(graph, claim))
    rejected(StorageError, lambda: delivery_call.renew(graph, claim, lease_seconds=3600))
    before = graph.mutation_token()
    rejected(StorageError, lambda: cancel(label))
    rejected(StorageError, lambda: attempts.reconcile_unissued(graph, label))
    assert graph.mutation_token() == before
    with patch.object(service, "remote_factory") as remote:
        remote.return_value.observe_pull_request.return_value = {
            "state": "MERGED", "head_commit": record.head_commit, "merge_commit": "c" * 40}
        assert service.observe_draft_ready(label)["merged"]
        assert [call[0] for call in remote.return_value.method_calls] == ["observe_pull_request"]
    assert service._mission_row(label)["state"] == "MERGED"
    with graph.transaction() as tx:
        assert attempts.latest(tx, label)["payload"]["phase"] == "merged"

    label = "attempt-never-issued"
    run, pr, record, card = fixture(label)
    claim = reserve_attempt(graph, card, label, approver="fixture")
    attempts.abort_unissued(graph, claim)
    cancel(label)
    assert service._mission_row(label)["state"] == "CANCELLED"

    label = "attempt-expired"
    run, pr, record, card = fixture(label)
    claim = reserve_attempt(graph, card, label, approver="fixture", lease_seconds=1)
    time.sleep(1.1)
    proof = gate(run, pr)
    before = graph.mutation_token()
    rejected(StorageError, lambda: attempts.issue(graph, claim, proof, inputs))
    rejected(StorageError, lambda: attempts.abort_unissued(graph, claim))
    rejected(StorageError, lambda: delivery_call.renew(graph, claim, lease_seconds=3600))
    rejected(StorageError, lambda: reserve_attempt(graph, card, label, approver="fixture"))
    rejected(StorageError, lambda: cancel(label))
    assert graph.mutation_token() == before

    def stopped_workers():
        # No fixture has a provider worker. Capture a new coordinator epoch
        # only after the existing recovery fence has committed.
        fence_project(graph.database, graph.scope, graph.project, reason="disposable fixture workers are stopped")
        with graph.transaction() as tx:
            current_epoch = attempts.epoch(tx)["epoch"]
        return bind(attempts.reserve, expected_epoch=current_epoch)

    reserve_attempt = stopped_workers()
    # The expired, never-issued attempt is abandoned by the next offer and
    # the Merge-once door is re-offered as a new card.
    reoffered, created = offer(graph, label, run.id, record, mode="merge", live={"state": "OPEN"})
    assert created and reoffered.id != card.id
    with graph.transaction() as tx:
        abandoned = attempts.latest(tx, label)["payload"]
    assert abandoned["phase"] == "aborted" and abandoned["abandoned"] == "lease_expired"
    assert offer(graph, label, run.id, record, mode="merge", live={"state": "OPEN"}) == (reoffered, False)
    rejected(StorageError, lambda: attempts.reconcile_unissued(graph, label))
    cancel(label)

    for label in ("attempt-open-after-fence", "attempt-wrong-merged-head", "attempt-closed-in-flight"):
        run, pr, record, card = fixture(label)
        claim = reserve_attempt(graph, card, label, approver="fixture")
        proof = gate(run, pr)
        inputs = record_inputs(graph, claim, {"base": "a" * 40, "candidate": record.head_commit})
        attempts.issue(graph, claim, proof, inputs)
        if label == "attempt-wrong-merged-head":
            wrong = graph.put_node("Receipt", {"effect": "merge", "run": run.id, "sha": "c" * 40,
                "url": record.url, "head_commit": "d" * 40}, {"creator": "fixture"})
            graph.put_edge(wrong.id, pr.id, "receipt_of")
            before = graph.mutation_token()
            rejected(StorageError, lambda: attempts.reconcile(graph, label, wrong))
            assert graph.mutation_token() == before
        live = {"state": "OPEN", "head_commit": record.head_commit, "merge_commit": None, "merged_at": None}
        service.delivery._record_pull_request_observation(run.id, record, live)
        old_open = graph.produced_events(run.id, kind="delivery.pull_request_observed")[-1]
        rejected(StorageError, lambda: attempts.reconcile_open(graph, label, old_open))
        before = graph.mutation_token()
        rejected(StorageError, lambda: service._record_closed_observation(run, pr, record))
        assert graph.mutation_token() == before and service._receipt_for(run.id, "pull_request_closed") is None
        previous_worker = reserve_attempt
        reserve_attempt = stopped_workers()
        rejected(StorageError, lambda: attempts.issue(graph, claim, proof, inputs))
        rejected(StorageError, lambda: previous_worker(graph, card, label, approver="fixture"))
        rejected(StorageError, lambda: attempts.reconcile_unissued(graph, label))
        rejected(StorageError, lambda: attempts.reconcile_open(graph, label, old_open))
        if label == "attempt-closed-in-flight":
            closed = service._record_closed_observation(run, pr, record)
            assert service._finalize_closed_pull_request(label, receipt=closed)
        else:
            for malformed in ({"head_commit": "d" * 40}, {"merge_commit": "c" * 40}, {"merged_at": "2026-09-09T00:00:00Z"}):
                service.delivery._record_pull_request_observation(run.id, record, {**live, **malformed})
                invalid_open = graph.produced_events(run.id, kind="delivery.pull_request_observed")[-1]
                before = graph.mutation_token()
                rejected(StorageError, lambda: attempts.reconcile_open(graph, label, invalid_open))
                assert graph.mutation_token() == before
            service.delivery._record_pull_request_observation(run.id, record, live)
            fresh_open = graph.produced_events(run.id, kind="delivery.pull_request_observed")[-1]
            assert fresh_open.id != old_open.id
            before = graph.mutation_token()
            rejected(StorageError, lambda: attempts.reconcile_open(writer, label, fresh_open))
            assert graph.mutation_token() == before
            attempts.reconcile_open(graph, label, fresh_open)
            cancel(label)
        assert service._mission_row(label)["state"] == "CANCELLED"

    reserve_attempt = main_cases(service, reader, fixture, gate, record_inputs, reserve_attempt, stopped_workers, cancel)

    # Without a new fence, a lease that expired QUIESCENT_AFTER_LEASE before a
    # fresh CLOSED receipt or OPEN read also proves the holder stopped; the
    # OPEN read itself settles it, with no owner reconcile_open call.
    # The window is shortened here; its recorded value is fifteen minutes.
    assert attempts.QUIESCENT_AFTER_LEASE == timedelta(minutes=15)
    quiet = timedelta(seconds=2)
    def refused(code, work):
        try:
            work()
        except StorageError as exc:
            assert str(exc) == code, (code, str(exc))
            return
        raise AssertionError(f"expected rejection: {code}")
    def wait_past(moment):
        time.sleep(max(0.0, (moment - datetime.now(timezone.utc)).total_seconds()))
    with patch.object(attempts, "QUIESCENT_AFTER_LEASE", quiet):
        for label in ("attempt-lease-open", "attempt-lease-closed", "attempt-lease-main", "attempt-lease-recover"):
            run, pr, record, card = fixture(label, mode="recover" if label == "attempt-lease-recover" else "merge")
            claim = reserve_attempt(graph, card, label, approver="fixture", lease_seconds=3)
            assert claim["payload"]["mode"] == ("recover" if label == "attempt-lease-recover" else "merge")
            proof = gate(run, pr, **({"prospective": "d" * 40} if label == "attempt-lease-main" else {}))
            inputs = record_inputs(graph, claim, {"base": "a" * 40, "candidate": record.head_commit})
            attempts.issue(graph, claim, proof, inputs)
            expiry = datetime.fromisoformat(claim["payload"]["lease_until"])
            unmerged = {"state": "OPEN", "head_commit": record.head_commit, "merge_commit": None, "merged_at": None}
            reads = []
            def read(live):
                service.delivery._record_pull_request_observation(run.id, record, live)
                return graph.produced_events(run.id, kind="delivery.pull_request_observed")[-1]
            def read_open():
                kind = "delivery.pull_request_observed"
                before = {event.id for event in graph.produced_events(run.id, kind=kind)}
                observed = read(unmerged)
                if len(reads) == 1:
                    assert observed.id == reads[-1], (observed.id, reads)
                else:
                    assert observed.id not in before, (observed.id, reads)
                reads.append(observed.id)
                return observed
            def observe_open():
                return attempts.reconcile_open(graph, label, read_open())
            def observe_closed():
                closed = service._record_closed_observation(run, pr, record)
                return service._finalize_closed_pull_request(label, receipt=closed)
            def unsettled(observed):
                # The read's own settlement left the attempt issued, and a
                # direct call records nothing either.
                with graph.transaction() as tx:
                    assert attempts.latest(tx, label)["payload"]["phase"] == "issued"
                before = graph.mutation_token()
                assert attempts.settle_quiet_open(graph, label, observed) is None
                assert graph.mutation_token() == before
            open_refusal = ("storage.delivery_outcome_unsettled" if label == "attempt-lease-recover"
                            else "storage.delivery_worker_quiescence_required")
            # A live lease, then one that expired less than the window ago.
            for moment in (None, expiry + timedelta(seconds=0.2)):
                if moment is not None:
                    wait_past(moment)
                refused(open_refusal, observe_open)
                unsettled(graph.require(reads[-1]))
                refused("storage.delivery_worker_quiescence_required", observe_closed)
                with graph.transaction() as tx:
                    assert attempts.latest(tx, label)["payload"]["phase"] == "issued"
                assert service._receipt_for(run.id, "pull_request_closed") is None
            wait_past(expiry + quiet + timedelta(seconds=0.2))
            if label == "attempt-lease-recover":
                # A recover-mode call is never settled by an OPEN read.
                refused("storage.delivery_outcome_unsettled", observe_open)
                unsettled(graph.require(reads[-1]))
                refused("storage.delivery_outcome_unsettled", observe_closed)
                merged = service._record_observed_merge(run, pr, record, "d" * 40)
                assert service._finalize_merged(label, receipt=merged)
                assert service._mission_row(label)["state"] == "MERGED"
                continue
            if label == "attempt-lease-main":
                # A moved main containing the prospective commit leaves the
                # call uncertain; only merge evidence can finalize MERGED.
                main_read = {"base": "e" * 40, "candidate": record.head_commit,
                             "prospective": "d" * 40, "prospective_in_main": True}
                main.record_observation(graph, label, main_read, repository=repository,
                                        expected_epoch=reserve_attempt.keywords["expected_epoch"])
                for observe in (observe_open, observe_closed):
                    refused("storage.delivery_main_reconciliation_required", observe)
                unsettled(graph.require(reads[-1]))
                merged = service._record_observed_merge(run, pr, record, "d" * 40)
                assert service._finalize_merged(label, receipt=merged)
                assert service._mission_row(label)["state"] == "MERGED"
                continue
            if label == "attempt-lease-open":
                # Past the window, a MERGED or CLOSED read, another head, or a
                # set merge_commit or merged_at keeps the attempt issued.
                for live in ({**unmerged, "state": "MERGED"}, {**unmerged, "state": "CLOSED"},
                             {**unmerged, "head_commit": "d" * 40}, {**unmerged, "merge_commit": "c" * 40},
                             {**unmerged, "merged_at": "2026-09-09T00:00:00Z"}):
                    unsettled(read(live))
                # Another mission cannot reserve while the attempt is issued.
                next_label = "attempt-lease-open-next"
                _, _, _, next_card = fixture(next_label)
                refused("storage.delivery_repository_held",
                        lambda: reserve_attempt(graph, next_card, next_label, approver="fixture"))
                def no_owner_call(*args, **kwargs):
                    raise AssertionError("reconcile_open called")
                with patch.object(attempts, "reconcile_open", new=no_owner_call):
                    opened = read_open()
                assert (opened.payload["pull_request_state"] == "OPEN"
                        and opened.payload["observed_head"] == claim["payload"]["reviewed_head"]
                        and opened.payload["merge_commit"] is None and opened.payload["merged_at"] is None)
                def recorded():
                    with graph.transaction() as tx:
                        return [row for row in attempts.history(tx, label)
                                if row["attempt_id"] == claim["payload"]["attempt_id"]]
                settled = recorded()[-1]
                assert (settled["phase"] == "aborted" and settled["observation_id"] == opened.id
                        and settled["abandoned"] == attempts.QUIET_OPEN == "quiet_open_unmerged"), settled
                # A repeat read reuses the observation and records nothing more.
                assert read(unmerged).id == opened.id
                assert attempts.settle_quiet_open(graph, label, opened) is None
                assert [row["phase"] for row in recorded()].count("aborted") == 1
                refused("storage.delivery_issued_proof_required",
                        lambda: attempts.reconcile_open(graph, label, opened))
                next_claim = reserve_attempt(graph, next_card, next_label, approver="fixture")
                attempts.abort_unissued(graph, next_claim)
                cancel(label)
            else:
                assert observe_closed()
                with graph.transaction() as tx:
                    assert attempts.latest(tx, label)["payload"]["phase"] == "closed"
            assert service._mission_row(label)["state"] == "CANCELLED"
        quiet_main_cases(service, fixture, gate, record_inputs, reserve_attempt, refused, wait_past, quiet)

    # Competing missions in one repository get one reservation, even if they
    # enter through different connections. The loser keeps its card open.
    fixtures = [(label, *fixture(label)) for label in ("attempt-repository-one", "attempt-repository-two")]
    def competing(item):
        label, run, pr, record, card = item
        try:
            return item, reserve_attempt(graph, card, label, approver="fixture")
        except StorageError as exc:
            return item, str(exc)
    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(competing, fixtures))
    winner = [(item, result) for item, result in outcomes if isinstance(result, dict)]
    loser = [(item, result) for item, result in outcomes if isinstance(result, str)]
    assert len(winner) == len(loser) == 1, outcomes
    assert loser[0][1] == "storage.delivery_repository_held"
    assert not graph.neighbors(loser[0][0][-1].id, edge_type="answers", direction="in")
    attempts.abort_unissued(graph, winner[0][1])
    item = loser[0][0]
    claim = reserve_attempt(graph, item[-1], item[0], approver="fixture")
    attempts.abort_unissued(graph, claim)

    label = "attempt-restored-pending"
    run, pr, record, card = fixture(label)
    claim = reserve_attempt(graph, card, label, approver="fixture")
    proof = gate(run, pr)
    inputs = record_inputs(graph, claim, {"base": "a" * 40, "candidate": record.head_commit})
    attempts.issue(graph, claim, proof, inputs)


def head_upgrade(admin, workspace, blobs):
    """Rebuild v20's derived heads atomically, retaining later schema domains."""
    from agentos.storage import recovery, schema, delivery_attempt_schema

    expected = recovery.verify(admin, workspace, blobs)["delivery_attempts"]
    assert expected["equal"] and expected["unsettled"] == 1
    versions = admin.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall()
    # This is a focused migration/backfill proof, not a fabricated old schema.
    # Later domains remain intact while the derived v20 table is rebuilt.
    with admin.transaction():
        admin.execute("DROP TABLE agentos.delivery_attempt_heads")
        admin.execute("DELETE FROM agentos.schema_versions WHERE version=20")
    install_heads = delivery_attempt_schema.install
    def rebuild(*, interrupt=False):
        with admin.transaction():
            install_heads(admin, "aos_runtime")
            if interrupt:
                raise RuntimeError("fixture upgrade interrupted after backfill")
    rejected(RuntimeError, lambda: rebuild(interrupt=True))
    assert admin.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall() == [row for row in versions if row[0] != 20]
    assert admin.execute("SELECT to_regclass('agentos.delivery_attempt_heads')").fetchone()[0] is None
    rebuild()
    assert admin.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall() == versions
    schema.install(admin, runtime_role="aos_runtime")
    assert recovery.verify(admin, workspace, blobs)["delivery_attempts"] == expected
    admin.execute("UPDATE agentos.delivery_attempt_heads SET phase='aborted' WHERE workspace_id=%s AND mission_id='attempt-restored-pending'", (workspace,))
    drift = recovery.verify(admin, workspace, blobs)
    assert not drift["healthy"] and drift["delivery_attempts"]["differences"] == ["attempt-restored-pending"]
    admin.execute("UPDATE agentos.delivery_attempt_heads SET phase='issued' WHERE workspace_id=%s AND mission_id='attempt-restored-pending'", (workspace,))
    assert recovery.verify(admin, workspace, blobs)["delivery_attempts"] == expected
