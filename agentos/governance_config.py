"""The configuration that governs a run, as one digest (roadmap E07).

Approval binds a mission's exact digest and base commit, and the approval
binding already records the policy version it was issued under. This module
adds the other privileged configuration a launched engine is governed by:
the role presets that become its instructions, the MCP tool schemas an agent
can call, the routing policy that picks its engine and model, and the engine
adapter source that launches it. The binding records each component's
SHA-256 and their combined digest when a
card is issued, so the evidence shows what governed the approval, and a
mission launch is refused (``approval.governance_changed``) when any of them
changed since: an altered tool schema, rule or adapter cannot inherit the
approval. Only recorded components bind an approval, so adding a component
does not invalidate older cards. Reports also show newly governed components
as unbound. Evaluation evidence binds the entire current snapshot.

Repository rules (AGENTS.md, CLAUDE.md, skills) are pinned by the approved
base commit already. Engine CLI versions are not enforced here.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .ids import content_digest

ROOT = Path(__file__).resolve().parent
MODEL_ADAPTERS = ("adapter.py", "claude.py", "codex.py", "grok.py", "hermes.py",
                  "kimi.py", "muse.py", "opencode.py")


def _file(name: str) -> str:
    try:
        return hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
    except OSError:
        return "unavailable"


def _mcp_tools() -> str:
    from .mcp import TOOLS
    return hashlib.sha256(json.dumps(TOOLS, sort_keys=True, default=str).encode()).hexdigest()


def _model_adapters() -> str:
    digest = hashlib.sha256()
    try:
        for name in sorted(MODEL_ADAPTERS):
            digest.update((ROOT / "runner" / name).read_bytes())
    except OSError:
        return "unavailable"
    return digest.hexdigest()


def snapshot() -> dict:
    """Each governed component's SHA-256 and their one combined digest."""
    components = {"role_presets": _file("role_presets.json"), "mcp_tools": _mcp_tools(),
                  "routing_policy": _file("routing_policy.json"), "model_adapters": _model_adapters()}
    return {"components": components, "digest": content_digest(components)}


def changed(recorded: dict, current: dict) -> list[str]:
    """Recorded components whose digest differs or is now missing."""
    before, after = recorded.get("components") or {}, current.get("components") or {}
    return sorted(name for name in before if name not in after or before[name] != after[name])


def report(recorded: dict, current: dict) -> dict:
    """Digests and binding status for every recorded or current component."""
    before, after = recorded.get("components") or {}, current.get("components") or {}
    moved = changed(recorded, current)
    return {name: {"recorded": before.get(name), "current": after.get(name),
                   "status": "unbound" if name not in before else
                   "changed" if name in moved else "unchanged"}
            for name in sorted(set(before) | set(after))}
