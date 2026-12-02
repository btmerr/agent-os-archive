"""Explicit identity/catalog operations using a separate administration connection."""

from uuid import UUID, uuid4

from .catalog import row, record


def _identity(value):
    if value is None:
        return uuid4()
    if not isinstance(value, UUID):
        raise ValueError('storage.catalog_identity_invalid')
    return value


class IdentityAdmin:
    """No inferred email aliases, automatic memberships, or credential changes."""

    def __init__(self, conn):
        self.conn = conn

    def workspace(self, name: str, *, identity=None) -> UUID:
        identity = _identity(identity)
        with self.conn.transaction():
            self.conn.execute("INSERT INTO agentos.workspaces VALUES(%s,%s)", (identity, name))
            self.conn.execute("INSERT INTO agentos.journal_heads(workspace_id) VALUES(%s)",
                              (identity,))
            self.conn.execute("INSERT INTO agentos.graph_heads(workspace_id) VALUES(%s)", (identity,))
            record(self.conn, identity, "workspaces", None, row(self.conn, identity, "workspaces", id=identity))
        return identity

    def person(self, workspace: UUID, name: str, *, identity=None) -> UUID:
        identity = _identity(identity)
        with self.conn.transaction():
            self.conn.execute("INSERT INTO agentos.people VALUES(%s,%s,%s)",
                              (workspace, identity, name))
            record(self.conn, workspace, "people", None, row(self.conn, workspace, "people", id=identity))
        return identity

    def principal(self, workspace: UUID, person: UUID, *, provider: str, subject: str, identity=None) -> UUID:
        """Bind a verified external subject to an explicitly chosen person."""
        identity = _identity(identity)
        with self.conn.transaction():
            self.conn.execute(
                "INSERT INTO agentos.principals(workspace_id,id,person_id,provider,subject) "
                "VALUES(%s,%s,%s,%s,%s)", (workspace, identity, person, provider, subject))
            record(self.conn, workspace, "principals", None, row(self.conn, workspace, "principals", id=identity))
        return identity

    def project(self, workspace: UUID, name: str, *, provider: str | None = None,
                provider_repository_id: str | None = None, identity=None) -> UUID:
        identity = _identity(identity)
        with self.conn.transaction():
            self.conn.execute("INSERT INTO agentos.projects VALUES(%s,%s,%s,%s,%s)",
                              (workspace, identity, name, provider, provider_repository_id))
            record(self.conn, workspace, "projects", None, row(self.conn, workspace, "projects", id=identity))
        return identity

    def host(self, workspace: UUID, name: str, *, identity=None) -> UUID:
        identity = _identity(identity)
        with self.conn.transaction():
            self.conn.execute("INSERT INTO agentos.hosts VALUES(%s,%s,%s)",
                              (workspace, identity, name))
            record(self.conn, workspace, "hosts", None, row(self.conn, workspace, "hosts", id=identity))
        return identity

    def bind_checkout(self, workspace: UUID, host: UUID, root: str, project: UUID) -> None:
        # A conflicting binding is not silently reassigned to a new project.
        with self.conn.transaction():
            self.conn.execute("INSERT INTO agentos.checkouts VALUES(%s,%s,%s,%s)",
                              (workspace, host, root, project))
            record(self.conn, workspace, "checkouts", None, row(self.conn, workspace, "checkouts", host_id=host, root=root))

    def membership(self, workspace: UUID, project: UUID, principal: UUID, role: str) -> None:
        with self.conn.transaction():
            prior = row(self.conn, workspace, "memberships", project_id=project, principal_id=principal)
            self.conn.execute(
                "INSERT INTO agentos.memberships VALUES(%s,%s,%s,%s) "
                "ON CONFLICT(workspace_id,project_id,principal_id) DO UPDATE SET role=EXCLUDED.role",
                (workspace, project, principal, role))
            record(self.conn, workspace, "memberships", prior,
                   row(self.conn, workspace, "memberships", project_id=project, principal_id=principal))

    def revoke(self, workspace: UUID, principal: UUID) -> None:
        with self.conn.transaction():
            prior = row(self.conn, workspace, "principals", id=principal)
            if prior is None:
                raise ValueError("storage.principal_unavailable")
            self.conn.execute("UPDATE agentos.principals SET revoked=true WHERE workspace_id=%s AND id=%s",
                              (workspace, principal))
            record(self.conn, workspace, "principals", prior, row(self.conn, workspace, "principals", id=principal))

    def remove_membership(self, workspace: UUID, project: UUID, principal: UUID) -> None:
        with self.conn.transaction():
            prior = row(self.conn, workspace, "memberships", project_id=project, principal_id=principal)
            if prior is not None:
                self.conn.execute("DELETE FROM agentos.memberships WHERE workspace_id=%s AND project_id=%s AND principal_id=%s",
                                  (workspace, project, principal))
                record(self.conn, workspace, "memberships", prior, None)
