"""One planning reply for a reviewed Build stranded by a pre-landing gate failure.

An unrelated red earns an unchanged re-issue on current main; a test red in
the Build's own modules, or in the focused scope its own deploy-context gate
selected, or whose receipt's bounded failure output names a writable file,
or a failing result of its own pre-landing host proof earns a corrective
reply instead. File evidence matches whole paths (including in absolute
paths), Python dotted modules, or bare test module names. Both spend the
same once-per-lineage budget, so a lineage never receives both kinds.
An automatic conflict fix declined for anything except landing contention
also earns that re-issue, re-applied on current main from the retained head.

Separately, a SPEC_READY Mission whose writable paths origin/main has since
changed earns at most one refresh reply per main commit, two in all, from a
budget of its own.
"""

import re
from pathlib import Path
import tempfile

from .ids import ulid, utc_now
from .storage.delivery_recovery_cards import operational, TEST_VERDICTS

REQUESTED = 'delivery.gate_reissue_requested'
METHOD = 'gate_reissue'
CORRECTIVE_REQUESTED = 'delivery.gate_corrective_requested'
CORRECTIVE_METHOD = 'gate_corrective'
# Marker kind -> the supersedes method its successor Mission is linked with.
METHODS = {REQUESTED: METHOD, CORRECTIVE_REQUESTED: CORRECTIVE_METHOD}
# A SPEC_READY Mission's stale-spec refresh marker; deliberately outside METHODS.
REFRESH_REQUESTED = 'planning.stale_spec_refresh_requested'
REFRESH_METHOD = 'stale_spec_refresh'
REFRESH_LIMIT = 2
REFRESH_PAGE = 200
OUTPUT_LIMIT = 1500
# Gate failures must not become new readiness requirements in the corrected spec.
NO_NEW_CRITERIA = (
    'Add no success criterion, host proof or verification command for a check that failed '
    'in the gate: the composition gate runs it again on the corrected candidate.')
ACTOR = 'agentos'
COMMIT = re.compile(r'[0-9a-f]{40}')
# Readiness, not the planner, sizes a continuation for the retained diff.
RETAINED_ENVELOPE = (
    'Readiness then adds each file the retained candidate changes from the base to writable_paths and '
    'raises max_files and max_diff_lines to cover that complete diff plus the limits this spec sets, '
    'keeping every criterion, proof command and owner execution choice; set the limits for your own change.')
# An Executor starting-point reply records a retained commit as the start.
STARTING_POINT = "executor's starting point"
_STARTING_COMMIT = re.compile(r'\b(?:retained candidate commit|survives as commit)\s+([^\s.,;:]+)')


def _operational(payload):
    # This blocker needs a fresh plan, but deliberately does not broaden re-arm.
    return operational(payload) or (
        not payload.get('failed_modules') and not payload.get('wedged_modules')
        and (payload.get('disposition') == 'fly_reconciliation_required'
             or payload.get('blocker') == 'fly_reconciliation_required'
             or 'blocked auto-merge: fly_reconciliation_required;' in str(payload.get('why_now') or '')))


def eligible(*, state, rearm_available, receipts, blocked, own_modules, tried_bases,
             current_main, lineage, own_paths=(), main_red=(), triage_settled=True):
    """Pure verdict requiring an observed main different from every attempted base."""
    return bool(COMMIT.fullmatch(str(current_main)) and current_main not in tried_bases
                and precheck(state=state, rearm_available=rearm_available, receipts=receipts,
                    blocked=blocked, own_modules=own_modules, tried_bases=tried_bases, lineage=lineage,
                    own_paths=own_paths, main_red=main_red))


def precheck(*, state, rearm_available, receipts, blocked, own_modules, tried_bases, lineage, own_paths=(),
             main_red=(), triage_settled=True):
    """Base-independent eligibility facts, checked before reading the remote ref.

    ``main_red`` names modules the main-red triage found failing on main as
    well: such a red is not the Build's own, whatever its files impact.
    """
    if (state != 'DRAFT_READY' or rearm_available or any(lineage.values())
            or not blocked or blocked.get('kind') != 'auto_merge_blocked'
            or not tried_bases or any(not COMMIT.fullmatch(str(base)) for base in tried_bases)):
        return False
    failures = [proof for proof in receipts if proof.get('disposition') != 'green']
    if not failures:
        return _operational(blocked)
    for proof in failures:
        red = _red(proof)
        if _own_red(proof, own_modules, own_paths, main_red):
            return False
        if not (_operational(proof) or (red and proof.get('disposition') in TEST_VERDICTS)):
            return False
    return True


def _red(proof):
    return set(proof.get('failed_modules') or []) | set(proof.get('wedged_modules') or [])


