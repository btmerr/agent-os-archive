"""Public native start_run with real disposable supervisors and no providers."""

import copy
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sys
from threading import Event
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.runner.adapter import PreparedRun
from agentos.runner.remote import RemoteHost
from agentos.service import MissionService, ServiceError
from agentos.storage.database import Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.recovery import fence_project
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand, WorkflowError
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import bound_approval


class FixtureEngine:
    engine_id = "stub"

    def __init__(self, release):
        self.release = release

    def prepare_run(self, context):
        script = ("from pathlib import Path\nimport sys,time\n"
                  "while not Path(sys.argv[1]).exists(): time.sleep(0.02)\n"
                  "print('AGENTOS-NO-CHANGES: fixture base satisfies the request')\n")
        return PreparedRun((sys.executable, "-B", "-c", script, str(self.release)),
                           {"PATH": "/usr/bin:/bin"}, stdin_mode="devnull")


def exercise_launch(admin, database, scope, reader, host, root, payload):
    import psycopg
    from tests.support import git

    catalog = IdentityAdmin(admin)
    project = catalog.project(scope.workspace, "public local dispatch")
    catalog.membership(scope.workspace, project, scope.principal, "owner")
    catalog.membership(scope.workspace, project, reader, "reader")
    repository = root / "launch-repository"
    git(root, "clone", "--no-hardlinks", payload["repository"]["root"], str(repository))
    catalog.bind_checkout(scope.workspace, host, str(repository.resolve()), project)
    graph = ProjectGraph(database, scope, project)
    state = root / "launch-state"
    state.mkdir()
    release = root / "public-launch.release"
    engine = FixtureEngine(release)
    services, handles = [], []
    def service_for(target=graph):
        instance = MissionService(target, state_root=state, engines={"stub": engine}, oracle_transports={},
            engine_slots={"stub": 1}, repo_slots={"default": 1},
            persistence=PostgresServicePersistence(target, host=host, notification_channels=[]),
            local_platform=RemoteHost("local", "", "", (), os="linux", architecture="x86_64", version="1"))
        services.append(instance)
        return instance
    service, rival = service_for(), service_for()
    reading = service_for(ProjectGraph(database, Scope(scope.workspace, reader), project))
    workflow = WorkflowStore(database)
    def mission(label, **changes):
        body = copy.deepcopy(payload)
        body["repository"]["root"] = str(repository.resolve())
        body.update(engine="stub", execution_effort=None,
                    verification_commands=[["/usr/bin/true"]], **changes)
        workflow.create(scope, project, mission_id=label, goal=body["goal"], key=label, mission_payload=body,
                        decision_id=bound_approval(graph, body))
        workflow.apply(scope, project, WorkflowCommand(mission_id=label, to_state="APPROVED", trigger="approve",
                       expected_version=0), key=f"approve:{label}")
        return label
    first, second = mission("public-launch-one"), mission("public-launch-two")
    try:
        with patch.object(reading.executor, "launch", side_effect=AssertionError("reader launch")) as denied:
            rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.start_run(mission_id=first))
            denied.assert_not_called()
        preparing, proceed = Event(), Event()
        real_prepare = engine.prepare_run
        def prepare(context):
            preparing.set()
            assert proceed.wait(10), "fixture dispatch was not released"
            return real_prepare(context)
        with patch.object(engine, "prepare_run", side_effect=prepare), ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(service.start_run, mission_id=first)
            try:
                assert preparing.wait(10)
                assert rival.start_run(mission_id=first)["state"] == "APPROVED"
                assert service._cursor(first).version == 1
                waiting = rival.start_run(mission_id=second)
                assert waiting["state"] == "APPROVED" and waiting["admission"]["status"] == "queued"
            finally:
                proceed.set()
            started = pending.result(timeout=30)
        assert started["state"] == "RUNNING", started
        run_id = service._mission_row(first)["run_id"]
        handle = service.registry.get(run_id)
        handles.append(handle)
        run = graph.require(run_id)
        assert run.payload["prompt_ref"] and run.payload["admission_assessment_fingerprint"]
        assert run.payload["placement"] == {"host_id": str(host), "host": "fixture",
                                            "checkout_root": str(repository.resolve())}
        assert handle.outcome() is None
        assert len(graph.neighbors(first, edge_type="executed_as")) == 1
        rejected(ServiceError, lambda: rival.start_run(mission_id=first))
        assert service.cancel(first)["state"] == "CANCELLED"
        assert handle.wait(timeout_seconds=10)["status"] == "cancelled"
        # Cancellation's durable effect can already have dispatched the next
        # mission; an explicit start is needed only if that effect is pending.
        if rival._mission_row(second)["state"] == "APPROVED":
            rival.start_run(mission_id=second)
        assert rival._mission_row(second)["state"] == "RUNNING"
        second_handle = rival.registry.get(rival._mission_row(second)["run_id"])
        handles.append(second_handle)
        release.touch()
        assert second_handle.wait(timeout_seconds=10)["status"] == "succeeded"
        assert rival.poll(mission_id=second)["state"] == "ALREADY_SATISFIED"
        release.unlink()

        cohort = mission("public-launch-cohort", best_of_n=True)
        assert "cohort" in service.start_run(mission_id=cohort)["admission"]["reason"]
        remote = mission("public-launch-remote")
        hosts_file = state / "hosts.json"
        hosts_file.write_text("{")
        assert "registry invalid" in service.start_run(mission_id=remote)["admission"]["reason"]
        hosts_file.write_text(json.dumps([{"name": "fixture", "destination": "fixture.invalid",
            "repository_path": "/fixture", "engines": ["stub"], "os": "linux", "architecture": "x86_64",
            "version": "1", "capabilities": []}]))
        with patch.object(service, 'remote_factory', side_effect=AssertionError('native remote launch')):
            assert service.start_run(mission_id=remote)['state'] == 'RUNNING'
        handle = service.registry.get(service._mission_row(remote)['run_id'])
        handles.append(handle)
        assert service.cancel(remote)['state'] == 'CANCELLED'
        assert handle.wait(timeout_seconds=10)['status'] == 'cancelled'
        hosts_file.unlink()
        platform = mission('public-launch-platform', platform_requirement={
            'os': 'darwin', 'architecture': 'arm64', 'minimum_version': None, 'capabilities': ['simctl']})
        assert 'no host advertises' in service.start_run(mission_id=platform)['admission']['reason']
        exercise_remote_placement(service, catalog, scope, project, root, state, payload, mission)

        cancelled = mission("public-launch-cancel-before-spawn", writable_paths=["cancel-fixture.txt"])
        def cancel_in_prepare(context):
            rival.cancel(cancelled)
            return real_prepare(context)
        with patch.object(engine, "prepare_run", side_effect=cancel_in_prepare), patch.object(
                service.executor, "launch", side_effect=AssertionError("cancelled dispatcher spawned")) as denied:
            rejected((StorageError, WorkflowError), lambda: service.start_run(mission_id=cancelled))
            denied.assert_not_called()
        assert service._mission_row(cancelled)["state"] == "CANCELLED"

        # A consumed dispatch right whose launch never recorded a Run or a process
        # is released by the dispatch sweep that the cancellation effect runs
        # (2026-10-23 f7c2b291): cancelled before spawn, and cancelled after a
        # spawn the service itself stopped. Only a lost launch response keeps its
        # slot (RECOVERY_REQUIRED, outcome unknown). Give the cases their own
        # slots, then prove the one retained claim still blocks another launch.
        for instance in (service, rival):
            instance.engine_slots, instance.repo_slots = {"stub": 3}, {"default": 3}
        after_spawn = mission("public-launch-cancel-after-spawn", writable_paths=["after-spawn.txt"])
        original_launch = service.executor.launch
        def cancel_after_spawn(**kwargs):
            handle = original_launch(**kwargs)
            handles.append(handle)
            rival.cancel(after_spawn)
            return handle
        with patch.object(service.executor, "launch", side_effect=cancel_after_spawn):
            rejected((StorageError, WorkflowError), lambda: service.start_run(mission_id=after_spawn))
        assert service._mission_row(after_spawn)["state"] == "CANCELLED"
        assert handles[-1].wait(timeout_seconds=10)["status"] == "cancelled"
        assert not graph.neighbors(after_spawn, edge_type="executed_as")
        exercise_policy_change(service, engine, real_prepare, mission, handles)
        broken = mission("public-launch-unknown-outcome")
        def interrupted(**kwargs):
            handles.append(original_launch(**kwargs))
            raise RuntimeError("fixture lost launch response")
        with patch.object(service.executor, "launch", side_effect=interrupted):
            rejected(RuntimeError, lambda: service.start_run(mission_id=broken))
        assert service._mission_row(broken)["state"] == "RECOVERY_REQUIRED"
        assert handles[-1].outcome() is None
        rejected(ServiceError, lambda: rival.start_run(mission_id=broken))
        from agentos.storage.capacity import occupants
        with graph.database.transaction(graph.scope) as conn:
            claims = {row["mission_id"]: row["status"] for row in conn.execute(
                "SELECT mission_id,status FROM capacity_claims WHERE mission_id = ANY(%s)", ([cancelled, after_spawn, broken],))}
            occupying = {row["mission_id"] for row in occupants(conn, graph.scope)}
        assert claims == {cancelled: "released", after_spawn: "released", broken: "reconciliation_required"}, claims
        assert broken in occupying and not {cancelled, after_spawn} & occupying, occupying
        for instance in (service, rival):
            instance.engine_slots = {"stub": len(occupying)}
        blocked = mission("public-launch-behind-unknown")
        assert service.start_run(mission_id=blocked)["admission"]["status"] == "queued"
        fence_project(database, scope, project, reason="fixture restore")
        with patch.object(service.executor, "launch", side_effect=AssertionError("old worker spawned")) as denied:
            rejected(StorageError, lambda: service.start_run(mission_id=blocked))
            denied.assert_not_called()
    finally:
        release.touch()
        for handle in handles:
            handle.wait(timeout_seconds=35)
        for instance in services:
            assert instance.notifier.close() == []


