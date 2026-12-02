"""The transactional workflow reducer — AOSV1-027.

Four things have to be true, and each has its own class below:

  * EXHAUSTIVE — every row of the canonical AOSV1-026 table is applicable
    through exactly one correctly classified input, and the table and the
    reducer's command/observation split cannot drift apart silently.
  * ATOMIC — the mission row, journal entry, causal Event, edge and effect
    intents commit together or not at all, including under injected failure.
  * CAS — a caller that acts from a stale version loses, with a stable
    error and no side effects, including the ABA case.
  * CAUSAL — every commit leaves one inspectable Event saying what changed,
    from what, by which trigger, at which version, and what it implied.

Every reducer test runs the native reducer on a disposable PostgreSQL project.
"""

from __future__ import annotations

import ast
from collections import deque
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import approval_binding
from agentos import transitions as tr
from agentos import workflow as wf
from agentos.admission import AdmissionAssessment
from agentos.bundles import EXECUTOR_DECISION_LEDGER_SCHEMA
from agentos.mission import mission_digest
from agentos.workflow import (
    ObservedEvent, WorkflowCommand, WorkflowCursor, WorkflowError,
)
from tests.factories import NativeGraphCase


class InjectedFailure(RuntimeError):
    """A write failure the atomicity tests inject inside a transition."""


def _paths_from_spec_ready() -> dict[str, tuple]:
    """The shortest legal walk from SPEC_READY to every state.

    Each step uses the alphabetically first trigger of its table row, so the
    walk is deterministic.
    """
    paths: dict[str, tuple] = {tr.SPEC_READY: ()}
    queue = deque([tr.SPEC_READY])
    while queue:
        prior = queue.popleft()
        for (source, target), triggers in sorted(tr.TRANSITIONS.items()):
            if source == prior and target not in paths:
                paths[target] = paths[prior] + ((target, sorted(triggers)[0]),)
                queue.append(target)
    return paths


class ReducerFixture(NativeGraphCase):
    """The native reducer on a disposable PostgreSQL project.

    A native mission starts at SPEC_READY, version 0. `staged` walks it to
    its starting state through real transitions, so versions and history in
    assertions count from that starting point (`self.start`, `history`).
    """

    PATHS = _paths_from_spec_ready()

    def setUp(self) -> None:
        super().setUp()
        from agentos.storage.workflow import PostgresWorkflowReducer

        self.reducer = PostgresWorkflowReducer(self.graph)
        self.start: dict[str, int] = {}
        self._start_history: dict[str, int] = {}
        self._staged = 0

    # -- helpers -----------------------------------------------------------
    def staged(self, state: str = tr.SPEC_READY, *, goal: str = "do it") -> str:
        """A native Mission walked to `state` through legal transitions."""
        self._staged += 1
        mission_id = self.mission(
            f"reducer-{self._staged}", goal=goal,
            payload={"engine": "stub", "repository": {}}).id
        for to_state, trigger in self.PATHS[state]:
            self.reducer.apply(self.input_for(mission_id, to_state, trigger))
        self.start[mission_id] = self.reducer.current(mission_id)[1]
        self._start_history[mission_id] = len(
            wf.transition_events(self.graph, mission_id))
        return mission_id

    def current(self, mission_id: str) -> tuple:
        """(state, version) with the version counted from the start."""
        state, version = self.reducer.current(mission_id)
        return state, version - self.start[mission_id]

    def history(self, mission_id: str) -> list[dict]:
        """Transition Events recorded after the mission's starting point."""
        return wf.transition_events(self.graph, mission_id)[
            self._start_history[mission_id]:]

    def input_for(self, mission_id: str, to_state: str, trigger: str, **kw):
        """Build the CORRECTLY classified input for a trigger.

        Every reducer input requires `expected_version`; callers that don't
        care about CAS semantics get the mission's real current version so
        the input is valid without asserting anything about staleness.
        """
        cls = (WorkflowCommand if trigger in wf.COMMAND_TRIGGERS
               else ObservedEvent)
        if "expected_version" not in kw:
            kw["expected_version"] = self.reducer.current(mission_id)[1]
        return cls(mission_id=mission_id, to_state=to_state, trigger=trigger,
                   **kw)

    def run_id(self) -> str:
        """A Run node a transition may bind; native refuses unknown runs."""
        return self.graph.put_node(
            "Run", {"engine": "stub", "run_dir": "", "allocation": {}},
            {"creator": "oracle"}).id

    def _rows(self, sql: str, params: tuple) -> list[dict]:
        with self.database.read_snapshot(self.scope) as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def mission_row(self, mission_id: str) -> dict | None:
        """The native mission row: authority and read projection in one."""
        rows = self._rows(
            "SELECT state,version,run_id,blocked_reason,source_position,updated_at "
            "FROM missions WHERE workspace_id=%s AND id=%s",
            (self.scope.workspace, mission_id))
        return rows[0] if rows else None

    def journal(self, mission_id: str) -> list[dict]:
        rows = self._rows(
            "SELECT version,kind,body FROM journal WHERE workspace_id=%s "
            "AND stream=%s ORDER BY version",
            (self.scope.workspace, f"mission:{mission_id}"))
        return [{"version": row["version"], "kind": row["kind"],
                 "payload": json.loads(bytes(row["body"]))["payload"]}
                for row in rows]

    def effect_rows(self, mission_id: str) -> list[dict]:
        return self._rows(
            "SELECT source_position,ordinal,effect,state FROM effects "
            "WHERE workspace_id=%s AND mission_id=%s "
            "ORDER BY source_position,ordinal",
            (self.scope.workspace, mission_id))

    def snapshot(self, mission_id: str) -> dict:
        """Everything a transition is allowed to touch, for equality checks."""
        counts = self._rows(
            "SELECT (SELECT count(*) FROM graph_nodes WHERE workspace_id=%s) AS nodes,"
            " (SELECT count(*) FROM graph_edges WHERE workspace_id=%s) AS edges",
            (self.scope.workspace, self.scope.workspace))[0]
        return {
            "mission": self.mission_row(mission_id),
            "journal": self.journal(mission_id),
            "effects": self.effect_rows(mission_id),
            "events": wf.transition_events(self.graph, mission_id),
            "nodes": counts["nodes"],
            "edges": counts["edges"],
            # The integrity report minus the moment it was verified.
            "chain": {key: value for key, value in self.graph.verify_integrity().items()
                      if key != "verified_at"},
        }