def _scope_modules(proof):
    """Modules the receipt's focused gate scope selected for this Build.

    The scope counts only when it is bound to this receipt: judged against
    the receipt's base by the declarations of the exact head the gate ran.
    No scope, a full or blocked scope, or one bound elsewhere selects none.
    """
    gate = proof.get('gate_receipt')
    gate = gate if isinstance(gate, dict) else {}
    result = gate.get('result') if isinstance(gate.get('result'), dict) else {}
    binding = gate.get('binding') if isinstance(gate.get('binding'), dict) else {}
    scope = result.get('gate_scope')
    head = binding.get('head_commit')
    if (not isinstance(scope, dict) or scope.get('kind') != 'focused'
            or not COMMIT.fullmatch(str(head)) or not COMMIT.fullmatch(str(proof.get('base')))
            or scope.get('base_commit') != proof.get('base') or scope.get('declarations_commit') != head):
        return set()
    return {str(name) for key in ('modules', 'host_proof_modules')
            for name in (scope.get(key) if isinstance(scope.get(key), list) else [])}


def _path_names(own_paths):
    """Exact file paths, Python modules, and test module stems; no directory prefixes."""
    for path in own_paths:
        if not path or path.endswith('/'):
            continue
        yield path
        if path.endswith('.py'):
            module = path[:-3].replace('/', '.')
            yield module
            stem = module.rsplit('.', 1)[-1]
            if stem.startswith('test_'):
                yield stem


def _evidence_modules(proof, own_paths):
    # The deploy receipt's failure output is already bounded; search all of it.
    output = f'{_output_tail(proof)}\n{_failure_output(proof)}'
    for name in _path_names(own_paths):
        # A slash may precede a relative file path in an absolute traceback.
        left = r'[\w.-]' if '/' in name else r'[\w./-]'
        if re.search(rf'(?<!{left}){re.escape(name)}(?![\w./-])', output):
            return _red(proof)
    return set()


def _own(proof, own_modules, own_paths=()):
    return set(own_modules) | _scope_modules(proof) | _evidence_modules(proof, own_paths)


def _own_red(proof, own_modules, own_paths=(), main_red=()):
    """The receipt's red modules that are the Build's own and not red on main too."""
    broken = {str(name).removeprefix('tests.') for name in main_red}
    return {name for name in _red(proof) & _own(proof, own_modules, own_paths)
            if str(name).removeprefix('tests.') not in broken}


def _host_failures(proof, mission_id=None, reviewed_head=None):
    """Failing results of the Build's own pre-landing host proof on this receipt.

    The summary must name a Mission and the receipt's own candidate; when the
    caller knows the Build and its reviewed head, both must match too.
    """
    if proof.get('disposition') != 'protected_acceptance_failed':
        return []
    protected = proof.get('protected_acceptance')
    summary = protected.get('host_proofs') if isinstance(protected, dict) else None
    if not isinstance(summary, dict) or not summary.get('mission_id'):
        return []
    head = summary.get('candidate_head')
    if (not COMMIT.fullmatch(str(head)) or head != proof.get('candidate')
            or (mission_id is not None and summary['mission_id'] != mission_id)
            or (reviewed_head is not None and head != reviewed_head)):
        return []
    return [row for row in summary.get('results') or []
            if isinstance(row, dict) and row.get('passed') is not True]


def corrective_eligible(*, state, rearm_available, receipts, blocked, own_modules, lineage, tried_bases=(),
                        mission_id=None, reviewed_head=None, own_paths=(), main_red=(), triage_settled=True):
    """Pure verdict for the Build's own red; base movement is irrelevant.

    While the main-red triage of the failed gate is unsettled the verdict is
    no: a correction asked before it ends can blame the Build for a module
    main already broke. A red the triage found on main is never its own.

    Own means a test red in its own modules or its bound gate scope, a red
    whose failure output names a writable file, or a failing result of its
    own host proof. ``tried_bases`` is accepted so the
    re-issue facts apply unchanged; ``mission_id`` and ``reviewed_head``
    narrow host proofs to this Build when the caller knows them.
    """
    if (state != 'DRAFT_READY' or rearm_available or any(lineage.values())
            or not blocked or blocked.get('kind') != 'auto_merge_blocked'):
        return False
    failures = [proof for proof in receipts if proof.get('disposition') != 'green']
    host = [proof for proof in failures if _host_failures(proof, mission_id, reviewed_head)]
    tests = [proof for proof in failures if not _host_failures(proof, mission_id, reviewed_head)]
    if not failures or any(proof.get('disposition') not in TEST_VERDICTS or not _red(proof)
                           for proof in tests):
        return False
    if not triage_settled:
        return False
    return bool(host) or any(_own_red(proof, own_modules, own_paths, main_red) for proof in tests)


def _failure_output(proof):
    """All failure evidence the deploy gate receipt retained, one block per failing test."""
    gate = proof.get('gate_receipt')
    result = gate.get('result') if isinstance(gate, dict) else None
    rows = result.get('failure_output') if isinstance(result, dict) else None
    return '\n\n'.join(
        f'{row["test"]}:\n{row["output_tail"]}' if row.get('test') else row['output_tail']
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict) and isinstance(row.get('output_tail'), str) and row['output_tail'].strip())


