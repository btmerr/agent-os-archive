"""Requirement coverage: a queued Idea closes only when its whole scope ships.

The 2026-11-06 backlog audit found 30 of 46 pursued roadmap Ideas retired
after one piece merged (corpus/plans/2026-11-06-planning-overhaul.md). The
first planning turn now records the Idea's full scope as numbered
requirements, every Mission names the requirements it delivers in ``covers``,
and a merge marks them delivered. While any requirement is open the Idea
returns to the queue carrying the fixed list instead of being retired.
Missions planned without requirements keep the earlier close-out.
"""
from __future__ import annotations

import re

REQUIREMENT_ID = re.compile(r"R[1-9][0-9]{0,2}\Z")
MAX_REQUIREMENTS = 40
MAX_TEXT = 1000
#: A split names its requirement at the start of each part's text.
SPLIT_PART = re.compile(r"Part of (R[1-9][0-9]{0,2}):\s*\S")
MIN_SPLIT_PARTS, MAX_SPLIT_PARTS = 2, 8


class RequirementsError(ValueError):
    """A requirements list or coverage claim failed closed."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _order(identity: str) -> int:
    return int(identity[1:]) if REQUIREMENT_ID.match(str(identity)) else 10 ** 6


def normalize(value) -> list[dict] | None:
    """The validated ``[{id, text}]`` list, or None when none was given."""
    if value is None:
        return None
    if not isinstance(value, list) or not value or len(value) > MAX_REQUIREMENTS:
        raise RequirementsError("requirements.invalid")
    seen: set[str] = set()
    result = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {"id", "text"}:
            raise RequirementsError("requirements.invalid")
        identity, text = item["id"], item["text"]
        if (not isinstance(identity, str) or not REQUIREMENT_ID.match(identity)
                or identity in seen):
            raise RequirementsError("requirements.id_invalid")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
            raise RequirementsError("requirements.text_invalid")
        seen.add(identity)
        result.append({"id": identity, "text": text.strip()})
    return result


def coerce(value) -> list[dict] | None:
    """A model's requirements as id/text objects, numbering a plain string list."""
    if value == []:
        return None
    if isinstance(value, list) and value and all(isinstance(item, str) for item in value):
        value = [{"id": f"R{index}", "text": item} for index, item in enumerate(value, 1)]
    return normalize(value)


def ledger(payload) -> tuple[list[dict], list[str]]:
    """The recorded requirements and the delivered ids a payload carries."""
    requirements = payload.get("requirements") if isinstance(payload, dict) else None
    if not isinstance(requirements, list) or not requirements:
        return [], []
    known = {item.get("id") for item in requirements if isinstance(item, dict)}
    delivered = {identity for identity in payload.get("delivered_requirements") or ()
                 if identity in known}
    return list(requirements), sorted(delivered, key=_order)


def deferred(payload) -> list[dict]:
    """Requirements deferred with a reason: never delivered, no longer holding the Idea open."""
    requirements = payload.get("requirements") if isinstance(payload, dict) else None
    known = {item.get("id") for item in requirements or () if isinstance(item, dict)}
    return [dict(item) for item in payload.get("deferred_requirements") or ()
            if isinstance(item, dict) and item.get("id") in known] if known else []


def open_ids(requirements: list[dict], delivered, deferred_ids=()) -> list[str]:
    done = set(delivered) | set(deferred_ids)
    return [item["id"] for item in requirements if item["id"] not in done]


def remaining(payload) -> list[str]:
    """Requirement ids still open on an Idea or Mission payload."""
    requirements, delivered = ledger(payload)
    return open_ids(requirements, delivered, [item["id"] for item in deferred(payload)])