class ClassificationTest(unittest.TestCase):
    """The command/observation split must partition the trigger vocabulary."""

    def test_the_split_is_total_and_disjoint(self) -> None:
        gaps = wf.classification_gaps()
        self.assertEqual(gaps["unclassified"], [],
                         "canonical triggers with no reducer classification")
        self.assertEqual(gaps["overlapping"], [],
                         "triggers claimed as both a command and an observation")
        self.assertEqual(gaps["unknown"], [],
                         "classified triggers that are not in the table")

    def test_trigger_kind_round_trips(self) -> None:
        for trigger in sorted(tr.TRIGGERS):
            kind = wf.trigger_kind(trigger)
            self.assertIn(kind, (wf.COMMAND, wf.OBSERVATION))
            expected = (wf.COMMAND if trigger in wf.COMMAND_TRIGGERS
                        else wf.OBSERVATION)
            self.assertEqual(kind, expected, trigger)

    def test_unknown_trigger_has_a_stable_code(self) -> None:
        with self.assertRaises(WorkflowError) as ctx:
            wf.trigger_kind("teleport")
        self.assertEqual(ctx.exception.code, "workflow.unknown_trigger")

    def test_operator_verbs_are_commands_and_pipeline_facts_are_not(self) -> None:
        # The split is not arbitrary: these are the verbs a human or the API
        # issues, and nothing the machinery merely notices belongs among them.
        self.assertEqual(wf.COMMAND_TRIGGERS, frozenset({
            "approve", "amendment_approved", "amendment_rejected",
            "retry_run", "retry_pipeline", "cancel"}))
        for observed in ("launch", "provider_failed", "delivered",
                         "delivery_closed", "merge_finalized",
                         "supervisor_lost", "verify_begin", "no_changes",
                         "already_satisfied"):
            self.assertEqual(wf.trigger_kind(observed), wf.OBSERVATION)


class TableCoverageTest(ReducerFixture):
    """Every row of the canonical table, applied for real."""

    def test_every_row_and_trigger_is_applicable_through_the_reducer(self) -> None:
        applied = set()
        for (prior, to_state), triggers in sorted(tr.TRANSITIONS.items()):
            for trigger in sorted(triggers):
                with self.subTest(prior=prior, to=to_state, trigger=trigger):
                    mission_id = self.staged(prior)
                    start = self.start[mission_id]
                    result = self.reducer.apply(
                        self.input_for(mission_id, to_state, trigger))

                    self.assertEqual(result.prior_state, prior)
                    self.assertEqual(result.state, to_state)
                    self.assertEqual(result.trigger, trigger)
                    self.assertEqual(result.input_kind,
                                     wf.trigger_kind(trigger))
                    # exactly once
                    self.assertEqual(result.prior_version, start)
                    self.assertEqual(result.version, start + 1)
                    # exactly one causal Event
                    events = self.history(mission_id)
                    self.assertEqual(len(events), 1)
                    self.assertEqual(events[0]["prior_state"], prior)
                    self.assertEqual(events[0]["state"], to_state)
                    self.assertEqual(events[0]["trigger"], trigger)
                    applied.add((prior, to_state, trigger))

        expected = {(a, b, t) for (a, b), ts in tr.TRANSITIONS.items()
                    for t in ts}
        self.assertEqual(applied, expected)

    def test_adding_a_table_row_without_reducer_coverage_would_fail(self) -> None:
        # The guard behind the exhaustive test above: an edge or trigger added
        # to the table with no classification is caught, not silently ignored.
        with mock.patch.object(
            tr, "TRIGGERS", frozenset(tr.TRIGGERS | {"teleport"})
        ):
            self.assertEqual(wf.classification_gaps()["unclassified"],
                             ["teleport"])

    def test_wrong_input_kind_is_refused_for_every_trigger(self) -> None:
        for (prior, to_state), triggers in sorted(tr.TRANSITIONS.items()):
            for trigger in sorted(triggers):
                with self.subTest(prior=prior, to=to_state, trigger=trigger):
                    mission_id = self.staged(prior)
                    # deliberately the WRONG class for this trigger
                    wrong = (ObservedEvent if trigger in wf.COMMAND_TRIGGERS
                             else WorkflowCommand)
                    before = self.snapshot(mission_id)
                    with self.assertRaises(WorkflowError) as ctx:
                        self.reducer.apply(wrong(
                            mission_id=mission_id, to_state=to_state,
                            trigger=trigger))
                    self.assertEqual(ctx.exception.code,
                                     "workflow.trigger_kind_mismatch")
                    self.assertEqual(self.snapshot(mission_id), before)


class ApprovalTransactionTest(ReducerFixture):
    def test_answer_receipt_and_transition_rollback_together(self):
        from agentos.approval_persistence import commit
        from agentos.storage.graph import GraphStore

        mission_id = self.staged(tr.SPEC_READY)
        decision = self.graph.put_node("Decision", {"mission": mission_id}, {"creator": "fixture"})
        request = self.input_for(mission_id, tr.APPROVED, "approve")
        before = self.snapshot(mission_id)
        original = GraphStore.apply_workflow

        def fail_after_transition(tx, command):
            original(tx, command)
            raise RuntimeError("fixture commit failure")

        def approve():
            return commit(self.graph, request, answer_payload={"choice": "approve", "digest": "fixture"},
                          provenance={"creator": "fixture"}, decision_id=decision.id,
                          receipt_payload={"actor": "fixture", "effect": "automatic_mission_approval"})

        with mock.patch.object(GraphStore, "apply_workflow", fail_after_transition):
            with self.assertRaisesRegex(RuntimeError, "fixture commit failure"):
                approve()
        self.assertEqual(self.snapshot(mission_id), before)
        self.assertEqual(self.current(mission_id), (tr.SPEC_READY, 0))
        self.assertEqual(self.graph.neighbors(decision.id, edge_type="answers", direction="in"), [])
        self.assertEqual(self.effect_rows(mission_id), [])
        answer, result = approve()
        self.assertEqual(result.state, tr.APPROVED)
        self.assertEqual(self.graph.neighbors(decision.id, edge_type="answers", direction="in")[0][1].id, answer.id)
        before = self.snapshot(mission_id)
        with self.assertRaises(WorkflowError):
            approve()
        self.assertEqual(self.snapshot(mission_id), before)