def _output_tail(proof):
    """The receipt's own bounded failure output, newest characters kept.

    A worktree gate keeps its output under ``canonical_result``; the deploy
    gate receipt keeps each failing test's evidence tail under
    ``failure_output``, and older receipts only their failing test names.
    """
    canonical = proof.get('canonical_result') or {}
    result = (proof.get('gate_receipt') or {}).get('result') or {}
    for text in (proof.get('output_tail'), proof.get('output'), canonical.get('output'), _failure_output(proof),
                 '\n'.join(str(name) for name in result.get('failing_tests') or [])):
        if isinstance(text, str) and text.strip():
            return text.strip()[-OUTPUT_LIMIT:]
    return '(no output recorded)'


def _command(row):
    command = row.get('command')
    return ' '.join(map(str, command)) if isinstance(command, (list, tuple)) else str(command or '(unnamed)')


def _host_tail(row):
    """A failing host proof result's own output, newest characters kept."""
    nested = [item for item in row.get('checks') or [] if isinstance(item, dict) and item.get('passed') is not True]
    local = row.get('local') if isinstance(row.get('local'), dict) else {}
    for text in (row.get('output_tail'), *(item.get('output_tail') for item in nested),
                 local.get('output_tail'), row.get('reason')):
        if isinstance(text, str) and text.strip():
            return text.strip()[-OUTPUT_LIMIT:]
    return '(no output recorded)'


def _own_reds(receipts, own_modules, mission_id, reviewed_head, own_paths=(), main_red=()):
    failures = [proof for proof in receipts if proof.get('disposition') != 'green']
    host = [row for proof in failures for row in _host_failures(proof, mission_id, reviewed_head)]
    tests = [proof for proof in failures if not _host_failures(proof, mission_id, reviewed_head)]
    red = set().union(*map(_red, tests))
    own = set().union(*(_own_red(proof, own_modules, own_paths, main_red) for proof in tests))
    return tests, host, red, own


def corrective_message(mission_id, reviewed_head, receipts, own_modules, own_paths=(), main_red=()):
    """Ask for a successor spec that fixes the Build's own red, without owner settings."""
    if not COMMIT.fullmatch(reviewed_head):
        raise ValueError('gate_reissue.reviewed_head_invalid')
    tests, host, red, own = _own_reds(receipts, own_modules, mission_id, reviewed_head, own_paths, main_red)
    broken = sorted(name for name in red
                    if str(name).removeprefix('tests.') in {str(item).removeprefix('tests.') for item in main_red})
    failed = []
    if red:
        failed.append(f'its composition gate failed in test modules {", ".join(sorted(red))}'
                      + (f', including its own {", ".join(sorted(own))}' if own else '')
                      + (f'; main itself fails in {", ".join(broken)}, so leave those alone' if broken else ''))
    if host:
        failed.append(f'its pre-landing host proof failed for {"; ".join(_command(row) for row in host)}')
    output = '\n\n'.join([*(f'{proof.get("disposition")} ({", ".join(sorted(_red(proof)))}):\n{_output_tail(proof)}'
                             for proof in tests),
                           *(f'protected_acceptance_failed host proof {_command(row)}:\n{_host_tail(row)}'
                             for row in host)])
    return (f'Correct the spec for Build {mission_id}: {"; ".join(failed)}. '
            f'The reviewed head commit is {reviewed_head}. Start from that retained candidate and keep its code '
            'except where this failure requires a change; change only what the failure shows. If a failing '
            'test module, deploy-context proof or host proof encodes behavior this Build intentionally changed, '
            "you may update it while preserving each assertion's intent, adding its file to writable_paths only "
            'when it is outside them. Keep every other success criterion, included scope, writable path, '
            'exclusion and limit unchanged, including all verification and authority bounds. '
            f'{RETAINED_ENVELOPE} '
            # 2026-11-07: both automatic corrections that night turned the failing gate
            # proofs into new criteria and host proofs, which readiness refused.
            f'{NO_NEW_CRITERIA} '
            'Name no commit in any success criterion. Request no delivery, model or effort override. '
            'Produce a new spec for ordinary approval.\n\n'
            f'Gate failure output:\n{output}')


def reply_message(mission_id, reviewed_head):
    """Ask for an unchanged spec, without synthesizing authenticated owner settings."""
    if not COMMIT.fullmatch(reviewed_head):
        raise ValueError('gate_reissue.reviewed_head_invalid')
    return (f'Re-issue the spec for Build {mission_id} unchanged on current main from its retained candidate. '
            f'The reviewed head commit is {reviewed_head}. Use that retained candidate as the reference '
            'for the same outcome. Keep every success criterion, included scope, writable path, exclusion '
            'and limit unchanged, including all verification and authority bounds. '
            f'{RETAINED_ENVELOPE} Produce a new spec for ordinary approval.')


def conflict_precheck(*, state, lineage, conflict, reviewed_head):
    """Pure conflict facts checked before observing the remote main commit."""
    return bool(state == 'DRAFT_READY' and not any(lineage.values())
                and COMMIT.fullmatch(str(reviewed_head)) and conflict
                and conflict.get('outcome') == 'declined' and conflict.get('reason')
                and conflict['reason'] != 'landing_busy'
                and conflict.get('attempted_head') == reviewed_head)