def exercise_policy_change(service, engine, real_prepare, mission, handles):
    """A change during launch stops it only when it touches this launch; a stop before spawn re-queues."""
    from agentos.storage.capacity import occupants

    graph, original_launch = service.graph, service.executor.launch
    saved = (dict(service.engine_slots), dict(service.repo_slots), service.disabled_engines)

    def restore():
        service.engine_slots.clear(), service.engine_slots.update(saved[0])
        service.repo_slots.clear(), service.repo_slots.update(saved[1])
        service.disabled_engines = saved[2]

    def statuses(table, label):
        with graph.database.transaction(graph.scope) as conn:
            return [row["status"] for row in conn.execute(f"SELECT status FROM {table} WHERE mission_id=%s", (label,))]

    def changing(change):
        def prepare(context):
            change()
            return real_prepare(context)
        return patch.object(engine, "prepare_run", side_effect=prepare)

    def running(label, change=lambda: None):
        with changing(change):
            shown = service.start_run(mission_id=label)
        assert shown["state"] == "RUNNING", shown
        handles.append(service.registry.get(service._mission_row(label)["run_id"]))

    def requeued(label, change, reason):
        with changing(change), patch.object(service.executor, "launch",
                                            side_effect=AssertionError("stopped launch spawned")) as denied:
            shown = service.start_run(mission_id=label)
            denied.assert_not_called()
        restore()
        assert shown["state"] == "APPROVED" and reason in shown["blocked_reason"], shown
        assert shown["admission"]["status"] == "queued", shown["admission"]
        assert statuses("capacity_claims", label) == ["released"] and statuses("launch_reservations", label) == ["aborted"]
        assert service._mission_row(label)["run_id"] is None and not graph.neighbors(label, edge_type="executed_as")

    # An unrelated change moves the old whole-policy digest but not this launch's decision.
    before = service._admission_controller()._policy_digest()
    unrelated = mission("policy-unrelated", writable_paths=["policy-unrelated.txt"])
    running(unrelated, lambda: (service.engine_slots.update(unrelated_engine=7),
                                service.repo_slots.update({"unrelated-repository": 1})))
    assert service._admission_controller()._policy_digest() != before
    assert service.cancel(unrelated)["state"] == "CANCELLED"
    restore()

    disabled = mission("policy-engine-disabled", writable_paths=["policy-disabled.txt"])
    requeued(disabled, lambda: setattr(service, "disabled_engines", frozenset({"stub"})), "disabled or unavailable")
    running(disabled)
    assert service.cancel(disabled)["state"] == "CANCELLED"

    # A running holder makes engine occupancy at least one for the cap cases.
    holder = mission("policy-holder", writable_paths=["policy-holder.txt"])
    running(holder)
    host = service._native_reconcile.__self__.capacity_store.host
    with graph.database.transaction(graph.scope) as conn:
        held = sum(row["engine_id"] == "stub" and row["host_id"] == host for row in occupants(conn, graph.scope))
    assert held >= 1
    initial = saved
    service.engine_slots["stub"], service.repo_slots["default"] = held + 2, held + 4
    saved = (dict(service.engine_slots), dict(service.repo_slots), service.disabled_engines)
    fits = mission("policy-cap-lowered-fits", writable_paths=["policy-fits.txt"])
    running(fits, lambda: service.engine_slots.update(stub=held + 1))
    assert service.cancel(fits)["state"] == "CANCELLED"
    restore()
    full = mission("policy-cap-below-use", writable_paths=["policy-full.txt"])
    requeued(full, lambda: service.engine_slots.update(stub=held), "storage.capacity_engine_full")
    assert service.cancel(full)["state"] == "CANCELLED" and service.cancel(holder)["state"] == "CANCELLED"

    # After an external start a change cannot re-queue: the started child is
    # cancelled and the claim keeps its uncertain occupancy.
    after_start = mission("policy-after-start", writable_paths=["policy-after-start.txt"])
    def spawned(**kwargs):
        handles.append(original_launch(**kwargs))
        return handles[-1]
    def change_after_start(*_args, **_kwargs):
        service.disabled_engines = frozenset({"stub"})
        raise StorageError("storage.dispatch_policy_changed")
    with patch.object(service.executor, "launch", side_effect=spawned), patch.object(
            MissionService, "_register_local_run", autospec=True, side_effect=change_after_start):
        rejected(StorageError, lambda: service.start_run(mission_id=after_start))
    saved = initial
    restore()
    assert service._mission_row(after_start)["state"] == "RECOVERY_REQUIRED"
    assert handles[-1].wait(timeout_seconds=10)["status"] == "cancelled"
    assert statuses("capacity_claims", after_start) == ["reconciliation_required"]
    # That retained claim takes one slot; give it one so the later retained-capacity checks are unchanged.
    service.engine_slots["stub"] += 1
    service.repo_slots["default"] += 1


