"""Read-only graph explorer queries for missions and their provenance."""

from __future__ import annotations

from typing import TYPE_CHECKING, Mapping, Sequence

from . import choices_auditor as choices_auditor_mod
from . import overseer as overseer_mod
from .bundles import (
    EXECUTOR_DECISION_LEDGER_SCHEMA, choices_audit, executor_decision_ledger,
    is_binding_review, is_shadow_review, verification_evidence,
)
from .graph import Node
from .ids import ulid_time_prefix
from .policy import REGISTRY
from .roles import mission_execution_role
from .usage import parse_timestamp
from .workflow_effects import WorkflowEffectQueue

if TYPE_CHECKING:
    from .storage.project_graph import ProjectGraph


# Documented defaults (mirror the registry). Enforcement sites read policy
# so owner overrides apply without restart; tests may import these for the
# default values.
GRAPH_WINDOW_DEFAULT_LIMIT = int(REGISTRY["graph.window_default"].default)
GRAPH_WINDOW_MAX_LIMIT = int(REGISTRY["graph.window_max"].default)
GRAPH_WINDOW_SCAN_CAP = 25000  # q-filter scan bound


def _ulid_bound(raw: str, *, end: bool) -> str:
    """Normalize a window bound to a 26-char ULID comparison key.

    '' passes through (no bound). An ISO timestamp — recognized by the '-'
    Crockford ULIDs never contain — becomes its 10-char ULID time prefix.
    A ULID or ULID prefix is padded to 26 chars: '0' for a start bound,
    'Z' for an end bound (the Crockford maximum)."""
    value = (raw or "").strip()
    if not value:
        return ""
    if "-" in value:
        parsed = parse_timestamp(value)
        if parsed is None:
            return ""
        value = ulid_time_prefix(int(parsed.timestamp() * 1000))
    value = value.upper()[:26]
    return value.ljust(26, "Z" if end else "0")