class IllegalTransitionTest(ReducerFixture):
    """Illegal inputs change nothing and say why in a stable code."""

    def test_illegal_pair_is_refused(self) -> None:
        mission_id = self.staged(tr.SPEC_READY)
        before = self.snapshot(mission_id)
        with self.assertRaises(tr.TransitionError) as ctx:
            self.reducer.apply(self.input_for(mission_id, tr.RUNNING, "launch"))
        self.assertEqual(ctx.exception.code, "transition.illegal_pair")
        self.assertEqual(self.snapshot(mission_id), before)

    def test_wrong_trigger_for_a_legal_pair_is_refused(self) -> None:
        mission_id = self.staged(tr.SPEC_READY)
        before = self.snapshot(mission_id)
        with self.assertRaises(tr.TransitionError) as ctx:
            # SPEC_READY -> APPROVED is legal, but only by `approve`
            self.reducer.apply(
                self.input_for(mission_id, tr.APPROVED, "retry_run"))
        self.assertEqual(ctx.exception.code, "transition.wrong_trigger")
        self.assertEqual(self.snapshot(mission_id), before)

    def test_delivery_closed_is_legal_only_from_draft_ready(self) -> None:
        draft = self.staged(tr.DRAFT_READY)
        result = self.reducer.apply(ObservedEvent(
            mission_id=draft, to_state=tr.CANCELLED,
            trigger="delivery_closed", expected_version=self.start[draft]))
        self.assertEqual(result.prior_state, tr.DRAFT_READY)
        self.assertEqual(result.state, tr.CANCELLED)

        reviewing = self.staged(tr.REVIEWING)
        before = self.snapshot(reviewing)
        with self.assertRaises(tr.TransitionError) as ctx:
            self.reducer.apply(ObservedEvent(
                mission_id=reviewing, to_state=tr.CANCELLED,
                trigger="delivery_closed", expected_version=self.start[reviewing]))
        self.assertEqual(ctx.exception.code, "transition.wrong_trigger")
        self.assertEqual(self.snapshot(reviewing), before)

    def test_every_final_state_is_terminal_through_the_reducer(self) -> None:
        for final_state in tr.FINAL_STATES:
            mission_id = self.staged(final_state)
            before = self.snapshot(mission_id)
            with self.subTest(final_state=final_state):
                with self.assertRaises(tr.TransitionError) as ctx:
                    self.reducer.apply(
                        self.input_for(mission_id, tr.APPROVED, "retry_run"))
                self.assertEqual(ctx.exception.code, "transition.from_final")
                self.assertEqual(self.snapshot(mission_id), before)

    def test_merge_finalized_reaches_the_new_terminal_from_delivery_states(self) -> None:
        for prior in (tr.DRAFT_READY, tr.WAITING):
            mission_id = self.staged(prior)
            result = self.reducer.apply(ObservedEvent(
                mission_id=mission_id, to_state=tr.MERGED,
                trigger="merge_finalized", expected_version=self.start[mission_id]))
            with self.subTest(prior=prior):
                self.assertEqual(result.prior_state, prior)
                self.assertEqual(result.state, tr.MERGED)
                self.assertEqual(result.input_kind, wf.OBSERVATION)

    def test_already_satisfied_reaches_the_new_terminal_from_verifying(self) -> None:
        mission_id = self.staged(tr.VERIFYING)
        result = self.reducer.apply(ObservedEvent(
            mission_id=mission_id, to_state=tr.ALREADY_SATISFIED,
            trigger="already_satisfied", expected_version=self.start[mission_id]))
        self.assertEqual(result.prior_state, tr.VERIFYING)
        self.assertEqual(result.state, tr.ALREADY_SATISFIED)
        self.assertEqual(result.input_kind, wf.OBSERVATION)
        # tolerated, not required: no notify/memory effect fires for it yet
        # (see the comment on _NOTIFY_STATES in workflow.py); it does imply
        # retiring the origin idea (see _RETIRE_ORIGIN_STATES)
        self.assertEqual(
            result.effects,
            (wf.EFFECT_DISPATCH_QUEUED, wf.EFFECT_RETIRE_ORIGIN_IDEA))

    def test_current_merge_close_out_still_records_cancelled(self) -> None:
        mission_id = self.staged(tr.DRAFT_READY)
        result = self.reducer.apply(ObservedEvent(
            mission_id=mission_id, to_state=tr.CANCELLED,
            trigger="merge_finalized", expected_version=self.start[mission_id]))

        self.assertEqual(result.state, tr.CANCELLED)
        self.assertEqual(self.current(mission_id), (tr.CANCELLED, 1))

    def test_unknown_mission_is_refused(self) -> None:
        from agentos.storage.database import StorageError

        # The native store names an unknown mission with its own stable code.
        with self.assertRaises(StorageError) as ctx:
            self.reducer.apply(WorkflowCommand(
                mission_id="01NOSUCHMISSION", to_state=tr.APPROVED,
                trigger="approve", expected_version=0))
        self.assertEqual(str(ctx.exception), "storage.mission_unavailable")

    def test_unknown_trigger_and_unknown_state_are_refused(self) -> None:
        mission_id = self.staged(tr.SPEC_READY)
        before = self.snapshot(mission_id)
        with self.assertRaises(WorkflowError) as ctx:
            self.reducer.apply(ObservedEvent(
                mission_id=mission_id, to_state=tr.APPROVED, trigger="teleport"))
        self.assertEqual(ctx.exception.code, "workflow.unknown_trigger")
        with self.assertRaises(tr.TransitionError) as ctx2:
            self.reducer.apply(WorkflowCommand(
                mission_id=mission_id, to_state="ASCENDED", trigger="approve"))
        self.assertEqual(ctx2.exception.code, "transition.unknown_state")
        self.assertEqual(self.snapshot(mission_id), before)

    def test_malformed_inputs_are_refused_before_anything_is_read(self) -> None:
        mission_id = self.staged(tr.SPEC_READY)
        before = self.snapshot(mission_id)
        with self.assertRaises(WorkflowError) as ctx:
            self.reducer.apply(WorkflowCommand(
                mission_id="", to_state=tr.APPROVED, trigger="approve"))
        self.assertEqual(ctx.exception.code, "workflow.invalid_input")
        with self.assertRaises(WorkflowError) as ctx2:
            self.reducer.apply(WorkflowCommand(
                mission_id=mission_id, to_state=tr.APPROVED, trigger="approve",
                expected_version="3"))
        self.assertEqual(ctx2.exception.code, "workflow.invalid_input")
        with self.assertRaises(WorkflowError) as ctx3:
            self.reducer.apply("APPROVED")  # not an input at all
        self.assertEqual(ctx3.exception.code, "workflow.invalid_input")
        self.assertEqual(self.snapshot(mission_id), before)


