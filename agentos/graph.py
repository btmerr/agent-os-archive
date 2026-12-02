"""The append-only artifact graph: taxonomy, codecs, and the snapshot reader.

The native PostgreSQL graph (``agentos.storage.project_graph``) is the only
write authority. This module keeps the shared node/edge types, the hash and
commitment codecs, the SQLite snapshot schema (``_DDL``), and ``Graph``, a
read-only reader for report snapshots and archives.

Everything meaningful in Agent OS is an immutable, typed, versioned node in
this graph. Corrections are new nodes linked by a `supersedes` edge — there is
no update path, by design.

Two edge classes:
- `asserted` edges are provenance facts under the append-only guarantee.
  Authority and approval traversals use asserted edges only.
- `derived` edges (co-occurrence, embedding similarity) are a rebuildable
  cache computed by background passes: deletable, recomputable, never
  authority.

The taxonomy is hard-capped. Adding a node or edge type requires a
demonstrated need — taxonomy creep is how the previous system rotted.

`Memory` is the one node type admitted after v1 (justification:
`corpus/notes/memory-artifact.md`). It carries a durable cross-mission fact —
what failed, what was decided — so the Oracle can plan knowing it. Payload
contract:

    {
      "scope": {"repo_root": str, "slug": str | None},
      "kind": "failure" | "decision" | "constraint",
      "statement": str,   # one durable sentence, the whole point of the node
      "detail": str,      # longer context, may be empty
      "tags": [str],
      "source": {"node_id": str, "node_type": str, "mission_id": str | None}
    }

Provenance carries `creator` as usual. A Memory links to the node it was
derived from with the existing `derived_from` edge, and a correction is a new
Memory linked to the stale one with the existing `supersedes` edge — so
`head_of()` already returns the current version. No edge type was added, and
there is no update or delete path: a wrong memory is corrected by superseding
it, never by mutation.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Iterator, Mapping, Sequence

# utc_now is not called here; suites still patch agentos.graph.utc_now beside
# agentos.storage.graph.utc_now, so the name stays importable.
from .ids import canonical_json, content_digest, utc_now  # noqa: F401

SCHEMA_VERSION = 2

# Independently-versioned, domain-separated commitments.
# These versions are intentionally distinct from SCHEMA_VERSION so the
# commitment namespace never collides with the storage schema version.
ENVELOPE_COMMITMENT_VERSION = 1
EDGE_COMMITMENT_VERSION = 1

_ENVELOPE_DOMAIN = f"agentos.envelope.v{ENVELOPE_COMMITMENT_VERSION}"
_EDGE_DOMAIN = f"agentos.edge.v{EDGE_COMMITMENT_VERSION}"
_ENVELOPE_CHAIN_DOMAIN = f"agentos.envelope_chain.v{ENVELOPE_COMMITMENT_VERSION}"
_EDGE_CHAIN_DOMAIN = f"agentos.edge_chain.v{EDGE_COMMITMENT_VERSION}"

NODE_TYPES = frozenset({
    "Idea", "Conversation", "Mission", "Decision", "Answer", "Run",
    "Event", "Evidence", "Review", "Receipt", "PullRequest", "Memory",
})

EDGE_TYPES = frozenset({
    "derived_from", "supersedes", "proposes", "decides", "answers",
    "executed_as", "produced", "reviewed_by", "delivered_as", "receipt_of",
})

EDGE_KINDS = frozenset({"asserted", "derived"})

#: Bounded read cache for a read-only snapshot. An immutable database
#: cannot gain or change a row while it is open, so every read of one id may
#: share a single frozen Node instead of re-parsing the row. The native
#: scoreboard's cold build was rebuilding the same nodes thousands of times
#: across its type scans and neighbor walks.
READONLY_NODE_CACHE_LIMIT = 50000

# Keyed Brain safety-fact lookups. Each is one hand-written query for one
# named fact shape; every kind/payload/provenance/edge predicate is applied
# inside SQLite before any row-count bound, so none of them materializes a
# capped newest-first window in Python. The trailing ``id`` index column lets
# SQLite satisfy the ULID ORDER BY from the same partial expression index;
# EXPLAIN QUERY PLAN evidence for each index choice lives in
# tests/test_graph.py (BrainSafetyFactQueryTest).
_LATEST_DIAGNOSIS_SQL = """
SELECT * FROM nodes
WHERE type = 'Event'
  AND substr(CAST(json_extract(payload, '$.kind') AS TEXT), 1, length(?)) = ?
  AND json_extract(payload, '$.repository_identity') = ?
  AND json_extract(provenance, '$.creator') = ?
ORDER BY id DESC LIMIT 1
"""

_AUTHORIZATION_DECISION_SQL = """
SELECT * FROM nodes
WHERE id = ? AND type = 'Decision'
  AND json_extract(payload, '$.kind') = ?
  AND json_extract(provenance, '$.creator') = ?
"""

_AUTHORIZATION_LATEST_ANSWER_SQL = """
SELECT n.* FROM edges AS e JOIN nodes AS n ON n.id = e.src
WHERE e.dst = ? AND e.type = 'answers' AND e.kind = 'asserted'
  AND n.type = 'Answer'
ORDER BY n.id DESC LIMIT 1
"""

_AUTHORIZATION_ACTION_SQL = """
SELECT * FROM nodes
WHERE type = 'Event'
  AND json_extract(payload, '$.kind') = ?
  AND json_extract(payload, '$.authorization_id') = ?
  AND json_extract(provenance, '$.creator') = ?
ORDER BY id ASC LIMIT 1
"""

# Trust-relevant Decision/Event pairs. A judgment-producing pair always
# carries the same trust key on both nodes (the consumer's same-trust-key
# binding), so pairing on the Event's own key columns drops nothing a
# consumer could act on. Branch one pairs each keyed action Event with its
# authorization Decision through a primary-key probe; branch two keeps keyed
# Decisions that have no such Event, via one uncorrelated LIST subquery
# instead of a per-Decision Event scan.
_TRUST_JUDGMENT_PAIRS_SQL = """
SELECT d.*, e.id AS event_id
FROM nodes AS e
JOIN nodes AS d ON d.id = json_extract(e.payload, '$.authorization_id')
WHERE e.type = 'Event'
  AND json_extract(e.payload, '$.kind') = ?
  AND json_extract(e.payload, '$.trust_contract_version') = ?
  AND json_extract(e.payload, '$.repository_identity') = ?
  AND json_extract(e.payload, '$.action_class') = ?
  AND json_extract(e.payload, '$.trust_band') = ?
  AND d.type = 'Decision'
  AND json_extract(d.provenance, '$.creator') = ?
  AND json_extract(d.payload, '$.trust_contract_version') = ?
  AND json_extract(d.payload, '$.repository_identity') = ?
  AND json_extract(d.payload, '$.action_class') = ?
  AND json_extract(d.payload, '$.trust_band') = ?
  AND json_extract(d.payload, '$.kind') IN (?, ?)
