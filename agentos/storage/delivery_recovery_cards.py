"""Scoped native recovery cards; an answer never grants an unfenced retry."""

import json
from pathlib import Path
import re

from agentos.bundles import is_binding_review
from agentos.delivery_cards import blocked_gate_verdict, recovery_payload
from agentos.ids import utc_now
from .database import StorageError, require_project
from .delivery_decisions import mission_row
from .delivery_settlement import binding, record_binding, related
from .graph import GraphStore
from .mission_blockers import set_blocked_in


def latest(tx, episode):
    from .query_documents import literal_clause
    row = tx.conn.execute("SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Decision' "
        + literal_clause(tx.conn, tx.scope, tx.project, 'Decision', 'kind', 'delivery_recovery')
        + "AND convert_from(payload,'UTF8')::jsonb->>'kind'='delivery_recovery' "
        "AND convert_from(payload,'UTF8')::jsonb->>'delivery_episode'=%s ORDER BY created_at DESC,id DESC LIMIT 1",
        (tx.scope.workspace, tx.project, episode)).fetchone()
    return tx.require(row["id"]) if row else None


def reviewed(tx, run, head):
    from .fast_delivery import authorized
    binding_reviews = [node for node in related(tx, run.id, "reviewed_by")
                       if node.type == "Review" and is_binding_review(node.payload)]
    reviews = [node for node in binding_reviews if node.payload.get("approve")]
    if not binding_reviews and authorized(tx, run, head):
        return
    if not reviews or str(reviews[-1].payload.get("head_commit")) != head:
        raise StorageError("storage.delivery_review_binding_mismatch")


def bound_card(tx, card, mission_id, run, pr):
    targets = related(tx, card.id, "decides")
    payload = card.payload
    if (card.type != "Decision" or payload.get("kind") != "delivery_recovery"
            or len(targets) != 1 or targets[0].id != mission_id
            or payload.get("run_id") != run.id or payload.get("delivery_mode") not in {"merge", "recover"}
            or payload.get("options") != ["resume", "defer"]
            or payload.get("delivery_episode") != f"{run.id}:{pr.payload['head_commit']}"
            or any(payload.get(key) != pr.payload.get(field) for key, field in (
                ("reviewed_head", "head_commit"), ("pr_url", "url"), ("pr_number", "number"), ("repository", "repository")))):
        raise StorageError("storage.delivery_decision_binding_mismatch")


def stale(card):
    """Whether an unanswered card can no longer authorize its attempt (no binding, or expired)."""
    from agentos import approval_binding
    return approval_binding.expired(approval_binding.binding_of(card))


def answers(tx, card):
    recorded = related(tx, card.id, "answers", "in")
    if (len(recorded) > 1 or any(node.type != "Answer" or len(related(tx, node.id, "answers")) != 1
                               for node in recorded)):
        raise StorageError("storage.delivery_answer_binding_mismatch")
    return recorded


def episode(tx, mission_id, run_id, record, *, mode, live):
    """The bound mission, run, PR, card payload and any prior card for one episode."""
    mission, run, pr = record_binding(tx, run_id, record)
    row = mission_row(tx, mission_id, run_id)
    if mission.id != mission_id or row["state"] != "DRAFT_READY":
        raise StorageError("storage.delivery_state_changed")
    reviewed(tx, run, record.head_commit)
    payload = recovery_payload(mission, run, record, mode=mode, live=live)
    prior = latest(tx, payload["delivery_episode"])
    if prior:
        bound_card(tx, prior, mission_id, run, pr)
    return mission, run, pr, payload, prior


def unblocked_abort(tx, mission_id, card, pr):
    """Whether this card's attempt was aborted before issue and left no blocker.

    Every gate, refusal and failure path records an auto-merge-blocked card
    after its abort. Only a process that stopped between the two leaves an
    aborted, never-issued attempt with no blocker; that door re-opens once.
    """
    from .delivery_attempts import latest as latest_attempt
    fact = latest_attempt(tx, mission_id)
    body = fact["payload"] if fact else {}
    if (body.get("phase") != "aborted" or body.get("decision_id") != card.id
            or body.get("gate_id") is not None or body.get("observation_id") is not None):
        return False
    return not any(node.type == "Decision" and node.payload.get("kind") == "auto_merge_blocked"
                   and node.payload.get("pr_url") == pr.payload.get("url")
                   for node in related(tx, mission_id, "decides", "in"))