class MissionQueries:
    def __init__(self, graph: ProjectGraph) -> None:
        self.graph = graph

    def subgraph(self, node_id: str, *, max_nodes: int = 400) -> dict:
        """The full provenance subgraph around a node, drawable as a diagram.

        ``graph.lineage`` cannot back a diagram twice over: it only walks
        provenance backwards (a mission's runs, evidence, and reviews hang
        off *outgoing* edges it never follows), and its seen-set drops every
        edge landing on an already-visited node. So membership comes from a
        bidirectional BFS over asserted edges, and the edge list is then
        restored by re-reading each member's outgoing edges — cross-links
        (a Decision deciding a Mission whose Conversation also proposes it)
        actually render. Depth is BFS distance from the root."""
        root = self.graph.require(node_id)
        depths: dict[str, int] = {root.id: 0}
        members: dict[str, Node] = {root.id: root}
        truncated = False
        frontier = [root.id]
        while frontier and not truncated:
            next_frontier: list[str] = []
            for current in sorted(frontier):
                neighbors = sorted(
                    self.graph.neighbors(current, direction="both"),
                    key=lambda pair: (pair[1].id, pair[0].id),
                )
                for _, node in neighbors:
                    if node.id in members:
                        continue
                    if len(members) >= max_nodes:
                        truncated = True
                        break
                    members[node.id] = node
                    depths[node.id] = depths[current] + 1
                    next_frontier.append(node.id)
                if truncated:
                    break
            frontier = next_frontier

        edges: list[dict] = []
        from . import policy
        edge_limit, edges_truncated = policy.get_int('limits.graph_edges'), False
        seen_edges: set[int] = set()
        superseded: set[str] = set()
        for member_id in members:
            for edge, node in self.graph.neighbors(member_id, direction="out"):
                if node.id not in members or edge.id in seen_edges:
                    continue
                if len(edges) >= edge_limit:
                    edges_truncated = True
                    break
                seen_edges.add(edge.id)
                edges.append({"src": edge.src, "dst": edge.dst,
                              "type": edge.type})
                if edge.type == "supersedes":
                    superseded.add(edge.dst)
            if edges_truncated:
                break
        truncated = truncated or edges_truncated
        edges.sort(key=lambda e: (e["type"], e["src"], e["dst"]))

        nodes = []
        for member in sorted(members.values(), key=lambda n: n.id):
            view = {
                "id": member.id,
                "type": member.type,
                "summary": _summarize(member),
                "created_at": member.created_at,
                "depth": depths.get(member.id, 0),
                "superseded": member.id in superseded,
            }
            if member.type == "Event":
                view["event_kind"] = member.payload.get("kind")
            nodes.append(view)

        return {
            "root": {"id": root.id, "type": root.type,
                     "summary": _summarize(root),
                     "created_at": root.created_at},
            "nodes": nodes,
            "edges": edges,
            "truncated": truncated,
        }

    def graph_window(
        self, *,
        since: str = "", until: str = "",
        types: Sequence[str] | None = None,
        kinds: str = "asserted",
        q: str = "",
        limit: int | None = None,
        edges: str = "within",
    ) -> dict:
        """Newest-first windowed slice of the whole graph for the explorer.

        Time windows ride the ULID ordering of node ids as primary-key range
        scans; a full node id doubles as an exclusive `since` cursor for live
        incremental fetches. `kinds` filters EDGES (asserted|derived|all —
        derived co-occurrence edges dominate the raw picture, so they are off
        by default). Edge mode `within` keeps both-endpoints-in-slice;
        `touching` (live increments) keeps either-endpoint edges so a new
        Event's link to an already-rendered Run still arrives. Pure read."""
        from .storage.graph_window import read
        return read(
            self.graph, since=since, until=until, types=types, kinds=kinds,
            q=q, limit=limit, edges=edges,
        )

    def mission_story(self, mission: Node, row: dict) -> list[dict]:
        """Project the six lifecycle sentences from linked graph facts only.

        Selection is deliberately stable: the latest artifact by
        ``(created_at, id)`` wins, while an operational ``run_id`` selects the
        current run when it still exists. This function only reads the graph.
        """
        def latest(nodes):
            return max(nodes, key=lambda node: (node.created_at, node.id),
                       default=None)

        def at(node, *, payload_at=True):
            if node is None:
                return None
            value = node.payload.get("at") if payload_at else None
            return str(value or node.created_at)

        def item(timestamp, text):
            return {"at": timestamp, "text": text}

        goal = str(mission.payload.get("goal") or "").strip()
        story = [item(mission.created_at,
                      f"Mission was planned: {goal}." if goal
                      else "Mission planning details are unknown.")]

        transitions = self.graph.produced_events(
            mission.id, kind="workflow.transition")
        approval_transitions = [
            node for node in transitions
            if node.payload.get("state") == "APPROVED"
            and node.payload.get("trigger") in ("approve", "admission")
        ]
        already_satisfied_transition = _latest_story_transition(
            transitions, "ALREADY_SATISFIED")
        decisions = [
            node for _, node in self.graph.neighbors(
                mission.id, edge_type="decides", direction="in")
            if node.type == "Decision"
        ]
        answers = []
        for decision in decisions:
            answers.extend(
                node for _, node in self.graph.neighbors(
                    decision.id, edge_type="answers", direction="in")
                if node.type == "Answer"
                and node.payload.get("choice") in ("approve", "approved")
            )
        approval = latest(answers) or latest(approval_transitions)
        if approval is None:
            story.append(item(None, "Mission approval is unknown."))
        else:
            approver = str(approval.payload.get("approver")
                           or approval.payload.get("actor") or "").strip()
            story.append(item(at(approval),
                              f"Mission was approved by {approver}."
                              if approver else "Mission was approved."))

        runs = [
            node for _, node in self.graph.neighbors(
                mission.id, edge_type="executed_as", direction="out")
            if node.type == "Run"
        ]
        run = self.graph.get(row.get("run_id")) if row.get("run_id") else None
        if run is None or run.type != "Run":
            run = latest(runs)
        run_events = ([
            node for _, node in self.graph.neighbors(
                run.id, edge_type="produced", direction="out")
            if node.type == "Event"
        ] if run else [])
        run_started = latest([
            node for node in run_events
            if node.payload.get("kind") in ("run.started", "fix.started")
        ])
        if run is None:
            story.append(item(None, "Mission execution is unknown."))
        else:
            engine = str(run.payload.get("engine")
                         or run.payload.get("execution_engine") or "").strip()
            story.append(item(at(run_started) if run_started else run.created_at,
                              f"Mission ran with {engine}."
                              if engine else "Mission ran."))

        linked_evidence = ([
            node for _, node in self.graph.neighbors(
                run.id, direction="out") if node.type == "Evidence"
        ] if run else [])
        ledger = executor_decision_ledger(linked_evidence)
        if ledger is not None:
            story.append(_decision_ledger_story_item(ledger))
        audit = choices_audit(linked_evidence)
        if audit is not None:
            story.append(choices_auditor_mod.story_item(audit))
        evidence = latest(verification_evidence(linked_evidence))
        skipped = (
            evidence.payload.get("skipped")
            if evidence is not None
            and isinstance(evidence.payload.get("skipped"), dict)
            else {}
        )
        if skipped.get("verification") is True:
            story.append(item(at(evidence), "Mission verification was skipped."))
        elif evidence is None or evidence.payload.get("passed") is None:
            story.append(item(None, "Mission verification is unknown."))
        else:
            passed = bool(evidence.payload.get("passed"))
            story.append(item(at(evidence),
                              "Mission verification passed."
                              if passed else "Mission verification failed."))

        review = latest([
            node for _, node in self.graph.neighbors(
                run.id, edge_type="reviewed_by", direction="out")
            if node.type == "Review" and is_binding_review(node.payload)
        ]) if run else None
        story.append(_review_story_item(
            review, evidence, skipped, already_satisfied_transition))

        terminal = latest([
            node for node in transitions
            if node.payload.get("state") in (
                "FAILED", "RECOVERY_REQUIRED", "MERGED", "CANCELLED",
                "ALREADY_SATISFIED")
        ])
        prs = ([
            node for _, node in self.graph.neighbors(
                run.id, direction="out") if node.type == "PullRequest"
        ] if run else [])
        pr = latest(prs)
        merge = self.graph.latest_run_receipt(run.id, effect="merge") if run else None
        if merge is not None:
            story.append(item(
                at(merge),
                "Mission was delivered as a draft pull request and merged."
                if pr else "Mission delivery is unknown, and a merge was recorded."))
        elif (terminal is not None
              and terminal.payload.get("trigger") == "delivery_closed"):
            story.append(item(
                at(terminal),
                "Mission's draft pull request was closed without merging.",
            ))
        elif terminal is not None:
            story.append(_terminal_story_item(terminal, row))
        else:
            if pr is not None:
                story.append(item(at(pr),
                                  "Mission was delivered as a draft pull request; its current outcome is unmerged."))
            else:
                story.append(item(None,
                                  "Mission delivery and current outcome are unknown."))
        effect_failure = latest([
            node for _, node in self.graph.neighbors(
                mission.id, edge_type="receipt_of", direction="in")
            if node.type == "Receipt"
            and node.payload.get("effect")
                == WorkflowEffectQueue.WORKFLOW_EFFECT_FAILURE
        ])
        if effect_failure is not None:
            intent = str(effect_failure.payload.get("intent") or "unknown")
            story.append(item(
                str(effect_failure.payload.get("failed_at")
                    or effect_failure.created_at),
                f"Review required: workflow effect {intent} failed on its "
                f"single delivery attempt. Inspect receipt {effect_failure.id} "
                "before choosing recovery; it will not run again automatically."))
        return story

    def open_conversations(self) -> list[dict]:
        """Planning conversations that have not proposed a mission yet."""
        from .storage.cockpit_reads import open_conversation_rows
        rows = open_conversation_rows(self.graph)
        views = []
        for row in rows:
            head = self.graph.head_of(row["conversation_root"])
            turns = list(head.payload.get("turns") or [])
            views.append({
                "conversation_id": head.id,
                "idea": turns[0]["text"] if turns else "",
                "last_oracle": next(
                    (turn["text"] for turn in reversed(turns)
                     if turn.get("role") == "oracle"), "",
                ),
                "engine": head.payload.get("engine"),
                "engine_mix": head.payload.get("engine_mix"),
                "execution_role": head.payload.get("execution_role") or mission_execution_role({}),
                "updated_at": row["updated_at"],
            })
        return views

    def known_repositories(self) -> list[dict]:
        """Every repository the graph has seen, most recently used first —
        feeds the cockpit's repo pickers so paths are chosen, not typed."""
        from .storage.repository_reads import known
        return known(self.graph)

    def lineage(self, node_id: str) -> list[dict]:
        return [
            {
                "edge": step["edge"].type,
                "node_id": step["node"].id,
                "node_type": step["node"].type,
                "summary": _summarize(step["node"]),
                "created_at": step["node"].created_at,
                "depth": step["depth"],
                "connected_through": step["connected_through"],
                "direction": step["direction"],
            }
            for step in self.graph.lineage(node_id)
        ]

    def memories(
        self, *, repo_root: str | None = None, limit: int = 100,
    ) -> list[dict]:
        """Current durable facts, newest first.

        Superseded memories are excluded: a correction is a new Memory, so the
        stale statement must never be read back as if it still held.
        """
        from . import policy
        limit = max(1, min(int(limit), policy.get_int('limits.memory_results')))
        out: list[dict] = []
        # The native store refuses a page above 1000 nodes, so the shared
        # selector pages newest first until the bounded result is full
        # (2026-09-16: the Library returned 500 storage.invalid_page_size).
        for node in _paged(self.graph, "Memory"):
            if self.graph.neighbors(
                    node.id, edge_type="supersedes", direction="in"):
                continue
            scope = dict(node.payload.get("scope") or {})
            if repo_root and str(scope.get("repo_root") or "") != repo_root:
                continue
            out.append({
                "memory_id": node.id,
                "kind": node.payload.get("kind"),
                "statement": node.payload.get("statement"),
                "detail": node.payload.get("detail"),
                "tags": list(node.payload.get("tags") or []),
                "scope": scope,
                "source": dict(node.payload.get("source") or {}),
                "creator": node.provenance.get("creator"),
                "created_at": node.created_at,
            })
            if len(out) >= limit:
                break
        return out


