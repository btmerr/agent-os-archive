"""A lagging OPEN/CLOSED pull request cannot erase an uncertain main push."""

from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from agentos.storage import delivery_attempts as attempts, delivery_main_recovery as main, delivery_polling
from agentos.storage.database import StorageError
from agentos.storage.graph import GraphStore
from tools.postgres_core_proof import rejected


def main_cases(service, reader, fixture, gate, record_inputs, reserve, stopped_workers, cancel):
    import psycopg

    graph = service.graph
    repository = {"provider": "github", "provider_repository_id": "123", "repository": "fixture/repo"}
    for ending in ("open", "closed", "merged"):
        label = "attempt-main-" + ending
        run, pr, record, card = fixture(label)
        claim = reserve(graph, card, label, approver="fixture")
        proof = gate(run, pr, prospective="d" * 40)
        inputs = record_inputs(graph, claim, {"base": "a" * 40, "candidate": record.head_commit})
        attempts.issue(graph, claim, proof, inputs)
        old_epoch = reserve.keywords["expected_epoch"]
        observed_inputs = {"base": "a" * 40, "candidate": record.head_commit,
                           "prospective": "d" * 40, "prospective_in_main": False}
        main.record_observation(graph, label, observed_inputs,
                                repository=repository, expected_epoch=old_epoch)
        reserve = stopped_workers()
        current_epoch = reserve.keywords["expected_epoch"]
        service.delivery._record_pull_request_observation(run.id, record,
            {"state": "OPEN", "head_commit": record.head_commit, "merge_commit": None, "merged_at": None})
        opened = graph.produced_events(run.id, kind="delivery.pull_request_observed")[-1]
        def assert_held():
            before = graph.mutation_token()
            rejected(StorageError, lambda: attempts.reconcile_open(graph, label, opened))
            rejected(StorageError, lambda: service._record_closed_observation(run, pr, record))
            rejected(StorageError, lambda: cancel(label))
            assert graph.mutation_token() == before
            assert service._receipt_for(run.id, "pull_request_closed") is None
            with graph.transaction() as tx:
                assert attempts.latest(tx, label)["payload"]["phase"] == "issued"
        assert_held()
        before = graph.mutation_token()
        rejected(StorageError, lambda: main.record_observation(graph, label, observed_inputs,
            repository=repository, expected_epoch=old_epoch))
        rejected(StorageError, lambda: main.record_observation(graph, label, observed_inputs,
            repository={**repository, "provider_repository_id": "999"}, expected_epoch=current_epoch))
        rejected(StorageError, lambda: main.record_observation(graph, label, {**observed_inputs, "candidate": "e" * 40},
            repository=repository, expected_epoch=current_epoch))
        for invalid in ({**observed_inputs, "prospective": "e" * 40},
                        {**observed_inputs, "base": "invalid"},
                        {**observed_inputs, "prospective_in_main": 0},
                        {key: value for key, value in observed_inputs.items() if key != "prospective"}):
            rejected(StorageError, lambda: main.record_observation(graph, label, invalid,
                repository=repository, expected_epoch=current_epoch))
        rejected(psycopg.errors.InsufficientPrivilege, lambda: main.record_observation(reader.graph, label, observed_inputs,
            repository=repository, expected_epoch=current_epoch))
        assert graph.mutation_token() == before
        # A moved main containing the prospective commit cannot disprove the call.
        for head in ("d" * 40, "e" * 40):
            evidence = main.record_observation(graph, label,
                                    {**observed_inputs, "base": head, "prospective_in_main": True},
                                    repository=repository, expected_epoch=current_epoch)
            assert_held()
        # Legacy/malformed moved-main evidence lacks the necessary fact.
        for fields in ({"prospective_in_main": None}, {"prospective": "f" * 40}):
            payload = {**evidence.payload, **fields}
            if fields.get("prospective_in_main", False) is None:
                del payload["prospective_in_main"]
            invalid = graph.put_node("Event", payload, {"creator": "fixture"})
            graph.put_edge(run.id, invalid.id, "produced")
            assert_held()
        if ending == "merged":
            merged = service._record_observed_merge(run, pr, record, "d" * 40)
            assert service._finalize_merged(label, receipt=merged)
            assert service._mission_row(label)["state"] == "MERGED"
            continue
        before = graph.mutation_token()
        original = GraphStore.put_edge
        def interrupted(tx, src, dst, kind, **options):
            original(tx, src, dst, kind, **options)
            raise RuntimeError("fixture main observation edge interrupted")
        with patch.object(GraphStore, "put_edge", new=interrupted):
            rejected(RuntimeError, lambda: main.record_observation(graph, label, observed_inputs,
                repository=repository, expected_epoch=current_epoch))
        assert graph.mutation_token() == before
        assert_held()
        main.record_observation(graph, label, observed_inputs, repository=repository, expected_epoch=current_epoch)
        if ending == "open":
            attempts.reconcile_open(graph, label, opened)
            cancel(label)
        else:
            closed = service._record_closed_observation(run, pr, record)
            assert service._finalize_closed_pull_request(label, receipt=closed)
        assert service._mission_row(label)["state"] == "CANCELLED"
    return reserve


