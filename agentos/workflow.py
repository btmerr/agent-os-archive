"""The transactional workflow reducer — AOSV1-027.

AOSV1-026 wrote down the legal mission state machine; this module makes it the
only way a mission's state can change. Every lifecycle change enters as one
typed input — a `WorkflowCommand` (an operator/API verb) or an `ObservedEvent`
(a pipeline fact) — and `WorkflowReducer.apply` either commits the WHOLE
transition or none of it:

  * the authoritative workflow state + version (`mission_workflow`),
  * the mutable `missions` read projection,
  * one append-only causal Event node and its `produced` edge from the mission,
  * the effect intents that transition implies,

all inside a single `Graph.transaction()`. A failure anywhere rolls back
everything, so nothing can ever observe half a transition.

Staleness is a compare-and-swap, not a hope. A caller passes the version it
OBSERVED — every command and observed event carries one, mandatory and
strictly integer; if the mission has moved on since, the reducer refuses
with a stable `workflow.stale_version` error and writes nothing. That is
what stops a slow poller from resurrecting RUNNING over a cancellation that
already committed — including the ABA case where the mission returned to
the same named state at a higher version.

Effects are INTENTS, not deliveries. The reducer records each intent in the
operational outbox inside the same transaction. A service worker claims and
delivers those rows only after commit, so a rejected transition emits nothing
and a crash after commit cannot erase an effect.
"""

from __future__ import annotations

import json

from dataclasses import dataclass, field
from typing import FrozenSet, Mapping, Tuple

from . import transitions as T
from .graph import Graph
from .ids import utc_now

def initial_projection_rows(conn) -> tuple[dict, dict]:
    """Reconstruct mission origins, including engine-reroute inheritance."""
    missions: dict[str, dict] = {}
    workflows: dict[str, dict] = {}

    mission_nodes = conn.execute(
        "SELECT id,created_at,provenance FROM nodes WHERE type='Mission' ORDER BY rowid"
    ).fetchall()
    for node in mission_nodes:
        mission_id = str(node["id"])
        created_at = str(node["created_at"])
        proposed = conn.execute(
            "SELECT e.src,e.created_at FROM edges e JOIN nodes n ON n.id=e.src "
            "WHERE e.dst=? AND e.type='proposes' AND e.kind='asserted' "
            "AND n.type='Conversation' ORDER BY e.id LIMIT 1",
            (mission_id,),
        ).fetchone()
        decided = conn.execute(
            "SELECT e.src,e.created_at FROM edges e JOIN nodes n ON n.id=e.src "
            "WHERE e.dst=? AND e.type='decides' AND e.kind='asserted' "
            "AND n.type='Decision' ORDER BY e.id LIMIT 1",
            (mission_id,),
        ).fetchone()
        # Engine reroutes inherit the predecessor's conversation without a
        # new proposes edge. Require both recorded provenance and asserted
        # supersession; unrelated or derived links cannot supply this binding.
        predecessor = json.loads(node["provenance"]).get("rerouted_from")
        inherited = missions.get(predecessor, {}) if isinstance(predecessor, str) else {}
        rerouted = inherited and conn.execute(
            "SELECT 1 FROM edges WHERE src=? AND dst=? AND type='supersedes' "
            "AND kind='asserted' LIMIT 1", (mission_id, predecessor),
        ).fetchone()
        # Planner absorption immediately follows these graph appends. Their
        # millisecond timestamp is therefore the durable initial projection
        # clock, including proposal work performed after Mission creation.
        initial_at = max(
            [created_at] + [
                str(row["created_at"]) for row in (proposed, decided)
                if row is not None
            ]
        )
        missions[mission_id] = {
            "mission_id": mission_id,
            "state": "SPEC_READY",
            "conversation_id": (proposed["src"] if proposed is not None else
                                inherited.get("conversation_id") if rerouted else None),
            "decision_id": decided["src"] if decided is not None else None,
            "run_id": None,
            "blocked_reason": None,
            "updated_at": initial_at,
        }
        workflows[mission_id] = {
            "mission_id": mission_id,
            "state": "SPEC_READY",
            "version": 0,
            "trigger": None,
            "input_kind": None,
            "effects": None,
            "event_id": None,
            "updated_at": initial_at,
        }

    return missions, workflows


# -- storage ---------------------------------------------------------------

