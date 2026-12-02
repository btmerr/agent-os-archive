"""Append-only cleanup for queue-groom retirement Decisions."""

from __future__ import annotations

from collections.abc import Callable

from . import queue_groom
import json


def suggestion_payload(head, finding, *, option_effects, observed_at):
    """Shared recorded suggestion contract for SQLite and native storage."""
    idea_id = str(finding["idea_id"])
    authority, evidence = str(finding["authority_sha"]), list(finding["evidence"])
    text = str(head.payload.get("text") or "")
    title_line = text.splitlines()[0][:120] if text else idea_id
    evidence_text = "; ".join(f"{item['kind']} {item.get('pr') or item.get('path') or item.get('symbol')}" for item in evidence)
    repository = head.payload.get("repository")
    return {
        "kind": queue_groom.RETIREMENT_SUGGESTION_KIND,
        "suggestion_key": str(finding["suggestion_key"]), "idea_id": idea_id,
        "repo_root": head.payload.get("repository_root") or (repository.get("root") if isinstance(repository, dict) else None),
        "target": {"idea_id": idea_id}, "title": f"Retire queued idea? {title_line}",
        "question": ("Origin/main shows evidence this idea already "
                     f"landed ({evidence_text}) at authority {authority}. Retire it?"),
        "why_now": "Recurring queue grooming found delivery evidence for this queued idea.",
        "options": ["retire", "keep"], "option_effects": option_effects, "default": "none",
        "consequence_if_ignored": ("The idea stays queued; the same evidence does not "
                                   "prompt again, but new evidence on a moved origin/main may."),
        "authority_sha": authority, "evidence": evidence, "observed_at": observed_at,
    }


def batch_candidates(findings):
    return [{"idea_id": str(item["idea_id"]), "title": str(item["title"]), "age": str(item["age"]),
             "evidence": list(item["evidence"]), "match_type": str(item["match_type"]),
             "outcome_fingerprint": str(item["outcome_fingerprint"]),
             "proposed_retirement": str(item["proposed_retirement"]), "authority_sha": str(item["authority_sha"])}
            for item in sorted(findings, key=lambda item: str(item["idea_id"]))]


def batch_payload(batch_key, root, candidates, *, option_effects, observed_at):
    """Shared recorded cohort contract; creating it never retires an Idea."""
    lines = [(f"- {item['idea_id']} — {item['title']}; age: queued since {item['age']}; evidence: "
              f"{json.dumps(item['evidence'], sort_keys=True)}; match: {item['match_type']}; fingerprint: "
              f"{item['outcome_fingerprint']}; proposed retirement: {item['proposed_retirement']}") for item in candidates]
    return {
        "kind": queue_groom.RETIREMENT_BATCH_KIND, "batch_key": batch_key, "repo_root": root,
        "title": f"Retire {len(candidates)} queued ideas?",
        "question": ("Queue grooming found these retirement candidates in one repository. Retire all or keep all?\n\n"
                     + "\n".join(lines)),
        "why_now": "One grooming sweep found multiple new retirement candidates in this repository.",
        "candidates": candidates, "options": ["retire_all", "keep_all"], "option_effects": option_effects,
        "default": "none", "consequence_if_ignored": "Every listed idea stays queued and no retirement happens automatically.",
        "observed_at": observed_at,
    }


def retirement_suggestion_exists(graph, *, key: str, idea_id: str) -> bool:
    """Whether evidence was seen before or this Idea already has a card."""
    with graph.lock:
        row = graph.operational().execute(
            "SELECT 1 FROM nodes AS d WHERE d.type='Decision' "
            "AND json_extract(d.payload, '$.kind')=? AND ("
            "json_extract(d.payload, '$.suggestion_key')=? OR ("
            "json_extract(d.payload, '$.idea_id')=? "
            "AND NOT EXISTS (SELECT 1 FROM edges AS e JOIN nodes AS a "
            "ON a.id=e.src WHERE e.dst=d.id AND e.type='answers' "
            "AND e.kind='asserted' AND a.type='Answer'))) LIMIT 1",
            (queue_groom.RETIREMENT_SUGGESTION_KIND, key, idea_id),
        ).fetchone()
    return row is not None


