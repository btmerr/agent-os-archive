"""The attention system: Decision → notification channels → Receipt.

The web queue IS the primary channel (Decisions render there). Additional
channels implement `deliver` and produce Receipt nodes before provider I/O so
an interrupted or rejected effort is never replayed. The channel seam is what
the v1.1 native iOS app (APNs actionable notifications) plugs into.

Notification policy
-------------------
* BLOCKED and NEEDS-YOU Decisions page once through the immediate channel
  (APNs when present) after a tier-dependent hold-down. At fire time the
  Decision is re-checked: an answers edge suppresses the push for that attempt.
* Routine FYI Decisions, including queue-retirement housekeeping, stay
  answerable in-product and join the digest instead of paging individually.
* Recently acknowledged re-raises and attempts beyond the rolling budget
  join routine events in one APNs digest after ten minutes or five
  events. Every digest group gets one provider attempt; failure remains
  durable in-product and is never resent automatically.
"""

from __future__ import annotations

from pathlib import Path
import hashlib
import json
import os
import queue
import threading
import time
from typing import TYPE_CHECKING, Callable, Protocol

from .graph import Graph, Node
from .intent_trace import resolve_origin_idea
from .mission import render_engine_mix
from .product_copy import MISSION_STATE_COPY, consumer_title
from . import policy as policy_mod
from .policy import REGISTRY
from .notification_decision import configured_quiet_hours, digest_release_at, quiet_hours_end, quiet_hours_status

if TYPE_CHECKING:
    from .storage.project_graph import ProjectGraph


# Documented defaults (mirror the registry). Runtime flush thresholds read
# policy so overrides apply without restart; tests may import these for the
# default values.
DIGEST_MAX_COUNT = int(REGISTRY["notify.digest_max_count"].default)
DIGEST_MAX_AGE_SECONDS = int(REGISTRY["notify.digest_max_age_seconds"].default)
NEEDS_YOU_HOLD_DOWN_SECONDS = int(
    REGISTRY["notify.needs_you_hold_down_seconds"].default)
DECISION_RERAISE_WINDOW_SECONDS = 24 * 60 * 60
DECISION_PUSH_BUDGET = 6
DECISION_PUSH_BUDGET_WINDOW_SECONDS = 60 * 60
EFFECT_STATE_NOTIFICATION = "state_notification"
EFFECT_NOTIFICATION_DIGEST = "notification_digest"
# Written before provider I/O. This receipt is the replay boundary: once it
# exists, the member group was attempted even if no outcome could be written.
EFFECT_NOTIFICATION_DIGEST_ATTEMPT = "notification_digest_attempt"
# Historical effect retained only so deployments stop legacy 429 groups from
# replaying. New code never writes a backoff receipt.
EFFECT_DIGEST_BACKOFF = "notification_digest_backoff"
EFFECT_DECISION_NOTIFICATION = "notification"
EFFECT_NOTIFICATION_ATTEMPT = "notification_attempt"
# Scheduled Decision push waiting for tier hold-down + fire-time open check.
EFFECT_DECISION_PUSH_SCHEDULED = "decision_push_scheduled"
# Fire-time marker when the Decision was already answered/superseded: no push
# delivery receipt is written for that attempt (single-attempt discipline).
EFFECT_DECISION_PUSH_SUPPRESSED = "decision_push_suppressed"
# notify.safe_notification_actions capability provenance (never the raw nonce).
EFFECT_NOTIFICATION_ACTION_ISSUED = "notification_action_issued"
EFFECT_NOTIFICATION_ACTION_CONSUMED = "notification_action_consumed"
# Immutable pre-I/O evidence for one coalesced mission-approval review batch
# (>=2 currently-open mission approvals sharing a creator and channel).
# Written before ANY provider call, same single-attempt discipline as
# EFFECT_NOTIFICATION_DIGEST_ATTEMPT, so an in-flight or ambiguously
# completed attempt is never replayed after restart.
EFFECT_APPROVAL_BATCH_ATTEMPT = "approval_batch_attempt"
EFFECT_APPROVAL_BATCH = "approval_batch"

# Reporting cadence only. Crossing this interval never fails, cancels, or
# resubmits provider work.
NOTIFICATION_WATCHDOG_REPORT_SECONDS = 60.0

CONTRACT_VERSION = 2
TIER_BLOCKED = "BLOCKED"
TIER_NEEDS_YOU = "NEEDS-YOU"
TIER_FYI = "FYI"
LEGAL_TIERS = frozenset({TIER_BLOCKED, TIER_NEEDS_YOU, TIER_FYI})
RECOVERY_DECISION_KINDS = frozenset({
    "github_quota_recovery", "pipeline_recovery", "delivery_recovery", "engine_reroute"})