def quiet_main_cases(service, fixture, gate, record_inputs, reserve, refused, wait_past, quiet):
    """Without a fence, a CLOSED poll reads main itself once the lease is long expired."""
    graph = service.graph
    repository = {"provider": "github", "provider_repository_id": "123", "repository": "fixture/repo"}
    label = "attempt-quiet-main"
    run, pr, record, card = fixture(label)
    claim = reserve(graph, card, label, approver="fixture", lease_seconds=3)
    attempts.issue(graph, claim, gate(run, pr, prospective="d" * 40),
                   record_inputs(graph, claim, {"base": "a" * 40, "candidate": record.head_commit}))
    expiry = datetime.fromisoformat(claim["payload"]["lease_until"])
    def observed():
        return graph.produced_events(run.id, kind="delivery.main_recovery_observed")
    def poll(base, code=None, failing=None, *, contained=True, head=None, quiet_read=True):
        # Pacing is reset so every poll reaches the CLOSED branch.
        with (patch.object(service, "remote_factory") as factory,
              patch.object(service.registry, "epoch", reserve.keywords["expected_epoch"]),
              patch.object(delivery_polling, "database_epoch", return_value=0)):
            remote = factory.return_value
            remote.observe_pull_request.return_value = {"state": "CLOSED", "head_commit": head or record.head_commit}
            remote.resolve_merge_inputs.return_value = {"base": base, "candidate": record.head_commit}
            remote.observe_main_contains_commit.return_value = contained
            remote.observe_repository_identity.return_value = repository
            if failing:
                getattr(remote, failing).side_effect = RuntimeError("fixture main read failed")
            if code is None:
                result = service.observe_draft_ready(label)
            else:
                refused(code, lambda: service.observe_draft_ready(label))
            if not quiet_read:
                remote.resolve_merge_inputs.assert_not_called()
                remote.observe_main_contains_commit.assert_not_called()
            if code is None:
                return result
        with graph.transaction() as tx:
            assert attempts.latest(tx, label)["payload"]["phase"] == "issued"
        assert service._receipt_for(run.id, "pull_request_closed") is None
    # A live lease, then one that expired less than the window ago: main is
    # never read and nothing is recorded.
    for moment in (None, expiry + timedelta(seconds=0.2)):
        if moment is not None:
            wait_past(moment)
        poll("e" * 40, "storage.delivery_worker_quiescence_required", contained=False, quiet_read=False)
        assert not observed()
    wait_past(expiry + quiet + timedelta(seconds=0.2))
    for failing in ("resolve_merge_inputs", "observe_main_contains_commit", "observe_repository_identity"):
        poll("a" * 40, "storage.delivery_main_reconciliation_required", failing)
        assert not observed()
    for non_bool in (None, 0, 1, "false"):
        poll("e" * 40, "storage.delivery_main_reconciliation_required", contained=non_bool)
        assert not observed()
    # Main containing the commit holds; repeating the same facts adds no Event.
    for count, head in enumerate(("d" * 40, "e" * 40), start=1):
        for _ in range(2):
            poll(head, "storage.delivery_main_reconciliation_required")
            assert len(observed()) == count and observed()[-1].payload["base"] == head
            assert observed()[-1].payload["prospective"] == "d" * 40
            assert observed()[-1].payload["prospective_in_main"] is True
    mismatch = poll("e" * 40, contained=False, head="f" * 40, quiet_read=False)
    assert mismatch["reason"] == "closure_head_mismatch", mismatch
    with graph.transaction() as tx:
        assert attempts.latest(tx, label)["payload"]["phase"] == "issued"
    assert len(observed()) == 2 and service._receipt_for(run.id, "pull_request_closed") is None
    # A moved main without the prospective commit settles on this CLOSED poll.
    settled = poll("e" * 40, contained=False)
    assert settled["reason"] == "observed_closed" and settled["finalized"], settled
    assert len(observed()) == 3 and observed()[-1].payload["base"] == "e" * 40
    assert observed()[-1].payload["prospective"] == "d" * 40
    assert observed()[-1].payload["prospective_in_main"] is False
    assert observed()[-1].payload["epoch"] == reserve.keywords["expected_epoch"]
    with graph.transaction() as tx:
        assert attempts.latest(tx, label)["payload"]["phase"] == "closed"
    before = graph.mutation_token()
    closed = service._record_closed_observation(run, pr, record)
    assert closed.id == settled["receipt_id"]
    assert not service._finalize_closed_pull_request(label, receipt=closed)
    assert graph.mutation_token() == before
    with graph.transaction() as tx:
        assert sum(row["phase"] == "closed" for row in attempts.history(tx, label)) == 1
    assert service._mission_row(label)["state"] == "CANCELLED"
    label = "attempt-quiet-main-next"
    run, pr, record, card = fixture(label)
    attempts.abort_unissued(graph, reserve(graph, card, label, approver="fixture"))
    quiet_open_main_cases(service, fixture, gate, record_inputs, reserve, wait_past, quiet)


