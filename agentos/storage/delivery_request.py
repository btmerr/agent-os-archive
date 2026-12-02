"""Public and delegated merge requests use the native one-attempt executor."""

import re
import sys
import threading
import time
import traceback

from agentos.ids import utc_now
from agentos.mission_contract import mission_contract
from agentos.runner.deliver import PullRequestRecord
from .database import StorageError, commit_order_busy
from .delivery_settlement import binding, related
from .delivery_recovery_cards import offer, answers

# After a core restart the worker's startup phases (canaries, reconcile,
# dispatch, recovery) hold the workspace commit-order lock for minutes across
# every resident project. A merge that arrived then died on the 15 s lock
# wait (LockNotAvailable, 2026-10-12 06:59 restart). The worker publishes its
# startup barrier in the heartbeat; a merge waits on it instead of failing.
STARTUP_WAIT_SECONDS = 120.0
# Then a wait that still times out behind another writer is contention, not
# a fault: retry the idempotent request a few times before reporting it.
CONTENTION_RETRIES = 4


def merge(service, row, *, delegated_by, automatic, wait, goal_delegation=None,
          sleep=time.sleep, clock=time.monotonic):
    """Wait on the worker startup barrier, then merge; retry only lock contention.

    ``wait=False`` callers (pipeline re-drives) get ``merge_busy`` instead of
    blocking, exactly as they do behind a rival's landing lock.
    """
    from agentos.worker import startup_in_progress
    if automatic:
        from agentos.core_release import release_draining
        if release_draining(getattr(service, 'state_root', None)):
            # A gated core release is draining running work. An automatic
            # merge would start a merge gate, which defers the release again
            # (2026-11-14: held four hours behind back-to-back merges).
            _record_deferral(service, row['run_id'], 'release_drain')
            return {'merged': False, 'reason': 'merge_busy', 'release_drain': True}
    deadline = clock() + STARTUP_WAIT_SECONDS
    attempt = 0
    while True:
        startup = startup_in_progress(service.state_root)
        if startup is not None and clock() < deadline:
            if not wait:
                return {'merged': False, 'reason': 'merge_busy', 'startup': startup}
            sleep(min(5.0, max(0.1, deadline - clock())))
            continue
        try:
            return _merge_once(service, row, delegated_by=delegated_by, automatic=automatic, wait=wait,
                               goal_delegation=goal_delegation)
        except Exception as exc:
            if not commit_order_busy(exc):
                raise
            if not wait:
                return {'merged': False, 'reason': 'merge_busy', 'contention': 'commit_order'}
            attempt += 1
            if attempt > CONTENTION_RETRIES:
                raise
            sleep(min(5.0, 2.0 * attempt))


def _merge_once(service, row, *, delegated_by, automatic, wait, goal_delegation=None):
    graph = service.graph
    with graph.transaction() as tx:
        mission, run, pr = binding(tx, row['run_id'])
        record = PullRequestRecord(number=pr.payload['number'], url=pr.payload['url'],
            repository=pr.payload['repository'], base_branch='main',
            head_branch=pr.payload['head_branch'], head_commit=pr.payload['head_commit'], is_draft=True)
    if automatic:
        grant = service.merge_grants.automatic(record.repository)
        if grant is None:
            return {'merged': False, 'reason': 'merge_not_delegated'}
        delegated_by = service.merge_grants.attribution(grant)
    card, _ = offer(graph, mission.id, run.id, record, mode='merge', live={}, automatic=automatic,
                    retry_preflight=not automatic)
    if automatic and card.payload.get('preflight_retry') is not None:
        return {'merged': False, 'reason': 'delivery_explicit_retry_required'}
    with graph.transaction() as tx:
        if answers(tx, card):
            from .delivery_attempts import in_progress
            live = in_progress(tx, mission.id)
            if live is not None and live['lease_alive']:
                return {'merged': False, 'reason': 'merge_in_progress', 'attempt_id': live['attempt_id'],
                        'phase': live['phase'], 'attempt_age_seconds': live['age_seconds'],
                        'lease_until': live['lease_until']}
            return {'merged': False, 'reason': 'delivery_attempt_already_recorded'}
    from .delivery_execution import resume
    try:
        consumed = resume(service, card, mission.id, approver=delegated_by, wait=wait, automatic=automatic,
                          goal_delegation=goal_delegation)
    except StorageError as exc:
        if service._receipt_for(run.id, 'merge') is None:
            # Another mission's attempt holds the project: the reservation
            # refused before it answered the card, so nothing was tried.
            if automatic and str(exc) == HELD:
                _record_deferral(service, run.id, 'repository_held', decision_id=card.id)
            raise
        consumed = True
    receipt = service._receipt_for(run.id, 'merge')
    if receipt is not None:
        return {'merged': True, 'sha': receipt.payload['sha'], 'receipt_id': receipt.id}
    # A closed pull request also consumes nothing: resume records the
    # close-out before it reserves an attempt. That is no lock contention.
    closed = None if consumed else service._closed_pull_request_result(mission.id, run.id)
    if closed is not None:
        return closed
    return {'merged': False, 'reason': 'delivery_attempt_recorded' if consumed else 'merge_busy'}