def exercise_remote_placement(service, catalog, scope, project, root, state, payload, mission):
    """An explicit execution_host places the run on the declared host through the fake SSH lane."""
    from agentos.runner.remote import hosts_registry_identity, load_hosts
    from agentos.storage.capacity import occupants
    from tests.support import git
    from tests.test_remote_lifecycle import FakeRemoteTransport

    clone = root / "remote-clone"
    git(root, "clone", "--no-hardlinks", payload["repository"]["root"], str(clone))
    remote_host = catalog.host(scope.workspace, "fixture-remote")
    catalog.bind_checkout(scope.workspace, remote_host, str(clone.resolve()), project)
    hosts_file = state / "hosts.json"
    hosts_file.write_text(json.dumps([{"name": "fixture-remote", "destination": "fixture.invalid",
        "repository_path": str(clone.resolve()), "engines": ["stub"], "os": "linux", "architecture": "x86_64",
        "version": "1", "capabilities": []}]))
    transport = FakeRemoteTransport()
    transport.observe_stats = {"files": [], "lines_added": 0, "lines_removed": 0, "line_delta": 0}
    service.remote_transport = transport
    # Activate the new registry identity first (activation clears canary facts), then bind no
    # profile digest for this pair: the launch canary itself is proven in tests/test_remote_canary.
    service._load_remote_offerings()
    service._remote_canary_bindings[("fixture-remote", "stub", hosts_registry_identity(load_hosts(state)))] = None
    undeclared = mission("public-launch-undeclared-host", execution_host="elsewhere")
    assert "not declared" in service.start_run(mission_id=undeclared)["admission"]["reason"]
    placed = mission("public-launch-placed", execution_host="fixture-remote")
    with patch.object(service.executor, "launch", side_effect=AssertionError("placed run spawned locally")):
        started = service.start_run(mission_id=placed)
    assert started["state"] == "RUNNING", started
    run = service.graph.require(service._mission_row(placed)["run_id"])
    assert "execution_effort" not in transport.requests[run.id]
    location = run.payload["remote_location"]
    assert run.payload["execution_host"] == "fixture-remote" and run.payload["prompt_ref"]
    assert run.payload["placement"] == {"host_id": str(remote_host), "host": "fixture-remote",
                                        "checkout_root": str(clone.resolve())}
    assert ("launch", run.id) in transport.calls and service.registry.get(run.id) is None

    def recorded(run_id):
        with service.graph.database.transaction(scope) as conn:
            return conn.execute("SELECT host_id,supervisor_pid,run_dir,status FROM process_registry "
                                "WHERE run_node_id=%s", (run_id,)).fetchone()
    row = recorded(run.id)
    assert (row["host_id"], row["supervisor_pid"], row["run_dir"], row["status"]) == (
        remote_host, location["supervisor_pid"], run.payload["remote_run_dir"], "running")
    with service.graph.database.transaction(scope) as conn:
        active = [item for item in occupants(conn, scope) if item["mission_id"] == placed]
        assert len(active) == 1 and active[0]["host_id"] == remote_host
    assert service.poll(mission_id=placed)["state"] == "RUNNING"
    transport.poll_scripts[location["run_dir"]] = [{"status": "failed", "provider_exit_code": 1}]
    assert service.poll(mission_id=placed)["state"] == "FAILED"
    assert recorded(run.id)["status"] == "finished"
    cancelled = mission("public-launch-placed-cancel", execution_host="fixture-remote")
    assert service.start_run(mission_id=cancelled)["state"] == "RUNNING"
    run = service.graph.require(service._mission_row(cancelled)["run_id"])
    assert service.cancel(cancelled)["state"] == "CANCELLED"
    assert ("cancel", run.payload["remote_location"]["run_dir"]) in transport.calls
    assert recorded(run.id)["status"] == "stopped"
    exercise_remote_return(service, root, mission, transport, recorded, run)
    exercise_placement_restart(service, mission, transport, recorded)
    exercise_scored_placement(service, catalog, scope, project, state, mission, transport, clone)
    hosts_file.unlink()


