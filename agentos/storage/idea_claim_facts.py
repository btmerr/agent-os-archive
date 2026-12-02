"""Snapshot-batched graph and job inputs for queued-Idea eligibility."""

import hashlib
import json

from .query_pages import complete_rows
from agentos.graph import _node, _edge, GraphError
from .database import StorageError
from .graph import NODE_COLUMNS
from .ideas import require_complete


# Only what queued-Idea eligibility reads: the supersedes lifecycle, the
# Conversations derived from it with their newer revisions, and what those
# Conversations propose. The complete component also follows every Event and
# Memory that derives from a Mission or another Event, so on the live graph it
# loaded the whole brain history on each backlog read (8-21 s, 2026-10-08).
ELIGIBILITY = """WITH RECURSIVE lifecycle(id) AS (SELECT unnest(%(ids)s::text[]) UNION
  SELECT adjacent.id FROM lifecycle c CROSS JOIN LATERAL (
    SELECT dst AS id FROM graph_edges WHERE workspace_id=%(w)s AND src=c.id AND kind='asserted' AND type='supersedes' UNION
    SELECT src AS id FROM graph_edges WHERE workspace_id=%(w)s AND dst=c.id AND kind='asserted' AND type='supersedes') adjacent),
conversations(id) AS (
  SELECT e.src FROM lifecycle l JOIN graph_edges e ON e.workspace_id=%(w)s AND e.dst=l.id
    AND e.kind='asserted' AND e.type='derived_from'
    JOIN graph_nodes n ON n.workspace_id=%(w)s AND n.id=e.src AND n.type='Conversation'
  UNION
  SELECT e.src FROM conversations c JOIN graph_edges e ON e.workspace_id=%(w)s AND e.dst=c.id
    AND e.kind='asserted' AND e.type='supersedes'
    JOIN graph_nodes n ON n.workspace_id=%(w)s AND n.id=e.src AND n.type='Conversation')
SELECT id FROM lifecycle UNION SELECT id FROM conversations UNION
SELECT e.dst FROM conversations c JOIN graph_edges e ON e.workspace_id=%(w)s AND e.src=c.id
  AND e.kind='asserted' AND e.type='proposes'"""


# Eligibility reads only a Conversation's status. Its full payload carries the
# planning transcript: on 2026-11-15 the 447 Conversations one board read
# reached held 404 MB, and decoding them grew the Brain past its 3 GB ceiling
# within a minute of each start. A payload PostgreSQL cannot represent keeps
# its original bytes.
#
# Reading even the status from query_payload decompresses the whole document:
# about 900 ms for 450 Conversations on the live core (2026-11-25), the top
# graph read by database time. The stored query_status digest answers it for
# the statuses eligibility compares, and for no status at all, without
# opening the document. A JSON null status also has no digest and reads as {}:
# eligibility reads the status with .get, which is None either way. Any other
# status still reads the document.
SLIM_STATUSES = ('failed', 'delivered')
SLIM_CONVERSATION = ("CASE WHEN type='Conversation' AND query_payload IS NOT NULL THEN CASE "
    "WHEN query_status IS NULL THEN convert_to('{}','UTF8') "
    + ''.join(f"WHEN query_status='{hashlib.md5(status.encode()).hexdigest()}' "
              f"THEN convert_to('{json.dumps({'status': status})}','UTF8') " for status in SLIM_STATUSES)
    + "ELSE convert_to(("
    "CASE WHEN query_payload ? 'status' THEN jsonb_build_object('status', query_payload->'status') "
    "ELSE '{}'::jsonb END)::text, 'UTF8') END ELSE payload END AS payload")
ELIGIBILITY_COLUMNS = NODE_COLUMNS.replace('payload,', SLIM_CONVERSATION + ',', 1)


