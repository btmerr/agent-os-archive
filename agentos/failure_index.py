"""Rebuildable "have we seen this failure before?" retrieval index.

Every mission failure episode (the same definition retry_economics
aggregates: entry transition, next action, how it settled) is indexed
full-text so a fresh failure can be matched against history — the fix that
worked last time is one query away instead of an hour of re-diagnosis.

Like the corpus and the phase-dwell baselines, this is derived evidence:
an FTS5 SQLite file under ``<state root>/analytics/`` that can be deleted
and rebuilt from the graph at any time. It is never authority and is only
read explicitly (CLI / babysit); nothing gates on it.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Iterable, Mapping

from .advisory_analytics import failure_episodes

INDEX_SCHEMA = "agentos-failure-index.v1"
INDEX_RELPATH = Path("analytics") / "failure-index.sqlite3"

_WORD = re.compile(r"[\w.\-]{2,}")  # \w keeps non-ASCII frames searchable


def index_path(root: Path) -> Path:
    return Path(root) / INDEX_RELPATH


def _episode_text(episode: Mapping) -> str:
    return " ".join(part for part in (
        str(episode.get("failure") or ""),
        str(episode.get("blocked") or ""),
    ) if part).strip()


def rebuild_index(event_rows: Iterable[Mapping], root: Path) -> dict:
    """Index every failure episode found in ``event_rows``; returns a
    report. The index file is replaced atomically."""
    episodes = failure_episodes(event_rows)
    target = index_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.unlink(missing_ok=True)
    connection = sqlite3.connect(temp)
    try:
        connection.execute(
            "CREATE VIRTUAL TABLE episodes USING fts5("
            "text, mission_id UNINDEXED, at UNINDEXED, "
            "failure UNINDEXED, action UNINDEXED, outcome UNINDEXED, "
            "minutes UNINDEXED)")
        connection.execute(
            "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
        indexed = 0
        for episode in episodes:
            text = _episode_text(episode)
            if not text:
                continue
            connection.execute(
                "INSERT INTO episodes VALUES(?,?,?,?,?,?,?)",
                (text, episode.get("mission_id") or "",
                 episode.get("at") or "", episode.get("failure") or "",
                 episode.get("action") or "", episode.get("outcome") or "",
                 episode.get("minutes")))
            indexed += 1
        generated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        connection.executemany(
            "INSERT INTO meta VALUES(?,?)",
            [("schema", INDEX_SCHEMA), ("generated_at", generated_at),
             ("episode_count", str(indexed))])
        connection.commit()
    finally:
        connection.close()
    temp.replace(target)
    return {"schema": INDEX_SCHEMA, "generated_at": generated_at,
            "episodes_indexed": indexed,
            "index": target.as_posix()}


def similar_failures(query: str, root: Path, *, limit: int = 8) -> dict:
    """Top matches for a failure description, best first.

    The query is reduced to bare OR-ed terms so raw stderr or blocked
    text can be pasted verbatim without hitting FTS syntax.
    """
    terms = _WORD.findall(str(query or ""))[:48]
    if not terms:
        return {"status": "empty_query", "matches": []}
    target = index_path(root)
    if not target.is_file():
        return {"status": "no_index",
                "hint": "agentos failures rebuild", "matches": []}
    match = " OR ".join(f'"{term}"' for term in terms)
    connection = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT mission_id, at, failure, action, outcome, minutes, "
            "snippet(episodes, 0, '[', ']', ' … ', 18), bm25(episodes) "
            "FROM episodes WHERE episodes MATCH ? "
            "ORDER BY bm25(episodes) LIMIT ?",
            (match, int(limit))).fetchall()
    except sqlite3.OperationalError as exc:
        return {"status": "query_error", "detail": str(exc)[:200],
                "matches": []}
    finally:
        connection.close()
    return {"status": "ok", "matches": [
        {"mission_id": mission, "at": at, "failure": failure,
         "action": action, "outcome": outcome,
         "minutes_to_settle": minutes, "snippet": snippet,
         "rank": round(float(rank), 3)}
        for mission, at, failure, action, outcome, minutes, snippet, rank
        in rows]}


def graph_event_rows(graph_db: Path, *, explicit: bool = False) -> list[dict]:
    """workflow.transition rows from a live graph, opened read-only, in
    the mart row shape failure_episodes expects. On a PostgreSQL state
    root the rows come straight from the native graph."""
    from .report_graph import native_report_graph, open_report_graph
    with native_report_graph(graph_db, explicit=explicit) as native:
        if native is not None:
            return native_event_rows(native)
    with open_report_graph(graph_db, explicit=explicit) as graph:
        connection = graph.operational()
        rows = []
        for node_id, created_at, payload_json in connection.execute(
                "SELECT id, created_at, payload FROM nodes "
                "WHERE type='Event'"):
            try:
                payload = json.loads(payload_json)
            except (TypeError, ValueError):
                continue
            if payload.get("kind") != "workflow.transition":
                continue
            rows.append(_event_row(node_id, created_at, payload, payload_json))
        return rows


def native_event_rows(graph) -> list[dict]:
    """The same rows from a native project graph, in insertion order."""
    return [_event_row(node.id, node.created_at, node.payload,
                       json.dumps(node.payload, sort_keys=True))
            for node in graph.iter_type(
                "Event", payload={"kind": "workflow.transition"},
                newest_first=False, insertion_order=True)]


def _event_row(node_id, created_at, payload: dict, payload_json: str) -> dict:
    return {
        "epoch": 0, "event_id": str(node_id),
        "mission_id": str(payload.get("mission") or ""),
        "event_kind": "workflow.transition",
        "state": payload.get("state"),
        "trigger": payload.get("trigger"),
        "created_at": str(created_at),
        "payload_json": payload_json,
    }
