"""Bounded native observations for the existing deterministic grooming matcher."""

import copy
import hashlib
import json
import sys
import time

from agentos import queue_groom
from .database import StorageError, require_project
from .graph import GraphStore
from .ideas import require_complete, require_project_edges, decision_targets

NODE_TYPES = ("Idea", "Conversation", "Decision", "Mission", "Run", "Receipt", "PullRequest")
EDGE_TYPES = ("supersedes", "derived_from", "proposes", "executed_as", "delivered_as", "receipt_of")
from .query_pages import complete_rows
from .database import budgeted

# The matcher reads a dozen scalar fields. Ideas are loaded whole (small);
# every other node is projected to these keys inside PostgreSQL, so a
# Mission carrying a 578 KB planning projection or a Conversation carrying
# 1.5 MB of prompts costs a few hundred bytes here. Only merge Receipts and
# grooming Decisions take part; the live graph's 20k Receipts and 1.5k
# Decisions (104 MB together) tripped the caps on every sweep since the
# native cutover (storage.groom_observation_limit, 2026-09-16).
PROJECTED_KEYS = ("status", "text", "tags", "repository_root", "repository", "kind", "suggestion_key",
                  "effect", "sha", "merge_sha", "url", "number", "state", "superseded_by", "goal",
                  "title", "work_binding", "head_commit", "merged")
GROOMING_DECISION_KINDS = (queue_groom.RETIREMENT_SUGGESTION_KIND, queue_groom.RETIREMENT_BATCH_KIND)
PAYLOAD_PROJECTION = (
    "CASE WHEN type='Idea' OR query_payload IS NULL THEN payload ELSE convert_to(coalesce("
    "(SELECT jsonb_object_agg(key, value) FROM jsonb_each(query_payload) WHERE key=ANY(%s)),"
    "'{}'::jsonb)::text,'UTF8') END")
# The stored digests come first, so only merge Receipts and grooming
# Decisions open their documents; the digest alone never admits a row.
INVENTORY_FILTER = (
    "(type=ANY(%s) OR (type='Receipt' AND query_effect=md5('merge') AND query_payload->>'effect'='merge') "
    "OR (type='Decision' AND query_kind=ANY(%s) AND query_payload->>'kind'=ANY(%s)))")
FULL_TYPES = ("Idea", "Conversation", "Mission", "Run", "PullRequest")


def observation_budget():
    from agentos import policy
    return policy.get_int('limits.complete_observation_bytes')


#: One pass's result per project, reused while nothing the matcher reads has
#: changed. Every sweep read the whole graph again (about 30 s of disk reads
#: each five minutes on the idle core, 2026-11-13), and other queries waited
#: on the disk past their statement limit.
_RESULTS = {}
#: A result is read again after this long whatever the key says.
RESULT_SECONDS = 3600.0
#: The projected nodes and the edges a pass read, per project, so a pass whose
#: inputs changed reads only what is new. On a busy core almost every pass saw
#: a new Run or Conversation, and each read every projection and every edge
#: again: 6 s per pass, 4,000 passes, 6% of database time (2026-11-25). Graph
#: rows are append-only: a node is reused only while its digest is unchanged,
#: and an edge id is taken under the graph head lock, so the edges at or below
#: the head a snapshot sees are complete. All of it is read again after
#: RESULT_SECONDS.
_SEEN = {}
#: Link edges in the key. The matcher reads derived_from only from a new
#: Conversation to its Idea, and a new Conversation is already in the key.
#: Other writers append derived_from edges all the time (Mission to Mission,
#: Evidence to Idea: 290 of the last 400 edges on the idle core), so a key
#: that counted them never repeated.
LINK_TYPES = ("supersedes", "proposes", "executed_as", "delivered_as")
#: A result is stored for reuse only when the newest node the matcher reads is
#: older than this: its edges are written in the seconds after the node.
SETTLE_SECONDS = 120.0
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
INPUTS_KEY = (
    "SELECT ARRAY(SELECT (SELECT max(id) FROM graph_nodes WHERE workspace_id=%(w)s AND project_id=%(p)s AND type=wanted.kind) "
    "FROM unnest(%(full)s::text[]) WITH ORDINALITY AS wanted(kind, place) ORDER BY place) AS nodes, "
    "(SELECT ARRAY[count(*)::text, max(id)] FROM graph_nodes WHERE workspace_id=%(w)s AND project_id=%(p)s "
    "AND type='Receipt' AND query_effect=md5('merge') AND query_payload->>'effect'='merge') AS receipts, "
    "(SELECT ARRAY[count(*)::text, max(id)] FROM graph_nodes WHERE workspace_id=%(w)s AND project_id=%(p)s "
    "AND type='Decision' AND query_kind=ANY(%(kinds_md5)s) AND query_payload->>'kind'=ANY(%(kinds)s)) AS decisions, "
    "(SELECT max(id) FROM graph_edges WHERE workspace_id=%(w)s AND project_id=%(p)s AND kind='asserted' "
    "AND type=ANY(%(links)s)) AS links, "
    "(SELECT ARRAY[count(*), max(e.id)] FROM graph_nodes r JOIN graph_edges e ON e.workspace_id=r.workspace_id "
    "AND e.src=r.id AND e.type='receipt_of' WHERE r.workspace_id=%(w)s AND r.project_id=%(p)s AND r.type='Receipt' "
    "AND r.query_effect=md5('merge') AND r.query_payload->>'effect'='merge' AND e.project_id=%(p)s "
    "AND e.kind='asserted') AS receipt_links")


