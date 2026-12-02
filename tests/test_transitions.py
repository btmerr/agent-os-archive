"""The legal mission state machine: structural properties + empirical
validation against the states service.py actually writes."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from agentos import transitions as tr

ROOT = Path(__file__).parents[1]


class TableStructureTest(unittest.TestCase):
    def test_every_edge_uses_known_states_and_has_triggers(self) -> None:
        for (a, b), ts in tr.TRANSITIONS.items():
            self.assertIn(a, tr.STATES)
            self.assertIn(b, tr.STATES)
            self.assertTrue(ts, f"{a}->{b} has no triggers")

    def test_final_states_have_no_exits(self) -> None:
        for state in tr.FINAL_STATES:
            with self.subTest(state=state):
                self.assertEqual(tr.legal_targets(state), frozenset())
        self.assertFalse(
            {source for source, _ in tr.TRANSITIONS} & tr.FINAL_STATES)

    def test_every_state_is_reachable_and_classified(self) -> None:
        reachable = {b for (_, b) in tr.TRANSITIONS} | {tr.SPEC_READY}
        self.assertEqual(reachable, set(tr.STATES))
        buckets = (tr.ACTIVE_STATES | tr.RESTING_STATES
                   | tr.STUCK_STATES | tr.FINAL_STATES)
        self.assertEqual(buckets, set(tr.STATES))

    def test_success_is_sticky(self) -> None:
        # Delivered work can only settle, park for a merge-time reverify
        # retry, or be given up on; it is never silently resurrected into
        # the pipeline.
        self.assertEqual(
            tr.legal_targets(tr.DRAFT_READY),
            frozenset({tr.MERGED, tr.CANCELLED, tr.RECOMPOSE_BLOCKED}))

    def test_active_states_can_always_be_cancelled(self) -> None:
        for state in tr.ACTIVE_STATES | tr.RESTING_STATES | tr.STUCK_STATES:
            self.assertIn(tr.CANCELLED, tr.legal_targets(state), state)

    def test_stuck_states_have_recovery_paths(self) -> None:
        # RECOMPOSE_BLOCKED's recovery target is DRAFT_READY (the PR is
        # already delivered; retrying re-enters the merge-time reverify
        # gate), not the pre-run states FAILED/RECOVERY_REQUIRED recover
        # into.
        for state in tr.STUCK_STATES:
            recovery_targets = (
                {tr.DRAFT_READY} if state == tr.RECOMPOSE_BLOCKED
                else {tr.APPROVED, tr.RUNNING, tr.VERIFYING})
            self.assertTrue(
                tr.legal_targets(state) & recovery_targets, state)


class CheckTransitionTest(unittest.TestCase):
    def test_legal_pair_passes_and_wrong_trigger_fails(self) -> None:
        tr.check_transition(tr.SPEC_READY, tr.APPROVED, "approve")
        with self.assertRaises(tr.TransitionError) as ctx:
            tr.check_transition(tr.SPEC_READY, tr.APPROVED, "launch")
        self.assertEqual(ctx.exception.code, "transition.wrong_trigger")

    def test_illegal_pair_and_final_and_unknown(self) -> None:
        with self.assertRaises(tr.TransitionError) as ctx:
            tr.check_transition(tr.SPEC_READY, tr.RUNNING, "approve")
        self.assertEqual(ctx.exception.code, "transition.illegal_pair")
        with self.assertRaises(tr.TransitionError) as ctx:
            tr.check_transition(tr.CANCELLED, tr.APPROVED, "approve")
        self.assertEqual(ctx.exception.code, "transition.from_final")
        with self.assertRaises(tr.TransitionError) as ctx:
            tr.check_transition("BOGUS", tr.APPROVED, "approve")
        self.assertEqual(ctx.exception.code, "transition.unknown_state")

    def test_pre_running_supervisor_loss_parks_recovery(self) -> None:
        """A Best-of-N candidate supervisor can die while the mission is
        still APPROVED (cohort launch precedes the RUNNING transition);
        that loss must park recovery instead of raising wrong_trigger."""
        tr.check_transition(tr.APPROVED, tr.RECOVERY_REQUIRED, "supervisor_lost")
        tr.check_transition(tr.APPROVED, tr.RECOVERY_REQUIRED, "launch_failed")

    def test_trigger_argument_is_required(self) -> None:
        with self.assertRaises(TypeError):
            tr.check_transition(tr.SPEC_READY, tr.APPROVED)

    def test_only_merge_finalized_reaches_merged(self) -> None:
        for prior in (tr.DRAFT_READY, tr.WAITING):
            with self.subTest(prior=prior, trigger="merge_finalized"):
                tr.check_transition(prior, tr.MERGED, "merge_finalized")
            for trigger in tr.TRIGGERS - {"merge_finalized"}:
                with self.subTest(prior=prior, trigger=trigger):
                    with self.assertRaises(tr.TransitionError) as ctx:
                        tr.check_transition(prior, tr.MERGED, trigger)
                    self.assertEqual(ctx.exception.code,
                                     "transition.wrong_trigger")

    def test_only_already_satisfied_reaches_already_satisfied(self) -> None:
        tr.check_transition(
            tr.VERIFYING, tr.ALREADY_SATISFIED, "already_satisfied")
        for trigger in tr.TRIGGERS - {"already_satisfied"}:
            with self.subTest(trigger=trigger):
                with self.assertRaises(tr.TransitionError) as ctx:
                    tr.check_transition(
                        tr.VERIFYING, tr.ALREADY_SATISFIED, trigger)
                self.assertEqual(ctx.exception.code,
                                 "transition.wrong_trigger")

    def test_recompose_blocked_only_reachable_from_draft_ready(self) -> None:
        tr.check_transition(
            tr.DRAFT_READY, tr.RECOMPOSE_BLOCKED, "verification_failed")
        for trigger in tr.TRIGGERS - {"verification_failed"}:
            with self.subTest(trigger=trigger):
                with self.assertRaises(tr.TransitionError) as ctx:
                    tr.check_transition(
                        tr.DRAFT_READY, tr.RECOMPOSE_BLOCKED, trigger)
                self.assertEqual(ctx.exception.code,
                                 "transition.wrong_trigger")

    def test_recompose_blocked_exits_are_retry_or_cancel_only(self) -> None:
        tr.check_transition(
            tr.RECOMPOSE_BLOCKED, tr.DRAFT_READY, "retry_pipeline")
        tr.check_transition(tr.RECOMPOSE_BLOCKED, tr.CANCELLED, "cancel")
        for target in tr.STATES - {tr.DRAFT_READY, tr.CANCELLED}:
            with self.subTest(target=target):
                with self.assertRaises(tr.TransitionError) as ctx:
                    tr.check_transition(
                        tr.RECOMPOSE_BLOCKED, target, "retry_pipeline")
                self.assertEqual(ctx.exception.code, "transition.illegal_pair")

    def test_recompose_recovery_requires_explicit_commands(self) -> None:
        for target, permitted in ((tr.DRAFT_READY, "retry_pipeline"),
                                  (tr.CANCELLED, "cancel")):
            for trigger in tr.TRIGGERS - {permitted}:
                with self.subTest(target=target, trigger=trigger):
                    with self.assertRaises(tr.TransitionError):
                        tr.check_transition(tr.RECOMPOSE_BLOCKED, target, trigger)
        from agentos.workflow import effect_intents, EFFECT_DISPATCH_QUEUED
        self.assertNotIn(EFFECT_DISPATCH_QUEUED, effect_intents(
            tr.RECOMPOSE_BLOCKED, tr.DRAFT_READY, trigger="retry_pipeline"))

    def test_historical_reconciliation_triggers_are_no_longer_legal(self) -> None:
        # Post-epoch demolition: zero Epoch-2 events ever used either
        # trigger, so both left the table along with the rows they solely
        # populated (APPROVED/RUNNING -> DRAFT_READY).
        self.assertNotIn("historical_delivery_reconciled", tr.TRIGGERS)
        self.assertNotIn("historical_closeout_reconciled", tr.TRIGGERS)

        with self.assertRaises(tr.TransitionError) as ctx:
            tr.check_transition(
                tr.APPROVED, tr.DRAFT_READY, "historical_delivery_reconciled")
        self.assertEqual(ctx.exception.code, "transition.illegal_pair")

        with self.assertRaises(tr.TransitionError) as ctx:
            tr.check_transition(
                tr.RUNNING, tr.DRAFT_READY, "historical_delivery_reconciled")
        self.assertEqual(ctx.exception.code, "transition.illegal_pair")

        with self.assertRaises(tr.TransitionError) as ctx:
            tr.check_transition(
                tr.APPROVED, tr.CANCELLED, "historical_closeout_reconciled")
        self.assertEqual(ctx.exception.code, "transition.wrong_trigger")

        with self.assertRaises(tr.TransitionError) as ctx:
            tr.check_transition(
                tr.RECOVERY_REQUIRED, tr.DRAFT_READY,
                "historical_delivery_reconciled")
        self.assertEqual(ctx.exception.code, "transition.wrong_trigger")

    def test_no_changes_is_no_longer_legal_from_running(self) -> None:
        # Audited off (RUNNING, FAILED): the only `no_changes` emitter always
        # fires after the mission has already entered VERIFYING, so this edge
        # was dead code — see the comment on the row in transitions.py.
        self.assertNotIn(
            "no_changes", tr.TRANSITIONS[(tr.RUNNING, tr.FAILED)])
        self.assertIn(
            "no_changes", tr.TRANSITIONS[(tr.VERIFYING, tr.FAILED)])

    def test_table_export_is_json_ready(self) -> None:
        rows = tr.as_table()
        self.assertEqual(len(rows), len(tr.TRANSITIONS))
        for row in rows:
            self.assertEqual(set(row), {"from", "to", "triggers"})


class EmpiricalCoverageTest(unittest.TestCase):
    """The table must cover every state and trigger service.py actually uses.

    Since AOSV1-027 the service reaches the reducer through `_command` and
    `_observe`, and every call names its trigger — so this scan checks the
    trigger vocabulary too, not just the states.
    """

    #: `_command(mission_id, "STATE", ..., trigger="name", ...)` — the state is
    #: positional, the trigger is a keyword, and they may be lines apart.
    _CALL = re.compile(
        r'_(command|observe)\(\s*[\w.\[\]"\']+,\s*"([A-Z_]+)"'
        r'(?P<rest>(?:[^()]|\([^()]*\))*)\)',
        re.S,
    )
    #: Only LITERAL triggers are checkable here; the handful of call sites
    #: that forward a caller-chosen trigger are covered by the reducer tests.
    _TRIGGER = re.compile(r'trigger="(\w+)"')

    def _calls(self) -> list[tuple[str, str, str | None]]:
        source = (ROOT / "agentos" / "service.py").read_text()
        calls = []
        for match in self._CALL.finditer(source):
            trigger = self._TRIGGER.search(match.group("rest"))
            calls.append((match.group(1), match.group(2),
                          trigger.group(1) if trigger else None))
        return calls

    def test_the_scan_finds_the_real_call_sites(self) -> None:
        # Guard against this whole class going quietly vacuous if the seam is
        # renamed again: the service really does transition in many places.
        self.assertGreater(len(self._calls()), 25)

    def test_every_written_state_is_in_the_table(self) -> None:
        written = {state for _, state, _ in self._calls()}
        unknown = written - tr.STATES
        self.assertFalse(unknown, f"service writes unmodelled states: {unknown}")
        targets = {b for (_, b) in tr.TRANSITIONS}
        self.assertLessEqual(written, targets | {tr.SPEC_READY})

    def test_merge_finalized_close_out_is_the_only_merged_writer(self) -> None:
        # The close-out moved to the native delivery settlement; the service
        # itself no longer writes MERGED.
        self.assertEqual(
            [call for call in self._calls() if call[1] == tr.MERGED], [])
        writers = []
        for path in sorted((ROOT / "agentos").rglob("*.py")):
            source = path.read_text()
            for match in re.finditer(r'to_state=([^,]*"MERGED"[^,]*),\s*trigger=([^,]*),', source):
                writers.append((path.relative_to(ROOT).as_posix(),
                                match.group(1).strip(), match.group(2).strip()))
        self.assertEqual(writers, [(
            "agentos/storage/delivery_settlement.py",
            '"CANCELLED" if closed else "MERGED"',
            '"delivery_closed" if closed else "merge_finalized"')])

    def test_no_changes_site_is_the_sole_already_satisfied_writer(self) -> None:
        # arch-fix T2: the writer lands at the VERIFYING no-diff branch, the
        # only place that can tell a verified no-op from a silent no-op.
        # MERGED-slice discipline (see test_merge_finalized_close_out_is_the_
        # only_merged_writer above): exactly one call site writes this state,
        # with exactly this trigger.
        already_satisfied_writers = [
            call for call in self._calls() if call[1] == tr.ALREADY_SATISFIED]
        self.assertEqual(
            already_satisfied_writers,
            [("observe", tr.ALREADY_SATISFIED, "already_satisfied")],
        )

    def test_every_named_trigger_is_in_the_vocabulary(self) -> None:
        for kind, state, trigger in self._calls():
            with self.subTest(state=state, trigger=trigger):
                if trigger is None:  # forwarded, not literal
                    continue
                self.assertIn(trigger, tr.TRIGGERS)
                reachable = {b for (_, b), ts in tr.TRANSITIONS.items()
                             if trigger in ts}
                self.assertIn(state, reachable,
                              f"{trigger} never legally reaches {state}")

    def test_command_and_observation_call_sites_match_the_classification(self) -> None:
        from agentos import workflow

        for kind, state, trigger in self._calls():
            if trigger is None:  # forwarded, not literal
                continue
            with self.subTest(state=state, trigger=trigger):
                expected = (workflow.COMMAND if trigger in workflow.COMMAND_TRIGGERS
                            else workflow.OBSERVATION)
                self.assertEqual(
                    workflow.COMMAND if kind == "command" else workflow.OBSERVATION,
                    expected,
                    f"{trigger} is applied as a {kind} but is an {expected}")
