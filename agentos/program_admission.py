"""Program children wait for dependencies and invalidate stale work (roadmap E12).

A Program revision (agentos/program_contract.py) binds approved child
Missions and the dependencies between them, and agentos/program_reducer.py
projects which children are ready. Until now nothing consulted that
projection. ``launch_blocker`` is called by the launch path for every
APPROVED mission: a mission no current Program revision proposes is
unaffected; a child of one launches only when the projection says ``ready``.
A child whose dependency failed or was cancelled waits, and children on
independent branches keep launching. The server retries APPROVED missions
every tick, so a waiting child starts once its dependencies end.
agentos/program_dispatch.py also holds a ready child behind the per-Program
active cap and launch window, and while it conflicts with an active sibling.
Delivered candidate changes follow graph creation order and invalidate older
work on the child's dependent branches. The projection records nothing and
never retries or cancels an invalidated child.

Child state comes from each child Mission's canonical state: an active
pipeline state is a running Run, FAILED / RECOVERY_REQUIRED /
RECOMPOSE_BLOCKED a failed one, CANCELLED a cancelled one, DRAFT_READY a
verified result and MERGED / ALREADY_SATISFIED a settled one. A revision
that no longer verifies (content, digest or relationships) blocks its
children rather than letting them run unchecked.

``record`` and ``status`` back ``agentos program record|status``. ``project``
also reports the revision's settlement (agentos/program_candidates.py): its
delivered result, or why delivery waits or holds. It reads the durable proof
and settlement records and writes nothing.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from .program_contract import (PROGRAM_REVISION_KIND, ProgramContractError,
                               record_program_revision, reload_program_revision)
from .program_dispatch import child_blocker, reducer_input
from .program_reducer import ProgramRefused, project_program

_LAUNCHED_STATES = frozenset({"RUNNING", "VERIFYING", "REVIEWING", "WAITING", "DRAFT_READY", "FAILED",
                             "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED"})


def _is_revision(node) -> bool:
    return node.type == "Idea" and node.payload.get("kind") == PROGRAM_REVISION_KIND


def current_revisions(graph, mission_id) -> list[str]:
    """Program revisions proposing this mission that no later revision supersedes."""
    proposing = [node for _edge, node in graph.neighbors(mission_id, edge_type="proposes", direction="in")
                 if _is_revision(node)]
    return sorted(node.id for node in proposing
                  if not any(_is_revision(other) for _edge, other in
                             graph.neighbors(node.id, edge_type="supersedes", direction="in")))


def _mission_row(graph, mission_id) -> dict | None:
    from .projections import canonical_mission_rows
    rows = canonical_mission_rows(graph, mission_id=mission_id, tolerate_missing=True)
    return rows[0] if rows else None


def mission_state(graph, mission_id) -> str | None:
    row = _mission_row(graph, mission_id)
    return str(row["state"]) if row else None


def _seconds(stamp) -> float | None:
    if isinstance(stamp, (int, float)):
        return float(stamp)
    try:
        moment = (stamp if isinstance(stamp, datetime)
                  else datetime.fromisoformat(str(stamp).replace("Z", "+00:00")))
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()


def mission_launched_at(graph, mission_id) -> float | None:
    """When a launched child entered RUNNING; None before launch or when the time is unknown.

    A child keeps its launch time through every post-launch state, so it
    counts against the launch window after it advances. The latest Run the
    Mission ``executed_as`` is the durable launch fact; without one, the
    canonical row's updated_at stands in.
    """
    row = _mission_row(graph, mission_id)
    if not row or row["state"] not in _LAUNCHED_STATES:
        return None
    runs = sorted(node.created_at for _edge, node in
                  graph.neighbors(mission_id, edge_type="executed_as", direction="out") if node.type == "Run")
    return _seconds(runs[-1] if runs else row.get("updated_at"))


def mission_impact_dossier(graph, mission_id):
    """The impact dossier recorded on the child Mission's payload, or None."""
    node = graph.get(mission_id)
    return node.payload.get("impact_dossier") if node is not None else None