class VersionAndCausalityTest(ReducerFixture):
    """Versions advance exactly once; every commit leaves one causal record."""

    def test_version_advances_once_per_transition_along_a_real_lifecycle(self) -> None:
        mission_id = self.staged(tr.SPEC_READY)
        lifecycle = [
            (tr.APPROVED, "approve"),
            (tr.RUNNING, "launch"),
            (tr.VERIFYING, "verify_begin"),
            (tr.REVIEWING, "review_begin"),
            (tr.DRAFT_READY, "delivered"),
        ]
        for index, (state, trigger) in enumerate(lifecycle, start=1):
            result = self.reducer.apply(
                self.input_for(mission_id, state, trigger))
            self.assertEqual(result.version, index)
            self.assertEqual(result.prior_version, index - 1)
            self.assertEqual(self.current(mission_id), (state, index))

        events = self.history(mission_id)
        self.assertEqual([e["version"] for e in events], [1, 2, 3, 4, 5])
        self.assertEqual([e["trigger"] for e in events],
                         [t for _, t in lifecycle])
        # the causal chain is continuous: each event's prior is the last state
        prior = tr.SPEC_READY
        for event in events:
            self.assertEqual(event["prior_state"], prior)
            prior = event["state"]

    def test_the_event_identifies_everything_the_criteria_require(self) -> None:
        mission_id = self.staged(tr.RUNNING)
        start = self.start[mission_id]
        run_id = self.run_id()
        result = self.reducer.apply(self.input_for(
            mission_id, tr.FAILED, "provider_failed",
            blocked="run.failed", run_id=run_id, actor="agentos",
            detail={"exit_code": 9}))

        event = self.graph.require(result.event_id)
        self.assertEqual(event.type, "Event")
        payload = event.payload
        self.assertEqual(payload["kind"], wf.TRANSITION_EVENT_KIND)
        self.assertEqual(payload["mission"], mission_id)
        self.assertEqual(payload["prior_state"], tr.RUNNING)
        self.assertEqual(payload["state"], tr.FAILED)
        self.assertEqual(payload["prior_version"], start)
        self.assertEqual(payload["version"], start + 1)
        self.assertEqual(payload["trigger"], "provider_failed")
        self.assertEqual(payload["input_kind"], wf.OBSERVATION)
        self.assertEqual(payload["actor"], "agentos")
        self.assertEqual(payload["blocked"], "run.failed")
        self.assertEqual(payload["run_id"], run_id)
        self.assertEqual(payload["detail"], {"exit_code": 9})
        self.assertEqual(payload["effects"], list(result.effects))

        # the causal RELATIONSHIP, not just the record
        produced = [node.id for _, node in self.graph.neighbors(
            mission_id, edge_type="produced", direction="out")]
        self.assertIn(result.event_id, produced)

    def test_exactly_one_event_per_commit(self) -> None:
        mission_id = self.staged(tr.RUNNING)
        for _ in range(3):
            self.reducer.apply(
                self.input_for(mission_id, tr.RUNNING, "reconcile"))
        self.assertEqual(len(self.history(mission_id)), 3)

    def test_the_effect_state_sets_match_the_services_own(self) -> None:
        """The reducer decides WHICH effects fire; the service renders them.
        If those two drift, missions silently stop notifying."""
        from agentos.service import MissionService, _TERMINAL_NOTIFY

        self.assertEqual(wf._LEASE_HOLDING_STATES,
                         frozenset(MissionService._ACTIVE_STATES))
        self.assertEqual(wf._NOTIFY_STATES, _TERMINAL_NOTIFY)

    def test_effect_intents_are_pure_and_recorded(self) -> None:
        # settled from an active state frees the queue and notifies
        self.assertEqual(
            wf.effect_intents(tr.RUNNING, tr.FAILED),
            (wf.EFFECT_DISPATCH_QUEUED, wf.EFFECT_NOTIFY_TERMINAL,
             wf.EFFECT_FAILURE_MEMORY, wf.EFFECT_COOCCURRENCE_REBUILD))
        # re-entering the same terminal state is not a genuine entry
        self.assertEqual(
            wf.effect_intents(tr.FAILED, tr.FAILED),
            (wf.EFFECT_FAILURE_MEMORY,))
        # nothing settled, nothing to emit
        self.assertEqual(wf.effect_intents(tr.APPROVED, tr.RUNNING), ())
        # landing ALREADY_SATISFIED implies retiring the origin idea
        self.assertEqual(
            wf.effect_intents(tr.VERIFYING, tr.ALREADY_SATISFIED),
            (wf.EFFECT_DISPATCH_QUEUED, wf.EFFECT_RETIRE_ORIGIN_IDEA))
        # re-entry is not a genuine entry: never re-fires the retirement
        self.assertEqual(
            wf.effect_intents(tr.ALREADY_SATISFIED, tr.ALREADY_SATISFIED),
            ())
        for prior, state in ((tr.RUNNING, tr.FAILED), (tr.FAILED, tr.FAILED)):
            self.assertLessEqual(set(wf.effect_intents(prior, state)), wf.EFFECTS)

        mission_id = self.staged(tr.RUNNING)
        result = self.reducer.apply(
            self.input_for(mission_id, tr.FAILED, "provider_failed"))
        self.assertEqual(result.effects,
                         wf.effect_intents(tr.RUNNING, tr.FAILED))
        # The journal entry records the transition's trigger, kind, Event
        # and effects; one pending effect row exists per intent, in order.
        stored = self.journal(mission_id)[-1]
        self.assertEqual(stored["kind"], "mission.transitioned")
        self.assertEqual(stored["payload"]["effects"], list(result.effects))
        self.assertEqual(stored["payload"]["event_id"], result.event_id)
        self.assertEqual(stored["payload"]["trigger"], "provider_failed")
        self.assertEqual(stored["payload"]["input_kind"], wf.OBSERVATION)
        rows = [row for row in self.effect_rows(mission_id)
                if row["source_position"] == self.mission_row(mission_id)["source_position"]]
        self.assertEqual([(row["ordinal"], row["effect"], row["state"]) for row in rows],
                         [(ordinal, effect, "pending")
                          for ordinal, effect in enumerate(result.effects)])

    def test_delivery_closed_records_observation_and_closeout_effects(self) -> None:
        mission_id = self.staged(tr.DRAFT_READY)
        result = self.reducer.apply(ObservedEvent(
            mission_id=mission_id, to_state=tr.CANCELLED,
            trigger="delivery_closed", expected_version=self.start[mission_id],
            detail={"close_out": "delivery_closed"}))

        self.assertEqual(result.input_kind, wf.OBSERVATION)
        self.assertEqual(
            result.effects, (wf.EFFECT_COOCCURRENCE_REBUILD,))
        event = self.graph.require(result.event_id)
        self.assertEqual(event.payload["trigger"], "delivery_closed")
        self.assertEqual(event.payload["input_kind"], wf.OBSERVATION)
        self.assertEqual(
            event.payload["effects"], [wf.EFFECT_COOCCURRENCE_REBUILD])
        self.assertEqual(
            event.payload["detail"], {"close_out": "delivery_closed"})


class StaleInputTest(ReducerFixture):
    """A caller that acts from truth it no longer holds loses, and writes
    nothing."""

    def test_a_stale_version_is_refused(self) -> None:
        mission_id = self.staged(tr.RUNNING)
        stale_version = self.reducer.current(mission_id)[1]
        self.reducer.apply(self.input_for(mission_id, tr.CANCELLED, "cancel"))
        self.assertEqual(self.current(mission_id), (tr.CANCELLED, 1))
        before = self.snapshot(mission_id)

        with self.assertRaises(WorkflowError) as ctx:
            self.reducer.apply(self.input_for(
                mission_id, tr.VERIFYING, "verify_begin",
                expected_version=stale_version))
        self.assertEqual(ctx.exception.code, "workflow.stale_version")
        self.assertEqual(self.snapshot(mission_id), before)

    def test_stale_version_is_refused_even_at_the_same_state_name(self) -> None:
        """The ABA case: the mission returned to RUNNING, but a poller holding
        the OLD version is still stale — the name matching proves nothing."""
        mission_id = self.staged(tr.RUNNING)
        # a poller reads RUNNING at the starting version ...
        stale = self.reducer.cursor(mission_id)
        self.assertEqual(stale.state, tr.RUNNING)
        # ... the mission goes away and comes back to the SAME name
        self.reducer.apply(self.input_for(mission_id, tr.FAILED, "provider_failed"))
        self.reducer.apply(self.input_for(mission_id, tr.APPROVED, "retry_run"))
        self.reducer.apply(self.input_for(mission_id, tr.RUNNING, "launch"))
        self.assertEqual(self.current(mission_id), (tr.RUNNING, 3))
        before = self.snapshot(mission_id)

        with self.assertRaises(WorkflowError) as ctx:
            self.reducer.apply(self.input_for(
                mission_id, tr.VERIFYING, "verify_begin",
                expected_version=stale.version))
        self.assertEqual(ctx.exception.code, "workflow.stale_version")
        self.assertEqual(self.snapshot(mission_id), before)

    def test_a_current_cursor_still_wins(self) -> None:
        mission_id = self.staged(tr.RUNNING)
        cursor = self.reducer.cursor(mission_id)
        self.assertIsInstance(cursor, WorkflowCursor)
        result = self.reducer.apply(self.input_for(
            mission_id, tr.VERIFYING, "verify_begin",
            expected_version=cursor.version))
        cursor.observe(result)
        self.assertEqual((cursor.state, cursor.version - self.start[mission_id]),
                         (tr.VERIFYING, 1))
        # and the advanced cursor is immediately usable for the next step
        self.reducer.apply(self.input_for(
            mission_id, tr.REVIEWING, "review_begin",
            expected_version=cursor.version))

    def test_stale_codes_are_stable(self) -> None:
        self.assertEqual(wf.STALE_CODES, frozenset({"workflow.stale_version"}))


