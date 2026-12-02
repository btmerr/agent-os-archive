"""Compose services with independent graph scope, projections, and planning workers."""

from agentos.attention import default_channels
from agentos.service import MissionService
from .project_graph import ProjectGraph
from .service import PostgresServicePersistence
from .service_jobs import ServiceJobs


def compose(base, scope, project):
    graph = ProjectGraph(base.graph.database, scope, project)
    original = base._native_reconcile.__self__
    graph.runtime_config = {**getattr(base.graph, 'runtime_config', {}),
        'workspace': scope.workspace, 'principal': scope.principal, 'project': project}
    channels = default_channels(graph, base.state_root / 'operational.db') if base.notifier.channels else []
    persistence = PostgresServicePersistence(graph, host=original.registry.host,
        blobs=original.blobs, notification_channels=channels)
    service = MissionService(graph, state_root=base.state_root, oracle_transports=base.transports,
        engines=base.engines, remote_factory=base.remote_factory, executor_factory=lambda: base.executor,
        engine_slots=base.engine_slots, repo_slots=base.repo_slots, remote_transport=base.remote_transport,
        engine_inventory=base.engine_inventory, disabled_engines=base.disabled_engines,
        engine_inventory_observed_at=base.engine_inventory_observed_at,
        engine_quota_observations=base._engine_quota_injected, persistence=persistence)
    # Synchronization is host-local. Authority and cached projections remain
    # on the new service, including all callbacks closed over its graph.
    for name in ('_admission_lock', '_merge_locks', '_merge_locks_guard'):
        setattr(service, name, getattr(base, name))
    return service, ServiceJobs(service)


class ProjectReplay:
    """Preserve default-project historical keys; bind other project operations."""

    def __init__(self, replay, project, default):
        self.replay, self.project, self.default = replay, project, default
        self.validate_key = replay.validate_key

    def route(self, route):
        return route if self.project == self.default else route + '?project_id=' + str(self.project)

    def begin(self, principal, key, route, digest):
        return self.replay.begin(principal, key, self.route(route), digest)

    def complete(self, principal, key, route, digest, status, response_json):
        return self.replay.complete(principal, key, self.route(route), digest, status, response_json)
