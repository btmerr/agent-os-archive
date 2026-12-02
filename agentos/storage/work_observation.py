"""Snapshot-exact Work references with incremental inputs and page-first reads."""

from bisect import bisect_left
from contextvars import Context
from threading import Lock, Thread

from agentos.intent_trace import WORK_LIFECYCLE_EDGES
from .database import StorageError, require_project
from .read_budget import in_request
from .work_reads import facts, dependency_key, hydrate, hydration


def boundary_key(boundary):
    return boundary['snapshot_node_rowid'], boundary['snapshot_edge_id']


def build_result(product, boundary, inputs):
    g = product._work_graph(boundary, native_facts=inputs)
    records, total, _ = product._list_candidates(10000, snapshot=boundary, prepared=g, load_rows=False)
    records.sort(key=lambda row: (row['updated_at'], row['work_id']))
    return records, [(row['updated_at'], row['work_id']) for row in records], total, g


class WorkObservations:
    def __init__(self):
        self.lock = Lock()
        self.build_lock = Lock()
        self.entries = {}
        # Cold hydration progress per project, read only under build_lock and
        # never published: a failed page leaves it for the next build.
        self.partials = {}
        self.closed = False
        self.thread = None

    def _cached(self, product, version):
        entry = self.entries.get((product.graph.scope, product.graph.project))
        return entry['versions'].get(version) if entry else None

    def context(self, product, boundary, *, current=True):
        graph = product.graph
        if graph.database.transaction_active:
            # A surrounding command may still roll back. Its provisional
            # nodes and positions must never enter a process-shared cache.
            return build_result(product, boundary, facts(graph, boundary, WORK_LIFECYCLE_EDGES))
        with graph.database.read_snapshot(graph.scope) as conn:
            require_project(conn, graph.scope, graph.project)
            version = dependency_key(graph, boundary)
            with self.lock:
                result = self._cached(product, version)
                if result is not None:
                    return result
        if not in_request():
            return self._build(product, boundary, current=current)
        self.schedule(product, boundary, current=current)
        raise StorageError('storage.work_projection_pending')

    def schedule(self, product, boundary, *, current=True):
        version = dependency_key(product.graph, boundary)
        with self.lock:
            if self.closed or self._cached(product, version) is not None:
                return
            if self.thread is not None and self.thread.is_alive():
                return
            self.thread = Thread(target=Context().run, args=(self._background, product, boundary, current),
                                 name='work-observation', daemon=True)
            try:
                self.thread.start()
            except (RuntimeError, OSError):
                self.thread = None

    def _background(self, product, boundary, current):
        try:
            self._build(product, boundary, current=current)
        except Exception:
            # A failed refresh never publishes an incomplete membership map.
            pass

    def _build(self, product, boundary, *, current=True):
        graph = product.graph
        key, requested = (graph.scope, graph.project), boundary_key(boundary)
        version = dependency_key(graph, boundary)
        # Full initial hydration is outside HTTP. Subsequent builds fetch only
        # new Work nodes, lifecycle edges and workflow activity. Unrelated
        # graph additions reuse the existing membership and sorted references.
        with self.build_lock:
            with self.lock:
                if self.closed:
                    raise StorageError('storage.work_projection_closed')
                cached = self._cached(product, version)
                if cached is not None:
                    return cached
                entry = self.entries.get(key)
            prior = entry if entry and 'boundary' in entry and all(a <= b for a, b in zip(entry['boundary'], requested)) else None
            after = dict(zip(('snapshot_node_rowid', 'snapshot_edge_id'), prior['boundary'])) if prior else None
            if prior:
                additions = facts(graph, boundary, WORK_LIFECYCLE_EDGES, after=after)
            else:
                additions = self._hydrate(graph, key, boundary)
            changed = any(additions)
            if prior:
                old_nodes, old_edges, old_activity = prior['facts']
                new_nodes, new_edges, new_activity = additions
                activity = dict(old_activity)
                for identity, stamp in new_activity.items():
                    activity[identity] = max(activity.get(identity, ''), stamp)
                inputs = (old_nodes + new_nodes, old_edges + new_edges, activity)
            else:
                inputs = additions
            if prior and not changed:
                result = prior['result']
            else:
                result = build_result(product, boundary, inputs)
            # Recheck access after building before publication. A later cache
            # read performs its own check, so revocation cannot reuse a view.
            with graph.database.read_snapshot(graph.scope) as conn:
                require_project(conn, graph.scope, graph.project)
            with self.lock:
                if self.closed:
                    raise StorageError('storage.work_projection_closed')
                if entry is None:
                    if len(self.entries) >= 4:
                        self.entries.pop(next(iter(self.entries)))
                    entry = self.entries[key] = {'versions': {}}
                versions = entry['versions']
                # Each version holds a full Work record list and its prepared
                # graph. Eight per project kept up to 32 copies resident in
                # serve (2026-10-07 heap review); two cover the current
                # snapshot and one in-flight pager.
                if len(versions) >= 2:
                    versions.pop(next(iter(versions)))
                versions[version] = result
                if current and (prior or 'boundary' not in entry or all(a <= b for a, b in zip(entry['boundary'], requested))):
                    entry.update(boundary=requested, facts=inputs, result=result)
                if not prior:
                    self.partials.pop(key, None)
            return result

    def _hydrate(self, graph, key, boundary):
        """Cold inputs at boundary, continuing any unpublished partial below it."""
        requested = boundary_key(boundary)
        partial = self.partials.get(key)
        if partial is None or not all(a <= b for a, b in zip(boundary_key(partial['boundary']), requested)):
            # Pages read up to a later boundary hold rows this one excludes.
            if partial is None and len(self.partials) >= 4:
                self.partials.pop(next(iter(self.partials)))
            partial = self.partials[key] = hydration(boundary)
        nodes, edges, activity = hydrate(graph, partial, WORK_LIFECYCLE_EDGES)
        if boundary_key(partial['boundary']) == requested:
            return nodes, edges, activity
        # Finish the partial's own boundary, then add the newer history once.
        new_nodes, new_edges, new_activity = facts(graph, boundary, WORK_LIFECYCLE_EDGES, after=partial['boundary'])
        activity = dict(activity)
        for identity, stamp in new_activity.items():
            activity[identity] = max(activity.get(identity, ''), stamp)
        return nodes + new_nodes, edges + new_edges, activity

    def close(self):
        with self.lock:
            self.closed = True
            thread = self.thread
        if thread is not None:
            thread.join()


def select(product, boundary, limit, cursor_key):
    records, keys, total, g = product.graph.database.work_observations.context(product, boundary, current=cursor_key is None)
    end = len(records) if cursor_key is None else bisect_left(keys, cursor_key)
    return list(reversed(records[max(0, end-limit-1):end])), total, {'graph': g, 'row_by_mission': {}}


def context(product, boundary):
    return product.graph.database.work_observations.context(product, boundary)[3]


def schedule(service):
    from agentos.work_product import WorkProduct
    try:
        product = WorkProduct(service)
        service.graph.database.work_observations.schedule(product, product._snapshot())
    except Exception:
        pass