def exercise_scored_placement(service, catalog, scope, project, state, mission, transport, clone):
    """The scorer places a darwin-required run on the host that advertises it, local included when it does."""
    from agentos.runner.remote import hosts_registry_identity, load_hosts
    from agentos.storage.service_launch import placement_blocker, select_host
    from types import SimpleNamespace

    def declared(name, **facts):
        return {"name": name, "destination": "fixture.invalid", "repository_path": str(clone.resolve()),
                "engines": ["stub"], "os": "linux", "architecture": "x86_64", "version": "1", "capabilities": [], **facts}
    catalog.bind_checkout(scope.workspace, catalog.host(scope.workspace, "fixture-mac"), str(clone.resolve()), project)
    (state / "hosts.json").write_text(json.dumps([
        declared("fixture-remote"), declared("fixture-ghost"),
        declared("fixture-mac", os="darwin", architecture="arm64", version="26.4", capabilities=["macos", "xcode"])]))
    service._load_remote_offerings()
    identity = hosts_registry_identity(load_hosts(state))
    for name in ("fixture-remote", "fixture-ghost", "fixture-mac"):
        service._remote_canary_bindings[(name, "stub", identity)] = None
    xcode = {"os": "darwin", "architecture": "arm64", "minimum_version": None, "capabilities": ["xcode"]}
    simctl = {**xcode, "capabilities": ["simctl"]}
    unadvertised = mission("scored-unadvertised", platform_requirement=simctl)
    assert "no host advertises" in service.start_run(mission_id=unadvertised)["admission"]["reason"]
    unsupported = mission("scored-explicit-unsupported", execution_host="fixture-remote", platform_requirement=xcode)
    assert "does not advertise" in service.start_run(mission_id=unsupported)["admission"]["reason"]
    ghost = mission("scored-ghost", execution_host="fixture-ghost")
    assert "not registered natively" in service.start_run(mission_id=ghost)["blocked_reason"]
    scored = mission("scored-darwin", platform_requirement=xcode)
    with patch.object(service.executor, "launch", side_effect=AssertionError("scored run spawned locally")):
        assert service.start_run(mission_id=scored)["state"] == "RUNNING"
    run = service.graph.require(service._mission_row(scored)["run_id"])
    assert run.payload["execution_host"] == "fixture-mac" and run.payload["placement"]["host"] == "fixture-mac"
    assert ("launch", run.id) in transport.calls
    assert service.cancel(scored)["state"] == "CANCELLED"
    # A local host that advertises the requirement is a placement too, and wins the tie.
    service.local_platform = RemoteHost("local", "", "", (), os="darwin", architecture="arm64", version="26.4",
                                        capabilities=("macos", "xcode"))
    local = mission("scored-local-mac", platform_requirement=xcode)
    payload = dict(service.graph.require(local).payload)
    idle = SimpleNamespace(running_by_host={})
    assert select_host(service, local, "stub", payload, idle) == (None, None)
    assert placement_blocker(service, payload) is None
    service.local_platform = RemoteHost("local", "", "", (), os="linux", architecture="x86_64", version="1")
    assert select_host(service, local, "stub", payload, idle)[0].name == "fixture-mac"
    # A scored run never lands on a declared host the native catalog cannot bind:
    # with fixture-remote and local full, only the unregistered fixture-ghost has room.
    linux = {"os": "linux", "architecture": "x86_64", "minimum_version": None, "capabilities": []}
    plain = mission("scored-skips-unbound", platform_requirement=linux)
    plain_payload = dict(service.graph.require(plain).payload)
    full = SimpleNamespace(running_by_host={"local": 99, "fixture-remote": 1})
    assert select_host(service, plain, "stub", plain_payload, full)[0] is None, "fixture-ghost is never offered"
    roomy = SimpleNamespace(running_by_host={"local": 99})
    assert select_host(service, plain, "stub", plain_payload, roomy)[0].name == "fixture-remote"


