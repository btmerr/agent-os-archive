"""Dispatch ordinary service runs through native capacity fencing.

Placement uses the same scorer and launch-canary gate as the legacy path:
local and every declared host advertising the engine and the platform
requirement are scored by load, and a spec that names ``execution_host``
restricts the choice to that host. Candidate cohorts still require their own
native store. The normal engine adapter, supervisor, prompt and worktree paths
are reused; a remote run reuses the SSH lane and records its supervisor on the
placed host before the mission is RUNNING.
"""

from pathlib import Path
from types import SimpleNamespace
from uuid import UUID
import json
import sys

from agentos import best_of_n, gate_reissue
from agentos.runner.adapter import is_remote_only
from agentos.runner.host_lease import HostLease
from agentos.runner.process import ProcessHandle, RunPaths
from agentos.runner.remote import load_hosts, HostConfigError, describe_platform_requirement, leased_reason, unplaced_reason
from agentos.workflow import ObservedEvent, WorkflowRejected
from . import capacity_rules
from .capacity import occupants
from .database import StorageError
from .dispatch_worker import DispatchWorker
from .graph import GraphStore
from .launch_reservations import record
from .placement import host_binding, project_host
from .process_registry import supervisor_identity


def explicit_host(payload):
    name = payload.get("execution_host")
    return None if name in (None, "", "local") else str(name)


def leased_host(service, engine, requirement, hosts):
    """First declared Fly host that would take the Build except for its lease."""
    for host in hosts:
        if host.kind != "fly" or engine not in host.engines:
            continue
        if (host.supports(requirement) or (
                requirement is None and is_remote_only(service.engines.get(engine)))):
            if HostLease.held(service.state_root, host.name):
                return host
    return None


def placement_blocker(service, payload):
    """A declaration-level refusal; the scorer and canary decide the actual host at launch."""
    try:
        hosts = load_hosts(service.state_root)
    except HostConfigError as exc:
        return f"queued: remote host registry invalid ({exc.code})"
    name, engine = explicit_host(payload), str(payload.get("engine") or "codex")
    requirement = payload.get("platform_requirement")
    declared = [host for host in hosts if engine in host.engines]
    if name is not None:
        named = [host for host in declared if host.name == name]
        if not named:
            return f"queued: execution host {name} is not declared for engine {engine}"
        if not named[0].supports(requirement):
            return f"queued: execution host {name} does not advertise " + describe_platform_requirement(requirement)
    elif not service._runs_locally(engine, requirement) and not any(
            service._host_takes(host, engine, requirement) for host in declared):
        leased = leased_host(service, engine, requirement, declared)
        if leased is not None:
            return leased_reason(engine, leased.name)
        return unplaced_reason(engine, requirement, remote_only=is_remote_only(service.engines.get(engine)))
    if best_of_n.is_opted_in(payload):
        return "queued: native candidate cohort requires migration"
    return None


def unbound_hosts(service, engine, hosts, slug=None):
    """(name, engine) for each declared host the native catalog cannot bind for this project.

    Scoring such a host only queued the run on it: on 2026-10-28 two approved
    Builds sat "not registered natively" on fly-codex-2 while fly-codex was free.
    A Fly worker is bound through its declared path or its per-repository path.
    """
    graph, missing = service.graph, set()
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        for host in hosts:
            if engine in host.engines and project_host(conn, graph.scope, graph.project, host, slug) is None:
                missing.add((host.name, engine))
    return frozenset(missing)


def _serving(service, host, slug):
    """The selected host with the worker path that serves this project; its selection identity follows it."""
    graph = service.graph
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        served = project_host(conn, graph.scope, graph.project, host, slug)
    if served is None or served is host:
        return host
    identities = service._remote_selection_identities
    if id(host) in identities:
        identities[id(served)] = identities.pop(id(host))
    return served