def _paged(graph, node_type: str):
    """Every node of one type, newest first, one bounded page at a time."""
    from .storage.node_reads import iter_select
    yield from iter_select(graph, node_type)


def _answer_summary(p: Mapping) -> str:
    """Operator Brain only approves a Build by carrying out an owner authorization
    card or delegation grant; name its approve Answer as that continuation,
    never as a second owner action.
    """
    from .brain_trust import OPERATOR_ACTOR

    choice = p.get('choice', '?')
    if p.get('approver') != OPERATOR_ACTOR or choice != 'approve':
        return f'answered: {choice}'
    authority = ("the owner's delegation grant" if p.get('goal_delegation')
                 else "the owner's authorization")
    return f'answered: approve · Operator Brain carrying out {authority}'


def _summarize(node: Node) -> str:
    """Every node type reads as a human sentence — raw payloads never
    reach a feed."""
    p = node.payload
    if node.type == "Idea":
        return str(p.get("text", ""))[:120]
    if node.type == "Conversation":
        turns = p.get("turns") or []
        return f"planning conversation · {len(turns)} turns"
    if node.type == "Mission":
        return str(p.get("goal", ""))[:120]
    if node.type == "Decision":
        return str(p.get("title", ""))[:120]
    if node.type == "Answer":
        return _answer_summary(p)
    if node.type == "Run":
        alloc = p.get("allocation") or {}
        return f"run started · {p.get('engine', '?')} · {alloc.get('branch_name', '')}"
    if node.type == "Event":
        detail = p.get("url") or p.get("head") or ";".join(p.get("reasons") or [])
        return f"{p.get('kind', 'event')}" + (f" · {str(detail)[:70]}" if detail else "")
    if node.type == "Evidence":
        if p.get("schema") == EXECUTOR_DECISION_LEDGER_SCHEMA:
            return "executor decision ledger"
        if p.get("schema") == choices_auditor_mod.CHOICES_AUDIT_SCHEMA:
            return ("choices audit " + str(p.get("status") or "unknown")
                    + " (non-binding)")
        verdict = "passed" if p.get("passed") else "FAILED"
        return f"verification {verdict} · {len(p.get('observations') or [])} commands"
    if node.type == "Review":
        raw = p.get("outcome")
        if p.get("checkpoint"):
            if raw:
                outcome = overseer_mod.CheckpointOutcome(raw)
            elif p.get("reviewer_engine") is None:
                outcome = overseer_mod.CheckpointOutcome.UNAVAILABLE
            else:
                outcome = overseer_mod.CheckpointOutcome.COMPLETED
        elif raw:
            outcome = overseer_mod.GateOutcome(raw)
        elif p.get("inspection_failure"):
            outcome = overseer_mod.GateOutcome.INSPECTION_FAILED
        elif p.get("approve"):
            outcome = overseer_mod.GateOutcome.APPROVED
        elif p.get("reviewer_engine") is None and p.get("drift_reasons"):
            outcome = overseer_mod.GateOutcome.MECHANICAL_BLOCKED
        elif p.get("reviewer_engine") is None:
            outcome = overseer_mod.GateOutcome.TRANSPORT_UNAVAILABLE
        else:
            outcome = overseer_mod.GateOutcome.REVIEWER_BLOCKED
        verdict = ("approved" if outcome is overseer_mod.GateOutcome.APPROVED
                   else "blocked")
        actual = p.get("reviewer_engine") or "?"
        requested = p.get("requested_reviewer_engine")
        asked = (f" (requested {requested})"
                 if requested and requested != actual else "")
        if is_shadow_review(p):
            return (f"shadow review (non-binding) {verdict} by "
                    f"{p.get('reviewer_model') or actual}")
        return f"review {verdict} by {actual}{asked}"
    if node.type == "Receipt":
        return f"receipt · {p.get('effect', '?')}" + (
            f" · {str(p.get('url', ''))[:60]}" if p.get("url") else "")
    if node.type == "PullRequest":
        return str(p.get("url", ""))[:120]
    if node.type == "Memory":
        return f"memory ({p.get('kind', '?')}) · {str(p.get('statement', ''))[:100]}"
    for key in ("goal", "title", "text", "kind", "url", "choice"):
        value = p.get(key)
        if isinstance(value, str) and value:
            return value[:120]
    return f"{node.type.lower()} artifact"