def preflight_abort(tx, mission_id, card, pr, *, before_position=None, correction=False):
    """An exact operational gate refusal, with a native proof of no issued call."""
    from .delivery_attempts import latest as latest_attempt, created_at
    from .delivery_gates import receipts
    fact = latest_attempt(tx, mission_id, before_position=before_position)
    body = fact['payload'] if fact else {}
    if (body.get('phase') != 'aborted' or body.get('decision_id') != card.id
            or body.get('decision_digest') != card.digest or body.get('pr_id') != pr.id
            or body.get('pr_digest') != pr.digest or body.get('reviewed_head') != pr.payload['head_commit']
            or any(body.get(key) is not None for key in ('gate_id', 'inputs_id', 'receipt_id', 'observation_id'))):
        return None
    recorded = answers(tx, card)
    if len(recorded) != 1 or recorded[0].payload.get('delivery_attempt') != body['attempt_id']:
        return None
    rows = tx.conn.execute("SELECT position,body FROM journal WHERE workspace_id=%s AND project_id=%s "
        "AND stream=%s AND kind='delivery.attempt_changed' "
        "AND convert_from(body,'UTF8')::jsonb->'payload'->>'attempt_id'=%s ORDER BY version",
        (tx.scope.workspace, tx.project, f'delivery-attempt:{mission_id}', body['attempt_id'])).fetchall()
    phases = [json.loads(bytes(row['body']))['payload']['phase'] for row in rows]
    if (not rows or phases[0] != 'reserved' or phases[-1] != 'aborted'
            or phases.count('aborted') != 1 or set(phases) - {'reserved', 'aborted'}
            or rows[-1]['position'] != fact['position']):
        return None
    gates = [gate for gate in receipts(tx, body['run_id'], pr)
             if rows[0]['position'] < created_at(tx, gate.id) < fact['position']]
    if len(gates) != 1:
        return None
    gate = gates[0]
    proof = gate.payload
    operational = (proof.get('disposition') == 'operational_failure' and 'exit_code' in proof
                   and proof['exit_code'] is None and proof.get('failed_modules') == [] and proof.get('wedged_modules') == []
                   and blocked_gate_verdict(proof) is None)
    red = (correction and proof.get('disposition') in {'canonical_gate_failed', 'verification_failed'}
           and type(proof.get('exit_code')) is int and proof['exit_code'] != 0
           and isinstance(proof.get('failed_modules'), list) and bool(proof['failed_modules'])
           and proof.get('wedged_modules') == [])
    if (gate.provenance.get('creator') != 'agentos' or not (operational or red)
            or proof.get('candidate') != body['reviewed_head']
            or re.fullmatch(r'[0-9a-f]{40}', str(proof.get('base') or '')) is None):
        return None
    return {'attempt_id': body['attempt_id'], 'attempt_version': fact['version'],
            'gate_id': gate.id, 'gate_digest': gate.digest}


def retry_gate(tx, mission_id, card, pr):
    """Bind a newly offered one-use card to its exact settled preflight refusal."""
    marker = card.payload.get('preflight_retry')
    if marker is None:
        return None
    from .delivery_attempts import latest as latest_attempt
    fact = latest_attempt(tx, mission_id)
    prior = tx.require(fact['payload']['decision_id']) if fact else None
    if prior is None or preflight_abort(tx, mission_id, prior, pr) != marker:
        raise StorageError('storage.delivery_retry_binding_mismatch')
    return marker['gate_id']


def automatic_card(tx, card):
    """Whether the grant path, not an owner, offered this card."""
    return any(node.type == "Event" and node.payload.get("kind") == "delivery.recovery_requested"
               and node.payload.get("decision_id") == card.id and node.payload.get("automatic_action") is True
               for node in related(tx, card.payload["run_id"], "produced"))


def own_lane_modules(tx, run_id):
    """Test modules the candidate's own files impact, from its recorded impact selection."""
    modules = set()
    for node in related(tx, run_id, "produced"):
        if node.type == "Event" and node.payload.get("kind") == "verification.test_impact_selected":
            payload = node.payload
            modules.update(str(name) for name in payload.get("covered_modules") or [])
            modules.update(str(name) for name in payload.get("added_modules") or [])
            modules.update(str(item.get("module")) for item in payload.get("selected") or []
                           if isinstance(item, dict))
    return modules