WORKFLOW_DDL = """
CREATE TABLE IF NOT EXISTS mission_workflow (
  mission_id TEXT PRIMARY KEY,
  state TEXT NOT NULL,
  version INTEGER NOT NULL,
  trigger TEXT,
  input_kind TEXT,
  effects TEXT,
  event_id TEXT,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_effect_outbox (
  effect_id TEXT PRIMARY KEY,
  transition_event_id TEXT NOT NULL,
  mission_id TEXT NOT NULL,
  workflow_version INTEGER NOT NULL,
  ordinal INTEGER NOT NULL,
  effect TEXT NOT NULL,
  claim_owner TEXT,
  claim_version INTEGER NOT NULL DEFAULT 0,
  lease_until REAL,
  attempt_count INTEGER NOT NULL DEFAULT 0,
  next_attempt_at REAL NOT NULL DEFAULT 0,
  delivered_at TEXT,
  receipt_id TEXT,
  failed_at TEXT,
  failure_receipt_id TEXT,
  last_error TEXT,
  created_at TEXT NOT NULL,
  UNIQUE(transition_event_id, ordinal)
);
CREATE INDEX IF NOT EXISTS workflow_effect_outbox_pending
  ON workflow_effect_outbox(delivered_at, next_attempt_at, lease_until);
"""

#: The Event payload kind every reducer commit appends.
TRANSITION_EVENT_KIND = "workflow.transition"

# -- input classification --------------------------------------------------

COMMAND = "command"
OBSERVATION = "observation"

#: Operator / API verbs. Somebody with authority asked for this.
COMMAND_TRIGGERS: FrozenSet[str] = frozenset({
    "approve", "amendment_approved", "amendment_rejected",
    "retry_run", "retry_pipeline", "cancel",
})

#: Pipeline facts. The machinery observed this; nobody asked for it.
OBSERVATION_TRIGGERS: FrozenSet[str] = frozenset({
    "admission", "launch", "launch_failed", "verify_begin", "verify_infra_fail",
    "verification_failed", "review_begin", "review_infra_fail", "fix_run",
    "deliver_wait", "delivery_blocked", "delivery_failed", "delivered",
    "provider_failed", "supervisor_lost", "fix_exhausted", "overseer_blocked",
    "path_violation", "hard_violation", "candidate_changed",
    "inspection_failed",
    "amendment_requested", "no_changes", "already_satisfied", "run_cancelled",
    "reconcile", "delivery_closed", "merge_finalized",
    "already_satisfied_claim_rejected",
})


def classification_gaps() -> dict[str, list[str]]:
    """Where the command/observation split disagrees with the canonical table.

    All three lists must be empty: the split has to be a total, disjoint
    partition of `transitions.TRIGGERS`. Adding a trigger to the table without
    classifying it here fails the reducer's coverage test.
    """
    classified = COMMAND_TRIGGERS | OBSERVATION_TRIGGERS
    return {
        "unclassified": sorted(T.TRIGGERS - classified),
        "overlapping": sorted(COMMAND_TRIGGERS & OBSERVATION_TRIGGERS),
        "unknown": sorted(classified - T.TRIGGERS),
    }


def trigger_kind(trigger: str) -> str:
    """`COMMAND` or `OBSERVATION` for a known trigger."""
    if trigger in COMMAND_TRIGGERS:
        return COMMAND
    if trigger in OBSERVATION_TRIGGERS:
        return OBSERVATION
    raise WorkflowError("workflow.unknown_trigger", trigger)


# -- effect intents --------------------------------------------------------

EFFECT_DISPATCH_QUEUED = "dispatch_queued"
EFFECT_NOTIFY_TERMINAL = "notify_terminal"
EFFECT_FAILURE_MEMORY = "failure_memory"
EFFECT_MERGE_MEMORY = "merge_memory"
EFFECT_COOCCURRENCE_REBUILD = "cooccurrence_rebuild"
EFFECT_RETIRE_ORIGIN_IDEA = "retire_origin_idea"

EFFECTS: FrozenSet[str] = frozenset({
    EFFECT_DISPATCH_QUEUED, EFFECT_NOTIFY_TERMINAL, EFFECT_FAILURE_MEMORY,
    EFFECT_MERGE_MEMORY, EFFECT_COOCCURRENCE_REBUILD, EFFECT_RETIRE_ORIGIN_IDEA,
})

