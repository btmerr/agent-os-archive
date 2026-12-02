"""Shared recorded copy for delivery decisions, independent of persistence."""

import json

from . import approval_binding


def recovery_action(run_id, pr_payload, *, mode):
    """The exact action a delivery card authorizes: one attempt on one reviewed head."""
    fields = {"reviewed_head": "head_commit", "repository": "repository",
              "pr_number": "number", "pr_url": "url"}
    return {"kind": "delivery_recovery", "delivery_mode": mode, "run_id": run_id,
            **{name: pr_payload.get(key) for name, key in fields.items()}}


def recovery_action_digest(run_id, pr_payload, *, mode):
    return approval_binding.action_digest(recovery_action(run_id, pr_payload, mode=mode))


def unpark_payload(mission, row, action):
    return {
        "kind": "recovery_unpark", "mission_id": mission.id, "action": action,
        "title": "Build is parked after fix exhaustion", "question": "Unpark this Build and retry once?",
        "why_now": "This Build was parked after automatic fixes were exhausted. Agent OS has not retried it.",
        "options": ["unpark", "keep_parked"],
        "option_labels": {"unpark": "Unpark and retry", "keep_parked": "Keep parked"},
        "option_effects": {
            "unpark": "Re-runs the approved mission once, unchanged." if action == "retry_run"
                      else "Resumes verification and review once from the surviving candidate.",
            "keep_parked": "Keeps this Build parked. No action runs automatically.",
        },
        "default": "none", "consequence_if_ignored": "The Build remains parked; no action runs automatically.",
        "mission_goal": mission.payload.get("goal"), "parked_reason": row.get("blocked_reason"),
    }


#: The exact option set the native pipeline-recovery transaction validates
#: (agentos/storage/pipeline_choices.validate_card). Order, values, and the
#: single-use binding are part of that contract; only the copy is ours.
PIPELINE_OPTIONS = ("resume", "defer", "abandon")

#: Answering is a recorded owner choice, never a read-only status check, and
#: continuation is conditional: the native answer refuses a resume while an
#: earlier recovery attempt's outcome is unresolved, and the resumed stage
#: stops instead of retrying once the automatic-fix budget is exhausted.
PIPELINE_QUESTION = "Try to continue verification and review once?"

PIPELINE_OPTION_LABELS = {
    "resume": "Try to continue once",
    "defer": "Keep paused",
    "abandon": "Abandon this attempt",
}

PIPELINE_OPTION_EFFECTS = {
    "resume": "Records your answer, then makes one attempt to continue verification and review on the same run and "
              "surviving candidate. Agent OS refuses that attempt while an earlier recovery attempt's outcome is "
              "unresolved, and it stops instead of retrying once the automatic-fix budget is exhausted.",
    "defer": "Records your answer and keeps this Build paused. No pipeline stage runs automatically.",
    "abandon": "Records an honest verification failure and ends this attempt. The candidate worktree is retained "
               "as recovery material; nothing is replayed.",
}


def pipeline_copy(options):
    """Current labels and effects for the offered recovery options.

    Recorded cards keep their stored payload; this is the one place every
    surface reads the truthful contract from, so a card raised before this
    copy existed still reads correctly.
    """
    offered = [str(option) for option in options or []]
    return (
        {key: value for key, value in PIPELINE_OPTION_LABELS.items() if key in offered},
        {key: value for key, value in PIPELINE_OPTION_EFFECTS.items() if key in offered},
    )


JOURNAL_STAGES = {
    "manifest_publication": "the changed-file manifest record",
    "verification_selection": "the verification selection record",
    "review_persistence": "the returned review",
}