# An operational failure carries no test verdict: the Fly offload was
# unavailable, its image never published, another deploy transaction held
# the deploy lock, GitHub answered with a server error (gh's text for a
# GraphQL internal error or an HTTP 502/503/504), or a delivery write timed
# out on the busy database (9 Builds waited for an owner, 2026-11-06 to
# 2026-11-16). ``infrastructure_blocked`` is a gate that ran but was red only
# for environment blockers (runner.deliver.ENVIRONMENT_BLOCKERS). Test
# verdicts are named so they can never match, and an unsettled outcome never
# re-arms.
OPERATIONAL_CODES = frozenset({"operational_failure", "fly_gate_unavailable", "FlyGateUnavailable",
                               "infrastructure_blocked", "LockNotAvailable", "QueryCanceled",
                               "SerializationFailure"})
GITHUB_SERVER_ERRORS = ("GraphQL: Something went wrong while executing your query",
                        "HTTP 502: Bad Gateway", "HTTP 503: Service Unavailable", "HTTP 504: Gateway Timeout")
DATABASE_TIMEOUTS = ("canceling statement due to lock timeout", "canceling statement due to statement timeout")
OPERATIONAL_SIGNS = ("fly_gate_unavailable", "FlyGateUnavailable", "image_unpublished",
                     "another continuous-deploy transaction owns the deploy lock", *GITHUB_SERVER_ERRORS,
                     *DATABASE_TIMEOUTS)
TEST_VERDICTS = frozenset({"canonical_gate_failed", "canonical_gate_wedged", "verification_failed",
                           "recompose_reverify", "recompose_reverify_failed"})


def operational(payload):
    """Whether a gate receipt or auto-merge-blocked card records an operational failure, never a red test."""
    if blocked_gate_verdict(payload) is not None:
        return False
    found = re.search(r"blocked auto-merge: ([^;]+);", str(payload.get("why_now") or ""))
    reason = payload.get("disposition") or (found.group(1).strip() if found else None)
    # Wedged modules are operational only when the gate already proved a
    # retryable environment blocker names each one (runner.deliver).
    if payload.get("failed_modules") or (
            payload.get("wedged_modules") and reason != "infrastructure_blocked"):
        return False
    if (reason in TEST_VERDICTS or payload.get("blocker") in TEST_VERDICTS
            or reason == "delivery_outcome_unsettled"):
        return False
    text = " ".join(str(payload.get(key) or "") for key in ("blocker", "error_code", "output", "diagnostic"))
    return (reason in OPERATIONAL_CODES or payload.get("blocker") in OPERATIONAL_CODES
            or any(sign in text for sign in OPERATIONAL_SIGNS))


def blocked_card(tx, mission_id, pr):
    """The latest auto-merge-blocked card for this pull request, or None."""
    cards = [node for node in related(tx, mission_id, "decides", "in") if node.type == "Decision"
             and node.payload.get("kind") == "auto_merge_blocked" and node.payload.get("pr_url") == pr.payload.get("url")]
    return max(cards, key=lambda node: (node.created_at, node.id), default=None)


def waited(stamps, delay):
    """Whether ``delay`` seconds have passed since the newest recorded stamp."""
    from agentos.approval_binding import parse_time
    times = [parse_time(stamp) for stamp in stamps if stamp is not None]
    now = parse_time(utc_now())
    return bool(times) and None not in times and (now - max(times)).total_seconds() >= delay


def cleared_fly_hold(graph):
    """Read the last observed hold clearance; absent or unreadable evidence grants nothing."""
    root = getattr(graph, "state_root", None)
    if root is None:
        return None
    try:
        data = json.loads((Path(root) / "fly-gate-reconciliation.json").read_text())
        if data["pending"] is not None:
            return None
        last = data["history"][-1]
        if (not last["terminal_cleanup_observed"] or not last["commit"]
                or type(last["written_at"]) not in (int, float)
                or type(last["observed_at"]) not in (int, float)):
            return None
        return {key: last[key] for key in ("commit", "written_at", "observed_at")}
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None


