"""Held tool calls survive restarts and duplicate answers and never run twice (roadmap E09, first slice)."""

import unittest

from tests.factories import NativeGraphCase

from agentos import tool_interrupts as interrupts
from agentos.storage.project_graph import ProjectGraph

OPERATION = "github.pull_request.ready"


class ToolInterruptTest(NativeGraphCase):
    def held(self, **extra):
        return interrupts.hold(self.graph, run_id="run-1", operation=OPERATION,
                               arguments={"pull_request": 7}, now=1000.0, **extra)

    def approve(self, current, answer_id="a-1", **extra):
        return interrupts.answer(self.graph, current["interrupt_id"], answer_id=answer_id, choice="approve",
                                 actor="brian", digest=current["digest"], now=1001.0, **extra)

    def test_only_inventoried_operations_can_be_held(self):
        with self.assertRaisesRegex(interrupts.InterruptError, "operation_not_inventoried"):
            interrupts.hold(self.graph, run_id="run-1", operation="shell.rm", arguments={})

    def test_approval_binds_the_digest_and_a_duplicate_answer_changes_nothing(self):
        current = self.held()
        wrong = interrupts.answer(self.graph, current["interrupt_id"], answer_id="a-0", choice="approve",
                                  actor="brian", digest="sha256:other", now=1001.0)
        self.assertEqual((wrong["status"], wrong["refused"]), ("held", "tool_interrupt.digest_mismatch"))
        self.assertEqual(self.approve(current)["status"], "approved")
        before = len(interrupts._events(self.graph, current["interrupt_id"]))
        again = self.approve(current)
        self.assertTrue(again["replayed"])
        self.assertEqual(len(interrupts._events(self.graph, current["interrupt_id"])), before)
        late = interrupts.answer(self.graph, current["interrupt_id"], answer_id="a-2", choice="reject",
                                 actor="phone", now=1002.0)
        self.assertEqual(late["status"], "rejected")
        self.assertEqual(self.approve(current, answer_id="a-3")["refused"], "tool_interrupt.not_held")

    def test_a_restart_keeps_the_held_call_and_it_runs_once(self):
        current = self.held()
        self.graph = ProjectGraph(self.database, self.scope, self.project)
        self.assertEqual(interrupts.state(self.graph, current["interrupt_id"])["status"], "held")
        self.approve(current)
        calls = []
        done = interrupts.execute(self.graph, current["interrupt_id"], lambda args: calls.append(args) or {"ok": 1},
                                  now=1002.0)
        self.assertEqual((done["status"], done["result"], calls), ("executed", {"ok": 1}, [{"pull_request": 7}]))
        twice = interrupts.execute(self.graph, current["interrupt_id"], calls.append, now=1003.0)
        self.assertEqual(twice["refused"], "tool_interrupt.not_approved:executed")
        self.assertEqual(len(calls), 1)

    def test_an_edit_needs_fresh_approval(self):
        current = self.held()
        edited = interrupts.answer(self.graph, current["interrupt_id"], answer_id="e-1", choice="edit",
                                   actor="brian", arguments={"pull_request": 8}, now=1001.0)
        self.assertEqual(edited["status"], "superseded")
        successor = interrupts.state(self.graph, edited["successor"])
        self.assertEqual((successor["status"], successor["supersedes"]), ("held", current["interrupt_id"]))
        self.assertNotEqual(successor["digest"], current["digest"])
        stale = interrupts.answer(self.graph, successor["interrupt_id"], answer_id="a-9", choice="approve",
                                  actor="brian", digest=current["digest"], now=1002.0)
        self.assertEqual(stale["refused"], "tool_interrupt.digest_mismatch")
        message = interrupts.answer(self.graph, successor["interrupt_id"], answer_id="m-1", choice="message",
                                    actor="brian", message="use the newer number", now=1002.0)
        self.assertEqual((message["status"], message["messages"]), ("held", ["use the newer number"]))

    def messages(self, current, count):
        with self.graph.transaction() as tx:
            for number in range(count):
                interrupts._put(tx, current["interrupt_id"], "message", answer_id=f"message-{number}",
                                actor="fixture", message="history before approval")

    def test_execution_intent_remains_visible_across_history_pages(self):
        for count in (998, 1998):
            with self.subTest(messages=count):
                current = self.held()
                self.messages(current, count)
                self.assertEqual(self.approve(current)["status"], "approved")
                calls = []
                done = interrupts.execute(self.graph, current["interrupt_id"], calls.append, now=1002)
                self.assertEqual(done["status"], "executed")
                self.graph = ProjectGraph(self.database, self.scope, self.project)
                again = interrupts.execute(self.graph, current["interrupt_id"], calls.append, now=1003)
                self.assertEqual(again["refused"], "tool_interrupt.not_approved:executed")
                self.assertEqual(calls, [{"pull_request": 7}])

    def test_compensation_intent_remains_visible_after_first_history_page(self):
        current = self.held(compensation="convert back to draft")
        self.messages(current, 996)
        self.approve(current)
        done = interrupts.execute(self.graph, current["interrupt_id"], lambda args: {}, now=1002)
        calls = []
        undo = lambda args, result: calls.append(args)
        self.assertEqual(interrupts.compensate(self.graph, done["interrupt_id"], undo)["status"], "compensated")
        self.assertEqual(interrupts.compensate(self.graph, done["interrupt_id"], undo)["refused"],
                         "tool_interrupt.not_compensable")
        self.assertEqual(calls, [{"pull_request": 7}])

    def test_cancel_run_includes_calls_beyond_first_page(self):
        template = self.held()
        with self.graph.transaction() as tx:
            for number in range(1000):
                interrupts._put(tx, f"fixture-interrupt-{number}", "held", run="run-1", operation=OPERATION,
                                arguments={}, digest=template["digest"], expires_at=2000, compensation=None)
        report = interrupts.cancel_run(self.graph, "run-1", answer_id="cancel-all", actor="brian", now=1002)
        self.assertEqual(len(report["cancelled"]), 1001)
        self.assertIn(template["interrupt_id"], {row["interrupt_id"] for row in report["cancelled"]})

    def test_an_expired_call_cannot_be_approved_or_run(self):
        current = interrupts.hold(self.graph, run_id="run-1", operation=OPERATION, arguments={},
                                  ttl_seconds=10, now=1000.0)
        late = interrupts.answer(self.graph, current["interrupt_id"], answer_id="a-1", choice="approve",
                                 actor="brian", digest=current["digest"], now=1011.0)
        self.assertEqual((late["status"], late["refused"]), ("expired", "tool_interrupt.expired"))
        self.assertEqual(interrupts.state(self.graph, current["interrupt_id"])["status"], "expired")

    def pause(self, current):
        self.approve(current)
        return interrupts.answer(self.graph, current["interrupt_id"], answer_id="p-1", choice="pause",
                                 actor="brian", now=1002.0)

    def test_pause_resume_and_execute_once_with_duplicate_answers(self):
        current = self.held()
        paused = self.pause(current)
        self.assertEqual(paused["status"], "paused")
        calls = []
        refused = interrupts.execute(self.graph, current["interrupt_id"], calls.append, now=1003.0)
        self.assertEqual(refused["refused"], "tool_interrupt.not_approved:paused")
        self.assertEqual(calls, [])
        for choice, answer_id, status in (("pause", "p-1", "paused"), ("resume", "r-1", "approved")):
            with self.subTest(choice=choice):
                result = interrupts.answer(self.graph, current["interrupt_id"], answer_id=answer_id,
                                           choice=choice, actor="brian", digest=current["digest"], now=1003.0)
                self.assertEqual(result["status"], status)
                before = len(interrupts._events(self.graph, current["interrupt_id"]))
                again = interrupts.answer(self.graph, current["interrupt_id"], answer_id=answer_id,
                                          choice=choice, actor="brian", digest=current["digest"], now=1003.0)
                self.assertTrue(again["replayed"])
                self.assertEqual(again["status"], status)
                self.assertEqual(len(interrupts._events(self.graph, current["interrupt_id"])), before)
        done = interrupts.execute(self.graph, current["interrupt_id"], lambda args: calls.append(args) or {},
                                  now=1004.0)
        self.assertEqual(done["status"], "executed")
        interrupts.execute(self.graph, current["interrupt_id"], calls.append, now=1005.0)
        self.assertEqual(calls, [{"pull_request": 7}])

    def test_resume_requires_matching_digest_without_adding_an_event(self):
        current = self.pause(self.held())
        before = len(interrupts._events(self.graph, current["interrupt_id"]))
        wrong = interrupts.answer(self.graph, current["interrupt_id"], answer_id="r-1", choice="resume",
                                  actor="brian", digest="sha256:wrong", now=1003.0)
        self.assertEqual((wrong["status"], wrong["refused"]), ("paused", "tool_interrupt.digest_mismatch"))
        self.assertEqual(len(interrupts._events(self.graph, current["interrupt_id"])), before)

    def test_paused_call_expires_on_the_next_answer(self):
        for choice in ("resume", "edit", "reject", "cancel", "pause"):
            with self.subTest(choice=choice):
                current = self.pause(self.held(ttl_seconds=10))
                late = interrupts.answer(self.graph, current["interrupt_id"], answer_id="late", choice=choice,
                                         actor="brian", digest=current["digest"], now=1011.0)
                self.assertEqual((late["status"], late["refused"]), ("expired", "tool_interrupt.expired"))
                self.assertEqual(interrupts.state(self.graph, current["interrupt_id"])["status"], "expired")

    def test_paused_call_can_be_edited_with_fresh_approval_required(self):
        current = self.pause(self.held())
        edited = interrupts.answer(self.graph, current["interrupt_id"], answer_id="e-1", choice="edit",
                                   actor="brian", arguments={"pull_request": 8}, now=1003.0)
        self.assertEqual(edited["status"], "superseded")
        successor = interrupts.state(self.graph, edited["successor"])
        self.assertEqual((successor["status"], successor["supersedes"]), ("held", current["interrupt_id"]))
        self.assertNotEqual(successor["digest"], current["digest"])
        calls = []
        self.assertEqual(interrupts.execute(self.graph, successor["interrupt_id"], calls.append,
                                           now=1004.0)["refused"], "tool_interrupt.not_approved:held")
        stale = interrupts.answer(self.graph, successor["interrupt_id"], answer_id="stale", choice="approve",
                                  actor="brian", digest=current["digest"], now=1004.0)
        self.assertEqual(stale["refused"], "tool_interrupt.digest_mismatch")
        self.approve(successor)
        interrupts.execute(self.graph, successor["interrupt_id"], calls.append, now=1005.0)
        self.assertEqual(calls, [{"pull_request": 8}])

    def test_paused_call_can_be_rejected_or_cancelled(self):
        for choice, status in (("reject", "rejected"), ("cancel", "cancelled")):
            with self.subTest(choice=choice):
                current = self.pause(self.held())
                result = interrupts.answer(self.graph, current["interrupt_id"], answer_id="end", choice=choice,
                                           actor="brian", now=1003.0)
                self.assertEqual(result["status"], status)

    def test_pause_is_refused_unless_approved(self):
        current = self.held()
        for status in ("held", "paused", "rejected"):
            with self.subTest(status=status):
                if status == "paused":
                    self.pause(current)
                elif status == "rejected":
                    interrupts.answer(self.graph, current["interrupt_id"], answer_id="reject", choice="reject",
                                      actor="brian", now=1003.0)
                before = len(interrupts._events(self.graph, current["interrupt_id"]))
                result = interrupts.answer(self.graph, current["interrupt_id"], answer_id="invalid-pause",
                                           choice="pause", actor="brian", now=1004.0)
                self.assertIn("refused", result)
                self.assertEqual(result["status"], status)
                self.assertEqual(len(interrupts._events(self.graph, current["interrupt_id"])), before)

    def test_paused_state_survives_restart_and_cancel_run_cancels_it(self):
        current = self.pause(self.held())
        self.graph = ProjectGraph(self.database, self.scope, self.project)
        self.assertEqual(interrupts.state(self.graph, current["interrupt_id"])["status"], "paused")
        report = interrupts.cancel_run(self.graph, "run-1", answer_id="c-1", actor="brian", now=1003.0)
        self.assertEqual(report["cancelled"], [{"interrupt_id": current["interrupt_id"],
                                               "operation": OPERATION, "status": "cancelled"}])
        self.assertEqual(interrupts.state(self.graph, current["interrupt_id"])["status"], "cancelled")

    def test_a_failed_call_is_in_doubt_until_reconciled(self):
        current = self.held()
        self.approve(current)

        def boom(_arguments):
            raise TimeoutError("provider did not answer")
        doubt = interrupts.execute(self.graph, current["interrupt_id"], boom, now=1002.0)
        self.assertEqual(doubt["status"], "in_doubt")
        self.assertIn("TimeoutError", doubt["error"])
        self.assertEqual(interrupts.execute(self.graph, current["interrupt_id"], boom, now=1003.0)["refused"],
                         "tool_interrupt.not_approved:in_doubt")
        settled = interrupts.reconcile(self.graph, current["interrupt_id"], happened=True,
                                       observation={"ready": True})
        self.assertEqual((settled["status"], settled["observation"]), ("executed", {"ready": True}))

    def executed(self):
        current = self.held(compensation="convert back to draft")
        self.approve(current)
        return interrupts.execute(self.graph, current["interrupt_id"], lambda args: {"ok": 1}, now=1002.0)

    def test_compensation_records_intent_before_undo_and_never_repeats(self):
        current = self.executed()
        interrupt_id = current["interrupt_id"]
        calls = []

        def undo(arguments, result):
            self.assertEqual(interrupts.state(self.graph, interrupt_id)["status"], "compensating")
            self.assertEqual(interrupts._events(self.graph, interrupt_id)[-1].payload["kind"],
                             "tool_interrupt.compensating")
            calls.append((arguments, result))
            refused = interrupts.compensate(self.graph, interrupt_id, None)
            self.assertEqual(refused["refused"], "tool_interrupt.not_compensable")
            report = interrupts.cancel_run(self.graph, "run-1", answer_id="c", actor="brian", now=1003.0)
            self.assertEqual(report["compensation_in_doubt"][0]["interrupt_id"], interrupt_id)
            return {"draft": True}

        done = interrupts.compensate(self.graph, interrupt_id, undo)
        self.assertEqual((done["status"], done["result"]), ("compensated", {"draft": True}))
        self.assertEqual(calls, [({"pull_request": 7}, {"ok": 1})])
        self.assertEqual(interrupts.compensate(self.graph, interrupt_id, undo)["refused"],
                         "tool_interrupt.not_compensable")
        self.assertEqual(len(calls), 1)

    def test_raising_undo_requires_reconciliation_and_cannot_be_retried(self):
        for happened, status in ((True, "compensated"), (False, "executed")):
            with self.subTest(happened=happened):
                current = self.executed()
                interrupt_id = current["interrupt_id"]
                calls = []

                def boom(arguments, result):
                    calls.append(arguments)
                    raise TimeoutError("undo outcome unknown " + "x" * 400)

                doubt = interrupts.compensate(self.graph, interrupt_id, boom)
                self.assertEqual(doubt["status"], "compensation_in_doubt")
                self.assertIn("TimeoutError", doubt["error"])
                self.assertEqual(len(doubt["error"]), 300)
                self.assertEqual(interrupts.compensate(self.graph, interrupt_id, boom)["refused"],
                                 "tool_interrupt.not_compensable")
                settled = interrupts.reconcile(self.graph, interrupt_id, happened=happened,
                                               observation={"draft": happened})
                self.assertEqual((settled["status"], settled["observation"]),
                                 (status, {"draft": happened}))
                self.assertEqual(interrupts.compensate(self.graph, interrupt_id, boom)["refused"],
                                 "tool_interrupt.not_compensable")
                self.assertEqual(len(calls), 1)
                if not happened:
                    report = interrupts.cancel_run(self.graph, "run-1", answer_id="c",
                                                   actor="brian", now=1003.0)
                    self.assertIn(interrupt_id, [row["interrupt_id"] for row in report["irreversible"]])

    def test_unfinished_compensation_intent_can_be_reconciled(self):
        for happened, status in ((True, "compensated"), (False, "executed")):
            with self.subTest(happened=happened):
                current = self.executed()
                with self.graph.transaction() as tx:
                    interrupts._put(tx, current["interrupt_id"], "compensating")
                settled = interrupts.reconcile(self.graph, current["interrupt_id"], happened=happened,
                                               observation={"draft": happened})
                self.assertEqual(settled["status"], status)

    def test_cancel_says_what_completed_and_what_cannot_be_undone(self):
        irreversible, undoable, pending = self.held(), self.held(compensation="convert back to draft"), self.held()
        for current in (irreversible, undoable):
            self.approve(current)
            interrupts.execute(self.graph, current["interrupt_id"], lambda args: {"ok": 1}, now=1002.0)
        compensated, doubtful = self.executed(), self.executed()
        interrupts.compensate(self.graph, compensated["interrupt_id"], lambda args, result: {"draft": True})

        def boom(arguments, result):
            raise TimeoutError("undo outcome unknown")

        interrupts.compensate(self.graph, doubtful["interrupt_id"], boom)
        report = interrupts.cancel_run(self.graph, "run-1", answer_id="c-1", actor="brian", now=1003.0)
        ids = {key: sorted(row["interrupt_id"] for row in rows) for key, rows in report.items() if key != "run"}
        self.assertEqual(ids["cancelled"], [pending["interrupt_id"]])
        self.assertEqual(ids["completed"], sorted([irreversible["interrupt_id"], undoable["interrupt_id"]]))
        self.assertEqual(ids["irreversible"], [irreversible["interrupt_id"]])
        self.assertEqual(ids["compensated"], [compensated["interrupt_id"]])
        self.assertEqual(ids["compensation_in_doubt"], [doubtful["interrupt_id"]])
        undone = interrupts.compensate(self.graph, undoable["interrupt_id"], lambda args, result: {"draft": True})
        self.assertEqual(undone["status"], "compensated")
        self.assertEqual(interrupts.compensate(self.graph, irreversible["interrupt_id"], None)["refused"],
                         "tool_interrupt.not_compensable")


if __name__ == "__main__":
    unittest.main()