REDRIVE = 'delivery.automatic_redrive'
# An automatic merge refused only because the project was held or a release
# was draining. The sweep re-drives it once that condition clears.
DEFERRED = 'delivery.automatic_merge_deferred'
HELD = 'storage.delivery_repository_held'
_redrives_lock = threading.Lock()
# Background automatic re-drives still running, one per repository.
_redrives: dict = {}


def _record_deferral(service, run_id, reason, *, decision_id=None):
    """Record why this Build's automatic merge waited (release_drain or repository_held)."""
    from .delivery_recovery_cards import latest
    with service.graph.transaction() as tx:
        _mission, run, pr = binding(tx, run_id)
        episode = f"{run.id}:{pr.payload['head_commit']}"
        if decision_id is None:
            card = latest(tx, episode)
            decision_id = card.id if card is not None else None
        event = tx.put_node('Event', {'kind': DEFERRED, 'at': utc_now(), 'reason': reason, 'episode': episode,
            **({'decision_id': decision_id} if decision_id else {})}, {'creator': 'agentos'})
        tx.put_edge(run.id, event.id, 'produced')


def non_effect_land_claim(graph, tx, claim, *, correction=False):
    return bool(land_claim_evidence(graph, tx, claim, correction=correction))


def land_claim_evidence(graph, tx, claim, *, correction=False):
    """Keep old claims; only a recorded native preflight no-effect can be retried."""
    from .node_reads import iter_select
    from .delivery_attempts import latest as latest_attempt, created_at
    from .delivery_recovery_cards import preflight_abort
    if claim.payload.get('action') != 'land':
        return None
    fields = {key: claim.payload.get(key) for key in ('mission_id', 'mission_version', 'world_digest')}
    events = iter_select(graph, 'Event', payload={'kind': 'operator_brain.action', 'action': 'land', **fields},
                         provenance={'creator': claim.provenance.get('creator')}, newest_first=False)
    outcome = next((event for event in events if created_at(tx, event.id) > created_at(tx, claim.id)), None)
    result = outcome.payload.get('result') if outcome else None
    if (outcome is None or outcome.payload.get('status') != 'success'
            or outcome.payload.get('goal_delegation') != claim.payload.get('goal_delegation')
            or not isinstance(result, dict) or result.get('merged') is not False
            or result.get('reason') not in {'delivery_attempt_already_recorded', 'delivery_attempt_recorded', 'merge_busy'}):
        return None
    # The outcome proves this claim, not whatever another later attempt did.
    # In particular, a later completed red cannot erase an earlier refusal.
    position = created_at(tx, outcome.id)
    fact = latest_attempt(tx, fields['mission_id'], before_position=position)
    if fact is None:
        return None
    body = fact['payload']
    mission, _run, pr = binding(tx, body['run_id'])
    proof = (preflight_abort(tx, mission.id, tx.require(body['decision_id']), pr,
             before_position=position, correction=correction) if mission.id == fields['mission_id'] else None)
    return {'outcome_event_id': outcome.id, 'outcome_position': position, **proof} if proof else None


