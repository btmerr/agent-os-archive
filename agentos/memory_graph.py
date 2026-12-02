"""A process-local graph held in memory, for runs that must not touch a database.

ACP qualification records one run's interrupt history here, and the
protected assurance cases build their small fixtures here: every contained
run replays its operations in a fresh process, so the graph must be cheap,
deterministic for caller-chosen ids, and gone when the process ends. It
implements only the reads those callers use; ``storage.node_reads.select``
reads it through ``select_nodes``. A failed transaction drops what it added.
"""

from __future__ import annotations

from contextlib import contextmanager
import json

from .graph import EDGE_TYPES, NODE_TYPES, Edge, GraphError, _node
from .ids import content_digest, ulid, utc_now


class MemoryGraph:
    def __init__(self):
        self._rows = []
        self._edges = []

    @contextmanager
    def transaction(self):
        marks = len(self._rows), len(self._edges)
        try:
            yield self
        except BaseException:
            del self._rows[marks[0]:]
            del self._edges[marks[1]:]
            raise

    def close(self):
        pass

    def put_node(self, type, payload, provenance, *, schema_version=1, node_id=None):
        if type not in NODE_TYPES:
            raise GraphError("graph.unknown_node_type", type)
        if "creator" not in provenance:
            raise GraphError("graph.provenance_creator_required", type)
        if node_id is not None and self.get(node_id) is not None:
            raise GraphError("graph.duplicate_node_id", node_id)
        row = {"id": node_id or ulid(), "type": type, "schema_version": schema_version,
               "payload": json.dumps(payload), "provenance": json.dumps(provenance),
               "digest": content_digest(payload), "created_at": utc_now()}
        self._rows.append(row)
        return _node(row)

    def put_edge(self, src, dst, type, *, kind="asserted", weight=None, method=None):
        if type not in EDGE_TYPES:
            raise GraphError("graph.unknown_edge_type", type)
        if self.get(src) is None or self.get(dst) is None:
            raise GraphError("graph.edge_endpoint_missing", f"{src}->{dst}")
        edge = Edge(id=len(self._edges) + 1, src=src, dst=dst, type=type, kind=kind,
                    weight=weight, method=method, created_at=utc_now())
        self._edges.append(edge)
        return edge

    def get(self, node_id):
        return next((_node(row) for row in self._rows if row["id"] == node_id), None)

    def require(self, node_id):
        node = self.get(node_id)
        if node is None:
            raise GraphError("graph.node_not_found", node_id)
        return node

    def neighbors(self, node_id, *, edge_type=None, direction="out", kind="asserted"):
        found = []
        for edge in self._edges:
            if edge.kind != kind or edge_type is not None and edge.type != edge_type:
                continue
            if direction in ("out", "both") and edge.src == node_id:
                found.append((edge, self.require(edge.dst)))
            if direction in ("in", "both") and edge.dst == node_id:
                found.append((edge, self.require(edge.src)))
        return found

    def events_with_kind_prefix(self, *, kind_prefix, payload_equals=None, creator=None,
                                limit=100, newest_first=True):
        if not isinstance(kind_prefix, str) or not kind_prefix or type(limit) is not int or limit < 1:
            raise GraphError("graph.event_filter_invalid")
        return self.select_nodes(
            "Event", payload=payload_equals, provenance={"creator": creator} if creator else None,
            tags=(), kinds=None, kind_prefix=kind_prefix, limit=limit, newest_first=newest_first,
            insertion_order=True, before=None)

    def select_nodes(self, node_type, *, payload, provenance, tags, kinds, kind_prefix, limit,
                     newest_first, insertion_order, before):
        def field(document, key):
            for part in key.split("."):
                document = document.get(part) if isinstance(document, dict) else None
            return document

        rows = self._rows if insertion_order else sorted(self._rows, key=lambda row: row["id"])
        found = []
        for row in reversed(rows) if newest_first else rows:
            node = _node(row)
            data, origin = json.loads(row["payload"]), json.loads(row["provenance"])
            kind = data.get("kind")
            if (node.type != node_type or before is not None and node.id >= before
                    or any(field(data, key) != value for key, value in (payload or {}).items())
                    or any(field(origin, key) != value for key, value in (provenance or {}).items())
                    or any(tag not in (data.get("tags") or ()) for tag in tags)
                    or kinds is not None and kind not in kinds
                    or kind_prefix is not None and not (isinstance(kind, str)
                                                        and kind.startswith(kind_prefix))):
                continue
            found.append(node)
            if len(found) >= limit:
                break
        return found
