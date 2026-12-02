"""Projects: one brief, its whole scope, and the groups of requirements that build it.

A project is an Idea with status ``project`` that carries every requirement
and is never planned as a Build. Each group of requirements becomes a child
Idea with its requirements fixed, a ``parent_project`` field naming the
project, and a ``## Dependencies`` section naming the exact Ideas it waits
for. The queue, planner, review and close-out then build every child
completely (agentos/idea_requirements.py). The project retires when every
child has retired.

The plan comes from the caller (POST /api/agent/v1/projects with groups) or
from the planner, which answers ``kind="project_plan"`` for a queued Idea too
large for a few Builds or tagged ``project``. Either way it is checked before
anything is written: every requirement belongs to exactly one group, every
dependency names an earlier group, and a group stays small enough for a few
Builds. A group may also wait for Ideas outside the project (``after_ideas``,
exact Idea ids). The project revision and all its children are written in
one transaction.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import parse_qs

from . import idea_claims
from .errors import ServiceError
from .idea_requirements import RequirementsError, coerce

PROJECT_TAG = "project"
CHILD_TAG = "project-child"
PROJECT_STATUS = "project"
MAX_GROUP_REQUIREMENTS = 8
MAX_GROUPS = 40
#: Bounds of one project detail read: requirement rows listed, Builds per child.
MAX_PROJECT_REQUIREMENTS = 40
BUILDS_PER_CHILD = 3
DETAIL_LIMIT = 160
#: Requirement status words the server owns; clients never compute them.
PROGRESS_STATUSES = ("done", "landing_next", "in_progress", "needs_you", "waiting",
                     "blocked", "not_started", "deferred", "no_record")
_STAGES = {"DRAFT": "Planning", "PLANNING": "Planning", "SPEC_READY": "Planning",
           "APPROVED": "Waiting to start", "RUNNING": "Building",
           "VERIFYING": "Running checks", "REVIEWING": "In review", "WAITING": "Waiting"}


def check(requirements, groups) -> tuple[list[dict], list[dict]]:
    """The normalized requirements and groups, or ``project.invalid`` with every finding."""
    findings: list[str] = []
    try:
        normalized = coerce(requirements) or []
    except RequirementsError as exc:
        raise ServiceError("project.invalid", [exc.code]) from None
    if not normalized:
        findings.append("requirements: a project needs at least one requirement")
    known = {item["id"] for item in normalized}
    if not isinstance(groups, list) or not groups:
        raise ServiceError("project.invalid", findings + ["groups: at least one group is required"])
    if len(groups) > MAX_GROUPS:
        findings.append(f"groups: {len(groups)} groups, over {MAX_GROUPS}")
    owner: dict[str, int] = {}
    cleaned = []
    for index, group in enumerate(groups):
        where = f"groups[{index}]"
        if not isinstance(group, dict):
            findings.append(f"{where}: must be an object")
            continue
        title = str(group.get("title") or "").strip()
        ids = [str(item) for item in group.get("requirements") or ()]
        depends = group.get("depends_on") or []
        if not title:
            findings.append(f"{where}: title is required")
        if not ids:
            findings.append(f"{where}: names no requirements")
        if len(ids) > MAX_GROUP_REQUIREMENTS:
            findings.append(f"{where}: {len(ids)} requirements, over {MAX_GROUP_REQUIREMENTS}; split it")
        for identity in ids:
            if identity not in known:
                findings.append(f"{where}: unknown requirement {identity}")
            elif identity in owner:
                findings.append(f"{where}: {identity} is already in groups[{owner[identity]}]")
            else:
                owner[identity] = index
        if not isinstance(depends, list) or any(
                not isinstance(item, int) or isinstance(item, bool) or not 0 <= item < index
                for item in depends):
            findings.append(f"{where}: depends_on must list earlier group indexes")
        after = group.get("after_ideas") or []
        if not isinstance(after, list) or any(not isinstance(item, str) or not item.strip()
                                              for item in after):
            findings.append(f"{where}: after_ideas must list Idea ids")
            after = []
        cleaned.append({"title": title, "requirements": ids,
                        "depends_on": sorted(set(depends)) if isinstance(depends, list) else [],
                        "after_ideas": [item.strip() for item in after],
                        "text": str(group.get("text") or "").strip()})
    missing = [item["id"] for item in normalized if item["id"] not in owner]
    if missing:
        findings.append(f"requirements in no group: {', '.join(missing)}")
    if findings:
        raise ServiceError("project.invalid", findings)
    return normalized, cleaned


def child_text(brief_title: str, group: dict, dependency_ids: list[str]) -> str:
    lines = [f"[Project: {brief_title}] {group['title']}"]
    if group["text"]:
        lines += ["", group["text"]]
    lines += ["", "## Still to build",
              "The numbered requirements attached to this Idea are its complete scope. "
              "Build working behavior with tests; a plan document never satisfies a "
              "requirement for working behavior."]
    if dependency_ids:
        lines += ["", "## Dependencies", *dependency_ids]
    return "\n".join(lines)


def materialize(graph, queue, head, *, project_id: str, repo_root: str, actor: str,
                requirements: list[dict], groups: list[dict], source: str, tags=()) -> dict:
    """Queue every child and the project revision that lists them, in one transaction."""
    title = (str(head.payload.get("text") or "").strip().splitlines() or [""])[0][:120]
    by_id = {item["id"]: item for item in requirements}
    extra = [str(tag) for tag in tags]
    with graph.transaction():
        children: list[dict] = []
        for group in groups:
            dependency_ids = [children[index]["id"] for index in group["depends_on"]] + group["after_ideas"]
            children.append(queue.queue(
                child_text(title, group, dependency_ids), repo_root, actor,
                tags=[CHILD_TAG, project_id, *extra],
                requirements=[by_id[identity] for identity in group["requirements"]],
                parent_project=project_id, prior_art=False))
        plan = [{**group, "idea_id": child["id"]} for group, child in zip(groups, children)]
        project_tags = list(dict.fromkeys([*(head.payload.get("tags") or []), PROJECT_TAG]))
        project = graph.put_node("Idea", {
            **dict(head.payload), "status": PROJECT_STATUS, "tags": project_tags,
            "requirements": requirements, "project_plan": {"source": source, "groups": plan},
            "children": [child["id"] for child in children]}, {"creator": actor})
        graph.put_edge(project.id, head.id, "supersedes")
    return {"project_id": project_id, "revision_id": project.id,
            "children": [{"idea_id": item["idea_id"], "title": item["title"],
                          "requirements": item["requirements"],
                          "depends_on": [plan[index]["idea_id"] for index in item["depends_on"]]
                          + item["after_ideas"]} for item in plan]}


def queue_project(service, *, brief: str, repo_root: str, actor: str,
                  requirements=None, groups=None, tags=None) -> dict:
    """Queue a project. With groups the caller's plan is checked and written at
    once; without them the brief is queued for the planner to plan whole."""
    if not isinstance(brief, str) or not brief.strip():
        raise ServiceError("project.invalid", ["brief: required"])
    extra = [str(tag) for tag in tags or ()]
    if groups is None and requirements is not None:
        # Requirements without groups would be dropped: the planner writes its own.
        raise ServiceError("project.invalid", [
            "groups: send them with requirements, or send only a brief for the planner to plan"])
    if groups is None:
        queued = service.idea_queue.queue(brief, repo_root, actor, tags=[PROJECT_TAG, *extra])
        return {"project_id": queued["id"], "status": "queued_for_planning", "children": []}
    normalized, cleaned = check(requirements, groups)
    with service.graph.transaction():
        root = service.idea_queue.queue(brief, repo_root, actor, tags=[PROJECT_TAG, *extra],
                                        requirements=normalized, prior_art=False)
        return materialize(service.graph, service.idea_queue, service.graph.require(root["id"]),
                           project_id=root["id"], repo_root=repo_root, actor=actor,
                           requirements=normalized, groups=cleaned, source="caller", tags=extra)


def _first_line(text: object, limit: int = DETAIL_LIMIT) -> str:
    return (str(text or "").splitlines() or [""])[0][:limit]


def _line(text: object) -> str:
    """One detail line, whitespace folded and at most DETAIL_LIMIT characters."""
    text = " ".join(str(text or "").split())
    return text if len(text) <= DETAIL_LIMIT else text[:DETAIL_LIMIT - 1].rstrip() + "…"


def _elapsed(since: object, now: datetime) -> str | None:
    try:
        moment = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
    except ValueError:
        return None
    moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    minutes = max(0, int((now - moment).total_seconds() // 60))
    return (f"{minutes} min" if minutes < 60 else f"{minutes // 60} h" if minutes < 2880
            else f"{minutes // 1440} d")


def _timed(label: str, since: object, now: datetime) -> str:
    elapsed = _elapsed(since, now)
    return f"{label}, {elapsed}." if elapsed else f"{label}."


def _pull_request(graph, mission_id: str) -> str | None:
    """'Draft PR #n' or 'PR #n' for the newest delivery of a Build's newest Run."""
    runs = [node for _, node in graph.neighbors(mission_id, edge_type="executed_as", direction="out")
            if node.type == "Run"]
    run = max(runs, key=lambda node: node.id, default=None)
    pulls = [node for _, node in graph.neighbors(run.id, edge_type="delivered_as", direction="out")
             if node.type == "PullRequest"] if run else []
    pull = max(pulls, key=lambda node: node.id, default=None)
    if pull is None or pull.payload.get("number") is None:
        return None
    return f"{'Draft PR' if pull.payload.get('is_draft', True) else 'PR'} #{pull.payload['number']}"


