"""Resumable maintenance pages with append-only, project-scoped checkpoints."""

from dataclasses import dataclass
import hashlib
import json
import re
import math

from .query_documents import read_scope
from .database import StorageError

EFFECT = 'maintenance_sweep_page'
PAGE_SIZE = 1000


def _latest(conn, graph, name):
    return conn.execute("SELECT id,query_payload AS payload FROM graph_nodes "
        "WHERE workspace_id=%s AND project_id=%s AND type='Receipt' "
        "AND query_effect=md5(%s) AND query_payload->>'effect'=%s "
        "AND query_payload->>'name'=%s ORDER BY source_order DESC LIMIT 1",
        (graph.scope.workspace, graph.project, EFFECT, EFFECT, name)).fetchone()


@dataclass
class SweepPage:
    graph: object
    name: str
    query_digest: str
    checkpoint: str | None
    horizon: str | None
    items: list
    after: str | None
    remaining: bool

    def finish(self):
        """Advance only after processing; a lost attempt repeats an idempotent page.

        Most ticks find nothing to advance. Decide that under a snapshot that
        refuses a reader exactly as the writer would, and take the workspace
        commit-order lock only to record a new checkpoint (two idle watchdog
        pages per driver tick were 70% of all commit-order locks, 2026-10-08).
        The writer repeats the decision before it records anything.
        """
        if not self.graph.database.transaction_active:
            from .database import writer_snapshot
            with writer_snapshot(self.graph.database, self.graph.scope, self.graph.project) as conn:
                decided = self._decided(_latest(conn, self.graph, self.name))
            if decided is not None:
                return decided
        with self.graph.transaction() as tx:
            previous = _latest(tx.conn, self.graph, self.name)
            decided = self._decided(previous)
            if decided is not None:
                return decided
            tx.put_node('Receipt', self._payload(), {'creator': 'agentos-maintenance'})
        return True

    def _payload(self):
        return {'effect': EFFECT, 'name': self.name,
            'query_digest': self.query_digest, 'horizon': self.horizon,
            'after': self.after, 'remaining': self.remaining,
            'processed': len(self.items)}

    def _decided(self, previous):
        """False if another attempt moved the checkpoint, True if nothing changes, else None."""
        if (previous['id'] if previous else None) != self.checkpoint:
            return False
        if not self.items and not (previous and previous['payload'].get('after')):
            return True
        if previous and previous['payload'] == self._payload():
            return True
        return None


class SweepRows(list):
    """Rows plus explicit remainder; processing owns checkpoint advancement."""
    def __init__(self, page, rows):
        super().__init__(rows)
        self.page = page

    @property
    def remaining(self):
        return self.page.remaining

    def finish(self):
        return self.page.finish()


def read_page(graph, name, query, parameters=(), *, key='id', time_parameters=()):
    """Page a trusted scoped SELECT by a unique text key; never an authority check."""
    if (not isinstance(name, str) or not name or len(name) > 200
            or not isinstance(key, str) or not re.fullmatch(r'[a-z_][a-z0-9_]*', key)):
        raise ValueError('storage.invalid_sweep')
    if any(type(index) is not int or not 0 <= index < len(parameters)
           or type(parameters[index]) not in (int, float) or not math.isfinite(parameters[index])
           for index in time_parameters):
        raise ValueError('storage.invalid_sweep_clock')
    # Time eligibility is re-evaluated on each page. Items newly eligible behind
    # the cursor are visited next cycle; a moving clock must not reset to page 1.
    binding = [None if index in time_parameters else value for index, value in enumerate(parameters)]
    digest = hashlib.sha256(json.dumps([query, key, binding, time_parameters], default=str).encode()).hexdigest()
    with read_scope(graph) as conn:
        prior = _latest(conn, graph, name)
        payload = prior['payload'] if prior and prior['payload'].get('query_digest') == digest else {}
        after = payload.get('after')
        horizon = payload.get('horizon') if after else None
        if after is not None and (not isinstance(after, str) or not isinstance(horizon, str)):
            raise StorageError('storage.sweep_checkpoint_invalid')
        if horizon is None:
            # A new sweep reads its first page unbounded. When that is every
            # row, its last key is the horizon and the query runs once: the
            # watchdog's reminder sweep ran its 0.3-0.9 s query twice per
            # tick, once only for this maximum (2026-11-27). One snapshot
            # holds both reads, so a longer sweep bounds the same rows.
            rows = conn.execute(f'SELECT * FROM ({query}) candidates ORDER BY {key} LIMIT %s',
                                (*parameters, PAGE_SIZE + 1)).fetchall()
            horizon = (rows[-1][key] if rows else None) if len(rows) <= PAGE_SIZE else conn.execute(
                f'SELECT max({key}) AS horizon FROM ({query}) candidates', parameters).fetchone()['horizon']
        else:
            rows = conn.execute(f'SELECT * FROM ({query}) candidates WHERE (%s::text IS NULL OR {key}>%s) '
                f'AND {key}<=%s ORDER BY {key} LIMIT %s',
                (*parameters, after, after, horizon, PAGE_SIZE + 1)).fetchall()
    more = len(rows) > PAGE_SIZE
    items = rows[:PAGE_SIZE]
    return SweepPage(graph, name, digest, prior['id'] if prior else None, horizon,
                     items, items[-1][key] if more else None, more)


def mission_page(service, name, states):
    graph = service.graph
    page = read_page(graph, f'{name}:{service.registry.host}:{service.registry.epoch}',
        'SELECT id FROM missions WHERE workspace_id=%s AND project_id=%s AND state=ANY(%s)',
        (graph.scope.workspace, graph.project, list(states)))
    ids = [item['id'] for item in page.items]
    return page, graph.mission_rows(mission_ids=ids, limit=PAGE_SIZE, tolerate_missing=True) if ids else []
