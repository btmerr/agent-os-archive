"""The unique catalog provider ID binds project occupancy to an external repo."""

import re

from .database import StorageError


def catalog_fields(tx, pr):
    row = tx.conn.execute("SELECT provider,provider_repository_id FROM projects WHERE workspace_id=%s AND id=%s",
                          (tx.scope.workspace, tx.project)).fetchone()
    if (not row or row["provider"] != "github"
            or re.fullmatch(r"[1-9][0-9]*", str(row["provider_repository_id"] or "")) is None):
        raise StorageError("storage.delivery_repository_binding_required")
    return {"provider": row["provider"], "provider_repository_id": row["provider_repository_id"],
            "repository": pr.payload["repository"]}


def observed_fields(tx, pr, observed):
    expected = catalog_fields(tx, pr)
    if observed != expected:
        raise StorageError("storage.delivery_repository_binding_mismatch")
    return expected