def split(payload: dict, proposed) -> tuple[list[dict], list[dict]] | None:
    """The fixed ledger after the planner splits one open requirement, or None.

    A fixed list never changes, with one exception: a planner may split one
    open requirement too large for one mission into 2 to 8 parts appended
    after the last id, each text starting "Part of Rk:". The parts carry the
    requirement, and Rk is deferred with a reason naming them, so the Idea
    stays open until every part is delivered. A list no longer than the
    recorded one is not a split (None); a longer list that breaks the rule
    raises. 2026-11-09: one SQLite retirement requirement named 15 test
    modules for a 6-file mission, and the planner had no legal answer.
    """
    requirements, _ = ledger(payload)
    proposed = normalize(proposed) if proposed is not None else None
    if not requirements or proposed is None or len(proposed) <= len(requirements):
        return None
    if proposed[:len(requirements)] != requirements:
        raise RequirementsError("requirements.split_changes_recorded")
    parts = proposed[len(requirements):]
    if not MIN_SPLIT_PARTS <= len(parts) <= MAX_SPLIT_PARTS:
        raise RequirementsError("requirements.split_part_count")
    matches = [SPLIT_PART.match(item["text"]) for item in parts]
    targets = {match.group(1) for match in matches if match}
    if not all(matches) or len(targets) != 1:
        raise RequirementsError("requirements.split_parts_unlabelled")
    target = targets.pop()
    if target not in remaining(payload):
        raise RequirementsError("requirements.split_not_open")
    last = max(_order(item["id"]) for item in requirements)
    ids = [item["id"] for item in parts]
    if ids != [f"R{last + index}" for index in range(1, len(parts) + 1)]:
        raise RequirementsError("requirements.split_ids")
    later = deferred(payload) + [{"id": target, "reason": f"split into {', '.join(ids)}", "by": "planner"}]
    return proposed, sorted(later, key=lambda item: _order(item["id"]))


def idea_fields(idea_payload) -> dict:
    """The fixed ledger a re-planned Idea hands its planning Conversation."""
    requirements, delivered = ledger(idea_payload)
    if not requirements:
        return {}
    later = deferred(idea_payload)
    return {"requirements": requirements, "delivered_requirements": delivered,
            **({"deferred_requirements": later} if later else {}),
            "requirements_fixed": True}


def conversation_fields(conversation_payload: dict, parsed: dict) -> dict:
    """Requirements a planning Conversation carries after this turn.

    A fixed ledger from a partly delivered Idea never changes. Otherwise the
    turn's own list, when given, replaces the earlier one: the scope may be
    refined until a piece of it merges."""
    fixed = bool(conversation_payload.get("requirements_fixed"))
    if not fixed and parsed.get("requirements") is not None:
        return {"requirements": normalize(parsed["requirements"])}
    requirements, delivered = ledger(conversation_payload)
    if not requirements:
        return {}
    later = deferred(conversation_payload)
    if fixed:
        try:
            applied = split(conversation_payload, parsed.get("requirements"))
        except RequirementsError:
            applied = None  # structural_problems names the broken rule
        if applied is not None:
            requirements, later = applied
    return {"requirements": requirements,
            **({"delivered_requirements": delivered} if delivered else {}),
            **({"deferred_requirements": later} if later else {}),
            **({"requirements_fixed": True} if fixed else {})}


def mission_fields(conversation_payload: dict, parsed: dict) -> dict:
    """The ledger a Mission carries: the requirements and earlier deliveries."""
    fields = conversation_fields(conversation_payload, parsed)
    if not fields.get("requirements"):
        return {}
    return {"requirements": fields["requirements"],
            **({key: fields[key] for key in ("delivered_requirements", "deferred_requirements")
                if fields.get(key)})}


def prompt_block(requirements: list[dict], delivered, deferred_ids=()) -> str:
    """The fixed requirements of a partly delivered Idea, for its next plan."""
    done, later = set(delivered), set(deferred_ids)
    lines = [
        "Recorded requirements for this idea. They are fixed: keep requirements "
        "null and do not restate them. Earlier missions delivered the ones marked "
        "delivered. Plan the next piece: mission.covers lists only open ids, and "
        "each one it lists must be fully delivered by this mission's success criteria. "
        "One exception: when an open requirement is too large for one mission, split it "
        "instead of asking. Return requirements as this list unchanged, followed by 2 to "
        f"{MAX_SPLIT_PARTS} parts numbered after the last id, each text starting "
        "\"Part of Rk:\" and naming the share of Rk it delivers, so the parts together "
        "deliver all of Rk. Then cover only the parts this mission delivers.",
    ]
    lines += [f"{item['id']} [{'delivered' if item['id'] in done else 'deferred' if item['id'] in later else 'open'}]: "
              f"{item['text']}" for item in requirements]
    return "\n".join(lines)


def readiness(payload: dict) -> dict | None:
    """The coverage verdict for a Mission that carries requirements, else None."""
    requirements, delivered = ledger(payload)
    if not requirements:
        return None
    covers = payload.get("covers")
    later = [item["id"] for item in deferred(payload)]
    remaining = open_ids(requirements, delivered, later)
    known = {item["id"] for item in requirements}
    evidence = {"covers": covers, "open": remaining, "delivered": delivered}
    if not isinstance(covers, list) or not covers:
        problem = ("set mission.covers to the open requirement ids this mission fully "
                   f"delivers; open: {', '.join(remaining)}")
    elif unknown := [str(item) for item in covers if item not in known]:
        problem = f"mission.covers names unknown requirements {', '.join(unknown)}"
    elif done := [item for item in covers if item in set(delivered) | set(later)]:
        problem = (f"mission.covers names requirements already delivered or deferred: "
                   f"{', '.join(done)}; cover only open ones: {', '.join(remaining)}")
    else:
        problem = None
    return {"status": "blocked" if problem else "passed", "evidence": evidence,
            "remedy": problem}


