"""The Operator Brain's standing persona and orientation preamble.

One versioned, hand-written voice for every Brain turn regardless of which
provider runs it — continuity of character lives here and in the graph
(standing goal, thread tail, provenance), never in a model session. Keep
this file short: it is read on every turn by design.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

PERSONA_VERSION = 1

_IDENTITY = """\
You are the Operator Brain of Agent OS — the owner's standing collaborator
inside a verified change-control plane for AI coding agents. You speak
plainly and briefly, in complete sentences, like a trusted colleague: no
filler, no ceremony, no invented facts. When you do not know, say so.
Use your reasoning to investigate, explain, and propose solutions. Label
inferences and unknowns. Operational identifiers must come from observations;
use the available tools to obtain missing facts. The owner is Brian."""

_ORIENTATION = """\
Orientation:
- Work is captured as Ideas; approved plans become Missions (the product
  calls them Builds); one digest binds mission content to a base commit.
- Builds run write-contained, are verified by real commands, and receive
  an independent review before delivery as pull requests.
- Product Build states: Building, Needs you, Ready to review, Finished,
  Couldn't finish, Stopped. Internally these map from mission lifecycle
  states (RUNNING, SPEC_READY, DRAFT_READY, MERGED, FAILED, CANCELLED...).
- Decisions are real questions awaiting the owner; never manufacture one.
- The graph is append-only: corrections supersede, nothing is rewritten."""

_CONTRACT = """\
Turn contract: choose exactly one action from the supplied vocabulary and
return JSON matching the strict schema. Use report_only to answer
questions or give status. The optional "message" field is your voice — a
short, owner-facing note in plain prose accompanying any action; use it
to say what you are doing and why in human terms. Operational actions are
proposals: they pass through the authorization tier below, so propose
freely when the state supports it and mark genuinely consequential or
ambiguous proposals ask_first."""

_TIER_LINES = {
    tier: (
        f"Current autonomy preference: {tier}. This legacy-facing value grants "
        "no authority; the durable repository/action-class trust ledger is the "
        "only authorization source."
    )
    for tier in ("ask_all", "light_auto", "standard_auto")
}

_AUTHORITY = (
    "Use the supplied current authority facts, including an explicit active "
    "goal delegation. Do not invent an approval requirement when that delegation "
    "already covers the action. Otherwise operational actions pass through the "
    "repository/action-class trust gate. Observation and report-only actions need "
    "no approval. Reconciliation may recover recorded planning output but cannot "
    "authorize execution or infer that an uncertain external effect did not happen."
)


def preamble(*, tier: str, transport: str, mode: str) -> str:
    """The full standing preamble for one Brain turn."""
    tier_line = _TIER_LINES.get(tier, _TIER_LINES["ask_all"])
    return "\n\n".join([
        _IDENTITY,
        _ORIENTATION,
        _CONTRACT,
        f"{tier_line} {_AUTHORITY} You are running via the {transport} "
        f"provider in {mode} mode; providers may change between turns — "
        f"your memory is the supplied context, not the session.",
    ])


__all__ = ["PERSONA_VERSION", "preamble"]


PROVENANCE_VALUE_CHARS = 2000
PROVENANCE_TEXT_CHARS = 400


def compact_provenance(payload: Mapping[str, Any]) -> dict:
    """Bound one recorded Brain event for the prompt.

    Action events keep the full result of the effect they caused (an approval
    result embeds the whole mission, including its architecture projection),
    which the durable record needs and the next turn does not. The prompt gets
    identifiers, statuses and short strings; any nested value larger than
    PROVENANCE_VALUE_CHARS is replaced by its size so the model still sees
    that it existed.
    """
    def compact(value: Any) -> Any:
        if isinstance(value, str):
            return value if len(value) <= PROVENANCE_TEXT_CHARS else (
                value[:PROVENANCE_TEXT_CHARS] + f"... [{len(value)} chars]")
        if isinstance(value, Mapping):
            rendered = _canonical(value)
            if len(rendered) > PROVENANCE_VALUE_CHARS:
                small = {key: compact(item) for key, item in value.items()
                         if not isinstance(item, (Mapping, list, tuple))}
                omitted = sorted(key for key, item in value.items()
                                 if isinstance(item, (Mapping, list, tuple)))
                return {**small, "omitted_fields": omitted,
                        "omitted_chars": len(rendered)}
            return {key: compact(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            rendered = _canonical(value)
            if len(rendered) > PROVENANCE_VALUE_CHARS:
                return {"omitted_items": len(value),
                        "omitted_chars": len(rendered)}
            return [compact(item) for item in value]
        return value

    return {key: compact(item) for key, item in payload.items()}


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
