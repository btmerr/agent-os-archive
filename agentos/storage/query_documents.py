"""Use derived JSON only when the scoped source is completely representable."""

from contextlib import contextmanager

from .database import project_snapshot
from .query_schema import FIELDS

# Plain digest columns the version 35 trigger fills, not version 29 generated ones.
COLUMN_FIELDS = ('target_key',)


@contextmanager
def read_scope(graph):
    # Capability probing and indexed selection share a snapshot. Within an
    # existing command, inherit its transaction and writer fencing instead.
    with project_snapshot(graph.database, graph.scope, graph.project) as conn:
        yield conn


def available(conn, scope, project, node_type):
    # The partial index contains only exceptional documents. Never drop a
    # malformed receipt and accidentally interpret it as an absent effect.
    return conn.execute("SELECT 1 FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
        "AND type=%s AND (query_payload IS NULL OR query_provenance IS NULL) LIMIT 1",
        (scope.workspace, project, node_type)).fetchone() is None


def literal_clause(conn, scope, project, node_type, field, value, alias=""):
    """An indexed narrowing for a code-literal discriminator value, or ''.

    Callers keep their exact JSON predicate; this only lets the planner reach
    the query_<field> index before decoding payloads (a full decode of every
    node of the type took 0.2 to 0.8 s at idle and held the workspace writer
    lock under load, 2026-09-14/15). Empty when any node of the type lacks a
    document, because the generated discriminators are NULL there.
    """
    import re
    if field not in FIELDS or not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
        raise ValueError("storage.invalid_discriminator")
    if not available(conn, scope, project, node_type):
        return ""
    return f"AND {alias}query_{field}=md5('{value}') "


def equality_clauses(values, clauses, params):
    """Add indexed string discriminators; callers retain exact JSON checks."""
    for key, value in (values or {}).items():
        if key in FIELDS + COLUMN_FIELDS and isinstance(value, str) and '\x00' not in value:
            clauses.append(f"query_{key}=md5(%s)")
            params.append(value)


def scoped_clauses(node_type, values, clauses, params):
    """Add the version 37 digests, which are stored only for the nodes they name.

    A product-reading Event's reading_digest and a Decision's title. The
    caller's exact JSON check on kind keeps every matched row inside that set.
    """
    from .schema import READING_KIND
    values = values or {}
    for key, wanted in (('reading_digest', node_type == 'Event' and values.get('kind') == READING_KIND),
                        ('title', node_type == 'Decision')):
        value = values.get(key)
        if wanted and isinstance(value, str) and '\x00' not in value:
            clauses.append(f"query_{key}=md5(%s)")
            params.append(value)