class _Progress:
    """One read of a project's children: their Builds, questions and waits."""

    def __init__(self, service, plan: dict, now: datetime):
        self.service, self.graph, self.now = service, service.graph, now
        self.groups = {group.get("idea_id"): group for group in plan.get("groups") or ()}
        self._decisions = None
        self.changed = []
        self.dependencies = set()

    def observe(self, nodes):
        self.changed.extend(node.created_at for node in nodes)

    def open_decisions(self) -> dict:
        """Live open Decisions by Mission, read once and only when a live Build needs them."""
        if self._decisions is None:
            from .product_core import resolve_open_decisions
            self._decisions = dict(resolve_open_decisions(
                self.service.open_decisions(),
                is_superseded=lambda decision_id: bool(self.graph.neighbors(
                    decision_id, edge_type="supersedes", direction="in"))))
        return self._decisions

    def builds(self, conversations) -> list[dict]:
        """The child's latest Builds, newest first, from its Idea-to-Mission lineage."""
        from .build_product import product_state
        from .product_copy import consumer_title
        from .storage.read_batch import prefetch
        prefetch(self.graph, neighbors=[(conversation.id, "proposes", "out") for conversation in conversations])
        missions = {mission.id: mission for conversation in conversations
                    for _, mission in self.graph.neighbors(conversation.id, edge_type="proposes",
                                                           direction="out")
                    if mission.type == "Mission"}
        self.observe([*conversations, *missions.values()])
        builds = []
        latest = sorted(missions, reverse=True)[:BUILDS_PER_CHILD]
        prefetch(self.graph, neighbors=[(mission_id, None, "both") for mission_id in latest])
        for mission_id in latest:
            row = self.service.mission_summary_row(mission_id)
            if row is None:
                continue
            self.changed.append(row.get("updated_at"))
            # Questions, answers, workflow facts and deliveries also change a row.
            related = [node for _, node in self.graph.neighbors(mission_id, direction="both")
                       if node.type in {"Event", "Decision", "Run"}]
            self.observe(related)
            prefetch(self.graph, neighbors=[(node.id, None, "both") for node in related if node.type != "Event"])
            # Answers hang off Decisions and PullRequests off Runs. Reading every
            # Event's neighbors too held the worker tick for 10 min (2026-11-10).
            for node in related:
                if node.type == "Event":
                    continue
                self.observe(other for _, other in self.graph.neighbors(node.id, direction="both")
                             if other.type in {"Answer", "PullRequest", "Decision"})
            settled = row.get("merged") is True or {"MERGED", "CANCELLED", "SUPERSEDED"} & {
                str(row.get("state") or "").upper(), str(row.get("displayed_state") or "").upper()}
            decision = None if settled else self.open_decisions().get(mission_id)
            builds.append({
                "build_id": mission_id, "title": consumer_title(row["goal"], fallback="Build"),
                "state": product_state(row, open_decision=decision),
                "updated_at": row.get("updated_at"),
                "covers": [str(item) for item in missions[mission_id].payload.get("covers") or ()],
                "_row": row, "_decision": decision})
        return builds

    def waits_for(self, child_id: str, head) -> list[str]:
        """Idea ids the child still waits for: its group's dependencies, then any other unmet entry."""
        from .brain_delegation import unmet_dependencies
        if head.payload.get("status") == "retired":
            return []
        group = self.groups.get(child_id) or {}
        siblings = list(self.groups)
        declared = [siblings[index] for index in group.get("depends_on") or ()
                    if isinstance(index, int) and 0 <= index < len(siblings)]
        declared += [str(item) for item in group.get("after_ideas") or ()]
        unmet = [finding for finding in unmet_dependencies(self.graph, head)
                 if finding.get("node_type") == "Idea"]
        for identity in [*declared, *(finding["node_id"] for finding in unmet)]:
            dependency = self.graph.get(identity)
            if dependency is not None and dependency.type == "Idea":
                root, dependency_head, _ = self.service.idea_queue.lifecycle(identity)
                self.dependencies.add(root.id)
                self.observe([dependency_head])
        pending = {str(finding.get(key)) for finding in unmet for key in ("entry", "node_id")}
        found = [identity for identity in declared if identity in pending]
        found += [str(finding["node_id"]) for finding in unmet if finding["node_id"] not in found
                  and finding["entry"] not in found]
        return list(dict.fromkeys(found))

    def wait_title(self, idea_id: str) -> str:
        if idea_id in self.groups:
            return str(self.groups[idea_id].get("title") or idea_id)
        node = self.graph.get(idea_id)
        return _first_line(node.payload.get("text") if node else "", 80) or idea_id

    def child(self, child_id: str, head, lifecycle_ids: set[str]) -> dict:
        from .brain_delegation import open_question_batch
        # The queue's own Idea-to-Conversation walk, the lineage its claims and settlement read.
        conversations = sorted(self.service.idea_queue._family_conversations(
            lifecycle_ids, allow_branches=True), key=lambda node: node.id)
        status = head.payload.get("status")
        builds = self.builds(conversations)
        question = None
        if builds and builds[0]["_decision"] is not None:
            decision = builds[0]["_decision"]
            question = decision.get("title") or decision.get("question")
        elif status == "planning":
            batches = (open_question_batch(self.graph, node) for node in conversations)
            question = next((_first_line(batch) for batch in batches if batch), None)
        newest = conversations[-1] if conversations else None
        failure = newest.payload.get("planning_failure") if newest else None
        failed = (status == "queued" and isinstance(failure, dict)
                  and failure.get("code") != "idea.mission_settled")
        current = idea_claims.current_idea_conversations(self.graph, lifecycle_ids)
        # Only a queued or running planning job plans. Without one a "planning"
        # head is stalled: E20 read "Planning, 6 h" with nothing running (2026-11-08).
        planning_job = status == "planning" and bool(
            self.service.idea_queue._settlement_active_job(lifecycle_ids, allow_branches=True))
        return {"status": status, "builds": builds, "question": question,
                "planning_failure": (failure.get("detail") or failure.get("code")) if failed else None,
                "planning_job": planning_job,
                "planning_now": planning_job and (not builds or any(
                    not any(node.type == "Mission" for _, node in self.graph.neighbors(
                        conversation.id, edge_type="proposes", direction="out"))
                    for conversation in current)),
                "planning_since": head.created_at,
                "waits_for": self.waits_for(child_id, head)}

    def requirement(self, row: dict, child: dict) -> dict:
        """The server-owned progress status, its detail line and covering Build for one row."""
        from .build_product import (BUILDING, COULD_NOT_FINISH, FINISHED, NEEDS_YOU,
                                    READY_TO_REVIEW)
        builds = child["builds"]
        covering = [build for build in builds if not build["covers"] or row["id"] in build["covers"]]
        merged = next((build for build in covering if build["state"] == FINISHED), None)
        build = merged if row["status"] == "delivered" and merged else next(iter(covering), None)
        current = builds[0] if builds else None
        state = current["state"] if current else None
        if row["status"] == "delivered":
            status, detail = "done", (
                f"Delivered by Build {merged['title'][:80]}, merged {str(merged['updated_at'] or '')[:10]}."
                if merged else "Delivered.")
        elif row["status"] == "deferred":
            status, detail = "deferred", row.get("reason") or "Deferred."
        elif row["status"] == "unknown":
            status, detail = "no_record", "Closed without a delivery record."
        elif child["question"] is not None or state == NEEDS_YOU:
            status, detail = "needs_you", child["question"] or "A question is waiting for your answer."
        elif state == READY_TO_REVIEW and current in covering:
            pull = _pull_request(self.graph, current["build_id"])
            status, detail = "landing_next", (f"{pull} is waiting to land." if pull else
                                              f"Build {current['title'][:80]} is waiting to land.")
        elif state == BUILDING:
            stage = _STAGES.get(str(current["_row"].get("state") or "").upper(), "Building")
            status, detail = "in_progress", _timed(stage, current["updated_at"], self.now)
        elif child["planning_now"]:
            status, detail = "in_progress", _timed("Planning", child["planning_since"], self.now)
        elif child["waits_for"]:
            more = len(child["waits_for"]) - 1
            status, detail = "waiting", (f"Waits for {self.wait_title(child['waits_for'][0])}"
                                         + (f" and {more} more." if more else "."))
        elif state == COULD_NOT_FINISH:
            reason = _first_line(current["_row"].get("blocked_reason"))
            status, detail = "blocked", reason or "The last Build could not finish."
        elif child["planning_failure"]:
            status, detail = "blocked", f"Planning failed: {child['planning_failure']}"
        elif child["status"] == "planning" and (state == READY_TO_REVIEW or child["planning_job"]):
            # Planning goes on while the current Build reviews other requirements.
            reviewing = state == READY_TO_REVIEW
            status, detail = "in_progress", _timed(
                state if reviewing else "Planning",
                current["updated_at"] if reviewing else child["planning_since"], self.now)
        elif child["status"] == "planning":
            since = _elapsed(child["planning_since"], self.now)
            status, detail = "blocked", ("No planning job or Build is running"
                                         + (f"; planning began {since} ago." if since else "."))
        else:
            status, detail = "not_started", "Queued."
        return {**row, "progress_status": status, "detail": _line(detail),
                "build_id": build["build_id"] if build else None}