#: An active mission holds a path lease and an engine slot; when it settles,
#: the queue can move. Matches `MissionService._ACTIVE_STATES` exactly.
_LEASE_HOLDING_STATES = frozenset({"RUNNING", "VERIFYING", "REVIEWING"})
#: ALREADY_SATISFIED currently emits only dispatch release and origin-Idea
#: retirement. It does not emit terminal notification, memory, or cooccurrence
#: effects; the reducer test pins that narrower effect contract.
_NOTIFY_STATES = frozenset({"DRAFT_READY", "FAILED", "RECOVERY_REQUIRED"})
_MEMORY_STATES = frozenset({"FAILED", "RECOVERY_REQUIRED"})
#: Genuine entry into MERGED records a positive merge memory so planning
#: can see what already shipped (failure memories only cover the negative
#: path). Re-entry is illegal (MERGED is final); the state!=prior guard
#: matches notify/cooccurrence genuine-entry discipline.
_MERGE_MEMORY_STATES = frozenset({"MERGED"})
_COOCCURRENCE_STATES = frozenset({
    "DRAFT_READY", "FAILED", "CANCELLED", "RECOVERY_REQUIRED", "WAITING"})
#: ALREADY_SATISFIED proves the origin idea already delivered; retiring it
#: is what keeps the backlog from carrying a completed-work twin. This set
#: is orthogonal to the three effect sets above.
_RETIRE_ORIGIN_STATES = frozenset({"ALREADY_SATISFIED"})


def effect_intents(
    prior_state: str, state: str, *, trigger: str | None = None,
) -> Tuple[str, ...]:
    """Which post-commit hooks this transition implies, in run order.

    Pure and deterministic: the same state pair always yields the same
    intents, which is what lets the reducer record them alongside the
    transition and the caller replay them faithfully after the commit.
    """
    intents: list[str] = []
    if prior_state in _LEASE_HOLDING_STATES and state not in _LEASE_HOLDING_STATES:
        intents.append(EFFECT_DISPATCH_QUEUED)
    if state in _NOTIFY_STATES and state != prior_state:
        intents.append(EFFECT_NOTIFY_TERMINAL)
    if state in _MEMORY_STATES:
        intents.append(EFFECT_FAILURE_MEMORY)
    if state in _MERGE_MEMORY_STATES and state != prior_state:
        intents.append(EFFECT_MERGE_MEMORY)
    if state in _COOCCURRENCE_STATES and state != prior_state:
        intents.append(EFFECT_COOCCURRENCE_REBUILD)
    if state in _RETIRE_ORIGIN_STATES and state != prior_state:
        intents.append(EFFECT_RETIRE_ORIGIN_IDEA)
    return tuple(intents)


# -- errors ----------------------------------------------------------------