def select_host(service, mission_id, engine, payload, assessment):
    """The host the scorer places this run on after the launch canary; None means local."""
    name = explicit_host(payload)
    declared = load_hosts(service.state_root)
    others = frozenset((host.name, engine) for host in declared
                       if name is not None and host.name != name)
    slug = payload["repository"].get("slug")
    if name is None:
        # An explicit request still queues on its own host; a scored one skips unbound hosts.
        others |= unbound_hosts(service, engine, declared, slug)
    host = service._select_remote_with_canary(mission_id, engine, payload, assessment.running_by_host,
                                              only=name, exclude=others)
    requirement = payload.get("platform_requirement")
    if host is not None:
        return _serving(service, host, slug), None
    if name is None and service._runs_locally(engine, requirement):
        return host, None
    if name is not None:
        parked = service._remote_pool_is_parked(name, engine, service._remote_registry_identity)
        if parked:
            # An explicit request queues on its own host; it is never rerouted.
            return None, (f"queued: execution host {name} unavailable: pool {name}/{engine} parked "
                          f"({str(parked)[:120]}); requalify by changing the hosts.json registry identity "
                          f"or MissionService.requalify_remote_pool({name!r}, {engine!r})")[:400]
        reason = service._remote_parking.get((name, engine)) or "not eligible"
        return None, f"queued: execution host {name} unavailable: {reason}"[:400]
    leased = leased_host(service, engine, requirement,
                         (host for host in declared if (host.name, engine) not in others))
    if leased is not None:
        return None, leased_reason(engine, leased.name)
    return None, unplaced_reason(engine, requirement, remote_only=is_remote_only(service.engines.get(engine)),
                                 prefix="queued: no eligible host advertises ")


def observe_remote_supervisor(registry, graph, run, placement):
    """Record the remote supervisor on the placed host before the Run is observed RUNNING."""
    pid, directory = supervisor_identity(run, remote=True)
    with graph.transaction() as tx:
        registry.record_locked(tx.conn, ProcessHandle(run.id, pid, RunPaths(Path(str(directory)))),
                               host=UUID(placement["host_id"]))


def bound_service(service, persistence, graph, *, executor):
    """Construct graph-bound collaborators; never swap a live service's graph."""
    from agentos.service import MissionService
    from .service import PostgresServicePersistence

    native = PostgresServicePersistence(graph, host=persistence.capacity_store.host,
        notification_channels=service.notifier.channels, blobs=persistence.blobs)
    bound = MissionService(graph, state_root=service.state_root, engines=service.engines,
        oracle_transports=service.transports, remote_factory=service.remote_factory,
        executor_factory=lambda: executor, engine_slots=service.engine_slots, repo_slots=service.repo_slots,
        remote_transport=service.remote_transport, engine_inventory=service.engine_inventory,
        disabled_engines=service.disabled_engines, engine_inventory_observed_at=service.engine_inventory_observed_at,
        engine_quota_observations=service._engine_quota_injected, persistence=native)
    bound.review_scorer = service.review_scorer
    return bound


def close_bound_service(bound):
    closing_during_failure = sys.exc_info()[0] is not None
    recorder = bound._native_reconcile.__self__.artifact_recorder
    try:
        if recorder is not None:
            recorder.close()
    finally:
        if bound.notifier.close() and not closing_during_failure:
            raise StorageError("storage.bound_notification_worker_not_stopped")


def launch_transport(transport, launch):
    """The transport one guarded launch sees: unguarded ``run`` and the Fly
    checkout (``fly``) for the prep step, and the guarded ``launch``."""
    return SimpleNamespace(run=transport.run, launch=launch, fly=getattr(transport, "fly", None))


