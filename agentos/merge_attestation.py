"""In-toto attestation of one delivered mission, carried by its PR body.

At delivery the PR body gains one section holding an in-toto Statement v1
whose subject is the reviewed head commit and whose predicate names the
graph facts behind it: mission, spec digest, base and head, engine and
model, prompt template refs, adapter-declared containment, verification and
binding-review evidence ids, and the approving Answer. The statement holds
refs only — never prompt text, diffs or command output.

At merge the squash body gains Assisted-by and Agent-OS-* trailers that
point to that statement, but only when the section parses and its stated
digest matches the embedded statement.

Both halves fail open: building never blocks a delivery (``pr_section``
logs one line and returns nothing) and ``squash_body`` falls back to the
body merges always used. The statement is unsigned; it is checkable
against the graph, not against a key.
"""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING

from .audit_package import _canonical, _digest
from .bundles import (
    approval_decision, collect_mission_bundle, is_binding_review,
    verification_evidence,
)
from .claims import engine_claim
from .graph import Node
from .mission import mission_digest
from .mission_contract import mission_contract

if TYPE_CHECKING:
    from .storage.project_graph import ProjectGraph

STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
PREDICATE_TYPE = "https://agentos.dev/attestation/delivery/v1"
SECTION_HEADING = "### Agent OS attestation"
BUILD_FAILED = "merge_attestation.build_failed"

_HEADING = re.compile(r"^### Agent OS attestation[ \t]*$", re.M)
_DIGEST_LINE = re.compile(r"^Statement digest: `sha256:([0-9a-f]{64})`[ \t]*$", re.M)
_FENCE = re.compile(r"^```json\n(.*?)^```[ \t]*$", re.M | re.S)
_TRAILER_VALUE = re.compile(r"[\x21-\x7e]+")
_LOG = logging.getLogger(__name__)


def statement_digest(statement: dict) -> str:
    """Hex sha256 of the statement's canonical JSON."""
    return _digest(_canonical(statement))


def _template_ref(role: str, prompt_ref: object) -> list[dict]:
    """One template triple plus assembled-prompt digest, or nothing."""
    ref = prompt_ref if isinstance(prompt_ref, dict) else {}
    template = ref.get("template")
    if not isinstance(template, dict):
        return []
    return [{
        "role": role, "id": template.get("id"),
        "version": template.get("version"), "digest": template.get("digest"),
        "prompt_digest": ref.get("prompt_digest"),
    }]


def _approval(bundle) -> dict:
    found = approval_decision(bundle)
    decision, answer = found if found is not None else (None, None)
    return {
        "decision_id": decision.id if decision is not None else None,
        "answer_id": answer.id if answer is not None else None,
        "principal": answer.payload.get("approver") if answer is not None else None,
    }


def build_statement(
    graph: ProjectGraph, mission_id: str, payload: dict, run: Node, head: str, *,
    fast_path: bool = False,
) -> dict:
    """Assemble the delivery statement from recorded graph facts only."""
    bundle = collect_mission_bundle(graph, mission_id)
    run_bundle = next(item for item in bundle.runs if item.run.id == run.id)
    reviews = [] if fast_path else [
        node for node in run_bundle.reviews if is_binding_review(node.payload)]
    evidence = [] if fast_path else verification_evidence(run_bundle.evidence)
    repository = mission_contract(payload).repository
    engine = str(run.payload.get("engine") or payload.get("engine") or "codex")
    model = run.payload.get("effective_model") or payload.get("model")
    predicate = {
        "mission_id": mission_id,
        "spec_digest": mission_digest(payload),
        "run_id": run.id,
        "base_commit": str(repository.base_commit or ""),
        "head_commit": head,
        "engine": engine,
        "model": str(model) if model else None,
        "prompt_templates": _template_ref("executor", run.payload.get("prompt_ref")) + [
            ref for node in reviews
            for ref in _template_ref("review", node.payload.get("prompt_ref"))],
        "containment": engine_claim(engine, network=bool(payload.get("network"))),
        "workflow": "fast_path" if fast_path else "reviewed",
        "verification_evidence": [node.id for node in evidence],
        "reviews": [{
            "id": node.id, "approve": node.payload.get("approve") is True,
            "outcome": node.payload.get("outcome"),
        } for node in reviews],
        "approval": _approval(bundle),
    }
    return {
        "_type": STATEMENT_TYPE,
        "subject": [{"name": str(repository.slug or mission_id),
                     "digest": {"gitCommit": head}}],
        "predicateType": PREDICATE_TYPE,
        "predicate": predicate,
    }


def render_section(statement: dict) -> str:
    """The PR body section: heading, stated digest, fenced canonical JSON."""
    return "\n".join([
        "", "", SECTION_HEADING, "",
        "An in-toto Statement v1 for the delivered head, built from Agent OS "
        "graph facts (refs only, unsigned).", "",
        f"Statement digest: `sha256:{statement_digest(statement)}`", "",
        "```json", _canonical(statement).decode().rstrip("\n"), "```",
    ])


def pr_section(
    graph: ProjectGraph, mission_id: str, payload: dict, run: Node, head: str, *,
    fast_path: bool = False,
) -> str:
    """The section to append to a PR body, or "" when it cannot be built.

    This is the never-block seam: any failure is logged once and delivery
    proceeds with exactly the body it would have had without attestation.
    """
    try:
        return render_section(build_statement(
            graph, mission_id, payload, run, head, fast_path=fast_path))
    except Exception as exc:  # fail open: attestation never blocks delivery
        _LOG.warning("%s mission=%s error=%s", BUILD_FAILED, mission_id,
                     type(exc).__name__)
        return ""


def parse_section(body: str) -> tuple[dict, str] | None:
    """Read the last attestation section back as (statement, stated digest)."""
    text = str(body or "").replace("\r\n", "\n")
    headings = list(_HEADING.finditer(text))
    if not headings:
        return None
    tail = text[headings[-1].end():]
    stated, fence = _DIGEST_LINE.search(tail), _FENCE.search(tail)
    if stated is None or fence is None:
        return None
    try:
        statement = json.loads(fence.group(1))
    except ValueError:
        return None
    if not isinstance(statement, dict) or statement.get("_type") != STATEMENT_TYPE:
        return None
    return statement, stated.group(1)


def _trailers(observed_body: str) -> str:
    parsed = parse_section(observed_body)
    if parsed is None or statement_digest(parsed[0]) != parsed[1]:
        return ""
    predicate = parsed[0]["predicate"]
    values = [
        ("Assisted-by", f"{predicate['engine']}:{predicate.get('model') or 'unknown'}"),
        ("Agent-OS-Mission", str(predicate["mission_id"])),
        ("Agent-OS-Attestation", f"sha256:{parsed[1]}"),
    ]
    if not all(_TRAILER_VALUE.fullmatch(value) for _, value in values):
        return ""
    return "\n".join(f"{key}: {value}" for key, value in values)


def squash_body(observed_body: str, url: str) -> str:
    """Today's squash body, plus trailers when a verified statement is present.

    Never raises: a missing, malformed or digest-mismatched section leaves
    the body exactly as merges have always sent it.
    """
    body = f"{observed_body}\n\n{url}" if observed_body else url
    try:
        trailers = _trailers(observed_body)
    except Exception:  # fail open: a bad section never blocks a merge
        return body
    return f"{body}\n\n{trailers}" if trailers else body
