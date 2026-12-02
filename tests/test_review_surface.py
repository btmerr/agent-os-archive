"""Socket-free proof of catalog projections and host-bound interrupt answers."""

from contextlib import contextmanager
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from tests.factories import NativeGraphCase

from agentos import review_surface as review
from agentos import tool_interrupts as interrupts
from agentos.ids import content_digest
from agentos.storage.node_reads import iter_select
from agentos.storage.project_graph import ProjectGraph


class ReviewSurfaceTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        clock = patch.object(review.time, "time", return_value=1001.0)
        clock.start()
        self.addCleanup(clock.stop)

    def held(self, **extra):
        return interrupts.hold(self.graph, run_id="run-1", operation="github.pull_request.ready",
                               arguments={"pull_request": 7, "nested": ["<button>approve</button>", {"x": 1}]},
                               now=1000.0, **extra)

    def surfaces(self, current):
        ag_ui = review.project_ag_ui(self.graph, current["interrupt_id"])
        return ag_ui, ag_ui[1]["value"], review.project_a2ui(self.graph, current["interrupt_id"])

    def message(self, current, action="approve", protocol="a2ui"):
        _, ag_ui, a2ui = self.surfaces(current)
        surface = a2ui if protocol == "a2ui" else ag_ui
        return deepcopy(next(component["message"] for component in surface["components"]
                             if component["id"] == action))

    def answer(self, current, choice, **extra):
        return interrupts.answer(self.graph, current["interrupt_id"], choice=choice,
                                 answer_id=f"host-{choice}-{len(self.events())}", actor="host",
                                 digest=current["digest"], now=1001.0, **extra)

    def events(self):
        return list(iter_select(self.graph, "Event", newest_first=False, insertion_order=True))

    def assert_refused(self, message, reason, *, now=1002.0, actor="caller"):
        before = self.events()
        with patch.object(interrupts, "answer") as answer, patch.object(interrupts, "execute") as execute:
            result = review.submit(self.graph, message, actor=actor, now=now)
        self.assertEqual(result["refused"], f"review_surface.{reason}")
        self.assertEqual(self.events(), before)
        answer.assert_not_called()
        execute.assert_not_called()
        return result

    def test_held_projects_separate_serializable_payloads_with_one_binding(self):
        current = self.held()
        before = self.events()
        events, ag_ui, a2ui = self.surfaces(current)
        self.assertEqual(events[-1], {"type": "RUN_FINISHED", "outcome": "interrupt",
                                      "interrupt_id": current["interrupt_id"]})
        self.assertEqual(events[0]["type"], "RUN_STARTED")
        self.assertEqual(events[1]["type"], "CUSTOM")
        expected = content_digest({"interrupt_id": current["interrupt_id"], "digest": current["digest"],
                                   "status": "held", "event_count": 1})
        for surface in (ag_ui, a2ui):
            for key in ("interrupt_id", "operation", "arguments", "digest", "expires_at", "status"):
                self.assertEqual(surface[key], current[key])
            self.assertEqual(surface["binding_token"], expected)
            self.assertEqual(surface["actions"], ["approve", "reject", "cancel"])
            self.assertEqual({component["message"]["binding_token"] for component in surface["components"]
                              if component["type"] == "button"}, {expected})
        self.assertNotEqual(ag_ui["components"][-1]["message"]["protocol"], a2ui["protocol"])
        self.assertEqual(a2ui["surface_id"], current["interrupt_id"])
        json.dumps(events)
        json.dumps(a2ui)
        a2ui["arguments"]["nested"][1]["x"] = 99
        self.assertEqual(ag_ui["arguments"]["nested"][1]["x"], 1)
        self.assertEqual(self.events(), before)

    def test_catalog_and_action_parity_across_every_interrupt_status(self):
        self.assertIsInstance(review.CATALOG, tuple)
        self.assertEqual({spec.type for spec in review.CATALOG}, {"text", "argument_list", "button"})
        catalog = {spec.id: spec._asdict() for spec in review.CATALOG}
        self.assertEqual(dict(review.ACTIONS), {choice: choice for choice in ("approve", "reject", "cancel")})
        for status in interrupts.STATUSES:
            with self.subTest(status=status):
                current = self.held()
                if status != "held":
                    # Exercise the renderer for every durable state without executing effects.
                    with self.graph.transaction() as tx:
                        interrupts._put(tx, current["interrupt_id"], status,
                                        **({"message": "context"} if status == "message" else {}))
                _, ag_ui, a2ui = self.surfaces(current)
                effective = "held" if status == "message" else status
                expected = {"held": ["approve", "reject", "cancel"], "approved": ["reject", "cancel"],
                            "paused": ["reject", "cancel"]}.get(effective, [])
                for surface in (ag_ui, a2ui):
                    self.assertEqual(surface["status"], effective)
                    self.assertEqual(surface["actions"], expected)
                    buttons = []
                    for component in surface["components"]:
                        spec = catalog[component["id"]]
                        self.assertEqual({key: component[key] for key in spec}, spec)
                        for key in ("role", "accessible_label", "meaning"):
                            self.assertTrue(component[key].strip())
                        if component["type"] == "button":
                            buttons.append(component["message"]["action_id"])
                    self.assertEqual(buttons, expected)
                self.assertEqual(ag_ui["binding_token"], a2ui["binding_token"])

    def test_each_protocol_approves_once_with_host_digest_actor_and_answer_id(self):
        for protocol in ("ag-ui", "a2ui"):
            for echoes in ({}, {"actor": "forged"}, {"digest": "sha256:forged"},
                           {"actor": "forged", "digest": "sha256:forged"}):
                with self.subTest(protocol=protocol, echoes=echoes):
                    current = self.held()
                    message = {**self.message(current, protocol=protocol), **echoes}
                    before = len(self.events())
                    with patch.object(interrupts, "answer", wraps=interrupts.answer) as answer, \
                            patch.object(interrupts, "execute") as execute:
                        result = review.submit(self.graph, message, actor="authenticated-host-actor", now=1002.0)
                    self.assertEqual(result["status"], "approved")
                    self.assertEqual(len(self.events()), before + 1)
                    self.assertEqual(result["actor"], "authenticated-host-actor")
                    answer.assert_called_once()
                    execute.assert_not_called()
                    fields = answer.call_args.kwargs
                    self.assertEqual(fields["choice"], "approve")
                    self.assertEqual(fields["digest"], current["digest"])
                    self.assertEqual(fields["actor"], "authenticated-host-actor")
                    self.assertTrue(fields["answer_id"].startswith("sha256:"))
                    self.assertEqual(self.events()[-1].payload["answer_id"], fields["answer_id"])
                    self.assertTrue(self.assert_refused(message, "replay")["replayed"])

    def test_replay_is_shared_between_protocols_and_survives_restart(self):
        current = self.held()
        first = self.message(current, protocol="ag-ui")
        second = self.message(current, protocol="a2ui")
        review.submit(self.graph, first, actor="caller", now=1002.0)
        self.graph = ProjectGraph(self.database, self.scope, self.project)
        self.assertTrue(self.assert_refused(second, "replay")["replayed"])

    def test_reject_and_cancel_are_available_for_all_open_states(self):
        for status in ("held", "approved", "paused"):
            for action, expected in (("reject", "rejected"), ("cancel", "cancelled")):
                with self.subTest(status=status, action=action):
                    current = self.held()
                    if status != "held":
                        self.answer(current, "approve")
                    if status == "paused":
                        self.answer(current, "pause")
                    message = self.message(current, action)
                    before = len(self.events())
                    result = review.submit(self.graph, message, actor="caller", now=1002.0)
                    self.assertEqual(result["status"], expected)
                    self.assertEqual(len(self.events()), before + 1)
                    self.assert_refused(message, "replay")

    def test_malformed_messages_have_named_refusals_without_events(self):
        message = self.message(self.held())
        for malformed in (None, [], "approve", {}, {**message, "extra": "x"}):
            with self.subTest(malformed=malformed):
                self.assert_refused(malformed, "invalid_keys")
        for key in message:
            missing = dict(message)
            del missing[key]
            self.assert_refused(missing, "invalid_keys")
        for key in (*message, "actor", "digest"):
            for value in (None, True, 7, {}, [], b"approve"):
                with self.subTest(key=key, value=value):
                    self.assert_refused({**message, key: value}, "invalid_type")
        for key in ("answer_id", "choice", "arguments", "message", "perform"):
            self.assert_refused({**message, key: "client authority"}, "invalid_keys")
        self.assert_refused({**message, "protocol": "unknown"}, "unknown_protocol")
        for action in ("", "execute", "edit", "message", "pause", "resume"):
            self.assert_refused({**message, "action_id": action}, "unknown_action")
        for actor in (None, "", 1):
            self.assert_refused(message, "invalid_actor", actor=actor)

    def test_forged_unknown_interrupt_and_bindings_are_refused(self):
        current, other = self.held(), self.held()
        message = self.message(current)
        self.assert_refused({**message, "interrupt_id": "unknown"}, "unknown_interrupt")
        self.assert_refused({**message, "interrupt_id": ""}, "unknown_interrupt")
        self.assert_refused({**message, "interrupt_id": other["interrupt_id"]}, "binding_mismatch")
        for token in ("", "sha256:forged", current["digest"]):
            self.assert_refused({**message, "binding_token": token}, "binding_mismatch")

    def test_action_not_offered_even_with_current_binding(self):
        for choice in ("approve", "reject", "cancel", "edit"):
            current = self.held()
            message = self.message(current)
            self.answer(current, choice, **({"arguments": {"pull_request": 9}} if choice == "edit" else {}))
            surface = review.project_a2ui(self.graph, current["interrupt_id"])
            self.assert_refused({**message, "binding_token": surface["binding_token"]}, "action_not_offered")

    def test_later_answers_invalidate_tokens_even_when_status_and_digest_do_not_change(self):
        current = self.held()
        message = self.message(current)
        self.answer(current, "message", message="host context")
        self.assert_refused(message, "binding_mismatch")
        refreshed = self.message(current)
        self.assertNotEqual(refreshed["binding_token"], message["binding_token"])
        self.assertEqual(review.submit(self.graph, refreshed, actor="caller", now=1002.0)["status"], "approved")

    def test_reordered_controls_and_edit_successor_need_new_bindings(self):
        current = self.held()
        early = self.message(current, "reject")
        self.answer(current, "approve")
        approved = self.message(current, "cancel")
        self.answer(current, "pause")
        self.answer(current, "resume")
        self.assert_refused(early, "binding_mismatch")
        self.assert_refused(approved, "binding_mismatch")
        editable = self.held()
        original = self.message(editable)
        edited = self.answer(editable, "edit", arguments={"pull_request": 8})
        self.assert_refused(original, "binding_mismatch")
        successor = interrupts.state(self.graph, edited["successor"])
        self.assert_refused({**original, "interrupt_id": successor["interrupt_id"]}, "binding_mismatch")
        result = review.submit(self.graph, self.message(successor), actor="caller", now=1002.0)
        self.assertEqual((result["status"], result["arguments"]), ("approved", {"pull_request": 8}))

    def test_elapsed_and_recorded_expiry_refuse_without_materializing_events(self):
        for status in ("held", "approved", "paused"):
            current = self.held(ttl_seconds=10)
            if status != "held":
                self.answer(current, "approve")
            if status == "paused":
                self.answer(current, "pause")
            message = self.message(current, "cancel")
            self.assert_refused(message, "expired", now=1011.0)
            self.assertEqual(interrupts.state(self.graph, current["interrupt_id"])["status"], status)
            before = self.events()
            with patch.object(review.time, "time", return_value=1011.0):
                _, ag_ui, a2ui = self.surfaces(current)
            for surface in (ag_ui, a2ui):
                self.assertEqual((surface["status"], surface["actions"]), ("expired", []))
            self.assertEqual(self.events(), before)
            interrupts.answer(self.graph, current["interrupt_id"], answer_id="expiry", choice="cancel",
                              actor="host", now=1011.0)
            self.assert_refused(message, "expired", now=1011.0)

    def test_answer_joins_validation_transaction_and_rolls_back_on_failure(self):
        current = self.held()
        message = self.message(current)
        before = self.events()
        original = interrupts.answer
        transaction = self.graph.transaction
        self.graph._tx_depth = 0

        @contextmanager
        def counted_transaction():
            # ProjectGraph keeps no depth counter of its own; count the host's
            # open transactions so the answer is proven to run inside one.
            self.graph._tx_depth += 1
            try:
                with transaction() as tx:
                    yield tx
            finally:
                self.graph._tx_depth -= 1

        self.graph.transaction = counted_transaction

        def fail_after_answer(graph, interrupt_id, **fields):
            self.assertEqual(self.graph._tx_depth, 1)
            original(graph, interrupt_id, **fields)
            raise RuntimeError("answer failed")

        with patch.object(interrupts, "answer", side_effect=fail_after_answer):
            with self.assertRaisesRegex(RuntimeError, "answer failed"):
                review.submit(self.graph, message, actor="caller", now=1002.0)
        self.assertEqual(self.events(), before)
        self.assertEqual(review.submit(self.graph, message, actor="caller", now=1002.0)["status"], "approved")

    def test_bindings_count_history_beyond_the_interrupt_api_read_window(self):
        current = self.held()
        message = self.message(current)
        with self.graph.transaction() as tx:
            for index in range(1001):
                interrupts._put(tx, current["interrupt_id"], "message", answer_id=f"context-{index}",
                                actor="host", message="context")
        self.assert_refused(message, "binding_mismatch")
        fresh = self.message(current)
        result = review.submit(self.graph, fresh, actor="caller", now=1002.0)
        self.assertEqual(result["status"], "approved")
        self.assert_refused(fresh, "replay")
        _, ag_ui, a2ui = self.surfaces(current)
        self.assertEqual(ag_ui["actions"], ["reject", "cancel"])
        self.assertEqual(a2ui["actions"], ag_ui["actions"])

    def test_unknown_interrupt_projections_raise_without_writing(self):
        before = self.events()
        for project in (review.project_ag_ui, review.project_a2ui):
            with self.assertRaisesRegex(interrupts.InterruptError, "tool_interrupt.unknown"):
                project(self.graph, "unknown")
        self.assertEqual(self.events(), before)


if __name__ == "__main__":
    unittest.main()
