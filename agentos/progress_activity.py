"""Plain-language activity log: a worker-side projection of graph facts.

The worker ticks one :class:`ActivityTailer` per heartbeat. Each tick reads at
most ``BATCH`` graph nodes after the stored position, in ULID order, plus a
short overlap re-read just behind it (a writer can commit a node whose ULID is
older than one already read). Every fact a person cares about becomes one row
whose id is the source node's ULID; a node with no rule is skipped, never
shown raw. Rows and the new position commit in one transaction, so a restart
resumes from the stored position and insert-or-ignore absorbs any re-read.

Watchdog facts come from ``<state_root>/infra-watchdog/status.json``: a finding
that becomes set or returns to null, and the end-to-end check's latest result
when it changes. The previous file state is kept beside the rows.

The store is private to this host: ``<state_root>/progress/activity.sqlite3``,
mode 0600, WAL. The serving process uses only the read entry points at the
end of this module (:func:`read_page` and :func:`http_get`); it never runs the
tailer or opens the store for writing.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import parse_qs

from . import product_core, transitions
from .graph import _node
from .ids import _CROCKFORD, ulid_time_prefix
from .mission_contract import mission_contract
from .product_copy import consumer_title

BATCH = 200
#: Rows re-read just behind the position, and how far back that window reaches.
OVERLAP_ROWS = 50
OVERLAP_MS = 5000
#: A fresh store starts this far back instead of replaying all history.
START_LOOKBACK_SECONDS = 86400
#: An Answer whose Decision edge is not yet visible waits this long before it
#: is written with a generic title.
EDGE_GRACE_SECONDS = 30
TEXT_LIMIT = 200

STORE_PATH = Path("progress") / "activity.sqlite3"
WATCHDOG_STATUS = Path("infra-watchdog") / "status.json"
WATCHDOG_SCHEMA = "agentos.infra-watchdog-status.v1"
WATCHDOG_SOURCE = "infra-watchdog"

NEUTRAL, GOOD, ATTENTION, FAILURE = "neutral", "good", "attention", "failure"
TONES = (NEUTRAL, GOOD, ATTENTION, FAILURE)

KINDS = (
    "build.state",
    "question.opened", "question.answered", "question.withdrawn",
    "project.queued", "requirement.delivered", "requirement.deferred", "project.closed",
    "brain.planned", "brain.retried", "brain.corrected", "brain.landed", "brain.cancelled",
    "deploy.succeeded", "release.failed",
    "watchdog.tripped", "watchdog.cleared", "e2e.passed", "e2e.failed",
)

_STATE_TEXT = {
    product_core.BUILDING: ("is building", NEUTRAL),
    product_core.NEEDS_YOU: ("needs you", ATTENTION),
    product_core.READY_TO_REVIEW: ("is ready to review", GOOD),
    product_core.FINISHED: ("finished", GOOD),
    product_core.COULD_NOT_FINISH: ("couldn’t finish", FAILURE),
    product_core.STOPPED: ("stopped", NEUTRAL),
}

_CHANNEL_TEXT = {"browser": "in the browser", "native": "on the owner’s device"}

_CONDITION_TEXT = {
    "serve_readiness": "the core's readiness check",
    "serve_hung": "the core's responsiveness",
    "front_door": "the web front door",
    "worker_heartbeat": "the worker heartbeat",
    "worker_loop_stalled": "the worker loop",
    "main_red_parked": "the release candidate",
    "e2e_check": "the end-to-end check",
    "deploy_lag": "deploy lag",
    "silent_park": "the deploy pipeline",
    "low_disk": "disk space",
    "factory_report": "the daily factory report",
    "verification_overrun": "a Build's verification time",
}

_DDL = """
CREATE TABLE IF NOT EXISTS activity(
  id TEXT PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL, tone TEXT NOT NULL,
  text TEXT NOT NULL, actor TEXT NOT NULL, subject_type TEXT NOT NULL, subject_id TEXT NOT NULL,
  project_id TEXT, build_id TEXT, source TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS activity_project ON activity(project_id, id) WHERE project_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS activity_build ON activity(build_id, id) WHERE build_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS positions(source TEXT PRIMARY KEY, position TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS watchdog(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

_COLUMNS = ("id", "at", "kind", "tone", "text", "actor", "subject_type", "subject_id",
            "project_id", "build_id", "source")


class _NotYet(Exception):
    """A fact whose companion edge is not committed yet; retry next tick."""


# --- the store ----------------------------------------------------------------

class ActivityStore:
    """Private SQLite rows, per-source read positions and the last watchdog state."""

    def __init__(self, state_root):
        self.path = Path(state_root) / STORE_PATH
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
        os.chmod(self.path, 0o600)
        self.conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(_DDL)

    def close(self):
        self.conn.close()

    def position(self, source):
        row = self.conn.execute("SELECT position FROM positions WHERE source=?", (source,)).fetchone()
        return row[0] if row else None

    def known(self, ids):
        ids = list(ids)
        if not ids:
            return set()
        marks = ",".join("?" * len(ids))
        return {row[0] for row in self.conn.execute(f"SELECT id FROM activity WHERE id IN ({marks})", ids)}

    def save(self, source, rows, position):
        """The rows and the new position, together or not at all."""
        with self._transaction():
            self._insert(rows, source)
            self._save_position(source, position)

    def watchdog_state(self):
        row = self.conn.execute("SELECT value FROM watchdog WHERE key='last'").fetchone()
        return json.loads(row[0]) if row else None

    def save_watchdog(self, observe):
        """``observe(previous) -> (rows, state)`` under the write lock, so
        workers of several projects sharing this store write each change once."""
        with self._transaction():
            rows, state = observe(self.watchdog_state())
            if state is not None:
                self._insert(rows, WATCHDOG_SOURCE)
                self.conn.execute("INSERT INTO watchdog(key, value) VALUES('last', ?) "
                                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                  (json.dumps(state, sort_keys=True),))
            return rows

    def _transaction(self):
        return _Immediate(self.conn)

    def _insert(self, rows, source):
        self.conn.executemany(
            f"INSERT OR IGNORE INTO activity({','.join(_COLUMNS)}) VALUES({','.join('?' * len(_COLUMNS))})",
            [(row["id"], row["at"], row["kind"], row["tone"], row["text"], row["actor"],
              row["subject"]["type"], row["subject"]["id"], row.get("project_id"),
              row.get("build_id"), source) for row in rows])

    def _save_position(self, source, position):
        self.conn.execute("INSERT INTO positions(source, position, updated_at) VALUES(?,?,?) "
                          "ON CONFLICT(source) DO UPDATE SET position=excluded.position, "
                          "updated_at=excluded.updated_at", (source, position, time.time()))


class _Immediate:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")

    def __exit__(self, kind, *_):
        self.conn.execute("COMMIT" if kind is None else "ROLLBACK")


# --- reading the graph ---------------------------------------------------------

def _is_project_graph(graph):
    from .storage.project_graph import ProjectGraph
    return isinstance(graph, ProjectGraph)


def _source(graph):
    return str(graph.project)


def _read(graph, after, *, through=None, limit, newest_first=False):
    """Nodes with ``after < id [<= through]``, ULID ordered, at most ``limit``.

    Only uppercase ids: Run nodes carry lowercase ULIDs, which sort after every
    uppercase id in byte order, so one became the position and every later
    tick failed to decode it (2026-11-07). No activity rule reads a Run.
    """
    order = "DESC" if newest_first else "ASC"
    from .storage.graph import NODE_COLUMNS
    from .storage.query_documents import read_scope
    bound, params = ("AND id<=%s " if through else ""), [graph.scope.workspace, graph.project, after]
    with read_scope(graph) as conn:
        rows = conn.execute(f"SELECT {NODE_COLUMNS} FROM graph_nodes WHERE workspace_id=%s "
                            f"AND project_id=%s AND id>%s {bound}AND id=upper(id) ORDER BY id {order} LIMIT %s",
                            params + ([through] if through else []) + [limit]).fetchall()
    nodes = [_node(row) for row in rows]
    return nodes[::-1] if newest_first else nodes


def _ulid_ms(value):
    ms = 0
    for char in value[:10]:
        ms = ms * 32 + _CROCKFORD.index(char)
    return ms


def _floor(ms):
    return ulid_time_prefix(ms) + "0" * 16


def _stable_ulid(seconds, *parts):
    """A ULID at ``seconds`` whose random half is fixed by ``parts``, so the
    same watchdog change always gets the same id."""
    rand = int.from_bytes(hashlib.sha256("\x1f".join(parts).encode()).digest()[:10], "big")
    return ulid_time_prefix(int(seconds * 1000)) + "".join(
        _CROCKFORD[(rand >> shift) & 31] for shift in range(75, -1, -5))


def _iso(seconds):
    moment = _dt.datetime.fromtimestamp(seconds, _dt.timezone.utc)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --- row text -------------------------------------------------------------------

def _text(value):
    text = " ".join(str(value).split())
    if text and text[-1] not in ".!?…":
        text += "."
    return text if len(text) <= TEXT_LIMIT else text[:TEXT_LIMIT - 1].rstrip() + "…"


def _row(node, kind, tone, text, actor, subject, *, project_id=None, build_id=None, at=None):
    when = at or node.payload.get("at")
    return {"id": node.id, "at": when if isinstance(when, str) and when else node.created_at,
            "kind": kind, "tone": tone, "text": _text(text),
            "actor": str(actor or node.provenance.get("creator") or "agentos"),
            "subject": subject, "project_id": project_id, "build_id": build_id}


def _first_line(value):
    return (str(value or "").strip().splitlines() or [""])[0]


def _ids(values):
    shown = list(values)[:5]
    more = len(values) - len(shown)
    label = ("Requirement " if len(values) == 1 else "Requirements ") + ", ".join(shown)
    return label + (f" and {more} more" if more else "")


class _Lookups:
    """Graph reads one tick shares; every rule tolerates a missing node."""

    def __init__(self, graph):
        self.graph = graph
        self.nodes = {}

    def get(self, node_id):
        if not isinstance(node_id, str) or not node_id:
            return None
        if node_id not in self.nodes:
            self.nodes[node_id] = self.graph.get(node_id)
        return self.nodes[node_id]

    def linked(self, node_id, edge_type, node_type):
        for _edge, node in self.graph.neighbors(node_id, edge_type=edge_type, direction="out"):
            if node.type == node_type:
                return node
        return None

    def build_title(self, mission_id):
        mission = self.get(mission_id)
        goal = mission_contract(mission.payload).goal if mission is not None and mission.type == "Mission" else None
        return consumer_title(goal, fallback="Build", limit=80)

    def idea_title(self, idea):
        text = idea.payload.get("text") if idea is not None else None
        return consumer_title(_first_line(text), fallback="Untitled project", limit=80)

    def root(self, idea):
        """The first revision of an Idea: the id every project row names."""
        for _ in range(64):
            prior = self.linked(idea.id, "supersedes", "Idea")
            if prior is None:
                return idea
            idea = prior
        return idea

    def decision_build(self, decision):
        mission_id = decision.payload.get("mission_id")
        if isinstance(mission_id, str) and mission_id:
            return mission_id
        mission = self.linked(decision.id, "decides", "Mission")
        return mission.id if mission is not None else None


def _decision_title(decision):
    payload = decision.payload if decision is not None else {}
    return consumer_title(payload.get("title") or payload.get("question"),
                          fallback="A question", limit=90)


def _choice_label(decision, choice):
    labels = decision.payload.get("option_labels") if decision is not None else None
    label = labels.get(choice) if isinstance(labels, dict) else None
    return str(label) if isinstance(label, str) and label.strip() else (
        str(choice).replace("_", " ").strip().capitalize() or "No choice")


def _is_project(idea):
    from .project_plan import PROJECT_TAG
    return PROJECT_TAG in (idea.payload.get("tags") or ())


# --- one rule per fact kind ---------------------------------------------------------

RULES: dict[str, list] = {}


def _rule(kind, node_type):
    def register(function):
        RULES.setdefault(node_type, []).append((kind, function))
        return function
    return register


def _product_state(raw):
    raw = str(raw or "").upper()
    if not raw:
        return None
    # SPEC_READY waits on its approval card; nothing to finish was a finish.
    return product_core.build_state(
        raw_state=raw, merged=raw == transitions.ALREADY_SATISFIED,
        open_decision={} if raw == transitions.SPEC_READY else None)


@_rule("build.state", "Event")
def build_state(look, node):
    payload = node.payload
    if payload.get("kind") != "workflow.transition" or not payload.get("mission"):
        return None
    state = _product_state(payload.get("state"))
    if state is None or state == _product_state(payload.get("prior_state")):
        return None
    words, tone = _STATE_TEXT[state]
    mission_id = str(payload["mission"])
    return _row(node, "build.state", tone, f"Build “{look.build_title(mission_id)}” {words}",
                payload.get("actor"), {"type": "build", "id": mission_id}, build_id=mission_id)


@_rule("question.opened", "Decision")
def question_opened(look, node):
    options = node.payload.get("options")
    if node.payload.get("kind") == "ceiling_amendment" or not (
            isinstance(options, list) and any(isinstance(item, str) and item.strip() for item in options)):
        return None
    return _row(node, "question.opened", ATTENTION, f"New question: {_decision_title(node)}",
                None, {"type": "question", "id": node.id}, build_id=look.decision_build(node))


def _answered(look, node):
    decision = look.linked(node.id, "answers", "Decision")
    if decision is None and time.time() - _ulid_ms(node.id) / 1000 < EDGE_GRACE_SECONDS:
        raise _NotYet(node.id)
    return decision, (decision.id if decision is not None else node.id), (
        look.decision_build(decision) if decision is not None else None)


@_rule("question.answered", "Answer")
def question_answered(look, node):
    payload = node.payload
    choice = payload.get("choice")
    if not isinstance(choice, str) or choice == "withdrawn":
        return None
    decision, question, build = _answered(look, node)
    who = str(payload.get("approver") or node.provenance.get("creator") or "Someone")
    where = _CHANNEL_TEXT.get(node.provenance.get("channel"), "through the API")
    text = f"{who} answered “{_decision_title(decision)}” {where}: {_choice_label(decision, choice)}."
    note = payload.get("note")
    if isinstance(note, str) and note.strip():
        text += f" Note: {note.strip()}"
    return _row(node, "question.answered", NEUTRAL, text, who,
                {"type": "question", "id": question}, build_id=build)


@_rule("question.withdrawn", "Answer")
def question_withdrawn(look, node):
    if node.payload.get("choice") != "withdrawn":
        return None
    decision, question, build = _answered(look, node)
    return _row(node, "question.withdrawn", NEUTRAL,
                f"Question withdrawn: “{_decision_title(decision)}”",
                node.payload.get("approver"), {"type": "question", "id": question}, build_id=build)


@_rule("project.closed", "Idea")
def project_closed(look, node):
    if not _is_project(node) or node.payload.get("status") != "retired":
        return None
    root = look.root(node)
    delivered = str(node.payload.get("retirement_reason") or "").startswith("Delivered")
    text = f"Project closed: {look.idea_title(root)}" + (
        ". Every requirement was delivered or deferred" if delivered else "")
    return _row(node, "project.closed", GOOD if delivered else NEUTRAL, text, None,
                {"type": "project", "id": root.id}, project_id=root.id)


@_rule("project.queued", "Idea")
def project_queued(look, node):
    if (not _is_project(node) or node.payload.get("status") != "queued"
            or look.linked(node.id, "supersedes", "Idea") is not None):
        return None
    return _row(node, "project.queued", NEUTRAL, f"Project queued: {look.idea_title(node)}",
                None, {"type": "project", "id": node.id}, project_id=node.id)


def _requirement_ids(value):
    """Delivered ledgers list ids; deferred ledgers list ``{id, reason}``."""
    return [item.get("id") if isinstance(item, dict) else item for item in value or ()]


def _requirement_change(look, node, field):
    """``(project_id, new ids)`` for a project Idea revision that adds to ``field``."""
    current = node.payload.get(field)
    if not current or not (node.payload.get("parent_project") or _is_project(node)):
        return None, []
    prior = look.linked(node.id, "supersedes", "Idea")
    before = set(_requirement_ids(prior.payload.get(field) if prior is not None else ()))
    added = [item for item in _requirement_ids(current) if isinstance(item, str) and item not in before]
    project = node.payload.get("parent_project") or look.root(node).id
    return str(project), added


@_rule("requirement.delivered", "Idea")
def requirement_delivered(look, node):
    project, added = _requirement_change(look, node, "delivered_requirements")
    if not added:
        return None
    return _row(node, "requirement.delivered", GOOD,
                f"{_ids(added)} delivered for “{look.idea_title(node)}”", None,
                {"type": "project", "id": project}, project_id=project,
                build_id=node.payload.get("delivery_source_mission"))


@_rule("requirement.deferred", "Idea")
def requirement_deferred(look, node):
    project, added = _requirement_change(look, node, "deferred_requirements")
    if not added:
        return None
    reasons = {item.get("id"): item.get("reason") for item in node.payload["deferred_requirements"]
               if isinstance(item, dict)}
    reason = str(reasons.get(added[0]) or "").strip()
    text = f"{_ids(added)} deferred for “{look.idea_title(node)}”" + (f": {reason}" if reason else "")
    return _row(node, "requirement.deferred", ATTENTION, text, None,
                {"type": "project", "id": project}, project_id=project)


def _brain_action(node, actions):
    payload = node.payload
    return (payload.get("kind") == "operator_brain.action" and payload.get("status") == "success"
            and payload.get("action") in actions)


def _brain_build(look, node, kind, tone, verb):
    target = node.payload.get("target")
    mission_id = (target.get("mission_id") if isinstance(target, dict) else None) or node.payload.get("mission_id")
    if not isinstance(mission_id, str) or not mission_id:
        return None
    return _row(node, kind, tone, f"The Brain {verb} Build “{look.build_title(mission_id)}”",
                None, {"type": "build", "id": mission_id}, build_id=mission_id)


@_rule("brain.planned", "Event")
def brain_planned(look, node):
    target = node.payload.get("target")
    idea_id = target.get("idea_id") if isinstance(target, dict) else None
    if not _brain_action(node, {"plan_queued"}) or not isinstance(idea_id, str) or not idea_id:
        return None
    idea = look.get(idea_id)
    project = idea.payload.get("parent_project") if idea is not None else None
    if project is None and idea is not None and _is_project(idea):
        project = look.root(idea).id
    return _row(node, "brain.planned", NEUTRAL, f"The Brain started planning “{look.idea_title(idea)}”",
                None, {"type": "project", "id": str(project or idea_id)},
                project_id=str(project) if project else None)


@_rule("brain.retried", "Event")
def brain_retried(look, node):
    if not _brain_action(node, {"retry_run", "retry_pipeline", "retry_delivery"}):
        return None
    return _brain_build(look, node, "brain.retried", NEUTRAL, "retried")


@_rule("brain.corrected", "Event")
def brain_corrected(look, node):
    # Only a reply bound to a Build is a correction; other replies answer planning.
    if not _brain_action(node, {"reply"}):
        return None
    return _brain_build(look, node, "brain.corrected", NEUTRAL, "sent a correction for")


@_rule("brain.landed", "Event")
def brain_landed(look, node):
    return _brain_build(look, node, "brain.landed", GOOD, "landed") if _brain_action(node, {"land"}) else None


@_rule("brain.cancelled", "Event")
def brain_cancelled(look, node):
    return _brain_build(look, node, "brain.cancelled", NEUTRAL, "cancelled") if _brain_action(node, {"cancel"}) else None


@_rule("deploy.succeeded", "Receipt")
def deploy_succeeded(look, node):
    commit = node.payload.get("deployed_commit")
    if node.payload.get("effect") != "deploy" or not isinstance(commit, str) or not commit:
        return None
    mission_id = node.provenance.get("mission")
    mission_id = mission_id if isinstance(mission_id, str) and mission_id else None
    text = f"Deployed {commit[:8]}" + (f" with Build “{look.build_title(mission_id)}”" if mission_id else "")
    return _row(node, "deploy.succeeded", GOOD, text, None, {"type": "commit", "id": commit},
                build_id=mission_id)


@_rule("release.failed", "Event")
def release_failed(look, node):
    candidate = node.payload.get("candidate")
    if node.payload.get("kind") != "main.red" or not isinstance(candidate, str) or not candidate:
        return None
    first_bad = node.payload.get("first_bad")
    text = f"Release candidate {candidate[:8]} failed its checks" + (
        f". The first bad commit is {first_bad[:8]}" if isinstance(first_bad, str) and first_bad else "")
    return _row(node, "release.failed", FAILURE, text, None, {"type": "commit", "id": candidate})


def activity_row(look, node):
    """The one row a node's first matching rule writes, or None."""
    for _kind, rule in RULES.get(node.type, ()):
        row = rule(look, node)
        if row is not None:
            return row
    return None


# --- watchdog status ------------------------------------------------------------------

def _condition_words(condition):
    base = condition.split(".", 1)[0]
    return _CONDITION_TEXT.get(base, base.replace("_", " "))


def _latest_e2e(context):
    summary = context.get("e2e_check") if isinstance(context, dict) else None
    recent = summary.get("recent") if isinstance(summary, dict) else None
    for item in reversed(recent if isinstance(recent, list) else []):
        if isinstance(item, dict) and item.get("outcome") in ("passed", "failed"):
            return item
    return None


def watchdog_rows(previous, status, *, commit=None):
    """``(rows, state)`` for one status.json against the last state seen.

    A finding counts as cleared only when its key is present and null: an
    absent key (an unreadable observation) neither trips nor clears.
    """
    at = status["at"]
    before = previous or {}
    if before.get("at") == at:
        return [], None
    tripped = set(before.get("set") or ())
    rows = []
    subject = {"type": "commit", "id": str(commit or "unknown")}
    findings = status.get("findings") if isinstance(status.get("findings"), dict) else {}

    def add(kind, tone, key, text, actor, target=subject):
        build = target["id"] if target["type"] == "build" else None
        rows.append({"id": _stable_ulid(at, kind, key), "at": _iso(at), "kind": kind, "tone": tone,
                     "text": _text(text), "actor": actor, "subject": target, "build_id": build})

    for condition in sorted(findings):
        value = findings[condition]
        target = subject
        if condition.startswith("verification_overrun."):
            target = {"type": "build", "id": condition.split(".", 1)[1]}
        if value and condition not in tripped:
            tripped.add(condition)
            detail = value if isinstance(value, str) else _condition_words(condition)
            add("watchdog.tripped", FAILURE, condition, f"Watchdog tripped: {detail}", WATCHDOG_SOURCE, target)
        elif not value and condition in tripped:
            tripped.discard(condition)
            add("watchdog.cleared", GOOD, condition,
                f"Watchdog cleared: {_condition_words(condition)} is healthy again", WATCHDOG_SOURCE, target)
    result = before.get("e2e")
    latest = _latest_e2e(status.get("context"))
    if latest is not None and latest["outcome"] != result:
        result = latest["outcome"]
        if result == "passed":
            minutes = latest.get("minutes")
            add("e2e.passed", GOOD, "e2e", "End-to-end check passed" + (
                f" in {minutes} min" if isinstance(minutes, (int, float)) else ""), "e2e-check")
        else:
            reason = str(latest.get("reason") or "").strip()
            add("e2e.failed", FAILURE, "e2e", "End-to-end check failed" + (f": {reason}" if reason else ""),
                "e2e-check")
    return rows, {"at": at, "set": sorted(tripped), "e2e": result}


def _read_json(path, limit=1 << 20):
    try:
        with open(path, "rb") as handle:
            return json.loads(handle.read(limit))
    except (OSError, ValueError):
        return None


# --- the tailer -------------------------------------------------------------------------

class ActivityTailer:
    """One worker's reader over one project's graph and the shared watchdog file."""

    def __init__(self, graph, state_root, *, batch=BATCH, start_lookback_seconds=START_LOOKBACK_SECONDS):
        self.graph, self.state_root = graph, Path(state_root)
        self.batch, self.start_lookback_seconds = batch, start_lookback_seconds
        self.source = _source(graph)
        self.store = None
        self._settled = set()

    @classmethod
    def for_service(cls, service):
        """A tailer for a real worker service; None for a stand-in without a graph."""
        graph = getattr(service, "graph", None)
        root = getattr(service, "state_root", None)
        if not _is_project_graph(graph) or not isinstance(root, (str, os.PathLike)):
            return None
        return cls(graph, root) if Path(root).is_absolute() else None

    def close(self):
        if self.store is not None:
            self.store.close()
            self.store = None

    def tick(self):
        """Read one batch and the watchdog file; returns what was written."""
        if self.store is None:
            self.store = ActivityStore(self.state_root)
        return {**self._tick_graph(), "watchdog": len(self._tick_watchdog())}

    def _tick_graph(self):
        stored = self.store.position(self.source)
        # A position saved from a lowercase Run id names the same instant uppercased.
        position = (stored.upper() if stored else None) or _floor(
            int((time.time() - self.start_lookback_seconds) * 1000))
        behind = _read(self.graph, _floor(max(0, _ulid_ms(position) - OVERLAP_MS)), through=position,
                       limit=OVERLAP_ROWS, newest_first=True)
        known = self.store.known(node.id for node in behind)
        behind = [node for node in behind if node.id not in known and node.id not in self._settled]
        ahead = _read(self.graph, position, limit=self.batch)
        look, rows, advanced, settled = _Lookups(self.graph), [], position, []
        for node in behind + ahead:
            try:
                row = activity_row(look, node)
            except _NotYet:
                if node.id > position:
                    break
                continue
            if row is not None:
                rows.append(row)
            settled.append(node.id)
            advanced = max(advanced, node.id)
        if rows or advanced != stored:
            self.store.save(self.source, rows, advanced)
        floor = _floor(max(0, _ulid_ms(advanced) - OVERLAP_MS))
        self._settled = {item for item in self._settled.union(settled) if item > floor}
        return {"read": len(ahead), "reread": len(behind), "written": len(rows), "position": advanced}

    def _tick_watchdog(self):
        status = _read_json(self.state_root / WATCHDOG_STATUS)
        if (not isinstance(status, dict) or status.get("schema") != WATCHDOG_SCHEMA
                or isinstance(status.get("at"), bool) or not isinstance(status.get("at"), (int, float))):
            return []
        # Watchdog rows name the deployed commit the core was running.
        deploy = _read_json(self.state_root / "continuous-deploy.json")
        context = status.get("context") if isinstance(status.get("context"), dict) else {}
        commit = (deploy.get("deployed_commit") if isinstance(deploy, dict) else None) or context.get("origin_main_tip")
        return self.store.save_watchdog(lambda previous: watchdog_rows(previous, status, commit=commit))


# --- the read API -----------------------------------------------------------------------

PAGE_LIMIT_DEFAULT = 50
PAGE_LIMIT_MAX = 50
NEWEST_FIRST, OLDEST_FIRST = "newest_first", "oldest_first"
_CURSOR = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
_FILTER_LIMIT = 200
_POLL_FIRST, _POLL_MAX = 0.1, 1.0


class ActivityQueryError(ValueError):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.code, self.detail = code, detail


def _page(rows, *, limit, order, cursor):
    """The response body; ``rows`` may hold one more than ``limit``."""
    has_more = len(rows) > limit
    rows = rows[:limit]
    if order == OLDEST_FIRST:
        next_cursor = rows[-1]["id"] if rows else cursor
    else:
        next_cursor = rows[-1]["id"] if has_more else None
    return {"activity": rows, "pagination": {"limit": limit, "returned": len(rows), "has_more": has_more,
                                             "next_cursor": next_cursor, "order": order}}


def read_page(state_root, *, before=None, since=None, limit=PAGE_LIMIT_DEFAULT, project_id=None, build_id=None):
    """One page of rows: newest first below ``before`` (or from the newest row),
    or oldest first above ``since``. One SELECT; a missing store is an empty
    page and is never created."""
    order = OLDEST_FIRST if since is not None else NEWEST_FIRST
    cursor = since if since is not None else before
    path = Path(state_root) / STORE_PATH
    if not path.is_file():
        return _page([], limit=limit, order=order, cursor=cursor)
    where, params = [], []
    if cursor is not None:
        where.append("id>?" if order == OLDEST_FIRST else "id<?")
        params.append(cursor)
    for column, value in (("project_id", project_id), ("build_id", build_id)):
        if value is not None:
            where.append(f"{column}=?")
            params.append(value)
    sql = (f"SELECT id, at, kind, tone, text, actor, subject_type, subject_id, project_id, build_id "
           f"FROM activity{' WHERE ' + ' AND '.join(where) if where else ''} "
           f"ORDER BY id {'ASC' if order == OLDEST_FIRST else 'DESC'} LIMIT ?")
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2, isolation_level=None)
    try:
        found = conn.execute(sql, params + [limit + 1]).fetchall()
    finally:
        conn.close()
    rows = [{"id": row[0], "at": row[1], "kind": row[2], "tone": row[3], "text": row[4], "actor": row[5],
             "subject": {"type": row[6], "id": row[7]}, "project_id": row[8], "build_id": row[9]}
            for row in found]
    return _page(rows, limit=limit, order=order, cursor=cursor)


def page_query(query):
    """``read_page`` keywords from a parsed query string, or ActivityQueryError."""
    def one(name):
        values = query.get(name)
        return None if values is None else values[0]

    raw_limit = one("limit")
    try:
        limit = PAGE_LIMIT_DEFAULT if raw_limit is None else int(raw_limit)
    except ValueError:
        limit = 0
    if not 1 <= limit <= PAGE_LIMIT_MAX:
        raise ActivityQueryError("progress_activity.invalid_limit", f"limit must be 1..{PAGE_LIMIT_MAX}")
    before, since = one("before"), one("since")
    if before is not None and since is not None:
        raise ActivityQueryError("progress_activity.invalid_cursor", "use before or since, not both")
    for name, value in (("before", before), ("since", since)):
        if value is not None and not _CURSOR.fullmatch(value):
            raise ActivityQueryError("progress_activity.invalid_cursor", f"{name} must be an activity row id")
    filters = {}
    for name in ("project_id", "build_id"):
        value = one(name)
        if value is not None and not 0 < len(value) <= _FILTER_LIMIT:
            raise ActivityQueryError("progress_activity.invalid_filter",
                                     f"{name} must be 1..{_FILTER_LIMIT} characters")
        filters[name] = value
    return {"before": before, "since": since, "limit": limit, **filters}


def http_get(request, service, parsed, _match, *, enter, leave, wait_seconds):
    """Browser and agent route. A ``since`` page with no newer rows waits up to
    ``wait_seconds`` when ``enter()`` admits it, and always calls ``leave()``."""
    try:
        query = page_query(parse_qs(parsed.query, keep_blank_values=True))
    except ActivityQueryError as exc:
        return request._send_json({"error": exc.code, "detail": exc.detail}, status=400)
    try:
        page = read_page(service.state_root, **query)
        if query["since"] is None or page["activity"] or not enter():
            return request._send_json(page)
        try:
            deadline, pause = time.monotonic() + wait_seconds, _POLL_FIRST
            while not page["activity"] and (remaining := deadline - time.monotonic()) > 0:
                time.sleep(min(pause, remaining))
                pause = min(pause * 2, _POLL_MAX)
                page = read_page(service.state_root, **query)
        finally:
            leave()
    except sqlite3.Error:
        return request._send_json({"error": "progress_activity.unavailable",
                                   "detail": "The activity log could not be read."}, status=503)
    request._send_json(page)


__all__ = ["ActivityQueryError", "ActivityStore", "ActivityTailer", "BATCH", "KINDS", "PAGE_LIMIT_MAX",
           "RULES", "TONES", "activity_row", "http_get", "page_query", "read_page", "watchdog_rows"]