# Serve-side system-health cards (agentos/system_health.py): a red deploy
# gate or a dead worker heartbeat blocks every build, so they page like recovery.
SYSTEM_HEALTH_DECISION_KINDS = frozenset({"deploy_gate_red", "worker_heartbeat_stale", "operator_attention"})
ROUTINE_DECISION_KINDS = frozenset({"queue_groom_retirement"})
# Closed per-kind allowlist for notify.safe_notification_actions capability
# minting, mirroring service.CEREMONY_AUTO_ANSWER_CHOICES' shape (kind -> the
# legal choices) but for a notification-initiated background answer rather
# than a policy-driven ceremony sweep. Every kind not listed here — including
# delivery_recovery, merged_head_mismatch, auto_merge_blocked,
# envelope_amendment, fix_exhausted_disposition, and the generic mission
# approve/discard/abandon/cancel_run/deliver path — is externally
# consequential (approval, denial, abandon, cancel, delivery, merge,
# redelivery) and never eligible, regardless of its literal option strings.
# github_quota_recovery.resume is safe only when quota_stage=="observation"
# ("Reads GitHub once and records the current pull-request state"); the
# redelivery/merge stages route resume into retry_delivery/merge_delivered
# and are handled separately in ``safe_notification_action_choices``.
SAFE_NOTIFICATION_ACTION_CHOICES: dict[str, frozenset[str]] = {
    "pipeline_recovery": frozenset({"defer", "resume"}),  # resume: retry_pipeline only
    "github_quota_recovery": frozenset({"defer"}),
    "recovery_unpark": frozenset({"keep_parked"}),
}
CAPABILITY_LIFETIME_SECONDS = 15 * 60
# Per-channel tier → provider priority. APNs is the only channel: owner
# tiers send immediately (apns-priority 10); routine digests may be
# batched by the device (5).
TIER_PRIORITY: dict[str, dict[str, str]] = {
    "apns": {
        TIER_BLOCKED: "10",
        TIER_NEEDS_YOU: "10",
        TIER_FYI: "5",
    },
}
BLOCKED_HOLD_DOWN_SECONDS = 0
PUSH_TITLE_LIMIT = 48
PUSH_BODY_LINE_LIMIT = 120
LEGAL_NOTIFICATION_VERBS = (
    "Review", "Revise", "Defer", "Resume", "View result",
)


def notification_tier_for_decision(decision: Node) -> str:
    """Tier from blockage truth for an open Decision node."""
    if decision.payload.get("kind") in RECOVERY_DECISION_KINDS | SYSTEM_HEALTH_DECISION_KINDS:
        return TIER_BLOCKED
    if decision.payload.get("kind") in ROUTINE_DECISION_KINDS:
        return TIER_FYI
    return TIER_NEEDS_YOU


def safe_notification_action_choices(decision: Node) -> frozenset[str]:
    """Externally-safe choices for one Decision, from kind + option + effect.

    Labels and option strings alone never make a choice eligible: the same
    "resume"/"defer" strings appear on delivery_recovery (merge/keep-open),
    where they are always refused. Eligibility is the closed per-kind table
    above, intersected with the Decision's own offered ``options`` and, for
    github_quota_recovery, further narrowed by ``quota_stage`` since resume
    there can mean a read-only status check or a merge/redelivery attempt
    depending on stage.
    """
    kind = str(decision.payload.get("kind") or "")
    allowed = SAFE_NOTIFICATION_ACTION_CHOICES.get(kind)
    if not allowed:
        return frozenset()
    if kind == "github_quota_recovery" and decision.payload.get(
            "quota_stage") == "observation":
        allowed = allowed | {"resume"}
    options = decision.payload.get("options")
    if not isinstance(options, list):
        return frozenset()
    return frozenset(allowed) & frozenset(options)


def tier_priority(channel_id: str, tier: object) -> str | None:
    """Map a tier to a channel priority string, or None if unmapped."""
    table = TIER_PRIORITY.get(str(channel_id) or "")
    if not table:
        return None
    return table.get(str(tier or "") or "")


def build_notification_payload(
    *,
    action: object,
    reason: object,
    consequence: object,
    recommendation: object,
    affected_goal: object,
    controls: list[str] | tuple[str, ...] = (),
    title: object = "Agent OS",
    tier: object = TIER_FYI,
    **context: object,
) -> dict:
    """Build the single server-side semantic notification contract."""
    illegal = [verb for verb in controls if verb not in LEGAL_NOTIFICATION_VERBS]
    if illegal:
        raise ValueError(f"illegal notification controls: {', '.join(illegal)}")
    tier_text = str(tier or TIER_FYI)
    if tier_text not in LEGAL_TIERS:
        raise ValueError(f"illegal notification tier: {tier_text}")
    semantic = {
        "action": str(action or "Review"),
        "reason": str(reason or "Agent OS has an update requiring attention."),
        "consequence": str(
            consequence or "The affected goal will remain pending."
        ),
        "recommendation": str(recommendation or "Review the current state."),
        "affected_goal": consumer_title(
            affected_goal, fallback="Agent OS operation", limit=96),
    }
    payload = {
        "contract_version": CONTRACT_VERSION,
        "tier": tier_text,
        **semantic,
        "controls": list(controls),
        "title": consumer_title(title, fallback="Agent OS", limit=72),
    }
    payload.update(context)
    return payload


def _one_push_line(value: object, limit: int = PUSH_BODY_LINE_LIMIT) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def project_push_alert(payload: dict) -> tuple[str, str]:
    """Brevity projection for push channels: verb+object title, ≤2-line body.

    The full five-field semantic document stays on ``notification_payload``
    and the in-app card; only the lock-screen/push surface is budgeted.
    """
    title = consumer_title(
        payload.get("action") or payload.get("title") or "Agent OS",
        fallback="Agent OS",
        limit=PUSH_TITLE_LIMIT,
    )
    consequence = _one_push_line(payload.get("consequence"))
    context = _one_push_line(
        payload.get("affected_goal") or payload.get("reason"))
    lines = [line for line in (consequence, context) if line]
    return title, "\n".join(lines[:2])