def exercise_placement_restart(service, mission, transport, recorded):
    """A dispatcher that dies mid-placement is reconciled to the same Run and host over the lane."""
    from agentos.storage.capacity import CapacityStore
    from agentos.storage import startup_reconcile

    persistence = service._native_reconcile.__self__
    placed = mission("public-launch-placed-restart", execution_host="fixture-remote")
    # The dispatcher dies after the mission is RUNNING but before the claim transfers: no cancel, no recovery record.
    with patch.object(CapacityStore, "transfer_to_run", side_effect=RuntimeError("fixture dispatcher died")), \
            patch.object(transport, "cancel", side_effect=AssertionError("a dead dispatcher cannot cancel")):
        rejected(Exception, lambda: service.start_run(mission_id=placed))
    row = service._mission_row(placed)
    run = service.graph.require(row["run_id"])
    assert row["state"] == "RUNNING" and run.payload["execution_host"] == "fixture-remote"

    def claim_status():
        with service.graph.database.transaction(service.graph.scope) as conn:
            return conn.execute("SELECT status FROM capacity_claims WHERE mission_id=%s", (placed,)).fetchone()["status"]
    assert claim_status() == "reconciliation_required"
    transport.poll_scripts[run.payload["remote_location"]["run_dir"]] = [{"status": "lost"}]
    findings = [item for item in service._reconcile_launch_reservations() if item.get("mission") == placed]
    assert findings == [{"run": run.id, "mission": placed, "action": "reconciliation_required",
                         "reason": "storage.launch_remote_supervisor_lost"}], findings
    assert claim_status() == "reconciliation_required"
    findings = [item for item in service._reconcile_launch_reservations() if item.get("mission") == placed]
    assert len(findings) == 1 and findings[0]["action"] == "launch_supervisor_adopted" and findings[0]["run"] == run.id
    assert claim_status() == "released"
    assert service.graph.require(findings[0]["receipt_id"]).payload["host_id"] == run.payload["placement"]["host_id"]
    # A serve restart re-observes the placed run: the same Run on the same host, still running over the lane.
    pending = next(item for item in startup_reconcile.pending(service) if item["mission_id"] == placed)
    rejected(StorageError, lambda: startup_reconcile.local_handle(service, pending))
    assert startup_reconcile.resume(service, persistence, pending) == {"run": run.id, "mission": placed, "state": "RUNNING"}
    assert service._mission_row(placed)["run_id"] == run.id
    assert (str(recorded(run.id)["host_id"]), recorded(run.id)["status"]) == (run.payload["placement"]["host_id"], "running")
    assert service.cancel(placed)["state"] == "CANCELLED"
    exercise_abandoned_placement(service, mission, transport, recorded)