class NativeRaceFixture(NativeGraphCase):
    """Two genuinely separate connection pools to one native project.

    Side A is a workflow reducer on the case's own pool; side B is a second
    pool with its own reducer and, where a test needs one, its own service.
    Versions in assertions count from the mission's starting point.
    """

    def setUp(self) -> None:
        super().setUp()
        from agentos.storage.database import Database
        from agentos.storage.project_graph import ProjectGraph
        from agentos.storage.workflow import PostgresWorkflowReducer

        self.reducer_a = PostgresWorkflowReducer(self.graph)
        database = Database(self.runtime_dsn)
        self.addCleanup(database.close)
        self.graph_b = ProjectGraph(database, self.scope, self.project)
        self.reducer_b = PostgresWorkflowReducer(self.graph_b)

    def start_at(self, mission_id: str, *steps, run_id: str | None = None) -> None:
        """Walk the mission to its starting state through real transitions."""
        self.mission_id = mission_id
        self.advance(mission_id, *steps, run_id=run_id)
        self.start = self.reducer_a.current(mission_id)[1]
        self.start_history = len(wf.transition_events(self.graph, mission_id))

    def service_b(self):
        """A MissionService on side B's pool."""
        from agentos.storage.blobs import BlobStore
        from agentos.storage.service import PostgresServicePersistence
        from tests.factories import make_service

        persistence = PostgresServicePersistence(
            self.graph_b, blobs=BlobStore(self.root / "blobs"),
            host=self.identities.host(self.scope.workspace, "native graph fixture"),
            notification_channels=[])
        self.addCleanup(persistence.notifier.close)
        return make_service(self.graph_b, self.root / "state", persistence=persistence)

    def _state(self, graph) -> tuple:
        row = graph.mission_rows(mission_id=self.mission_id)[0]
        return row["state"], int(row["workflow_version"]) - self.start

    def _cancel_on_the_other_connection(self) -> None:
        self.reducer_a.apply(WorkflowCommand(
            mission_id=self.mission_id, to_state=tr.CANCELLED, trigger="cancel",
            expected_version=self.reducer_a.cursor(self.mission_id).version))

    def _triggers(self) -> list[str]:
        return [event["trigger"] for event in wf.transition_events(
            self.graph, self.mission_id)[self.start_history:]]


class TwoConnectionRaceTest(NativeRaceFixture):
    """Two independent connections, one observed version, one winner.

    This is deterministic, not timing-dependent: both sides capture the same
    cursor before either commits, then they act in a fixed order.
    """

    def setUp(self) -> None:
        super().setUp()
        mission = self.mission("race", goal="race",
                               payload={"engine": "stub", "repository": {}})
        self.start_at(mission.id, (tr.APPROVED, "approve"), (tr.RUNNING, "launch"))

    def test_a_stale_poll_cannot_overwrite_a_newer_cancellation(self) -> None:
        # Both sides observe the SAME workflow version.
        poller = self.reducer_b.cursor(self.mission_id)
        operator = self.reducer_a.cursor(self.mission_id)
        self.assertEqual(poller.version, operator.version)

        # The operator's cancellation commits first.
        winner = self.reducer_a.apply(WorkflowCommand(
            mission_id=self.mission_id, to_state=tr.CANCELLED, trigger="cancel",
            expected_version=operator.version))
        self.assertEqual(winner.state, tr.CANCELLED)

        # The poll, still holding the pre-cancellation version, loses.
        with self.assertRaises(WorkflowError) as ctx:
            self.reducer_b.apply(ObservedEvent(
                mission_id=self.mission_id, to_state=tr.VERIFYING,
                trigger="verify_begin", expected_version=poller.version))
        self.assertIn(ctx.exception.code, wf.STALE_CODES)

        # The winning state is untouched, read through BOTH connections.
        for graph in (self.graph, self.graph_b):
            self.assertEqual(self._state(graph), (tr.CANCELLED, 1))
        # exactly one causal record: the loser appended nothing
        self.assertEqual(self._triggers(), ["cancel"])

    def test_the_loser_emits_no_post_commit_effects(self) -> None:
        """A rejected transition must not notify, dispatch, or schedule."""
        service = self.service_b()
        stale = service._cursor(self.mission_id)

        # The winner commits on the other connection.
        self._cancel_on_the_other_connection()

        with mock.patch.object(service, "_run_effects") as effects, \
                mock.patch.object(service, "dispatch_queued") as dispatch, \
                mock.patch.object(service, "_notify_terminal") as notify, \
                mock.patch("agentos.service.schedule_rebuild") as rebuild:
            with self.assertRaises(WorkflowError) as ctx:
                service._observe(self.mission_id, tr.FAILED,
                                 trigger="provider_failed", cursor=stale)
        self.assertIn(ctx.exception.code, wf.STALE_CODES)
        effects.assert_not_called()
        dispatch.assert_not_called()
        notify.assert_not_called()
        rebuild.assert_not_called()
        self.assertEqual(self._state(self.graph_b), (tr.CANCELLED, 1))
        self.assertEqual(self._triggers(), ["cancel"])

    def test_a_stale_poll_is_a_no_op_rather_than_an_error(self) -> None:
        """The driver polls every RUNNING mission in one pass. A mission that
        moved on under a poll must not abort that pass."""
        service = self.service_b()
        called = []

        def lose_the_race(row):
            # The poll entered on a RUNNING mission; a cancellation lands on
            # the other connection while the poll is still deciding.
            called.append(row["state"])
            self._cancel_on_the_other_connection()
            service._observe(self.mission_id, tr.VERIFYING,
                             trigger="verify_begin",
                             cursor=service._cursor_for(self.mission_id, row))

        with mock.patch.object(service, "_poll_running",
                               side_effect=lose_the_race):
            view = service.poll(mission_id=self.mission_id)

        self.assertEqual(called, [tr.RUNNING])  # the poll really ran
        self.assertEqual(view["state"], tr.CANCELLED)
        self.assertEqual(self._state(self.graph_b), (tr.CANCELLED, 1))

    def test_a_stale_prior_lifecycle_attempt_cannot_resurrect_running(self) -> None:
        """A retry that already lost its race does not get a second chance."""
        attempt = self.reducer_b.cursor(self.mission_id)
        self.reducer_a.apply(ObservedEvent(
            mission_id=self.mission_id, to_state=tr.FAILED,
            trigger="provider_failed", expected_version=attempt.version,
            blocked="provider failed"))
        self.reducer_a.apply(WorkflowCommand(
            mission_id=self.mission_id, to_state=tr.APPROVED,
            trigger="retry_run",
            expected_version=self.reducer_a.cursor(self.mission_id).version))

        with self.assertRaises(WorkflowError) as ctx:
            self.reducer_b.apply(ObservedEvent(
                mission_id=self.mission_id, to_state=tr.RUNNING,
                trigger="reconcile", expected_version=attempt.version))
        self.assertIn(ctx.exception.code, wf.STALE_CODES)
        self.assertEqual(self._state(self.graph), (tr.APPROVED, 2))


