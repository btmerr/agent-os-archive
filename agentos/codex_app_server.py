"""Codex app-server JSON-RPC over an injected transport; no runtime processes are started.

Why this protocol: the Codex app-server reports per-turn usage counts, and a
model, sandbox and approval policy for each thread, none of which ACP v1 has.
``initialize`` records that choice as a ``codex.selection`` Event.

The transport sends decoded dictionaries and receives dictionaries or JSON
lines (None/EOF means disconnected). The app-server omits the ``jsonrpc``
field on the wire, so incoming messages are accepted with or without it and
outgoing messages leave it out. One caller drives ``receive`` and ``settle``.
Every notification becomes a ``codex.<method>`` Event with a per-thread
sequence read from the graph. Command and file-change approvals are held as
tool interrupts until a person answers; settle replies ``accept`` once through
execute's durable once-only send, otherwise ``decline``, and never
``acceptForSession``. Failed sends are never retried automatically.

Approvals are durable, not client memory. Each ``codex.approval.held`` Event
binds one request id to its run, runtime, thread and the interrupt digest of
the exact method and params, so a reconstructed client (same graph, runtime
and run) recovers the same held call and settles it. A redelivered identical
request returns that call. A request reusing an unanswered id with other
content or another thread is a conflict: the held call is cancelled, so its
single reply is a decline, and nothing is accepted for either. Once an
acceptance was attempted for exact content, it is never sent or held again,
even when uncertain; a declined request may be held afresh. Another run or
runtime never sees these records, and settle declines any record whose
interrupt does not match its binding.
"""

from __future__ import annotations

from copy import deepcopy
import json
import time

from . import tool_interrupts
from .ids import content_digest, utc_now
from .storage.node_reads import iter_select, select

APPROVAL_OPERATION = "codex.app_server.approval"
HELD, OUTCOME, CONFLICT = "codex.approval.held", "codex.approval.outcome", "codex.approval.conflict"
#: Interrupt states reached only after execute began an acceptance.
ACCEPT_ATTEMPTED = ("executing", "in_doubt", "executed", "not_applied", "compensating",
                    "compensation_in_doubt", "compensated")
ACTOR = "agentos-codex-app-server"
APPROVAL_METHODS = ("item/commandExecution/requestApproval", "item/fileChange/requestApproval")
SANDBOXES = ("read-only", "workspace-write")
APPROVAL_POLICIES = ("untrusted", "on-request")
SELECTION_REASON = ("per-turn usage counts, and a model, sandbox and approval policy for each thread, "
                    "none of which ACP v1 has")
METHOD_NOT_FOUND = {"code": -32601, "message": "Method not found"}


class CodexAppServerError(ValueError):
    """A stable client refusal code, optionally carrying the remote RPC error."""

    def __init__(self, code, detail=None):
        self.code, self.detail = code, detail
        super().__init__(code)


def _thread_id(params):
    return params.get("threadId") or (params.get("thread") or {}).get("id")