def _redrivable(tx, mission_id, card):
    """An unanswered card of an episode that began as an automatic merge and has no re-drive yet.

    A re-arm card (main moved after a red gate) is judged on its own: it
    follows earlier attempts of the episode by design, so only a re-drive
    marker bound to that card itself spends it. A recorded deferral is a
    refusal, not an interruption: ``_deferred`` judges that card instead.
    """
    from .delivery_attempts import in_progress
    if (card.payload.get('preflight_retry') is not None or answers(tx, card)
            or in_progress(tx, mission_id) is not None):
        return False
    episode = card.payload['delivery_episode']
    events = [node for node in related(tx, card.payload['run_id'], 'produced')
              if node.type == 'Event' and node.payload.get('episode') == episode
              and (node.payload.get('kind') in {REDRIVE, DEFERRED} or node.payload.get('automatic_action') is True)]
    if card.payload.get('rearm'):
        events = [node for node in events if node.payload.get('decision_id') == card.id]
    return {node.payload.get('kind') for node in events} == {'delivery.recovery_requested'}


def _deferred(tx, mission_id, card, state_root):
    """The cause when this card's episode last refused only as a deferral that has since cleared, else None.

    The card must be unanswered, current and no preflight retry; the
    Build DRAFT_READY. The episode's newest refusal fact must be a deferral
    event, with no later delivery attempt and no auto-merge-blocked card.
    The drain must be off and no attempt may hold the project. A re-drive
    marker carrying a cause spends this card for good.
    """
    from agentos.core_release import release_draining
    from . import delivery_attempt_heads as heads
    from .delivery_attempts import latest as latest_attempt, created_at
    from .delivery_decisions import mission_row
    from .delivery_recovery_cards import blocked_card, latest, stale
    if (card.payload.get('delivery_mode') != 'merge' or card.payload.get('preflight_retry') is not None
            or answers(tx, card) or stale(card)):
        return None
    mission, run, pr = binding(tx, card.payload['run_id'])
    episode = card.payload['delivery_episode']
    if (mission.id != mission_id or mission_row(tx, mission_id, run.id)['state'] != 'DRAFT_READY'
            or episode != f"{run.id}:{pr.payload['head_commit']}" or latest(tx, episode).id != card.id):
        return None
    events = [node for node in related(tx, run.id, 'produced')
              if node.type == 'Event' and node.payload.get('episode') == episode]
    if any(node.payload.get('kind') == REDRIVE and node.payload.get('decision_id') == card.id
           and node.payload.get('cause') for node in events):
        return None
    deferrals = [(created_at(tx, node.id), node) for node in events if node.payload.get('kind') == DEFERRED]
    if not deferrals:
        return None
    position, deferral = max(deferrals, key=lambda item: (item[0], item[1].id))
    attempt = latest_attempt(tx, mission_id)
    if ((attempt is not None and attempt['position'] > position) or blocked_card(tx, mission_id, pr) is not None
            or deferral.payload.get('reason') not in {'release_drain', 'repository_held'}
            or release_draining(state_root)):
        return None
    try:
        heads.project_idle(tx)
    except StorageError:
        return None
    return deferral.payload['reason']


def rearm_base(graph, mission_id, run, record, remote, *, mode, limit, delay=None):
    """The current main base when a blocked grant-path merge may re-arm on it, else None.

    The graph pre-check runs first so the remote ref read happens only for a
    mission whose latest automatic attempt a red gate or an operational
    failure blocked within the cap. An operational blocker older than
    ``delay`` seconds may re-arm on the base it was already tried on. Deploy
    gate receipts under the graph's state root may re-arm a red gate whose
    modules main later proved green.
    """
    from .database import require_project
    from .delivery_recovery_cards import cleared_fly_hold, latest, rearm
    from .graph import GraphStore
    if remote is None or mode != 'merge' or limit < 1:
        return None
    # A snapshot read, like offer's first pass: a sweep tick must never
    # queue on the workspace commit-order lock just to look.
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        card = latest(tx, f"{run.id}:{record.head_commit}")
        if card is None:
            return None
        _mission, _run, pr = binding(tx, run.id)
        if rearm(tx, mission_id, card, pr, base=None, limit=limit, delay=delay,
                 cleared_hold=cleared_fly_hold(graph), deploy_root=getattr(graph, 'state_root', None)) is None:
            return None
    try:
        base = str(remote.resolve_merge_inputs(record).get('base') or '')
    except Exception:
        return None
    return base if re.fullmatch(r'[0-9a-f]{40}', base) else None