def interruption_copy(details):
    """Owner copy for one interrupted journal write; it never claims a restart."""
    stage = JOURNAL_STAGES.get(details.get("stage"), str(details.get("stage") or "a pipeline record"))
    if details.get("uncertain"):
        known = (f"Agent OS could not confirm whether {stage} was saved; the commit outcome is uncertain, "
                 "so it is re-read rather than assumed missing.")
    else:
        known = f"Agent OS could not save {stage}; the write was rolled back and nothing after it ran."
    if details.get("retry_budget_exhausted"):
        known += f" Its retry budget is exhausted after {details.get('attempts')} attempts."
    return (f"Build pipeline interrupted. {known} Nothing was replayed. "
            f"{details.get('next_action') or ''} Error: {details.get('error') or 'not observed'}").strip()[:2000]


def pipeline_payload(mission, row, *, episode, observed_at):
    stage = str(row["state"])
    stage_label = "review" if stage == "REVIEWING" else "verification"
    interruption = row.get("interruption")
    labels, effects = pipeline_copy(PIPELINE_OPTIONS)
    return {
        "kind": "pipeline_recovery", "pipeline_episode": episode,
        "pipeline_stage": stage, "run_id": row["run_id"],
        "title": f"Build {stage_label} was interrupted",
        "question": PIPELINE_QUESTION,
        "why_now": (interruption_copy(interruption) if interruption else
                    "Agent OS restarted before this Build finished its "
                    + f"{stage_label}. Nothing was replayed, so that stage's outcome is unresolved."),
        **({"interruption": dict(interruption)} if interruption else {}),
        "options": list(PIPELINE_OPTIONS),
        "option_labels": labels,
        "option_effects": effects,
        "default": "none",
        "consequence_if_ignored": "The Build remains paused; verification and review do not restart automatically.",
        "mission_goal": mission.payload.get("goal"), "observed_at": observed_at,
    }


#: Owner copy per paused GitHub stage: (title, question, resume label,
#: defer label, resume effect). A stage without a resume effect — the legacy
#: "merge" stage, whose automatic/operator provenance is ambiguous — is
#: offered only "defer", so it never inherits operator merge authority.
QUOTA_STAGES = {
    "delivery": ("Build delivery can resume", "Make one delivery attempt now?", "Deliver once", "Keep paused",
                 "Makes one delivery attempt using the exact reviewed candidate."),
    "observation": ("GitHub status can be checked", "Check this delivered change on GitHub once?", "Check once",
                    "Keep paused", "Reads GitHub once and records the current pull-request state."),
    "mechanical_redelivery": ("Reviewed delivery can be checked", "Check the reviewed delivery on GitHub once?",
                              "Check once", "Keep open", "Reads GitHub once and records one exact merge or "
                              "recovery choice if action is still needed."),
    "automatic_merge": ("Reviewed change can be merged", "Make one merge attempt now?", "Merge once", "Keep open",
                        "Runs one merge attempt against the exact reviewed head."),
    "merge": ("Review paused GitHub merge", "Keep this paused merge open?", None, "Keep open", None),
}
QUOTA_STAGES["automatic_redelivery"] = QUOTA_STAGES["mechanical_redelivery"]
QUOTA_STAGES["operator_merge"] = QUOTA_STAGES["automatic_merge"]
QUOTA_UNSUPPORTED = ("Review paused GitHub work", "Keep this unsupported GitHub action paused?", None,
                     "Keep paused", None)


def quota_payload(mission, hold, *, episode, observed_at):
    """One owner choice for a due GitHub quota hold; ignoring it runs nothing."""
    stage = str(hold["stage"])
    title, question, resume_label, defer_label, resume_effect = QUOTA_STAGES.get(stage, QUOTA_UNSUPPORTED)
    resumable = resume_effect is not None
    return {
        "kind": "github_quota_recovery", "quota_episode": episode, "quota_stage": stage,
        "quota_not_before": int(hold["not_before"]), "quota_source": hold.get("source"),
        "run_id": hold["run_id"], "delegated_by": hold.get("delegated_by"),
        "title": title, "question": question,
        "why_now": "GitHub's recorded capacity window has ended. Agent OS has not repeated the paused action.",
        "options": ["resume", "defer"] if resumable else ["defer"],
        "option_labels": {**({"resume": resume_label} if resumable else {}), "defer": defer_label},
        "option_effects": {**({"resume": resume_effect} if resumable else {}),
                           "defer": "Keeps this Build paused. No GitHub action runs automatically."},
        "default": "none",
        "consequence_if_ignored": "The Build remains paused; no GitHub action runs automatically.",
        "mission_goal": mission.payload.get("goal"), "observed_at": observed_at,
    }