UNION ALL
SELECT d.*, NULL AS event_id
FROM nodes AS d
WHERE d.type = 'Decision'
  AND json_extract(d.provenance, '$.creator') = ?
  AND json_extract(d.payload, '$.trust_contract_version') = ?
  AND json_extract(d.payload, '$.repository_identity') = ?
  AND json_extract(d.payload, '$.action_class') = ?
  AND json_extract(d.payload, '$.trust_band') = ?
  AND json_extract(d.payload, '$.kind') IN (?, ?)
  AND d.id NOT IN (
    SELECT json_extract(e.payload, '$.authorization_id') FROM nodes AS e
    WHERE e.type = 'Event'
      AND json_extract(e.payload, '$.kind') = ?
      AND json_extract(e.payload, '$.trust_contract_version') = ?
      AND json_extract(e.payload, '$.repository_identity') = ?
      AND json_extract(e.payload, '$.action_class') = ?
      AND json_extract(e.payload, '$.trust_band') = ?
  )
ORDER BY id ASC, event_id ASC
"""


class GraphError(RuntimeError):
    def __init__(self, code: str, detail: object = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


@dataclass(frozen=True)
class Node:
    id: str
    type: str
    schema_version: int
    payload: Mapping[str, object]
    provenance: Mapping[str, object]
    digest: str
    created_at: str


@dataclass(frozen=True)
class Edge:
    id: int
    src: str
    dst: str
    type: str
    kind: str
    weight: float | None
    method: str | None
    created_at: str


_DDL = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nodes (
  id TEXT PRIMARY KEY,
  type TEXT NOT NULL,
  schema_version INTEGER NOT NULL,
  payload TEXT NOT NULL,
  provenance TEXT NOT NULL,
  digest TEXT NOT NULL,
  chain_hash TEXT,
  envelope_commitment TEXT,
  envelope_chain_hash TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS nodes_type_created ON nodes(type, created_at);
CREATE INDEX IF NOT EXISTS nodes_type_id ON nodes(type, id);
-- Partial expression indexes for the keyed Brain safety-fact lookups below.
-- Added only where EXPLAIN QUERY PLAN shows the planner actually switches to
-- them (evidence in tests/test_graph.py BrainSafetyFactQueryTest); the
-- trailing id column lets each index also serve the ULID ordering.
CREATE INDEX IF NOT EXISTS nodes_event_repository_identity
  ON nodes(json_extract(payload, '$.repository_identity'), id)
  WHERE type = 'Event';
CREATE INDEX IF NOT EXISTS nodes_event_authorization_id
  ON nodes(json_extract(payload, '$.authorization_id'), id)
  WHERE type = 'Event';
CREATE INDEX IF NOT EXISTS nodes_decision_trust_key
  ON nodes(json_extract(payload, '$.repository_identity'),
           json_extract(payload, '$.action_class'),
           json_extract(payload, '$.trust_band'), id)
  WHERE type = 'Decision';
CREATE TABLE IF NOT EXISTS edges (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  src TEXT NOT NULL REFERENCES nodes(id),
  dst TEXT NOT NULL REFERENCES nodes(id),
  type TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'asserted',
  weight REAL,
  method TEXT,
  created_at TEXT NOT NULL,
  commitment TEXT,
  chain_hash TEXT
);
CREATE INDEX IF NOT EXISTS edges_src ON edges(src, type);
CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst, type);
"""