def redrive(service, mission_id, card, result):
    """Re-drive an interrupted or re-armed grant-covered automatic merge once per card.

    A restart can stop the process that owned the automatic merge before it
    reserved an attempt, or between its abort and its blocker record. The
    sweep then finds the episode's latest card unanswered. A re-arm card
    (main moved after a red gate, owner ruling 2026-10-12) arrives the same
    way. This re-drive goes through merge_delivered, so the grant check, the
    prospective gate, the attempt fence and push expected_base stay the only
    authority. A blocked mission (other than the gate block a re-arm answers),
    a live attempt or an earlier re-drive leaves the card to the owner.
    An automatic merge deferred only by another attempt's project hold or
    the release drain is re-driven once after that clears (``_deferred``);
    its marker records the cause. Every other refusal stays on its card.
    The merge runs on a daemon thread; ``settle_redrives`` waits for it.
    """
    from agentos.delivery_cards import GATE_BLOCKED_PREFIX
    graph = service.graph
    blocked = str(service._mission_row(mission_id)['blocked_reason'] or '')
    mode = card.payload.get('delivery_mode')
    if mode not in {'merge', 'recover'}:
        return result
    grant = service.merge_grants.automatic(card.payload.get('repository'))
    if grant is None:
        return result
    reissued = _gate_reissue(service, mission_id, card)
    if reissued:
        return {**result, 'gate_reissue': reissued, 'automatic_action': True, 'read_only': False}
    if mode == 'recover':
        return result
    if blocked and not (card.payload.get('rearm') and blocked.startswith(GATE_BLOCKED_PREFIX)):
        return result
    cause = None
    with graph.transaction() as tx:
        if not _redrivable(tx, mission_id, card):
            cause = None if blocked else _deferred(tx, mission_id, card, getattr(service, 'state_root', None))
            if cause is None:
                return result
    repository = dict(mission_contract(graph.require(mission_id).payload).repository.values)
    # The merge itself runs the composition gate and host proof, so it leaves
    # the Driver tick: one background re-drive per repository at a time.
    slot = repr(sorted(repository.items()))
    with _redrives_lock:
        if slot in _redrives:
            return result
        worker = threading.Thread(target=_redrive_later, args=(service, mission_id, card, grant, repository, slot),
                                  kwargs={'cause': cause}, name=f"delivery-redrive-{mission_id}", daemon=True)
        _redrives[slot] = worker
        try:
            worker.start()
        except BaseException:
            del _redrives[slot]
            raise
    return {**result, 'reason': 'delivery_automatic_redrive', 'automatic_action': True, 'read_only': False}


def _redrive_later(service, mission_id, card, grant, repository, slot, *, cause=None):
    """Take the landing lock, mark the card re-driven, then merge without waiting.

    ``cause`` names the cleared deferral (release_drain or repository_held)
    a deferred card is re-driven for; None is the interrupted-merge re-drive.
    """
    graph = service.graph
    try:
        lock = service._repo_merge_lock(repository)
        if not lock.acquire(blocking=False):
            return
        try:
            if cause is not None and str(service._mission_row(mission_id)['blocked_reason'] or ''):
                return
            # The marker commits before the merge, under the landing lock, so a
            # stop during the re-drive can never earn this episode a second one.
            with graph.transaction() as tx:
                if (not _redrivable(tx, mission_id, card) if cause is None
                        else _deferred(tx, mission_id, card, getattr(service, 'state_root', None)) != cause):
                    return
                marker = tx.put_node('Event', {'kind': REDRIVE, 'at': utc_now(), 'decision_id': card.id,
                    'episode': card.payload['delivery_episode'], **({'cause': cause} if cause else {})},
                    {'creator': 'agentos'})
                tx.put_edge(card.payload['run_id'], marker.id, 'produced')
            service.merge_delivered(mission_id, wait=False, automatic=True,
                                    delegated_by=service.merge_grants.attribution(grant))
        finally:
            lock.release()
    except Exception:
        print(f"delivery automatic re-drive of mission {mission_id} failed", file=sys.stderr, flush=True)
        traceback.print_exc()
    finally:
        with _redrives_lock:
            if _redrives.get(slot) is threading.current_thread():
                del _redrives[slot]