def fly_reconciliation_only(payload):
    """An exact hold refusal, including its operational-failure wrapper, with no test verdict."""
    if (blocked_gate_verdict(payload) is not None or payload.get("failed_modules") or payload.get("wedged_modules")
            or payload.get("disposition") in TEST_VERDICTS or payload.get("blocker") in TEST_VERDICTS):
        return False
    return (payload.get("disposition") == "fly_reconciliation_required"
            or payload.get("blocker") == "fly_reconciliation_required"
            or payload.get("error_code") == "FlyGateReconciliationRequired"
            or any(str(payload.get(key) or "").strip() == "fly_reconciliation_required"
                   for key in ("output", "diagnostic"))
            or "blocked auto-merge: fly_reconciliation_required;" in str(payload.get("why_now") or ""))


def hold_rearm(cleared, blocked, gates, cards):
    """A hold's lifetime must cover the refusal, and each episode may spend its clearance once."""
    from agentos.approval_binding import parse_time
    if not cleared or any(node.payload["rearm"].get("cleared_fly_hold") == cleared for node in cards):
        return None
    stamps = [parse_time(node.created_at) for node in [blocked, *gates]]
    if None in stamps:
        return None
    if not cleared["written_at"] <= max(stamps).timestamp() <= cleared["observed_at"]:
        return None
    return cleared


def green_rearm(tx, mission_id, card, gates, cards, deploy_root):
    """Main's deploy gate proved the newest blocking receipt's red modules green again.

    Each blocking receipt spends this door once. Every red module across the
    episode's non-green gates must be foreign or owned only through impact
    selection: a red its bound focused scope selected, or whose failure tail
    names a writable path, is the Build's own and never re-arms here. Each
    red module of the newest non-green receipt needs a green deploy receipt
    whose file was written after that receipt.
    """
    from agentos import gate_reissue
    from agentos.approval_binding import parse_time
    from agentos.main_red import green_deploys_after
    from agentos.mission_contract import mission_contract
    newest = max(gates, key=lambda node: (node.created_at, node.id), default=None)
    if newest is None or newest.payload.get("disposition") not in TEST_VERDICTS:
        return None
    red = gate_reissue._red(newest.payload)
    written = parse_time(newest.created_at)
    targets = related(tx, card.id, "decides")
    if (not red or written is None or len(targets) != 1 or targets[0].id != mission_id
            or any((node.payload["rearm"].get("green_deploy") or {}).get("receipt") == newest.id
                   for node in cards)):
        return None
    own_paths = mission_contract(targets[0].payload).writable_paths
    if any(gate_reissue._red(node.payload) & gate_reissue._own(node.payload, (), own_paths) for node in gates):
        return None
    covering = green_deploys_after(deploy_root, sorted(red), written.timestamp())
    if set(covering) != red:
        return None
    return {"receipt": newest.id, "modules": sorted(red), "covering": covering}


def rearm(tx, mission_id, card, pr, *, base, limit, delay=None, cleared_hold=None, deploy_root=None):
    """A blocked grant-path merge re-arms once per new main base, within the cap.

    Owner ruling 2026-10-12. The latest attempt must be this card's, aborted
    before issue by a red prospective gate or an operational failure, and no
    red gate may name a module the candidate's own files impact: that stays
    one-shot. An operational blocker also re-arms on the same base once
    ``delay`` seconds pass after the latest blocked card, gate and attempt;
    a red test never does. A Fly-hold-only refusal gets one immediate retry
    per observed clearance, even on the same base. All share one ``limit``. With ``base``
    None this is the cheap pre-check that decides whether to resolve the base.

    When those rules decline, a red gate whose modules main's deploy gate
    under ``deploy_root`` later proved green re-arms once per blocking
    receipt, even with the cap spent (``green_rearm``).

    An attempt that passed its gate and was issued, but whose provider merge
    provably never ran (MERGE_NOT_CALLED), counts as not issued here: a
    GitHub server error in `gh pr ready` left Build 01M6K20FNM DRAFT_READY
    with no way back (2026-11-04).
    """
    from .delivery_attempts import MERGE_NOT_CALLED, latest as latest_attempt
    from .delivery_gates import receipts
    if limit < 1 or not automatic_card(tx, card):
        return None
    fact = latest_attempt(tx, mission_id)
    body = fact["payload"] if fact else {}
    unissued = body.get("gate_id") is None or body.get("abandoned") == MERGE_NOT_CALLED
    if body.get("phase") != "aborted" or body.get("decision_id") != card.id or not unissued:
        return None
    gates = [node for node in receipts(tx, body["run_id"], pr) if node.payload.get("disposition") != "green"]
    episode_id = card.payload["delivery_episode"]
    cards = [node for node in related(tx, mission_id, "decides", "in") if node.type == "Decision"
             and node.payload.get("kind") == "delivery_recovery"
             and node.payload.get("delivery_episode") == episode_id and node.payload.get("rearm")]
    tried = sorted({str(node.payload.get("base")) for node in gates}
                   | {str(node.payload["rearm"]["base"]) for node in cards if node.payload["rearm"].get("base")})
    rearmed = ruled_rearm(tx, mission_id, card, pr, body, gates, cards, tried,
                          base=base, limit=limit, delay=delay, cleared_hold=cleared_hold)
    green = None if rearmed or deploy_root is None else green_rearm(tx, mission_id, card, gates, cards, deploy_root)
    if green:
        return {"base": base, "count": len(cards) + 1, "limit": limit, "prior_card": card.id,
                "tried_bases": tried, "green_deploy": green}
    return rearmed