def progress(service, project_id: str, *, now: datetime | None = None) -> dict:
    """Each child's state and every requirement's status across the project.

    Each requirement row keeps its ledger ``status`` (delivered, open,
    deferred, unknown) and adds the server-owned ``progress_status``, one
    ``detail`` line and the ``build_id`` of the Build that covers it. Each
    child adds ``waits_for`` and its latest Builds, newest first. The whole
    read is one snapshot that makes each graph read once.
    """
    from .storage.read_batch import walk
    with walk(service.graph):
        return _progress(service, project_id, now)


def _progress(service, project_id: str, now: datetime | None) -> dict:
    from .graph import GraphError
    from .idea_requirements import deferred, ledger
    try:
        root, head, _ = service.idea_queue.lifecycle(project_id)
    except (KeyError, GraphError, ServiceError) as exc:
        # An unknown id: KeyError from the native store, idea.not_found here.
        if isinstance(exc, ServiceError) and exc.code != "idea.not_found":
            raise
        raise ServiceError("project.not_found", project_id) from None
    if PROJECT_TAG not in (head.payload.get("tags") or []):
        raise ServiceError("project.not_found", project_id)
    plan = head.payload.get("project_plan") or {}
    reader = _Progress(service, plan, now or datetime.now(timezone.utc))
    reader.observe([root, head])
    child_ids = list(head.payload.get("children") or ())
    rows, children = [], []
    for child_id in child_ids[:MAX_GROUPS]:
        _, child_head, lifecycle_ids = service.idea_queue.lifecycle(child_id)
        requirements, delivered = ledger(child_head.payload)
        later = {item["id"]: item["reason"] for item in deferred(child_head.payload)}
        retired = child_head.payload.get("status") == "retired"
        facts = reader.child(child_id, child_head, lifecycle_ids)
        reader.observe([child_head])
        children.append({"idea_id": child_id, "head_id": child_head.id,
                         "title": _first_line(child_head.payload.get("text")),
                         "status": child_head.payload.get("status"),
                         "question": facts["question"],
                         "waits_for": facts["waits_for"],
                         "builds": [{key: value for key, value in build.items() if not key.startswith("_")}
                                    for build in facts["builds"]]})
        for item in requirements:
            status = ("delivered" if item["id"] in delivered else
                      "deferred" if item["id"] in later else
                      "unknown" if retired else "open")
            row = {**item, "status": status, "idea_id": child_id,
                   **({"reason": later[item["id"]]} if item["id"] in later else {})}
            rows.append(reader.requirement(row, facts))
    counts = {name: sum(row["status"] == name for row in rows)
              for name in ("delivered", "open", "deferred", "unknown")}
    truncated = len(child_ids) > MAX_GROUPS or len(rows) > MAX_PROJECT_REQUIREMENTS
    return {"project_id": root.id, "status": head.payload.get("status"),
            "title": _first_line(root.payload.get("text")),
            "repository": _repository(head.payload),
            "last_change_at": max(filter(None, reader.changed)),
            "dependency_ids": sorted(reader.dependencies),
            "progress_counts": {name: sum(row["progress_status"] == name for row in rows)
                                for name in PROGRESS_STATUSES},
            "planned_by": plan.get("source"), "counts": counts,
            "children": children, "requirements": rows[:MAX_PROJECT_REQUIREMENTS],
            "bounds": {"children": MAX_GROUPS, "requirements": MAX_PROJECT_REQUIREMENTS,
                       "builds_per_child": BUILDS_PER_CHILD, "truncated": truncated}}


