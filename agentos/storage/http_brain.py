"""Authenticated owner control views of the one resident Brain generation."""

from copy import copy

from .database import require_project


class ScopedBrain:
    def __init__(self, resident, service, jobs):
        self.resident, self.service, self.jobs = resident, service, jobs

    def _view(self):
        # Never replace the resident's graph while its driver is running. These
        # short-lived control views share generation locks and CLI session state,
        # but every durable read/write uses the authenticated request service.
        view = copy(self.resident)
        view.service, view.jobs = self.service, self.jobs
        view.reconfigure = lambda **_kwargs: None
        for role in ('assistant', 'operator'):
            brain = getattr(self.resident, role)
            if brain is not None:
                brain = copy(brain)
                brain.service, brain.graph, brain.jobs = self.service, self.service.graph, self.jobs
                brain._brain_senses = brain._queued_count_cache = None
                brain._session_threads = dict(brain._session_threads)
            setattr(view, role, brain)
        return view

    def _authorize(self, conn, *, write=False):
        from agentos.service import ServiceError
        graph = self.service.graph
        if graph.project != self.resident.service.graph.project:
            raise ServiceError('brain.repository_project_mismatch')
        require_project(conn, graph.scope, graph.project, write=write)
        member = conn.execute('SELECT role FROM memberships WHERE workspace_id=%s '
            'AND project_id=%s AND principal_id=%s',
            (graph.scope.workspace, graph.project, graph.scope.principal)).fetchone()
        if not member or member['role'] != 'owner':
            raise ServiceError('brain.owner_required')

    def _read(self, method, **kwargs):
        graph = self.service.graph
        with self.resident._lock, graph.database.transaction(graph.scope, snapshot=True) as conn:
            if graph.project != self.resident.service.graph.project:
                from .brain_binding import require_owner
                from agentos.server import _disabled_brain_status, _disabled_brain_thread
                require_owner(conn, graph.scope, graph.project)
                return (_disabled_brain_status(error='brain.repository_inactive')
                    if method == 'status' else _disabled_brain_thread())
            self._authorize(conn)
            from .read_batch import batch
            # A read-only snapshot: repeated reads of one fact are reused.
            with batch(graph):
                return getattr(self._view(), method)(**kwargs)

    def status(self):
        return self._read('status')

    def thread(self, **page):
        # limit, before and role page the thread (agentos/brain_product.py).
        return self._read('thread', **page)

    def message(self, message, **kwargs):
        from agentos.brain import BrainError
        from agentos.brain_driver import after_owner_message
        from agentos.service import ServiceError
        graph = self.service.graph
        with self.resident._lock:
            role = kwargs['agent_role']
            mode = kwargs.get('mode', 'message')
            if role not in ('assistant', 'operator'):
                raise ServiceError('brain.role_invalid', role)
            if role == 'assistant' and mode != 'message':
                raise ServiceError('brain.assistant_mode_invalid', mode)
            resident_brain = getattr(self.resident, role)
            if resident_brain is None:
                raise ServiceError('brain.disabled', self.resident.error or '')
            # Match the resident's authority-before-storage lock ordering.
            with resident_brain._authority_lock, resident_brain._provider_launch_lock:
                with graph.database.transaction(graph.scope, snapshot=True) as conn:
                    self._authorize(conn, write=True)
                    brain = getattr(self._view(), role)
                    try:
                        recorded = brain._conversational_intent_locked(message, mode=mode,
                            parent_turn_id=kwargs.get('parent_turn_id'), force_conversation=role == 'assistant')
                        if recorded.get('classification') == 'repository_assignment' and recorded.get('changed'):
                            from .brain_binding import project_for, require_owner
                            project_for(self.service, graph.scope, recorded['repo_root'])
                            base = getattr(self.resident, '_native_origin', (self.resident.service,))[0]
                            if base.graph.project != graph.project:
                                # The startup selection lives in the original project;
                                # retain the source-project audit event as well.
                                from .project_graph import ProjectGraph
                                origin = ProjectGraph(graph.database, graph.scope, base.graph.project)
                                require_owner(conn, graph.scope, base.graph.project)
                                event = graph.require(recorded['event_id'])
                                origin.put_node('Event', dict(event.payload), dict(event.provenance))
                    except BrainError as exc:
                        raise ServiceError(exc.code, exc.detail) from exc
                resident_brain._session_threads.clear()
                resident_brain._session_threads.update(brain._session_threads)
            # Commit input before waking the sole existing driver generation.
            driver = getattr(self.resident, role + '_driver')
            return after_owner_message(self.resident, driver, role, recorded)

    def wake_up(self, role='operator'):
        graph = self.service.graph
        with self.resident._lock:
            if graph.project != self.resident.service.graph.project:
                return False
            with graph.database.transaction(graph.scope) as conn:
                self._authorize(conn, write=True)
            return self.resident.wake_up(role)

    def reconfigure(self, *, force=False):
        graph = self.service.graph
        with self.resident._lock:
            with graph.database.transaction(graph.scope) as conn:
                self._authorize(conn, write=True)
            return self.resident.reconfigure(force=force)
