"""Versioned prompt templates with digest provenance (flight recorder M1).

Role and reviewer presets already travel as (id, version, digest) triples;
this registry extends the same discipline to the base prompt templates so
every recorded trajectory can be grouped by the exact template that
produced it, and every assembled prompt leaves a durable digest.

Contract:
- Graph payloads carry the small ref (template triple + assembled-prompt
  digest + length), never bulk text — except where an explicit payload
  decision already stores the text (executor Run payloads, planning turns).
  Review prompts embed whole diffs and stay digest-only.
- A template's text may only change together with a version bump; the
  drift gate in tests/test_prompt_registry.py pins (id, version, digest)
  so an unbumped edit cannot merge.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass


def text_digest(text: str) -> str:
    """The digest form used everywhere a prompt is referenced."""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PromptTemplate:
    id: str
    version: int
    text: str

    @property
    def digest(self) -> str:
        return text_digest(self.text)

    def ref(self) -> dict:
        return {"id": self.id, "version": self.version, "digest": self.digest}


_REGISTRY: dict[str, PromptTemplate] = {}


def register(template_id: str, version: int, text: str) -> PromptTemplate:
    """Register one template at import time.

    Re-registering the same id with identical text is a no-op (module
    reloads); different text for the same id is a programming error — the
    version bump belongs at the call site, next to the text change.
    """
    template = PromptTemplate(template_id, version, text)
    existing = _REGISTRY.get(template_id)
    if existing is not None and existing.digest != template.digest:
        raise ValueError(
            f"prompt template {template_id!r} re-registered with different "
            "text; bump the version at the register() call site")
    _REGISTRY[template_id] = template
    return template


def registered() -> dict[str, PromptTemplate]:
    """Snapshot of every registered template (drift-gate surface)."""
    return dict(_REGISTRY)


def assembled_ref(template: PromptTemplate, prompt: str, **extra) -> dict:
    """The durable provenance stamp for one assembled prompt.

    ~200 bytes: enough to group trajectories by template version and to
    verify any separately-stored prompt text, without copying bulk text
    into the append-only graph.
    """
    return {
        "template": template.ref(),
        "prompt_digest": text_digest(prompt),
        "prompt_chars": len(prompt),
        **extra,
    }
