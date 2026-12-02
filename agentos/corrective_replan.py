"""Bounded TEACH-1 corrective replanning policy.

The checked-in gate catalog is the authority for signatures and remedies.
This module only selects an exact catalog signature, renders its existing
remedy, and enforces the protected-path and one-turn eligibility boundaries.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from fnmatch import fnmatch
import json
from pathlib import Path
import re
import traceback
from typing import Iterable, Mapping, Sequence

from .admission import AdmissionController
from .mission_contract import mission_contract
from .mission import AUTO
from .oracle.planner import Planner
from .oracle.transport import OracleError
from .review_drift import default_guarded_paths


CONTRACT_PATH = Path(__file__).with_name("gate_contracts.json")
CONTRACT_VERSION = "TEACH-1"
ACTOR = "agentos-policy"
TURN_MARKER = "Automatic corrective replan for TEACH-1 gate"
OMISSION_GATE = "writable_path_omission"
_OUTSIDE_WRITABLE = re.compile(
    r"outside\s+(?:of\s+)?(?:the\s+|its\s+|my\s+|this\s+mission's\s+)?"
    r"(?:authori[sz]ed\s+|approved\s+)?`?writable[_ ]paths\b", re.IGNORECASE)
_BACKTICKED_PATH = re.compile(r"`([^`\s]*/[^`\s/]+\.[A-Za-z0-9]+)`")
_MODULE_PATH = re.compile(
    r"(?<![\w/.])(tests|agentos|tools)((?:\.[a-z_][a-z0-9_]*)+)(?![\w/])")


@dataclass(frozen=True)
class CorrectiveReplan:
    """One catalog-backed corrective turn, with no execution authority."""

    gate_id: str
    failure_signature: str
    remedy: tuple[str, ...]
    explanation: str = ""

    @property
    def message(self) -> str:
        steps = "\n".join(self.remedy)
        quoted = (f"The executor explained:\n> {self.explanation}\n\n"
                  if self.explanation else "")
        return (
            f"{TURN_MARKER} `{self.gate_id}`.\n{quoted}"
            f"Apply the checked-in contract remedy exactly:\n{steps}\n\n"
            "Everything else stands. Return a complete corrected successor "
            "proposal through the existing approval flow; do not retry or "
            "repair the failed candidate under its original approval."
        )


def load_contracts(path: Path = CONTRACT_PATH) -> tuple[CorrectiveReplan, ...]:
    """Load eligible signatures and remedies from the versioned catalog."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("contract_version") != CONTRACT_VERSION:
        raise ValueError("corrective_replan.contract_version_mismatch")
    contracts = []
    for gate_id, raw in sorted((payload.get("gates") or {}).items()):
        signature = raw.get("failure_signature")
        remedy = raw.get("remedy")
        if (raw.get("id") != gate_id or not isinstance(signature, str)
                or not signature or not isinstance(remedy, list)
                or not remedy or not all(
                    isinstance(step, str) and step for step in remedy)):
            raise ValueError(
                f"corrective_replan.contract_malformed:{gate_id}")
        contracts.append(CorrectiveReplan(
            gate_id=gate_id,
            failure_signature=signature,
            remedy=tuple(remedy),
        ))
    return tuple(contracts)


def match_failure(
    failure_text: str, *, contracts: Sequence[CorrectiveReplan] | None = None,
) -> CorrectiveReplan | None:
    """Select a literal TEACH-1 signature contained in recorded text."""
    text = str(failure_text or "")
    matches = []
    for contract in contracts or load_contracts():
        if contract.failure_signature not in text:
            continue
        if contract.gate_id == OMISSION_GATE:
            contract = _bind_omitted_path(contract, text)
            if contract is None:
                # Any other executor admission is not a gate failure.
                return None
        matches.append(contract)
    # Ambiguous text is not authority to choose between multiple remedies.
    return matches[0] if len(matches) == 1 else None


def _path_candidates(text: str) -> list[tuple[int, int, str]]:
    """Backticked file paths, and dotted repository modules as files."""
    found = [(match.start(), match.end(), match.group(1))
             for match in _BACKTICKED_PATH.finditer(text)]
    found += [(match.start(), match.end(),
               match.group(1) + match.group(2).replace(".", "/") + ".py")
              for match in _MODULE_PATH.finditer(text)]
    return found


def omitted_path(text: str) -> str | None:
    """The one repository path the text says lies outside writable paths."""
    phrases = [match.span() for match in _OUTSIDE_WRITABLE.finditer(text)]
    candidates = _path_candidates(text)
    if not phrases or not candidates:
        return None
    _, path = min(
        (min(max(begin - end, start - stop, 0) for start, end in phrases), path)
        for begin, stop, path in candidates)
    # Absolute, dotted, and empty segments are not a repository-relative path.
    if {"", ".", ".."} & set(path.split("/")):
        return None
    if any(fnmatch(path, glob) for glob in default_guarded_paths()):
        return None
    return path


def _bind_omitted_path(
    contract: CorrectiveReplan, text: str,
) -> CorrectiveReplan | None:
    """Render the omitted path and the executor's own explanation."""
    path = omitted_path(text)
    if path is None:
        return None
    explanation = text.split(contract.failure_signature, 1)[1].strip()
    return replace(
        contract,
        remedy=tuple(step.replace("{path}", path) for step in contract.remedy),
        explanation=" ".join(explanation.split()),
    )