def exercise_abandoned_placement(service, mission, transport, recorded):
    """A never-bound placed launch whose run ended is released and dispatches again.

    2026-11-04 (trial Build 01M6JF0M58): a loser's queue note moved the Mission's
    version while the winner launched, so the winner's RUNNING transition was
    stale; it cancelled its own placed run and left the Mission APPROVED with no Run.
    """
    def launched(mission_id):
        with service.graph.database.transaction(service.graph.scope) as conn:
            return conn.execute("SELECT r.run_id,c.status FROM launch_reservations r JOIN capacity_claims c "
                                "ON c.reservation_id=r.reservation_id WHERE r.mission_id=%s ORDER BY r.created_at",
                                (mission_id,)).fetchall()
    launch = transport.launch
    for status, process_status in (("lost", "lost"), ("cancelled", "stopped")):
        label = f"public-launch-placed-abandoned-{status}"
        abandoned = mission(label, execution_host="fixture-remote")

        def noted_launch(host, request):
            result = launch(host, request)
            service._observe(abandoned, "APPROVED", trigger="admission",
                             blocked="queued: concurrent dispatch won, waiting for its result")
            return result
        with patch.object(transport, "launch", side_effect=noted_launch):
            rejected(Exception, lambda: service.start_run(mission_id=abandoned))
        row = service._mission_row(abandoned)
        [(run_id, claim)] = [(item["run_id"], item["status"]) for item in launched(abandoned)]
        run = service.graph.require(run_id)
        assert (row["state"], row["run_id"], claim) == ("APPROVED", None, "reconciliation_required")
        assert recorded(run.id)["status"] == "running"
        transport.poll_scripts[run.payload["remote_location"]["run_dir"]] = [{"status": status}]
        findings = [item for item in service._reconcile_launch_reservations() if item.get("mission") == abandoned]
        assert [(item["action"], item["reason"]) for item in findings] == [
            ("capacity_abandoned_launch_released", status)], findings
        assert [item["status"] for item in launched(abandoned)] == ["released"]
        assert recorded(run.id)["status"] == process_status
        assert service.graph.require(findings[0]["event_id"]).payload["observed_status"] == status
        assert [item for item in service._reconcile_launch_reservations() if item.get("mission") == abandoned] == []
        assert service.start_run(mission_id=abandoned)["state"] == "RUNNING"
        assert service._mission_row(abandoned)["run_id"] != run.id
        assert service.cancel(abandoned)["state"] == "CANCELLED"