def conflict_eligible(*, current_main, **facts):
    """A declined fix needs an observed full main commit and a clean lineage."""
    return bool(COMMIT.fullmatch(str(current_main)) and conflict_precheck(**facts))


def conflict_message(mission_id, reviewed_head, current_main, conflicts):
    """Preserve the spec while asking planning to refit the named conflicts."""
    return (reply_message(mission_id, reviewed_head)
            + f' Observed origin/main is {current_main}; set repository.base_commit to that commit. '
            'Re-apply the retained candidate onto that main, adapting only where needed in the '
            f'conflicting files named by the conflict event: {", ".join(conflicts) or "(none recorded)"}. '
            'Keep the same outcome and all existing verification and authority bounds.')


def _neighbors(graph, identity, relation, direction='out', node_type=None):
    return [node for _, node in graph.neighbors(identity, edge_type=relation, direction=direction)
            if node_type is None or node.type == node_type]


def _reply_job_state(graph, job_id):
    """Patchable native job read, imported only when a request needs checking."""
    from .storage.job_views import JobViews
    return JobViews(graph, graph.blobs).read(job_id)


def blocking_reply_request(graph, mission_id):
    """This Build's system reply still owns planning or has published its successor."""
    markers = graph.produced_events(mission_id, kind=REFRESH_REQUESTED)
    for run in _neighbors(graph, mission_id, 'executed_as', node_type='Run'):
        for kind in METHODS:
            markers.extend(graph.produced_events(run.id, kind=kind))
    for marker in markers:
        if marker.payload.get('mission_id') != mission_id or not marker.payload.get('job_id'):
            continue
        job = _reply_job_state(graph, marker.payload['job_id'])
        if not job or job.get('kind') != 'reply':
            continue
        if job.get('status') in ('queued', 'running'):
            return marker
        result = job.get('result')
        if (job.get('status') == 'done' and isinstance(result, dict)
                and result.get('mission_id') and result['mission_id'] != mission_id):
            return marker
    return None


def reissue_source(graph, mission_id):
    """The reviewed head retained by this Mission's re-issue, corrective or revision reply.

    A follow-up reply resolves to the head its original marker retained.
    """
    mission = graph.get(mission_id)
    job = mission.provenance.get('planning_job') if mission else None
    if not job:
        return None
    conversations = _neighbors(graph, mission_id, 'proposes', 'in', 'Conversation')
    if len(conversations) != 1:
        return None
    found = _retained_marker(graph, job, conversations)
    if found is None:
        return None
    head = found[2]
    if not COMMIT.fullmatch(str(head)):
        raise ValueError('gate_reissue.reviewed_head_invalid')
    return head


def _head_fields():
    from .review_threads import REVISION_REQUESTED
    return {REQUESTED: 'reviewed_head', CORRECTIVE_REQUESTED: 'reviewed_head', REVISION_REQUESTED: 'head'}


def _retained_marker(graph, job, conversations):
    """(kind, marker, head) of the reply marker ``job`` answers in this conversation ancestry.

    A follow-up resolves to the head its original marker retained; the head
    is returned as recorded. None when no marker in the ancestry names the job.
    """
    heads = _head_fields()
    pending, seen, markers = list(conversations), set(), []
    while pending and len(seen) < 1000:
        conversation = pending.pop()
        if conversation.id in seen:
            continue
        seen.add(conversation.id)
        pending.extend(_neighbors(graph, conversation.id, 'supersedes', node_type='Conversation'))
        for proposal in _neighbors(graph, conversation.id, 'proposes', node_type='Mission'):
            for run in _neighbors(graph, proposal.id, 'executed_as', node_type='Run'):
                for kind in heads:
                    markers.extend(graph.produced_events(run.id, kind=kind))
    if pending:
        raise ValueError('gate_reissue.lineage_unobservable')
    for marker in markers:
        if marker.payload.get('job_id') != job or marker.payload.get('conversation_id') not in seen:
            continue
        kind = marker.payload['kind']
        source = graph.require(marker.payload['follow_up_of']) if marker.payload.get('follow_up_of') else marker
        if (source.payload.get('kind') != kind
                or source.payload.get('conversation_id') not in seen
                or source.payload.get('run_id') != marker.payload.get('run_id')
                or source.payload.get('mission_id') != marker.payload.get('mission_id')):
            raise ValueError('gate_reissue.source_invalid')
        return kind, marker, source.payload.get(heads[kind])
    return None


def _reference(source, head, problem=None):
    reference = {'source': source, 'head_commit': head if isinstance(head, str) else None}
    if problem is None and not head:
        problem = 'missing', f'the {source} reply names no retained head commit'
    elif problem is None and not COMMIT.fullmatch(str(head)):
        problem = 'invalid', f'the {source} reply names {str(head)[:80]!r}, not a full commit id'
    if problem is not None:
        reference['problem'] = {'code': f'retained_reference_{problem[0]}', 'reason': problem[1]}
    return reference


