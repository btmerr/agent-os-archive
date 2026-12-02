"""Codex approvals survive client reconstruction without replaying permission.

Each case drives the app-server client through a socket-free scripted peer
over a native graph. Reconstruction is a new client over the same graph,
runtime and run with a fresh transport, as after a restart or reconnect.
"""

from copy import deepcopy
import json
import unittest

from agentos import codex_app_server, tool_interrupts
from agentos.codex_app_server import CodexAppServerClient, CodexAppServerError
from agentos.storage.node_reads import select
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.test_agent_protocol import ScriptedAppServer

COMMAND = "item/commandExecution/requestApproval"
FILE_CHANGE = "item/fileChange/requestApproval"


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class Peer(ScriptedAppServer):
    """The scripted app-server, able to redeliver a request and to fail a reply."""

    def __init__(self, *, name="codex", approval=COMMAND, fail=None):
        super().__init__(approval=approval)
        self.name, self.fail = name, fail

    def deliver(self, params=None, request_id="approval-1", method=None):
        self.push({"id": request_id, "method": method or self.approval,
                   "params": deepcopy(self.approval_params if params is None else params)})

    def send(self, message):
        if self.fail == "before" and "result" in message:
            raise OSError("disconnected before write")
        super().send(message)
        if self.fail == "after" and "result" in message:
            raise OSError("disconnected after write")
        if self.fail == "crash" and "result" in message:
            raise SystemExit("process stopped during the reply")

    def replies(self):
        return [(message["id"], message["result"]["decision"]) for message in self.sent if "result" in message]


