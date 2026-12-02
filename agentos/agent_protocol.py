"""ACP v1 over an injected JSON line transport; no runtime processes are started.

The transport sends decoded JSON-RPC dictionaries and receives dictionaries
or JSON lines (None/EOF means disconnected). One caller drives ``receive`` and
``settle``. ``prompt`` returns a request id so that streaming, cancellation and
human answers can proceed while a turn is pending; ``wait`` collects its result.
Transport owners provide their own read deadlines. Failed sends are never retried
automatically, since a permission reply may already have reached the runtime.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json
import time

from . import tool_interrupts
from .access_broker import AccessBroker, AccessGrant, AccessRequest, Observation, grant_revoked
from .ids import utc_now
from .storage.node_reads import select

PROTOCOL_VERSION = 1
TOOL_OPERATION = "acp.session.tool_call"


class ACPError(ValueError):
    """A stable client refusal code, optionally carrying the remote RPC error."""

    def __init__(self, code, detail=None):
        self.code, self.detail = code, detail
        super().__init__(code)


class ACPClient:
    def __init__(self, graph, transport, *, runtime_name, run_id):
        self.graph, self.transport = graph, transport
        self.runtime_name, self.run_id = runtime_name, run_id
        self.capabilities = {}
        self.agent_info = {}
        self.initialized = False
        self._next_id = 0
        self._pending = set()
        self._responses = {}
        self._permissions = {}

    def _event(self, session_id, kind, **fields):
        with self.graph.transaction() as tx:
            previous = select(self.graph, "Event", kind_prefix="acp.",
                              payload={"runtime": self.runtime_name, "session_id": session_id},
                              limit=1, insertion_order=True)
            sequence = previous[0].payload["sequence"] + 1 if previous else 1
            tx.put_node("Event", {**fields, "kind": kind, "at": utc_now(),
                                 "runtime": self.runtime_name, "session_id": session_id,
                                 "sequence": sequence}, {"creator": "agentos-acp"})

    def _send_request(self, method, params):
        self._next_id += 1
        request_id = self._next_id
        self.transport.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        self._pending.add(request_id)
        return request_id

    def _require_initialized(self):
        if not self.initialized:
            raise ACPError("acp.not_initialized")

    def initialize(self):
        """Negotiate exactly v1, with no filesystem or terminal authority."""
        self.initialized = False
        self.capabilities = {}
        self.agent_info = {}
        result = self.wait(self._send_request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                   "terminal": False},
            "clientInfo": {"name": "agentos", "version": "1"},
        }))
        if type(result.get("protocolVersion")) is not int or result["protocolVersion"] != PROTOCOL_VERSION:
            raise ACPError("acp.protocol_version_unsupported")
        self.capabilities = deepcopy(result.get("agentCapabilities") or {})
        self.agent_info = deepcopy(result.get("agentInfo") or {})
        self.initialized = True
        return result

    def new_session(self, *, cwd, mcp_servers=()):
        self._require_initialized()
        return self.wait(self._send_request("session/new", {"cwd": str(cwd), "mcpServers": list(mcp_servers)}))

    def load_session(self, session_id, *, cwd, mcp_servers=()):
        self._require_initialized()
        if self.capabilities.get("loadSession") is not True:
            raise ACPError("acp.load_session_unsupported")
        return self.wait(self._send_request("session/load", {
            "sessionId": session_id, "cwd": str(cwd), "mcpServers": list(mcp_servers),
        }))

    def reconnect(self, transport, session_id, *, cwd, mcp_servers=()):
        """Renegotiate on a replacement connection before attempting session/load.

        Old in-flight RPCs belong to the old connection and are not replayed.
        Event sequence numbers come from the graph, including after a restart.
        """
        self.transport = transport
        self._pending.clear()
        self._responses.clear()
        self._permissions.clear()
        self.initialize()
        return self.load_session(session_id, cwd=cwd, mcp_servers=mcp_servers)

    def prompt(self, session_id, content):
        """Submit a turn, refusing unsupported blocks before sending any RPC.

        ACP requires text and resource_link support. Other blocks require the
        corresponding promptCapabilities flag to be explicitly true.
        """
        self._require_initialized()
        blocks = deepcopy(list(content))
        advertised = self.capabilities.get("promptCapabilities") or {}
        supported = {"text", "resource_link"}
        supported.update(kind for kind, flag in (("image", "image"), ("audio", "audio"),
                                                ("resource", "embeddedContext"))
                         if advertised.get(flag) is True)
        if any(not isinstance(block, dict) or block.get("type") not in supported for block in blocks):
            raise ACPError("acp.prompt_content_unsupported")
        return self._send_request("session/prompt", {"sessionId": session_id, "prompt": blocks})

    def cancel(self, session_id):
        self._require_initialized()
        self.transport.send({"jsonrpc": "2.0", "method": "session/cancel",
                             "params": {"sessionId": session_id}})

    def receive(self):
        """Process one incoming message; permissions are held without replying."""
        message = self.transport.receive()
        if message is None or message == "":
            raise ACPError("acp.disconnected")
        if isinstance(message, (str, bytes)):
            message = json.loads(message)
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise ACPError("acp.invalid_message")
        method = message.get("method")
        if method is None:
            request_id = message.get("id")
            if request_id not in self._pending:
                raise ACPError("acp.unexpected_response")
            self._pending.remove(request_id)
            self._responses[request_id] = message
        elif method == "session/update" and "id" not in message:
            params = message["params"]
            self._event(params["sessionId"], "acp.session.update", update=deepcopy(params["update"]))
        elif method == "session/request_permission" and "id" in message:
            self.request_permission(message["id"], message["params"])
        elif "id" in message:
            error = {"code": -32601, "message": "Method not found"}
            self.transport.send({"jsonrpc": "2.0", "id": message["id"], "error": error})
            self._event((message.get("params") or {}).get("sessionId"), "acp.method_not_found",
                        method=method, request_id=message["id"], error=error)
        return message

    def wait(self, request_id):
        """Receive activity until a submitted RPC completes; human answers use settle."""
        if request_id not in self._pending and request_id not in self._responses:
            raise ACPError("acp.unknown_request")
        while request_id not in self._responses:
            self.receive()
        message = self._responses.pop(request_id)
        if "error" in message:
            raise ACPError("acp.rpc_error", message["error"])
        return message["result"]

    def request_permission(self, request_id, params, *, ttl_seconds=86400, now=None):
        """Hold the exact tool call; only a separate human answer can approve it."""
        if request_id in self._permissions:
            return tool_interrupts.state(self.graph, self._permissions[request_id]["interrupt_id"])
        held = tool_interrupts.hold(self.graph, run_id=self.run_id, operation=TOOL_OPERATION,
                                    arguments=deepcopy(params["toolCall"]), ttl_seconds=ttl_seconds, now=now)
        permission = {"interrupt_id": held["interrupt_id"], "session_id": params["sessionId"],
                      "options": deepcopy(params["options"]), "replied": False}
        self._permissions[request_id] = permission
        self._event(params["sessionId"], "acp.permission.held", request_id=request_id,
                    interrupt_id=held["interrupt_id"], tool_call=deepcopy(params["toolCall"]))
        return held

    def _permission_reply(self, request_id, permission, outcome, status):
        # Mark before send: an ambiguous transport failure must not replay an allow.
        permission["replied"] = True
        self._event(permission["session_id"], "acp.permission.outcome", request_id=request_id,
                    interrupt_id=permission["interrupt_id"], status=status, outcome=outcome)
        permission["send_attempted"] = True
        self.transport.send({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": outcome}})
        return {"outcome": outcome}

    @staticmethod
    def _approving_answer(current):
        return next((key for key, status in reversed(current["answers"].items())
                     if status == "approved"), "")

    def _approved_reply(self, request_id, permission, current, outcome, moment):
        def mutate():
            result = tool_interrupts.execute(
                self.graph, current["interrupt_id"],
                lambda args: self._permission_reply(request_id, permission, outcome, "approved"), now=moment)
            if result["status"] == "in_doubt":
                raise ACPError("acp.permission_reply_in_doubt", result.get("error"))
            if result.get("refused"):
                raise ACPError(result["refused"])
            return {"request_id": request_id, "session_id": permission["session_id"],
                    "option_id": outcome.get("optionId")}

        # A runtime without allow_once still receives the existing cancelled reply.
        if outcome["outcome"] == "cancelled":
            mutate()
            return True
        run = self.graph.get(self.run_id)
        binding = {
            "workspace": str(getattr(getattr(self.graph, "scope", None), "workspace", "")),
            "repository": "", "mission_id": run.payload.get("mission_id", "") if run else "",
            "run_id": self.run_id, "principal": "agentos-acp", "operation": TOOL_OPERATION,
            "target": {"runtime": self.runtime_name, "session_id": permission["session_id"],
                       "request_id": request_id, "interrupt_id": current["interrupt_id"],
                       "option_id": outcome["optionId"]},
            "reviewed_candidate_digest": current["digest"],
            "destination": {"runtime": self.runtime_name, "session_id": permission["session_id"]},
            "approving_answer_id": self._approving_answer(current),
        }
        grant = AccessGrant.derive(**binding, use_limit=1, expires_at=datetime.fromtimestamp(
            current["expires_at"], timezone.utc).isoformat())

        def approval_check(value):
            if grant_revoked(self.graph, value.approving_answer_id):
                return "access.grant_revoked"
            fresh = tool_interrupts.state(self.graph, current["interrupt_id"])
            if (fresh["status"] != "approved" or fresh["digest"] != value.reviewed_candidate_digest
                    or fresh["run"] != value.run_id or fresh["operation"] != value.operation
                    or not value.approving_answer_id
                    or self._approving_answer(fresh) != value.approving_answer_id):
                return "access.approval_revoked"
            return None

        def observe():
            return (Observation.INCONCLUSIVE if permission.get("send_attempted")
                    else Observation.ABSENT), None

        receipt = AccessBroker(self.graph, clock=lambda: datetime.fromtimestamp(moment, timezone.utc)).execute(
            grant=grant, request=AccessRequest(**binding), approval_check=approval_check,
            mutate=mutate, observe=observe)
        if not receipt.ok:
            if permission.get("send_attempted"):
                raise ACPError("acp.permission_reply_in_doubt", receipt.code)
            self._event(permission["session_id"], "acp.permission.refused", request_id=request_id,
                        interrupt_id=current["interrupt_id"], code=receipt.code)
        return receipt.ok

    def settle(self, *, now=None):
        """Reply once for each settled interrupt, never choosing standing permission.

        Expiry is materialized through the interrupt API even without an answer.
        Superseded tool calls fail closed; an edited successor cannot authorize the
        original runtime call. Approved sends use execute's durable once-only intent.
        """
        moment = time.time() if now is None else now
        replies = []
        for request_id, permission in self._permissions.items():
            if permission["replied"]:
                continue
            current = tool_interrupts.state(self.graph, permission["interrupt_id"])
            if current["status"] in tool_interrupts.OPEN and moment > current["expires_at"]:
                current = tool_interrupts.answer(
                    self.graph, current["interrupt_id"], answer_id=f"acp-expiry:{request_id}",
                    choice="cancel", actor="agentos-acp", now=moment)
            status = current["status"]
            if status in ("held", "paused"):
                continue
            if status not in ("approved", "rejected", "cancelled", "expired", "superseded"):
                continue
            kind = "allow_once" if status == "approved" else "reject_once"
            option = next((item for item in permission["options"] if item.get("kind") == kind), None)
            outcome = {"outcome": "selected", "optionId": option["optionId"]} if option else {"outcome": "cancelled"}
            if status == "approved":
                if not self._approved_reply(request_id, permission, current, outcome, moment):
                    continue
            else:
                self._permission_reply(request_id, permission, outcome, status)
            replies.append(request_id)
        return replies
