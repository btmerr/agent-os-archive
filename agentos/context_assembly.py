"""Account for supplied context without claiming visibility into a CLI's session.

Selection is opt-in. Required sections are never shortened or omitted, even
when they exceed the configured byte budget. Records contain references and
counts, not another copy of instructions, source, or tool output.
"""

from __future__ import annotations

from dataclasses import dataclass
from string import Formatter
import re

from .prompt_registry import text_digest

SCHEMA = "agentos.context-assembly.v1"
_OMISSION_NOTICE = (
    "\nOptional repository context was omitted to meet the context budget. "
    "Its source references follow; read the sources if needed:\n"
)


@dataclass(frozen=True)
class Section:
    name: str
    text: str
    source: str
    reason: str
    required: bool = True
    category: str = "instructions"
    fallback: str = ""

    def __post_init__(self):
        if not self.required and self.category != "repository_document":
            raise ValueError("context.required_category_cannot_be_optional")


def unknown(reason: str) -> dict:
    return {"status": "unknown", "reason": reason}


def measured(value: int) -> dict:
    return {"status": "observed", "value": value, "unit": "bytes"}


def section_record(section: Section, *, included: bool) -> dict:
    return {
        "name": section.name, "source": section.source,
        "reason": section.reason, "required": section.required,
        "category": section.category, "included": included,
        "selection_reason": "included" if included else "optional_byte_budget",
        "digest": text_digest(section.text), "chars": len(section.text),
        "bytes": len(section.text.encode("utf-8")),
        "tokens": unknown("no model tokenizer was applied to this section"),
    }


def settings(phase: str) -> tuple[str, int]:
    from . import policy
    return (policy.get_enum("context.selection_mode"),
            policy.get_int(f"context.{phase}_bytes"))


def _selection(sections: list[Section], budget: int) -> tuple[set[int], str]:
    kept = {i for i, section in enumerate(sections) if section.required}
    remaining = budget - sum(len(sections[i].text.encode("utf-8")) for i in kept)
    # Reserve the exact notice and source references before admitting optional
    # sections. Keeping a reference for every optional source is conservative
    # and makes the bound independent of which optional section fits.
    references = "".join(f"- {s.source}\n" for s in sections if not s.required)
    notice = _OMISSION_NOTICE + references if references else ""
    remaining -= len(notice.encode("utf-8")) + sum(
        len(s.fallback.encode("utf-8")) for s in sections if not s.required)
    for i, section in enumerate(sections):
        size = len(section.text.encode("utf-8"))
        if not section.required and size <= remaining:
            kept.add(i)
            remaining -= size
    return kept, notice


def assemble(sections: list[Section], *, phase: str,
             mode: str | None = None, budget: int | None = None) -> tuple[str, dict]:
    """Return supplied text and its compact, byte-exact accounting record."""
    if mode is None or budget is None:
        configured_mode, configured_budget = settings(phase)
        mode = configured_mode if mode is None else mode
        budget = configured_budget if budget is None else budget
    if mode not in {"observe", "selective"}:
        raise ValueError("context.selection_mode_invalid")
    if not isinstance(budget, int) or isinstance(budget, bool) or budget < 0:
        raise ValueError("context.byte_budget_invalid")
    kept, notice = set(range(len(sections))), ""
    original = "".join(section.text for section in sections)
    if mode == "selective" and len(original.encode("utf-8")) > budget:
        kept, notice = _selection(sections, budget)
    omitted = len(sections) - len(kept)
    selected = [section if i in kept else _fallback(section)
                for i, section in enumerate(sections) if i in kept or section.fallback]
    if omitted:
        selected.append(Section("omission_notice", notice, SCHEMA,
                                "explain omission and retain retrieval references"))
    prompt = "".join(section.text for section in selected)
    records = [section_record(s, included=i in kept) for i, s in enumerate(sections)]
    records += [section_record(_fallback(s), included=True)
                for i, s in enumerate(sections) if i not in kept and s.fallback]
    if omitted:
        records.append(section_record(selected[-1], included=True))
    required_bytes = sum(r["bytes"] for r in records if r["required"])
    return prompt, {
        "schema": SCHEMA, "phase": phase, "mode": mode, "budget_bytes": budget,
        "prompt_digest": text_digest(prompt), "prompt_bytes": len(prompt.encode("utf-8")),
        "candidate_bytes": len(original.encode("utf-8")),
        "required_bytes": required_bytes, "omitted_sections": omitted,
        "budget_status": "required_over_budget" if required_bytes > budget else
                         "over_budget" if len(prompt.encode("utf-8")) > budget else "within_budget",
        "recovery": ("Required context was preserved. Use a fresh phase or explicitly "
                     "increase its budget; do not truncate requirements."
                     if required_bytes > budget else None),
        "sections": records,
        "scope": "Agent OS supplied text only; CLI-managed context is not included",
    }