def stop_reason(service, payload, engine, caps, admitted, capacity_blocker):
    """Why a launch no longer fits its own admission, or None.

    Only this launch's placement, engine health and caps count, so an
    unrelated policy key never stops it. A lowered cap stops it only when the
    other holders already fill the new cap. A cap that cannot be read stops it.
    """
    blocker = placement_blocker(service, payload) or service._engine_health_reason(engine)
    if blocker:
        return blocker
    try:
        current = caps()
        if all(now >= then for now, then in zip(current, admitted)):
            return None
        return capacity_blocker(*current)
    except Exception as exc:
        return f"queued: launch capacity unobservable ({type(exc).__name__})"


def others_fill(store, mission_id, payload, placement, engine_cap, repository_cap):
    """The capacity blocker the other live claims raise under these caps."""
    graph = store.graph
    execution_host, root = store._placement(placement)
    host = execution_host or store.host
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        engine, paths = capacity_rules.requirements(conn, graph.scope, graph.project, host, payload, root=root)
        found = capacity_rules.assess(occupants(conn, graph.scope, replacing_mission=mission_id), mission_id=mission_id,
            project=graph.project, host=host, engine=engine, paths=paths, engine_cap=engine_cap,
            repository_cap=repository_cap)["blocker"]
    return found and f"queued: {found} after a cap change"


def with_start_note(prompt, reference, report):
    """Append the reviewed-head start note and bind the prompt reference to the final text.

    The context accounting, when recorded, gains the note as one required
    section so its digest and byte totals still match the prompt.
    """
    from agentos.context_assembly import Section, section_record
    from agentos.prompt_registry import text_digest
    note = gate_reissue.start_note(report)
    if not note:
        return prompt, reference
    addendum = f"\n\n{note}\n"
    prompt = prompt + addendum
    reference = {**reference, "prompt_digest": text_digest(prompt), "prompt_chars": len(prompt)}
    context = reference.get("context")
    if isinstance(context, dict) and isinstance(context.get("sections"), list):
        size = len(addendum.encode("utf-8"))
        context = {**context, "prompt_digest": reference["prompt_digest"],
                   "sections": [*context["sections"], section_record(Section(
                       "reviewed_head_start", addendum, "agentos.gate_reissue",
                       "reviewed head start note"), included=True)],
                   **{key: context[key] + size for key in ("prompt_bytes", "candidate_bytes", "required_bytes")
                      if isinstance(context.get(key), int)}}
        budget = context.get("budget_bytes")
        if isinstance(budget, int) and isinstance(context.get("required_bytes"), int):
            context["budget_status"] = ("required_over_budget" if context["required_bytes"] > budget else
                                        "over_budget" if context.get("prompt_bytes", 0) > budget else
                                        "within_budget")
        reference["context"] = context
    return prompt, reference


#: A Fly host whose lease another holder won refuses the launch before
#: anything starts on it. The Build queues again; the third refusal in a row
#: requires recovery, as the SQLite path (MissionService._launch_failed) does.
HOST_BUSY = "fly_exec.host_busy"
HOST_BUSY_RECOVERY_REFUSALS = 3


def host_busy_refusals(graph, mission_id):
    """Consecutive host_busy launch refusals the Build's recorded transitions hold.

    Read from the journal, so the count survives a restart; any transition
    out of APPROVED (a launch, a recovery) ends the streak.
    """
    streak = 0
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        rows = conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s AND stream=%s "
                            "AND kind='mission.transitioned' ORDER BY version DESC",
                            (graph.scope.workspace, graph.project, "mission:" + mission_id)).fetchall()
    for row in rows:
        transition = json.loads(bytes(row["body"]))["payload"]
        if transition.get("state") != "APPROVED":
            break
        if (transition.get("detail") or {}).get("launch_refusal") == HOST_BUSY:
            streak += 1
    return streak


def failure_code(exc):
    """A launch failure's stable code: a storage refusal, else the error's code, else its type name."""
    code = str(exc) if isinstance(exc, StorageError) else getattr(exc, "code", None)
    return (code if isinstance(code, str) and code else type(exc).__name__)[:160]


