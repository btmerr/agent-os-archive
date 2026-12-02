"""Batch advisory thread relationships within the caller's project snapshot."""

from agentos.graph import _node
from .database import StorageError
from .graph import NODE_COLUMNS
from .query_documents import read_scope
from .query_pages import complete_rows
from types import SimpleNamespace


def repository_filter(repo_root, same_repository):
    """Resolve each path once in this view, never across requests or grants."""
    from functools import cache
    from pathlib import Path
    from agentos.repo_identity import RepositoryIdentityError

    def same_scope(value):
        if same_repository is not None:
            try:
                return bool(same_repository(value, repo_root))
            except (RepositoryIdentityError, OSError, RuntimeError, ValueError):
                return False
        try:
            return str(Path(str(value)).resolve()) == repo_root
        except (OSError, RuntimeError, ValueError):
            return str(value) == repo_root

    cached_scope = cache(same_scope)

    def in_scope(value, *, allow_legacy=False):
        if value is None:
            return allow_legacy
        return cached_scope(value) if isinstance(value, str) else same_scope(value)

    return in_scope


def thread_sources(graph, events, in_scope, included):
    processing = {'operator_brain.' + kind for kind in (
        'chat_processing', 'chat_reply', 'chat_rejected', 'decision', 'action', 'action_stale')}
    without_sources = {'operator_brain.' + kind for kind in (
        'branch_activated', 'owner_chat', 'owner_follow_up', 'owner_steer')}
    selected = [node for node in events if included(node.payload) and (
        node.payload.get('kind') in processing or (
            node.payload.get('kind') not in without_sources
            and in_scope(node.payload.get('repo_root'), allow_legacy=True)))]
    return related_nodes(graph, selected, 'derived_from', source_refs=True)


def related_nodes(graph, nodes, edge_type, *, direction='out', source_refs=False):
    anchor, target = ('src', 'dst') if direction == 'out' else ('dst', 'src')
    if direction not in ('out', 'in'):
        raise ValueError('storage.invalid_traversal')
    identities = list(dict.fromkeys(n.id for n in nodes))
    result, decoded = {identity: [] for identity in identities}, {}
    with read_scope(graph) as conn:
        for offset in range(0, len(identities), 128):
            batch = identities[offset:offset + 128]
            rows = list(complete_rows(conn, f"SELECT chosen.id AS anchor,pair.target FROM unnest(%s::text[]) chosen(id) "
                "CROSS JOIN LATERAL (SELECT e.id AS edge_id,n.id AS target FROM graph_edges e JOIN graph_nodes n "
                f"ON n.workspace_id=e.workspace_id AND n.project_id=e.project_id AND n.id=e.{target} "
                f"WHERE e.workspace_id=%s AND e.project_id=%s AND e.{anchor}=chosen.id "
                "AND e.kind='asserted' AND e.type=%s ORDER BY e.id) pair ORDER BY chosen.id,pair.edge_id",
                (batch, graph.scope.workspace, graph.project, edge_type)))
            targets = {row['target'] for row in rows} - decoded.keys()
            for row in rows:
                result[row['anchor']].append(row['target'])
            if targets:
                # Thread rendering needs only ids and Event kinds. In
                # particular it must not deserialize entire planning histories
                # or Mission proof packs merely to find an in_reply_to link.
                columns = ("id,type,CASE WHEN type='Event' THEN "
                    "convert_from(payload,'UTF8')::jsonb->>'kind' END AS event_kind"
                    if source_refs else NODE_COLUMNS)
                fetched = conn.execute(f'SELECT {columns} FROM graph_nodes '
                    'WHERE workspace_id=%s AND project_id=%s AND id=ANY(%s)',
                    (graph.scope.workspace, graph.project, list(targets))).fetchall()
                decoded.update((row['id'], SimpleNamespace(id=row['id'], type=row['type'],
                    payload={'kind': row['event_kind']}) if source_refs else _node(row)) for row in fetched)
    return {identity: [decoded[target] for target in targets] for identity, targets in result.items()}