def compact_mission_detail(detail: dict) -> dict:
    """Status for agent context; full evidence remains explicitly fetchable."""
    keys = (
        "mission_id", "mission_digest", "state", "displayed_state", "merged",
        "superseded_by", "created_at", "updated_at", "conversation_id",
        "decision_id", "recovery_decision_id", "run_id", "execution_host",
        "pull_request_url",
    )
    result = {key: detail.get(key) for key in keys}
    for key, limit in (("goal", 1000), ("blocked_reason", 2000)):
        value = detail.get(key)
        result[key] = str(value)[:limit] if value is not None else None
    hint = detail.get("recovery_hint") or {}
    result["recovery_hint"] = {
        key: str(hint[key])[:1000] for key in ("recommended_action", "reason", "label")
        if hint.get(key) is not None
    } if isinstance(hint, dict) else None
    mission_id = detail["mission_id"]
    result.update(
        view="summary",
        details_url=f"/api/agent/v1/missions/{mission_id}?view=full",
        evidence_pack_url=f"/api/agent/v1/missions/{mission_id}/evidence-pack",
        events_url=f"/api/agent/v1/missions/{mission_id}/stream",
    )
    return result


def _review_outcome_tag(payload: Mapping):
    """The authoritative GateOutcome/CheckpointOutcome tag for a persisted
    Review node's payload (PR642 WP 4.2 / R16a).

    Payloads written after this change carry ``outcome`` verbatim. Payloads
    written before it lack the key, so this infers the equivalent tag from
    the legacy nullable-field combination the tag replaces -- the read-only
    adapter derives cause from field nullability, and only
    ever against an already-persisted node, never a live verdict.
    """
    raw = payload.get("outcome")
    if payload.get("checkpoint"):
        if raw:
            return overseer_mod.CheckpointOutcome(raw)
        if payload.get("reviewer_engine") is None:
            return overseer_mod.CheckpointOutcome.UNAVAILABLE
        return overseer_mod.CheckpointOutcome.COMPLETED
    if raw:
        return overseer_mod.GateOutcome(raw)
    if payload.get("inspection_failure"):
        return overseer_mod.GateOutcome.INSPECTION_FAILED
    if payload.get("approve"):
        return overseer_mod.GateOutcome.APPROVED
    if payload.get("reviewer_engine") is None and payload.get("drift_reasons"):
        return overseer_mod.GateOutcome.MECHANICAL_BLOCKED
    if payload.get("reviewer_engine") is None:
        return overseer_mod.GateOutcome.TRANSPORT_UNAVAILABLE
    return overseer_mod.GateOutcome.REVIEWER_BLOCKED