def retirement_batch_fingerprint_state(graph) -> tuple[set[str], set[str]]:
    """Return outcome fingerprints held by open and owner-resolved batches.

    Batch keeps intentionally do not enter the legacy per-Idea suggestion-key
    index. They only exclude the same outcome from another batch, allowing the
    next sweep to fall back to the established per-Idea Decision.
    """
    from .storage.project_graph import ProjectGraph
    if isinstance(graph, ProjectGraph):
        from .storage.groom_reads import batch_fingerprints
        return batch_fingerprints(graph)
    with graph.lock:
        rows = graph.operational().execute(
            "SELECT id FROM nodes WHERE type='Decision' "
            "AND json_extract(payload, '$.kind')=? ORDER BY id",
            (queue_groom.RETIREMENT_BATCH_KIND,),
        ).fetchall()
    opened: set[str] = set()
    resolved: set[str] = set()
    for row in rows:
        decision = graph.require(str(row["id"]))
        fingerprints = {
            str(item.get("outcome_fingerprint"))
            for item in decision.payload.get("candidates") or []
            if isinstance(item, dict) and item.get("outcome_fingerprint")
        }
        answers = [
            node for _, node in graph.neighbors(
                decision.id, edge_type="answers", direction="in")
            if node.type == "Answer"
        ]
        if not answers:
            opened.update(fingerprints)
        elif any(node.payload.get("choice") in ("retire_all", "keep_all")
                 for node in answers):
            resolved.update(fingerprints)
    return opened, resolved


def retirement_batch_exists(graph, *, batch_key: str) -> bool:
    """Whether this exact cohort already has an open or answered Decision."""
    with graph.lock:
        row = graph.operational().execute(
            "SELECT 1 FROM nodes WHERE type='Decision' "
            "AND json_extract(payload, '$.kind')=? "
            "AND json_extract(payload, '$.batch_key')=? LIMIT 1",
            (queue_groom.RETIREMENT_BATCH_KIND, batch_key),
        ).fetchone()
    return row is not None


def decision_idea_scope(graph, decision_id: str, payload: dict) -> tuple[str | None, str | None]:
    """Resolve one exact Idea target and its recorded repository root."""
    target = payload.get("target")
    idea_ids = {
        str(value) for value in (
            payload.get("idea_id"),
            target.get("idea_id") if isinstance(target, dict) else None,
        ) if value
    }
    idea_ids.update(
        node.id for _, node in graph.neighbors(
            decision_id, edge_type="decides", direction="out")
        if node.type == "Idea")
    if len(idea_ids) != 1:
        return None, None
    idea_id = next(iter(idea_ids))
    idea = graph.get(idea_id)
    if idea is None or idea.type != "Idea":
        return None, None
    repository = idea.payload.get("repository")
    root = (
        idea.payload.get("repository_root")
        or (repository.get("root")
            if isinstance(repository, dict) else None))
    return idea_id, str(root) if root else None


def decision_mission_target(graph, decision_id: str) -> str | None:
    """Return one exact Mission target; never project another node type."""
    missions = [
        node for _, node in graph.neighbors(
            decision_id, edge_type="decides", direction="out")
        if node.type == "Mission"
    ]
    return missions[0].id if len(missions) == 1 else None


def decision_in_repository(
    graph, decision_id: str, payload: dict, *, repo_root: str,
    mission_ids: set[str], mission_id: str | None, mission_root: str | None,
    same_repository: Callable[[str, str], bool],
) -> tuple[str | None, bool]:
    """Resolve an Idea target and decide repository visibility."""
    idea_id, idea_root = decision_idea_scope(graph, decision_id, payload)
    scoped_root = payload.get("repo_root")
    visible = (
        mission_id in mission_ids
        or bool(mission_root and same_repository(mission_root, repo_root))
        or bool(idea_root and same_repository(idea_root, repo_root))
        or bool(scoped_root and same_repository(scoped_root, repo_root))
    )
    return idea_id, visible