def settle_redrives(timeout=None):
    """Wait for background re-drives that are still running; True when none remain."""
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        with _redrives_lock:
            alive = [thread for thread in _redrives.values() if thread.is_alive()]
        if not alive:
            return True
        for thread in alive:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            thread.join(remaining)
            if thread.is_alive():
                return False


def _reissue_facts(tx, mission_id, card, *, base, limit, delay):
    """Exact native pre-issue refusal, its gate history and the existing re-arm verdict."""
    from agentos.mission_contract import mission_contract
    from .delivery_attempts import latest as latest_attempt, in_progress
    from .delivery_decisions import mission_row
    from .delivery_gates import receipts
    from .delivery_recovery_cards import automatic_card, blocked_card, own_lane_modules, rearm
    mission, run, pr = binding(tx, card.payload['run_id'])
    fact = latest_attempt(tx, mission_id)
    attempt = fact['payload'] if fact else {}
    stopped = (mission.id == mission_id and attempt.get('phase') == 'aborted'
        and attempt.get('decision_id') == card.id and attempt.get('gate_id') is None
        and attempt.get('inputs_id') is None and attempt.get('observation_id') is None
        and automatic_card(tx, card) and in_progress(tx, mission_id) is None)
    proofs = receipts(tx, run.id, pr)
    gates = [dict(node.payload) for node in proofs]
    blocker = blocked_card(tx, mission_id, pr)
    cards = [node for node in related(tx, mission_id, 'decides', 'in')
             if node.type == 'Decision' and node.payload.get('delivery_episode') == card.payload['delivery_episode']]
    tried = {proof['base'] for proof in gates if proof.get('base')}
    for prior in cards:
        rearmed = prior.payload.get('rearm') or {}
        tried.update(rearmed.get('tried_bases') or [])
        if rearmed.get('base'):
            tried.add(rearmed['base'])
    # A provider refusal before receipt publication still has the retained
    # candidate's recorded base; require main to have moved beyond it too.
    if not tried and (run.payload.get('allocation') or {}).get('base_commit'):
        tried.add(run.payload['allocation']['base_commit'])
    return {'state': mission_row(tx, mission_id, run.id)['state'] if stopped else None,
            'rearm_available': rearm(tx, mission_id, card, pr, base=base, limit=limit, delay=delay) is not None,
            'receipts': gates, 'blocked': dict(blocker.payload) if blocker else None,
            'own_modules': own_lane_modules(tx, run.id), 'tried_bases': tried,
            'own_paths': mission_contract(mission.payload).writable_paths,
            **_main_red_facts(tx, run.id, proofs)}