def _repository(payload):
    from .product_core import repository
    return repository(payload.get("repository_root"))


def summary(progress: dict) -> dict:
    """The stored project-list row, computed entirely from a progress read."""
    from .build_product import BUILDING, NEEDS_YOU, READY_TO_REVIEW
    active = {build["build_id"] for child in progress["children"] for build in child["builds"]
              if build["state"] in {BUILDING, NEEDS_YOU, READY_TO_REVIEW}}
    return {"project_id": progress["project_id"], "title": progress["title"],
            "repository": progress["repository"],
            "status": "closed" if progress["status"] == "retired" else "open",
            "counts": dict(progress["progress_counts"]),
            "open_question_count": sum(child["question"] is not None for child in progress["children"]),
            "active_build_count": len(active), "last_change_at": progress["last_change_at"]}


SUMMARY_PATH = Path("progress") / "project_summaries.sqlite3"
SUMMARY_BATCH = 200
BACKFILL_BATCH = 20
#: Seconds one heartbeat may spend following new graph facts to projects. The
#: tick runs inline in the worker's Driver loop; on 2026-11-14 one unbounded
#: pass walked a busy event stream for over eleven minutes and the watchdog
#: reported worker_loop_stalled with five active Builds.
SUMMARY_TICK_BUDGET_SECONDS = 20.0