def continuation_reference(graph, conversation, *, planning_job_id=None, texts=()):
    """The retained head a re-plan continues from, or None for an ordinary plan.

    A gate re-issue, corrective or review-revision reply is found by the
    marker its own planning job answers; an Executor starting-point reply
    by its text. Readiness sizes the plan from the bound base to this head;
    a missing, invalid or unobservable reference is kept as its ``problem``.
    """
    if planning_job_id:
        try:
            found = _retained_marker(graph, planning_job_id, [conversation])
        except (ValueError, RuntimeError) as error:
            # A forked, unbounded or dangling marker lineage blocks readiness.
            return _reference('gate_reply', None, ('unobservable', f'the reply marker is unusable: {error}'))
        if found is not None:
            return _reference(found[0], found[2])
    text = '\n'.join(str(item) for item in texts if item)
    if STARTING_POINT not in text:
        return None
    match = _STARTING_COMMIT.search(text)
    return _reference('executor_starting_point', match.group(1) if match else None)


def compose_reissue_start(manager, *, base, reviewed_head):
    """Squash a retained reviewed head onto the base and pin it before cleanup."""
    from .runner.worktrees import WorktreeError
    if not COMMIT.fullmatch(str(base)) or not COMMIT.fullmatch(str(reviewed_head)):
        raise ValueError('gate_reissue.commit_invalid')
    evidence = dict(base=base, reviewed_head=reviewed_head, prospective=None,
                    disposition='textual_conflicts', conflicts=[])
    manager._reject_executable_checkout_configuration(reviewed_head)
    with tempfile.TemporaryDirectory(prefix='agentos-gate-reissue-') as parent:
        scratch = Path(parent) / 'worktree'
        try:
            manager._git(manager.repository_root, 'worktree', 'add', '--detach', str(scratch), base)
            merge = manager._run_git(scratch, '-c', 'user.name=Agent OS', '-c',
                                     'user.email=agentos@local', 'merge', '--squash', '--no-commit', reviewed_head)
            conflicts = manager._git(scratch, 'diff', '--name-only', '-z', '--diff-filter=U')
            evidence['conflicts'] = sorted(filter(None, conflicts.split('\0')))
            if evidence['conflicts']:
                return evidence
            if merge.returncode:
                raise WorktreeError('gate_reissue.compose_failed', merge.stderr)
            manager._git(scratch, '-c', 'user.name=Agent OS', '-c', 'user.email=agentos@local',
                         'commit', '--allow-empty', '-m', 'Start from the reviewed head changes')
            head = manager._git(scratch, 'rev-parse', 'HEAD')
            manager._git(manager.repository_root, 'update-ref', f'refs/agentos/gate-reissue/{ulid()}', head)
            evidence.update(prospective=head, disposition='composed')
            return evidence
        finally:
            if scratch.exists():
                manager._git(manager.repository_root, 'worktree', 'remove', '--force', str(scratch))


def _compose_or_fall_back(manager, base, head):
    """The pinned start commit, or None for the bare base, and its start report.

    A reviewed head missing from the core checkout or conflicting with the
    base is reported, not raised; the executor then starts from the base.
    """
    report = {'applied': False, 'head': head, 'missing': False, 'conflicts': []}
    found = manager._run_git(manager.repository_root, 'cat-file', '-e', f'{head}^{{commit}}')
    if found.returncode:
        report['missing'] = True
        return None, report
    composed = compose_reissue_start(manager, base=base, reviewed_head=head)
    if composed['disposition'] == 'textual_conflicts':
        report['conflicts'] = composed['conflicts']
        return None, report
    report['applied'] = True
    return composed['prospective'], report


def prepare_start(service, mission_id, allocation):
    """Give a local Build planned from a reviewed head that code before executor entry.

    Returns the allocation and the start report, None without such a reply.
    """
    head = reissue_source(service.graph, mission_id)
    if head is None:
        return allocation, None
    manager = service._worktree_manager(allocation.repository_root)
    start, report = _compose_or_fall_back(manager, allocation.base_commit, head)
    if start is not None:
        allocation = manager.materialize_exact_candidate(allocation, head_commit=start)
    return allocation, report


def prepare_remote_start(service, mission_id, repository):
    """Pin a reviewed head's start commit in the core checkout for a remote worker.

    Returns the start commit, None for the bare base, and the start report.
    """
    head = reissue_source(service.graph, mission_id)
    if head is None:
        return None, None
    manager = service._worktree_manager(repository['root'])
    return _compose_or_fall_back(manager, repository['base_commit'], head)


def start_note(report):
    """The executor prompt note naming the reviewed head and whether its changes are applied."""
    if not report:
        return ''
    head = report['head']
    if report['applied']:
        return (f'REVIEWED HEAD START: this worktree starts one commit above the base with the changes of the '
                f'reviewed head commit {head} already applied. Keep that code except where this mission '
                'requires a change.')
    why = ('that commit is missing from the core checkout' if report.get('missing') else
           f'they conflict with the base in: {", ".join(report["conflicts"]) or "(none recorded)"}')
    return (f'REVIEWED HEAD START: the changes of the reviewed head commit {head} were not applied, because '
            f'{why}. This worktree starts from the bare base; re-apply what this mission still needs from '
            'that reviewed head here.')