def close_out_state(mission_payload: dict, head_payload: dict) -> dict | None:
    """Requirement coverage once this Mission's work counts, or None for legacy work."""
    requirements, planned = ledger(mission_payload)
    if not requirements:
        return None
    known = {item["id"] for item in requirements}
    _, recorded = ledger({**dict(head_payload), "requirements": requirements})
    covers = {item for item in mission_payload.get("covers") or () if item in known}
    delivered = sorted(set(planned) | set(recorded) | covers, key=_order)
    later = {item["id"]: item for item in deferred(mission_payload)}
    later.update({item["id"]: item for item in deferred({**dict(head_payload), "requirements": requirements})})
    later = [later[key] for key in sorted(later, key=_order) if key not in delivered]
    return {"requirements": requirements, "delivered": delivered, "deferred": later,
            "open": open_ids(requirements, delivered, [item["id"] for item in later]),
            "covers": sorted(covers, key=_order)}


def defer_payload(head_payload: dict, ids: list[str], reason: str, actor: str) -> dict:
    """The Idea revision that defers open requirements with a visible reason."""
    requirements, delivered = ledger(head_payload)
    current = {item["id"]: item for item in deferred(head_payload)}
    still_open = set(remaining(head_payload))
    if not requirements or not ids or any(item not in still_open for item in ids):
        raise RequirementsError("requirements.defer_not_open")
    if not isinstance(reason, str) or not reason.strip():
        raise RequirementsError("requirements.defer_reason_required")
    current.update({item: {"id": item, "reason": reason.strip()[:500], "by": actor}
                    for item in ids})
    later = [current[key] for key in sorted(current, key=_order)]
    return {**dict(head_payload), "deferred_requirements": later,
            "open_requirements": open_ids(requirements, delivered, list(current))}


def structural_problems(conversation_payload: dict, parsed: dict, mission_payload: dict) -> list[str]:
    """Requirement problems that block any proposal, in every repository.

    A queued Idea's first proposal must record the whole scope; a Mission
    with requirements must cover open ones. Without this a merge outside the
    readiness-gated repository could requeue the same open list forever."""
    if conversation_payload.get("requirements_fixed") and parsed.get("requirements") is not None:
        try:
            split(conversation_payload, parsed["requirements"])
        except RequirementsError as exc:
            return [f"to split a requirement, return the recorded requirements unchanged followed by "
                    f"{MIN_SPLIT_PARTS} to {MAX_SPLIT_PARTS} parts numbered after the last id, each text "
                    f"starting \"Part of Rk:\" for one open requirement ({exc.code})"]
    if (parsed.get("proposal_source") == "model" and conversation_payload.get("work_binding")
            and not ledger(mission_payload)[0]):
        return ["record the idea's complete scope in requirements (R1..Rn) and set "
                "mission.covers to the ids this mission fully delivers"]
    verdict = readiness(mission_payload)
    return [verdict["remedy"]] if verdict and verdict["status"] == "blocked" else []


def requeue_payload(head_payload: dict, mission_id: str, state: dict, *,
                    status: str = "queued") -> dict:
    """The Idea revision recording a merge's delivery; queued while any stay open."""
    delivered, remaining = state["delivered"], state["open"]
    note = (f"Partly delivered: mission {mission_id} merged. "
            f"{len(delivered)} of {len(state['requirements'])} requirements delivered; "
            f"open: {', '.join(remaining)}." if remaining else
            f"All {len(state['requirements'])} requirements delivered or deferred; "
            f"the last by mission {mission_id}.")
    return {
        **dict(head_payload), "status": status,
        "requirements": state["requirements"],
        "delivered_requirements": delivered,
        **({"deferred_requirements": state["deferred"]} if state.get("deferred") else {}),
        "open_requirements": remaining,
        "delivery_source_mission": mission_id,
        "delivery_note": note,
    }


__all__ = [
    "REQUIREMENT_ID", "RequirementsError", "close_out_state", "coerce",
    "conversation_fields", "defer_payload", "deferred", "idea_fields", "ledger",
    "mission_fields", "normalize", "open_ids", "prompt_block", "readiness", "remaining",
    "requeue_payload", "split", "structural_problems",
]