class WorkflowError(RuntimeError):
    """A rejected workflow input. `code` is stable and safe to branch on."""

    def __init__(self, code: str, detail: object = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


#: Everything `apply` raises when it refuses an input. Catch this tuple to
#: treat "the reducer said no" uniformly; both members carry a stable `.code`.
WorkflowRejected = (WorkflowError, T.TransitionError)

STALE_CODES: FrozenSet[str] = frozenset({"workflow.stale_version"})


# -- inputs ----------------------------------------------------------------

@dataclass(frozen=True)
class _WorkflowInput:
    """Shared shape of the two input kinds. Never constructed directly."""

    mission_id: str
    to_state: str
    trigger: str
    expected_version: int | None = None
    actor: str = "agentos"
    blocked: str | None = None
    run_id: str | None = None
    detail: Mapping[str, object] = field(default_factory=dict)

    #: Class-level, not a field: the kind is the type, not a settable value.
    kind = ""


@dataclass(frozen=True)
class WorkflowCommand(_WorkflowInput):
    """An operator or API verb: somebody with authority asked for this."""

    kind = COMMAND


@dataclass(frozen=True)
class ObservedEvent(_WorkflowInput):
    """A pipeline fact: the machinery observed this and nobody asked for it."""

    kind = OBSERVATION


# -- result ----------------------------------------------------------------

@dataclass(frozen=True)
class WorkflowResult:
    """What one committed transition did. Returned only after the commit."""

    mission_id: str
    prior_state: str
    state: str
    prior_version: int
    version: int
    trigger: str
    input_kind: str
    event_id: str
    effects: Tuple[str, ...]
    blocked: str | None
    run_id: str | None
    at: str


class WorkflowCursor:
    """The workflow version a caller has observed, carried through a flow.

    A lifecycle flow (a poll, an approval, a pipeline resume) reads the
    mission once and then may transition it several times. The cursor starts
    at what the caller observed and advances only on committed results, so
    every step in the flow compare-and-swaps against workflow truth the caller
    actually saw. A concurrent transition that lands mid-flow makes the next
    step fail as stale instead of silently overwriting the newer truth.
    """

    __slots__ = ("mission_id", "state", "version")

    def __init__(self, mission_id: str, state: str, version: int) -> None:
        self.mission_id = mission_id
        self.state = state
        self.version = int(version)

    def observe(self, result: WorkflowResult) -> None:
        self.state = result.state
        self.version = result.version

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (f"WorkflowCursor({self.mission_id!r}, {self.state!r}, "
                f"{self.version})")


# -- the reducer -----------------------------------------------------------

class WorkflowReducer:
    """The one path a mission's workflow state may change through."""

    def __init__(self, graph: Graph) -> None:
        self.graph = graph

    # -- schema ------------------------------------------------------------
    def install(self) -> int:
        """Create the authority table and adopt existing mission rows.

        Adoption copies each mission's CURRENT state verbatim at version 0 —
        it never rewrites a state, an approval, a run binding, or any artifact
        history. Rows created later (a fresh spec, a test fixture writing the
        projection directly) are adopted lazily on first transition, so the
        projection can never be ahead of an authority row that does not exist.
        """
        with self.graph.lock, self.graph.operational() as conn:
            conn.executescript(WORKFLOW_DDL)
            projection_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='missions'"
            ).fetchone()
            if projection_exists is None:
                # Authority can be installed before the projection exists;
                # those rows are adopted lazily on their first transition.
                return 0
            cursor = conn.execute(
                "INSERT OR IGNORE INTO mission_workflow"
                "(mission_id, state, version, trigger, input_kind, effects,"
                " event_id, updated_at)"
                " SELECT mission_id, state, 0, NULL, NULL, NULL, NULL, updated_at"
                " FROM missions"
            )
            return cursor.rowcount or 0

    def adopt(self, mission_id: str, state: str, *, at: str | None = None) -> None:
        """Record initial authority for a brand-new mission at version 0.

        `OR IGNORE`: a mission that already has authority keeps it. Re-absorbing
        a planner view must never reset a version another transition has
        already advanced.
        """
        with self.graph.lock, self.graph.operational() as conn:
            self._adopt(conn, mission_id, state, at or utc_now())

    @staticmethod
    def _adopt(conn, mission_id: str, state: str, at: str) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO mission_workflow"
            "(mission_id, state, version, updated_at) VALUES(?,?,0,?)",
            (mission_id, state, at),
        )

    # -- reads -------------------------------------------------------------
    def current(self, mission_id: str) -> Tuple[str, int]:
        """The authoritative (state, version) pair. Raises if unknown."""
        with self.graph.lock:
            return self._authority(self.graph.operational(), mission_id)

    def cursor(self, mission_id: str) -> WorkflowCursor:
        state, version = self.current(mission_id)
        return WorkflowCursor(mission_id, state, version)

    @staticmethod
    def _authority(conn, mission_id: str) -> Tuple[str, int]:
        row = conn.execute(
            "SELECT state, version FROM mission_workflow WHERE mission_id=?",
            (mission_id,),
        ).fetchone()
        if row is not None:
            return str(row["state"]), int(row["version"])
        # Lazy adoption path: the projection exists but authority does not yet.
        projected = conn.execute(
            "SELECT state FROM missions WHERE mission_id=?", (mission_id,)
        ).fetchone()
        if projected is None:
            raise WorkflowError("workflow.unknown_mission", mission_id)
        return str(projected["state"]), 0

    # -- the reduce --------------------------------------------------------
    def apply(self, request: _WorkflowInput) -> WorkflowResult:
        """Validate, then commit the whole transition or none of it."""
        self._validate(request)
        with self.graph.transaction() as tx:
            return self.apply_in_transaction(tx, request)

    def apply_in_transaction(self, tx, request: _WorkflowInput) -> WorkflowResult:
        """Share an existing write transaction with bound approval facts."""
        self._validate(request)
        at = utc_now()
        prior_state, prior_version = self._authority(
            tx.connection, request.mission_id)
        if int(request.expected_version) != prior_version:
            raise WorkflowError("workflow.stale_version", {
                "mission": request.mission_id,
                "expected": int(request.expected_version),
                "actual": prior_version, "trigger": request.trigger,
            })
        # The canonical machine decides legality; this module only enforces
        # it. Its TransitionError codes are part of the reducer's contract.
        T.check_transition(prior_state, request.to_state, request.trigger)

        version = prior_version + 1
        effects = effect_intents(
            prior_state, request.to_state, trigger=request.trigger)
        event = tx.put_node(
            "Event",
            {
                "kind": TRANSITION_EVENT_KIND,
                "at": at,
                "mission": request.mission_id,
                "prior_state": prior_state,
                "state": request.to_state,
                "prior_version": prior_version,
                "version": version,
                "trigger": request.trigger,
                "input_kind": request.kind,
                "actor": request.actor,
                "blocked": request.blocked,
                "run_id": request.run_id,
                "effects": list(effects),
                "detail": dict(request.detail or {}),
            },
            {"creator": request.actor, "mission": request.mission_id},
        )
        # The causal relationship, not just the record: the mission
        # produced this transition.
        tx.put_edge(request.mission_id, event.id, "produced")

        tx.execute(
            "INSERT OR REPLACE INTO mission_workflow"
            "(mission_id, state, version, trigger, input_kind, effects,"
            " event_id, updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (request.mission_id, request.to_state, version, request.trigger,
             request.kind, ",".join(effects), event.id, at),
        )
        # The read projection follows authority in the same transaction, so
        # a reader can never see the two disagree.
        if request.run_id is not None:
            tx.execute(
                "UPDATE missions SET state=?, run_id=?, blocked_reason=?,"
                " updated_at=? WHERE mission_id=?",
                (request.to_state, request.run_id, request.blocked, at,
                 request.mission_id),
            )
        else:
            tx.execute(
                "UPDATE missions SET state=?, blocked_reason=?, updated_at=?"
                " WHERE mission_id=?",
                (request.to_state, request.blocked, at, request.mission_id),
            )
        for ordinal, effect in enumerate(effects):
            tx.execute(
                "INSERT INTO workflow_effect_outbox"
                "(effect_id,transition_event_id,mission_id,workflow_version,"
                " ordinal,effect,created_at) VALUES(?,?,?,?,?,?,?)",
                (
                    f"{event.id}:{ordinal}", event.id, request.mission_id,
                    version, ordinal, effect, at,
                ),
            )
        return WorkflowResult(
            mission_id=request.mission_id,
            prior_state=prior_state, state=request.to_state,
            prior_version=prior_version, version=version,
            trigger=request.trigger, input_kind=request.kind,
            event_id=event.id, effects=effects,
            blocked=request.blocked, run_id=request.run_id, at=at,
        )

    @staticmethod
    def _validate(request: _WorkflowInput) -> None:
        if not isinstance(request, (WorkflowCommand, ObservedEvent)):
            raise WorkflowError(
                "workflow.invalid_input", type(request).__name__)
        if not request.mission_id or not isinstance(request.mission_id, str):
            raise WorkflowError("workflow.invalid_input", "mission_id required")
        if request.to_state not in T.STATES:
            raise T.TransitionError(
                "transition.unknown_state", f"new {request.to_state!r}")
        if request.trigger not in T.TRIGGERS:
            raise WorkflowError("workflow.unknown_trigger", request.trigger)
        if trigger_kind(request.trigger) != request.kind:
            # A command arriving as an observation (or the reverse) is a
            # miswiring, not a state problem: refuse it before touching truth.
            raise WorkflowError("workflow.trigger_kind_mismatch", {
                "trigger": request.trigger, "supplied": request.kind,
                "expected": trigger_kind(request.trigger),
            })
        # Every input — command or observation — compare-and-swaps against a
        # revision it actually observed. Mandatory, not merely typed: bool is
        # an int subclass in Python and must not sneak through as a version.
        if (request.expected_version is None
                or isinstance(request.expected_version, bool)
                or not isinstance(request.expected_version, int)):
            raise WorkflowError(
                "workflow.invalid_input",
                f"{type(request).__name__}.expected_version must be an int")


def transition_events(graph: Graph, mission_id: str) -> list[dict]:
    """Every causal transition Event for a mission, oldest first.

    The inspectable history the success criteria ask for: what changed, from
    what, by which trigger, at which version, and what it implied.
    """
    events = [
        node.payload for _, node in graph.neighbors(
            mission_id, edge_type="produced", direction="out")
        if node.type == "Event"
        and node.payload.get("kind") == TRANSITION_EVENT_KIND
    ]
    return sorted(events, key=lambda payload: int(payload.get("version") or 0))
