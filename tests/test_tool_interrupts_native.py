"""Held tool calls on the native backend: kind-narrowed reads, one run per call (roadmap E09)."""

from agentos import tool_interrupts as interrupts
from tests.native_case import NativeCase

OPERATION = "github.pull_request.ready"


class ToolInterruptNativeTest(NativeCase):
    def test_duplicate_answers_and_restarts_never_run_a_call_twice(self):
        current = interrupts.hold(self.graph, run_id="run-1", operation=OPERATION,
                                  arguments={"pull_request": 7}, now=1000.0)
        kwargs = dict(answer_id="a-1", choice="approve", actor="owner", digest=current["digest"], now=1001.0)
        self.assertEqual(interrupts.answer(self.graph, current["interrupt_id"], **kwargs)["status"], "approved")
        self.assertTrue(interrupts.answer(self.graph, current["interrupt_id"], **kwargs)["replayed"])
        calls = []
        done = interrupts.execute(self.graph, current["interrupt_id"],
                                  lambda args: calls.append(args) or {"ok": 1}, now=1002.0)
        self.assertEqual((done["status"], calls), ("executed", [{"pull_request": 7}]))
        # A second process on the same project sees the settled call and refuses to run it.
        from agentos.storage.project_graph import ProjectGraph
        other = ProjectGraph(self.database, self.scope, self.project)
        again = interrupts.execute(other, current["interrupt_id"], calls.append, now=1003.0)
        self.assertEqual((again["refused"], len(calls)), ("tool_interrupt.not_approved:executed", 1))

    def test_cancel_reports_completed_irreversible_and_cancelled_calls(self):
        done = interrupts.hold(self.graph, run_id="run-2", operation=OPERATION, arguments={}, now=1000.0)
        pending = interrupts.hold(self.graph, run_id="run-2", operation=OPERATION, arguments={"n": 2}, now=1000.0)
        interrupts.hold(self.graph, run_id="run-other", operation=OPERATION, arguments={}, now=1000.0)
        interrupts.answer(self.graph, done["interrupt_id"], answer_id="a", choice="approve", actor="owner",
                          digest=done["digest"], now=1001.0)
        interrupts.execute(self.graph, done["interrupt_id"], lambda args: {"ok": 1}, now=1002.0)
        report = interrupts.cancel_run(self.graph, "run-2", answer_id="c", actor="owner", now=1003.0)
        self.assertEqual([row["interrupt_id"] for row in report["cancelled"]], [pending["interrupt_id"]])
        self.assertEqual([row["interrupt_id"] for row in report["irreversible"]], [done["interrupt_id"]])
        self.assertEqual(interrupts.state(self.graph, pending["interrupt_id"])["status"], "cancelled")


if __name__ == "__main__":
    import unittest
    unittest.main()
