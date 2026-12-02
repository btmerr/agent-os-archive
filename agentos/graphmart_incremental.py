"""Refresh changed graph components while retaining unchanged analytical rows."""

from collections import defaultdict
import hashlib
import json
import sqlite3
import sys
from contextlib import closing


TABLE_KEYS = {'nodes': 'node_id', 'missions': 'mission_id', 'runs': 'run_id',
              'reviews': 'review_id', 'decisions': 'decision_id', 'events': 'event_id',
              'receipts': 'receipt_id', 'memories': 'memory_id'}


def seed(output, mart, root, sources):
    """Reuse a compatible private mart; otherwise start a complete fresh build."""
    if not output.is_file():
        return False
    with closing(sqlite3.connect(output.as_uri() + '?mode=ro', uri=True)) as previous:
        try:
            metadata = dict(previous.execute('SELECT key,value FROM mart_metadata'))
            epochs = dict(previous.execute('SELECT epoch,sha256 FROM epochs'))
            compatible = (metadata.get('extractor_version') == '2'
                and metadata.get('source_state_root') == str(root)
                and set(epochs) == {source.epoch for source in sources}
                and all(epochs[source.epoch] == source.sha256 for source in sources[:-1])
                and previous.execute('PRAGMA integrity_check').fetchone()[0] == 'ok')
        except sqlite3.Error:
            return False
        if not compatible:
            return False
        previous.backup(mart)
    mart.execute('DELETE FROM mart_metadata')
    return True


def _digest(values):
    return hashlib.sha256(repr(tuple(values)).encode()).digest()


def _references(value, identities):
    if isinstance(value, str):
        if value in identities:
            yield sys.intern(value)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _references(item, identities)
    elif isinstance(value, list):
        for item in value:
            yield from _references(item, identities)


def changed_component(mart, epoch, source, states):
    """Changed node and edge ids of one epoch, with every node connected to them.

    Includes late relationships, removals, payload references and state changes.
    ``(None, None)`` means the mart holds nothing of this epoch, so every row is
    new. Rows are streamed from ``source`` and compared by digest: memory grows
    with identities and references, not payload bytes (the core's 2.7 GB graph
    failed with MemoryError when every payload was held, 2026-11-07).
    """
    if not any(mart.execute(f'SELECT 1 FROM {table} WHERE epoch=? LIMIT 1', (epoch,)).fetchone()
               for table in ('nodes', 'edges', 'missions')):
        return None, None
    intern = sys.intern
    previous = {intern(row[0]): _digest(row[1:]) for row in mart.execute(
        'SELECT node_id,node_type,payload_json,provenance_json,digest,created_at FROM nodes WHERE epoch=?', (epoch,))}
    current = {intern(row[0]): _digest(row[1:]) for row in source.execute(
        'SELECT id,type,payload,provenance,digest,created_at FROM nodes')}
    changed = {key for key in previous.keys() | current.keys() if previous.get(key) != current.get(key)}
    identities = previous.keys() | current.keys()
    del previous, current
    old_states = dict(mart.execute('SELECT mission_id,final_state FROM missions WHERE epoch=?', (epoch,)))
    changed.update(key for key in old_states.keys() | states.keys() if old_states.get(key) != states.get(key))
    old_edges = {row[0]: _digest(row[1:]) for row in mart.execute(
        'SELECT edge_id,src,dst,edge_type,edge_kind,created_at FROM edges WHERE epoch=?', (epoch,))}
    new_edges = {row[0]: _digest(row[1:]) for row in source.execute(
        'SELECT id,src,dst,type,kind,created_at FROM edges')}
    changed_edges = {key for key in old_edges.keys() | new_edges.keys() if old_edges.get(key) != new_edges.get(key)}
    del old_edges, new_edges
    neighbors = defaultdict(set)
    for connection, query, parameters in (
            (mart, 'SELECT edge_id,src,dst FROM edges WHERE epoch=?', (epoch,)),
            (source, 'SELECT id,src,dst FROM edges', ())):
        for key, left, right in connection.execute(query, parameters):
            left, right = intern(left), intern(right)
            neighbors[left].add(right)
            neighbors[right].add(left)
            if key in changed_edges:
                changed.update((left, right))
    for connection, query, parameters in (
            (mart, 'SELECT node_id,payload_json,provenance_json FROM nodes WHERE epoch=?', (epoch,)),
            (source, 'SELECT id,payload,provenance FROM nodes', ())):
        for key, *encoded in connection.execute(query, parameters):
            key = intern(key)
            for text in encoded:
                for target in _references(json.loads(text), identities):
                    neighbors[key].add(target)
                    neighbors[target].add(key)
    pending = list(changed)
    while pending:
        for target in neighbors[pending.pop()] - changed:
            changed.add(target)
            pending.append(target)
    for table, key in TABLE_KEYS.items():
        mart.executemany(f'DELETE FROM {table} WHERE epoch=? AND {key}=?', ((epoch, identity) for identity in changed))
    mart.executemany('DELETE FROM edges WHERE epoch=? AND edge_id=?', ((epoch, identity) for identity in changed_edges))
    return changed, changed_edges