class CodexAppServerClient:
    def __init__(self, graph, transport, *, runtime_name, run_id):
        self.graph, self.transport = graph, transport
        self.runtime_name, self.run_id = runtime_name, run_id
        self.server_info = {}
        self.initialized = False
        self._next_id = 0
        self._pending = set()
        self._responses = {}

    def _record(self, thread_id, kind, **fields):
        """Append one Event; the sequence continues from the graph, not this client."""
        with self.graph.transaction() as tx:
            latest = select(self.graph, "Event", kind_prefix="codex.",
                            payload={"runtime": self.runtime_name, "thread_id": thread_id},
                            limit=1, insertion_order=True)
            sequence = latest[0].payload["sequence"] + 1 if latest else 1
            tx.put_node("Event", {**fields, "kind": kind, "at": utc_now(), "runtime": self.runtime_name,
                                 "thread_id": thread_id, "sequence": sequence},
                        {"creator": ACTOR})

    def _request(self, method, params):
        self._next_id += 1
        self.transport.send({"id": self._next_id, "method": method, "params": params})
        self._pending.add(self._next_id)
        return self._next_id

    def _require_initialized(self):
        if not self.initialized:
            raise CodexAppServerError("codex.not_initialized")

    def initialize(self):
        """Handshake, send the initialized notification, then record why Codex speaks app-server."""
        self.initialized = False
        result = self.wait(self._request("initialize", {
            "clientInfo": {"name": "agentos", "title": "Agent OS", "version": "1"}}))
        self.transport.send({"method": "initialized", "params": {}})
        self.server_info = deepcopy(result)
        self.initialized = True
        self._record(None, "codex.selection", engine="codex", protocol="app-server",
                     reason=SELECTION_REASON)
        return result

    def start_thread(self, *, model, cwd, sandbox, approval_policy):
        """Start a thread, refusing unsafe settings before sending anything."""
        if sandbox not in SANDBOXES:
            raise CodexAppServerError("codex.sandbox_unsupported", sandbox)
        if approval_policy not in APPROVAL_POLICIES:
            raise CodexAppServerError("codex.approval_policy_unsupported", approval_policy)
        self._require_initialized()
        return self.wait(self._request("thread/start", {
            "model": model, "cwd": str(cwd), "sandbox": sandbox, "approvalPolicy": approval_policy}))

    def start_turn(self, thread_id, text):
        """Submit text input; the turn streams afterwards through receive."""
        self._require_initialized()
        return self.wait(self._request("turn/start", {
            "threadId": thread_id, "input": [{"type": "text", "text": str(text)}]}))

    def interrupt(self, thread_id, turn_id):
        self._require_initialized()
        return self.wait(self._request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}))

    def receive(self):
        """Process one incoming message; approvals are held without replying."""
        message = self.transport.receive()
        if message is None or message in ("", b""):
            raise CodexAppServerError("codex.disconnected")
        if isinstance(message, (str, bytes)):
            message = json.loads(message)
        if not isinstance(message, dict) or message.get("jsonrpc", "2.0") != "2.0":
            raise CodexAppServerError("codex.invalid_message")
        method = message.get("method")
        params = message.get("params") or {}
        if method is None:
            if message.get("id") not in self._pending:
                raise CodexAppServerError("codex.unexpected_response")
            self._pending.remove(message["id"])
            self._responses[message["id"]] = message
        elif "id" not in message:
            self._record(_thread_id(params), f"codex.{method}", turn_id=params.get("turnId"),
                         params=deepcopy(params))
        elif method in APPROVAL_METHODS:
            self.request_approval(message["id"], method, params)
        else:
            self.transport.send({"id": message["id"], "error": dict(METHOD_NOT_FOUND)})
            self._record(_thread_id(params), "codex.request.refused", method=method,
                         request_id=message["id"], error=dict(METHOD_NOT_FOUND))
        return message

    def wait(self, request_id):
        """Receive activity until a submitted RPC completes; human answers use settle."""
        if request_id not in self._pending and request_id not in self._responses:
            raise CodexAppServerError("codex.unknown_request")
        while request_id not in self._responses:
            self.receive()
        message = self._responses.pop(request_id)
        if "error" in message:
            raise CodexAppServerError("codex.rpc_error", message["error"])
        return message["result"]

    def approvals(self, request_id):
        """Durable held records for this run, runtime and request id, oldest first."""
        return [node.payload for node in iter_select(
            self.graph, "Event", kinds=(HELD,), newest_first=False, insertion_order=True,
            payload={"runtime": self.runtime_name, "run": self.run_id, "request_id": request_id})]

    def _replied(self, record, current):
        """Whether a reply was attempted; accept marks the interrupt, decline its outcome Event."""
        return current["status"] in ACCEPT_ATTEMPTED or bool(select(
            self.graph, "Event", kinds=(OUTCOME,), limit=1,
            payload={"runtime": self.runtime_name, "run": self.run_id, "request_id": record["request_id"],
                     "interrupt_id": record["interrupt_id"]}))

    def _bound(self, record, current):
        arguments = {"method": record["method"], "params": record["params"]}
        return (record["run"] == self.run_id and record["runtime"] == self.runtime_name
                and current["run"] == self.run_id and current["operation"] == APPROVAL_OPERATION
                and current["arguments"] == arguments and current["digest"] == record["digest"]
                and _thread_id(current["arguments"]["params"]) == record["thread_id"])

    def request_approval(self, request_id, method, params, *, ttl_seconds=86400, now=None):
        """Hold the exact command or file change; only a separate human answer can approve it."""
        thread_id = _thread_id(params)
        arguments = {"method": method, "params": deepcopy(params)}
        digest = content_digest({"operation": APPROVAL_OPERATION, "arguments": arguments})
        for record in reversed(self.approvals(request_id)):
            current = tool_interrupts.state(self.graph, record["interrupt_id"])
            same = record["thread_id"] == thread_id and record["digest"] == digest
            if same and (current["status"] in ACCEPT_ATTEMPTED or not self._replied(record, current)):
                return current  # duplicate delivery or reconstruction: the same held call
            if not self._replied(record, current):
                self._conflict(record, request_id, method, thread_id, digest, current, now)
        held = tool_interrupts.hold(self.graph, run_id=self.run_id, operation=APPROVAL_OPERATION,
                                    arguments=arguments, ttl_seconds=ttl_seconds, now=now)
        self._record(thread_id, HELD, run=self.run_id, request_id=request_id, method=method,
                     interrupt_id=held["interrupt_id"], digest=held["digest"], params=deepcopy(params))
        return held

    def _conflict(self, record, request_id, method, thread_id, digest, current, now):
        """Another request under an unanswered id: cancel the held call so its one reply declines."""
        if current["status"] in tool_interrupts.OPEN and self._bound(record, current):
            tool_interrupts.answer(self.graph, record["interrupt_id"], choice="cancel", actor=ACTOR,
                                   answer_id=f"codex-conflict:{record['interrupt_id']}", now=now)
        detail = {"request_id": request_id, "interrupt_id": record["interrupt_id"],
                  "held_thread_id": record["thread_id"], "held_digest": record["digest"], "digest": digest}
        self._record(thread_id, CONFLICT, run=self.run_id, method=method, **detail)
        raise CodexAppServerError("codex.approval_conflict", {**detail, "thread_id": thread_id})

    def _reply(self, record, decision, status):
        # Record before send: an ambiguous transport failure must not replay an accept.
        self._record(record["thread_id"], OUTCOME, run=self.run_id, request_id=record["request_id"],
                     interrupt_id=record["interrupt_id"], status=status, decision=decision)
        self.transport.send({"id": record["request_id"], "result": {"decision": decision}})
        return {"decision": decision}

    def settle(self, *, now=None):
        """Reply once for each settled durable approval: accept after approval, otherwise decline.

        Expiry is materialized through the interrupt API even without an answer.
        A superseded request declines; an edited successor cannot authorize it.
        """
        moment = time.time() if now is None else now
        replied = []
        held = iter_select(self.graph, "Event", kinds=(HELD,), newest_first=False, insertion_order=True,
                           payload={"runtime": self.runtime_name, "run": self.run_id})
        for record in [node.payload for node in held]:
            current = tool_interrupts.state(self.graph, record["interrupt_id"])
            if self._replied(record, current):
                continue
            if current["status"] in tool_interrupts.OPEN and moment > current["expires_at"]:
                current = tool_interrupts.answer(
                    self.graph, current["interrupt_id"], answer_id=f"codex-expiry:{current['interrupt_id']}",
                    choice="cancel", actor=ACTOR, now=moment)
            status = current["status"]
            if not self._bound(record, current):
                self._reply(record, "decline", "unbound")
            elif status == "approved":
                result = tool_interrupts.execute(
                    self.graph, current["interrupt_id"],
                    lambda _arguments: self._reply(record, "accept", status), now=moment)
                if result["status"] == "in_doubt":
                    raise CodexAppServerError("codex.approval_reply_in_doubt", result.get("error"))
                if result["status"] != "executed":
                    continue
            elif status in ("rejected", "cancelled", "expired", "superseded"):
                self._reply(record, "decline", status)
            else:
                continue
            replied.append(record["request_id"])
        return replied
