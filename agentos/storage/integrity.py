"""Scoped access to whole-workspace graph proofs with explicit coverage and age."""

from contextlib import ExitStack
from copy import deepcopy
from threading import Lock

from .database import budgeted, require_project
from .graph import extend, verify_with_state as verify


class IntegrityReader:
    def __init__(self, graph):
        self.graph = graph
        self._lock = Lock()
        self._cached = None
        self._identity = None
        self._resume = None

    def _token(self, conn):
        row = conn.execute("SELECT j.position,g.node_position,g.edge_position FROM journal_heads j JOIN graph_heads g "
                           "ON g.workspace_id=j.workspace_id WHERE j.workspace_id=%s", (self.graph.scope.workspace,)).fetchone()
        return row["position"], row["node_position"], row["edge_position"]

    def token(self):
        with self.graph.database.transaction(self.graph.scope) as conn:
            require_project(conn, self.graph.scope, self.graph.project)
            return self._token(conn)

    def observation(self):
        """Never verify or wait for verification in a collection request."""
        graph = self.graph
        with graph.database.transaction(graph.scope, snapshot=not graph.database.transaction_active) as conn:
            require_project(conn, graph.scope, graph.project)
            complete = conn.execute("SELECT agentos.workspace_visibility_complete() AS complete").fetchone()['complete']
            if not complete:
                return dict(healthy=False, available=False, stale=True, scope='workspace',
                            reason='workspace_visibility_incomplete')
            token = self._token(conn)
        observations = graph.database.integrity_observations
        result = observations.observed(graph.scope.workspace, token)
        observations.schedule(self)
        return result

    def schedule(self):
        self.graph.database.integrity_observations.schedule(self)

    def nodes(self, node_ids):
        ids = [identity for identity in node_ids if isinstance(identity, str)]
        graph, found = self.graph, {}
        with graph.database.transaction(graph.scope, snapshot=not graph.database.transaction_active) as conn:
            require_project(conn, graph.scope, graph.project)
            for start in range(0, len(ids), 500):
                rows = conn.execute('SELECT id,type,digest,chain_hash,created_at FROM graph_nodes '
                    'WHERE workspace_id=%s AND project_id=%s AND id=ANY(%s)',
                    (graph.scope.workspace, graph.project, ids[start:start + 500])).fetchall()
                found.update((row['id'], row) for row in rows)
        return [found[identity] for identity in ids if identity in found]

    def read(self, *, refresh=False):
        graph = self.graph
        if graph.database.transaction_active:
            # Writer-held graph state is stable, but not committed. Never
            # publish it into the shared observation cache or wait on a reader
            # lock while holding the workspace writer lock.
            with graph.database.transaction(graph.scope) as conn:
                isolation = conn.execute('SHOW transaction_isolation').fetchone()['transaction_isolation']
                require_project(conn, graph.scope, graph.project, write=isolation not in {'repeatable read', 'serializable'})
                if not conn.execute('SELECT workspace_visibility_complete() AS complete').fetchone()['complete']:
                    return {'healthy': False, 'available': False, 'scope': 'workspace',
                            'reason': 'workspace_visibility_incomplete'}
                raw, _ = verify(conn, graph.scope.workspace)
                token = self._token(conn)
                return {**_public_report(raw), 'verified_token': token, 'current_token': token,
                        'stale': False, 'verified_at': conn.execute('SELECT clock_timestamp()::text AS at').fetchone()['at']}
        with self._lock:
            with graph.database.read_snapshot(graph.scope) as conn:
                require_project(conn, graph.scope, graph.project)
                complete = conn.execute("SELECT agentos.workspace_visibility_complete() AS complete").fetchone()["complete"]
                if not complete:
                    return {"healthy": False, "available": False, "scope": "workspace",
                            "reason": "workspace_visibility_incomplete"}
                identity = (graph.database.cache_identity, graph.scope, graph.project)
                token = self._token(conn)
                changed = refresh or self._cached is None or self._identity != identity
                report = self._cached
                if changed:
                    raw, state = verify(conn, graph.scope.workspace)
                    report = {**_public_report(raw), "verified_token": token,
                              "verified_at": conn.execute("SELECT clock_timestamp()::text AS at").fetchone()["at"]}
            # A fenced reader revalidates its live claim on context exit.
            # Do not publish even a private cached proof before that succeeds.
            if changed:
                self._cached, self._identity = report, identity
                self._resume = state if raw["healthy"] else None
                graph.database.integrity_observations.publish(graph.scope.workspace, report)
            return {**deepcopy(report), "current_token": token, "stale": report["verified_token"] != token}

    def observe(self, observer):
        """Background refresh: extend retained proof, or full-scan when due."""
        graph = self.graph
        if graph.database.transaction_active:
            # Writer-held state is not committed. Do not publish, touch, or
            # replace shared observation evidence from this snapshot.
            return
        identity = (graph.database.cache_identity, graph.scope, graph.project)
        pending = None
        stack = ExitStack()
        stack.enter_context(budgeted("report"))
        try:
            with graph.database.read_snapshot(graph.scope) as conn:
                require_project(conn, graph.scope, graph.project)
                complete = conn.execute("SELECT agentos.workspace_visibility_complete() AS complete").fetchone()["complete"]
                if complete:
                    pending = self._observe_snapshot(conn, observer, identity)
                stack.close()
        finally:
            stack.close()
        if pending is not None:
            pending()

    def _observe_snapshot(self, conn, observer, identity):
        graph = self.graph
        token = self._token(conn)
        action, resume, *rest = observer.plan(identity, token)
        epoch = rest[0] if rest else 0
        if action == "skip":
            return lambda: observer.touch(graph.scope.workspace)
        if action == "hold":
            return None
        if action == "verify":
            observer.mark_full(identity, graph.scope.workspace)
        observer.acquired(conn)
        try:
            raw, state = (extend(conn, graph.scope.workspace, resume) if action == "extend"
                          else verify(conn, graph.scope.workspace, cancelled=observer.is_closed))
        finally:
            observer.released()
        report = {**_public_report(raw), "verified_token": token,
                  "verified_at": conn.execute("SELECT clock_timestamp()::text AS at").fetchone()["at"]}
        retained = state if raw["healthy"] else None
        return lambda: observer.commit(identity, graph.scope.workspace, report, retained, token, epoch)

    def snapshot(self, conn):
        """A proof for the caller's committed read snapshot, at its own token.

        Collection pages must bind rows, count, and proof to one MVCC
        snapshot; a fresh transaction would see later commits and could bind
        rows to a token they were not read at. The proof reuses the cached
        one when the snapshot is at its token, extends it over rows the
        snapshot appended after it, and otherwise rehashes every row. Nothing
        is written: a read snapshot refuses writes. Returns ``(report, token)``.
        """
        graph = self.graph
        require_project(conn, graph.scope, graph.project)
        if not conn.execute("SELECT agentos.workspace_visibility_complete() AS complete").fetchone()["complete"]:
            return {"healthy": False, "available": False, "scope": "workspace",
                    "reason": "workspace_visibility_incomplete"}, None
        with self._lock:
            token = self._token(conn)
            return self._at_token(conn, token), token

    def _at_token(self, conn, token):
        graph = self.graph
        identity = (graph.database.cache_identity, graph.scope, graph.project)
        cached = self._cached if self._identity == identity else None
        if cached is not None and cached["healthy"] and cached["verified_token"] == token:
            return {**deepcopy(cached), "current_token": token, "stale": False}
        raw, state = verify(conn, graph.scope.workspace, resume=self._resume_before(cached, token))
        report = {**_public_report(raw), "verified_token": token,
                  "verified_at": conn.execute("SELECT clock_timestamp()::text AS at").fetchone()["at"]}
        # Never replace a newer proof with an older snapshot's.
        if cached is None or cached["verified_token"] < token:
            self._cached, self._identity = report, identity
            self._resume = state if raw["healthy"] else None
            graph.database.integrity_observations.publish(graph.scope.workspace, report)
        return {**deepcopy(report), "current_token": token, "stale": False}

    def _resume_before(self, cached, token):
        """The retained healthy tail, only when this snapshot is at or past it."""
        resume = self._resume if cached is not None and cached["healthy"] else None
        if resume is not None and (resume["node_position"] > token[1] or resume["edge_id"] > token[2]):
            return None
        return resume

    def current(self):
        """A proof at the current workspace token without re-hashing history.

        Interactive guarded reads need a verdict for the graph as it is now.
        Re-verifying every row per read cost 15 s and a full core per mission
        detail on a 68k-node workspace (2026-09-14). When the token has not
        moved the cached proof already is that verdict; when rows were
        appended, the cached chain tails are extended over only those rows.
        Tampering with rows already verified is the periodic full scan's job
        (Observations, FULL_SCAN_SECONDS) and :meth:`read` with refresh.
        """
        graph = self.graph
        if graph.database.transaction_active:
            return self.read(refresh=True)
        with self._lock:
            with graph.database.read_snapshot(graph.scope) as conn:
                require_project(conn, graph.scope, graph.project)
                complete = conn.execute("SELECT agentos.workspace_visibility_complete() AS complete").fetchone()["complete"]
                if not complete:
                    return {"healthy": False, "available": False, "scope": "workspace",
                            "reason": "workspace_visibility_incomplete"}
                identity = (graph.database.cache_identity, graph.scope, graph.project)
                token = self._token(conn)
                cached = self._cached if self._identity == identity else None
                # A broken proof is never final at any token: a repaired row
                # moves no position, so the next current read scans in full.
                if cached is not None and cached["healthy"] and cached["verified_token"] == token:
                    return {**deepcopy(cached), "current_token": token, "stale": False}
                if cached is not None and cached["healthy"] and self._resume is not None:
                    raw, state = extend(conn, graph.scope.workspace, self._resume)
                else:
                    raw, state = verify(conn, graph.scope.workspace)
                report = {**_public_report(raw), "verified_token": token,
                          "verified_at": conn.execute("SELECT clock_timestamp()::text AS at").fetchone()["at"]}
            self._cached, self._identity = report, identity
            self._resume = state if raw["healthy"] else None
            graph.database.integrity_observations.publish(graph.scope.workspace, report)
            return {**deepcopy(report), "current_token": token, "stale": False}


def _public_report(raw):
    return {'healthy': bool(raw['healthy']), 'available': True, 'scope': 'workspace',
            'head_equal': bool(raw['head_equal']),
            'first_break': None if raw['healthy'] else 'workspace_integrity_failed',
            **{dimension: {key: value for key, value in raw[dimension].items()
                          if key in {'healthy', 'checked_count', 'grandfathered_count'}}
               for dimension in ('payload_chain', 'envelope_chain', 'edge_chain')}}