def ruled_rearm(tx, mission_id, card, pr, body, gates, cards, tried, *, base, limit, delay, cleared_hold):
    """The base-move, timer and Fly-hold rules over one fenced attempt's gates and re-arm cards."""
    own = own_lane_modules(tx, body["run_id"])
    blocked = blocked_card(tx, mission_id, pr)
    hold_only = (blocked is not None and fly_reconciliation_only(blocked.payload)
                 and all(fly_reconciliation_only(node.payload) for node in gates))
    # An operational failure raised before any gate receipt aborts like a red gate.
    if ((not gates and not (hold_only or (blocked and operational(blocked.payload))))
            or any(own & {str(name) for name in node.payload.get("failed_modules") or []} for node in gates)):
        return None
    if len(cards) >= limit:
        return None
    if hold_only:
        cleared = hold_rearm(cleared_hold, blocked, gates, cards)
        return ({"base": base, "count": len(cards) + 1, "limit": limit, "prior_card": card.id,
                 "tried_bases": tried, "cleared_fly_hold": cleared} if cleared else None)
    newest = max(gates, key=lambda node: (node.created_at, node.id), default=None)
    timed = (delay is not None and blocked is not None and operational(blocked.payload)
             and (newest is None or operational(newest.payload))
             and not any(blocked_gate_verdict(node.payload) is not None
                         for node in gates if node.payload.get("base") == base)
             and waited([blocked.created_at, *([newest.created_at] if newest else []), body.get("reserved_at")], delay))
    if not timed and (not tried or base in tried):
        return None
    moved = base is None or (bool(tried) and base not in tried)
    return {"base": base, "count": len(cards) + 1, "limit": limit, "prior_card": card.id, "tried_bases": tried,
            **({} if moved else {"after_seconds": delay})}


