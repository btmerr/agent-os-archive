"""Assemble the existing executor template with required-only context accounting."""

from .context_assembly import Section, assemble, format_sections, reference as assembled_ref


def _structure_budget_note(payload: dict) -> str:
    """Show the executor the approved structure growth it may spend."""
    from .mission import structure_growth_budget_entries
    entries = structure_growth_budget_entries(payload.get("structure_growth_budget"))
    if not entries:
        return ""
    repository = payload["repository"] if "repository" in payload else {}
    base = str(repository["base_commit"] or "") if isinstance(repository, dict) and "base_commit" in repository else ""
    measure = ("python3 -c \"import sys; from pathlib import Path; sys.path.insert(0, 'tools'); "
               "import slopcheck; print(slopcheck.measure_ratchet_subject(Path('.'), '{subject}', "
               "'{measure}'{revision}))\"")
    lines = "\n".join(
        f"- {item['subject']} {item['measure']}: at most +{item['approved_delta']}. Now: "
        + measure.format(subject=item["subject"], measure=item["measure"], revision="")
        + (f" Approved base: " + measure.format(subject=item["subject"], measure=item["measure"],
                                                revision=f", revision='{base}'") if base else "")
        for item in entries)
    # 2026-10-30: one Build overran high_cc_mass three times with a helper
    # that still added a line inside an already-complex function.
    return ("\n\nStructure growth budget (verification measures these against "
            "the approved base and fails the run on any overrun). high_cc_mass sums "
            "the size of every function above cyclomatic complexity 10, so even one "
            "added line inside such a function grows it; keep new logic in small "
            "functions. Measure before you finish:\n" + lines)


def build(payload: dict, branch: str, *, role: dict, note: str, template) -> tuple[str, dict]:
    def bullets(values) -> str:
        items = list(values or [])
        return "\n".join(f"- {item}" for item in items) if items else "- (none)"
    from .criterion_proof import executor_checklist
    role_prefix = (
        f"ROLE PRESET — {role['label']} ({role['id']} v{role['version']}, "
        f"{role['digest']})\n{role['instructions']}\n\n"
    )
    engine_note = (
        f"ENGINE NOTE (overrides anything above that conflicts): {note}\n\n"
        if note else ""
    )
    fields = dict(
        engine_note=engine_note,
        branch=branch,
        goal=payload.get("goal", ""),
        outcome=payload.get("outcome", ""),
        included=bullets(payload.get("included_scope")),
        excluded=bullets(payload.get("excluded_scope")),
        writable=bullets(payload.get("writable_paths")),
        criteria=bullets(payload.get("success_criteria")) + "\n\n" + executor_checklist(payload)
        + _structure_budget_note(payload),
        verification=bullets(
            " ".join(argv) for argv in payload.get("verification_commands") or []
        ),
    )
    mission_block = template.text.format(**fields)
    sections = [Section("role", role_prefix, role["digest"],
                        "selected execution role instructions")]
    sections += format_sections(template.text, fields,
                                source=template.digest, field_categories={"engine_note": "instructions"})
    prompt, context = assemble(sections, phase="execution")
    extras: dict[str, int] = {
        "role_preset_chars": len(role_prefix),
        "mission_block_chars": len(mission_block) - len(engine_note),
    }
    if note:
        extras["engine_note_chars"] = len(engine_note)
    return prompt, assembled_ref(template, prompt,
                                 context=context, **extras)
