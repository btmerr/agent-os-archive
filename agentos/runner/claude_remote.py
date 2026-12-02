"""Authenticated, caller-driven remote Claude permission relay.

The core caller supplies its graph, per-run authority and nonblocking byte
reader/writer; remote data never opens storage or chooses policy. Frames are
strict JSON objects authenticated with HMAC-SHA256, including direction, host,
run, session, request, content and a bounded lifetime. Secrets are supplied out
of band and never appear in frames, graph payloads or Claude responses.

One caller drives receive/poll and settle. ClaudePermissionBridge owns holds,
approvals and reply intent. A unique durable delivery claim additionally
consumes each reply before the byte write. Short/failed writes are never
retried, including after reconstruction. EOF and malformed input durably close
the session. Caller-owned streams and graph stay open. No subprocess, listener,
credential provisioning or mission dispatch is implemented here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import json
import math
import time

from .. import tool_interrupts
from ..ids import content_digest, utc_now
from .claude import ClaudePermissionBridge, ClaudePermissionError
from .claude_transport import _invalid_constant, _unique_object

MAX_ENVELOPE_BYTES = 64 * 1024
MAX_LIFETIME_SECONDS = 300
BINDING_EVENT = "claude.remote.bound"
REQUEST_EVENT = "claude.remote.request"
CONSUMED_EVENT = "claude.remote.consumed"
CLOSED_EVENT = "claude.remote.closed"
_DOMAIN = b"agentos.claude.remote.v1\0"


class ClaudeRemoteError(ClaudePermissionError):
    """Stable relay refusal without remote content or credential details."""


def _refuse(code):
    raise ClaudeRemoteError(f"claude.remote.{code}")


def _identity(value):
    return (isinstance(value, str) and 0 < len(value) <= 256
            and value.isprintable() and not any(char.isspace() for char in value))


def _finite(value):
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value))


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True)
class ClaudeRemoteAuthority:
    """Trusted caller provisioned identity, secret (at least 32 bytes) and expiry."""

    host_id: str
    run_id: str
    session_id: str
    secret: bytes = field(repr=False)
    expires_at: float

    def __post_init__(self):
        if (not all(_identity(value) for value in (self.host_id, self.run_id, self.session_id))
                or not isinstance(self.secret, bytes) or not 32 <= len(self.secret) <= 4096
                or not _finite(self.expires_at)):
            _refuse("authority_invalid")


class ClaudeRemoteEnvelope:
    """Bounded request/reply codec; decode authenticates before returning content."""

    def __init__(self, authority, *, max_envelope_bytes=MAX_ENVELOPE_BYTES):
        if not isinstance(authority, ClaudeRemoteAuthority):
            _refuse("authority_missing")
        if (isinstance(max_envelope_bytes, bool) or not isinstance(max_envelope_bytes, int)
                or not 1 <= max_envelope_bytes <= 1024 * 1024):
            raise ValueError("max_envelope_bytes must be within 1..1048576")
        self.authority, self.max_envelope_bytes = authority, max_envelope_bytes

    def _mac(self, body):
        return hmac.new(self.authority.secret, _DOMAIN + _json(body), hashlib.sha256).hexdigest()

    def _validate(self, body, kind, now):
        authority = self.authority
        if (set(body) != {"version", "kind", "host_id", "run_id", "session_id", "request_id",
                          "issued_at", "expires_at", "content"}
                or type(body["version"]) is not int or body["version"] != 1
                or kind not in ("request", "reply") or body["kind"] != kind
                or (body["host_id"], body["run_id"], body["session_id"]) != (
                    authority.host_id, authority.run_id, authority.session_id)
                or not _identity(body["request_id"]) or not isinstance(body["content"], dict)):
            _refuse("binding_invalid")
        issued, expires = body["issued_at"], body["expires_at"]
        if (not all(_finite(value) for value in (issued, expires, now))
                or not issued <= now < expires <= authority.expires_at
                or not 0 < expires - issued <= MAX_LIFETIME_SECONDS):
            _refuse("expired_or_invalid_lifetime")

    def encode(self, kind, request_id, content, *, now=None, ttl_seconds=60):
        """Create one authenticated frame, without its JSONL newline."""
        moment = time.time() if now is None else now
        if not _finite(moment) or not _finite(ttl_seconds) or not 0 < ttl_seconds <= MAX_LIFETIME_SECONDS:
            _refuse("expired_or_invalid_lifetime")
        authority = self.authority
        body = {"version": 1, "kind": kind, "host_id": authority.host_id,
                "run_id": authority.run_id, "session_id": authority.session_id,
                "request_id": request_id, "issued_at": moment,
                "expires_at": min(moment + ttl_seconds, authority.expires_at), "content": content}
        self._validate(body, kind, moment)
        try:
            raw = _json({**body, "mac": self._mac(body)})
        except (TypeError, ValueError, RecursionError):
            _refuse("invalid_envelope")
        if len(raw) > self.max_envelope_bytes:
            _refuse("envelope_too_large")
        return raw

    def decode(self, raw, *, kind, now=None):
        """Reject oversized, ambiguous, unauthenticated or mismatched frames."""
        if not isinstance(raw, bytes) or len(raw) > self.max_envelope_bytes:
            _refuse("envelope_too_large_or_not_bytes")
        try:
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                              parse_constant=_invalid_constant)
            if not isinstance(body, dict):
                raise ValueError("object required")
            mac = body.pop("mac", None)
            if (not isinstance(mac, str) or len(mac) != 64
                    or not hmac.compare_digest(mac, self._mac(body))):
                _refuse("authentication_failed")
            self._validate(body, kind, time.time() if now is None else now)
        except (ValueError, TypeError, RecursionError):
            _refuse("invalid_envelope")
        return body

    def request(self, message, **options):
        """Encode only the supported Claude permission request shape."""
        if not isinstance(message, dict):
            _refuse("invalid_request")
        _request(message, message.get("request_id"))
        return self.encode("request", message["request_id"], message, **options)

    def reply(self, raw, *, request, now=None):
        """Verify a reply against the exact original call; return only provider data.

        This does not write to Claude. The relay has durably consumed its send;
        a caller attaching a provider must also never replay delivered frames.
        """
        body = self.decode(raw, kind="reply", now=now)
        original = _request(request, body["request_id"])
        content = body["content"]
        if (set(content) != {"request_digest", "message"}
                or content["request_digest"] != content_digest(request)):
            _refuse("reply_content_mismatch")
        message = content["message"]
        try:
            response = message["response"]
            decision = response["response"]
            if (set(message) != {"type", "response"} or message["type"] != "control_response"
                    or set(response) != {"subtype", "request_id", "response"}
                    or response["subtype"] != "success" or response["request_id"] != body["request_id"]):
                _refuse("invalid_reply")
            if decision.get("behavior") == "allow":
                if (set(decision) != {"behavior", "updatedInput"}
                        or content_digest(decision["updatedInput"]) != content_digest(original["input"])):
                    _refuse("invalid_reply")
            elif (decision.get("behavior") != "deny" or set(decision) != {"behavior", "message"}
                  or not isinstance(decision["message"], str)):
                _refuse("invalid_reply")
        except (KeyError, TypeError, AttributeError):
            _refuse("invalid_reply")
        return message


def _request(message, request_id):
    if (set(message) != {"type", "request_id", "request"}
            or message["type"] != "control_request" or message["request_id"] != request_id):
        _refuse("invalid_request")
    request = message["request"]
    if (not isinstance(request, dict)
            or not {"subtype", "tool_name", "input"} <= set(request)
            or set(request) - {"subtype", "tool_name", "input", "tool_use_id", "permission_suggestions"}
            or request["subtype"] != "can_use_tool" or not _identity(request["tool_name"])
            or not isinstance(request["input"], dict)
            or (request.get("tool_use_id") is not None and not _identity(request["tool_use_id"]))):
        _refuse("invalid_request")
    return request


class ClaudeRemoteRelay:
    """Core-owned durable bridge with an injected nonblocking JSONL byte channel."""

    def __init__(self, graph, *, authority, reader, writer, clock=time.time,
                 max_envelope_bytes=MAX_ENVELOPE_BYTES):
        self.codec = ClaudeRemoteEnvelope(authority, max_envelope_bytes=max_envelope_bytes)
        if not _finite(clock()) or clock() >= authority.expires_at:
            _refuse("authority_expired")
        self.graph, self.authority, self.reader, self.writer = graph, authority, reader, writer
        self.clock, self._buffer, self.closed = clock, bytearray(), False
        self._key = content_digest([authority.run_id, authority.session_id])
        binding = {"kind": BINDING_EVENT, "host_id": authority.host_id,
                   "run": authority.run_id, "session_id": authority.session_id,
                   "authority_digest": self.codec._mac({"binding": self._key,
                                                        "expires_at": authority.expires_at})}
        with graph.transaction() as tx:
            prior = tx.get(f"claude-remote-bound:{self._key}")
            if prior is None:
                tx.put_node("Event", binding, {"creator": "agentos-claude"},
                            node_id=f"claude-remote-bound:{self._key}")
            elif prior.type != "Event" or dict(prior.payload) != binding:
                _refuse("authority_mismatch")
        self.closed = graph.get(f"claude-remote-closed:{self._key}") is not None
        self.bridge = ClaudePermissionBridge(graph, self, run_id=authority.run_id,
                                             session_id=authority.session_id)

    def close(self, reason="caller_closed"):
        """Durably forbid future sends without closing caller-owned resources."""
        self.closed = True
        self._buffer.clear()
        with self.graph.transaction() as tx:
            identity = f"claude-remote-closed:{self._key}"
            if tx.get(identity) is None:
                tx.put_node("Event", {"kind": CLOSED_EVENT, "run": self.authority.run_id,
                                      "session_id": self.authority.session_id, "reason": reason},
                            {"creator": "agentos-claude"}, node_id=identity)

    def _connected(self):
        if self.closed or self.graph.get(f"claude-remote-closed:{self._key}") is not None:
            _refuse("closed")
        if self.clock() >= self.authority.expires_at:
            _refuse("authority_expired")

    def receive(self, raw):
        """Authenticate a complete request before creating or redelivering its hold."""
        try:
            self._connected()
            moment = self.clock()
            body = self.codec.decode(raw, kind="request", now=moment)
            request = _request(body["content"], body["request_id"])
            identity = f"claude-remote-request:{content_digest([self._key, body['request_id']])}"
            digest = content_digest(body["content"])
            with self.graph.transaction() as tx:
                prior = tx.get(identity)
                if prior is None:
                    prior = tx.put_node("Event", {"kind": REQUEST_EVENT, "run": self.authority.run_id,
                        "session_id": self.authority.session_id, "request_id": body["request_id"],
                        "request_digest": digest, "expires_at": body["expires_at"]},
                        {"creator": "agentos-claude"}, node_id=identity)
            if prior.payload["request_digest"] != digest:
                for row in self.bridge.requests():
                    if row["request_id"] == body["request_id"]:
                        tool_interrupts.answer(self.graph, row["interrupt_id"],
                            answer_id=f"claude-remote-changed:{digest}", choice="cancel",
                            actor="agentos-claude", now=self.clock())
                _refuse("arguments_changed")
            return self.bridge.request_permission(body["request_id"], request,
                        ttl_seconds=min(body["expires_at"], prior.payload["expires_at"]) - moment, now=moment)
        except Exception:
            self.close("request_failed")
            raise

    def send(self, message):
        """Bridge callback: consume a reply durably, then attempt one byte write."""
        self._connected()
        request_id = message["response"]["request_id"]
        row = next(row for row in self.bridge.requests() if row["request_id"] == request_id)
        held = tool_interrupts.state(self.graph, row["interrupt_id"])
        arguments = held["arguments"]
        decision = message["response"]["response"]
        if not row["replied"] or not (
                (held["status"] == "executing" and decision == {
                    "behavior": "allow", "updatedInput": arguments["input"]})
                or (held["status"] in ("rejected", "cancelled", "expired", "superseded")
                    and decision.get("behavior") == "deny")):
            _refuse("reply_not_authorized")
        original = self.graph.require(f"claude-remote-request:{content_digest([self._key, request_id])}")
        digest = original.payload["request_digest"]
        raw = self.codec.encode("reply", request_id,
                                {"request_digest": digest, "message": message}, now=self.clock()) + b"\n"
        identity = f"claude-remote-consumed:{content_digest([self._key, request_id])}"
        with self.graph.transaction() as tx:
            if tx.get(identity) is not None:
                _refuse("reply_consumed")
            tx.put_node("Event", {"kind": CONSUMED_EVENT, "at": utc_now(),
                                  "host_id": self.authority.host_id, "run": self.authority.run_id,
                                  "session_id": self.authority.session_id, "request_id": request_id,
                                  "request_digest": digest, "reply_digest": content_digest(message)},
                        {"creator": "agentos-claude"}, node_id=identity)
        try:
            if self.writer.write(raw) != len(raw):
                raise OSError("ambiguous short write")
            self.writer.flush()
        except Exception:
            self.close("reply_write_failed")
            _refuse("reply_in_doubt")

    def settle(self):
        """Settle approvals through the bridge; held and paused calls send nothing."""
        if self.closed:
            return []
        try:
            self._connected()
            return self.bridge.settle(now=self.clock())
        except Exception:
            self.close("settle_failed")
            raise

    def poll(self):
        """Read one bounded chunk, process complete envelopes, then settle answers."""
        if self.closed:
            return False
        try:
            self._connected()
            try:
                chunk = self.reader.read(min(65536, self.codec.max_envelope_bytes + 1))
            except BlockingIOError:
                chunk = None
            if chunk == b"":
                self.close("eof")
                return False
            if chunk is not None:
                if not isinstance(chunk, bytes) or len(chunk) > min(65536, self.codec.max_envelope_bytes + 1):
                    _refuse("invalid_read")
                for part in chunk.split(b"\n")[:-1]:
                    self._buffer.extend(part)
                    self.receive(bytes(self._buffer))
                    self._buffer.clear()
                self._buffer.extend(chunk.rsplit(b"\n", 1)[-1])
                if len(self._buffer) > self.codec.max_envelope_bytes:
                    _refuse("envelope_too_large")
            # Do not accept a queued approval while an incoming envelope is
            # incomplete: its eventual tail may invalidate or cancel that call.
            if not self._buffer:
                self.settle()
        except Exception:
            self.close("channel_failed")
            raise
        return True


class ClaudeRemoteReplyConsumer:
    """Authenticate and consume a reply before forwarding plain JSONL to Claude.

    ``consume(delivery_id, reply_digest)`` is a trusted, caller-owned atomic
    durable claim: return True only for the first claim, False for duplicates
    (including changed content under the same id), and raise on uncertainty.
    It must retain claims across reconstruction. There is deliberately no
    in-memory fallback or remote-selected storage. The caller may implement
    this against the core; graph credentials never travel in envelopes.
    """

    def __init__(self, *, authority, consume, writer, clock=time.time,
                 max_envelope_bytes=MAX_ENVELOPE_BYTES):
        if not callable(consume):
            raise TypeError("a durable consume callback is required")
        self.codec = ClaudeRemoteEnvelope(authority, max_envelope_bytes=max_envelope_bytes)
        self.consume, self.writer, self.clock = consume, writer, clock
        self.closed = False

    def forward(self, raw, *, request):
        """Return False for a consumed reply; ambiguous writes close this consumer."""
        if self.closed:
            _refuse("closed")
        try:
            message = self.codec.reply(raw, request=request, now=self.clock())
            authority = self.codec.authority
            identity = content_digest([authority.host_id, authority.run_id,
                                       authority.session_id, request["request_id"]])
            claimed = self.consume(identity, content_digest(message))
            if claimed is False:
                return False
            if claimed is not True:
                _refuse("consume_in_doubt")
            data = _json(message) + b"\n"
            if self.writer.write(data) != len(data):
                _refuse("reply_in_doubt")
            self.writer.flush()
        except Exception:
            self.closed = True
            raise
        return True
