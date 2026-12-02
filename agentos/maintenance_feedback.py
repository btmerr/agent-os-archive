"""Confirmed review corrections become evaluated candidates, never new rules."""

from .ids import content_digest

SCHEMA = "agentos.maintenance-feedback.v1"


def _text(row, key):
    value = row.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > 8000:
        raise ValueError("feedback.invalid_" + key)
    return value


def feedback_candidates(reviews, *, minimum_incidents=2):
    """Group repeated confirmed corrections across independent task families.

    Inputs are sanitized, explicitly supplied records. An adjudication is an
    observation to bind and evaluate, not permission to rewrite instructions.
    Conflicting judgments and changes to the source instruction stay visible.
    """
    if type(minimum_incidents) is not int or minimum_incidents < 2:
        raise ValueError("feedback.invalid_minimum_incidents")
    if not isinstance(reviews, list) or len(reviews) > 10000:
        raise ValueError("feedback.invalid_reviews")
    seen, groups, source_families = set(), {}, {}
    for row in reviews:
        if not isinstance(row, dict):
            raise ValueError("feedback.invalid_review")
        ident = _text(row, "review_id")
        if ident in seen:
            raise ValueError("feedback.duplicate_review")
        seen.add(ident)
        instruction = _text(row, "instruction_id")
        digest = _text(row, "instruction_digest")
        correction = _text(row, "correction")
        family = _text(row, "task_family")
        source = _text(row, "source_ref")
        if source in source_families and source_families[source] != family:
            raise ValueError("feedback.source_reused_across_task_families")
        source_families[source] = family
        kind = row.get("proposal_kind")
        if kind not in {"instruction", "skill"}:
            raise ValueError("feedback.invalid_proposal_kind")
        verdict = row.get("adjudication")
        if verdict not in {"confirmed", "rejected", "unknown"}:
            raise ValueError("feedback.invalid_adjudication")
        key = (instruction, digest, correction, kind)
        group = groups.setdefault(key, {"families": set(), "reviews": [], "rejected": False})
        if verdict == "confirmed":
            group["families"].add(family)
        group["rejected"] |= verdict == "rejected"
        group["reviews"].append({"review_id": ident, "source_ref": source,
                                 "task_family": family, "adjudication": verdict})
    candidates = []
    for (instruction, digest, correction, kind), group in sorted(groups.items()):
        families = sorted(group["families"])
        status = ("disputed" if group["rejected"] else "evaluation_candidate"
                  if len(families) >= minimum_incidents else "insufficient_evidence")
        identity = {"instruction_id": instruction, "instruction_digest": digest,
                    "correction": correction, "proposal_kind": kind}
        candidates.append({**identity, "candidate_id": content_digest(identity),
            "status": status, "independent_incident_count": len(families), "task_families": families,
            "evidence": sorted(group["reviews"], key=lambda row: row["review_id"]),
            "required_validation": ["freeze_original_task_and_instruction", "change_one_instruction_only",
                "retain_protected_acceptance", "repeat_on_held_out_task_families", "compare_outcomes_and_all_attempt_costs"],
            "promoted": False, "grants_authority": False})
    return {"schema": SCHEMA, "authority": "advisory", "minimum_incidents": minimum_incidents,
            "candidates": candidates}