def planning_lineage(graph, mission_id):
    """Read the Build's own conversation and all connected re-issue and corrective markers.

    Conversation ancestry also catches a fast reply before its Mission edge
    is linked. A fork or an unobservable lineage fails closed.
    """
    conversations = _neighbors(graph, mission_id, 'proposes', 'in', 'Conversation')
    if len(conversations) != 1:
        return None, {'unobservable': True}, []
    source = conversations[0]
    pending, seen, missions = [source], set(), {mission_id}
    newer = False
    while pending and len(seen) < 1000:
        conversation = pending.pop()
        if conversation.id in seen:
            continue
        seen.add(conversation.id)
        proposals = _neighbors(graph, conversation.id, 'proposes', node_type='Mission')
        missions.update(node.id for node in proposals)
        children = _neighbors(graph, conversation.id, 'supersedes', 'in', 'Conversation')
        newer = newer or (conversation.id == source.id and bool(children))
        pending.extend(children)
        pending.extend(_neighbors(graph, conversation.id, 'supersedes', node_type='Conversation'))
    if pending:
        return source, {'unobservable': True}, []
    # A Mission supersession may have been created outside this conversation.
    pending = list(missions)
    visited, markers, reissued = set(), [], False
    successor = bool(_neighbors(graph, mission_id, 'supersedes', 'in', 'Mission'))
    while pending and len(visited) < 1000:
        identity = pending.pop()
        if identity in visited:
            continue
        visited.add(identity)
        for run in _neighbors(graph, identity, 'executed_as', node_type='Run'):
            for kind in METHODS:
                markers.extend(graph.produced_events(run.id, kind=kind))
        for direction in ('out', 'in'):
            for edge, node in graph.neighbors(identity, edge_type='supersedes', direction=direction):
                if node.type == 'Mission':
                    reissued = reissued or edge.method in METHODS.values()
                    pending.append(node.id)
    return source, {'requested': bool(markers), 'successor': successor or newer,
                    'reissued': reissued, 'unobservable': bool(pending)}, markers


def _accept_reply(service, job_id, request, meta):
    # ServiceJobs.submit is an owner-facing adapter that replaces actor with
    # its principal. Native acceptance keeps this system-authored request.
    from .storage.jobs import JobStore
    graph = service.graph
    JobStore(graph.database, graph.blobs).accept(graph.scope, graph.project,
        job_id=job_id, kind='reply', request=request, meta=meta)


def _queue(service, mission_id, run_id, *, kind, admit):
    """Spend the lineage's one reply before accepting its native Job.

    ``admit(tx, lineage)`` re-reads native state under the same write
    transaction as the once-only check and Event, returning the reply text
    and marker fields, or None. A stop after that commit spends the reply;
    a later sweep must never manufacture a second request.
    """
    graph = service.graph
    with graph.transaction() as tx:
        conversation, lineage, _markers = planning_lineage(graph, mission_id)
        admitted = admit(tx, lineage)
        if admitted is None:
            return None
        message, fields = admitted
        job_id = ulid()
        request = {'conversation_id': conversation.id, 'message': message, 'actor': ACTOR}
        marker = tx.put_node('Event', {'kind': kind, 'at': utc_now(), 'mission_id': mission_id,
            'run_id': run_id, 'job_id': job_id, 'conversation_id': conversation.id, **fields}, {'creator': ACTOR})
        tx.put_edge(run_id, marker.id, 'produced')
    _accept_reply(service, job_id, request, {'source_kind': METHODS[kind], 'actor': ACTOR,
        'conversation_id': conversation.id, 'submitted_text': request['message'],
        'engine': str(conversation.payload.get('engine') or 'codex'), f'{METHODS[kind]}_event': marker.id})
    return {'job_id': job_id, 'event_id': marker.id}


def queue(service, mission_id, run_id, reviewed_head, *, current_main, facts):
    """Queue the unchanged re-issue; ``facts(tx)`` supplies the native gate facts."""
    if not COMMIT.fullmatch(str(current_main)) or not COMMIT.fullmatch(str(reviewed_head)):
        return None

    def admit(tx, lineage):
        if not eligible(**facts(tx), current_main=current_main, lineage=lineage):
            return None
        return reply_message(mission_id, reviewed_head), {'reviewed_head': reviewed_head,
                                                           'current_main': current_main}
    return _queue(service, mission_id, run_id, kind=REQUESTED, admit=admit)


def queue_conflict(service, mission_id, run_id, reviewed_head, *, current_main, facts):
    """Spend the existing re-issue budget for a declined automatic conflict fix."""
    def admit(tx, lineage):
        known = facts(tx)
        if (known['reviewed_head'] != reviewed_head
                or not conflict_eligible(**known, current_main=current_main, lineage=lineage)):
            return None
        conflicts = [str(path) for path in known['conflict'].get('conflicts') or []]
        return (conflict_message(mission_id, reviewed_head, current_main, conflicts),
                {'reviewed_head': reviewed_head, 'current_main': current_main, 'conflicts': conflicts})
    return _queue(service, mission_id, run_id, kind=REQUESTED, admit=admit)