class DurableApprovalTest(NativeGraphCase):
    def client(self, peer, *, run_id="run-codex"):
        client = CodexAppServerClient(self.graph, peer, runtime_name=peer.name, run_id=run_id)
        client.initialize()
        return client

    def held_call(self, *, run_id="run-codex", **peer_options):
        """A peer whose first turn holds one approval, and the client which received it."""
        peer = Peer(**peer_options)
        client = self.client(peer, run_id=run_id)
        client.start_thread(model="gpt-5-codex", cwd=self.root, sandbox="workspace-write",
                            approval_policy="on-request")
        client.start_turn(peer.thread_id, "edit it")
        self.drain(client, peer)
        return peer, client, self.interrupt(client)

    def reconstruct(self, *, run_id="run-codex", name="codex", **peer_options):
        peer = Peer(name=name, **peer_options)
        return peer, self.client(peer, run_id=run_id)

    def drain(self, client, peer):
        while peer.incoming:
            client.receive()

    def interrupt(self, client, request_id="approval-1"):
        return tool_interrupts.state(self.graph, client.approvals(request_id)[-1]["interrupt_id"])

    def events(self, kind):
        return [node.payload for node in select(self.graph, "Event", kinds=(kind,), limit=100,
                                                newest_first=False, insertion_order=True)]

    def answer(self, held, choice, **extra):
        return tool_interrupts.answer(self.graph, held["interrupt_id"], answer_id=f"person-{choice}",
                                      choice=choice, actor="person", **{"digest": held["digest"], **extra})

    def status(self, held):
        return tool_interrupts.state(self.graph, held["interrupt_id"])["status"]

    def assert_code(self, code, call, *args, **kwargs):
        with self.assertRaises(CodexAppServerError) as raised:
            call(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        return raised.exception

    def assert_never_accepted(self, *peers):
        self.assertNotIn("accept", [decision for peer in peers for _, decision in peer.replies()])

    def test_reconstructed_client_recovers_the_same_held_call_and_accepts_once(self):
        peer, client, held = self.held_call()
        [record] = client.approvals("approval-1")
        self.assertEqual({key: record[key] for key in ("run", "runtime", "thread_id", "request_id", "method",
                                                       "interrupt_id", "digest")},
                         {"run": "run-codex", "runtime": "codex", "thread_id": peer.thread_id,
                          "request_id": "approval-1", "method": COMMAND, "interrupt_id": held["interrupt_id"],
                          "digest": held["digest"]})
        self.assert_code("codex.disconnected", client.receive)
        again, rebuilt = self.reconstruct()
        self.assertEqual(rebuilt.approvals("approval-1"), [record])
        self.assertEqual(rebuilt.settle(), [])
        again.deliver()
        rebuilt.receive()
        self.assertEqual(rebuilt.approvals("approval-1"), [record])
        self.assertEqual(len(self.events(codex_app_server.HELD)), 1)
        self.answer(held, "approve")
        self.assertEqual(rebuilt.settle(), ["approval-1"])
        self.assertEqual(rebuilt.settle(), [])
        self.assertEqual((peer.replies(), again.replies()), ([], [("approval-1", "accept")]))
        self.assertEqual(self.status(held), "executed")

    def test_changed_content_or_thread_cannot_reuse_the_held_approval(self):
        changes = {"command": {"command": ["rm", "-rf", "/work"]},
                   "item": {"itemId": "item-2"},
                   "thread": {"threadId": "thread-2"}}
        for change, fields in changes.items():
            for approved in (False, True):
                with self.subTest(change=change, approved=approved):
                    run_id = f"run-{change}-{approved}"
                    peer, client, held = self.held_call(run_id=run_id)
                    if approved:
                        self.answer(held, "approve")
                    again, rebuilt = self.reconstruct(run_id=run_id)
                    again.deliver({**peer.approval_params, **fields})
                    refused = self.assert_code("codex.approval_conflict", rebuilt.receive)
                    self.assertEqual((refused.detail["interrupt_id"], refused.detail["held_digest"]),
                                     (held["interrupt_id"], held["digest"]))
                    self.assertEqual(self.status(held), "cancelled")
                    self.assertEqual(len(rebuilt.approvals("approval-1")), 1)
                    self.assertEqual(self.events(codex_app_server.CONFLICT)[-1]["thread_id"],
                                     fields.get("threadId", peer.thread_id))
                    self.assertEqual(rebuilt.settle(), ["approval-1"])
                    self.assertEqual(client.settle(), [])
                    self.assertEqual(again.replies(), [("approval-1", "decline")])
                    self.assert_never_accepted(peer, again)

    def test_another_run_or_runtime_cannot_reuse_an_approval(self):
        peer, client, held = self.held_call()
        self.answer(held, "approve")
        for run_id, name in (("run-other", "codex"), ("run-codex", "codex-other")):
            with self.subTest(run_id=run_id, runtime=name):
                other, foreign = self.reconstruct(run_id=run_id, name=name)
                self.assertEqual(foreign.approvals("approval-1"), [])
                other.deliver()
                foreign.receive()
                fresh = self.interrupt(foreign)
                self.assertNotEqual(fresh["interrupt_id"], held["interrupt_id"])
                self.assertEqual((fresh["status"], fresh["run"]), ("held", run_id))
                self.assertEqual(foreign.settle(), [])
                self.assertEqual(other.replies(), [])
        self.assertEqual(client.settle(), ["approval-1"])
        self.assertEqual(peer.replies(), [("approval-1", "accept")])

    def test_a_record_bound_to_another_runs_interrupt_declines(self):
        peer, client, held = self.held_call()
        other, foreign = self.reconstruct(run_id="run-other")
        other.deliver(request_id="approval-2")
        foreign.receive()
        borrowed = self.interrupt(foreign, "approval-2")
        self.answer(borrowed, "approve")
        record = dict(client.approvals("approval-1")[0], request_id="approval-3",
                      interrupt_id=borrowed["interrupt_id"], digest=borrowed["digest"])
        with self.graph.transaction() as tx:
            tx.put_node("Event", record, {"creator": "forged"})
        self.assertEqual(client.settle(), ["approval-3"])
        self.assertEqual(peer.replies(), [("approval-3", "decline")])
        self.assertEqual(self.events(codex_app_server.OUTCOME)[-1]["status"], "unbound")
        self.assertEqual(self.status(borrowed), "approved")
        self.assertEqual(foreign.settle(), ["approval-2"])
        self.assertEqual(other.replies(), [("approval-2", "accept")])
        self.assertEqual(self.status(held), "held")

    def test_held_and_paused_calls_send_nothing_and_approval_sends_one_accept(self):
        peer, client, held = self.held_call()
        self.assertEqual(client.settle(), [])
        self.assertEqual(self.answer(held, "approve", digest="sha256:changed")["refused"],
                         "tool_interrupt.digest_mismatch")
        self.answer(held, "approve")
        self.answer(held, "pause")
        self.assertEqual(client.settle(), [])
        self.assertEqual(self.reconstruct()[1].settle(), [])
        self.assertEqual(peer.replies(), [])
        tool_interrupts.answer(self.graph, held["interrupt_id"], answer_id="person-resume", choice="resume",
                               actor="person", digest=held["digest"])
        again, rebuilt = self.reconstruct()
        self.assertEqual(rebuilt.settle(), ["approval-1"])
        self.assertEqual([client.settle(), rebuilt.settle()], [[], []])
        self.assertEqual(peer.replies() + again.replies(), [("approval-1", "accept")])

    def test_rejection_expiry_and_edits_decline_the_original_call(self):
        for choice in ("reject", "expire", "edit"):
            with self.subTest(choice=choice):
                peer, client, held = self.held_call(run_id=f"run-{choice}", approval=FILE_CHANGE)
                now = None
                if choice == "expire":
                    now = held["expires_at"] + 1
                elif choice == "edit":
                    revised = {"method": FILE_CHANGE, "params": {**peer.approval_params, "reason": "smaller"}}
                    successor = self.answer(held, "edit", arguments=revised)["successor"]
                    fresh = tool_interrupts.state(self.graph, successor)
                    self.assertEqual((fresh["status"], fresh["supersedes"]), ("held", held["interrupt_id"]))
                    self.assertNotEqual(fresh["digest"], held["digest"])
                    self.assertEqual(self.answer(held, "approve")["refused"], "tool_interrupt.not_held")
                    self.answer(fresh, "approve")
                else:
                    self.answer(held, choice)
                again, rebuilt = self.reconstruct(run_id=f"run-{choice}")
                self.assertEqual(rebuilt.settle(now=now), ["approval-1"])
                self.assertEqual([client.settle(now=now), rebuilt.settle(now=now)], [[], []])
                self.assertEqual(peer.replies() + again.replies(), [("approval-1", "decline")])
                outcome = self.events(codex_app_server.OUTCOME)[-1]
                self.assertEqual((outcome["status"], outcome["decision"]),
                                 ({"reject": "rejected", "expire": "expired", "edit": "superseded"}[choice],
                                  "decline"))
                if choice == "edit":
                    self.assertEqual(tool_interrupts.state(self.graph, successor)["status"], "approved")

    def test_duplicate_delivery_and_reconstruction_never_replay_acceptance(self):
        peer, client, held = self.held_call()
        self.answer(held, "approve")
        self.assertEqual(client.settle(), ["approval-1"])
        peer.deliver()
        self.drain(client, peer)
        self.assertEqual(client.settle(), [])
        again, rebuilt = self.reconstruct()
        again.deliver()
        again.deliver()
        self.drain(rebuilt, again)
        self.assertEqual(rebuilt.settle(), [])
        self.assertEqual(len(self.events(codex_app_server.HELD)), 1)
        self.assertEqual(self.status(held), "executed")
        self.assertEqual(peer.replies() + again.replies(), [("approval-1", "accept")])

    def test_ambiguous_and_interrupted_sends_remain_in_doubt(self):
        for fail, expected in (("after", "in_doubt"), ("before", "in_doubt"), ("crash", "executing")):
            with self.subTest(fail=fail):
                run_id = f"run-{fail}"
                peer, client, held = self.held_call(run_id=run_id)
                self.answer(held, "approve")
                peer.fail = fail
                if fail == "crash":
                    with self.assertRaises(SystemExit):
                        client.settle()
                else:
                    self.assert_code("codex.approval_reply_in_doubt", client.settle)
                self.assertEqual(self.status(held), expected)
                self.assertEqual(client.settle(), [])
                again, rebuilt = self.reconstruct(run_id=run_id)
                again.deliver()
                self.assertEqual(rebuilt.receive()["id"], "approval-1")
                self.assertEqual(rebuilt.settle(), [])
                self.assertEqual(rebuilt.approvals("approval-1")[0]["interrupt_id"], held["interrupt_id"])
                self.assertEqual(len(rebuilt.approvals("approval-1")), 1)
                self.assertEqual(self.status(held), expected)
                report = tool_interrupts.cancel_run(self.graph, run_id, answer_id="stop", actor="person")
                self.assertEqual([row["interrupt_id"] for row in report["in_doubt"]], [held["interrupt_id"]])
                self.assertEqual(again.replies(), [])
                self.assertEqual(peer.replies(), [] if fail == "before" else [("approval-1", "accept")])

    def test_a_disconnected_decline_is_not_resent_and_never_becomes_acceptance(self):
        peer, client, held = self.held_call()
        self.answer(held, "reject")
        peer.fail = "after"
        with self.assertRaises(OSError):
            client.settle()
        again, rebuilt = self.reconstruct()
        again.deliver()
        rebuilt.receive()
        fresh = self.interrupt(rebuilt)
        self.assertNotEqual(fresh["interrupt_id"], held["interrupt_id"])
        self.assertEqual(rebuilt.settle(), [])
        self.assertEqual((peer.replies(), again.replies()), ([("approval-1", "decline")], []))
        self.assert_never_accepted(peer, again)

    def test_replies_never_accept_for_the_session(self):
        peer, client, held = self.held_call()
        self.answer(held, "approve")
        client.settle()
        self.assertNotIn("acceptForSession", json.dumps(peer.sent))
        self.assertNotIn("acceptForSession", json.dumps(self.events(codex_app_server.OUTCOME)))


if __name__ == "__main__":
    unittest.main()