class SummaryStore:
    """Private worker projection; rows and both read positions commit together."""

    def __init__(self, state_root):
        self.path = Path(state_root) / SUMMARY_PATH
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
        os.chmod(self.path, 0o600)
        self.conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS summaries(
                project_id TEXT PRIMARY KEY, closed INTEGER NOT NULL,
                last_change_at TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS summary_order
                ON summaries(closed, last_change_at DESC, project_id);
            CREATE TABLE IF NOT EXISTS positions(source TEXT PRIMARY KEY, position TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS dependencies(
                node_id TEXT NOT NULL, project_id TEXT NOT NULL, PRIMARY KEY(node_id,project_id));
        """)

    def close(self):
        self.conn.close()

    def position(self, source):
        row = self.conn.execute("SELECT position FROM positions WHERE source=?", (source,)).fetchone()
        return row[0] if row else None

    def contains(self, project_id):
        return self.conn.execute("SELECT 1 FROM summaries WHERE project_id=?", (project_id,)).fetchone() is not None

    def dependents(self, node_id):
        return {row[0] for row in self.conn.execute(
            "SELECT project_id FROM dependencies WHERE node_id=?", (node_id,))}

    def save(self, rows, positions, dependencies=()):
        from .progress_activity import _Immediate
        with _Immediate(self.conn):
            self.conn.executemany(
                "INSERT INTO summaries VALUES(?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET "
                "closed=excluded.closed,last_change_at=excluded.last_change_at,payload=excluded.payload",
                [(row["project_id"], row["status"] == "closed", row["last_change_at"],
                  json.dumps(row, sort_keys=True)) for row in rows])
            self.conn.executemany("DELETE FROM dependencies WHERE project_id=?",
                                  [(row["project_id"],) for row in rows])
            self.conn.executemany("INSERT OR IGNORE INTO dependencies VALUES(?,?)", dependencies)
            self.conn.executemany(
                "INSERT INTO positions VALUES(?,?) ON CONFLICT(source) DO UPDATE SET position=excluded.position",
                positions.items())


def read_rows(state_root, limit=50, after=None):
    """Stored rows only, open first and newest change first; ``after`` is a row
    id, or the (closed, last_change_at, project_id) key of the row before the page."""
    path = Path(state_root) / SUMMARY_PATH
    if not path.exists():
        return []
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
    try:
        anchor = after if isinstance(after, tuple) else conn.execute(
            "SELECT closed,last_change_at,project_id FROM summaries WHERE project_id=?",
            (after,)).fetchone() if after is not None else None
        if after is not None and anchor is None:
            return []
        where, params = "", []
        if anchor is not None:
            closed, changed, identity = anchor
            where = ("WHERE closed>? OR (closed=? AND last_change_at<?) "
                     "OR (closed=? AND last_change_at=? AND project_id>?)")
            params = [closed, closed, changed, closed, changed, identity]
        return [json.loads(row[0]) for row in conn.execute(
            f"SELECT payload FROM summaries {where} ORDER BY closed,last_change_at DESC,project_id LIMIT ?",
            [*params, limit])]
    finally:
        conn.close()


#: Bounds of one project-list page.
LIST_LIMIT = 25
LIST_MAX = 50


def _list_invalid(detail: str) -> ServiceError:
    return ServiceError("project.limit_invalid", detail)


def _list_limit(value) -> int:
    if value is None:
        return LIST_LIMIT
    if not re.fullmatch(r"[0-9]{1,3}", str(value)) or not 1 <= int(value) <= LIST_MAX:
        raise _list_invalid(f"limit must be an integer from 1 to {LIST_MAX}")
    return int(value)


def _encode_cursor(row: dict) -> str:
    key = [int(row["status"] == "closed"), row["last_change_at"], row["project_id"]]
    return base64.urlsafe_b64encode(json.dumps(key, separators=(",", ":")).encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple:
    """The (closed, last_change_at, project_id) key a cursor names, or project.limit_invalid."""
    try:
        key = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except ValueError:
        key = None
    if not (isinstance(key, list) and len(key) == 3 and type(key[0]) is int and key[0] in (0, 1)
            and all(isinstance(item, str) and item for item in key[1:])):
        raise _list_invalid("cursor is not a project-list cursor")
    return tuple(key)


def list_page(state_root, *, limit=None, cursor=None) -> dict:
    """One page of stored summary rows, open first, then newest last change.

    Reads the worker's summary store only, never a child Idea, Build or the
    graph. ``next_cursor`` is opaque and null on the last page.
    """
    size = _list_limit(limit)
    after = _decode_cursor(cursor) if cursor is not None else None
    rows = read_rows(state_root, size + 1, after)
    page = rows[:size]
    return {"projects": page, "next_cursor": _encode_cursor(page[-1]) if len(rows) > size else None}


def http_list(request, service, parsed, _match) -> None:
    """GET /api/agent/v1/projects and its browser twin GET /api/v1/projects."""
    query = parse_qs(parsed.query, keep_blank_values=True)
    try:
        page = list_page(service.state_root, limit=(query.get("limit") or [None])[0],
                         cursor=(query.get("cursor") or [None])[0])
    except ServiceError as exc:
        return request._send_json({"error": exc.code, "detail": exc.detail}, status=400)
    request._send_json(page)


class SummaryTailer:
    """One graph batch and one bounded historical project page per heartbeat."""

    def __init__(self, service, *, batch=SUMMARY_BATCH, backfill_batch=BACKFILL_BATCH,
                 budget_seconds=SUMMARY_TICK_BUDGET_SECONDS, clock=time.monotonic):
        if batch < 1 or backfill_batch < 1:
            raise ValueError("summary batch sizes must be positive")
        from .progress_activity import _source
        self.service, self.graph = service, service.graph
        self.batch, self.backfill_batch = batch, backfill_batch
        self.budget_seconds, self.clock = budget_seconds, clock
        self.source = _source(self.graph)
        self.store = None

    @classmethod
    def for_service(cls, service):
        from .progress_activity import ActivityTailer
        # Use the same real-service boundary as the other worker projection.
        return cls(service) if ActivityTailer.for_service(service) is not None else None

    def close(self):
        if self.store is not None:
            self.store.close()
            self.store = None

    def _projects(self, node, lifecycles=None):
        """Follow ownership towards Ideas, never fan out through sibling Builds."""
        projects, seen, pending = set(), set(), [node]
        lifecycles = {} if lifecycles is None else lifecycles

        def lifecycle(identity):
            # One Idea chain is read once per pass. Each revision of an Idea
            # reached the walk and read the whole chain again: n revisions
            # cost n squared queries and stalled the worker loop for more
            # than ten minutes (2026-11-25).
            if identity not in lifecycles:
                root, head, ids = self.service.idea_queue.lifecycle(identity)
                lifecycles.update(dict.fromkeys(ids | {identity}, (root, head)))
            return lifecycles[identity]
        links = {"Idea": (("supersedes", "out"),),
                 "Conversation": (("derived_from", "out"), ("supersedes", "both")),
                 "Mission": (("proposes", "in"),),
                 "Event": (("produced", "in"),),
                 "Decision": (("decides", "out"), ("supersedes", "out")),
                 "Answer": (("answers", "out"),),
                 "Run": (("executed_as", "in"),),
                 "PullRequest": (("delivered_as", "in"),)}
        while pending:
            current = pending.pop()
            if current.id in seen:
                continue
            seen.add(current.id)
            if current.type == "Idea":
                root, head = lifecycle(current.id)
                projects.update(self.store.dependents(root.id))
                if PROJECT_TAG in (head.payload.get("tags") or []):
                    projects.add(root.id)
                parent = head.payload.get("parent_project") or root.payload.get("parent_project")
                if parent:
                    projects.add(lifecycle(parent)[0].id)
            for key in ("mission_id", "mission", "idea_id", "project_id", "decision_id", "run_id"):
                identity = current.payload.get(key)
                target = self.graph.get(identity) if isinstance(identity, str) else None
                if target is not None:
                    pending.append(target)
            for edge, direction in links.get(current.type, ()):
                pending.extend(other for _, other in self.graph.neighbors(
                    current.id, edge_type=edge, direction=direction))
        return projects

    def _backfill(self):
        from .storage.node_reads import select
        key = "backfill:" + self.source
        nodes = select(self.graph, "Idea", tags=[PROJECT_TAG],
                       before=self.store.position(key) or None, limit=self.backfill_batch)
        projects = {self.service.idea_queue.lifecycle(node.id)[0].id for node in nodes}
        return {identity for identity in projects if not self.store.contains(identity)}, {
            key: nodes[-1].id if nodes else ""}

    def tick(self):
        from .progress_activity import _read
        if self.store is None:
            self.store = SummaryStore(self.service.state_root)
        key = "graph:" + self.source
        position = self.store.position(key)
        # Existing history belongs to backfill; start new-fact tailing at its horizon.
        nodes = _read(self.graph, position or "", limit=self.batch if position is not None else 1,
                      newest_first=position is None)
        touched, done = set(), []
        if position is not None:
            # Stop at the budget; the next heartbeat resumes after the last
            # node followed, so no fact is skipped.
            deadline = self.clock() + self.budget_seconds
            lifecycles = {}
            for node in nodes:
                touched |= self._projects(node, lifecycles)
                done.append(node)
                if self.clock() >= deadline:
                    break
        else:
            done = nodes
        missing, positions = self._backfill()
        full = [progress(self.service, identity) for identity in sorted(touched | missing)]
        rows = [summary(item) for item in full]
        dependencies = [(identity, item["project_id"])
                        for item in full for identity in item["dependency_ids"]]
        positions[key] = done[-1].id if done else position or ""
        self.store.save(rows, positions, dependencies)
        return {"updated": len(rows), "backfilled": len(missing), "position": positions[key]}


def close_parent(service, idea_id: str) -> dict | None:
    """Retire a project once every child Idea has retired."""
    root, head, _ = service.idea_queue.lifecycle(idea_id)
    parent = head.payload.get("parent_project") or root.payload.get("parent_project")
    if not parent:
        return None
    summary = progress(service, parent)
    if summary["status"] == "retired" or not summary["children"] or any(
            child["status"] != "retired" for child in summary["children"]):
        return None
    counts = summary["counts"]
    # Only real delivery may read as delivered: dependents treat it as landed.
    wording = "Delivered" if counts["delivered"] and not counts["unknown"] else "Closed"
    reason = (f"{wording}: all {len(summary['children'])} child Ideas retired; "
              f"{counts['delivered']} requirements delivered, {counts['deferred']} deferred, "
              f"{counts['unknown']} without a delivery record.")
    try:
        return service.retire_idea(parent, reason, actor="agentos")
    except ServiceError as exc:
        if exc.code == "idea.already_retired":
            return None
        raise


__all__ = ["CHILD_TAG", "MAX_GROUPS", "MAX_GROUP_REQUIREMENTS", "PROJECT_STATUS", "PROJECT_TAG",
           "check", "child_text", "close_parent", "http_list", "list_page", "materialize", "progress",
           "queue_project", "summary", "SummaryStore", "SummaryTailer", "read_rows"]