def _fallback(section: Section) -> Section:
    return Section(section.name + ".placeholder", section.fallback, section.source,
                   "placeholder for omitted optional content", category="omission_notice")


def reference(template, prompt: str, *, sections: list[Section] | None = None, **extra) -> dict:
    """Opt-in accounting at planning/execution/review call sites only."""
    from .prompt_registry import assembled_ref
    phase = ("planning" if template.id.startswith("oracle.") else
             "review" if template.id.startswith("review.") else "execution")
    if "context" not in extra:
        fragments = list(sections or [])
        prefix = "".join(s.text for s in fragments)
        if prefix and prompt.startswith(prefix):
            fragments.append(Section("required_addenda", prompt[len(prefix):], template.digest,
                                     "required criteria, frontier and browser evidence"))
        else:
            fragments = [Section("supplied_prompt", prompt, template.digest,
                         "required supplied prompt; section detail unavailable")]
        _, extra["context"] = assemble(fragments, phase=phase)
    return assembled_ref(template, prompt, **extra)


def format_sections(template: str, values: dict[str, str], *, source: str,
                    category: str = "task", field_categories: dict | None = None) -> list[Section]:
    """Preserve str.format output while attributing literals and substitutions."""
    sections = []
    for index, (literal, field, spec, conversion) in enumerate(Formatter().parse(template)):
        if literal:
            sections.append(Section(f"instructions.{index}", literal, source,
                                    "required template instructions"))
        if field is not None:
            value = values[field]
            if conversion:
                value = Formatter().convert_field(value, conversion)
            text = Formatter().format_field(value, spec)
            sections.append(Section(f"{field}.{index}", text, f"{source}#{field}",
                                    "required field", category=(field_categories or {}).get(field, category)))
    return sections


def percent_sections(template: str, values: dict[str, str], *, source: str) -> list[Section]:
    """Attribute the existing named-%s review templates without changing text."""
    sections, position = [], 0
    for index, match in enumerate(re.finditer(r"%\(([^)]+)\)s|%%", template)):
        literal = template[position:match.start()]
        sections.append(Section(f"instructions.{index}", literal, source, "required review instructions"))
        field = match.group(1)
        if field is None:
            sections.append(Section(f"percent.{index}", "%", source, "literal percent"))
        else:
            category = "task" if field in {"mission", "success_criteria"} else "evidence"
            sections.append(Section(f"{field}.{index}", str(values[field]), f"{source}#{field}",
                                    "required review field", category=category))
        position = match.end()
    sections.append(Section("instructions.tail", template[position:], source, "required review instructions"))
    return sections


def projection(reference: dict) -> dict:
    """Reject malformed or differently bound manifests rather than invent sizes."""
    if not isinstance(reference, dict):
        return unknown("prompt reference was not recorded as an object")
    manifest = reference.get("context")
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
        return unknown("section accounting was not recorded for this prompt")
    if manifest.get("prompt_digest") != reference.get("prompt_digest"):
        return unknown("section accounting does not match the recorded prompt")
    if not _valid_manifest(manifest):
        return unknown("section accounting has invalid budget or phase measurements")
    sections = manifest.get("sections")
    if not isinstance(sections, list) or not all(_valid_record(r) for r in sections):
        return unknown("section accounting has invalid section measurements")
    total = sum(r["bytes"] for r in sections if r["included"])
    if manifest.get("prompt_bytes") != total:
        return unknown("section bytes do not sum to the supplied prompt")
    return {"status": "observed", **manifest}


def _valid_manifest(manifest: dict) -> bool:
    fields = ("prompt_bytes", "candidate_bytes", "required_bytes", "budget_bytes", "omitted_sections")
    numbers_valid = all(isinstance(manifest.get(k), int) and not isinstance(manifest[k], bool)
                        and manifest[k] >= 0 for k in fields)
    return (numbers_valid and manifest.get("phase") in {"planning", "execution", "review"}
            and manifest.get("mode") in {"observe", "selective"}
            and manifest.get("budget_status") in {"within_budget", "over_budget", "required_over_budget"})


def _valid_record(record: object) -> bool:
    if not isinstance(record, dict):
        return False
    size = record.get("bytes")
    return (isinstance(size, int) and not isinstance(size, bool) and size >= 0
            and isinstance(record.get("included"), bool)
            and isinstance(record.get("required"), bool)
            and isinstance(record.get("category"), str))