def mismatch_payload(mission, run, record, *, reviewed_head, observed_head, parked_state=None):
    episode = f"{run.id}:{record.head_commit}:{observed_head}"
    return {
        "kind": "merged_head_mismatch",
        "delivery_episode": episode,
        "run_id": run.id,
        "recorded_head": record.head_commit,
        "reviewed_head": reviewed_head,
        "observed_head": observed_head,
        "pr_url": record.url,
        **({"parked_state": parked_state}
           if parked_state is not None else {}),
        "title": (
            "Pull request merged while the mission was parked"
            if parked_state is not None else
            "Merged pull request changed after review"),
        "question": (
            "Retire this recorded Build attempt as superseded by "
            "the merged pull request?"
        ),
        "why_now": (
            "GitHub reports that this mission's recorded pull "
            "request merged while the mission was parked in "
            f"{parked_state}. Agent OS did not merge it and has "
            "not marked the merged head as reviewed or merged."
            if parked_state is not None else
            "GitHub reports that the pull request merged from a "
            "different head than the one Agent OS recorded and "
            "reviewed. Agent OS has not marked that changed head "
            "as reviewed or merged."
        ),
        "options": ["supersede"],
        "option_labels": {
            "supersede": "Retire as superseded",
        },
        "option_effects": {
            "supersede": (
                "Stops this recorded attempt and cites the actual "
                "pull request URL as its superseding result. It "
                "does not claim the changed head was reviewed."
            ),
        },
        "default": "none",
        "consequence_if_ignored": (
            "The Build remains in Needs You. Agent OS does not "
            "claim the changed head was reviewed or merged."
        ),
        "mission_goal": mission.payload.get("goal"),
    }


def recovery_payload(mission, run, record, *, mode, live):
    recover = mode == "recover"
    episode = f"{run.id}:{record.head_commit}"
    action_label = "Land on current main" if recover else "Merge once"
    defer_label = "Keep waiting" if recover else "Keep open"
    return {
        "kind": "delivery_recovery",
        "delivery_episode": episode,
        "delivery_mode": mode,
        "run_id": run.id,
        "reviewed_head": record.head_commit,
        "repository": record.repository,
        "pr_number": record.number,
        "pr_url": record.url,
        "title": (
            "Reviewed delivery cannot land on current main" if recover
            else "Reviewed change is still open"
        ),
        "question": (
            "Land this change on current main now?" if recover
            else "Make one merge attempt now?"
        ),
        "why_now": (
            "GitHub reports the reviewed pull request conflicts with "
            "main, or automerge otherwise cannot fire. Agent OS has "
            "not rebased, redelivered, or retried it."
            if recover else
            "A watchdog found the reviewed pull request still open. "
            "Agent OS has not repeated the merge."
        ),
        "options": ["resume", "defer"],
        "option_labels": {
            "resume": action_label,
            "defer": defer_label,
        },
        "option_effects": {
            "resume": (
                "Rebases the reviewed change onto current main, then "
                "makes one delivery attempt."
                if recover else
                "Revalidates the exact reviewed head, then makes one "
                "merge attempt."
            ),
            "defer": (
                "Leaves the pull request open and unchanged. No merge "
                "or recovery runs automatically."
            ),
        },
        "default": "none",
        "consequence_if_ignored": (
            "The pull request stays open and unchanged; Agent OS does "
            "not make another attempt."
        ),
        "mission_goal": mission.payload.get("goal"),
        approval_binding.BINDING_FIELD: approval_binding.issue(recovery_action_digest(
            run.id, {"head_commit": record.head_commit, "repository": record.repository,
                     "number": record.number, "url": record.url}, mode=mode)),
        "observed_pull_request_state": str(
            live.get("state") or "UNKNOWN").upper(),
        "observed_mergeable": str(
            live.get("mergeable") or "UNKNOWN").upper(),
        "observed_merge_state_status": str(
            live.get("merge_state_status") or "UNKNOWN").upper(),
    }


