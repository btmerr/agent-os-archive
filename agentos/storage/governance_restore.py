"""Fence an inert restored installation through existing core recovery paths."""

from contextlib import contextmanager

from .database import Scope
from .governance_recovery import verify, fence, control_state


class _AdministrationTransaction:
    """Reuse one admin transaction; never create memberships or run workers."""
    def __init__(self, conn):
        self.conn = conn

    @contextmanager
    def transaction(self, scope):
        from psycopg.rows import dict_row
        before = self.conn.row_factory
        self.conn.row_factory = dict_row
        try:
            with self.conn.transaction():
                self.conn.execute('SET LOCAL search_path TO agentos,pg_catalog')
                self.conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                                  (str(scope.workspace), str(scope.principal)))
                yield self.conn
        finally:
            self.conn.row_factory = before


def fence_restored(conn, *, expected_head=None):
    """Caller has verified core histories in an isolated cluster with no workers.

    Existing principal IDs are retained as legacy project contexts, not fresh
    human approvals. The installation record attributes this operation to the
    recovery service/database administrator. Everything below commits together.
    """
    from psycopg.rows import dict_row
    from .bearer import CredentialAdmin
    from .recovery import fence_project

    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        if control_state(conn) is None:
            return None
        cursor.execute('SELECT position FROM agentos.installation_security_head WHERE singleton FOR UPDATE')
        verify(conn, expected_head=expected_head)
        workspaces = cursor.execute('SELECT id FROM agentos.workspaces ORDER BY id').fetchall()
        projects = cursor.execute('SELECT workspace_id,id FROM agentos.projects ORDER BY workspace_id,id').fetchall()
        contexts, without_context = [], []
        for project in projects:
            actor = cursor.execute("SELECT m.principal_id FROM agentos.memberships m JOIN agentos.principals p "
                "ON p.workspace_id=m.workspace_id AND p.id=m.principal_id WHERE m.workspace_id=%s AND m.project_id=%s "
                "AND NOT p.revoked AND m.role IN ('owner','writer') ORDER BY (m.role='owner') DESC,m.principal_id LIMIT 1",
                (project['workspace_id'], project['id'])).fetchone()
            if actor is None:
                without_context.append({'workspace': str(project['workspace_id']), 'project': str(project['id'])})
            else:
                contexts.append((Scope(project['workspace_id'], actor['principal_id']), project['id']))
        results = [fence_project(_AdministrationTransaction(conn), scope, project,
                                 reason='isolated identity restore; external outcomes require reconciliation')
                   for scope, project in contexts]
        legacy = [CredentialAdmin(conn, row['id']).fence() for row in workspaces]
        result = fence(conn, expected_head=expected_head)
        result.update(core_projects_fenced=len(results), legacy_credentials_fenced=sum(r['fenced_credentials'] for r in legacy),
                      effects_marked_ambiguous=sum(r['effects'] for r in results),
                      jobs_fenced=sum(r['jobs'] for r in results), core_fencing_complete=not without_context,
                      core_projects_without_context=without_context)
        return result