def correct(service, mission_id, run_id, reviewed_head, *, facts, own_paths=()):
    """Queue the corrective reply for the Build's own red, from the same lineage budget."""
    if not COMMIT.fullmatch(str(reviewed_head)):
        return None

    def admit(tx, lineage):
        known = {'own_paths': own_paths, **facts(tx)}
        if not corrective_eligible(**known, lineage=lineage, mission_id=mission_id, reviewed_head=reviewed_head):
            return None
        _tests, host, red, own = _own_reds(known['receipts'], known['own_modules'], mission_id, reviewed_head,
                                        known['own_paths'], known.get('main_red') or ())
        return (corrective_message(mission_id, reviewed_head, known['receipts'], known['own_modules'],
                                   known['own_paths'], known.get('main_red') or ()),
                {'reviewed_head': reviewed_head, 'red_modules': sorted(red), 'own_red_modules': sorted(own),
                 'failed_host_proofs': [_command(row) for row in host]})
    return _queue(service, mission_id, run_id, kind=CORRECTIVE_REQUESTED, admit=admit)


def _job_result(service, job_id):
    from .storage.job_views import JobViews
    graph = service.graph
    job = JobViews(graph, graph.blobs).read(job_id)
    return job.get('result') if job and job['kind'] == 'reply' and job['status'] == 'done' else None


def _conversation_has_job(tx, conversation_id):
    """Any accepted job spends this conversation, regardless of its status or kind."""
    from .storage.database import require_project
    require_project(tx.conn, tx.scope, tx.project)
    return tx.conn.execute("SELECT 1 FROM jobs WHERE workspace_id=%s AND project_id=%s "
        "AND association_type='conversation' AND association_id=%s LIMIT 1",
        (tx.scope.workspace, tx.project, conversation_id)).fetchone() is not None


def _follow_up(service, mission_id, run_id, original, result):
    graph = service.graph
    kind = original.payload['kind']
    with graph.transaction() as tx:
        markers = [marker for name in METHODS for marker in tx.produced_events(run_id, kind=name)]
        if any(marker.payload.get('follow_up_of') == original.id for marker in markers):
            return
        conversation = graph.get(result['conversation_id'])
        if (conversation is None or conversation.type != 'Conversation'
                or original.payload['conversation_id'] not in {
                    node.id for node in _neighbors(graph, conversation.id, 'supersedes', node_type='Conversation')}
                or _neighbors(graph, conversation.id, 'supersedes', 'in', 'Conversation')
                or _conversation_has_job(tx, conversation.id)):
            return
        job_id = ulid()
        request = {'conversation_id': conversation.id, 'actor': ACTOR,
            'message': f'For Build {mission_id}, publish the spec you described as a proposal now. '
                       'Do not ask a question.'}
        marker = tx.put_node('Event', {'kind': kind, 'at': utc_now(), 'mission_id': mission_id,
            'run_id': run_id, 'job_id': job_id, 'conversation_id': conversation.id,
            'follow_up_of': original.id}, {'creator': ACTOR})
        tx.put_edge(run_id, marker.id, 'produced')
    _accept_reply(service, job_id, request, {'source_kind': METHODS[kind], 'actor': ACTOR,
        'conversation_id': conversation.id, 'submitted_text': request['message'],
        'engine': str(conversation.payload.get('engine') or 'codex'), f'{METHODS[kind]}_event': marker.id})


def follow_up(service, mission_id, run_id):
    """Once per system gate reply, ask a message-only planner result to publish its spec."""
    graph = service.graph
    markers = [marker for kind in METHODS for marker in graph.produced_events(run_id, kind=kind)]
    for marker in markers:
        if marker.payload.get('mission_id') != mission_id or 'follow_up_of' in marker.payload:
            continue
        result = _job_result(service, marker.payload['job_id'])
        if (not isinstance(result, dict) or not result.get('conversation_id') or result.get('mission_id')
                or not isinstance(result.get('message'), str) or not result['message'].strip()):
            continue
        _follow_up(service, mission_id, run_id, marker, result)


def refresh_message(mission_id, current_main):
    """Ask for the same spec on the observed main, without synthesizing owner settings."""
    if not COMMIT.fullmatch(str(current_main)):
        raise ValueError('gate_reissue.current_main_invalid')
    return (f'Refresh the spec for Mission {mission_id} on current main. origin/main is now {current_main}, '
            "and its new commits change at least one of this spec's writable paths. Produce the same spec "
            'with repository.base_commit naming that commit, re-fitted only where those new commits require it. '
            'Keep every success criterion, scope entry, writable path, exclusion, limit and verification '
            'command unchanged, including all authority bounds. '
            'Request no delivery, model or effort override. Produce a new spec for ordinary approval.')


def _active_conversation_job(tx, conversation_id):
    """A queued or running job on this conversation; finished jobs do not count."""
    from .storage.ideas import active_job
    return active_job(tx, [conversation_id], association_type='conversation')


