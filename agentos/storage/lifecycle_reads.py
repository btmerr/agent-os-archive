"""Complete Idea families in one caller-owned transaction, with no partial result."""

from agentos.errors import ServiceError
from agentos.graph import _node
from .database import StorageError
from .graph import NODE_COLUMNS


def component(tx, idea_id):
    anchor = tx.require(idea_id)
    if anchor.type != 'Idea':
        raise ServiceError('idea.lifecycle_invalid', idea_id)
    columns = ','.join('n.' + name for name in NODE_COLUMNS.split(','))
    query = """WITH RECURSIVE connected(id) AS (
      SELECT %s::text UNION
      SELECT adjacent.id FROM connected c CROSS JOIN LATERAL (
        SELECT dst AS id FROM graph_edges WHERE workspace_id=%s AND src=c.id
          AND kind='asserted' AND type='supersedes'
        UNION
        SELECT src AS id FROM graph_edges WHERE workspace_id=%s AND dst=c.id
          AND kind='asserted' AND type='supersedes') adjacent),
      family_edges AS MATERIALIZED (
        SELECT e.dst,e.project_id FROM graph_edges e JOIN connected c ON c.id=e.src
        WHERE e.workspace_id=%s AND e.kind='asserted' AND e.type='supersedes'),
      older AS (SELECT DISTINCT dst FROM family_edges),
      validity AS (SELECT coalesce(bool_or(project_id<>%s),false) AS mismatch FROM family_edges)
      SELECT """ + columns + """,older.dst IS NOT NULL AS older,validity.mismatch
      FROM connected c JOIN graph_nodes n ON n.workspace_id=%s AND n.id=c.id
      LEFT JOIN older ON older.dst=n.id CROSS JOIN validity ORDER BY n.id"""
    nodes, older = {}, set()
    # A server cursor bounds transfer/materialization per fetch. No caller sees
    # this result until every row has passed the complete-family checks.
    from uuid import uuid4
    with tx.conn.cursor(name='idea_family_' + uuid4().hex) as cursor:
        cursor.execute(query, (idea_id, tx.scope.workspace, tx.scope.workspace,
                               tx.scope.workspace, tx.project, tx.scope.workspace))
        while rows := cursor.fetchmany(1000):
            for row in rows:
                if row['project_id'] != tx.project or row['mismatch']:
                    raise StorageError('storage.idea_lifecycle_project_mismatch')
                node = _node(row)
                if node.type != 'Idea':
                    raise ServiceError('idea.lifecycle_invalid', node.id)
                nodes[node.id] = node
                if row['older']:
                    older.add(node.id)
    return nodes, older