def _main_red_facts(tx, run_id, proofs):
    """What the main-red triage of the newest failed gate found, and whether it ended.

    The triage runs beside the delivery, so the blame for a red waits for it:
    settled once it reports or skips, or once its whole budget has passed.
    """
    from datetime import datetime, timezone
    from agentos.main_red import TRIAGE_BUDGET_SECONDS, TRIAGE_COMPLETE, TRIAGE_SKIPPED
    failed = [node for node in proofs if node.payload.get('disposition') != 'green']
    latest = max(failed, key=lambda node: (node.created_at, node.id), default=None)
    # Only a failed canonical gate is triaged (main_red.start_triage).
    if latest is None or latest.payload.get('disposition') != 'canonical_gate_failed':
        return {'main_red': (), 'triage_settled': True}
    candidate = latest.payload.get('candidate')

    def events(kind):
        return [node.payload for node in tx.produced_events(run_id, kind=kind)
                if node.payload.get('candidate') == candidate]
    complete = events(TRIAGE_COMPLETE)
    broken = {str(name) for payload in complete for name in payload.get('main_red_modules') or []}
    broken |= {str(payload['module']) for payload in events('main.red')
               if payload.get('status') == 'complete' and payload.get('module')}
    try:
        age = (datetime.now(timezone.utc)
               - datetime.fromisoformat(str(latest.created_at).replace('Z', '+00:00'))).total_seconds()
    except ValueError:
        age = TRIAGE_BUDGET_SECONDS * 2
    return {'main_red': tuple(sorted(broken)),
            'triage_settled': bool(complete or events(TRIAGE_SKIPPED)) or age > TRIAGE_BUDGET_SECONDS + 300}


def _conflict_facts(tx, mission_id, card):
    """Bind the recover card to its reviewed Build and latest conflict event."""
    from .delivery_decisions import mission_row
    from .delivery_recovery_cards import bound_card, reviewed
    mission, run, pr = binding(tx, card.payload['run_id'])
    bound_card(tx, card, mission_id, run, pr)
    head = card.payload['reviewed_head']
    reviewed(tx, run, head)
    events = tx.produced_events(run.id, kind='delivery.baselines_conflict_resolution')
    latest = max(events, key=lambda node: (node.created_at, node.id), default=None)
    return {'state': mission_row(tx, mission_id, run.id)['state'] if mission.id == mission_id else None,
            'reviewed_head': head, 'conflict': dict(latest.payload) if latest else None}


def _gate_reissue(service, mission_id, card):
    """Read current main only after a cheap native graph pre-check passes."""
    from pathlib import Path
    from agentos import gate_reissue, policy
    from .database import require_project
    from .graph import GraphStore
    graph = service.graph
    gate_reissue.link_successor(service, mission_id, card.payload['run_id'])
    gate_reissue.follow_up(service, mission_id, card.payload['run_id'])
    limit = policy.get_int('github.automerge_rearm_limit')
    delay = policy.get_int('github.automerge_rearm_delay_seconds')
    conflict = card.payload.get('delivery_mode') == 'recover'

    def read_facts(tx, base=None):
        if conflict:
            return _conflict_facts(tx, mission_id, card)
        return _reissue_facts(tx, mission_id, card, base=base, limit=limit, delay=delay)

    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        _conversation, lineage, _markers = gate_reissue.planning_lineage(graph, mission_id)
        facts = read_facts(tx)
        # A refused re-issue may still be the Build's own test red, which earns
        # the lineage's one corrective reply instead; it needs no remote read.
        corrective = False
        if conflict:
            if not gate_reissue.conflict_precheck(**facts, lineage=lineage):
                return None
        else:
            corrective = not gate_reissue.precheck(**facts, lineage=lineage)
            if corrective and not gate_reissue.corrective_eligible(**facts, lineage=lineage):
                return None
        mission, _run, pr = binding(tx, card.payload['run_id'])
        record = PullRequestRecord(number=pr.payload['number'], url=pr.payload['url'],
            repository=pr.payload['repository'], base_branch='main', head_branch=pr.payload['head_branch'],
            head_commit=pr.payload['head_commit'], is_draft=True)
    if corrective:
        return gate_reissue.correct(service, mission_id, card.payload['run_id'], record.head_commit,
            facts=read_facts)
    try:
        remote = service.remote_factory(Path(mission_contract(mission.payload).repository.root))
        base = str(remote.resolve_merge_inputs(record).get('base') or '')
    except Exception:
        return None
    if conflict:
        return gate_reissue.queue_conflict(service, mission_id, card.payload['run_id'], record.head_commit,
            current_main=base, facts=read_facts)
    return gate_reissue.queue(service, mission_id, card.payload['run_id'], record.head_commit,
        current_main=base, facts=lambda tx: read_facts(tx, base))