def _stale_main(mission, git_runner):
    """The observed origin/main when it changed one of the Mission's writable paths."""
    from . import spec_gate
    from .mission_contract import mission_contract
    if mission is None or mission.type != 'Mission':
        return None
    try:
        root = mission_contract(mission.payload).repository.root
        check = spec_gate._base_freshness(mission.payload, root, git_runner)
    except (TypeError, ValueError):
        return None
    observed = (check.get('evidence') or {}).get('observed_commit')
    if check.get('status') != 'stale-with-writable-path-overlap' or not COMMIT.fullmatch(str(observed)):
        return None
    return observed


def _refresh_spent(markers, current_main):
    return len(markers) >= REFRESH_LIMIT or any(
        marker.payload.get('current_main') == current_main for marker in markers)


def _refresh_conversation(graph, tx, mission_id, current_main, active_job):
    """The proposing Conversation revision, when this refresh is still due."""
    rows = graph.mission_rows(mission_id=mission_id, limit=1, tolerate_missing=True)
    conversations = _neighbors(graph, mission_id, 'proposes', 'in', 'Conversation')
    if (not rows or rows[0].get('state') != 'SPEC_READY' or len(conversations) != 1
            or _refresh_spent(tx.produced_events(mission_id, kind=REFRESH_REQUESTED), current_main)):
        return None
    conversation = conversations[0]
    if (_neighbors(graph, conversation.id, 'supersedes', 'in', 'Conversation')
            or active_job(tx, conversation.id)):
        return None
    return conversation


def _refresh(service, mission_id, current_main, active_job):
    """Commit the Mission's refresh Event before accepting its native reply Job."""
    graph = service.graph
    with graph.transaction() as tx:
        conversation = _refresh_conversation(graph, tx, mission_id, current_main, active_job)
        if conversation is None:
            return None
        job_id = ulid()
        request = {'conversation_id': conversation.id, 'actor': ACTOR,
                   'message': refresh_message(mission_id, current_main)}
        marker = tx.put_node('Event', {'kind': REFRESH_REQUESTED, 'at': utc_now(), 'mission_id': mission_id,
            'current_main': current_main, 'job_id': job_id, 'conversation_id': conversation.id},
            {'creator': ACTOR})
        tx.put_edge(mission_id, marker.id, 'produced')
    _accept_reply(service, job_id, request, {'source_kind': REFRESH_METHOD, 'actor': ACTOR,
        'conversation_id': conversation.id, 'submitted_text': request['message'],
        'engine': str(conversation.payload.get('engine') or 'codex'), f'{REFRESH_METHOD}_event': marker.id})
    return {'mission_id': mission_id, 'job_id': job_id, 'event_id': marker.id}


def refresh_stale_specs(service, *, git_runner=None, active_job=None):
    """Ask each SPEC_READY Mission's planner once per main commit to refit a spec main made stale.

    Only an observed origin/main that changed a writable path counts; the
    step never fetches. Refresh markers sit on the Mission, outside
    ``METHODS``, so they spend no gate re-issue and are never followed up.
    """
    from .storage.project_graph import ProjectGraph
    graph = getattr(service, 'graph', None)
    if active_job is None:
        if not isinstance(graph, ProjectGraph):
            return []  # Native reply Jobs exist only in a project graph.
        active_job = _active_conversation_job
    queued = []
    for row in graph.mission_rows(states=['SPEC_READY'], limit=REFRESH_PAGE, tolerate_missing=True):
        mission_id = row['mission_id']
        if len(graph.produced_events(mission_id, kind=REFRESH_REQUESTED)) >= REFRESH_LIMIT:
            continue
        current_main = _stale_main(graph.get(mission_id), git_runner)
        refreshed = current_main and _refresh(service, mission_id, current_main, active_job)
        if refreshed:
            queued.append(refreshed)
    return queued


def link_successor(service, mission_id, run_id):
    """Backfill only the accepted reply's own Mission, leaving approval to the normal path."""
    graph = service.graph
    markers = [marker for kind in METHODS for marker in graph.produced_events(run_id, kind=kind)]
    for marker in markers:
        if marker.payload.get('mission_id') != mission_id:
            continue
        result = _job_result(service, marker.payload['job_id'])
        if not isinstance(result, dict) or not result.get('mission_id') or not result.get('conversation_id'):
            continue
        successor = graph.get(result['mission_id'])
        revision = graph.get(result['conversation_id'])
        if (successor is None or successor.type != 'Mission' or successor.id == mission_id
                or successor.provenance.get('planning_job') != marker.payload['job_id']
                or revision is None or revision.type != 'Conversation'
                or successor.id not in {node.id for node in _neighbors(graph, revision.id, 'proposes')}
                or marker.payload['conversation_id'] not in {
                    node.id for node in _neighbors(graph, revision.id, 'supersedes', node_type='Conversation')}):
            continue
        with graph.transaction() as tx:
            if not any(node.id == mission_id for node in _neighbors(graph, successor.id, 'supersedes')):
                tx.put_edge(successor.id, mission_id, 'supersedes', method=METHODS[marker.payload['kind']])