class AtomicityTest(ReducerFixture):
    """A failure in any part rolls back all parts."""

    def test_a_late_write_failure_rolls_back_the_event_edge_and_journal(self) -> None:
        from agentos.storage.workflow import WorkflowStore

        original = WorkflowStore.apply_in_transaction

        class FailingWrite:
            """The real connection, except one late statement fails."""

            def __init__(self, conn, prefix):
                self._conn, self._prefix = conn, prefix

            def __getattr__(self, name):
                return getattr(self._conn, name)

            def execute(self, sql, *args, **kwargs):
                if str(sql).lstrip().upper().startswith(self._prefix):
                    raise InjectedFailure("disk I/O error")
                return self._conn.execute(sql, *args, **kwargs)

        # The mission row update and the effect intents are the LAST writes,
        # so by the time either fails the Event, its edge and the journal
        # entry are already written inside the transaction. All of it must go.
        for prefix in ("UPDATE MISSIONS", "INSERT INTO EFFECTS"):
            with self.subTest(failing=prefix):
                mission_id = self.staged(tr.RUNNING)
                before = self.snapshot(mission_id)

                def failing(conn, scope, project, request, prefix=prefix):
                    return original(FailingWrite(conn, prefix), scope, project, request)

                with mock.patch.object(WorkflowStore, "apply_in_transaction",
                                       staticmethod(failing)):
                    with self.assertRaises(InjectedFailure):
                        self.reducer.apply(
                            self.input_for(mission_id, tr.FAILED, "provider_failed"))

                # mission row, journal, effects, causal history, node count,
                # edge count and the append-only chain are exactly as they were
                self.assertEqual(self.snapshot(mission_id), before)
                self.assertTrue(self.graph.verify_integrity()["healthy"])

    def test_an_event_append_failure_leaves_no_state_change(self) -> None:
        from agentos.storage.graph import GraphStore

        mission_id = self.staged(tr.RUNNING)
        before = self.snapshot(mission_id)

        with mock.patch.object(GraphStore, "put_node",
                               side_effect=InjectedFailure("graph.chain_broken")):
            with self.assertRaises(InjectedFailure):
                self.reducer.apply(
                    self.input_for(mission_id, tr.FAILED, "provider_failed"))

        self.assertEqual(self.snapshot(mission_id), before)

    def test_an_edge_failure_rolls_back_the_event_node_too(self) -> None:
        from agentos.storage.graph import GraphStore

        mission_id = self.staged(tr.RUNNING)
        before = self.snapshot(mission_id)

        with mock.patch.object(GraphStore, "put_edge",
                               side_effect=InjectedFailure("graph.edge_endpoint_missing")):
            with self.assertRaises(InjectedFailure):
                self.reducer.apply(
                    self.input_for(mission_id, tr.FAILED, "provider_failed"))

        # The Event node the reducer had already appended is gone with it.
        self.assertEqual(self.snapshot(mission_id), before)
        self.assertTrue(self.graph.verify_integrity()["healthy"])

    def test_the_reducer_commits_all_writes_together(self) -> None:
        mission_id = self.staged(tr.RUNNING)
        run_id = self.run_id()
        result = self.reducer.apply(self.input_for(
            mission_id, tr.FAILED, "provider_failed", blocked="run.failed",
            run_id=run_id))

        row = self.mission_row(mission_id)
        self.assertEqual(row["state"], tr.FAILED)
        self.assertEqual(row["version"] - self.start[mission_id], 1)
        self.assertEqual(row["blocked_reason"], "run.failed")
        self.assertEqual(row["run_id"], run_id)
        entry = self.journal(mission_id)[-1]
        self.assertEqual((entry["kind"], entry["version"]),
                         ("mission.transitioned", row["version"]))
        self.assertEqual(
            [r["effect"] for r in self.effect_rows(mission_id)
             if r["source_position"] == row["source_position"]],
            list(result.effects))
        self.assertIsNotNone(self.graph.get(result.event_id))
        self.assertIn(result.event_id, [
            node.id for _, node in self.graph.neighbors(
                mission_id, edge_type="produced", direction="out")])


class AdoptionTest(ReducerFixture):
    """Re-adopting a recorded Mission never resets what it already holds."""

    def adopt(self, mission_id: str):
        with self.database.transaction(self.scope) as conn:
            return self.workflow.adopt_recorded(
                conn, self.scope, self.project, mission_id,
                conversation_id=None, decision_id=None)

    def test_adoption_is_idempotent_and_never_rewinds_a_version(self) -> None:
        mission_id = self.staged(tr.RUNNING)
        self.reducer.apply(
            self.input_for(mission_id, tr.VERIFYING, "verify_begin"))
        before = self.snapshot(mission_id)
        self.adopt(mission_id)
        self.adopt(mission_id)
        self.assertEqual(self.current(mission_id), (tr.VERIFYING, 1))
        self.assertEqual(self.snapshot(mission_id), before)

    def test_adoption_preserves_the_graph_chain(self) -> None:
        mission_id = self.staged(tr.RUNNING)
        self.adopt(mission_id)
        self.assertTrue(self.graph.verify_integrity()["healthy"])


