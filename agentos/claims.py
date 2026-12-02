"""Canonical product claims derived from observable enforcement facts."""

from __future__ import annotations

import importlib
import inspect
import re


LEXICON = {
    "trusted-host": {
        "mechanism": "Operator-controlled host and credentials",
        "observed": "Deployment and process ownership are operator-observed",
    },
    "write-contained": {
        "mechanism": "OS sandbox limits file writes to approved roots",
        "observed": "Out-of-bounds writes fail at the syscall boundary",
    },
    "read-contained": {
        "mechanism": "OS sandbox limits readable paths",
        "observed": "Out-of-bounds reads fail at the syscall boundary",
    },
    "egress-contained": {
        "mechanism": "Engine sandbox denies network egress while preserving its control channel",
        "observed": "Network access is disabled by the engine sandbox configuration",
    },
    "isolated": {
        "mechanism": "Write-, read-, and egress-containment are all enforced",
        "observed": "All three containment claims are independently true",
    },
    "independently-reviewed": {
        "mechanism": "Independent-engine review gate",
        "observed": "A recorded review from a different provider approves the exact diff",
    },
    "locally-integrity-checked": {
        "mechanism": "Append-only local graph hash chain",
        "observed": "The local graph chain verifies without a mismatch",
    },
    "signed": {
        "mechanism": "Cryptographic signer identity and signature verification",
        "observed": "A valid signature covers the evidence",
    },
    "externally-anchored": {
        "mechanism": "Digest committed to an independent external system",
        "observed": "The external anchor resolves to the evidence digest",
    },
}

_ENGINE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_WRITE_SANDBOX_ENGINES = frozenset({
    "claude", "grok", "kimi", "muse", "opencode",
})


def _adapter_class(engine: str):
    if not _ENGINE_RE.fullmatch(engine):
        return None
    try:
        module = importlib.import_module(f"agentos.runner.{engine}")
    except (ImportError, ModuleNotFoundError):
        return None
    for _, candidate in inspect.getmembers(module, inspect.isclass):
        if getattr(candidate, "engine_id", None) == engine:
            return candidate
    return None


def engine_claim(engine: str, *, network: bool = False) -> dict[str, str]:
    """Return adapter-declared containment, failing closed for unknown engines."""
    adapter = _adapter_class(str(engine or ""))
    write = ("write-contained"
             if adapter is not None and engine in _WRITE_SANDBOX_ENGINES
             else getattr(adapter, "claim_write", "uncontained"))
    read = getattr(adapter, "claim_read", "uncontained")
    egress = (getattr(adapter, "claim_egress_network_false", "uncontained")
              if not network else "uncontained")
    valid = {"write-contained", "read-contained", "egress-contained", "uncontained"}
    write = write if write in valid else "uncontained"
    read = read if read in valid else "uncontained"
    egress = egress if egress in valid else "uncontained"
    parts = [write, read, egress]
    summary = " · ".join(dict.fromkeys(parts))
    if adapter is not None and engine in _WRITE_SANDBOX_ENGINES and not network:
        summary += " (egress uncontained; web tools disabled)"
    return {"write": write, "read": read, "egress": egress, "summary": summary}


def evidence_claim(*, chain_healthy: bool, signed: bool = False,
                   externally_anchored: bool = False) -> dict[str, object]:
    """Describe achieved evidence without claiming absent signatures or anchors."""
    # Signing and anchoring are intentionally not implemented. Parameters make
    # the cap explicit and keep future callers from promoting on narration.
    del signed, externally_anchored
    return {"level": "locally-integrity-checked", "chain_healthy": bool(chain_healthy)}


def _integrity_observer(graph):
    """The native store's background observation, or None on SQLite."""
    observe = getattr(graph, 'integrity_observation', None)
    return observe if callable(observe) else None


def card_integrity_claim(graph) -> dict[str, object]:
    """The approval card's claim from the last completed aggregate, never a walk.

    The native store reports its background verifier's last aggregate; SQLite
    reads its cached aggregate. ``verified_at`` says how old the verdict is.
    """
    observe = _integrity_observer(graph)
    if observe is None:
        report = graph.last_verified_integrity()
    else:
        report = observe()
        if report.get('available') is not True:
            claim = evidence_claim(chain_healthy=False)
            claim.update(chain_healthy=None, verified_at=None,
                         status='integrity not yet verified')
            return claim
    claim = evidence_claim(chain_healthy=report.get('healthy') is True)
    claim['verified_at'] = report.get('verified_at')
    return claim


def mission_evidence_claim(graph, *, fast_path: bool) -> dict[str, object]:
    """Display recorded integrity without starting a workspace audit in a read."""
    observe = _integrity_observer(graph)
    if observe is None:
        chain = graph.last_verified_chain() if fast_path else graph.current_integrity()
        return evidence_claim(chain_healthy=bool(chain.get('healthy')))
    chain = observe()
    claim = evidence_claim(chain_healthy=chain.get('healthy') is True)
    if (chain.get('available') is not True
            or chain.get('healthy') is True and chain.get('stale') is not False):
        claim['chain_healthy'] = None
    return claim


def refresh_mission_evidence(graph, detail: dict) -> dict:
    """A background proof can finish without changing the mission cache key."""
    if _integrity_observer(graph) is None:
        return detail
    return {**detail, 'evidence_claim': mission_evidence_claim(graph, fast_path=False)}