def _story_node_at(node: Node | None) -> str | None:
    if node is None:
        return None
    return str(node.payload.get("at") or node.created_at)

def _latest_story_transition(transitions, state: str) -> Node | None:
    return max(
        (node for node in transitions if node.payload.get("state") == state),
        key=lambda node: (node.created_at, node.id), default=None,
    )

def _review_story_item(
    review: Node | None, evidence: Node | None, skipped: Mapping,
    already_satisfied: Node | None,
) -> dict:
    if review is None:
        if already_satisfied is not None:
            return {
                "at": _story_node_at(already_satisfied),
                "text": (
                    "Mission review was not applicable because no candidate "
                    "change was produced."
                ),
            }
        if skipped.get("review") is True:
            return {
                "at": _story_node_at(evidence),
                "text": "Mission review was skipped.",
            }
        return {"at": None, "text": "Mission review is unknown."}
    if review.payload.get("approve") is None:
        return {"at": None, "text": "Mission review is unknown."}
    outcome = _review_outcome_tag(review.payload)
    reviewer = str(review.payload.get("reviewer_engine") or "").strip()
    verdict = "approved" if outcome is overseer_mod.GateOutcome.APPROVED else "blocked"
    suffix = f" by {reviewer}" if reviewer else ""
    return {
        "at": _story_node_at(review),
        "text": f"Binding review {verdict} the mission{suffix}.",
    }