def quiet_open_main_cases(service, fixture, gate, record_inputs, reserve, wait_past, quiet):
    """An OPEN service poll gathers main evidence before settling a quiet call."""
    graph = service.graph
    label = "attempt-quiet-open-main"
    run, pr, record, card = fixture(label)
    claim = reserve(graph, card, label, approver="fixture", lease_seconds=3)
    commits = {"base": "a" * 40, "candidate": record.head_commit}
    attempts.issue(graph, claim, gate(run, pr, prospective="d" * 40), record_inputs(graph, claim, commits))
    expiry = datetime.fromisoformat(claim["payload"]["lease_until"])
    def evidence():
        return graph.produced_events(run.id, kind="delivery.main_recovery_observed")
    def history():
        with graph.transaction() as tx:
            return [row for row in attempts.history(tx, label) if row["attempt_id"] == claim["payload"]["attempt_id"]]
    def poll(*, contained=False, head=None, busy=False, reads=True, evidence_count=0, failing=False):
        merge_lock = Mock()
        merge_lock.acquire.return_value = not busy
        def under_lock(value):
            merge_lock.acquire.assert_called_once_with(blocking=False)
            merge_lock.release.assert_not_called()
            return value
        original = service.delivery._record_pull_request_observation
        def record_after_main(*args):
            if busy:
                merge_lock.release.assert_not_called()
            else:
                merge_lock.release.assert_called_once_with()
            assert len(evidence()) == evidence_count
            return original(*args)
        with (patch.object(service, "remote_factory") as factory,
              patch.object(service, "_repo_merge_lock", return_value=merge_lock) as repository_lock,
              patch.object(service.registry, "epoch", reserve.keywords["expected_epoch"]),
              patch.object(delivery_polling, "database_epoch", return_value=0),
              patch.object(service.delivery, "_record_pull_request_observation", side_effect=record_after_main) as observed):
            remote = factory.return_value
            remote.observe_pull_request.return_value = {"state": "OPEN", "head_commit": head or record.head_commit,
                                                       "merge_commit": None, "merged_at": None}
            remote.resolve_merge_inputs.side_effect = lambda _: under_lock({**commits, "base": "e" * 40})
            remote.observe_main_contains_commit.side_effect = lambda *args: under_lock(contained)
            remote.observe_repository_identity.side_effect = lambda _: under_lock({
                "provider": "github", "provider_repository_id": "123", "repository": "fixture/repo"})
            if failing:
                remote.resolve_merge_inputs.side_effect = RuntimeError("fixture OPEN main read failed")
            result = service.observe_draft_ready(label, settlement_only=True)
            assert result["observed"], result
            repository_lock.assert_called_once_with(graph.require(label).payload.get("repository") or {})
            merge_lock.acquire.assert_called_once_with(blocking=False)
            observed.assert_called_once_with(run.id, record, remote.observe_pull_request.return_value)
            if reads:
                remote.resolve_merge_inputs.assert_called_once_with(record)
                if not failing:
                    remote.observe_main_contains_commit.assert_called_once_with(record, "e" * 40, "d" * 40)
                    remote.observe_repository_identity.assert_called_once_with(record)
            else:
                for method in (remote.resolve_merge_inputs, remote.observe_main_contains_commit,
                               remote.observe_repository_identity):
                    method.assert_not_called()
    # Neither a live lease nor a recently expired lease permits a main read.
    for moment in (None, expiry + timedelta(seconds=0.2)):
        if moment is not None:
            wait_past(moment)
        poll(reads=False)
        assert history()[-1]["phase"] == "issued" and not evidence()
    wait_past(expiry + quiet + timedelta(seconds=0.2))
    poll(busy=True, reads=False)
    assert history()[-1]["phase"] == "issued" and not evidence()
    poll(failing=True)
    assert history()[-1]["phase"] == "issued" and not evidence()
    poll(contained=True, evidence_count=1)
    assert history()[-1]["phase"] == "issued"
    poll(head="f" * 40, evidence_count=2)
    assert history()[-1]["phase"] == "issued"
    poll(evidence_count=2)
    opened = graph.produced_events(run.id, kind="delivery.pull_request_observed")[-1]
    settled = history()[-1]
    assert (settled["phase"] == "aborted" and settled["abandoned"] == "quiet_open_unmerged"
            and settled["observation_id"] == opened.id), settled
    assert evidence()[-1].payload["base"] == "e" * 40
    assert evidence()[-1].payload["prospective_in_main"] is False
    assert evidence()[-1].payload["epoch"] == reserve.keywords["expected_epoch"]
    poll(reads=False, evidence_count=2)
    assert sum(row["phase"] == "aborted" for row in history()) == 1
