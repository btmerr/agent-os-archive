"""Explicit native persistence composition for the mission service.

MissionService requires it: every service runs on the native graph. Notification
channels are explicit so construction never opens a device registry through
environment defaults.
"""

from agentos.attention import Notifier
from .database import StorageError
from .effect_queue import PostgresEffectQueue
from .process_registry import PostgresProcessRegistry
from .project_graph import ProjectGraph
from .workflow import PostgresWorkflowReducer
from .launch_reservations import LaunchReservationStore
from .admission_assessments import AdmissionAssessmentStore
from .capacity import CapacityStore


class PostgresServicePersistence:
    def __init__(self, graph, *, host, notification_channels, blobs=None):
        if not isinstance(graph, ProjectGraph):
            raise StorageError("storage.service_graph_mismatch")
        self.graph = graph
        self.blobs = blobs
        if blobs is not None:
            graph.blobs = blobs
        self.registry = PostgresProcessRegistry(graph.database, graph.scope, graph.project, host=host)
        self.reducer = PostgresWorkflowReducer(graph)
        self.launch_reservations = LaunchReservationStore(graph, host=host)
        self.assessment_store = AdmissionAssessmentStore(graph)
        self.capacity_store = CapacityStore(graph, host=host)
        self.notifier = Notifier(graph, channels=list(notification_channels))
        from .artifact_recorder import NativeArtifactRecorder
        self.artifact_recorder = NativeArtifactRecorder(graph, blobs) if blobs is not None else None

    def prompt_capture(self, run_id):
        if self.artifact_recorder is None:
            raise StorageError("storage.artifact_recorder_required")
        return self.artifact_recorder.capture_for(run_id)

    def admission_arguments(self, *, service):
        from .service_launch import placement_blocker
        return {"require_durable_storage": True, "launch_reservations": self.launch_reservations,
                "assessment_store": self.assessment_store, "capacity_store": self.capacity_store,
                "placement_blocker": lambda payload: placement_blocker(service, payload)}

    def start_run(self, service, **request):
        from .service_launch import start
        return start(service, self, **request)

    def schedule_planning_schema_recovery(self, service, *, now, capabilities):
        from .planning_probes import schedule
        return schedule(self, service, now, capabilities)

    def reconcile_launch_reservations(self, service):
        from .launch_recovery import reconcile
        return reconcile(service, self)

    def reconcile(self, service, *, pipelines_only=False):
        from .startup_reconcile import run
        return run(service, self, pipelines_only=pipelines_only)

    def pipeline_recovery_offer(self, coordinator, row, *, observed_at):
        from .pipeline_choice_service import offer
        return offer(self, coordinator, row, observed_at=observed_at)

    def effect_queue(self, graph, **callbacks):
        if graph is not self.graph:
            raise StorageError("storage.service_graph_mismatch")
        return PostgresEffectQueue(graph.database, graph.scope, graph.project, **callbacks)
