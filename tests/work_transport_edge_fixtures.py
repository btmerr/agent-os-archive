"""Socket-free Work transport replays built from the shared API contract.

Focused proof: tests.test_mcp and tests.test_work_cli declare this helper
through their imports, as consumed by test_impact.referenced_checks.
"""

import copy
import io
import json
import urllib.error


class _Response:
    def __init__(self, status, raw):
        self.status, self._raw = status, raw

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self):
        if isinstance(self._raw, BaseException):
            raise self._raw
        return self._raw


class Replay:
    """Return each outcome in order, retaining every request (never sockets)."""

    def __init__(self, *outcomes):
        self.outcomes, self.requests = list(outcomes), []

    def __call__(self, request):
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        status, body = outcome if isinstance(outcome, tuple) else (200, outcome)
        raw = (body if isinstance(body, (bytes, BaseException))
               else json.dumps(body).encode())
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "error", {}, io.BytesIO(raw))
        return _Response(status, raw)


def work_transport_edge_fixtures():
    """Fresh scenarios; existing contract payloads are extended, never copied."""
    from tests.test_work_product_api import work_contract_cases

    contract = {case["name"]: case for case in work_contract_cases()}

    def case(name, *, body=None, **changes):
        result = copy.deepcopy(contract[name])
        result.update(changes)
        if body is not None:
            result["body"].update(body)
        return result

    stale = case("revision_conflict", body={"detail": {
        "revision_id": "revision-current", "revision_digest": "sha256:current", "number": 4}})
    revoked = case("work_detail", status=403, body=None)
    revoked["body"] = {"error": "principal_forbidden", "detail": "Work permission revoked"}
    interrupted = case("build_detail", read_error=ConnectionResetError("Build read interrupted"))
    latest = case("merged", body={"revision": 9, "result_action": "Review the landed result"})
    attach_body = {"request_id": "8f913a3a-aef6-43ca-83b8-3f51499e4c7b",
                   "section_id": "a" * 32, "digest": "sha256:section",
                   "target": contract["work_detail"]["body"]["work_id"]}
    attached = {"method": "POST", "route": "/api/agent/v1/library/sections/attach",
                "tool": "attach_library_section", "arguments": dict(attach_body),
                "request": dict(attach_body), "status": 200,
                "body": {"attachment_id": "attachment-1", "already_attached": False}}
    replayed = copy.deepcopy(attached)
    replayed["body"]["already_attached"] = True
    conflicting = copy.deepcopy(attached)
    conflicting["arguments"]["note"] = conflicting["request"]["note"] = "Changed body"
    conflicting.update(status=409, body={"error": "library.request_conflict"})
    proof = {"tool": "evidence_pack", "arguments": contract["build_detail"]["arguments"],
             "method": "GET", "route": "/api/agent/v1/missions/contract-build/evidence-pack",
             "status": 404, "body": {"error": "not_found", "detail": "Evidence pack unavailable"}}
    return {
        "stale_revision": [stale],
        "revoked_permission": [case("work_detail"), revoked],
        "reconnect": [case("build_detail"), interrupted, latest],
        "missed_events": [case("build_detail", body={"revision": 1}), latest],
        "duplicate_requests": [attached, replayed, conflicting],
        "unavailable_proof": [proof],
        "unknown_cost": [case("build_detail", body={"cost": None})],
        "unsupported_protocol_version": [{"rpc_method": "initialize",
            "params": {"protocolVersion": "2099-01-01"}, "error_code": -32602}],
    }


def edge_replay(steps):
    return Replay(*[(step["status"], step.get("read_error", step["body"]))
                    for step in steps if "rpc_method" not in step])