def covers_protected_path(
    writable_paths: Iterable[str], protected_prefixes: Sequence[str],
) -> bool:
    """Use admission's symmetric path-prefix overlap safety semantics."""
    paths = [str(path).strip().rstrip("/") for path in writable_paths]
    paths = [path for path in paths if path]
    if not paths:
        # An unbounded writable scope covers every protected path.
        return True
    for path in paths:
        for raw_prefix in protected_prefixes:
            prefix = str(raw_prefix).strip().rstrip("/")
            if (path == prefix or path.startswith(prefix + "/")
                    or prefix.startswith(path + "/")):
                return True
    return False


def turn_already_recorded(
    turns: Iterable[Mapping[str, object]], gate_id: str,
) -> bool:
    """Recognize the durable policy-authored turn carried by the lineage."""
    marker = f"{TURN_MARKER} `{gate_id}`"
    return any(
        turn.get("role") == ACTOR and marker in str(turn.get("text") or "")
        for turn in turns
    )


def _record_failed_attempt(
    service, mission_id: str, gate_id: str, error: Exception | None = None,
) -> None:
    """Leave bounded run evidence without disrupting the recovery caller."""
    try:
        row = service._mission_row(mission_id)
        code = (error.code if isinstance(error, OracleError)
                else type(error).__name__ if error is not None
                else "corrective_replan.no_successor")
        reason = (str(error) if error is not None
                  else "Planner returned a view without mission_id")
        service._event(row["run_id"], "corrective_replan.failed", {
            "gate_id": gate_id, "code": code, "reason": reason[:400],
        })
    except Exception:
        traceback.print_exc()


def attempt(service, mission_id: str, failure_text: str) -> dict | None:
    """Create one eligible successor through Planner and service absorption."""
    try:
        contract = match_failure(failure_text)
        if contract is None:
            return None
        mission = service.graph.require(mission_id)
        if covers_protected_path(
                mission_contract(dict(mission.payload)).writable_paths,
                AdmissionController.PROTECTED_ADMISSION_PREFIXES):
            return None
        row = service._mission_row(mission_id)
        conversation_id = str(row.get("conversation_id") or "")
        if not conversation_id:
            return None
        conversation = service.graph.head_of(conversation_id)
        if turn_already_recorded(
                conversation.payload.get("turns") or (), contract.gate_id):
            return None
        requested = (mission.payload.get("engine_mix") or {}).get("execution")
        explicit = requested if requested and requested != AUTO else None

        def send():
            # A retry re-reads the lineage, so a turn the timed-out attempt
            # already recorded is never sent twice.
            head = service.graph.head_of(conversation_id)
            if turn_already_recorded(head.payload.get("turns") or (), contract.gate_id):
                return {}
            planner = Planner(
                service.graph, service.transports,
                execution_engines=service._planning_execution_engines(explicit),
            )
            return planner.reply(conversation_id=head.id, user_message=contract.message, actor=ACTOR)
        try:
            # A statement timeout lost two of these on 2026-11-14 (missions
            # 01M7D39QXP and 01M7DX0F4J); retry it as other writes do.
            from .storage.pipeline_choice_service import retrying
            view = retrying(send)
        except Exception as error:
            traceback.print_exc()
            _record_failed_attempt(service, mission_id, contract.gate_id, error)
            return None
        if not view.get("mission_id"):
            _record_failed_attempt(service, mission_id, contract.gate_id)
            return None
        service._absorb_planner_view(
            view,
            supersession_cause=(
                "automatic corrective replan for TEACH-1 gate "
                f"{contract.gate_id}"),
        )
        return view
    except Exception:
        traceback.print_exc()
        return None


def should_escalate_recompose(
    service, mission_id: str, why: str, gate: Mapping[str, object], url: str,
) -> bool:
    """Replan a matching composition failure, else retain its escalation."""
    failure_text = "\n".join(str(value or "") for value in (
        why, gate.get("verification_stdout_tail"),
        gate.get("verification_stderr_tail"), gate.get("reason"),
    ))
    return (attempt(service, mission_id, failure_text) is None
            and service._should_raise_merge_blockage(url))


def finish_delivery_failure(
    service, mission_id: str, failure_text: str,
) -> None:
    """Apply policy after the caller durably records a delivery failure."""
    attempt(service, mission_id, failure_text)


def record_verification_failure(
    service, mission_id: str, *, cause: str, blocked: str,
    failure_evidence: str, cursor,
) -> None:
    """Record the existing failure transition, then apply bounded policy."""
    trigger = ("overseer_blocked" if cause == "overseer_blocked"
               else "verification_failed")
    service._observe(
        mission_id, "FAILED", trigger=trigger, cursor=cursor, blocked=blocked)
    attempt(service, mission_id, f"{blocked or ''}\n{failure_evidence or ''}")


def record_executor_incomplete(
    service, mission_id: str, *, blocked: str, cursor,
) -> None:
    """Record the executor's admission as before, then apply bounded policy."""
    service._observe(
        mission_id, "FAILED", trigger="provider_failed", cursor=cursor,
        blocked=blocked)
    attempt(service, mission_id, blocked)