def mission_history(graph, mission_id) -> list[dict]:
    """Run creation and delivered heads, ordered durably without recording a projection.

    As in bundles, Missions executed_as Runs and Runs delivered_as PullRequests.
    A Run's candidate_head takes precedence over its PullRequest fallback.
    Headless Runs still date the child's latest work.
    """
    history = []
    for _edge, run in graph.neighbors(mission_id, edge_type="executed_as", direction="out"):
        if run.type != "Run":
            continue
        head = run.payload.get("candidate_head")
        history.append({"id": run.id, "created_at": run.created_at, "candidate_head": head})
        if not head:
            history.extend({"id": pr.id, "created_at": pr.created_at,
                            "candidate_head": pr.payload["head_commit"]}
                           for _edge, pr in graph.neighbors(run.id, edge_type="delivered_as", direction="out")
                           if pr.type == "PullRequest" and pr.payload.get("head_commit"))
    return sorted(history, key=lambda row: (row["created_at"], row["id"]))


def project(graph, revision_id, *, state_of=None, history_of=None) -> dict:
    """The reducer projection plus ``settlement``: the held, waiting, verified or delivered result."""
    from .program_candidates import settlement_view
    revision = reload_program_revision(graph, revision_id)
    state_of = state_of or (lambda mission_id: mission_state(graph, mission_id))
    projected = project_program(reducer_input(revision.contract.to_dict(), state_of,
                                              history_of=history_of or (lambda child: mission_history(graph, child))))
    return {**projected, "settlement": settlement_view(graph, revision_id, state_of=state_of)}


def launch_blocker(graph, mission_id, *, state_of=None, launched_at=None, dossier_of=None, history_of=None,
                   now=None, limits=None) -> str | None:
    """None to launch; otherwise the queue reason for a Program child that must wait.

    Each current revision's gate is agentos/program_dispatch.py: dependencies,
    the per-Program active cap and launch window, and conflicts with active
    siblings. Readers default to the child's canonical mission row and Mission
    payload; ``now`` and ``limits`` default to the clock and DEFAULT_LIMITS.
    """
    readers = {"state_of": state_of or (lambda child: mission_state(graph, child)),
               "history_of": history_of or (lambda child: mission_history(graph, child)),
               "launched_at": launched_at or (lambda child: mission_launched_at(graph, child)),
               "dossier_of": dossier_of or (lambda child: mission_impact_dossier(graph, child))}
    for revision_id in current_revisions(graph, mission_id):
        try:
            reason = child_blocker(graph, revision_id, mission_id, reload=reload_program_revision,
                                   now=now, limits=limits, **readers)
        except (ProgramContractError, ProgramRefused) as exc:
            return f"queued: program revision {revision_id} does not verify ({exc}); its children wait"
        if reason:
            return reason
    return None


def add_cli(sub):
    program = sub.add_parser("program", help="record a Program revision or show which children may launch")
    actions = program.add_subparsers(dest="program_action", required=True)
    recorded = actions.add_parser("record", help="record a Program contract (JSON) as a new revision")
    recorded.add_argument("contract")
    recorded.add_argument("--supersedes", default=None, help="the revision this one replaces")
    shown = actions.add_parser("status", help="project one revision's children")
    shown.add_argument("revision_id")


def cli(args, *, graph_opener, out=None):
    import sys
    out = out or sys.stdout
    graph = graph_opener()
    if args.program_action == "record":
        with open(args.contract) as stream:
            revision = record_program_revision(graph, json.load(stream), actor="owner",
                                               supersedes_revision_id=args.supersedes)
        result = {"revision_id": revision.node["id"], "contract_digest": revision.digest}
    else:
        result = project(graph, args.revision_id)
    print(json.dumps(result, indent=2, default=str), file=out)
    return 0