#: Merge blockers that come from a real pre-landing gate verdict. The
#: auto-merge-blocked card for these stays open for the owner until Agent OS
#: asks for a gate re-issue or correction; before that no automatic step
#: retries the merge, so an auto-acknowledge would hide the only notice.
GATE_BLOCKERS = frozenset({"composition_gate", "canonical_gate"})
GATE_BLOCKED_PREFIX = "Pre-landing gate failed"
#: Cards that only notify: the ceremony sweep acknowledges them once
#: ``notice_settled`` holds.
NOTICE_KINDS = frozenset({"auto_merge_blocked", "operator_attention"})


def notice_settled(service, decision):
    """Whether a notice card needs nothing more from the owner.

    A watchdog notice's push already went out. A blocked-merge notice is
    settled unless a red gate blocked it and Agent OS has not yet asked the
    planner to re-issue or correct the Build (gate_reissue): until then
    nothing else retries the merge, so the card is the only notice. A Build an
    answered autonomous Autopilot card covers is the Operator Brain's to
    follow up, so its card is history, not a question (owner direction
    2026-11-05)."""
    from .queue_groom_decisions import decision_mission_target
    from . import brain_delegation, gate_reissue
    if (decision.payload.get("kind") != "auto_merge_blocked"
            or decision.payload.get("blocker") not in GATE_BLOCKERS):
        return True
    mission_id = decision_mission_target(service.graph, decision.id)
    if mission_id and brain_delegation.autonomous_coverage(service.graph, service.graph.get(mission_id)):
        return True
    row = service._maybe_mission_row(mission_id) if mission_id else None
    return bool(row and row["run_id"]) and any(
        service.graph.produced_events(row["run_id"], kind=kind) for kind in gate_reissue.METHODS)


def blocked_gate_verdict(payload):
    """Recover the structured release-plan refusal retained in gate diagnostics."""
    for key in ("output", "diagnostic"):
        text = str(payload.get(key) or "")
        try:
            verdict, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])
        except (ValueError, json.JSONDecodeError):
            continue
        if isinstance(verdict, dict) and verdict.get("kind") == "blocked":
            return verdict
    return None


def gate_blocked_reason(result):
    """The mission blocker for a non-green pre-landing gate, else None."""
    evidence = result.get("evidence") or {}
    disposition = evidence.get("disposition")
    if (result.get("blocker") not in GATE_BLOCKERS
            or disposition in (None, "green", "review_required")):
        return None
    verdict = blocked_gate_verdict(evidence)
    if verdict:
        details = [str(verdict.get("reason") or disposition), *map(str, verdict.get("missing") or [])]
        return f"{GATE_BLOCKED_PREFIX}: {', '.join(details)}"[:2000]
    modules = [str(name) for name in (
        evidence.get("failed_modules") or evidence.get("wedged_modules") or [])]
    return f"{GATE_BLOCKED_PREFIX}: {', '.join(modules) or disposition}"[:2000]


def gate_blocked_hint(blocked_reason):
    """The recovery hint for a Build parked by a red pre-landing gate."""
    if not str(blocked_reason or "").startswith(GATE_BLOCKED_PREFIX):
        return None
    return {"recommended_action": None, "reason": (
        f"{blocked_reason}. Agent OS did not merge the pull request and will "
        "not retry the merge automatically. Read the gate output on the "
        "Auto-merge blocked card. Fix the failure on main or in a superseding "
        "Build, or cancel this Build with a reason.")}
