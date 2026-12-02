"""Append-only cache epochs: old derived edges remain stored but cease serving."""

from .journal import append

KIND = 'graph.derived_cache_reset'


def reset(tx, method):
    if not isinstance(method, str) or not method or len(method) > 200:
        raise ValueError('storage.derived_method_invalid')
    head = tx._heads()
    stream = f'derived-cache:{tx.project}:{method}'
    previous = tx.conn.execute('SELECT version FROM journal WHERE workspace_id=%s AND stream=%s '
        'ORDER BY version DESC LIMIT 1', (tx.scope.workspace, stream)).fetchone()
    append(tx.conn, tx.scope, tx.project, stream=stream, version=previous['version'] + 1 if previous else 0,
        kind=KIND, payload={'method': method, 'through_edge': head['edge_position']})
