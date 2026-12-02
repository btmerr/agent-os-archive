"""Single-use authority and replay-safe receipts for provider mutations.

The graph's existing ``Receipt`` nodes are the durable journal.  This module
does not own credentials: callers hand it an already-constructed provider and
only the provider crosses the mutation boundary.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from enum import Enum
import re
from typing import TYPE_CHECKING, Callable, Mapping

from .graph import Node
from .ids import content_digest, utc_now
from . import effect_gateway

if TYPE_CHECKING:
    from .storage.project_graph import ProjectGraph


CREATE_GITHUB_DRAFT = "github.draft_pull_request.create_or_recover"
MERGE_GITHUB_PR = "github.pull_request.merge"
#: "lapsed" closes a grant renewed after its cut-off call (_settle_lapsed).
_TERMINAL = frozenset({"success", "failure", "unresolved", "lapsed"})


def _exception_diagnostics(exc: Exception) -> dict[str, str]:
    from .log_signals import redact_line
    # Omit URLs entirely: provider URLs can embed userinfo or query credentials.
    message = re.sub(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s<>\"']+", "<redacted-url>", str(exc))
    message = re.sub(r"\b(?:github_pat|gh[pousr])_[A-Za-z0-9_]+", "<redacted>", message)
    return {"exception_class": type(exc).__name__,
            "message": redact_line(message)[:500]}


def grant_revoked(graph, answer_id):
    from .storage.node_reads import select
    return bool(select(graph, "Receipt", payload={"effect": "access_grant_revocation",
                     "approving_answer_id": answer_id}, limit=1))


@dataclass(frozen=True)
class AccessGrant:
    """Exact, credential-free authority for one provider mutation."""

    id: str
    workspace: str
    repository: str
    mission_id: str
    run_id: str
    principal: str
    operation: str
    target: Mapping[str, object]
    reviewed_candidate_digest: str
    destination: Mapping[str, object]
    expires_at: str
    use_limit: int
    approving_answer_id: str

    @classmethod
    def derive(
        cls, *, workspace: str, repository: str, mission_id: str,
        run_id: str, principal: str, operation: str,
        target: Mapping[str, object], reviewed_candidate_digest: str,
        destination: Mapping[str, object], expires_at: str, use_limit: int,
        approving_answer_id: str,
    ) -> "AccessGrant":
        binding = {
            "workspace": workspace, "repository": repository,
            "mission_id": mission_id, "run_id": run_id,
            "principal": principal, "operation": operation,
            "target": dict(target),
            "reviewed_candidate_digest": reviewed_candidate_digest,
            "destination": dict(destination), "expires_at": expires_at,
            "use_limit": use_limit,
            "approving_answer_id": approving_answer_id,
        }
        return cls(id=f"access-grant-{content_digest(binding)}", **binding)

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> "AccessGrant":
        return cls(
            id=str(payload["id"]), workspace=str(payload["workspace"]),
            repository=str(payload["repository"]),
            mission_id=str(payload["mission_id"]),
            run_id=str(payload["run_id"]),
            principal=str(payload["principal"]),
            operation=str(payload["operation"]),
            target=dict(payload["target"]),
            reviewed_candidate_digest=str(
                payload["reviewed_candidate_digest"]),
            destination=dict(payload["destination"]),
            expires_at=str(payload["expires_at"]),
            use_limit=int(payload["use_limit"]),
            approving_answer_id=str(payload["approving_answer_id"]),
        )

    def to_payload(self) -> dict[str, object]:
        return {**asdict(self), "target": dict(self.target),
                "destination": dict(self.destination)}


@dataclass(frozen=True)
class AccessRequest:
    """Freshly observed facts which must still equal a grant."""

    workspace: str
    repository: str
    mission_id: str
    run_id: str
    principal: str
    operation: str
    target: Mapping[str, object]
    reviewed_candidate_digest: str
    destination: Mapping[str, object]
    approving_answer_id: str


@dataclass(frozen=True)
class AccessReceipt:
    """Sanitized result returned from and persisted by the broker."""

    status: str
    code: str
    grant_id: str
    run_id: str
    result: Mapping[str, object] | None = None
    #: Bounded journal-interruption facts for a receipt that is not durable.
    recovery: Mapping[str, object] | None = None
    diagnostics: Mapping[str, str] | None = None

    @property
    def error_detail(self) -> str | None:
        if self.diagnostics is None:
            return None
        return f"{self.diagnostics['exception_class']}: {self.diagnostics['message']}"

    @property
    def ok(self) -> bool:
        return self.status == "success"


class _Stop(Exception):
    """Revalidation between journal attempts found authority or state changed."""

    def __init__(self, status: str, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


class Observation(str, Enum):
    FOUND = "found"
    ABSENT = "absent"
    INCONCLUSIVE = "inconclusive"


class AccessBroker:
    """Append intent, execute at most once, and reconcile ambiguous intent."""

    def __init__(
        self, graph: ProjectGraph, *, clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.graph = graph
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def execute(
        self, *, grant: AccessGrant, request: AccessRequest,
        approval_check: Callable[[AccessGrant], str | None],
        mutate: Callable[[], object],
        observe: Callable[[], tuple[Observation | str, object | None]],
        renew: Callable[[], AccessGrant] | None = None,
    ) -> AccessReceipt:
        refusal = self._validate_binding(grant, request)
        if refusal is not None:
            return AccessReceipt(
                "refused", refusal, grant.id, grant.run_id)

        receipts = self._receipts(grant.id, grant.run_id)
        terminal = next((node for node in receipts
                         if node.payload.get("access_status") in _TERMINAL
                         and not (grant.operation == MERGE_GITHUB_PR
                                  and node.payload.get("access_status") == "unresolved")), None)
        if terminal is not None and not (
                renew is not None and terminal.payload.get("access_status") == "lapsed"):
            return self._from_node(terminal)
        if terminal is not None:
            # Closed lapsed before its fresh grant journaled an intent.
            return self.execute(grant=renew(), request=request, approval_check=approval_check,
                                mutate=mutate, observe=observe)

        refusal = self._validate_authority(grant, approval_check)
        if refusal == "access.expired" and renew is not None and any(
                node.payload.get("access_status") == "intent" for node in receipts):
            return self._settle_lapsed(grant, request, approval_check, mutate, observe, renew)
        if refusal is not None:
            return AccessReceipt(
                "refused", refusal, grant.id, grant.run_id)

        intent = next((node for node in receipts
                       if node.payload.get("access_status") == "intent"), None)
        if intent is not None:
            settled = self._settle_observed(grant, observe)
            if settled is not None:
                return settled
            # A conclusive absence proves that the prior process stopped
            # before the bound mutation became externally visible.  Re-check
            # every authority fact immediately before the only safe retry.
            refusal = (self._validate_binding(grant, request)
                       or self._validate_authority(grant, approval_check))
            if refusal is not None:
                return AccessReceipt(
                    "refused", refusal, grant.id, grant.run_id)
        else:
            used = sum(node.payload.get("access_status") == "intent"
                       for node in receipts)
            if used >= grant.use_limit:
                return AccessReceipt(
                    "refused", "access.use_exhausted", grant.id, grant.run_id)
            recorded = self._journal(
                grant, "intent", "access.intent_recorded",
                revalidate=lambda: self._intent_guard(
                    grant, request, approval_check))
            if isinstance(recorded, AccessReceipt):
                # No provider call follows an intent that is not durable.
                return recorded

        # The journal write is deliberately before the provider call.  Since
        # it is itself a fallible interval, authority is read once more after
        # the intent is durable and immediately before mutation.
        refusal = self._validate_authority(grant, approval_check)
        if refusal is not None:
            return AccessReceipt(
                "refused", refusal, grant.id, grant.run_id)

        try:
            value = mutate()
        except TimeoutError as exc:
            # A timeout says nothing about whether the provider committed.
            return self._record(
                grant, "unresolved", "access.provider_timeout_unresolved",
                diagnostics=_exception_diagnostics(exc))
        except Exception as exc:
            diagnostics = _exception_diagnostics(exc)
            raw_code = str(getattr(exc, "code", "access.provider_failure"))
            code = (raw_code if raw_code.startswith(
                ("access.", "delivery.", "git.", "github."))
                else "access.provider_failure")
            if grant.operation == MERGE_GITHUB_PR:
                # A raised merge error is definite and terminal for its
                # binding; no observation turns it into success, and the
                # caller re-raises the original error.
                return self._record(grant, "failure", code, diagnostics=diagnostics)
            settled = self._settle_observed(grant, observe, diagnostics=diagnostics)
            if settled is not None:
                return settled
            return self._record(grant, "failure", code, diagnostics=diagnostics)
        return self._success(grant, value)

    def observe_only(self, *, grant, request, approval_check, observe) -> AccessReceipt:
        """Reconcile a journaled intent without ever authorizing mutation.

        Absence does not prove that an earlier network request cannot commit
        later. This entry point therefore leaves absence unresolved. Existing
        execute/renew behavior and historical receipts are unchanged.
        """
        refusal = (self._validate_binding(grant, request)
                   or self._validate_authority(grant, approval_check))
        if refusal is not None:
            return AccessReceipt("refused", refusal, grant.id, grant.run_id)
        receipts = self._receipts(grant.id, grant.run_id)
        if not any(node.payload.get("access_status") == "intent" for node in receipts):
            return AccessReceipt("refused", "access.intent_missing", grant.id, grant.run_id)
        success = next((node for node in receipts
                        if node.payload.get("access_status") == "success"), None)
        if success is not None:
            return self._from_node(success)
        observed, value = self._observe(observe)
        if observed is Observation.FOUND:
            return self._success(grant, value)
        prior = next((node for node in receipts
                      if node.payload.get("access_status") == "unresolved"), None)
        # Repeated unchanged observations are not new external effects. Keep
        # the durable unresolved fact instead of growing identical receipts.
        return self._from_node(prior) if prior is not None else self._record(
            grant, "unresolved", "access.reconciliation_unresolved")

    def _settle_observed(self, grant, observe, *, diagnostics=None) -> AccessReceipt | None:
        """The receipt an observation of the target settles, or None after a
        conclusive absence. An inconclusive observation is never retried."""
        observed, value = self._observe(observe)
        if observed is Observation.FOUND:
            return self._success(grant, value)
        if observed is Observation.INCONCLUSIVE:
            return self._record(
                grant, "unresolved", "access.reconciliation_unresolved", diagnostics=diagnostics)
        return None

    def _settle_lapsed(self, grant, request, approval_check, mutate, observe, renew):
        """Settle an expired grant whose call a restart cut off.

        The target the old call may have made is observed first and recorded
        as that grant's success. An inconclusive observation stays unresolved
        and is never retried. Only a conclusive absence closes the old grant
        and continues under a fresh one, which journals its own intent and
        rechecks approval before the provider is called.
        """
        settled = self._settle_observed(grant, observe)
        if settled is not None:
            return settled
        # Closing the old grant has no external effect, so a failed write is
        # simply retried by the next call (journal_write would hold it
        # uncertain for the life of the process).
        try:
            with self.graph.transaction() as tx:
                self._append(tx, grant, "lapsed", "access.expired_renewed")
        except Exception:
            return AccessReceipt("interrupted", "access.lapse_not_recorded",
                                 grant.id, grant.run_id)
        return self.execute(grant=renew(), request=request, approval_check=approval_check,
                            mutate=mutate, observe=observe)

    def prior_grant(self, binding: Mapping[str, object]) -> AccessGrant | None:
        """Recover the newest immutable grant journaled for this exact binding."""
        digest = content_digest(binding)
        fields: dict[str, object] = {"effect": "access_intent", "binding_digest": digest}
        if isinstance(binding.get("run_id"), str) and binding["run_id"]:
            fields["run"] = binding["run_id"]  # indexed; the digest already binds the run
        intents = [node for node in self._receipt_nodes(fields)
                   if node.payload.get("effect") == "access_intent"
                   and node.payload.get("binding_digest") == digest
                   and isinstance(node.payload.get("grant"), Mapping)]
        if not intents:
            return None
        newest = max(intents, key=lambda node: str(node.payload.get("recorded_at") or ""))
        return AccessGrant.from_payload(newest.payload["grant"])

    def binding_failure(
        self, operation: str, target: Mapping[str, object],
        destination: Mapping[str, object],
    ) -> AccessReceipt | None:
        """The failure journaled for this operation, target and destination
        under any grant, whatever its id, expiry or approving identity."""
        digest = content_digest(dict(target))
        fields = {"operation": operation, "access_status": "failure", "target_digest": digest}
        for node in self._receipt_nodes(fields):
            grant = node.payload.get("grant")
            if (all(node.payload.get(key) == value for key, value in fields.items())
                    and isinstance(grant, Mapping)
                    and grant.get("destination") == dict(destination)):
                return self._from_node(node)
        return None

    @staticmethod
    def _validate_binding(
        grant: AccessGrant, request: AccessRequest,
    ) -> str | None:
        fields = (
            "workspace", "repository", "mission_id", "run_id", "principal",
            "operation", "reviewed_candidate_digest", "approving_answer_id",
        )
        for field in fields:
            if getattr(grant, field) != getattr(request, field):
                if field in {"workspace", "repository"}:
                    return "access.repository_mismatch"
                if field == "reviewed_candidate_digest":
                    return "access.reviewed_candidate_stale"
                return f"access.{field}_mismatch"
        if dict(grant.target) != dict(request.target):
            return "access.target_mismatch"
        if dict(grant.destination) != dict(request.destination):
            return "access.destination_mismatch"
        if not any(operation.id == grant.operation and operation.gateway == effect_gateway.BROKERED
                   for operation in effect_gateway.OPERATIONS):
            return "access.operation_unsupported"
        return None

    def _validate_authority(
        self, grant: AccessGrant,
        approval_check: Callable[[AccessGrant], str | None],
    ) -> str | None:
        if grant.use_limit < 1:
            return "access.use_exhausted"
        if grant.use_limit != 1:
            return "access.use_limit_invalid"
        try:
            expires = datetime.fromisoformat(grant.expires_at.replace("Z", "+00:00"))
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return "access.expiry_invalid"
        if self.clock().astimezone(timezone.utc) >= expires.astimezone(timezone.utc):
            return "access.expired"
        return approval_check(grant)

    @staticmethod
    def _observe(
        observe: Callable[[], tuple[Observation | str, object | None]],
    ) -> tuple[Observation, object | None]:
        try:
            raw, value = observe()
            return Observation(raw), value
        except Exception:
            return Observation.INCONCLUSIVE, None

    def _receipts(self, grant_id: str, run_id: str | None = None) -> list[Node]:
        # Every broker Receipt records its grant's run, and "run" is an indexed
        # query field. Without it this read decoded every Receipt in the
        # project; at 92k Receipts it timed out inside delivery and stranded
        # three reviewed Builds on 2026-11-23.
        fields: dict[str, object] = {"grant_id": grant_id}
        if isinstance(run_id, str) and run_id:
            fields["run"] = run_id
        return [
            node for node in self._receipt_nodes(fields)
            if node.payload.get("grant_id") == grant_id
        ]

    def _receipt_nodes(self, fields):
        from .storage.node_reads import select
        return select(self.graph, "Receipt", payload=fields,
                      provenance={"creator": "agentos-access-broker"}, limit=1000)

    def _intent_guard(
        self, grant: AccessGrant, request: AccessRequest,
        approval_check: Callable[[AccessGrant], str | None],
    ) -> None:
        """Re-read authority and the grant's journal before another attempt."""
        refusal = (self._validate_binding(grant, request)
                   or self._validate_authority(grant, approval_check))
        if refusal is not None:
            raise _Stop("refused", refusal)
        if self._receipts(grant.id, grant.run_id):
            # Another writer journaled this grant; the next call reconciles it.
            raise _Stop("interrupted", "access.intent_commit_uncertain")

    def _journal(
        self, grant: AccessGrant, status: str, code: str,
        result: Mapping[str, object] | None = None, *,
        revalidate: Callable[[], None] | None = None,
        diagnostics: Mapping[str, str] | None = None,
    ) -> Node | AccessReceipt:
        """Append one receipt durably, or return the unrecorded interruption."""
        from .storage.pipeline_choice_service import (
            ROLLED_BACK, JournalWriteInterrupted, journal_write)
        try:
            return journal_write(
                self.graph,
                lambda tx: self._append(tx, grant, status, code, result, diagnostics),
                stage=f"access_{status}", key=f"access:{grant.id}:{status}",
                revalidate=revalidate,
                reobserve=lambda: next((
                    node for node in self._receipts(grant.id, grant.run_id)
                    if node.payload.get("access_status") == status), None))
        except _Stop as stop:
            return AccessReceipt(stop.status, stop.code, grant.id, grant.run_id)
        except JournalWriteInterrupted as exc:
            if status == "intent":
                return AccessReceipt(
                    "interrupted",
                    "access.intent_not_recorded" if exc.outcome == ROLLED_BACK
                    else "access.intent_commit_uncertain",
                    grant.id, grant.run_id, recovery=exc.recovery)
            # The provider was already called, so its durable intent stays
            # without a terminal receipt: continuation observes, never mutates.
            return AccessReceipt(
                "unresolved", "access.result_not_recorded", grant.id,
                grant.run_id, dict(result) if result is not None else None,
                exc.recovery, diagnostics)

    def _append(
        self, tx, grant: AccessGrant, status: str, code: str,
        result: Mapping[str, object] | None = None,
        diagnostics: Mapping[str, str] | None = None,
    ) -> Node:
        binding = self._binding(grant)
        effect = "pull_request" if status == "success" and grant.operation == CREATE_GITHUB_DRAFT else (
            "access_intent" if status == "intent" else "access_result")
        payload: dict[str, object] = {
            "effect": effect, "run": grant.run_id, "grant_id": grant.id,
            "access_status": status, "code": code,
            "operation": grant.operation, "binding_digest": content_digest(binding),
            "target_digest": content_digest(dict(grant.target)),
            "grant": grant.to_payload(), "recorded_at": utc_now(),
        }
        if result is not None:
            payload["result"] = dict(result)
            if status == "success" and result.get("url") is not None:
                payload["url"] = result["url"]
        if diagnostics is not None:
            payload["diagnostics"] = dict(diagnostics)
        node = tx.put_node(
            "Receipt", payload, {"creator": "agentos-access-broker"})
        run = self.graph.get(grant.run_id)
        if run is not None:
            tx.put_edge(node.id, run.id, "receipt_of")
        return node

    def _record(
        self, grant: AccessGrant, status: str, code: str,
        result: Mapping[str, object] | None = None,
        *, diagnostics: Mapping[str, str] | None = None,
    ) -> AccessReceipt:
        node = self._journal(grant, status, code, result, diagnostics=diagnostics)
        return node if isinstance(node, AccessReceipt) else self._from_node(node)

    def _success(self, grant: AccessGrant, value: object) -> AccessReceipt:
        if grant.operation == "acp.session.tool_call":
            keys = ("request_id", "session_id", "option_id")
            if (not isinstance(value, Mapping)
                    or any(key not in grant.target or key not in value
                           or type(value[key]) is not type(grant.target[key])
                           or value[key] != grant.target[key] for key in keys)):
                return self._record(grant, "failure", "access.provider_target_mismatch")
            return self._record(grant, "success", "access.recorded_success",
                                {key: value[key] for key in keys})
        if grant.operation == MERGE_GITHUB_PR:
            return self._merge_result(grant, value)
        result = self._safe_result(value)
        expected = grant.target
        if (not isinstance(result.get("number"), int)
                or not isinstance(result.get("url"), str)
                or not result["url"].startswith("https://")
                or "@" in result["url"][8:].split("/", 1)[0]
                or any(result.get(key) != expected.get(key) for key in (
                    "repository", "base_branch", "head_branch",
                    "head_commit", "is_draft"))):
            return self._record(
                grant, "failure", "access.provider_target_mismatch")
        return self._record(
            grant, "success", "access.recorded_success", result)

    def _merge_result(self, grant: AccessGrant, value: object) -> AccessReceipt:
        if not isinstance(value, Mapping):
            return self._record(grant, "failure", "access.provider_target_mismatch")
        expected = {**dict(grant.target), **dict(grant.destination)}
        if any(value.get(key) != expected.get(key) for key in (
                "number", "head_commit", "repository", "base_branch")):
            return self._record(grant, "failure", "access.provider_target_mismatch")
        result = {key: value[key] for key in (
            "number", "head_commit", "repository", "base_branch", "merged", "sha", "reason")
                  if key in value}
        if result.get("merged") is not True:
            return self._record(grant, "failure", "delivery.merge_not_performed", result)
        return self._record(grant, "success", "access.recorded_success", result)

    @staticmethod
    def _from_node(node: Node) -> AccessReceipt:
        result = node.payload.get("result")
        return AccessReceipt(
            status=str(node.payload["access_status"]),
            code=str(node.payload["code"]),
            grant_id=str(node.payload["grant_id"]),
            run_id=str(node.payload["run"]),
            result=dict(result) if isinstance(result, Mapping) else None,
            diagnostics=node.payload.get("diagnostics"),
        )

    @staticmethod
    def _safe_result(value: object) -> dict[str, object]:
        if is_dataclass(value):
            source = asdict(value)
        elif isinstance(value, Mapping):
            source = dict(value)
        else:
            source = {}
        # This allowlist is the serialized AccessReceipt contract. Provider
        # response extras and credential-bearing adapter state never enter it.
        allowed = (
            "number", "url", "repository", "base_branch", "head_branch",
            "head_commit", "is_draft",
        )
        return {key: source[key] for key in allowed if key in source}

    @staticmethod
    def _binding(grant: AccessGrant) -> dict[str, object]:
        payload = grant.to_payload()
        payload.pop("id", None)
        payload.pop("expires_at", None)
        return payload