def inputs_key(conn, graph):
    """What the matcher's inputs depend on, read through indexes.

    The graph only grows. The matcher reads every node of FULL_TYPES, merge
    Receipts, grooming Decisions, the asserted edges of LINK_TYPES between
    those nodes, a derived_from edge from a Conversation to its Idea, and a
    receipt_of edge only when its source is a merge Receipt. A sweep's own
    Receipt and its edge are none of these, so an idle pass changes nothing.
    """
    row = conn.execute(INPUTS_KEY, {
        "w": graph.scope.workspace, "p": graph.project, "full": list(FULL_TYPES),
        "kinds": list(GROOMING_DECISION_KINDS),
        "kinds_md5": [hashlib.md5(kind.encode()).hexdigest() for kind in GROOMING_DECISION_KINDS],
        "links": list(LINK_TYPES)}).fetchone()
    return json.dumps([row["nodes"], row["receipts"], row["decisions"], row["links"], row["receipt_links"]])


def _created(identity):
    """Creation time of a ULID id in seconds, or None. Run ids are lower case."""
    stamp = str(identity)[:10].upper()
    if len(stamp) != 10 or any(char not in _CROCKFORD for char in stamp):
        return None
    return sum(_CROCKFORD.index(char) << (5 * place) for place, char in enumerate(reversed(stamp))) / 1000


def settled(key, now=None):
    """Whether the newest node in the key is old enough for its edges to exist.

    The newest is chosen by creation time, not by string order: a lower-case
    Run id sorts after every upper-case id, and the earlier string-order check
    refused every key with a Run in it, so nothing was ever stored (2026-11-13).
    """
    times = [_created(identity) for identity in json.loads(key)[0] if identity]
    if any(created is None for created in times):
        return False
    if not times:
        return True
    return (time.time() if now is None else now) - max(times) >= SETTLE_SECONDS


def _projected(conn, graph, identities):
    """(digest, type, projected payload bytes, created_at) for each node read."""
    if not identities:
        return {}
    return {row["id"]: (row["digest"], sys.intern(row["type"]), bytes(row["payload"]), row["created_at"])
            for row in conn.execute(f"SELECT id,digest,type,{PAYLOAD_PROJECTION} AS payload,created_at FROM graph_nodes "
                "WHERE workspace_id=%s AND project_id=%s AND id=ANY(%s)",
                (list(PROJECTED_KEYS), graph.scope.workspace, graph.project, identities))}


def _edges(conn, graph, after, through):
    return [(row["src"], row["dst"], sys.intern(row["type"])) for row in complete_rows(conn,
            "SELECT src,dst,type FROM graph_edges WHERE workspace_id=%s AND project_id=%s "
            "AND kind='asserted' AND type=ANY(%s) AND id>%s AND id<=%s ORDER BY id",
            (graph.scope.workspace, graph.project, list(EDGE_TYPES), after, through))]