class Graph:
    """Read-only reader for SQLite report snapshots and archives.

    The writable SQLite graph store is retired: the native PostgreSQL graph
    (``agentos.storage.project_graph.ProjectGraph``) is the only write
    authority. Report tools export it with
    ``agentos.storage.report_snapshot.export_snapshot`` and read the file
    through :meth:`open_readonly`. The direct constructor always refuses.
    """

    def __init__(self, db_path: str | Path) -> None:
        raise GraphError(
            "graph.sqlite_store_retired",
            "the SQLite graph store is retired; open a report snapshot with "
            "Graph.open_readonly or use the native graph",
        )

    @classmethod
    def open_readonly(cls, db_path: str | Path, *, cache_limit: int | None = None) -> "Graph":
        """Open an existing graph without performing any initialization."""
        if cache_limit is not None and (type(cache_limit) is not int or not 1 <= cache_limit <= READONLY_NODE_CACHE_LIMIT):
            raise ValueError('graph.read_only_cache_limit_invalid')
        path = Path(db_path)
        if not path.is_file():
            raise GraphError("graph.database_not_found", path.as_posix())
        wal_path = Path(str(path) + "-wal")
        if wal_path.exists() and wal_path.stat().st_size:
            raise GraphError("graph.read_only_live_wal", wal_path.as_posix())
        graph = cls.__new__(cls)
        graph.db_path = path
        graph._lock = threading.RLock()
        graph._tx_depth = 0
        graph._chain_cache_report = None
        graph._integrity_cache_report = None
        graph._integrity_cache_token = None
        graph._node_cache = OrderedDict()
        graph._readonly_node_cache_limit = cache_limit
        graph._conn = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True,
            check_same_thread=False,
        )
        if wal_path.exists() and wal_path.stat().st_size:
            graph._conn.close()
            raise GraphError("graph.read_only_live_wal", wal_path.as_posix())
        graph._conn.row_factory = sqlite3.Row
        return graph

    def _row_node(self, row: sqlite3.Row) -> Node:
        """Return the Node for one ``nodes`` row, reusing frozen reads.

        A snapshot is opened ``immutable=1``: no row can appear, change, or
        disappear while it is open, so one parse per id serves every read
        for the life of the snapshot.
        """
        node_id = row["id"]
        cached = self._node_cache.get(node_id)
        if cached is None:
            return self._share_node(_node(row))
        self._node_cache.move_to_end(node_id)
        return cached

    def _share_node(self, node: Node) -> Node:
        """Return the snapshot-wide instance for ``node``'s id, LRU-bound.

        The one place a read-only read enters :attr:`_node_cache`, so the
        snapshot's bound is applied exactly once however the Node was built.
        Takes the lock itself: a scan yields outside the read that produced it.
        """
        with self._lock:
            cached = self._node_cache.get(node.id)
            if cached is not None:
                self._node_cache.move_to_end(node.id)
                return cached
            self._node_cache[node.id] = node
            bound = self._readonly_node_cache_limit
            while len(self._node_cache) > (READONLY_NODE_CACHE_LIMIT if bound is None else bound):
                self._node_cache.popitem(last=False)
            return node

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- operational tables (mutable, non-graph) ---------------------------
    def operational(self) -> sqlite3.Connection:
        """Connection for runner/registry tables that are deliberately
        mutable operational state (live process records), not artifacts."""
        return self._conn

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    # -- nodes -------------------------------------------------------------
    def get(self, node_id: str) -> Node | None:
        with self._lock:
            cached = self._node_cache.get(node_id)
            if cached is not None:
                self._node_cache.move_to_end(node_id)
                return cached
            row = self._conn.execute(
                "SELECT * FROM nodes WHERE id = ?", (node_id,)
            ).fetchone()
            if row is None:
                return None
            # _row_node caches the snapshot's Node under its own bound.
            return self._row_node(row)

    def require(self, node_id: str) -> Node:
        node = self.get(node_id)
        if node is None:
            raise GraphError("graph.node_not_found", node_id)
        return node

    def verify(self, node_id: str) -> bool:
        """Recompute the digest from stored payload; False means tampering.

        Reads the row directly: tamper detection must see the bytes on
        disk, never a cached parse from before the tampering. This is the
        one ``nodes`` read that deliberately stays off :meth:`_row_node`.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM nodes WHERE id = ?", (node_id,)
            ).fetchone()
        if row is None:
            raise GraphError("graph.node_not_found", node_id)
        node = _node(row)
        return content_digest(node.payload) == node.digest

    def last_verified_chain(self) -> dict[str, object]:
        """Return the last completed chain proof, verifying once if absent.

        Fast workflow mode uses this for interactive projections so every
        newly appended Event does not synchronously re-hash the entire graph.
        Explicit doctor, backup, replay, and guarded collection paths continue
        to call :meth:`verify_integrity`, and each of those full scans
        refreshes what this accessor returns.
        """
        with self._lock:
            if self._chain_cache_report is not None:
                return dict(self._chain_cache_report)
        return dict(self.verify_integrity()["payload_chain"])

    def last_verified_integrity(self) -> dict[str, object]:
        """Return the last completed integrity aggregate, verifying once if absent.

        The whole-graph counterpart of :meth:`last_verified_chain`, over the
        same ``_chain_cache_token()`` single-flight contract: fast workflow
        mode reads one verdict covering the payload, envelope, and
        asserted-edge chains for every proposal instead of re-hashing the
        whole graph each time. Doctor, backup, replay, and every other
        explicit path keep calling :meth:`verify_integrity`, and each of
        those full scans refreshes what this accessor returns.
        """
        with self._lock:
            if self._integrity_cache_report is not None:
                return _copy_integrity(self._integrity_cache_report)
        return self.verify_integrity()

    def current_integrity(self) -> dict[str, object]:
        """The aggregate proof for the graph as it is now.

        The cached aggregate is that proof while SQLite reports no write
        since it was taken; otherwise one full scan refreshes it. The
        native store extends its cached scan over appended rows instead.
        """
        with self._lock:
            if (self._integrity_cache_report is not None
                    and self._integrity_cache_token == self._chain_cache_token()):
                return _copy_integrity(self._integrity_cache_report)
        return self.verify_integrity()

    def _chain_cache_token(self) -> tuple[int, int]:
        data_version = int(
            self._conn.execute("PRAGMA data_version").fetchone()[0])
        return data_version, int(self._conn.total_changes)

    def mutation_token(self) -> tuple[int, int]:
        """Return a cheap process-local token that changes after any DB write."""
        with self._lock:
            return self._chain_cache_token()

    def verify_integrity(self) -> dict[str, object]:
        """Verify every integrity chain with one ordered scan per table.

        Exactly one ordered read of the nodes table feeds both the payload
        chain and the envelope chain — each row's payload is decoded and
        hashed once — and exactly one ordered read of the edges table feeds
        the asserted-edge chain. Returns an aggregate report::

            healthy        True only when all three component reports are
                           healthy
            first_break    None, or {"dimension": <name>, ...} merging the
                           earliest-failing component's own first_break;
                           ties and ordering follow scan order
                           (payload_chain, envelope_chain, edge_chain)
            payload_chain  payloads and the node hash chain in insertion
                           order, where a chain hash is
                           ``SHA256(previous_chain_hash + content_digest)``
                           over lowercase hexadecimal ASCII and the first
                           chained row uses the empty string as its
                           predecessor
            envelope_chain the envelope hash chain covering id/type/
                           schema_version/payload digest/provenance/
                           created_at, in the payload chain's report shape
            edge_chain     the asserted-edge commitment chain; ``derived``
                           edges carry no commitment and are ignored

        Schema-v1 rows remain a contiguous grandfathered NULL prefix per
        dimension, and derived edges stay excluded from the asserted-edge
        chain.

        Always a full scan — this method never reuses a cached verdict. It
        only records the completed aggregate for
        :meth:`last_verified_integrity` and its ``payload_chain`` component
        for :meth:`last_verified_chain` to reuse, and only when SQLite
        reports no write across the scan. ``total_changes`` observes
        same-connection mutations and ``PRAGMA data_version`` observes
        commits from other connections, so neither accessor can hand back a
        proof taken over a snapshot that shifted mid-scan.
        """
        with self._lock:
            before = self._chain_cache_token()
            try:
                rows = self._conn.execute(
                    "SELECT rowid, id, type, schema_version, payload, "
                    "provenance, digest, chain_hash, envelope_commitment, "
                    "envelope_chain_hash, created_at FROM nodes "
                    "ORDER BY rowid ASC"
                ).fetchall()
                envelope_supported = True
            except sqlite3.OperationalError as exc:
                if "no such column" not in str(exc):
                    raise
                rows = self._conn.execute(
                    "SELECT rowid, id, payload, digest, chain_hash "
                    "FROM nodes ORDER BY rowid ASC"
                ).fetchall()
                envelope_supported = False
            scan = _NodeChainScan(envelope_supported=envelope_supported)
            for index, row in enumerate(rows):
                if not scan.feed(index, row):
                    break
            payload_report, payload_break = scan.payload_result()
            if envelope_supported:
                envelope_report, envelope_break = scan.envelope_result()
            else:
                envelope_report = _chain_report(True, 0, len(rows))
                envelope_break = None
            try:
                edge_rows = self._conn.execute(
                    "SELECT rowid, id, src, dst, type, kind, weight, method, "
                    "created_at, commitment, chain_hash FROM edges "
                    "WHERE kind='asserted' ORDER BY rowid ASC"
                ).fetchall()
                edge_report, edge_break = _scan_edge_chain_rows(edge_rows)
            except sqlite3.OperationalError as exc:
                if "no such column" not in str(exc):
                    raise
                cnt = self._conn.execute(
                    "SELECT COUNT(*) FROM edges WHERE kind='asserted'"
                ).fetchone()[0]
                edge_report = _edge_chain_report(True, 0, int(cnt))
                edge_break = None
            healthy = bool(
                payload_report["healthy"]
                and envelope_report["healthy"]
                and edge_report["healthy"]
            )
            first_break = _aggregate_first_break(
                (payload_break, 0, "payload_chain", payload_report),
                (envelope_break, 1, "envelope_chain", envelope_report),
                (edge_break, 2, "edge_chain", edge_report),
            )
            report = {
                "healthy": healthy,
                "first_break": first_break,
                "payload_chain": payload_report,
                "envelope_chain": envelope_report,
                "edge_chain": edge_report,
            }
            if self._chain_cache_token() == before:
                self._chain_cache_report = dict(payload_report)
                self._integrity_cache_report = _copy_integrity(report)
                self._integrity_cache_token = before
            return report

    def chain_info(self, node_ids: Sequence[str]) -> list[dict[str, object]]:
        """Per-node integrity facts in caller order: id, type, digest,
        chain_hash, created_at. ``chain_hash`` is None for grandfathered
        version-1 rows. Unknown ids are silently omitted. Read-only."""
        ids = [node_id for node_id in node_ids if isinstance(node_id, str)]
        if not ids:
            return []
        rows_by_id: dict[str, sqlite3.Row] = {}
        with self._lock:
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                placeholders = ",".join("?" for _ in batch)
                for row in self._conn.execute(
                    "SELECT id, type, digest, chain_hash, created_at FROM nodes"
                    f" WHERE id IN ({placeholders})", batch,
                ):
                    rows_by_id[row["id"]] = row
        return [
            {
                "id": row["id"], "type": row["type"], "digest": row["digest"],
                "chain_hash": row["chain_hash"], "created_at": row["created_at"],
            }
            for row in (rows_by_id.get(node_id) for node_id in ids)
            if row is not None
        ]

    def iter_type(self, type: str, *, newest_first: bool = True, **filters):
        """Scan one node type through the shared storage selection contract."""
        from .storage.node_reads import iter_select
        scan = iter_select(self, type, newest_first=newest_first, **filters)
        return self._shared_nodes(scan)

    def _shared_nodes(self, nodes: Iterator[Node]) -> Iterator[Node]:
        """Fold a storage-built read-only scan onto the snapshot's instances.

        The selection contract builds its own nodes inside
        ``agentos/storage``, so a scan is routed back through
        :meth:`_share_node`: repeated scans, ``get`` and ``neighbors`` then
        all hand one id's readers the same frozen Node.
        """
        for node in nodes:
            yield self._share_node(node)

    def iter_events_matching(self, *, kind, action=None, newest_first=True):
        from .storage.node_scans import events
        return events(self, kind=kind, action=action, newest_first=newest_first)

    def iter_events_with_kind_prefix(self, *, kind_prefix, payload_equals=None, creator=None, newest_first=True):
        from .storage.node_scans import events
        return events(self, kind_prefix=kind_prefix, payload_equals=payload_equals,
                      creator=creator, newest_first=newest_first)

    def nodes_of_type(
        self, type: str, *, limit: int = 100, newest_first: bool = True
    ) -> list[Node]:
        if type not in NODE_TYPES:
            raise GraphError("graph.unknown_node_type", type)
        order = "DESC" if newest_first else "ASC"
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM nodes WHERE type = ? ORDER BY id {order} LIMIT ?",
                (type, limit),
            ).fetchall()
        return [self._row_node(r) for r in rows]

    def mission_rows(self, **filters) -> list[dict]:
        """Named mission read boundary; workflow state/version remain authoritative."""
        from .mission_rows import SqliteMissionRows
        return SqliteMissionRows(self).read(**filters)

    def approved_mission_ids(self):
        with self.lock:
            return [row[0] for row in self.operational().execute(
                "SELECT mission_id FROM missions WHERE state='APPROVED' ORDER BY mission_id")]

    def conversation_root(self, conversation_id):
        from .conversation_history import root
        with self.lock, self.operational() as conn:
            return root(conn, conversation_id)

    def queue_entry(self, mission_id):
        with self.lock, self.operational() as conn:
            row = conn.execute("SELECT mission_id,entered_at,interval FROM mission_queue WHERE mission_id=?", (mission_id,)).fetchone()
            return dict(row) if row else None

    def impact_dossier_nodes(self, repository_identity, *, limit=1000):
        with self.lock, self.operational() as conn:
            rows = conn.execute("SELECT * FROM nodes WHERE type='Evidence' AND json_extract(payload,'$.format')='agentos-impact-dossier' "
                                "AND json_extract(payload,'$.binding.repository_identity')=? ORDER BY id DESC LIMIT ?",
                                (repository_identity, limit)).fetchall()
            return [self._row_node(row) for row in rows]

    def repository_memories(self, repository_root, *, limit):
        with self.lock, self.operational() as conn:
            return [self._row_node(row) for row in conn.execute(
                "SELECT * FROM nodes WHERE type='Memory' AND json_extract(payload,'$.scope.repo_root')=? ORDER BY id DESC LIMIT ?",
                (repository_root, limit))]

    def memory_for_source(self, source_id, *, kind=None):
        with self.lock:
            row = self._conn.execute(
                "SELECT * FROM nodes WHERE type='Memory' AND json_extract(payload,'$.source.node_id')=? "
                "AND (? IS NULL OR json_extract(payload,'$.kind')=?) ORDER BY id DESC LIMIT 1",
                (source_id, kind, kind)).fetchone()
            return self._row_node(row) if row else None

    def receipts_for_runs(self, run_ids):
        if not run_ids:
            return []
        with self.lock:
            rows = self._conn.execute("SELECT * FROM nodes WHERE type='Receipt' AND json_extract(payload,'$.run') IN ("
                                      + ",".join("?" for _ in run_ids) + ") ORDER BY id", list(run_ids)).fetchall()
            return [self._row_node(row) for row in rows]

    def planning_job_nodes(self, node_type, job_id):
        if node_type not in {"Idea", "Conversation"}:
            raise GraphError("graph.planning_node_type_invalid", node_type)
        with self.lock, self.operational() as conn:
            rows = conn.execute(
                "SELECT * FROM nodes WHERE type=? AND json_extract(provenance,'$.planning_job')=? ORDER BY id DESC LIMIT 1001",
                (node_type, job_id)).fetchall()
            if len(rows) > 1000:
                raise GraphError("graph.planning_job_history_limit")
            return [self._row_node(row) for row in rows]

    def latest_run_receipt(self, run_id: str, *, effect: str) -> Node | None:
        """Select a run's latest matching receipt before applying the row bound."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM nodes WHERE type='Receipt' AND json_extract(payload,'$.run')=? "
                "AND json_extract(payload,'$.effect')=? ORDER BY created_at DESC,id DESC LIMIT 1",
                (run_id, effect)).fetchone()
        return self._row_node(row) if row else None

    def events_matching(
        self, *, kind: str, action: str | None = None,
        result_contains: str | None = None, limit: int = 100,
        newest_first: bool = True,
    ) -> list[Node]:
        """Return a bounded Event payload match without decoding history."""
        if limit < 1:
            raise GraphError("graph.event_limit_invalid", limit)
        clauses = ["type = 'Event'", "json_extract(payload, '$.kind') = ?"]
        params: list[object] = [kind]
        if action is not None:
            clauses.append("json_extract(payload, '$.action') = ?")
            params.append(action)
        if result_contains is not None:
            clauses.append("""
                EXISTS (
                    SELECT 1
                    FROM json_tree(nodes.payload, '$.result') AS result
                    WHERE CAST(result.value AS TEXT) = ?
                )
            """)
            params.append(result_contains)
        order = "DESC" if newest_first else "ASC"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM nodes WHERE " + " AND ".join(clauses)
                + f" ORDER BY id {order} LIMIT ?",
                params,
            ).fetchall()
        return [self._row_node(row) for row in rows]

    def iter_events(self, *, kind: str, batch_size: int = 500):
        """Stream one Event kind in bounded batches without loading all history."""
        if not isinstance(kind, str) or not kind or type(batch_size) is not int or not 1 <= batch_size <= 1000:
            raise GraphError("graph.event_filter_invalid")
        with self._lock:
            cursor = self._conn.execute(
                "SELECT * FROM nodes WHERE type='Event' AND json_extract(payload,'$.kind')=? ORDER BY id",
                (kind,))
            try:
                while rows := cursor.fetchmany(batch_size):
                    yield from (self._row_node(row) for row in rows)
            finally:
                cursor.close()

    def events_with_kind_prefix(
        self, *, kind_prefix: str, payload_equals: Mapping[str, object] | None = None,
        creator: str | None = None, limit: int = 100,
        newest_first: bool = True,
    ) -> list[Node]:
        """Return bounded Events after filtering their payload in SQLite.

        Prefix consumers such as Brain must filter before applying ``limit``.
        Reading the newest N Events and filtering them in Python silently loses
        older matching facts whenever unrelated Event traffic fills the window.
        """
        if (not isinstance(kind_prefix, str) or not kind_prefix or limit < 1
                or (creator is not None
                    and (not isinstance(creator, str) or not creator))):
            raise GraphError("graph.event_filter_invalid")
        clauses = [
            "type = 'Event'",
            "substr(CAST(json_extract(payload, '$.kind') AS TEXT), 1, length(?)) = ?",
        ]
        params: list[object] = [kind_prefix, kind_prefix]
        if creator is not None:
            clauses.append("json_extract(provenance, '$.creator') = ?")
            params.append(creator)
        for key, value in (payload_equals or {}).items():
            if (not isinstance(key, str) or not key
                    or not key.replace("_", "a").isalnum()):
                raise GraphError("graph.event_filter_invalid", key)
            clauses.append("json_extract(payload, ?) = ?")
            params.extend((f"$.{key}", value))
        order = "DESC" if newest_first else "ASC"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM nodes WHERE " + " AND ".join(clauses)
                + f" ORDER BY id {order} LIMIT ?",
                params,
            ).fetchall()
        return [self._row_node(row) for row in rows]

    def produced_events(self, node_id: str, *, kind: str) -> list[Node]:
        """Events on asserted ``produced`` edges out of one node, one kind.

        The keyed form of the recurring consumer scan (``neighbors`` plus a
        Python-side type/kind filter): the Event-type and kind predicates
        run in SQLite, and callers get ascending-id order deterministically.
        """
        if not isinstance(kind, str) or not kind:
            raise GraphError("graph.event_filter_invalid", kind)
        with self._lock:
            rows = self._conn.execute(
                "SELECT n.* FROM edges e JOIN nodes n ON n.id = e.dst"
                " WHERE e.src = ? AND e.type = 'produced'"
                " AND e.kind = 'asserted' AND n.type = 'Event'"
                " AND json_extract(n.payload, '$.kind') = ?"
                " ORDER BY n.id ASC",
                (node_id, kind),
            ).fetchall()
        return [self._row_node(row) for row in rows]

    def mission_events(
        self,
        *,
        after: str = "",
        limit: int = 100,
        mission_id: str | None = None,
        kind: str | None = None,
    ) -> tuple[list[tuple[Node, str]], bool]:
        """Return one bounded page of mission-associated Events.

        The exclusive Event-id cursor, Event type, optional mission/kind
        filters, ascending order, and ``limit + 1`` truncation probe all stay
        in SQLite.  Callers therefore never materialize Event history merely
        to read a page.  If malformed historical edges associate one Event
        with multiple Missions, the lowest Mission id wins deterministically.
        """
        if limit < 1:
            raise GraphError("graph.event_limit_invalid", limit)
        clauses = ["ev.type = ?", "ev.id > ?"]
        params: list[object] = ["Event", after]
        if mission_id:
            clauses.append("mission.id = ?")
            params.append(mission_id)
        if kind:
            clauses.append("json_extract(ev.payload, '$.kind') = ?")
            params.append(kind)
        params.append(limit + 1)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT ev.*, MIN(mission.id) AS mission_id
                FROM nodes AS ev
                JOIN edges AS produced
                  ON produced.dst = ev.id
                 AND produced.type = 'produced'
                 AND produced.kind = 'asserted'
                JOIN nodes AS run
                  ON run.id = produced.src
                 AND run.type = 'Run'
                JOIN edges AS executed
                  ON executed.dst = run.id
                 AND executed.type = 'executed_as'
                 AND executed.kind = 'asserted'
                JOIN nodes AS mission
                  ON mission.id = executed.src
                 AND mission.type = 'Mission'
                WHERE """ + " AND ".join(clauses) + """
                GROUP BY ev.id
                ORDER BY ev.id ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
        has_more = len(rows) > limit
        return [(self._row_node(row), row["mission_id"]) for row in rows[:limit]], has_more

    # -- keyed Brain safety-fact lookups -------------------------------------
    #
    # Each method is one hand-written query for one named fact shape. Every
    # kind/payload/provenance/edge predicate is applied inside SQLite before
    # any row-count bound; none of them scans a capped newest-first window
    # and filters in Python. See the SQL constants at module top.
    def latest_diagnosis(
        self, *, kind_prefix: str, repository_identity: str, creator: str,
    ) -> Node | None:
        """Return the newest diagnosis Event for one repository, or None.

        Brain diagnosis facts are Events keyed by their ``kind`` prefix and
        the ``repository_identity`` payload field recorded by ``creator``.
        The predicates are evaluated by SQLite ahead of the single-row bound,
        so a fact stays findable no matter how much unrelated Event traffic
        was recorded after it.
        """
        if (not isinstance(kind_prefix, str) or not kind_prefix
                or not isinstance(repository_identity, str)
                or not repository_identity
                or not isinstance(creator, str) or not creator):
            raise GraphError("graph.diagnosis_lookup_invalid")
        with self._lock:
            row = self._conn.execute(
                _LATEST_DIAGNOSIS_SQL,
                (kind_prefix, kind_prefix, repository_identity, creator),
            ).fetchone()
        return self._row_node(row) if row is not None else None

    def authorization_status(
        self, authorization_id: str, *,
        authorization_kind: str, action_kind: str, creator: str,
    ) -> dict[str, object] | None:
        """Resolve one authorization Decision to executed/withdrawn/pending.

        Returns None when ``authorization_id`` does not name a Decision of
        ``authorization_kind`` recorded by ``creator``. Otherwise a dict with
        the Decision, its latest asserted Answer (Answer-edge validated in
        SQL), the earliest matching ``action_kind`` Event, and ``status``:

        - ``executed`` — an ``action_kind`` Event by ``creator`` carries this
          ``authorization_id`` in its payload;
        - ``withdrawn`` — unexecuted, and the latest asserted Answer chose
          ``withdrawn``;
        - ``pending`` — unexecuted and not withdrawn.

        Each step applies its payload/provenance/edge predicates inside
        SQLite; no capped Decision or Event history is materialized.
        """
        if (not isinstance(authorization_id, str) or not authorization_id
                or not isinstance(authorization_kind, str)
                or not authorization_kind
                or not isinstance(action_kind, str) or not action_kind
                or not isinstance(creator, str) or not creator):
            raise GraphError("graph.authorization_lookup_invalid")
        with self._lock:
            decision_row = self._conn.execute(
                _AUTHORIZATION_DECISION_SQL,
                (authorization_id, authorization_kind, creator),
            ).fetchone()
            if decision_row is None:
                return None
            answer_row = self._conn.execute(
                _AUTHORIZATION_LATEST_ANSWER_SQL, (authorization_id,),
            ).fetchone()
            action_row = self._conn.execute(
                _AUTHORIZATION_ACTION_SQL,
                (action_kind, authorization_id, creator),
            ).fetchone()
        answer = self._row_node(answer_row) if answer_row is not None else None
        action = self._row_node(action_row) if action_row is not None else None
        if action is not None:
            status = "executed"
        elif answer is not None and answer.payload.get("choice") == "withdrawn":
            status = "withdrawn"
        else:
            status = "pending"
        return {
            "status": status, "decision": self._row_node(decision_row),
            "answer": answer, "action": action,
        }

    def trust_judgment_pairs(
        self, *, repository_identity: str, action_class: str, trust_band: str,
        trust_contract_version: int, decision_kinds: Sequence[str],
        action_kind: str, creator: str,
    ) -> list[tuple[Node, Node | None]]:
        """Return ULID-ordered trust-relevant Decision/Event pairs.

        For one ``repository_identity``/``action_class``/``trust_band`` key,
        branch one of the SQL join pairs each keyed ``action_kind`` Event
        with the keyed Decision its ``authorization_id`` names; branch two
        keeps keyed Decisions (``decision_kinds``, recorded by ``creator``)
        that have no such Event, paired with None. Ordering is ``(decision
        id, event id)`` ascending, straight from SQLite — the O(Decisions x
        Events) Python double loop this replaces is not reintroduced at any
        step.
        """
        if (not isinstance(repository_identity, str)
                or not repository_identity
                or not isinstance(action_class, str) or not action_class
                or not isinstance(trust_band, str) or not trust_band
                or type(trust_contract_version) is not int
                or not isinstance(action_kind, str) or not action_kind
                or not isinstance(creator, str) or not creator
                or not isinstance(decision_kinds, (list, tuple))
                or len(decision_kinds) != 2
                or any(not isinstance(kind, str) or not kind
                       for kind in decision_kinds)):
            raise GraphError("graph.trust_judgment_lookup_invalid")
        event_params = (
            action_kind, trust_contract_version, repository_identity,
            action_class, trust_band,
        )
        decision_params = (
            creator, trust_contract_version, repository_identity,
            action_class, trust_band, decision_kinds[0], decision_kinds[1],
        )
        with self._lock:
            rows = self._conn.execute(
                _TRUST_JUDGMENT_PAIRS_SQL,
                (*event_params, *decision_params, *decision_params,
                 *event_params),
            ).fetchall()
            return [
                (self._row_node(row),
                 self.get(row["event_id"]) if row["event_id"] else None)
                for row in rows
            ]

    def recent(self, *, limit: int = 25) -> list[Node]:
        """Newest nodes across all types — the activity feed's source."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM nodes ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._row_node(r) for r in rows]

    # -- edges -------------------------------------------------------------
    def neighbors(
        self,
        node_id: str,
        *,
        edge_type: str | None = None,
        direction: str = "out",
        kind: str = "asserted",
    ) -> list[tuple[Edge, Node]]:
        clauses, params = ["e.kind = ?"], [kind]
        if edge_type is not None:
            clauses.append("e.type = ?")
            params.append(edge_type)
        results: list[tuple[Edge, Node]] = []
        with self._lock:
            if direction in ("out", "both"):
                rows = self._conn.execute(
                    "SELECT e.*, n.id AS n_id FROM edges e JOIN nodes n ON n.id = e.dst"
                    f" WHERE e.src = ? AND {' AND '.join(clauses)}",
                    [node_id, *params],
                ).fetchall()
                results.extend((_edge(r), self.require(r["n_id"])) for r in rows)
            if direction in ("in", "both"):
                rows = self._conn.execute(
                    "SELECT e.*, n.id AS n_id FROM edges e JOIN nodes n ON n.id = e.src"
                    f" WHERE e.dst = ? AND {' AND '.join(clauses)}",
                    [node_id, *params],
                ).fetchall()
                results.extend((_edge(r), self.require(r["n_id"])) for r in rows)
        return results

    def lineage(self, node_id: str, *, max_depth: int = 12) -> list[dict[str, object]]:
        """Walk asserted edges backwards from a node: every path step that
        answers "why does this exist". Compatibility fields ``edge`` and
        ``node`` are accompanied by deterministic traversal metadata."""
        seen = {node_id}
        frontier = [node_id]
        out: list[dict[str, object]] = []
        for depth in range(1, max_depth + 1):
            next_frontier: list[str] = []
            for current in sorted(frontier):
                incoming = sorted(
                    self.neighbors(current, direction="in"),
                    key=lambda pair: (pair[0].type, pair[1].created_at, pair[1].id,
                                      pair[0].id),
                )
                for edge, node in incoming:
                    if node.id in seen:
                        continue
                    seen.add(node.id)
                    out.append({"edge": edge, "node": node, "depth": depth,
                                "connected_through": current,
                                "direction": "incoming"})
                    next_frontier.append(node.id)
                outgoing = sorted(
                    self.neighbors(current, direction="out"),
                    key=lambda pair: (pair[0].type, pair[1].created_at, pair[1].id,
                                      pair[0].id),
                )
                for edge, node in outgoing:
                    # follow provenance-ish out edges too (derived_from, supersedes)
                    if edge.type in ("derived_from", "supersedes") and node.id not in seen:
                        seen.add(node.id)
                        out.append({"edge": edge, "node": node, "depth": depth,
                                    "connected_through": current,
                                    "direction": "outgoing"})
                        next_frontier.append(node.id)
            if not next_frontier:
                break
            frontier = next_frontier
        return out

    def head_of(self, node_id: str) -> Node:
        """Follow incoming `supersedes` edges (new --supersedes--> old) to the
        newest version of an artifact."""
        current = self.require(node_id)
        for _ in range(64):
            newer = self.neighbors(current.id, edge_type="supersedes", direction="in")
            if not newer:
                return current
            newer.sort(key=lambda pair: pair[1].id)
            current = newer[-1][1]
        raise GraphError("graph.supersedes_cycle", node_id)

class _FrozenDict(dict):
    """Read-only dict for cached node payloads.

    Cached nodes are shared across callers and the append-only contract
    means stored payloads never change; a mutating caller fails loudly
    instead of corrupting the shared cache. Subclassing dict keeps
    `isinstance(payload, dict)` guards and json serialization working.
    Copy with `dict(payload)` before modifying.
    """

    def _readonly(self, *args, **kwargs):
        raise TypeError(
            "graph node payloads are read-only; copy with dict(payload)")

    __setitem__ = __delitem__ = _readonly
    clear = pop = popitem = setdefault = update = _readonly
    __ior__ = _readonly

    # Copies are legitimately mutable: hand back plain dicts so
    # copy.deepcopy / copy.copy / pickling never route through the
    # blocked __setitem__ during reconstruction.
    def __copy__(self) -> dict:
        return dict(self)

    def __deepcopy__(self, memo) -> dict:
        import copy as _copy
        return {key: _copy.deepcopy(value, memo)
                for key, value in self.items()}

    def __reduce__(self):
        return (dict, (dict(self),))


class _FrozenList(list):
    """Read-only list for node payloads and provenance.

    Same contract as _FrozenDict: nodes are shared across callers (the
    bounded read cache hands out one identical object) and the append-only
    guarantee means stored values never change, so a mutating caller fails
    loudly instead of corrupting the shared object. Subclassing list keeps
    `==` against plain lists, `isinstance(value, list)` guards, and json
    serialization working. Copy with `list(value)` or copy.deepcopy before
    modifying.
    """

    def _readonly(self, *args, **kwargs):
        raise TypeError(
            "graph node payloads are read-only; copy with list(value)")

    __setitem__ = __delitem__ = _readonly
    append = extend = insert = remove = pop = clear = _readonly
    sort = reverse = _readonly
    __iadd__ = __imul__ = _readonly

    # Copies are legitimately mutable: hand back plain lists so
    # copy.deepcopy / copy.copy / pickling never route through the
    # blocked mutators during reconstruction.
    def __copy__(self) -> list:
        return list(self)

    def __deepcopy__(self, memo) -> list:
        import copy as _copy
        return [_copy.deepcopy(item, memo) for item in self]

    def __reduce__(self):
        return (list, (list(self),))


def _freeze(value: object) -> object:
    if type(value) is dict or isinstance(value, dict):
        return _FrozenDict({
            key: (
                _freeze(item)
                if type(item) is dict or type(item) is list
                or isinstance(item, (dict, list))
                else item)
            for key, item in value.items()})
    if type(value) is list or isinstance(value, list):
        return _FrozenList([
            (
                _freeze(item)
                if type(item) is dict or type(item) is list
                or isinstance(item, (dict, list))
                else item)
            for item in value])
    return value


def _node(row: sqlite3.Row) -> Node:
    return Node(
        id=row["id"], type=row["type"], schema_version=row["schema_version"],
        payload=_freeze(json.loads(row["payload"])),
        provenance=_freeze(json.loads(row["provenance"])),
        digest=row["digest"], created_at=row["created_at"],
    )


def _edge(row: sqlite3.Row) -> Edge:
    return Edge(
        id=row["id"], src=row["src"], dst=row["dst"], type=row["type"],
        kind=row["kind"], weight=row["weight"], method=row["method"],
        created_at=row["created_at"],
    )


def _envelope_commitment(
    node_id: str, node_type: str, schema_version: int,
    digest: str, provenance: Mapping[str, object], created_at: str,
) -> str:
    envelope = {
        "created_at": created_at,
        "digest": digest,
        "id": node_id,
        "provenance": dict(provenance) if isinstance(provenance, dict) else provenance,
        "schema_version": schema_version,
        "type": node_type,
    }
    canonical = canonical_json(envelope)
    return hashlib.sha256(
        (_ENVELOPE_DOMAIN + ":").encode("utf-8") + canonical.encode("utf-8")
    ).hexdigest()


def _edge_commitment(
    src: str, dst: str, type: str, kind: str,
    weight: float | None, method: str | None, created_at: str,
) -> str:
    edge_data = {
        "created_at": created_at,
        "dst": dst,
        "kind": kind,
        "method": method,
        "src": src,
        "type": type,
        "weight": weight,
    }
    canonical = canonical_json(edge_data)
    return hashlib.sha256(
        (_EDGE_DOMAIN + ":").encode("utf-8") + canonical.encode("utf-8")
    ).hexdigest()


def _envelope_chain_hash(previous_hash: str, commitment: str) -> str:
    return hashlib.sha256(
        (_ENVELOPE_CHAIN_DOMAIN + ":").encode("utf-8")
        + (previous_hash + commitment).encode("ascii")
    ).hexdigest()


def _edge_chain_hash(previous_hash: str, commitment: str) -> str:
    return hashlib.sha256(
        (_EDGE_CHAIN_DOMAIN + ":").encode("utf-8")
        + (previous_hash + commitment).encode("ascii")
    ).hexdigest()


def _chain_hash(previous_hash: str, digest: str) -> str:
    return hashlib.sha256((previous_hash + digest).encode("ascii")).hexdigest()


def _chain_report(
    healthy: bool,
    checked: int,
    grandfathered: int,
    node_id: str | None = None,
    reason: str | None = None,
) -> dict[str, object]:
    first_break = (
        {"node_id": node_id, "reason": reason} if node_id is not None else None
    )
    return {
        "healthy": healthy,
        "checked_count": checked,
        "grandfathered_count": grandfathered,
        "first_break": first_break,
    }


def _edge_chain_report(
    healthy: bool,
    checked: int,
    grandfathered: int,
    edge_id: int | None = None,
    reason: str | None = None,
) -> dict[str, object]:
    first_break = (
        {"edge_id": edge_id, "reason": reason} if edge_id is not None else None
    )
    return {
        "healthy": healthy,
        "checked_count": checked,
        "grandfathered_count": grandfathered,
        "first_break": first_break,
    }


class _ChainCursor:
    """Per-dimension scan state; freezes its report at the first break."""

    __slots__ = ("checked", "grandfathered", "previous", "started",
                 "report", "break_index")

    def __init__(self) -> None:
        self.checked = 0
        self.grandfathered = 0
        self.previous = ""
        self.started = False
        self.report: dict[str, object] | None = None
        self.break_index: int | None = None

    def break_at(self, index: int, node_id: str, reason: str) -> None:
        if self.report is None:
            self.report = _chain_report(
                False, self.checked, self.grandfathered, node_id, reason)
            self.break_index = index

    def result(self) -> tuple[dict[str, object], int | None]:
        if self.report is None:
            self.report = _chain_report(True, self.checked, self.grandfathered)
        return self.report, self.break_index


class _NodeChainScan:
    """Single-pass payload/envelope chain verification over ordered rows.

    One read+parse pass feeds both chain reports: each row's payload is
    decoded and hashed once, and the shared digest drives both dimensions.
    A dimension that has broken stops accumulating counts, which reproduces
    the standalone per-chain early-return reports exactly.
    """

    def __init__(self, *, envelope_supported: bool = True) -> None:
        self._envelope_supported = envelope_supported
        self._payload = _ChainCursor()
        self._envelope = _ChainCursor()

    def feed(self, index: int, row: sqlite3.Row) -> bool:
        """Fold one row into both chains; False when both are resolved."""
        payload_active = self._payload.report is None
        envelope_active = (
            self._envelope_supported and self._envelope.report is None)
        if not payload_active and not envelope_active:
            return False
        try:
            payload = json.loads(row["payload"])
            actual_digest = content_digest(payload)
        except (json.JSONDecodeError, TypeError, ValueError):
            self._payload.break_at(index, row["id"], "payload_invalid")
            self._envelope.break_at(index, row["id"], "payload_invalid")
            return False
        if actual_digest != row["digest"]:
            self._payload.break_at(index, row["id"], "content_digest_mismatch")
            self._envelope.break_at(index, row["id"], "content_digest_mismatch")
            return False
        if payload_active:
            self._feed_payload_chain(index, row)
        if envelope_active:
            self._feed_envelope_chain(index, row)
        return (self._payload.report is None
                or (self._envelope_supported and self._envelope.report is None))

    def _feed_payload_chain(self, index: int, row: sqlite3.Row) -> None:
        cursor = self._payload
        stored_hash = row["chain_hash"]
        if not cursor.started and stored_hash is None:
            cursor.grandfathered += 1
            return
        if stored_hash is None:
            cursor.break_at(index, row["id"], "chain_hash_missing")
            return
        cursor.started = True
        expected = _chain_hash(cursor.previous, row["digest"])
        if stored_hash != expected:
            cursor.break_at(index, row["id"], "chain_hash_mismatch")
            return
        cursor.previous = stored_hash
        cursor.checked += 1

    def _feed_envelope_chain(self, index: int, row: sqlite3.Row) -> None:
        cursor = self._envelope
        try:
            provenance = json.loads(row["provenance"])
        except (json.JSONDecodeError, TypeError, ValueError):
            cursor.break_at(index, row["id"], "provenance_invalid")
            return
        stored_commitment = row["envelope_commitment"]
        stored_chain = row["envelope_chain_hash"]
        if not cursor.started and stored_commitment is None and stored_chain is None:
            cursor.grandfathered += 1
            return
        if stored_commitment is None or stored_chain is None:
            cursor.break_at(index, row["id"], "envelope_chain_hash_missing")
            return
        expected_commitment = _envelope_commitment(
            row["id"], row["type"], row["schema_version"],
            row["digest"], provenance, row["created_at"])
        if stored_commitment != expected_commitment:
            cursor.break_at(index, row["id"], "envelope_commitment_mismatch")
            return
        cursor.started = True
        expected_chain = _envelope_chain_hash(cursor.previous, expected_commitment)
        if stored_chain != expected_chain:
            cursor.break_at(index, row["id"], "envelope_chain_hash_mismatch")
            return
        cursor.previous = stored_chain
        cursor.checked += 1

    def payload_result(self) -> tuple[dict[str, object], int | None]:
        return self._payload.result()

    def envelope_result(self) -> tuple[dict[str, object], int | None]:
        return self._envelope.result()


def _scan_edge_chain_rows(
    rows: Sequence[sqlite3.Row],
) -> tuple[dict[str, object], int | None]:
    """Asserted-edge chain verification; returns (report, break index)."""
    grandfathered = 0
    checked = 0
    previous_hash = ""
    chaining_started = False
    for index, row in enumerate(rows):
        stored_commitment = row["commitment"]
        stored_chain = row["chain_hash"]
        if not chaining_started and stored_commitment is None and stored_chain is None:
            grandfathered += 1
            continue
        if stored_commitment is None or stored_chain is None:
            return _edge_chain_report(
                False, checked, grandfathered, row["id"],
                "edge_chain_hash_missing"), index
        expected_commitment = _edge_commitment(
            row["src"], row["dst"], row["type"], row["kind"],
            row["weight"], row["method"], row["created_at"])
        if stored_commitment != expected_commitment:
            return _edge_chain_report(
                False, checked, grandfathered, row["id"],
                "edge_commitment_mismatch"), index
        chaining_started = True
        expected_chain = _edge_chain_hash(previous_hash, expected_commitment)
        if stored_chain != expected_chain:
            return _edge_chain_report(
                False, checked, grandfathered, row["id"],
                "edge_chain_hash_mismatch"), index
        previous_hash = stored_chain
        checked += 1
    return _edge_chain_report(True, checked, grandfathered), None


def _aggregate_first_break(
    *dimensions: tuple[int | None, int, str, dict[str, object]],
) -> dict[str, object] | None:
    """Pick the earliest-failing dimension's first_break for the aggregate.

    Each entry is (break index in its own scan, dimension order, name,
    component report); ordering follows scan order, so node dimensions
    outrank the edge dimension at equal indices.
    """
    broken = [entry for entry in dimensions if entry[0] is not None]
    if not broken:
        return None
    _, _, name, report = min(broken, key=lambda entry: (entry[0], entry[1]))
    component = report.get("first_break") or {}
    return {"dimension": name, **component}


def _copy_integrity(report: dict[str, object]) -> dict[str, object]:
    """Detach an aggregate report from the cached copy it came from.

    The component reports and ``first_break`` are the only nested values,
    and each is a flat dict, so one level of copying is enough to keep a
    caller's mutations out of the cache (and vice versa)."""
    copied = dict(report)
    for key in ("first_break", "payload_chain", "envelope_chain", "edge_chain"):
        value = copied.get(key)
        if isinstance(value, dict):
            copied[key] = dict(value)
    return copied