def reconcile_retirement_decisions(
    graph, *, lifecycle: Callable, same_repository: Callable,
) -> list[dict]:
    """Keep one open card for each current queued Idea revision.

    A Decision names one exact Idea revision.  When that revision advances,
    the old card is no longer answerable.  Record a withdrawn Answer instead
    of leaving stale or duplicate cards in Needs you.
    """
    with graph.lock:
        rows = graph.operational().execute(
            "SELECT d.id FROM nodes AS d WHERE d.type='Decision' "
            "AND json_extract(d.payload, '$.kind')=? "
            "AND NOT EXISTS (SELECT 1 FROM edges AS e JOIN nodes AS a "
            "ON a.id=e.src WHERE e.dst=d.id AND e.type='answers' "
            "AND e.kind='asserted' AND a.type='Answer') "
            "ORDER BY d.id DESC",
            (queue_groom.RETIREMENT_SUGGESTION_KIND,),
        ).fetchall()
    pending = [graph.require(row["id"]) for row in rows]
    visited: set[str] = set()
    withdrawn: list[dict] = []
    for decision in pending:
        idea_id = str(decision.payload.get("idea_id") or "")
        if not idea_id or idea_id in visited:
            continue
        try:
            head, lifecycle_ids = lifecycle(idea_id)
        except Exception:
            visited.add(idea_id)
            continue
        members = [graph.get(node_id) for node_id in lifecycle_ids]
        roots = [
            (repository.get("root")
             if isinstance((repository := node.payload.get("repository")), dict)
             else None)
            or node.payload.get("repository_root")
            for node in members if node is not None
        ]
        if (len(members) != len(lifecycle_ids) or not roots
                or any(root is None for root in roots)
                or any(not same_repository(roots[0], root)
                       for root in roots[1:])):
            # A malformed or cross-repository component has no safe card.
            visited.add(idea_id)
            continue
        visited.update(lifecycle_ids)
        cohort = [
            candidate for candidate in pending
            if str(candidate.payload.get("idea_id") or "") in lifecycle_ids
        ]
        current = sorted(
            (candidate for candidate in cohort
             if head.payload.get("status") == "queued"
             and candidate.payload.get("idea_id") == head.id),
            key=lambda candidate: candidate.id, reverse=True,
        )
        keep = current[0] if current else None
        with graph.transaction():
            for stale in cohort:
                if keep is not None and stale.id == keep.id:
                    continue
                if graph.neighbors(
                        stale.id, edge_type="answers", direction="in"):
                    continue
                reason = (
                    f"superseded by retirement suggestion {keep.id}"
                    if keep is not None else
                    "idea is no longer a queued current revision"
                )
                answer = graph.put_node(
                    "Answer", {
                        "choice": "withdrawn", "reason": reason,
                        "approver": "agentos",
                    }, {"creator": "agentos"})
                graph.put_edge(answer.id, stale.id, "answers")
                withdrawn.append({
                    "decision_id": stale.id,
                    "idea_id": stale.payload.get("idea_id"),
                    "reason": reason,
                })
    return withdrawn


def reconcile_retirement_batches(
    graph, *, lifecycle: Callable, same_repository: Callable,
    eligible: Callable | None = None,
) -> list[dict]:
    """Withdraw stale open cohorts append-only after lifecycle changes."""
    with graph.lock:
        rows = graph.operational().execute(
            "SELECT d.id FROM nodes AS d WHERE d.type='Decision' "
            "AND json_extract(d.payload, '$.kind')=? "
            "AND NOT EXISTS (SELECT 1 FROM edges AS e JOIN nodes AS a "
            "ON a.id=e.src WHERE e.dst=d.id AND e.type='answers' "
            "AND e.kind='asserted' AND a.type='Answer') ORDER BY d.id",
            (queue_groom.RETIREMENT_BATCH_KIND,),
        ).fetchall()
    withdrawn: list[dict] = []
    for row in rows:
        decision = graph.require(str(row["id"]))
        candidates = decision.payload.get("candidates") or []
        stale: list[dict] = []
        roots: list[str] = []
        for item in candidates:
            idea_id = (str(item.get("idea_id") or "")
                       if isinstance(item, dict) else "")
            try:
                head, lifecycle_ids = lifecycle(idea_id)
            except Exception:
                stale.append({"idea_id": idea_id, "reason": "idea missing"})
                continue
            repository = head.payload.get("repository")
            root = (head.payload.get("repository_root")
                    or (repository.get("root")
                        if isinstance(repository, dict) else None))
            if head.id != idea_id or head.payload.get("status") != "queued":
                stale.append({
                    "idea_id": idea_id, "current_head": head.id,
                    "status": head.payload.get("status"),
                    "reason": "idea is no longer the queued cohort revision",
                })
            elif eligible is not None and not eligible(head, lifecycle_ids):
                stale.append({
                    "idea_id": idea_id,
                    "reason": "idea is no longer eligible for retirement",
                })
            if not root:
                stale.append({"idea_id": idea_id,
                              "reason": "repository identity missing"})
            else:
                roots.append(str(root))
        if len(candidates) < 2:
            stale.append({"reason": "cohort has fewer than two candidates"})
        if roots and any(not same_repository(roots[0], root)
                         for root in roots[1:]):
            stale.append({"reason": "cohort crosses repositories"})
        if not stale:
            continue
        with graph.transaction():
            if graph.neighbors(
                    decision.id, edge_type="answers", direction="in"):
                continue
            answer = graph.put_node(
                "Answer", {
                    "choice": "withdrawn",
                    "reason": "queue-groom retirement cohort became stale",
                    "approver": "agentos",
                    "candidate_results": [
                        {"idea_id": item.get("idea_id"),
                         "outcome_fingerprint": item.get("outcome_fingerprint"),
                         "result": "withdrawn"}
                        for item in candidates if isinstance(item, dict)
                    ],
                    "stale": stale,
                }, {"creator": "agentos"})
            graph.put_edge(answer.id, decision.id, "answers")
        withdrawn.append({
            "decision_id": decision.id, "reason": "stale cohort",
            "stale": stale,
        })
    return withdrawn