def requeue_not_started(store, guarded, reservation, *, reason, detail=None):
    """Put a launch the guard stopped before executor entry back in the queue.

    One transaction aborts the reservation, releases its claim and records the
    mission as APPROVED and queued. A Run or supervisor row for this
    reservation refuses it, and the caller keeps the fail-closed path.
    """
    identity, scope, project = reservation["reservation_id"], guarded.scope, guarded.project
    with store._access() as conn:
        guarded.database.validate(conn)
        held = store._reservation(conn, identity)
        tx = GraphStore(conn, scope, project, project_only=True)
        mission = conn.execute("SELECT run_id FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                               (scope.workspace, project, held["mission_id"])).fetchone()
        supervisor = conn.execute("SELECT 1 FROM process_registry WHERE workspace_id=%s AND project_id=%s "
                                  "AND run_node_id=%s", (scope.workspace, project, held["run_id"])).fetchone()
        if (held["run_id"] != reservation["run_id"] or held["version"] != reservation["version"]
                or mission["run_id"] is not None or supervisor or tx.get(held["run_id"]) is not None):
            raise StorageError("storage.launch_requeue_refused")
        claim = conn.execute("SELECT token FROM capacity_claims WHERE workspace_id=%s AND reservation_id=%s",
                             (scope.workspace, identity)).fetchone()
        aborted = conn.execute("UPDATE launch_reservations SET status='aborted',version=version+1 "
                               "WHERE workspace_id=%s AND reservation_id=%s RETURNING *", (scope.workspace, identity)).fetchone()
        record(conn, scope, project, aborted, "launch.aborted")
        result = tx.apply_workflow(ObservedEvent(mission_id=held["mission_id"], to_state="APPROVED", trigger="admission",
            expected_version=held["workflow_version"], blocked=reason[:400],
            detail={**(detail or {}), "launch_requeued_reservation_id": identity}))
        store._change(conn, identity, "released", token=claim["token"])
        return result


def competing_claim_reason(code, engine, engine_cap, repository_cap, holder=None):
    """The admission_preview queue wording for a competing-claim refusal, or None.

    A held slot names its holder, in the SQLite controller's wording."""
    held = f" held by {holder}" if holder else ""
    return {
        "storage.capacity_engine_full": f"queued: engine {engine} at capacity ({engine_cap})",
        "storage.capacity_repository_full": f"queued: repo concurrency cap ({repository_cap}){held}",
        "storage.capacity_path_held": f"queued: writable-path lease{held or ' held'}",
        "storage.capacity_mission_already_held": "queued: native launch claim already held",
        "storage.capacity_claim_already_recorded": "queued: native launch claim already recorded",
        "storage.capacity_reservation_changed": "queued: launch reservation changed before entry",
        "storage.launch_workflow_changed": "queued: launch workflow changed before entry",
        # Every bounded fenced-snapshot retry collided before any caller code ran.
        "storage.fenced_snapshot_changed": "queued: dispatch fence contention, will retry",
    }.get(code)


class DispatchAttempt:
    """Remember only the claim this invocation acquired, never a competing owner's."""

    def __init__(self, store):
        self.store, self.acquired = store, None

    def __getattr__(self, name):
        return getattr(self.store, name)

    def claim(self, identity, **kwargs):
        claim = self.store.claim(identity, **kwargs)
        self.acquired = identity, UUID(claim["token"])
        return claim

    def release_not_entered(self, *, code):
        if self.acquired is None:
            return
        identity, token = self.acquired
        try:
            self.store.interrupt_dispatch(identity, token, code=code)
        except StorageError as exc:
            # The worker may already have interrupted or released this claim.
            if str(exc) != "storage.capacity_claim_not_owned":
                raise
        graph = self.store.graph
        with self.store._access() as conn:
            row = conn.execute("SELECT r.*,c.status AS claim_status FROM launch_reservations r JOIN capacity_claims c "
                "ON c.workspace_id=r.workspace_id AND c.reservation_id=r.reservation_id "
                "WHERE r.workspace_id=%s AND r.project_id=%s AND r.reservation_id=%s "
                "AND r.host_id=%s AND c.principal_id=%s AND c.epoch=%s AND r.epoch=c.epoch "
                "AND c.status IN ('reconciliation_required','released') AND r.status='reserved' "
                "AND NOT EXISTS (SELECT 1 FROM process_registry p WHERE p.workspace_id=r.workspace_id "
                "AND p.project_id=r.project_id AND p.run_node_id=r.run_id) "
                "AND NOT EXISTS (SELECT 1 FROM graph_nodes n WHERE n.workspace_id=r.workspace_id "
                "AND n.project_id=r.project_id AND n.id=r.run_id)",
                (graph.scope.workspace, graph.project, identity, self.store.host, graph.scope.principal,
                 self.store.reservations.epoch)).fetchone()
            if row is not None:
                aborted = conn.execute("UPDATE launch_reservations SET status='aborted',version=version+1 "
                    "WHERE workspace_id=%s AND reservation_id=%s RETURNING *", (graph.scope.workspace, identity)).fetchone()
                record(conn, graph.scope, graph.project, aborted, "launch.aborted")
                if row["claim_status"] != "released":
                    self.store._change(conn, identity, "released")


def start(service, persistence, *, mission_id, payload, cursor, assessment):
    engine = str(payload.get("engine") or "codex")
    controller = service._admission_controller()
    repository = payload["repository"]
    identity = controller.canonical_repository_identity(repository)
    host, blocker = select_host(service, mission_id, engine, payload, assessment)
    if blocker is None:
        # A Program child waits here until its dependencies end (E12).
        from agentos.program_admission import launch_blocker
        blocker = launch_blocker(service.graph, mission_id)
    if blocker is None:
        # A Build that will need review waits while open cards exceed admission.review_capacity.
        from agentos import review_queue
        blocker = review_queue.launch_blocker(service, mission_id)

    def caps():
        # Read live each time: the guard compares this launch's caps, not the whole policy.
        current = service._admission_controller()
        return (host.engine_slot_cap(engine) if host else current._engine_slot_cap(engine, record_degradation=False),
                current._repo_slot_cap(repository, identity=identity))
    engine_cap, repository_cap = caps()
    graph, placement = service.graph, None
    try:
        with graph.database.transaction(graph.scope, snapshot=True) as conn:
            placement = host_binding(conn, graph.scope, graph.project, host=host.name if host else persistence.capacity_store.host,
                                     root=host.repository_path if host else repository["root"])
    except StorageError as exc:
        # A declared host without a registered host row and bound checkout queues; it never fails the mission.
        if host is None:
            raise
        blocker = blocker or f"queued: execution host {host.name} is not registered natively ({exc})"
    candidate = None
    if blocker is None:
        # A dependent Program child starts on its dependencies' delivered heads;
        # a refusal queues it with the named reason.
        from agentos.program_candidates import launch_candidate
        candidate, blocker = launch_candidate(service, mission_id, repository)
    launch_repository = {**repository, "base_commit": candidate["candidate"]} if candidate else repository
    launch_payload = {**payload, "repository": launch_repository} if candidate else payload
    if blocker is not None:
        service._observe(mission_id, "APPROVED", trigger="admission", cursor=cursor, blocked=blocker)
        service._enter_queue(mission_id, payload, notify=True)
        return service.show(mission_id)
    entered = False
    failure_recorded = requeued = None
    stopped = []
    handles, locations = [], []

    def stop_started():
        # Only handles and remote supervisors this dispatcher's own launch started.
        for handle in handles:
            service.executor.cancel(handle)
        for target, location in locations:
            service.remote_transport.cancel(target, location)

    def launch(graph, reservation):
        nonlocal entered, failure_recorded, requeued
        entered = True
        executor_entered = False
        allocation = None

        def guard():
            # Check after adapter preparation and any spawn staggering. Every
            # graph/registry transaction is independently fenced as well.
            with graph.transaction() as tx:
                row = tx.conn.execute("SELECT state,version FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                                      (graph.scope.workspace, graph.project, mission_id)).fetchone()
                if row is None or row["state"] != "APPROVED" or row["version"] != cursor.version:
                    raise StorageError("storage.capacity_reservation_changed")
            reason = stop_reason(service, payload, engine, caps, (engine_cap, repository_cap), lambda *current: others_fill(
                persistence.capacity_store, mission_id, payload, placement, *current))
            if reason:
                stopped.append(reason)
                raise StorageError("storage.dispatch_policy_changed")
            from agentos.brain_progress import admit_repair_launch
            admitted, owned = admit_repair_launch(service, graph, reservation, repository_identity=identity)
            if admitted is not None and not owned:
                raise StorageError("storage.repair_launch_already_admitted")

        def commit(call, started):
            nonlocal executor_entered
            guard()
            executor_entered = True
            started.append(call())
            return started[-1]

        def spawn(**kwargs):
            return commit(lambda: service.executor.launch(**kwargs), handles)

        def launch_remote(target, request):
            return commit(lambda: (target, service.remote_transport.launch(target, request)), locations)[1]

        bound = bound_service(service, persistence, graph, executor=SimpleNamespace(launch=spawn))
        # The outer service selected the host and bound its canary; the guarded
        # transport only exposes what one launch needs.
        bound.remote_transport = launch_transport(service.remote_transport, launch_remote)
        bound._remote_canary_bindings = service._remote_canary_bindings
        bound._remote_selection_identities = service._remote_selection_identities
        bound._remote_parking = service._remote_parking
        try:
            run_id = reservation["run_id"]
            branch = f"agentos/{run_id[:16]}"
            bound._leave_queue(mission_id)
            # A local allocation precedes the prompt so a pre-executor failure retains it as evidence.
            allocation = None if host else bound._worktree_manager(repository["root"]).allocate(
                run_id=run_id, base_commit=launch_repository["base_commit"], branch_name=branch)
            if host is None:
                allocation, start = gate_reissue.prepare_start(bound, mission_id, allocation)
                start_commit = None
            else:
                start_commit, start = gate_reissue.prepare_remote_start(bound, mission_id, launch_repository)
            prompt, reference = with_start_note(*bound._executor_prompt_with_ref(payload, branch), start)
            run_extra = {"prompt_ref": reference, "admission_assessment_fingerprint": assessment.fingerprint,
                         "placement": placement}
            if candidate:
                run_extra["program_candidate"] = candidate
            if host is None:
                run = bound._launch_engine(mission_id=mission_id, payload=payload, allocation=allocation,
                    prompt=prompt, cursor=cursor, run_id=run_id, reservation_id=reservation["reservation_id"],
                    run_extra=run_extra)
            else:
                run = bound._launch_remote_engine(mission_id=mission_id, payload=launch_payload, host=host, branch=branch,
                    start_commit=start_commit,
                    prompt=prompt, prompt_ref=reference, cursor=cursor, run_id=run_id, run_extra=run_extra,
                    register=lambda run: observe_remote_supervisor(persistence.registry, graph, run, placement))
            bound._event(run.id, "run.started", {"branch": branch, "engine": engine,
                                                 "host": host.name if host else "local", "placement": placement})
        except Exception as exc:
            # A host_busy refusal comes before anything starts on the host.
            busy = getattr(exc, "code", None) == HOST_BUSY and not handles and not locations
            refusals = host_busy_refusals(service.graph, mission_id) + 1 if busy else 0
            evidence = {"launch_refusal": HOST_BUSY, "host": getattr(exc, "host", ""),
                        "consecutive_refusals": refusals} if busy else None
            reason = (stopped[-1] if not executor_entered and stopped else
                      leased_reason(engine, evidence["host"]) if 0 < refusals < HOST_BUSY_RECOVERY_REFUSALS else None)
            if reason:
                # Nothing external started: re-admit under the new policy or
                # after the host lease frees, instead of failing.
                try:
                    requeued = requeue_not_started(persistence.capacity_store, graph, reservation,
                                                   reason=reason, detail=evidence)
                except Exception:
                    requeued = None
                if requeued is not None and allocation is not None:
                    try:
                        bound._worktree_manager(repository["root"]).cleanup(allocation, force=True)
                    except Exception:
                        pass
            if (not executor_entered or busy) and requeued is None:
                from .dispatch_failure import not_started
                code = failure_code(exc)
                try:
                    failure_recorded = not_started(persistence.capacity_store, graph, reservation, code=code,
                        cause=f"{code} ({refusals} consecutive refusals on {evidence['host']})" if busy else None,
                        detail=evidence)
                except Exception:
                    # Missing authority or a failed transaction leaves the
                    # original claim held. Never infer success from a failure.
                    pass
            raise
        finally:
            close_bound_service(bound)

    attempt = DispatchAttempt(persistence.capacity_store)
    try:
        DispatchWorker(service.graph, host=persistence.capacity_store.host, launch=launch,
                       capacity_store=attempt).run(
            mission_id, expected_workflow_version=cursor.version, engine_cap=engine_cap, repository_cap=repository_cap,
            placement=placement)
    except WorkflowRejected:
        stop_started()
        raise
    except Exception as exc:
        if not entered:
            race = isinstance(exc, StorageError) and str(exc) in {
                "storage.capacity_reservation_changed", "storage.capacity_claim_already_recorded"}
            waiting = False
            if race:
                attempt.release_not_entered(code=str(exc))
                with persistence.capacity_store._access() as conn:
                    waiting = conn.execute("SELECT 1 FROM capacity_claims WHERE workspace_id=%s AND project_id=%s "
                        "AND mission_id=%s AND status IN ('reserved','dispatched') "
                        "AND lease_until>clock_timestamp() LIMIT 1",
                        (graph.scope.workspace, graph.project, mission_id)).fetchone() is not None
            # A competing claim is a new capacity observation. Its reservation
            # and claim belong to the winning invocation.
            reason = isinstance(exc, StorageError) and competing_claim_reason(
                str(exc), engine, engine_cap, repository_cap, getattr(exc, "holder", None))
            if race:
                reason = ("queued: concurrent dispatch won, waiting for its result" if waiting else
                          "queued: concurrent dispatch race, will retry")
            if waiting:
                # The winning dispatch holds the claim. A queue note is a workflow
                # transition: it moves the mission's version, the winner then aborts
                # as stale and leaves its claim to reconciliation, so nothing
                # launches (trial Build 01M6JF0M58, 2026-11-04). Leave it be.
                return service.show(mission_id)
            if reason:
                # Record it as a visible queue reason, once per distinct reason.
                if (service.show(mission_id) or {}).get("blocked_reason") != reason:
                    try:
                        service._observe(mission_id, "APPROVED", trigger="admission", cursor=cursor, blocked=reason)
                    except WorkflowRejected:
                        return service.show(mission_id)
                if not waiting:
                    service._enter_queue(mission_id, payload, notify=False)
                return service.show(mission_id)
            raise
        # A cancel failure after spawn must not leave a known child running
        # merely because the guarded registration was refused.
        stop_started()
        if requeued is not None:
            service._enter_queue(mission_id, payload, notify=True)
            return service.show(mission_id)
        # A durable capacity claim retains uncertain occupancy. Never release
        # it or infer that a callback failure means no supervisor was started.
        if failure_recorded is not None:
            service._run_effects(failure_recorded)
        else:
            service._observe(mission_id, "RECOVERY_REQUIRED", trigger="launch_failed", cursor=cursor,
                             blocked=f"launch failed: {failure_code(exc)}"[:400])
        raise
    return service.show(mission_id)