def _project_semantic_payload(payload: dict) -> tuple[str, str]:
    """Full labeled five-field projection for digests and in-app cards."""
    body = "\n".join((
        f"Action: {payload['action']}",
        f"Reason: {payload['reason']}",
        f"If you do nothing: {payload['consequence']}",
        f"Recommendation: {payload['recommendation']}",
        f"Goal: {payload['affected_goal']}",
    ))
    return str(payload["title"]), body


class NotificationChannel(Protocol):
    channel_id: str

    def deliver(self, decision: Node) -> dict: ...

    def deliver_notification(self, notification: dict) -> dict: ...


class _NotificationDeliveryWorker:
    """One serial, daemon provider worker with a non-binding watchdog.

    Provider I/O never occupies the Driver thread. A stuck request holds this
    channel's worker (and therefore preserves provider ordering) while the
    watchdog reports liveness. It does not create more provider attempts.
    """

    def __init__(self, channel_id: str) -> None:
        self.channel_id = channel_id
        self._jobs: queue.Queue[tuple[
            str, Callable[[], object],
            Callable[[object | None, BaseException | None], None],
        ]] = queue.Queue()
        self._thread = threading.Thread(
            target=self._run, name=f"notification-{channel_id}", daemon=True,
        )
        self._thread.start()

    def submit(
        self,
        effort: str,
        deliver: Callable[[], object],
        complete: Callable[[object | None, BaseException | None], None],
    ) -> None:
        self._jobs.put((effort, deliver, complete))

    def stop(self, *, timeout_seconds: float = 5.0) -> bool:
        """Exit after queued work drains; bounded join, never a kill.

        A provider call that is still blocked keeps its daemon thread (the
        watchdog keeps reporting it); the return value says whether the
        worker actually stopped so callers can fail loudly instead of
        leaking a live thread into whatever runs next in the process.
        """
        self._jobs.put(None)
        self._thread.join(timeout=timeout_seconds)
        return not self._thread.is_alive()

    def _run(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                self._jobs.task_done()
                return
            effort, deliver, complete = job
            done = threading.Event()
            observed: dict[str, object] = {}

            def invoke() -> None:
                try:
                    observed["result"] = deliver()
                except BaseException as exc:
                    observed["error"] = exc
                finally:
                    done.set()

            threading.Thread(
                target=invoke,
                name=f"notification-{self.channel_id}-provider",
                daemon=True,
            ).start()
            while not done.wait(NOTIFICATION_WATCHDOG_REPORT_SECONDS):
                print(
                    "notification watchdog: effort_alive=true "
                    f"channel={self.channel_id} effort={effort} "
                    "verdict=unchanged replay=false",
                    flush=True,
                )
            try:
                complete(
                    observed.get("result"),
                    observed.get("error") if isinstance(
                        observed.get("error"), BaseException) else None,
                )
            except BaseException as exc:
                # Completion bookkeeping must not kill the serial worker. The
                # pre-I/O attempt receipt remains the durable replay boundary.
                print(
                    "notification watchdog: completion_record_failed=true "
                    f"channel={self.channel_id} effort={effort} "
                    f"error={type(exc).__name__} replay=false",
                    flush=True,
                )
            finally:
                self._jobs.task_done()


def _decision_mission_id(decision: Node) -> str:
    """Owning mission id for a Decision: payload first, then provenance."""
    payload = decision.payload or {}
    mission_id = str(payload.get("mission_id") or "")
    if mission_id:
        return mission_id
    provenance = getattr(decision, "provenance", None) or {}
    return str(provenance.get("mission") or "")


def build_decision_notification_payload(decision: Node) -> dict:
    """Build the semantic contract for a Decision."""
    payload = decision.payload
    tier = notification_tier_for_decision(decision)
    mission_id = _decision_mission_id(decision)
    # Flat consumer deep-link context (no nested target object).
    target_context = {
        "decision": decision.id,
        "mission_id": mission_id,
        "surface": "builds",
    }
    if payload.get("kind") == "engine_reroute":
        offered = str(payload.get("offered_engine") or "another engine")
        goal = str(payload.get("mission_goal") or payload.get("title")
                   or "Blocked Build")
        return build_notification_payload(
            action=f"Choose whether to re-route to {offered}",
            reason=str(payload.get("why_now") or
                       "The selected execution engine remains unhealthy."),
            consequence=str(payload.get("consequence_if_ignored") or
                            "The Build keeps waiting on its original engine."),
            recommendation=(
                f"Review the unchanged scope, then re-route to {offered} or "
                "keep waiting."
            ),
            affected_goal=goal,
            controls=("Review", "Defer"),
            title=payload.get("title") or "Build can use another engine",
            tier=tier,
            **target_context,
        )
    if payload.get("kind") in RECOVERY_DECISION_KINDS:
        goal = str(payload.get("mission_goal") or payload.get("title")
                   or "Paused Build")
        delivery = payload.get("kind") == "delivery_recovery"
        mode = str(payload.get("delivery_mode") or "merge")
        action_name = "recover" if mode == "recover" else "merge"
        return build_notification_payload(
            action=(
                f"Choose whether to {action_name} once"
                if delivery else "Choose whether to resume once"
            ),
            reason=str(payload.get("why_now") or
                       "Agent OS observed paused work and did not repeat it."),
            consequence=str(payload.get("consequence_if_ignored") or
                            "The Build remains paused; no action runs automatically."),
            recommendation=(
                f"Review the Build, then {action_name} once or keep the pull "
                "request open."
                if delivery else
                "Review the Build, then resume once or keep it paused."
            ),
            affected_goal=goal,
            controls=("Resume", "Defer"),
            title=payload.get("title") or "Build can resume",
            tier=tier,
            **target_context,
        )
    pack = payload.get("evidence_pack") or {}
    blast = pack.get("blast_radius") or {}
    lines = []
    if pack.get("risk_tier"):
        lines.append(f"[{str(pack['risk_tier']).upper()} RISK]")
    if payload.get("mission_goal"):
        lines.append(f"goal: {str(payload['mission_goal'])[:160]}")
    if payload.get("pr_url"):
        lines.append(f"PR: {payload['pr_url']}")
    routing = pack.get("routing") or {}
    selected = routing.get("selected") or {}
    overrides = routing.get("overrides") or {}
    if routing:
        def marked(key):
            return f"{selected.get(key)}{'*' if overrides.get(key) else ''}"
        summary = (
            f"route: {routing.get('size')} · plan {marked('planning_effort')}"
            f" · exec {marked('executor')} · review {marked('reviewer_tier')}"
        )
        if any(overrides.values()):
            summary += " (* override)"
        lines.append(summary)
    if pack.get("engine_mix"):
        lines.append("engines: " + render_engine_mix(pack["engine_mix"]))
    if pack.get("action"):
        lines.append(str(pack["action"])[:140])
    if blast:
        paths = ", ".join(blast.get("writable_paths") or [])[:100]
        containment = blast.get("containment") or {}
        lines.append(
            f"touches: {paths or '?'} · {blast.get('engine')}"
            f" · ≤{blast.get('max_diff_lines')} lines"
            f" · containment: {containment.get('summary', 'uncontained')}")
    why_now = str(payload.get("why_now") or "A decision is waiting.")
    if payload.get("branch_id"):
        lines.append("This proposal comes from a branched Goal Thread approach.")
    lines.append(why_now[:200])
    detail = "\n".join(line for line in lines if line)
    goal = str(payload.get("mission_goal") or payload.get("title")
               or "Pending decision")
    return build_notification_payload(
        action="Review the decision",
        reason=detail or why_now,
        consequence="Work on the affected goal remains blocked until it is resolved.",
        recommendation=str(pack.get("action") or "Review the evidence and choose."),
        affected_goal=goal,
        controls=("Review", "Revise", "Defer"),
        title=payload.get("title") or "Agent OS decision",
        tier=tier,
        **target_context,
        **({"branch": {
            "id": payload.get("branch_id"),
            "origin_id": payload.get("branch_origin_id"),
            "proposal_digest": payload.get("proposal_digest"),
        }} if payload.get("branch_id") else {}),
    )


def render_decision_alert(decision: Node) -> tuple[str, str]:
    """Project a Decision into push-channel title/body (brevity-budgeted)."""
    return project_push_alert(build_decision_notification_payload(decision))


# -- notify.safe_notification_actions: single-use notification capabilities --
#
# A capability is an opaque, cryptographically random nonce minted only for
# an eligible (kind, choice) pair and bound to one Decision digest, one
# channel, and the owner principal, with a fixed 15-minute lifetime and
# single consumption. agentos.storage.action_capabilities keeps only the
# nonce's sha256 digest in the project's notification_actions table, with
# its journaled history and issuance/consumption Receipts. The public POST
# /act/<nonce> route reserves a capability atomically before invoking the
# existing MissionService.answer_decision path, so simultaneous taps or
# later replays can never create a second Answer.


def decision_content_digest(decision: Node) -> str:
    """Canonical content digest for one Decision: the staleness binding."""
    canonical = json.dumps(
        decision.payload, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _owner_actor() -> str:
    return os.environ.get("AGENTOS_TS_IDENTITY") or "brian"


def _public_action_origin() -> str:
    """The fixed, configured HTTPS public origin — never the request Host."""
    origin = os.environ.get(
        "AGENTOS_PUBLIC_URL", "https://agentos-core.example.ts.net").rstrip("/")
    return origin if origin.startswith("https://") else ""


def _capability_action_label(decision: Node, choice: str) -> str:
    labels = decision.payload.get("option_labels")
    if isinstance(labels, dict) and isinstance(labels.get(choice), str):
        return labels[choice]
    return choice.replace("_", " ").capitalize()


def mint_notification_action_capability(
    graph: ProjectGraph, operational_path: str | Path | None, *, decision: Node,
    choice: str, channel: str, actor: str, now: float,
) -> str | None:
    """Mint one single-use capability nonce, or None if ``choice`` is not
    on the closed safe allowlist for this Decision. The raw nonce is
    returned to the caller for URL construction and never stored; only its
    sha256 digest persists. ``operational_path`` is unused: the capability
    lives in the project's database."""
    from .storage.action_capabilities import ActionCapabilities
    return ActionCapabilities(graph).mint(decision=decision, choice=choice, channel=channel, actor=actor, now=now)


def decision_action_capabilities(
    graph: Graph | None, operational_path: str | Path | None, decision: Node,
    *, channel_id: str, now: float | None = None,
) -> dict[str, str]:
    """{choice: absolute HTTPS POST capability URL} for every eligible safe
    choice on this Decision, bound to ``channel_id``. Empty whenever the
    switch is off, there is no graph/operational store, no configured HTTPS
    public origin, or the Decision offers no eligible choice — callers must
    never assume a URL exists."""
    if graph is None or operational_path is None:
        return {}
    if not policy_mod.get_bool("notify.safe_notification_actions"):
        return {}
    origin = _public_action_origin()
    if not origin:
        return {}
    now = time.time() if now is None else float(now)
    actor = _owner_actor()
    urls: dict[str, str] = {}
    for choice in sorted(safe_notification_action_choices(decision)):
        nonce = mint_notification_action_capability(
            graph, operational_path, decision=decision, choice=choice,
            channel=channel_id, actor=actor, now=now)
        if nonce:
            urls[choice] = f"{origin}/act/{nonce}"
    return urls


def _decision_and_mission_result(
    service: object, graph: Graph, decision_id: str,
) -> dict | None:
    """Current Decision/Mission projection for a capability replay result."""
    decision = graph.get(decision_id)
    if decision is None:
        return None
    mission_id = _decision_mission_id(decision)
    if not mission_id:
        return None
    try:
        return service.show(mission_id)
    except Exception:
        return None


def consume_notification_action(
    graph: ProjectGraph, operational_path: str | Path | None, service: object, *,
    nonce: str, choice: str | None = None, now: float | None = None,
) -> dict:
    """Reserve, validate, and consume one capability nonce exactly once.

    Fails closed (no Answer, capability left untouched or marked terminal)
    for a disabled switch, an unknown/expired/already-terminal nonce, a
    supplied choice that does not match the recorded one, or a Decision
    whose content digest or re-derived eligibility has drifted since mint
    time. A capability already reserved or consumed by a concurrent or
    prior request never re-invokes MissionService.answer_decision.
    ``operational_path`` is unused: the capability lives in the project's
    database.
    """
    from .storage.action_consume import consume
    return consume(graph, service, nonce=nonce, choice=choice, now=now)


def member_identity(mission_id: str, state: object, transition: object) -> str:
    """Stable identity for one routine notification member event."""
    return f"{mission_id}:{state}:{transition}"


def approval_member_identity(mission_id: str, decision_id: str) -> str:
    """Stable identity for one member of a mission-approval review batch."""
    return f"{mission_id}:{decision_id}"


def _mission_approval_binding(graph: Graph, decision: Node) -> Node | None:
    """The exactly-one Mission this Decision decides, or None if zero/many."""
    targets = [
        node for _, node in graph.neighbors(
            decision.id, edge_type="decides", direction="out")
        if node.type == "Mission"
    ]
    return targets[0] if len(targets) == 1 else None


def _mission_current_open_approval(graph: Graph, mission: Node) -> Node | None:
    """The Mission's unique currently-open approve-eligible Decision, if any.

    More than one simultaneously open approval bound to the same Mission is
    a data anomaly this treats as ambiguous (None) rather than guessing
    which one is "current" — callers fail closed to the ordinary
    single-Decision path in that case.
    """
    open_approvals = [
        node for _, node in graph.neighbors(
            mission.id, edge_type="decides", direction="in")
        if node.type == "Decision"
        and "approve" in (node.payload.get("options") or [])
        and not graph.neighbors(node.id, edge_type="answers", direction="in")
        and not graph.neighbors(node.id, edge_type="supersedes", direction="in")
    ]
    return open_approvals[0] if len(open_approvals) == 1 else None


def mission_approval_target(graph: Graph, decision: Node) -> tuple[Node, str] | None:
    """(Mission, creator) if ``decision`` is right now an unambiguous, open
    mission-approval Decision eligible for review-batch coalescing — else
    None.

    Pure and deterministic: reads only current graph facts (no clock, no
    randomness). Fails closed whenever the approve option, the Mission
    binding, the "still the Mission's current open approval" check, or the
    creator's immutable origin lineage is absent or ambiguous.
    """
    options = decision.payload.get("options")
    if not isinstance(options, list) or "approve" not in options:
        return None
    mission = _mission_approval_binding(graph, decision)
    if mission is None:
        return None
    current = _mission_current_open_approval(graph, mission)
    if current is None or current.id != decision.id:
        return None
    idea = resolve_origin_idea(graph, mission)
    if idea is None:
        return None
    creator = idea.provenance.get("creator")
    if not isinstance(creator, str) or not creator:
        return None
    return mission, creator


def _group_approval_members(
    members: list[dict],
) -> dict[tuple[str, str], list[dict]]:
    """Pure grouping+ordering of already-classified approval candidates by
    (creator, channel_id). Members within a group are ordered by fire time
    then schedule Receipt id — both immutable, deterministic identities —
    so the same due set always produces the same batch membership order.
    """
    groups: dict[tuple[str, str], list[dict]] = {}
    for member in members:
        key = (str(member["creator"]), str(member["channel_id"]))
        groups.setdefault(key, []).append(member)
    for bucket in groups.values():
        bucket.sort(key=lambda m: (m["fire_at"], m["schedule_receipt_id"]))
    return groups


def render_approval_batch(members: list[dict]) -> dict:
    """Build one semantic, count-bearing mission-approval review-batch
    payload. States that the missions need review and exposes no approval
    or authorization action — only ``Review``, which opens the Builds list.
    """
    count = len(members)
    top = members[:3]
    noun = "mission" if count == 1 else "missions"
    lines = [f"{count} {noun} need review", ""]
    for member in top:
        title = str(member.get("title") or member.get("mission") or "").strip()
        lines.append(f"• {title[:120] or '(untitled mission)'}")
    overflow = count - len(top)
    if overflow > 0:
        lines.append(f"…and {overflow} more")
    summary = "\n".join(lines).rstrip()
    payload = build_notification_payload(
        action=f"Review {count} {noun}",
        reason=summary,
        consequence="These missions remain unreviewed until you decide.",
        recommendation="Open Builds and review each mission.",
        affected_goal="The missions listed in this review batch",
        controls=("Review",),
        title=f"Agent OS · {count} {noun} to review",
        tier=TIER_NEEDS_YOU,
        review_batch=True,
        count=count,
    )
    payload["body"] = _project_semantic_payload(payload)[1]
    return payload


def _approval_batch_identity(
    channel_id: str, creator: str, member_episode_ids: list[str],
) -> str:
    """Stable identity for one review batch: the replay/idempotency key and
    the provider-item identifier, reconstructible after restart from the
    exact same (channel, creator, ordered members) triple."""
    return hashlib.sha256(
        ("approval_batch\0" + channel_id + "\0" + creator + "\0"
         + "\0".join(member_episode_ids)).encode("utf-8")
    ).hexdigest()


def _http_error_code(exc: BaseException) -> int | None:
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    status = getattr(exc, "status", None)
    if isinstance(status, int):
        return status
    return None


def _retry_after_from_exc(exc: BaseException) -> str | None:
    headers = getattr(exc, "headers", None)
    if headers is None:
        return None
    try:
        value = headers.get("Retry-After")
    except Exception:
        return None
    if value is None:
        return None
    return str(value)


def _digest_counts(members: list[dict]) -> tuple[dict[str, int], str]:
    """Keep raw counts and combine states sharing a product label."""
    by_state: dict[str, int] = {}
    by_label: dict[str, int] = {}
    for member in members:
        state = str(member.get("state") or member.get("event_class") or "unknown")
        by_state[state] = by_state.get(state, 0) + 1
        label = ("Decision" if state in ("DECISION", "decision")
                 else MISSION_STATE_COPY.get(state, (state, ""))[0])
        by_label[label] = by_label.get(label, 0) + 1
    # Stable product-label order for deterministic bodies in tests.
    count_parts = [f"{label}: {by_label[label]}" for label in sorted(by_label)]
    return by_state, " · ".join(count_parts) or "none"


def render_digest(members: list[dict]) -> dict:
    """Build title/body for a batched routine notification digest.

    Includes total count, per-class/state counts, up to three top event
    lines (decision members first), and an overflow count when more
    members remain.
    """
    total = len(members)
    by_state, counts_line = _digest_counts(members)
    decisions = [
        member for member in members
        if member.get("event_class") == "decision"
    ]
    others = [
        member for member in members
        if member.get("event_class") != "decision"
    ]
    # Highest-actionability class leads the bullet list.
    top = (decisions + others)[:3]
    lines = [f"{total} update{'s' if total != 1 else ''}", counts_line, ""]
    for member in top:
        title = str(member.get("title") or "").strip()
        if not title:
            title = (
                f"{member.get('state') or 'event'} · "
                f"{member.get('mission') or '?'}"
            )
        lines.append(f"• {title[:120]}")
    overflow = total - len(top)
    if overflow > 0:
        lines.append(f"…and {overflow} more")
    noun = "update" if total == 1 else "updates"
    summary = "\n".join(lines).rstrip()
    payload = build_notification_payload(
        action=f"Review {total} {noun}",
        reason=summary,
        consequence="Unresolved work may remain blocked or require recovery.",
        recommendation="Review the highest-priority update first.",
        affected_goal="The goals listed in this digest",
        controls=("Review", "Defer", "Resume", "View result"),
        title=f"Agent OS · {total} {noun}",
        tier=TIER_FYI,
        digest=True,
        count=total,
        counts_by_state=by_state,
    )
    payload["body"] = _project_semantic_payload(payload)[1]
    return payload


def notification_preferences_projection(notifier, operational_path, now):
    """Owner-visible delivery rules and current quiet-hours boundaries."""
    from .push import device_count
    window, timezone = configured_quiet_hours()
    active, boundary = quiet_hours_status(now, window, timezone)
    return {
        "quiet_hours": {"window": window, "timezone": timezone,
                        "active": active, "next_boundary_at": boundary},
        "summaries": {"max_count": policy_mod.get_int("notify.digest_max_count"),
                      "max_age_seconds": policy_mod.get_int("notify.digest_max_age_seconds")},
        "delivery": {"web_queue": True, "push_devices": device_count(notifier.graph, operational_path)},
        "events": {
            TIER_BLOCKED: {"interrupt": True, "summarized": False, "quiet_hours": "bypass",
                           "hold_down_seconds": notifier._hold_down_seconds(TIER_BLOCKED),
                           "arrives_in": ["web_queue", "push"]},
            TIER_NEEDS_YOU: {"interrupt": True, "summarized": False, "quiet_hours": "defer",
                             "hold_down_seconds": notifier._hold_down_seconds(TIER_NEEDS_YOU),
                             "owner_required_bypasses_quiet_hours": True,
                             "arrives_in": ["web_queue", "push"]},
            TIER_FYI: {"interrupt": False, "summarized": True, "quiet_hours": "defer",
                       "arrives_in": ["web_queue", "push_digest"]},
        },
    }


class Notifier:
    def __init__(
        self,
        graph: Graph,
        channels: list[NotificationChannel] | None = None,
        *,
        operational_path=None,
        now: Callable[[], float] | None = None,
    ) -> None:
        self.graph = graph
        self.channels = (channels if channels is not None
                         else default_channels(graph, operational_path))
        self._now = now or time.time
        self._delivery_workers: dict[str, _NotificationDeliveryWorker] = {}
        self._delivery_workers_lock = threading.Lock()
        from .storage.notification_delivery import worker_epoch
        # The project database's worker epoch fences every attempt. A
        # Notifier over no project database still constructs (a service with
        # no channel, the preferences projection), but cannot deliver.
        self._notification_epoch = (worker_epoch(graph)
                                    if getattr(graph, "database", None) is not None else None)

    @staticmethod
    def _background_delivery(channel: NotificationChannel) -> bool:
        return bool(getattr(channel, "background_delivery", False))

    def _worker(self, channel: NotificationChannel) -> _NotificationDeliveryWorker:
        with self._delivery_workers_lock:
            worker = self._delivery_workers.get(channel.channel_id)
            if worker is None:
                worker = _NotificationDeliveryWorker(channel.channel_id)
                self._delivery_workers[channel.channel_id] = worker
            return worker

    def close(self, *, timeout_seconds: float = 5.0) -> list[str]:
        """Stop every per-channel delivery worker; terminal for this Notifier.

        Deterministic teardown for embedders and tests: a Notifier that
        delivered in the background otherwise leaves its serial workers
        parked on their queues for the life of the process (the 2026-08-10
        shard-5 gate wedge started as exactly that leaked-thread
        population). Returns the channel ids whose worker did not stop
        within the bound so callers can fail loudly rather than leak.
        """
        with self._delivery_workers_lock:
            workers = dict(self._delivery_workers)
            self._delivery_workers.clear()
        return [channel_id for channel_id, worker in workers.items()
                if not worker.stop(timeout_seconds=timeout_seconds)]

    @staticmethod
    def _delivery_result(
        result: object | None, error: BaseException | None,
    ) -> tuple[dict, bool, int | None, str | None]:
        if error is not None:
            status = _http_error_code(error)
            normalized = {"error": str(error)[:300]}
            if status is not None:
                normalized["status"] = status
            return normalized, False, status, _retry_after_from_exc(error)
        if not isinstance(result, dict):
            return {"error": "channel returned a non-object result"}, False, None, None
        # A channel may report ambiguous completion explicitly (result["ok"]
        # is None): the provider accepted the call but its outcome could not
        # be confirmed. That tri-state is preserved rather than coerced to
        # True/False so an ambiguous attempt is never recorded as a verdict.
        raw_ok = result.get("ok", True)
        ok = None if raw_ok is None else bool(raw_ok)
        return result, ok, None, None

    def _record_notification_outcome(
        self,
        *,
        channel: NotificationChannel,
        target: Node,
        result: object | None,
        error: BaseException | None,
        attempted_at: float | None = None,
        attempt_receipt_id: str | None = None,
        title: object = None,
        decision_id: str | None = None,
        view: object | None = None,
    ) -> None:
        # Idempotency: a late, duplicate, or out-of-order completion for an
        # attempt already recorded gets the existing outcome back from
        # agentos.storage.notification_delivery, never a second one (and,
        # since this method never calls the channel, never a second
        # provider call either).
        normalized, ok, _, _ = self._delivery_result(result, error)
        attempt = (self.graph.get(attempt_receipt_id)
                   if attempt_receipt_id is not None else None)
        evidence = attempt.payload if attempt is not None else {}
        schedule_receipt_id = evidence.get("schedule_receipt_id")
        payload = {
            "effect": EFFECT_DECISION_NOTIFICATION,
            "channel": channel.channel_id,
            "ok": ok,
            "result": normalized,
            **({"attempted_at": attempted_at} if attempted_at is not None else {}),
            **({"attempt_receipt_id": attempt_receipt_id}
               if attempt_receipt_id is not None else {}),
            **({"schedule_receipt_id": schedule_receipt_id}
               if schedule_receipt_id is not None else {}),
            # A recipient's outcome resolves only that recipient's schedule.
            **({"recipient": evidence["recipient"]} if "recipient" in evidence else {}),
            **({"decision": decision_id} if decision_id is not None else {}),
            **({"title": title} if title is not None else {}),
        }
        from .storage.notification_delivery import complete_notification
        return complete_notification(self.graph, payload)

    def _channels_named(self, channel_id: str) -> list[NotificationChannel]:
        return [channel for channel in self.channels
                if channel.channel_id == channel_id]

    def _immediate_channels(self) -> list[NotificationChannel]:
        apns = self._channels_named("apns")
        # Injected recording channels (tests, embedders) stand in for APNs.
        return apns[:1] if apns else self.channels

    def _digest_channels(self) -> list[NotificationChannel]:
        apns = self._channels_named("apns")
        return apns[:1] if apns else self.channels

    # -- Decision path (scheduled hold-down or consolidated digest) -------
    def notify(self, decision: Node) -> None:
        if not self.channels:
            return
        if decision.type != "Decision":
            from .storage.notification_generic import notify
            return notify(self, decision)
        # Answer-race rule: schedule, never fire synchronously. Fire-time
        # re-check (still open?) runs on the flush_due_digests tick.
        from .storage.notification_decisions import enqueue
        return enqueue(self, decision, float(self._now()))

    @staticmethod
    def _hold_down_seconds(tier: str) -> int:
        if tier == TIER_BLOCKED:
            return BLOCKED_HOLD_DOWN_SECONDS
        if tier == TIER_NEEDS_YOU:
            return policy_mod.get_int("notify.needs_you_hold_down_seconds")
        return BLOCKED_HOLD_DOWN_SECONDS

    # -- Routine path (batched digests) -----------------------------------
    def notify_state(self, mission: Node, notification: dict) -> None:
        """Queue a terminal-state notification for digest delivery.

        The durable enqueue is exactly once per workflow effect. Provider
        delivery is a single attempt: the member group is durably marked
        before I/O, so an ambiguous acceptance or process interruption is
        never replayed.
        """
        workflow_effect_id = notification.get("workflow_effect_id")
        enqueued_at = float(self._now())
        from .notification_state import queued_state
        channels = self._digest_channels()
        if not channels:
            return
        if workflow_effect_id is None:
            from .storage.database import StorageError
            raise StorageError("storage.native_notification_claim_required")
        from .storage.notification_enqueue import enqueue
        for channel in channels:
            payload = queued_state(mission, notification, channel.channel_id, enqueued_at)
            enqueue(self.graph, mission, payload, notification.get("_workflow_claim"))

    def flush_due_digests(self, now: float | None = None) -> list[dict]:
        """Fire due scheduled Decision pushes, then flush due digests.

        Suitable for the server Driver tick and for deterministic fake-clock
        tests. A tick with no pending or due work performs no channel
        delivery and creates no receipt. Decision hold-down reuses this
        same tick so service.py/server.py need no separate scheduler.
        """
        clock = float(self._now() if now is None else now)
        if not self.channels:
            return []
        from .notification_digest import flush_native
        return flush_native(self, clock)

    # -- Internal: digest due check / single-attempt flush ----------------
    def _digest_due(self, pending: list[dict], now: float) -> bool:
        if not pending:
            return False
        window, timezone = configured_quiet_hours()
        if quiet_hours_end(now, window, timezone) is not None:
            return False
        release_at = digest_release_at(pending[0]["enqueued_at"], window, timezone)
        if release_at is not None and release_at <= now:
            return True
        if len(pending) >= policy_mod.get_int("notify.digest_max_count"):
            return True
        oldest = pending[0]["enqueued_at"]
        if now - oldest >= policy_mod.get_int("notify.digest_max_age_seconds"):
            return True
        return False

    def _flush_channel(
        self,
        channel: NotificationChannel,
        pending: list[dict],
        now: float,
        view: object | None,
    ) -> dict | None:
        from .notification_digest import flush
        return flush(self, channel, pending, now, view)

    def _record_digest_outcome(
        self,
        *,
        channel: NotificationChannel,
        attempt_receipt_id: str,
        delivery_id: str,
        digest: dict,
        member_entries: list[dict],
        flushed_at: float,
        result: object | None,
        error: BaseException | None,
        view: object | None = None,
    ) -> dict:
        # Idempotency: a late, duplicate, or out-of-order completion for the
        # same digest attempt gets the outcome already recorded back from
        # agentos.storage.notification_delivery, never a second one (and,
        # since this method never calls the channel, never a second
        # provider call either).
        normalized, ok, _, retry_after_header = self._delivery_result(
            result, error)
        payload = {
                "effect": EFFECT_NOTIFICATION_DIGEST,
                "channel": channel.channel_id,
                "ok": ok,
                "attempt_receipt_id": attempt_receipt_id,
                "delivery_id": delivery_id,
                "delivery_semantics": "single_attempt",
                "result": normalized,
                "members": member_entries,
                "count": len(member_entries),
                "title": digest.get("title"),
                "body": digest.get("body"),
                "flushed_at": flushed_at,
                **({"retry_after_observed": retry_after_header}
                   if retry_after_header is not None else {}),
            }
        from .storage.notification_delivery import outcome as record
        receipt = record(self.graph, payload)
        recorded_result = receipt.payload.get("result", {})
        status = recorded_result.get("status") if "error" in recorded_result else None
        return {
            "channel": channel.channel_id,
            "ok": receipt.payload.get("ok"),
            "delivery_id": delivery_id,
            "delivery_semantics": "single_attempt",
            "attempt_receipt_id": attempt_receipt_id,
            "receipt_id": receipt.id,
            "member_count": len(member_entries),
            "members": member_entries,
            **({"status": status} if status is not None else {}),
        }


def default_channels(graph: Graph | None = None, operational_path=None) -> list[NotificationChannel]:
    """APNs is the only production channel; it needs the three AGENTOS_APNS_* settings."""
    if graph is None or operational_path is None:
        return []
    from .apns import APNSChannel, APNSConfig
    config = APNSConfig.from_environment()
    return [APNSChannel(graph, operational_path, config)] if config is not None else []
