"""Bind one native launch to a registered host and its bound checkout.

The binding is recorded on the Run so poll, cancel, capacity and restart
reconciliation read the executing host from the Run itself, never from the
dispatcher's identity. This module scores nothing and grants nothing.
"""

from dataclasses import replace
import posixpath
import re
from uuid import UUID

from .database import StorageError

_SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def host_binding(conn, scope, project, *, host, root):
    """The registered host (by id or unique name) whose checkout ``root`` serves ``project``."""
    if isinstance(host, UUID):
        rows = conn.execute("SELECT id,name FROM hosts WHERE workspace_id=%s AND id=%s",
                            (scope.workspace, host)).fetchall()
    elif isinstance(host, str) and 1 <= len(host) <= 256:
        rows = conn.execute("SELECT id,name FROM hosts WHERE workspace_id=%s AND name=%s LIMIT 2",
                            (scope.workspace, host)).fetchall()
    else:
        raise ValueError("storage.placement_host_invalid")
    if not rows:
        raise StorageError("storage.placement_host_unavailable")
    if len(rows) > 1:
        raise StorageError("storage.placement_host_ambiguous")
    if not isinstance(root, str) or not root or conn.execute(
            "SELECT 1 FROM checkouts WHERE workspace_id=%s AND host_id=%s AND root=%s AND project_id=%s",
            (scope.workspace, rows[0]["id"], root, project)).fetchone() is None:
        raise StorageError("storage.placement_checkout_unbound")
    return {"host_id": str(rows[0]["id"]), "host": rows[0]["name"], "checkout_root": root}


def worker_repository_path(host, slug):
    """Where a Fly worker keeps one repository's mirror: its own folder beside the declared one.

    A worker's declared ``repository_path`` holds one clone bound to one origin,
    so another repository gets ``<parent>/repositories/<owner>/<name>`` on the
    same volume. None for an SSH host or a slug that is not ``owner/name``.
    """
    if (getattr(host, "kind", "ssh") != "fly" or not isinstance(slug, str) or not _SLUG.fullmatch(slug)
            or any(part in (".", "..") for part in slug.split("/"))):
        return None
    parent = posixpath.dirname(str(host.repository_path).rstrip("/"))
    return posixpath.join(parent, "repositories", slug)


def project_host(conn, scope, project, host, slug):
    """The host as it serves ``project``, or None when the catalog binds neither path.

    The declared path wins when the catalog binds it to this project (the
    worker's original repository); otherwise a Fly worker's per-repository
    path, when an administrator enrolled it, and the host is returned with
    that path so every later step (launch, poll, recovery) uses it.
    """
    for root in (host.repository_path, worker_repository_path(host, slug)):
        if root is None:
            continue
        try:
            host_binding(conn, scope, project, host=host.name, root=root)
        except StorageError:
            continue
        return host if root == host.repository_path else replace(host, repository_path=root)
    return None
