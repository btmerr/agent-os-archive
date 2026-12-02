"""Build a private, epoch-aware film from the read-only graph mart."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from html import escape
import json
from pathlib import Path
import sqlite3
from typing import Mapping


FILM_SCHEMA = "agentos-graph-film.v1"
FILM_DURATION_SECONDS = 60
FILM_MAX_NODES = 20000
PUBLIC_BUCKET_MINUTES = 60

EDGE_MEANINGS = {
    "proposes": "planning proposed the downstream work",
    "executed_as": "the mission started this run",
    "produced": "execution produced this artifact",
    "reviewed_by": "this run received this review",
    "delivered_as": "this run was delivered as this pull request",
    "receipt_of": "this receipt records an effect on the target",
    "derived_from": "the source cites the target as provenance",
    "decides": "this decision governs the target",
    "answers": "this answer resolves the target decision",
    "supersedes": "the source replaces the target",
}

SEMANTIC_PRESETS = {
    "outcomes": ["Mission", "Answer", "Review", "PullRequest", "Receipt"],
    "work": ["Idea", "Conversation", "Mission", "Run", "PullRequest"],
    "verification": ["Run", "Evidence", "Review"],
    "brain": ["Memory", "Decision", "Answer", "Event"],
    "delivery": ["Run", "PullRequest", "Receipt"],
    "attention": ["Decision", "Answer", "Event"],
    "all": [],
}

ROUTINE_EVENT_KINDS = frozenset({
    "engine.quota", "engine.canary", "engine.planning_schema",
    "operator_brain.continuation", "operator_brain.turn_feedback",
    "brain.transport_turn_outcome",
})
ROUTINE_RECEIPT_EFFECTS = frozenset({
    "queue_groom_sweep", "state_notification", "decision_push_scheduled",
    "decision_push_suppressed", "notification_attempt",
    "notification_digest_attempt",
})
INTERVENTION_DECISION_KINDS = frozenset({
    "auto_merge_blocked", "ceiling_amendment", "delivery_recovery",
    "engine_reroute", "github_quota_recovery", "pipeline_recovery",
})

class GraphFilmError(RuntimeError):
    """A graph film could not be built honestly from the mart."""


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _stamp(value: datetime) -> str:
    return _utc(value).isoformat().replace("+00:00", "Z")


def _object(raw: str, *, label: str) -> dict:
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise GraphFilmError(f"invalid JSON in {label}: {exc}") from exc
    if not isinstance(value, dict):
        raise GraphFilmError(f"expected an object in {label}")
    return value


def _summary(node_type: str, payload: Mapping) -> str:
    if node_type == "Idea":
        return str(payload.get("text") or "idea")[:120]
    if node_type == "Conversation":
        turns = payload.get("turns") or []
        return f"planning conversation · {len(turns)} turns"
    if node_type == "Mission":
        return str(payload.get("goal") or "mission")[:120]
    if node_type == "Decision":
        return str(payload.get("title") or payload.get("kind") or "decision")[:120]
    if node_type == "Answer":
        return f"answered: {payload.get('choice') or '?'}"
    if node_type == "Run":
        return f"run · {payload.get('engine') or '?'}"
    if node_type == "Event":
        return str(payload.get("kind") or "event")[:120]
    if node_type == "Evidence":
        passed = payload.get("passed")
        verdict = "passed" if passed is True else "failed" if passed is False else "recorded"
        return f"evidence {verdict} · {payload.get('schema') or 'verification'}"[:120]
    if node_type == "Review":
        verdict = "approved" if payload.get("approve") is True else "blocked"
        return f"review {verdict} · {payload.get('reviewer_engine') or '?'}"
    if node_type == "PullRequest":
        return str(payload.get("url") or "pull request")[:120]
    if node_type == "Receipt":
        return f"receipt · {payload.get('effect') or '?'}"
    if node_type == "Memory":
        return str(payload.get("statement") or "memory")[:120]
    return node_type.lower()


def _event_signal(payload: Mapping) -> tuple[str, str | None]:
    kind = str(payload.get("kind") or "")
    if kind in ROUTINE_EVENT_KINDS:
        return "background", kind
    if kind == "delivery.merged":
        return "outcome", "delivery_event"
    return "context", kind or None


def _receipt_signal(payload: Mapping) -> tuple[str, str | None]:
    effect = str(payload.get("effect") or "")
    if effect in ROUTINE_RECEIPT_EFFECTS:
        return "background", effect
    if effect in {"merge", "deploy"}:
        return "outcome", effect
    if effect in {"pull_request", "prospective_merge_gate"}:
        return "delivery", effect
    return "context", effect or None


def _signal(node_type: str, payload: Mapping) -> tuple[str, str | None]:
    """Classify visual importance without changing the source graph."""
    if node_type == "Event":
        return _event_signal(payload)
    if node_type == "Receipt":
        return _receipt_signal(payload)
    if node_type == "Review":
        return "assurance", "approved" if payload.get("approve") is True else "blocked"
    if node_type == "Evidence":
        return "assurance", str(payload.get("schema") or "verification")
    if node_type == "Answer":
        approver = str(payload.get("approver") or "")
        if approver and approver not in {"agentos", "agentos-policy"}:
            return "intervention", str(payload.get("choice") or "answered")
    if node_type == "Decision":
        kind = str(payload.get("kind") or "")
        if kind in INTERVENTION_DECISION_KINDS:
            return "intervention", kind
    if node_type == "PullRequest":
        return "delivery", "pull_request"
    if node_type in {"Idea", "Conversation", "Mission", "Run"}:
        return "work", node_type.lower()
    return "context", str(payload.get("kind") or "") or None


def _mark_superseded_missions(nodes: list[dict], edges: list[dict]) -> None:
    by_id = {node["id"]: node for node in nodes}
    for edge in edges:
        source = by_id.get(edge["source"])
        target = by_id.get(edge["target"])
        if not source or not target or edge["type"] != "supersedes":
            continue
        if source["type"] == target["type"] == "Mission":
            target["signal_class"] = "intervention"
            target["signal_kind"] = "superseded"


def _background_activity(nodes: list[dict]) -> list[dict]:
    buckets: dict[str, Counter] = {}
    for node in nodes:
        if node.get("signal_class") != "background":
            continue
        stamp = datetime.fromisoformat(
            str(node["created_at"]).replace("Z", "+00:00"))
        key = _stamp(stamp.replace(minute=0, second=0, microsecond=0))
        buckets.setdefault(key, Counter())[node["type"]] += int(
            node.get("count", 1))
    return [{
        "at": at,
        "count": sum(counts.values()),
        "by_type": dict(sorted(counts.items())),
    } for at, counts in sorted(buckets.items())]


def _merge_count(
    merge_times: list[datetime], start: datetime, end: datetime,
) -> int:
    return sum(start <= merge_at < end for merge_at in merge_times)


def _burst_annotations(nodes: list[dict], *, public: bool) -> list[dict]:
    """Rank meaningful activity and report later delivery without causality."""
    buckets: dict[str, Counter] = {}
    merge_times: list[datetime] = []
    for node in nodes:
        stamp = datetime.fromisoformat(
            str(node["created_at"]).replace("Z", "+00:00"))
        hour = stamp.replace(minute=0, second=0, microsecond=0)
        key = _stamp(hour)
        counter = buckets.setdefault(key, Counter())
        count = int(node.get("count", 1))
        if node.get("signal_class") == "background":
            counter["background"] += count
        else:
            counter[node["type"]] += count
        if (node.get("signal_class") == "outcome"
                and node.get("signal_kind") == "merge"):
            merge_times.extend([stamp] * count)
    ranked = sorted(
        buckets.items(),
        key=lambda item: (
            -sum(value for key, value in item[1].items()
                 if key != "background"), item[0]),
    )[:6]
    result = []
    for at, counts in sorted(ranked):
        hour = datetime.fromisoformat(at.replace("Z", "+00:00"))
        meaningful = Counter({key: value for key, value in counts.items()
                              if key != "background"})
        total = sum(meaningful.values())
        if not total:
            continue
        leading, leading_count = meaningful.most_common(1)[0]
        aftermath = {
            str(hours): _merge_count(
                merge_times, hour + timedelta(hours=1),
                hour + timedelta(hours=hours + 1))
            for hours in (1, 3, 6)
        }
        merges_in_hour = _merge_count(
            merge_times, hour, hour + timedelta(hours=1))
        result.append({
            "at": at,
            "count": total,
            "label": f"{total:,} meaningful artifacts · mostly {leading}",
            "background_count": counts.get("background", 0),
            "merges_in_hour": merges_in_hour,
            "merges_after": aftermath,
            "detail": (
                f"{merges_in_hour} merges in this hour; {aftermath['1']} / "
                f"{aftermath['3']} / {aftermath['6']} more in the next "
                "1 / 3 / 6 hours. Timing is association, not causation."
                if public else
                f"{leading_count:,} were {leading}; {merges_in_hour} merges in "
                f"this hour and {aftermath['1']} / {aftermath['3']} / "
                f"{aftermath['6']} more in the next 1 / 3 / 6 hours. "
                "Inspect lineage before assigning cause."
            ),
        })
    return result


def _relationship_bundles(nodes: list[dict], edges: list[dict]) -> list[dict]:
    by_id = {node["id"]: node for node in nodes}
    counts = Counter()
    for edge in edges:
        source = by_id.get(edge["source"])
        target = by_id.get(edge["target"])
        if not source or not target:
            continue
        counts[(source["type"], target["type"], edge["type"])] += int(
            edge.get("count", 1))
    return [{
        "source_type": source,
        "target_type": target,
        "type": edge_type,
        "count": count,
        "meaning": EDGE_MEANINGS.get(
            edge_type, "an asserted graph relationship"),
    } for (source, target, edge_type), count in sorted(
        counts.items(), key=lambda item: (-item[1], item[0]))]


def _readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise GraphFilmError(f"no mart at {path}; run graphmart refresh first")
    connection = sqlite3.connect(
        f"file:{path}?mode=ro&immutable=1", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def build_graph_film(
    mart_path: Path,
    *,
    days: int = 7,
    now: datetime | None = None,
    max_nodes: int = FILM_MAX_NODES,
) -> dict:
    """Return one bounded, chronological film projection from the mart."""
    if days <= 0:
        raise GraphFilmError("days must be positive")
    if max_nodes <= 0:
        raise GraphFilmError("max_nodes must be positive")
    max_nodes = min(max_nodes, FILM_MAX_NODES)
    requested_end = _utc(now or datetime.now(timezone.utc))
    mart_path = Path(mart_path).expanduser().resolve()
    connection = _readonly(mart_path)
    try:
        schema_row = connection.execute(
            "SELECT value FROM mart_metadata WHERE key='schema'").fetchone()
        if not schema_row or schema_row[0] != "agentos-graphmart.v1":
            raise GraphFilmError("unsupported or unreadable graph mart schema")
        generated_row = connection.execute(
            "SELECT value FROM mart_metadata WHERE key='generated_at'").fetchone()
        if not generated_row:
            raise GraphFilmError("graph mart has no generation timestamp")
        try:
            mart_generated_at = _utc(datetime.fromisoformat(
                str(generated_row[0]).replace("Z", "+00:00")))
        except ValueError as exc:
            raise GraphFilmError(
                "graph mart has an invalid generation timestamp") from exc
        data_end = min(requested_end, mart_generated_at)
        start = data_end - timedelta(days=days)
        total_nodes = connection.execute(
            "SELECT count(*) FROM nodes "
            "WHERE julianday(created_at) >= julianday(?) "
            "AND julianday(created_at) <= julianday(?)",
            (_stamp(start), _stamp(data_end)),
        ).fetchone()[0]
        rows = connection.execute(
            "SELECT epoch,node_id,node_type,created_at,payload_json "
            "FROM nodes WHERE julianday(created_at) >= julianday(?) "
            "AND julianday(created_at) <= julianday(?) "
            "ORDER BY julianday(created_at) DESC,epoch DESC,node_id DESC "
            "LIMIT ?",
            (_stamp(start), _stamp(data_end), max_nodes),
        ).fetchall()
        rows = list(reversed(rows))
        nodes = []
        source_ids: dict[int, set[str]] = {}
        for row in rows:
            epoch = int(row["epoch"])
            node_id = str(row["node_id"])
            payload = _object(
                row["payload_json"], label=f"epoch {epoch} node {node_id}")
            signal_class, signal_kind = _signal(row["node_type"], payload)
            source_ids.setdefault(epoch, set()).add(node_id)
            nodes.append({
                "id": f"e{epoch}:{node_id}",
                "epoch": epoch,
                "type": row["node_type"],
                "created_at": row["created_at"],
                "summary": _summary(row["node_type"], payload),
                "signal_class": signal_class,
                "signal_kind": signal_kind,
            })

        edges_by_key: dict[tuple, dict] = {}
        for epoch, ids in source_ids.items():
            ordered = sorted(ids)
            for offset in range(0, len(ordered), 400):
                batch = ordered[offset:offset + 400]
                marks = ",".join("?" for _ in batch)
                for row in connection.execute(
                    "SELECT src,dst,edge_type FROM edges WHERE epoch=? "
                    "AND edge_kind='asserted' "
                    f"AND (src IN ({marks}) OR dst IN ({marks}))",
                    [epoch, *batch, *batch],
                ):
                    if row["src"] not in ids or row["dst"] not in ids:
                        continue
                    key = (epoch, row["src"], row["dst"], row["edge_type"])
                    edges_by_key[key] = {
                        "source": f"e{epoch}:{row['src']}",
                        "target": f"e{epoch}:{row['dst']}",
                        "type": row["edge_type"],
                        "epoch": epoch,
                    }

        epoch_rows = {
            int(row["epoch"]): row for row in connection.execute(
                "SELECT epoch,kind,first_created_at,last_created_at,"
                "node_count,edge_count FROM epochs ORDER BY epoch")
        }
    finally:
        connection.close()

    truncated = total_nodes > len(nodes)
    visible_start = start
    if truncated and nodes:
        visible_start = datetime.fromisoformat(
            str(nodes[0]["created_at"]).replace("Z", "+00:00"))

    chapters = []
    for epoch in sorted(source_ids):
        visible = [node for node in nodes if node["epoch"] == epoch]
        metadata = epoch_rows.get(epoch)
        first = min(node["created_at"] for node in visible)
        source_first = metadata["first_created_at"] if metadata else None
        chapters.append({
            "epoch": epoch,
            "label": f"Epoch {epoch}",
            "kind": metadata["kind"] if metadata else "unknown",
            "start_at": first,
            "source_start_at": source_first,
            "partial": bool(source_first and source_first < first),
            "shown_nodes": len(visible),
            "source_nodes": metadata["node_count"] if metadata else None,
        })

    by_type = Counter(node["type"] for node in nodes)
    by_epoch = Counter(node["epoch"] for node in nodes)
    edges = [edges_by_key[key] for key in sorted(edges_by_key)]
    _mark_superseded_missions(nodes, edges)
    return {
        "schema": FILM_SCHEMA,
        "generated_at": _stamp(requested_end),
        "mart_generated_at": _stamp(mart_generated_at),
        "window": {
            "days": days,
            "start": _stamp(visible_start),
            "end": _stamp(data_end),
            "requested_start": _stamp(start),
            "requested_end": _stamp(requested_end),
            "timezone": "UTC",
        },
        "duration_seconds": FILM_DURATION_SECONDS,
        "privacy": {
            "owner_only": True,
            "public_sharing": "blocked_until_explicit_redaction",
        },
        "coverage": {
            "shown_nodes": len(nodes),
            "total_nodes": total_nodes,
            "truncated": truncated,
            "asserted_edges": len(edges_by_key),
            "represented_nodes": len(nodes),
            "represented_asserted_edges": len(edges_by_key),
            "by_type": dict(sorted(by_type.items())),
            "by_epoch": {str(key): by_epoch[key] for key in sorted(by_epoch)},
        },
        "chapters": chapters,
        "default_view": "outcomes",
        "presets": SEMANTIC_PRESETS,
        "annotations": _burst_annotations(nodes, public=False),
        "background_activity": _background_activity(nodes),
        "relationship_bundles": _relationship_bundles(nodes, edges),
        "nodes": nodes,
        "edges": edges,
    }


def build_public_graph_film(
    film: Mapping, *, bucket_minutes: int = PUBLIC_BUCKET_MINUTES,
) -> dict:
    """Return an aggregate-only film that is safe to publish.

    The result does not retain source node IDs, text, paths, URLs, actors, or
    exact artifact timestamps. Every visible mark represents a type/time bucket.
    """
    if film.get("schema") != FILM_SCHEMA:
        raise GraphFilmError("cannot redact an unsupported film schema")
    if bucket_minutes <= 0 or 1440 % bucket_minutes:
        raise GraphFilmError("public bucket minutes must divide one day")

    groups: dict[tuple[int, str, str, str, str], dict] = {}
    source_to_group: dict[str, tuple[int, str, str, str, str]] = {}
    for node in film.get("nodes", []):
        at = datetime.fromisoformat(
            str(node["created_at"]).replace("Z", "+00:00"))
        minute = (at.minute // bucket_minutes) * bucket_minutes
        bucket = at.replace(minute=minute, second=0, microsecond=0)
        signal_class = str(node.get("signal_class") or "context")
        public_signal_kind = (
            str(node["signal_kind"])
            if signal_class == "outcome" and node.get("signal_kind") else ""
        )
        key = (
            int(node["epoch"]), _stamp(bucket), str(node["type"]),
            signal_class, public_signal_kind,
        )
        source_to_group[str(node["id"])] = key
        row = groups.setdefault(key, {
            "epoch": key[0], "created_at": key[1], "type": key[2],
            "signal_class": key[3], "signal_kind": key[4] or None, "count": 0,
        })
        row["count"] += int(node.get("count", 1))

    group_ids = {key: f"aggregate-{index:05d}"
                 for index, key in enumerate(sorted(groups), start=1)}
    nodes = []
    for key in sorted(groups):
        row = groups[key]
        count = int(row["count"])
        nodes.append({
            "id": group_ids[key],
            "epoch": row["epoch"],
            "type": row["type"],
            "created_at": row["created_at"],
            "count": count,
            "signal_class": row["signal_class"],
            "signal_kind": row["signal_kind"],
            "summary": f"{count:,} {row['type']} artifact" +
                       ("" if count == 1 else "s"),
        })

    edge_counts = Counter()
    represented_edges = 0
    for edge in film.get("edges", []):
        source = source_to_group.get(str(edge["source"]))
        target = source_to_group.get(str(edge["target"]))
        if source is None or target is None:
            continue
        count = int(edge.get("count", 1))
        represented_edges += count
        edge_counts[(group_ids[source], group_ids[target], str(edge["type"]),
                     int(edge["epoch"]))] += count
    edges = [{
        "source": source, "target": target, "type": edge_type,
        "epoch": epoch, "count": count,
    } for (source, target, edge_type, epoch), count in sorted(edge_counts.items())]

    chapters = []
    for chapter in film.get("chapters", []):
        candidates = [node for node in nodes
                      if node["epoch"] == int(chapter["epoch"])]
        if not candidates:
            continue
        chapters.append({
            "epoch": int(chapter["epoch"]),
            "label": str(chapter["label"]),
            "kind": str(chapter.get("kind") or "unknown"),
            "start_at": min(node["created_at"] for node in candidates),
            "source_start_at": None,
            "partial": bool(chapter.get("partial")),
            "shown_nodes": len(candidates),
            "source_nodes": None,
        })

    by_type = Counter()
    by_epoch = Counter()
    for node in nodes:
        by_type[node["type"]] += int(node["count"])
        by_epoch[node["epoch"]] += int(node["count"])
    coverage = dict(film["coverage"])
    coverage.update({
        "shown_nodes": len(nodes),
        "asserted_edges": len(edges),
        "represented_nodes": sum(int(node["count"]) for node in nodes),
        "represented_asserted_edges": represented_edges,
        "by_type": dict(sorted(by_type.items())),
        "by_epoch": {str(key): by_epoch[key] for key in sorted(by_epoch)},
    })
    public = {
        "schema": FILM_SCHEMA,
        "generated_at": str(film["generated_at"]),
        "mart_generated_at": str(film["mart_generated_at"]),
        "window": dict(film["window"]),
        "duration_seconds": int(film["duration_seconds"]),
        "privacy": {
            "owner_only": False,
            "public_sharing": "public_redacted_aggregate",
            "bucket_minutes": bucket_minutes,
            "removed": [
                "source node ids", "artifact text and summaries", "paths",
                "URLs", "actors", "exact artifact timestamps",
            ],
        },
        "coverage": coverage,
        "chapters": chapters,
        "default_view": str(film.get("default_view") or "outcomes"),
        "presets": SEMANTIC_PRESETS,
        "nodes": nodes,
        "edges": edges,
    }
    public["annotations"] = _burst_annotations(nodes, public=True)
    public["background_activity"] = _background_activity(nodes)
    public["relationship_bundles"] = _relationship_bundles(nodes, edges)
    return public


def _artifact_list(film: Mapping) -> str:
    rows = []
    for node in film["nodes"]:
        rows.append(
            '<li><time datetime="{at}">{at}</time> · Epoch {epoch} · '
            '<strong>{kind}</strong> · {summary}</li>'.format(
                at=escape(str(node["created_at"]), quote=True),
                epoch=int(node["epoch"]),
                kind=escape(str(node["type"])),
                summary=escape(str(node["summary"])),
            ))
    return "\n".join(rows) or "<li>No artifacts in this window.</li>"


def _chapter_buttons(film: Mapping) -> str:
    start = datetime.fromisoformat(
        str(film["window"]["start"]).replace("Z", "+00:00"))
    end = datetime.fromisoformat(
        str(film["window"]["end"]).replace("Z", "+00:00"))
    span = max(1.0, (end - start).total_seconds())
    buttons = []
    for chapter in film["chapters"]:
        at = datetime.fromisoformat(
            str(chapter["start_at"]).replace("Z", "+00:00"))
        progress = max(0.0, min(1.0, (at - start).total_seconds() / span))
        qualifier = " · continued" if chapter["partial"] else ""
        buttons.append(
            '<button type="button" class="chapter" data-progress="{progress:.8f}" '
            'aria-label="Jump to {label}{qualifier}">{label}{qualifier}</button>'.format(
                progress=progress, label=escape(chapter["label"]),
                qualifier=qualifier))
    return "\n".join(buttons)


def render_graph_film_html(film: Mapping) -> str:
    """Render a dependency-free, responsive film with an evidence view."""
    if film.get("schema") != FILM_SCHEMA:
        raise GraphFilmError("cannot render an unsupported film schema")
    data = json.dumps(film, sort_keys=True, separators=(",", ":"))
    data = data.replace("&", "\\u0026").replace("<", "\\u003c").replace(
        ">", "\\u003e")
    html = _HTML.replace("__FILM_DATA__", data)
    html = html.replace("__ARTIFACT_LIST__", _artifact_list(film))
    html = html.replace("__CHAPTER_BUTTONS__", _chapter_buttons(film))
    html = html.replace("__WINDOW_START__", escape(film["window"]["start"]))
    html = html.replace("__WINDOW_END__", escape(film["window"]["end"]))
    html = html.replace(
        "__MART_GENERATED_AT__", escape(str(film["mart_generated_at"])))
    days = int(film["window"]["days"])
    window_label = f"{days}-day" if days != 1 else "one-day"
    if film["coverage"]["truncated"]:
        window_label = f"partial {window_label}"
    html = html.replace(
        "__WINDOW_DAYS__", window_label)
    prefix = "Newest " if film["coverage"]["truncated"] else ""
    represented = int(film["coverage"].get(
        "represented_nodes", film["coverage"]["shown_nodes"]))
    represented_edges = int(film["coverage"].get(
        "represented_asserted_edges", film["coverage"]["asserted_edges"]))
    public = film["privacy"].get("public_sharing") == "public_redacted_aggregate"
    html = html.replace(
        "__COVERAGE__",
        f"{prefix}{represented:,} of "
        f"{film['coverage']['total_nodes']:,} artifacts · "
        f"{represented_edges:,} asserted links")
    html = html.replace(
        "__PRIVACY_LABEL__",
        (f"public · anonymized {film['privacy']['bucket_minutes']}-minute aggregates"
         if public else "private · exact artifacts"))
    html = html.replace(
        "__LIST_LABEL__",
        "Aggregate evidence list" if public else "Exact artifact list")
    html = html.replace(
        "__LIST_NOTE__",
        ("No source IDs, text, paths, URLs, actors, or exact timestamps are in this file."
         if public else "Private source facts. Do not publish this file."))
    return html


_HTML = r'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Agent OS graph film</title>
<style>
:root{color-scheme:light dark;--bg:#f4f1ea;--ink:#181814;--muted:#6c6a61;
--line:#cfcbc0;--surface:#ebe7dc;--indigo:#4e5c90;--amber:#a26b16;
--sage:#58735f;--slate:#70747b;--focus:#c54832;font-family:Inter,ui-sans-serif,system-ui,sans-serif}
@media(prefers-color-scheme:dark){:root{--bg:#171713;--ink:#f0ede5;--muted:#aaa69b;
--line:#444239;--surface:#211f1a;--indigo:#9ca9dd;--amber:#d7a753;
--sage:#93b59b;--slate:#adb1b8}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink)}
main{min-height:100vh;display:grid;grid-template-rows:auto auto auto minmax(420px,1fr) auto}
header{padding:clamp(20px,4vw,56px) clamp(18px,5vw,72px) 18px;display:flex;
justify-content:space-between;align-items:end;gap:28px;border-bottom:1px solid var(--line)}
h1{margin:0;font-family:Georgia,serif;font-weight:500;font-size:clamp(34px,6vw,72px);
line-height:.94;letter-spacing:-.035em}.eyebrow{font:600 12px/1.4 ui-monospace,monospace;
letter-spacing:.08em;text-transform:uppercase;color:var(--amber);margin:0 0 12px}
.meta{text-align:right;color:var(--muted);font-size:13px;line-height:1.6;max-width:34rem}
.transport{display:grid;grid-template-columns:auto minmax(160px,1fr) auto auto;align-items:center;
gap:10px;padding:10px clamp(18px,5vw,72px);border-bottom:1px solid var(--line)}
.filters{display:flex;align-items:center;gap:7px;overflow-x:auto;padding:9px clamp(18px,5vw,72px);border-bottom:1px solid var(--line)}
.filters .label{font:600 10px/1 ui-monospace,monospace;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin-right:4px}
button,input,select{font:inherit}button,select,input[type=search]{border:1px solid var(--line);background:transparent;color:var(--ink);
padding:7px 12px;border-radius:999px;cursor:pointer}button:hover,button:focus-visible{border-color:var(--ink)}
button.active{background:var(--ink);color:var(--bg);border-color:var(--ink)}
button:disabled{opacity:.45;cursor:not-allowed}input[type=range]{width:100%;accent-color:var(--indigo)}
output{font:12px/1.35 ui-monospace,monospace;color:var(--muted);min-width:21ch;text-align:right}
.stage{position:relative;min-height:420px;display:grid;grid-template-columns:minmax(0,1fr) minmax(260px,24vw);overflow:hidden}
.plot{position:relative;min-width:0}.stage canvas{width:100%;height:100%;display:block;touch-action:manipulation}
.inspector{border-left:1px solid var(--line);padding:18px;overflow:auto;background:color-mix(in srgb,var(--surface) 46%,transparent)}
.inspector h2{font:500 26px/1.05 Georgia,serif;margin:0 0 8px}.inspector p{font-size:13px;line-height:1.5;color:var(--muted)}
.inspector dl{display:grid;grid-template-columns:auto 1fr;gap:7px 12px;font:11px/1.4 ui-monospace,monospace}.inspector dt{color:var(--muted)}.inspector dd{margin:0;text-align:right}
.relationships{margin-top:18px;border-top:1px solid var(--line);padding-top:12px}.relationship{width:100%;display:grid;grid-template-columns:1fr auto;gap:8px;border:0;border-bottom:1px solid var(--line);border-radius:0;padding:9px 0;text-align:left}
.relationship span:first-child{font-size:11px}.relationship small{color:var(--muted)}
.chapters{position:absolute;left:clamp(18px,5vw,72px);bottom:16px;display:flex;gap:7px;flex-wrap:wrap}
.chapter{background:color-mix(in srgb,var(--bg) 86%,transparent);font:11px ui-monospace,monospace}
.privacy{position:absolute;right:18px;top:16px;color:var(--muted);
font:11px ui-monospace,monospace}.details{border-top:1px solid var(--line);padding:14px clamp(18px,5vw,72px) 28px}
summary{cursor:pointer;font-weight:600}.details .note{color:var(--muted);font-size:12px}.details ol{max-height:40vh;overflow:auto;padding-left:24px;
font:12px/1.6 ui-monospace,monospace;color:var(--muted)}.details strong{color:var(--ink)}
@media(max-width:760px){header{display:block}.meta{text-align:left;margin-top:18px}.transport{grid-template-columns:auto 1fr auto}.transport output{grid-column:1/-1;text-align:left}.stage{display:block;min-height:680px}.plot{height:430px}.inspector{height:250px;border-left:0;border-top:1px solid var(--line)}.privacy{display:none}.filters{padding-right:12px}}
@media(prefers-reduced-motion:reduce){*{scroll-behavior:auto!important}}
</style>
</head>
<body>
<main>
<header><div><p class="eyebrow">Agent OS · __WINDOW_DAYS__ graph</p><h1>Where work landed</h1></div>
<div class="meta"><div>__WINDOW_START__ → __WINDOW_END__</div><div>__COVERAGE__</div>
<div>Data snapshot __MART_GENERATED_AT__ · UTC · asserted links · __PRIVACY_LABEL__</div>
<div>Routine telemetry is collapsed into hourly background bars by default.</div></div></header>
<div class="filters" id="filters" aria-label="Graph views"><span class="label">View</span></div>
<div class="transport" role="group" aria-label="Graph film controls">
<button id="play" type="button" aria-pressed="false">play</button>
<input id="scrubber" type="range" min="0" max="1000" step="1" value="0"
aria-label="Film time cutoff"><select id="speed" aria-label="Playback speed"><option value=".5">0.5×</option><option value="1" selected>1×</option><option value="2">2×</option></select><button id="share" type="button">copy view</button><output id="status" for="scrubber"></output></div>
<div class="stage"><div class="plot"><canvas id="film" role="img" aria-label="Artifact graph film"></canvas>
<div class="privacy">60 seconds · reduced motion respected · select a mark to inspect</div>
<nav class="chapters" aria-label="Epoch chapters">__CHAPTER_BUTTONS__</nav></div>
<aside class="inspector" id="inspector" aria-live="polite"></aside></div>
<details class="details"><summary>__LIST_LABEL__</summary><p class="note">__LIST_NOTE__</p><ol>__ARTIFACT_LIST__</ol></details>
</main>
<script>
"use strict";
const film=__FILM_DATA__;
const canvas=document.getElementById("film"),ctx=canvas.getContext("2d");
const play=document.getElementById("play"),scrubber=document.getElementById("scrubber");
const status=document.getElementById("status"),speed=document.getElementById("speed");
const inspector=document.getElementById("inspector"),filters=document.getElementById("filters");
const reduced=matchMedia("(prefers-reduced-motion: reduce)").matches;
const start=Date.parse(film.window.start),end=Date.parse(film.window.end),span=Math.max(1,end-start);
const typeOrder=["Idea","Conversation","Mission","Decision","Answer","Run","Event",
"Evidence","Review","PullRequest","Receipt","Memory"];
const shortType={Idea:"Idea",Conversation:"Conv",Mission:"Mission",Decision:"Dec",Answer:"Answer",
Run:"Run",Event:"Event",Evidence:"Evid",Review:"Review",PullRequest:"PR",Receipt:"Receipt",Memory:"Memory"};
const theme=getComputedStyle(document.documentElement);
const colors={Idea:theme.getPropertyValue("--slate"),Conversation:theme.getPropertyValue("--slate"),
Mission:theme.getPropertyValue("--indigo"),Decision:theme.getPropertyValue("--amber"),
Answer:theme.getPropertyValue("--amber"),Run:theme.getPropertyValue("--slate"),
Event:theme.getPropertyValue("--slate"),Evidence:theme.getPropertyValue("--amber"),
Review:theme.getPropertyValue("--amber"),PullRequest:theme.getPropertyValue("--indigo"),
Receipt:theme.getPropertyValue("--sage"),Memory:theme.getPropertyValue("--slate")};
const byId=new Map(film.nodes.map(node=>[node.id,node]));
const hashState=new URLSearchParams(location.hash.slice(1));
let progress=reduced?1:Number(hashState.get("t")||0),frame=0,startedAt=0,playing=false,lastPaint=0;
let selected=hashState.get("node")||null,preset=hashState.get("view")||film.default_view||"outcomes",windowDays=Number(hashState.get("days")||film.window.days);
let showBackground=hashState.get("background")==="1";
let customStart=null,hitTargets=[];
function hash(value){let h=2166136261;for(const char of value){h^=char.charCodeAt(0);h=Math.imul(h,16777619)}return(h>>>0)/4294967295}
function dimensions(){const box=canvas.getBoundingClientRect(),dpr=devicePixelRatio||1;
const width=Math.max(1,Math.round(box.width*dpr)),height=Math.max(1,Math.round(box.height*dpr));
if(canvas.width!==width)canvas.width=width;if(canvas.height!==height)canvas.height=height;
ctx.setTransform(dpr,0,0,dpr,0,0);return{w:box.width,h:box.height}}
function leftMargin(w){return w<620?62:112}
function activeStart(){return customStart||Math.max(start,end-windowDays*86400000)}
function activeSpan(){return Math.max(1,end-activeStart())}
function point(node,w,h){const left=leftMargin(w),right=24,top=38,bottom=54;
const row=Math.max(0,typeOrder.indexOf(node.type)),rows=typeOrder.length;
const x=left+((Date.parse(node.created_at)-activeStart())/activeSpan())*Math.max(1,w-left-right);
const band=Math.max(12,(h-top-bottom)/rows),jitter=(hash(node.id)-.5)*band*.58;
return{x,y:top+(row+.5)*band+jitter,row,band}}
function label(at){return new Intl.DateTimeFormat(undefined,{month:"short",day:"numeric",hour:"numeric",minute:"2-digit",timeZone:"UTC"}).format(new Date(at))+" UTC"}
function nodeCount(node){return Number(node.count||1)}
function allowedTypes(){return new Set(film.presets[preset]||[])}
function visibleNodes(cutoff){const allowed=allowedTypes(),from=activeStart();return film.nodes.filter(node=>{const at=Date.parse(node.created_at);return at>=from&&at<=cutoff&&(!allowed.size||allowed.has(node.type))&&(showBackground||node.signal_class!=="background")})}
function updateHash(){const state=new URLSearchParams();state.set("view",preset);state.set("days",String(windowDays));state.set("t",progress.toFixed(3));if(showBackground)state.set("background","1");if(selected)state.set("node",selected);history.replaceState(null,"",`#${state}`)}
function arrow(a,b){const angle=Math.atan2(b.y-a.y,b.x-a.x),size=6;ctx.beginPath();ctx.moveTo(b.x,b.y);ctx.lineTo(b.x-Math.cos(angle-.55)*size,b.y-Math.sin(angle-.55)*size);ctx.lineTo(b.x-Math.cos(angle+.55)*size,b.y-Math.sin(angle+.55)*size);ctx.closePath();ctx.fill()}
function laneY(type,h){const i=Math.max(0,typeOrder.indexOf(type));return 38+(i+.5)*Math.max(12,(h-92)/typeOrder.length)}
function drawBackgroundCounters(w,h,cutoff){if(showBackground)return;const rows=(film.background_activity||[]).filter(row=>{const at=Date.parse(row.at);return at>=activeStart()&&at<=cutoff});const max=Math.max(1,...rows.map(row=>Number(row.count||0)));const left=leftMargin(w),width=Math.max(1,w-left-24);ctx.fillStyle="rgba(112,116,123,.34)";for(const row of rows){const x=left+((Date.parse(row.at)-activeStart())/activeSpan())*width;const bar=2+12*Math.sqrt(Number(row.count||0)/max);ctx.fillRect(x,h-31-bar,Math.max(1,width/Math.max(168,rows.length*2)),bar)}ctx.fillStyle=getComputedStyle(document.documentElement).getPropertyValue("--muted");ctx.font="8px ui-monospace,monospace";ctx.fillText("background / hour",left,h-13)}
function drawBundles(w,h){const relevant=film.relationship_bundles.filter(row=>{const types=allowedTypes();return !types.size||(types.has(row.source_type)&&types.has(row.target_type))}).slice(0,12);const max=Math.max(1,...relevant.map(row=>row.count));for(const row of relevant){const a={x:leftMargin(w)-17,y:laneY(row.source_type,h)},b={x:leftMargin(w)-17,y:laneY(row.target_type,h)};ctx.strokeStyle="rgba(112,116,123,.25)";ctx.lineWidth=.5+3*Math.sqrt(row.count/max);ctx.beginPath();ctx.moveTo(a.x,a.y);ctx.bezierCurveTo(12,a.y,12,b.y,b.x,b.y);ctx.stroke()}ctx.lineWidth=1}
function selectedEdges(ids){if(!selected||!ids.has(selected))return[];const first=film.edges.filter(edge=>edge.source===selected||edge.target===selected);const neighbors=new Set([selected]);for(const edge of first){neighbors.add(edge.source);neighbors.add(edge.target)}return film.edges.filter(edge=>ids.has(edge.source)&&ids.has(edge.target)&&(neighbors.has(edge.source)&&neighbors.has(edge.target)))}
function draw(){const{w,h}=dimensions(),cutoff=start+span*progress;
ctx.clearRect(0,0,w,h);ctx.fillStyle=getComputedStyle(document.documentElement).getPropertyValue("--bg");ctx.fillRect(0,0,w,h);
const visible=visibleNodes(cutoff),ids=new Set(visible.map(node=>node.id));hitTargets=[];
ctx.font=`${w<620?8:10}px ui-monospace,monospace`;ctx.textBaseline="middle";
for(let i=0;i<typeOrder.length;i++){const y=38+(i+.5)*Math.max(12,(h-92)/typeOrder.length);
ctx.fillStyle=getComputedStyle(document.documentElement).getPropertyValue("--muted");
ctx.fillText(w<620?shortType[typeOrder[i]]:typeOrder[i],w<620?4:14,y)}
drawBundles(w,h);ctx.lineWidth=1;for(const chapter of film.chapters){if(Date.parse(chapter.start_at)<activeStart())continue;const left=leftMargin(w);const x=left+((Date.parse(chapter.start_at)-activeStart())/activeSpan())*Math.max(1,w-left-24);
ctx.strokeStyle="rgba(162,107,22,.42)";ctx.setLineDash([3,5]);ctx.beginPath();ctx.moveTo(x,20);ctx.lineTo(x,h-36);ctx.stroke();ctx.setLineDash([])}
ctx.strokeStyle="rgba(197,72,50,.72)";ctx.fillStyle="rgba(197,72,50,.9)";for(const edge of selectedEdges(ids)){const a=point(byId.get(edge.source),w,h),b=point(byId.get(edge.target),w,h);ctx.beginPath();ctx.moveTo(a.x,a.y);ctx.lineTo(b.x,b.y);ctx.stroke();arrow(a,b)}
for(const node of visible){const p=point(node,w,h),important=["outcome","intervention","assurance"].includes(node.signal_class),radius=Math.min(9,(important?4.2:node.type==="Mission"?3.5:2.3)+Math.log2(nodeCount(node)+1));ctx.beginPath();ctx.arc(p.x,p.y,radius,0,Math.PI*2);ctx.fillStyle=node.id===selected?theme.getPropertyValue("--focus"):(colors[node.type]||colors.Event);ctx.fill();if(node.id===selected){ctx.strokeStyle=theme.getPropertyValue("--ink");ctx.lineWidth=2;ctx.stroke()}hitTargets.push({id:node.id,x:p.x,y:p.y,r:Math.max(8,radius+3)})}drawBackgroundCounters(w,h,cutoff);
const represented=visible.reduce((total,node)=>total+nodeCount(node),0);const description=`Through ${label(cutoff)} · ${represented.toLocaleString()} represented artifacts`;
status.textContent=description;scrubber.value=String(Math.round(progress*1000));scrubber.setAttribute("aria-valuetext",description);
canvas.setAttribute("aria-label",`${description}; bundled relationships are summarized in the inspector`);renderInspector(ids);updateHash()}
function relationshipLabel(edge){const source=byId.get(edge.source),target=byId.get(edge.target);return `${source?.type||"?"} → ${target?.type||"?"} · ${edge.type}`}
function renderInspector(ids){if(selected&&ids.has(selected)){const node=byId.get(selected),links=film.edges.filter(edge=>edge.source===selected||edge.target===selected);inspector.innerHTML=`<p class="eyebrow">Selected evidence</p><h2>${node.type}</h2><p>${node.summary}</p><dl><dt>Signal</dt><dd>${node.signal_class||"context"}${node.signal_kind?` · ${node.signal_kind}`:""}</dd><dt>Time</dt><dd>${label(Date.parse(node.created_at))}</dd><dt>Epoch</dt><dd>${node.epoch}</dd><dt>Represents</dt><dd>${nodeCount(node).toLocaleString()} artifact${nodeCount(node)===1?"":"s"}</dd><dt>Direct links</dt><dd>${links.reduce((n,e)=>n+Number(e.count||1),0).toLocaleString()}</dd></dl><div class="relationships"><p class="eyebrow">1-hop lineage</p>${links.slice(0,12).map(edge=>`<button class="relationship" data-node="${edge.source===selected?edge.target:edge.source}"><span>${relationshipLabel(edge)}<br><small>${(film.relationship_bundles.find(row=>row.type===edge.type)||{}).meaning||"asserted relationship"}</small></span><b>${Number(edge.count||1).toLocaleString()}</b></button>`).join("")||"<p>No visible links in this view.</p>"}</div>`;for(const button of inspector.querySelectorAll("[data-node]")){button.onclick=()=>{selected=button.dataset.node;draw()}}return}
const bundles=film.relationship_bundles.filter(row=>{const types=allowedTypes();return !types.size||(types.has(row.source_type)&&types.has(row.target_type))}).slice(0,8),background=(film.background_activity||[]).filter(row=>Date.parse(row.at)>=activeStart()&&Date.parse(row.at)<=start+span*progress),backgroundTotal=background.reduce((n,row)=>n+Number(row.count||0),0),backgroundState=showBackground?backgroundTotal.toLocaleString()+" events shown":backgroundTotal.toLocaleString()+" events collapsed";inspector.innerHTML=`<p class="eyebrow">Relationship bundles</p><h2>${preset==="all"?"All artifacts":preset}</h2><p>Primary marks are merges, reviews, interventions, and superseded missions. Raw links stay bundled until you select a mark.</p><dl><dt>Background details</dt><dd>${backgroundState}</dd></dl><div class="relationships">${bundles.map(row=>`<button class="relationship" data-bundle="${row.source_type}|${row.target_type}"><span>${row.source_type} → ${row.target_type}<br><small>${row.type} · ${row.meaning}</small></span><b>${Number(row.count).toLocaleString()}</b></button>`).join("")||"<p>No relationship bundles in this view.</p>"}</div><div class="relationships"><p class="eyebrow">Outcome-aware bursts</p>${film.annotations.map(item=>`<button class="relationship" data-at="${item.at}"><span>${label(Date.parse(item.at))}<br><small>${item.detail}</small></span><b>${item.count.toLocaleString()}</b></button>`).join("")}</div>`;for(const button of inspector.querySelectorAll("[data-at]")){button.onclick=()=>{progress=Math.max(0,Math.min(1,(Date.parse(button.dataset.at)-start)/span));stop();draw()}}}
function stop(){playing=false;cancelAnimationFrame(frame);play.textContent="play";play.setAttribute("aria-pressed","false")}
function tick(now){progress=Math.min(1,(now-startedAt)/(film.duration_seconds*1000/Number(speed.value)));
if(now-lastPaint>=80||progress>=1){draw();lastPaint=now}if(progress<1)frame=requestAnimationFrame(tick);else stop()}
function begin(){if(reduced||playing)return;if(progress>=1)progress=0;playing=true;startedAt=performance.now()-progress*film.duration_seconds*1000/Number(speed.value);
play.textContent="pause";play.setAttribute("aria-pressed","true");frame=requestAnimationFrame(tick)}
play.addEventListener("click",()=>playing?stop():begin());scrubber.addEventListener("input",event=>{stop();progress=Number(event.target.value)/1000;draw()});
for(const button of document.querySelectorAll(".chapter")){button.addEventListener("click",()=>{stop();progress=Number(button.dataset.progress);draw()})}
canvas.addEventListener("click",event=>{const box=canvas.getBoundingClientRect(),x=event.clientX-box.left,y=event.clientY-box.top;const hit=hitTargets.filter(item=>Math.hypot(item.x-x,item.y-y)<=item.r).sort((a,b)=>Math.hypot(a.x-x,a.y-y)-Math.hypot(b.x-x,b.y-y))[0];selected=hit?hit.id:null;stop();draw()});
for(const name of Object.keys(film.presets)){const button=document.createElement("button");button.type="button";button.textContent=name;button.className=name===preset?"active":"";button.onclick=()=>{preset=name;selected=null;for(const item of filters.querySelectorAll("button[data-preset]"))item.classList.toggle("active",item.dataset.preset===name);draw()};button.dataset.preset=name;filters.append(button)}
const background=document.createElement("button");background.type="button";background.textContent="background details";background.className=showBackground?"active":"";background.setAttribute("aria-pressed",String(showBackground));background.onclick=()=>{showBackground=!showBackground;background.classList.toggle("active",showBackground);background.setAttribute("aria-pressed",String(showBackground));draw()};filters.append(background);
const windowLabel=document.createElement("span");windowLabel.className="label";windowLabel.textContent="Window";filters.append(windowLabel);for(const days of [1,7,30]){const button=document.createElement("button");button.type="button";button.textContent=`${days}d`;button.disabled=days>Number(film.window.days);button.onclick=()=>{windowDays=days;customStart=null;draw()};filters.append(button)}
const date=document.createElement("input");date.type="date";date.title="Custom window start (UTC)";date.min=new Date(start).toISOString().slice(0,10);date.max=new Date(end).toISOString().slice(0,10);date.onchange=()=>{customStart=Math.max(start,Date.parse(`${date.value}T00:00:00Z`));draw()};filters.append(date);
const search=document.createElement("input");search.type="search";search.placeholder=film.privacy.owner_only?"Find ID or text":"Find type";search.setAttribute("aria-label","Find a visible artifact");const findNode=()=>{const query=search.value.trim().toLowerCase();const node=film.nodes.find(item=>item.id.toLowerCase().includes(query)||item.type.toLowerCase().includes(query)||item.summary.toLowerCase().includes(query));if(node){if(allowedTypes().size&&!allowedTypes().has(node.type)){preset="all";for(const item of filters.querySelectorAll("button[data-preset]"))item.classList.toggle("active",item.dataset.preset==="all")}selected=node.id;progress=Math.max(progress,(Date.parse(node.created_at)-start)/span);stop();draw()}};search.onchange=findNode;search.onkeydown=event=>{if(event.key==="Enter"){event.preventDefault();findNode()}};filters.append(search);
document.getElementById("share").onclick=async()=>{updateHash();try{await navigator.clipboard.writeText(location.href);document.getElementById("share").textContent="copied";setTimeout(()=>document.getElementById("share").textContent="copy view",1200)}catch{document.getElementById("share").textContent="URL updated"}};
play.disabled=reduced;play.title=reduced?"Playback is off because reduced motion is enabled. Use the slider.":"";
new ResizeObserver(draw).observe(canvas);draw();if(!reduced)begin();
</script>
</body>
</html>
'''