def exercise_remote_return(service, root, mission, transport, recorded, cancelled_run):
    """A succeeded remote run returns its bytes and handoff as one Receipt before adoption."""
    from agentos.storage.blobs import BlobStore
    from agentos.storage.remote_return import RECEIPT_EFFECT, returned

    placed = mission("public-launch-placed-return", execution_host="fixture-remote")
    assert service.start_run(mission_id=placed)["state"] == "RUNNING"
    run = service.graph.require(service._mission_row(placed)["run_id"])
    remote_dir = Path(run.payload["remote_run_dir"])
    (remote_dir / "engine").mkdir(parents=True, exist_ok=True)
    (remote_dir / "engine" / "stdout").write_text("AGENTOS-NO-CHANGES: fixture base satisfies the request\n")
    base = run.payload["allocation"]["base_commit"]
    outcome = {"status": "succeeded", "provider_exit_code": 0, "handoff": {
        "base_commit": base, "branch": run.payload["allocation"]["branch_name"], "head_commit": base}}
    (remote_dir / "outcome").write_text(json.dumps(outcome))
    transport.poll_scripts[run.payload["remote_location"]["run_dir"]] = [outcome]
    state = service.poll(mission_id=placed)["state"]
    receipts = [node for _, node in service.graph.neighbors(run.id, edge_type="receipt_of", direction="in")
                if node.payload.get("effect") == RECEIPT_EFFECT]
    assert len(receipts) == 1 and receipts[0].payload["head_commit"] == base, (receipts, state, service._mission_row(placed))
    artifacts = receipts[0].payload["artifacts"]
    assert artifacts["outcome"]["sha256"] == hashlib.sha256((remote_dir / "outcome").read_bytes()).hexdigest()
    assert artifacts["engine/stdout"]["bytes"] > 0 and "body_ref" not in artifacts["outcome"]
    assert recorded(run.id)["status"] == "finished"
    adopted = service._mission_row(placed)["run_id"]
    assert adopted != run.id and service.graph.require(adopted).payload["prepared_candidate"]["remote_run_id"] == run.id
    assert state not in ("RUNNING", "RECOVERY_REQUIRED", "FAILED"), state
    # A repeat returns the one recorded Receipt; with a blob store the bytes are retained privately.
    assert returned(service.graph, run, outcome["handoff"], remote_dir).id == receipts[0].id
    scratch = root / "return-scratch"
    scratch.mkdir()
    (scratch / "outcome").write_text('{"status":"cancelled"}')
    blobs = BlobStore(root / "returned-bodies")
    receipt = returned(service.graph, cancelled_run, outcome["handoff"], scratch, blobs=blobs)
    assert blobs.read(receipt.payload["artifacts"]["outcome"]["body_ref"]) == b'{"status":"cancelled"}'
    rejected(StorageError, lambda: returned(service.graph, service.graph.require(adopted), outcome["handoff"], scratch))
    rejected(StorageError, lambda: returned(service.graph, run, {"branch": "x"}, scratch))


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    from agentos.storage.database import Database
    from agentos.storage.blobs import BlobStore
    from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, restored_native_fixture
    from tools.postgres_approval_checks import exercise_approval

    with TemporaryDirectory(prefix="aos-public-launch-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, _ = scoped_identity(admin, "public launch proof")
        host = IdentityAdmin(admin).host(scope.workspace, "fixture")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            with mission_services(database, scope, reader, project, host, root) as (owner, reading):
                payload = exercise_approval(owner, reading, root, admin=admin)
                exercise_launch(admin, database, scope, reader, host, root, payload)
        finally:
            database.close()
        blobs = BlobStore(root / "bodies")
        with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []):
            pass
        assert not list(root.rglob("*.db"))
        return {"public_start_uses_native_claim_and_real_supervisor": True,
                "run_records_its_host_and_checkout_binding": True,
                "concurrent_start_preserves_one_launch_and_capacity": True,
                "queue_drains_after_capacity_release": True, "real_no_change_run_completes": True,
                "reader_and_cancelled_dispatcher_cannot_spawn": True,
                "cancel_after_spawn_stops_the_owned_unregistered_supervisor": True,
                "remote_inventory_does_not_veto_free_local_capacity": True,
                "explicit_execution_host_places_records_polls_and_cancels_on_the_declared_host": True,
                "succeeded_remote_run_returns_bytes_and_receipt_once_before_adoption": True,
                "interrupted_placement_reconciles_to_the_same_run_and_host_after_restart": True,
                "scorer_places_platform_required_runs_on_advertising_hosts_local_included": True,
                "required_platform_cohort_and_malformed_placement_stay_queued": True,
                "uncertain_launch_preserves_capacity_and_requires_reconciliation": True,
                "unrelated_policy_change_mid_launch_proceeds": True,
                "relevant_change_before_spawn_requeues_without_running": True,
                "change_after_external_start_cancels_and_fails_closed": True,
                "cold_restore": True, "production_connected": False, "providers_invoked": False}


if __name__ == "__main__":
    from tools.postgres_rehearsal import proof_cli
    proof_cli(prove, __doc__)