def _decision_ledger_story_item(ledger: Node) -> dict:
    payload = ledger.payload
    if payload.get("no_decisions") is True:
        return {
            "at": _story_node_at(ledger),
            "text": "Executor decision ledger: "
            + str(payload.get("no_decisions_statement") or "").strip(),
        }
    rendered = [
        f"{entry.get('confidence')}% confidence — guessed: "
        f"{entry.get('guess')} Would have asked: "
        f"{entry.get('would_have_asked')}"
        for entry in payload.get("entries") or []
    ]
    return {
        "at": _story_node_at(ledger),
        "text": "Executor decision ledger (least confident first):\n- "
        + "\n- ".join(rendered),
    }

def _terminal_story_reason(terminal: Node, row: Mapping) -> str:
    detail = terminal.payload.get("detail")
    detail_reason = detail.get("reason") if isinstance(detail, Mapping) else ""
    return str(
        terminal.payload.get("blocked")
        or detail_reason
        or row.get("blocked_reason")
        or ""
    ).strip().rstrip(".")

def _terminal_story_item(terminal: Node, row: Mapping) -> dict:
    reason = _terminal_story_reason(terminal, row)
    state = str(terminal.payload.get("state") or "")
    if state == "ALREADY_SATISFIED":
        text = (
            "Mission needed no delivery: verification confirmed the requested "
            "outcome already held on the approved base"
        )
        return {
            "at": _story_node_at(terminal),
            "text": f"{text} — {reason}." if reason else f"{text}.",
        }
    label = state.lower().replace("_", " ")
    return {
        "at": _story_node_at(terminal) if reason else None,
        "text": (
            f"Mission ended {label}: {reason}." if reason
            else f"Mission ended {label}; the reason is unknown."
        ),
    }


def raw_node(node: Node) -> dict:
    return {
        "id": node.id, "type": node.type,
        "schema_version": node.schema_version,
        "payload": dict(node.payload), "provenance": dict(node.provenance),
        "digest": node.digest, "created_at": node.created_at,
    }