def _observe(conn, graph, scope_key, budget):
    """The matcher's nodes and edges, reading only what the last pass did not."""
    seen = _SEEN.get(scope_key)
    if seen is None or time.monotonic() - seen["at"] >= RESULT_SECONDS:
        seen = {"at": time.monotonic(), "nodes": {}, "through": 0, "edges": ()}
    inventory = list(complete_rows(conn, "SELECT id,digest FROM graph_nodes "
        f"WHERE workspace_id=%s AND project_id=%s AND {INVENTORY_FILTER} ORDER BY id",
        (graph.scope.workspace, graph.project, list(FULL_TYPES),
         [hashlib.md5(kind.encode()).hexdigest() for kind in GROOMING_DECISION_KINDS],
         list(GROOMING_DECISION_KINDS))))
    missing = [row["id"] for row in inventory if seen["nodes"].get(row["id"], (None,))[0] != row["digest"]]
    fresh = _projected(conn, graph, missing)
    records = {row["id"]: fresh.get(row["id"]) or seen["nodes"][row["id"]] for row in inventory}
    node_bytes = sum(len(record[2]) for record in records.values())
    if node_bytes > budget:
        raise StorageError("storage.groom_observation_limit")
    through = conn.execute("SELECT edge_position FROM graph_heads WHERE workspace_id=%s",
                           (graph.scope.workspace,)).fetchone()["edge_position"]
    after, known = (seen["through"], seen["edges"]) if seen["through"] <= through else (0, ())
    edges = [*known, *_edges(conn, graph, after, through)]
    observed = node_bytes + sum(len(src) + len(dst) + len(kind) for src, dst, kind in edges)
    if observed > budget:
        raise StorageError("storage.groom_observation_limit")
    _SEEN[scope_key] = {"at": seen["at"], "nodes": records, "through": through, "edges": tuple(edges)}
    return records, edges, observed


@budgeted('report')
def load(graph, *, canonical_repository_identity):
    budget = observation_budget()
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        require_project(conn, graph.scope, graph.project)
        require_complete(GraphStore(conn, graph.scope, graph.project, project_only=True))
        # The cheap guard runs on every pass, also when the stored result is reused.
        require_project_edges(conn, graph.scope, graph.project, "storage.groom_observation_project_mismatch",
                              types=EDGE_TYPES)
        scope_key = (str(graph.scope.workspace), str(graph.project))
        key, stored = inputs_key(conn, graph), _RESULTS.get(scope_key)
        if stored is not None and stored[0] == key and time.monotonic() - stored[1] < RESULT_SECONDS:
            # The size limit is a refusal of the observation, so a stored one is held to it too.
            if stored[3] > budget:
                raise StorageError("storage.groom_observation_limit")
            return copy.deepcopy(stored[2])
        records, edges, observed = _observe(conn, graph, scope_key, budget)
        nodes = {identity: {"type": record[1], "payload": json.loads(record[2]), "created_at": record[3]}
                 for identity, record in records.items()}
    report = queue_groom.groom_report_from_records(
        {key: node for key, node in nodes.items() if node["type"] != "Decision"}, edges,
        canonical_repository_identity=canonical_repository_identity)
    valid = {key for key, node in nodes.items() if node["type"] == "Idea" and queue_groom._valid_repository_root(node["payload"])}
    inputs = {key: node for key, node in nodes.items() if node["type"] in {"Idea", "Conversation", "Decision"}}
    result = (queue_groom.completed_matches_from_report(report, valid),
              queue_groom.idea_pass_from_records(inputs, edges, canonical_repository_identity=canonical_repository_identity))
    if settled(key):
        _RESULTS[scope_key] = (key, time.monotonic(), copy.deepcopy(result), observed)
    else:
        _RESULTS.pop(scope_key, None)
    return result


@budgeted('report')
def batch_fingerprints(graph):
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        require_project(conn, graph.scope, graph.project)
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        require_complete(tx)
        from .query_documents import literal_clause
        rows = list(complete_rows(conn, "SELECT id,octet_length(payload) AS bytes FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Decision' "
            + literal_clause(conn, graph.scope, graph.project, 'Decision', 'kind', 'queue_groom_retirement_batch')
            + "AND convert_from(payload,'UTF8')::jsonb->>'kind'='queue_groom_retirement_batch' ORDER BY id",
            (graph.scope.workspace, graph.project)))
        if sum(row["bytes"] for row in rows) > observation_budget():
            raise StorageError("storage.groom_batch_observation_limit")
        opened, resolved = set(), set()
        for row in rows:
            decision = tx.require(row["id"])
            candidates = decision.payload.get("candidates") or []
            if not isinstance(candidates, (list, tuple)):
                raise StorageError("storage.groom_batch_observation_invalid")
            fingerprints = {str(item["outcome_fingerprint"]) for item in candidates
                            if isinstance(item, dict) and item.get("outcome_fingerprint")}
            answers = decision_targets(tx, decision.id, "answers", "in")
            if not answers:
                opened.update(fingerprints)
            elif any(node.type == "Answer" and node.payload.get("choice") in {"retire_all", "keep_all"} for node in answers):
                resolved.update(fingerprints)
        return opened, resolved