class ServiceSeamTest(NativeGraphCase):
    """The service reaches the workflow store, and only the workflow store.

    Each mission is walked to its starting state through real transitions,
    so versions and history are counted from that starting point.
    """

    #: Workflow steps from SPEC_READY to each starting state.
    PATHS = {
        tr.SPEC_READY: (),
        tr.APPROVED: ((tr.APPROVED, "approve"),),
        tr.RUNNING: ((tr.APPROVED, "approve"), (tr.RUNNING, "launch")),
        tr.FAILED: ((tr.APPROVED, "approve"), (tr.RUNNING, "launch"),
                    (tr.FAILED, "provider_failed", "provider failed")),
        tr.CANCELLED: ((tr.CANCELLED, "cancel"),),
    }

    def setUp(self) -> None:
        super().setUp()
        self.service = self.make_service()
        self._missions = 0

    def _mission(self, state=tr.RUNNING, repository: dict | None = None) -> str:
        self._missions += 1
        node = self.mission(f"seam-{self._missions}", goal="seam", payload={
            "engine": "stub",
            "repository": repository if repository is not None else {}})
        self.advance(node.id, *self.PATHS[state])
        self.start_version = self.service._mission_row(node.id)["workflow_version"]
        self.start_history = len(wf.transition_events(self.graph, node.id))
        return node.id

    def _history(self, mission_id):
        return wf.transition_events(self.graph, mission_id)[self.start_history:]

    def test_mission_row_reports_authority_and_its_version(self) -> None:
        mission_id = self._mission(tr.RUNNING)
        row = self.service._mission_row(mission_id)
        self.assertEqual(row["state"], tr.RUNNING)
        base = self.start_version
        self.service._observe(mission_id, tr.VERIFYING, trigger="verify_begin")
        row = self.service._mission_row(mission_id)
        self.assertEqual(row["state"], tr.VERIFYING)
        self.assertEqual(row["workflow_version"], base + 1)

    def test_the_cursor_advances_across_a_multi_step_flow(self) -> None:
        mission_id = self._mission(tr.RUNNING)
        cursor = self.service._cursor(mission_id)
        base = self.start_version
        self.service._observe(mission_id, tr.VERIFYING, trigger="verify_begin",
                              cursor=cursor)
        self.assertEqual((cursor.state, cursor.version), (tr.VERIFYING, base + 1))
        # the SAME cursor keeps working — this is what lets a long flow
        # transition several times without going stale against itself
        self.service._observe(mission_id, tr.REVIEWING, trigger="review_begin",
                              cursor=cursor)
        self.assertEqual((cursor.state, cursor.version), (tr.REVIEWING, base + 2))

    def test_command_and_observe_refuse_each_others_triggers(self) -> None:
        mission_id = self._mission(tr.SPEC_READY)
        with self.assertRaises(WorkflowError) as ctx:
            self.service._observe(mission_id, tr.APPROVED, trigger="approve")
        self.assertEqual(ctx.exception.code, "workflow.trigger_kind_mismatch")
        with self.assertRaises(WorkflowError) as ctx2:
            self.service._command(mission_id, tr.APPROVED, trigger="admission")
        self.assertEqual(ctx2.exception.code, "workflow.trigger_kind_mismatch")
        self.assertEqual(
            self.service._mission_row(mission_id)["state"], tr.SPEC_READY)

    def test_effects_run_only_after_a_successful_commit(self) -> None:
        mission_id = self._mission(tr.RUNNING)
        with mock.patch.object(self.service, "_run_effects") as effects:
            with self.assertRaises(tr.TransitionError):
                # RUNNING -> DRAFT_READY is never legal
                self.service._observe(mission_id, tr.DRAFT_READY,
                                      trigger="delivered")
            effects.assert_not_called()
            self.service._observe(mission_id, tr.VERIFYING,
                                  trigger="verify_begin")
            effects.assert_called_once()

    def test_retrying_a_cancelled_mission_is_refused_by_the_machine(self) -> None:
        """Enforcement, not politeness.

        `retry_run` still admits CANCELLED in its own guard, but the
        transition it then attempts is refused: the canonical machine, not
        the guard, is the authority on finality. This is the exact call
        retry_run makes.
        """
        mission_id = self._mission(tr.CANCELLED)
        with self.assertRaises(tr.TransitionError) as ctx:
            self.service._command(mission_id, tr.APPROVED, trigger="retry_run",
                                  cursor=self.service._cursor(mission_id))
        self.assertEqual(ctx.exception.code, "transition.from_final")
        self.assertEqual(
            self.service._mission_row(mission_id)["state"], tr.CANCELLED)
        self.assertEqual(self._history(mission_id), [])

    def test_failed_delivery_retry_outcomes_are_precisely_admitted(self) -> None:
        """FAILED may re-enter only the outcomes the existing delivery path emits."""
        allowed = (
            (tr.DRAFT_READY, "delivered"),
            (tr.WAITING, "deliver_wait"),
            (tr.WAITING, "delivery_blocked"),
            (tr.RECOVERY_REQUIRED, "candidate_changed"),
            (tr.RECOVERY_REQUIRED, "delivery_failed"),
        )
        for destination, trigger in allowed:
            with self.subTest(destination=destination, trigger=trigger):
                mission_id = self._mission(tr.FAILED)
                self.service._observe(mission_id, destination, trigger=trigger)
                self.assertEqual(
                    self.service._mission_row(mission_id)["state"], destination)

    def test_a_failed_launch_lands_as_a_causal_launch_failed(self) -> None:
        """The launch machinery itself failing is a lifecycle fact.

        Allocation, argv construction, sandbox setup and spawn all sit between
        APPROVED and RUNNING. A failure in any of them must not leave the
        mission APPROVED for the dispatcher to retry forever.
        """
        from agentos.service import ServiceError

        mission_id = self._mission(
            tr.APPROVED,
            repository={"root": "/tmp/repo", "base_commit": "abc123"})
        # Native launch binds the Run to a registered host checkout first and
        # allocates through a launch-bound copy of the service.
        self.identities.bind_checkout(
            self.scope.workspace, self.service.registry.host, "/tmp/repo", self.project)
        self.service.engines = {"stub": mock.Mock(prompt_note="")}
        assessment = AdmissionAssessment(blocker=None, running_by_host={})
        # Launch consumes a bound approval Answer (approval_binding.require_launch);
        # without one the refusal comes before the allocation this test fails.
        digest = mission_digest(dict(self.graph.require(mission_id).payload))
        approval = SimpleNamespace(id="answer-1", payload={
            "choice": "approve", "digest": digest, "base_commit": "abc123",
            approval_binding.BINDING_FIELD: approval_binding.issue(digest)})
        with mock.patch.object(self.service, "_admission_assessment",
                               return_value=assessment), \
                mock.patch.object(self.service, "_delivery_approval", return_value=approval), \
                mock.patch.object(type(self.service), "_worktree_manager",
                                  side_effect=ServiceError("worktree.allocate_failed")):
            with self.assertRaises(ServiceError) as raised:
                self.service.start_run(mission_id=mission_id)
        self.assertEqual(raised.exception.code, "worktree.allocate_failed")

        row = self.service._mission_row(mission_id)
        self.assertEqual(row["state"], tr.RECOVERY_REQUIRED)
        self.assertEqual(row["workflow_version"], self.start_version + 1)
        history = self._history(mission_id)
        self.assertEqual([e["trigger"] for e in history], ["launch_failed"])
        # The native launch path names the failure's type, not its message.
        self.assertEqual(history[-1]["blocked"], "launch failed: worktree.allocate_failed")

    def test_the_transition_history_stays_inspectable(self) -> None:
        mission_id = self._mission(tr.RUNNING)
        self.service._observe(mission_id, tr.VERIFYING, trigger="verify_begin")
        self.service._observe(mission_id, tr.REVIEWING, trigger="review_begin")
        self.service._observe(mission_id, tr.WAITING, trigger="deliver_wait",
                              blocked="awaiting your delivery decision")
        history = self._history(mission_id)
        self.assertEqual([e["state"] for e in history],
                         [tr.VERIFYING, tr.REVIEWING, tr.WAITING])
        self.assertEqual(history[-1]["blocked"],
                         "awaiting your delivery decision")