def offer(graph, mission_id, run_id, record, *, mode, live, automatic=False, retry_preflight=False,
          rearm_base=None, rearm_limit=0, rearm_delay=None):
    if mode not in {"merge", "recover"}:
        raise StorageError("storage.delivery_mode_invalid")
    # Most sweeps find the card already offered and unanswered. Read that
    # under a snapshot so a settlement tick never joins the queue of short
    # writers on the workspace commit-order lock (2026-09-25). Merge
    # composition does not hold that lock: its gate runs with no transaction
    # open, and push expected_base, the post-gate re-read, the repository
    # merge mutex and the attempt lease/epoch fence protect the base.
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        prior = episode(tx, mission_id, run_id, record, mode=mode, live=live)[-1]
        if prior and not answers(tx, prior) and not stale(prior):
            return prior, False
    with graph.transaction() as tx:
        mission, run, pr, payload, prior = episode(tx, mission_id, run_id, record, mode=mode, live=live)
        rearmed = None
        if prior:
            recorded = answers(tx, prior)
            # A reserved attempt whose holder died (lease expired) gets a
            # fresh door instead of a dead end.
            from .delivery_attempts import abandon_unissued_in
            retry = (preflight_abort(tx, mission_id, prior, pr)
                     if retry_preflight and not automatic and mode == 'merge' and recorded else None)
            rearmed = (rearm(tx, mission_id, prior, pr, base=rearm_base, limit=rearm_limit, delay=rearm_delay,
                             cleared_hold=cleared_fly_hold(graph), deploy_root=getattr(graph, "state_root", None))
                       if rearm_base and not automatic and mode == "merge" and recorded else None)
            reoffer = (mode == "merge" and bool(recorded)
                       and (abandon_unissued_in(tx, mission_id, require_expired=True)
                            or unblocked_abort(tx, mission_id, prior, pr) or retry or rearmed))
            # An unanswered card whose approval window closed is replaced by
            # a fresh one; the old card can no longer drive the attempt.
            reoffer = reoffer or (not recorded and stale(prior))
            if not reoffer and (mode != "recover" or not recorded or recorded[0].payload.get("choice") != "defer"):
                return prior, False
            if retry:
                payload['preflight_retry'] = retry
            if rearmed:
                # A re-arm is a grant-path card: the Driver re-drives it
                # through merge_delivered exactly like the first attempt.
                automatic = True
                payload["rearm"] = rearmed
                payload["why_now"] = (f"Main moved to {rearmed['base'][:12]} after a red composition gate "
                                      "blocked the automatic merge. Agent OS re-arms the grant-authorized "
                                      f"merge once per new base ({rearmed['count']} of {rearmed['limit']})."
                                      if "after_seconds" not in rearmed else
                                      f"An operational failure blocked the automatic merge over "
                                      f"{rearmed['after_seconds']} seconds ago. Agent OS re-arms the grant-authorized "
                                      f"merge on main {rearmed['base'][:12]} ({rearmed['count']} of {rearmed['limit']}).")
                if "cleared_fly_hold" in rearmed:
                    payload["why_now"] = ("The Fly reconciliation hold cleared. Agent OS re-arms the grant-authorized "
                                          f"merge once for this hold ({rearmed['count']} of {rearmed['limit']}).")
                if "green_deploy" in rearmed:
                    green = rearmed["green_deploy"]
                    payload["why_now"] = (
                        f"Main's deploy gate proved {', '.join(green['modules'])} green again at "
                        f"{', '.join(sorted({commit[:12] for commit in green['covering'].values()}))} after a red "
                        "composition gate blocked the automatic merge. Agent OS re-arms the grant-authorized "
                        f"merge once for that gate receipt on main {rearmed['base'][:12]}.")
        card = tx.put_node("Decision", payload, {"creator": "agentos", "mission": mission_id})
        tx.put_edge(card.id, mission_id, "decides")
        event = tx.put_node("Event", {"kind": "delivery.recovery_requested", "at": utc_now(),
            "decision_id": card.id, "episode": payload["delivery_episode"], "mode": mode,
            "automatic_action": automatic, **({"rearm": rearmed} if rearmed else {})}, {"creator": "agentos"})
        tx.put_edge(run.id, event.id, "produced")
        return card, True


def answer(graph, decision, mission_id, *, choice, approver):
    with graph.transaction() as tx:
        card = tx.require(decision.id)
        if card.digest != decision.digest:
            raise StorageError("storage.delivery_decision_binding_mismatch")
        mission, run, pr = binding(tx, str(card.payload.get("run_id") or ""))
        row = mission_row(tx, mission_id, run.id)
        if mission.id != mission_id or row["state"] != "DRAFT_READY":
            raise StorageError("storage.delivery_state_changed")
        bound_card(tx, card, mission_id, run, pr)
        reviewed(tx, run, pr.payload["head_commit"])
        if answers(tx, card) or latest(tx, card.payload["delivery_episode"]).id != card.id:
            raise StorageError("storage.delivery_decision_already_answered")
        if choice == "resume":
            # The native external-effect intent/reconciler must be installed
            # before an owner answer can enter the legacy merge executor.
            raise StorageError("storage.native_delivery_execution_unavailable")
        if choice != "defer":
            raise StorageError("storage.delivery_choice_invalid")
        recorded = tx.put_node("Answer", {"choice": choice, "approver": approver,
            "delivery_episode": card.payload["delivery_episode"], "delivery_mode": card.payload["delivery_mode"]},
            {"creator": approver})
        tx.put_edge(recorded.id, card.id, "answers")
        event = tx.put_node("Event", {"kind": "delivery.recovery_answered", "at": utc_now(),
            "decision_id": card.id, "choice": choice, "mode": card.payload["delivery_mode"], "actor": approver},
            {"creator": "agentos"})
        tx.put_edge(run.id, event.id, "produced")
        set_blocked_in(tx.conn, tx.scope, tx.project, mission_id,
            "Delivery remains open by your choice; no merge or recovery runs automatically.", expected_version=row["version"])
        return recorded