class ClaimFacts:
    def __init__(self, tx, identities, *, eligibility=False):
        require_complete(tx)
        self.project = tx.project
        if eligibility:
            rows = list(complete_rows(tx.conn, ELIGIBILITY, {'ids': identities, 'w': tx.scope.workspace}))
        else:
            # Only Ideas, Conversations and Missions: the origin resolver needs
            # nothing else, and following the Events and Memories that derive
            # from Missions loaded the whole brain history on every board read.
            # On 2026-11-06 that grew the Brain driver to 7.5 GB until the
            # kernel killed it every few minutes, holding the journal lock.
            rows = list(complete_rows(tx.conn, "WITH RECURSIVE connected(id) AS (SELECT unnest(%s::text[]) UNION "
                "SELECT adjacent.id FROM connected c CROSS JOIN LATERAL ("
                "SELECT e.dst AS id FROM graph_edges e JOIN graph_nodes n ON n.workspace_id=e.workspace_id "
                "AND n.id=e.dst AND n.type IN ('Idea','Conversation','Mission') "
                "WHERE e.workspace_id=%s AND e.src=c.id AND e.kind='asserted' "
                "AND e.type IN ('supersedes','derived_from','proposes') UNION "
                "SELECT e.src AS id FROM graph_edges e JOIN graph_nodes n ON n.workspace_id=e.workspace_id "
                "AND n.id=e.src AND n.type IN ('Idea','Conversation','Mission') "
                "WHERE e.workspace_id=%s AND e.dst=c.id AND e.kind='asserted' "
                "AND e.type IN ('supersedes','derived_from','proposes')) adjacent) SELECT id FROM connected",
                (identities, tx.scope.workspace, tx.scope.workspace)))

        ids = [row['id'] for row in rows]
        columns = ELIGIBILITY_COLUMNS if eligibility else NODE_COLUMNS
        records = list(complete_rows(tx.conn, f'SELECT {columns} FROM graph_nodes WHERE workspace_id=%s AND id=ANY(%s)',
            (tx.scope.workspace, ids)))
        self.nodes = {row['id']: _node(row) for row in records}
        self.projects = {row['id']: row['project_id'] for row in records}
        edges = list(complete_rows(tx.conn, "SELECT * FROM graph_edges WHERE workspace_id=%s AND kind='asserted' "
            "AND type IN ('supersedes','derived_from','proposes') AND src=ANY(%s) ORDER BY id",
            (tx.scope.workspace, ids)))

        self.incoming, self.outgoing = {}, {}
        for row in edges:
            self.incoming.setdefault(row['dst'], []).append(row)
            self.outgoing.setdefault(row['src'], []).append(row)
        self.states = {row['id']: row['state'] for row in tx.conn.execute(
            'SELECT id,state FROM missions WHERE workspace_id=%s AND project_id=%s AND id=ANY(%s)',
            (tx.scope.workspace, tx.project, ids))}
        self.jobs = list(complete_rows(tx.conn, "SELECT j.id,j.association_id,a.status FROM jobs j LEFT JOIN job_attempts a "
            "ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt "
            "WHERE j.workspace_id=%s AND j.association_type='idea' AND j.association_id=ANY(%s) "
            "AND (a.status IS NULL OR a.status NOT IN ('done','error'))",
            (tx.scope.workspace, ids)))
        unknown = list(complete_rows(tx.conn, "SELECT j.association_id FROM job_current j JOIN job_attempts a "
            "ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt "
            "WHERE j.workspace_id=%s AND j.association_type='idea' AND j.association_id=ANY(%s) "
            "AND a.error_code='worker_outcome_unknown'", (tx.scope.workspace, ids)))

        self.unknown = {row['association_id'] for row in unknown}

    def require(self, identity):
        if identity not in self.nodes or self.projects[identity] != self.project:
            raise GraphError('graph.node_missing', identity)
        return self.nodes[identity]

    def lifecycle_edges(self, identity):
        rows = {row['id']: row for row in self.incoming.get(identity, []) + self.outgoing.get(identity, [])
                if row['type'] == 'supersedes' and row['src'] in self.nodes and row['dst'] in self.nodes}
        return [{**row, 'source_project': self.projects[row['src']], 'target_project': self.projects[row['dst']]}
                for row in rows.values()]

    def neighbors(self, identity, *, edge_type, direction='out'):
        self.require(identity)
        rows = (self.incoming if direction == 'in' else self.outgoing).get(identity, [])
        target = 'src' if direction == 'in' else 'dst'
        result = [(_edge(row), self.nodes[row[target]]) for row in rows if row['type'] == edge_type
                  and row['project_id'] == self.project and self.projects.get(row[target]) == self.project]

        return result

    def active_job(self, identities, exempt_job_id):
        return next((row for row in self.jobs if row['association_id'] in identities and row['id'] != exempt_job_id), None)