class RevisionValidationTest(ReducerFixture):
    """`expected_version` is mandatory and strictly typed for BOTH input
    kinds — PR642 R3b closed the seam that used to let `ObservedEvent`
    omit it entirely."""

    CASES = (
        (WorkflowCommand, tr.SPEC_READY, tr.APPROVED, "approve"),
        (ObservedEvent, tr.RUNNING, tr.VERIFYING, "verify_begin"),
    )

    def test_missing_expected_version_is_refused_before_anything_changes(self) -> None:
        for cls, prior, to_state, trigger in self.CASES:
            with self.subTest(cls=cls.__name__):
                mission_id = self.staged(prior)
                before = self.snapshot(mission_id)
                with self.assertRaises(WorkflowError) as ctx:
                    self.reducer.apply(cls(
                        mission_id=mission_id, to_state=to_state, trigger=trigger))
                self.assertEqual(ctx.exception.code, "workflow.invalid_input")
                self.assertEqual(self.snapshot(mission_id), before)

    def test_bool_expected_version_is_refused_even_though_bool_is_an_int(self) -> None:
        for cls, prior, to_state, trigger in self.CASES:
            with self.subTest(cls=cls.__name__):
                mission_id = self.staged(prior)
                before = self.snapshot(mission_id)
                with self.assertRaises(WorkflowError) as ctx:
                    self.reducer.apply(cls(
                        mission_id=mission_id, to_state=to_state, trigger=trigger,
                        expected_version=False))
                self.assertEqual(ctx.exception.code, "workflow.invalid_input")
                self.assertEqual(self.snapshot(mission_id), before)

    def test_non_int_expected_version_is_refused(self) -> None:
        for cls, prior, to_state, trigger in self.CASES:
            mission_id = self.staged(prior)
            before = self.snapshot(mission_id)
            for bad in ("0", 0.0, 1.5, [0]):
                with self.subTest(cls=cls.__name__, bad=bad):
                    with self.assertRaises(WorkflowError) as ctx:
                        self.reducer.apply(cls(
                            mission_id=mission_id, to_state=to_state,
                            trigger=trigger, expected_version=bad))
                    self.assertEqual(ctx.exception.code, "workflow.invalid_input")
            self.assertEqual(self.snapshot(mission_id), before)

    def test_correct_int_expected_version_commits_normally(self) -> None:
        for cls, prior, to_state, trigger in self.CASES:
            with self.subTest(cls=cls.__name__):
                mission_id = self.staged(prior)
                start = self.start[mission_id]
                result = self.reducer.apply(cls(
                    mission_id=mission_id, to_state=to_state, trigger=trigger,
                    expected_version=start))
                self.assertEqual((result.prior_version, result.version),
                                 (start, start + 1))


class ServiceSourceCursorTest(unittest.TestCase):
    """Mechanical, not honor-system: every `self._command`/`self._observe`
    transition call in the service source must supply `cursor=`, so a new
    call site can never silently skip the compare-and-swap protection."""

    def test_every_command_and_observe_call_supplies_cursor(self) -> None:
        source_path = (
            Path(__file__).resolve().parents[1] / "agentos" / "service.py")
        tree = ast.parse(
            source_path.read_text(encoding="utf-8"), filename=str(source_path))
        calls = []
        missing = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (isinstance(func, ast.Attribute)
                    and func.attr in ("_command", "_observe")
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "self"):
                continue
            calls.append(node.lineno)
            if not any(kw.arg == "cursor" for kw in node.keywords):
                missing.append(node.lineno)
        # A sanity floor: if the parse silently found nothing, the check
        # above would vacuously pass and prove nothing.
        self.assertGreater(len(calls), 50, "expected many _command/_observe "
                           "call sites in agentos/service.py")
        self.assertEqual(
            missing, [],
            f"self._command/self._observe calls missing cursor= at lines "
            f"{missing} in {source_path}")


class FallibleWorkCursorRaceTest(NativeRaceFixture):
    """A cursor captured before fallible work is what lets a concurrent
    cancellation win. These reproduce the two paths PR642 R3 fixed: an
    inspection failure and an artifact-identity invalidation each used to
    read a cursor AFTER their own fallible work (or none at all), so a
    cancellation landing during that work could be silently overwritten.
    """

    def setUp(self) -> None:
        super().setUp()
        mission = self.mission("race", goal="race",
                               payload={"engine": "stub", "repository": {}})
        self.run_node = self.graph.put_node(
            "Run", {"engine": "stub", "run_dir": "", "allocation": {}},
            {"creator": "oracle", "mission": mission.id})
        self.graph.put_edge(mission.id, self.run_node.id, "executed_as")
        # A finished run carries its executor decision ledger (6a442e35);
        # pre-recording it keeps these races on the inspection stage.
        ledger = self.graph.put_node(
            "Evidence",
            {"schema": EXECUTOR_DECISION_LEDGER_SCHEMA,
             "run": self.run_node.id, "entries": [], "no_decisions": True},
            {"creator": "test"})
        self.graph.put_edge(self.run_node.id, ledger.id, "produced")
        self.start_at(mission.id, (tr.APPROVED, "approve"), (tr.RUNNING, "launch"),
                      (tr.VERIFYING, "verify_begin"), run_id=self.run_node.id)
        # The service works on the other pool; the cancellation commits on
        # the case's own.
        self.service = self.service_b()

    def test_inspection_failure_cannot_overwrite_a_cancellation_after_its_cursor(
            self) -> None:
        from agentos.git_inspection import GitInspectionError

        cursor = self.service._cursor(self.mission_id)
        run = self.graph_b.require(self.run_node.id)

        def observe_head_then_cancel(*_a, **_k):
            # The cancellation lands on the OTHER connection while this
            # inspection is still in flight — after `cursor` was captured.
            self._cancel_on_the_other_connection()
            raise GitInspectionError("git.command_failed")

        manager = mock.Mock()
        manager.observe_head.side_effect = observe_head_then_cancel
        with mock.patch.object(self.service, "_record_inspection_failure"), \
                self.assertRaises(WorkflowError) as ctx:
            self.service._verify_and_review(
                self.mission_id, run, allocation=object(), manager=manager,
                cursor=cursor)
        self.assertIn(ctx.exception.code, wf.STALE_CODES)

        self.assertEqual(self._state(self.graph), (tr.CANCELLED, 1))
        self.assertEqual(self._triggers(), ["cancel"])

    def test_artifact_invalidation_cannot_overwrite_a_cancellation_after_its_cursor(
            self) -> None:
        from agentos.manifest import ManifestError

        review = self.graph_b.put_node(
            "Review",
            {"approve": True, "manifest_digest": "digest-1",
             "manifest": {"files": {}}, "head_commit": "head-1",
             "base_commit": "base-1"},
            {"creator": "overseer"})
        self.graph_b.put_edge(self.run_node.id, review.id, "reviewed_by")
        cursor = self.service._cursor(self.mission_id)
        run = self.graph_b.require(self.run_node.id)
        allocation = SimpleNamespace(worktree_path="/tmp/nowhere")

        def compare_then_cancel(*_a, **_k):
            # The cancellation lands on the OTHER connection while the
            # candidate is still being re-observed — after `cursor` was
            # captured.
            self._cancel_on_the_other_connection()
            raise ManifestError("manifest.review_binding_mismatch")

        with mock.patch("agentos.manifest.generate_manifest",
                        return_value={"files": {}}), \
                mock.patch("agentos.service.compare_observation",
                           side_effect=compare_then_cancel), \
                self.assertRaises(WorkflowError) as ctx:
            self.service._artifacts_match_review(
                self.mission_id, run, allocation, "head-1",
                {"repository": {}}, cursor=cursor)
        self.assertIn(ctx.exception.code, wf.STALE_CODES)

        self.assertEqual(self._state(self.graph), (tr.CANCELLED, 1))
        self.assertEqual(self._triggers(), ["cancel"])


if __name__ == "__main__":
    unittest.main()
