"""Required registered host checks at the existing prospective landing gate."""

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile

from .ids import content_digest
from .mission import mission_digest
from .proof_stages import authored_findings, host_checks, host_route, landing_capabilities, requirements
from .git_inspection import capture, READ_ONLY_CONFIG, READ_ONLY_ENV
from .verification_diagnosis import tail as redacted_tail

COMMIT = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')
CANDIDATE_NOT_CLEAN = 'host_proof_candidate_not_clean'
CORRECTIVE_REPLAN = (
    'Correct the candidate so this required host proof passes on its exact head; it stops the Build '
    'before review and pull request admission. If the proof encodes behavior this Build intentionally '
    "changed, replan with a corrective spec that updates it while preserving each assertion's intent. "
    'Do not weaken, skip or remove the proof.')


def _gate_registry_loader(name='load_gate_registry'):
    """The runtime's own trusted tools.test_gate; the candidate's manifest is
    read as data. The core worker runs Python with -P, so the directory that
    holds tools/ is not on sys.path: engine-health PR #1310's host proof
    failed "No module named 'tools'" (2026-10-30)."""
    runtime = str(Path(__file__).resolve().parents[1])
    if runtime not in sys.path:
        sys.path.append(runtime)
    import tools.test_gate
    return getattr(tools.test_gate, name)


def _proof_switches(root, checks):
    """The switches tests/gate_manifest.json declares to enable these checks
    as required host proofs on this host (tests.test_ios_review_threads_native
    skips without AGENTOS_IOS_NATIVE_PROOF=1)."""
    from .proof_stages import host_contains_verification
    declared = _gate_registry_loader('required_host_proofs')(
        root / 'tests/gate_manifest.json', 'mac' if host_contains_verification() else 'core')
    return {key: value for name in checks for key, value in declared.get(name, {}).items()}


def _registered(root, checks):
    load_gate_registry = _gate_registry_loader()
    from .test_impact import disposable_command_proofs
    registry = load_gate_registry(root / 'tests/gate_manifest.json')
    allowed = {name for lane in registry.canonical_lanes for name in lane}
    allowed.update(disposable_command_proofs(root))
    return bool(checks) and all(name in allowed for name in checks)


HOST_CHECK_SECONDS = 900
HOST_CHECK_MAX_SECONDS = 1800
OUTPUT_TAIL_BYTES = 8192


def _diagnostics(details, output, checks):
    """Prefer worker IDs; parse output only when the report cannot supply them.

    Redact before clipping, so a tail boundary cannot strip a secret's label.
    Keep output_tail a string, including when the byte boundary splits UTF-8.
    """
    failures = details.get('failures')
    tests = [row['test'] for row in (failures if isinstance(failures, list) else [])
             if isinstance(row, dict) and isinstance(row.get('test'), str) and row['test']]
    if not isinstance(failures, list) or (failures and not tests):
        tests = [row['test'] for row in _gate_registry_loader('_failure_evidence')(output, checks)]
    clean = redacted_tail(output, lines=max(1, len(output.splitlines())))
    return {'failing_tests': list(dict.fromkeys(redacted_tail(test) for test in tests)),
            'output_tail': clean.encode('utf-8')[-OUTPUT_TAIL_BYTES:].decode('utf-8', errors='ignore')}


def check_budget(root, checks):
    """Seconds a host proof may run: the manifest's measured module weight
    when it is above the default, capped. The budget is a wedge detector:
    test_brain_landing_native weighs 1202 s, and a busy core stopped its
    host proof at 300 s after 44 of 49 passing tests (PR #1410, 2026-11-01).
    test_test_impact weighs 13 s and stopped at 300 s after 38 of its tests
    while merge gates ran beside it (PR #1682, 2026-11-10)."""
    try:
        weights = _gate_registry_loader()(root / 'tests/gate_manifest.json').fly_module_weights
    except (OSError, RuntimeError, ValueError):
        return HOST_CHECK_SECONDS
    weight = max((weights.get(name, 0) for name in checks), default=0)
    return int(min(HOST_CHECK_MAX_SECONDS, max(HOST_CHECK_SECONDS, weight)))


def run_check(root, checks, *, interpreter=None):
    """Use the release worker, its skip rejection and provider cleanup.

    This is a host process with a disposable environment, not an OS sandbox.
    Only registered checks are accepted; the approved command is never run as
    a shell command or used as an arbitrary interpreter argument.
    """
    root = Path(root)
    if interpreter not in (None, '/usr/bin/python3', sys.executable):
        return {'exit_code': None, 'passed': False, 'reason': 'host_interpreter_not_qualified'}
    if not _registered(root, checks):
        return {'exit_code': None, 'passed': False, 'reason': 'host_check_not_registered'}
    if len(checks) > 1:
        results = [run_check(root, [name], interpreter=interpreter) for name in checks]
        passed = all(row.get('passed') is True for row in results)
        return {'passed': passed, 'exit_code': 0 if passed else 1,
                'tests_run': sum(row.get('tests_run', 0) for row in results),
                'incomplete': any(row.get('incomplete') for row in results),
                'checks': [{'check': name, **row} for name, row in zip(checks, results)]}
    with tempfile.TemporaryDirectory(prefix='agentos-host-proof-') as temporary:
        state = Path(temporary)
        report = state / 'report.json'
        # Tests make their own temporary folders under the state root; without
        # it, every test_mechanical_test_redelivery setUp failed (2026-10-31).
        (state / 'state').mkdir(mode=0o700)
        env = {key: os.environ[key] for key in ('PATH', 'DEVELOPER_DIR', 'SYSTEMROOT') if key in os.environ}
        env.update(HOME=temporary, TMPDIR=temporary, LC_ALL='C', LANG='C',
                   AGENTOS_STATE_ROOT=str(state / 'state'), AGENTOS_DISK_FLOOR_BYTES='0',
                   PYTHONDONTWRITEBYTECODE='1', PYTHONFAULTHANDLER='1',
                   PYTHONPATH=os.pathsep.join((str(root), str(root / 'tests'))),
                   **_proof_switches(root, checks))
        argv = [interpreter or sys.executable, '-B', str(root / 'tools/release_gate.py'),
                '--worker-result', str(report), '--worker', *checks]
        with (state / 'output.log').open('w+', encoding='utf-8', errors='replace') as output:
            process = subprocess.Popen(argv, cwd=root, env=env, stdout=output,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            timed_out = False
            try:
                code = process.wait(timeout=check_budget(root, checks))
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                code = 124
            output.seek(0)
            captured = output.read()
        try:
            details = json.loads(report.read_text()) if report.is_file() else {}
        except (OSError, ValueError):
            details = {}
        if not isinstance(details, dict):
            details = {}
        tests_run = details.get('tests_run', 0)
        if type(tests_run) is not int:
            tests_run = 0
        passed = (code == 0 and not timed_out and tests_run > 0
                  and not details.get('failures') and not details.get('cleanup_errors'))
        return {'exit_code': code, 'passed': passed, 'incomplete': timed_out,
                'tests_run': tests_run, **_diagnostics(details, captured, checks),
                'interpreter': argv[0], 'worker_argv': argv}


def _gate_checks(checks, gate_receipt):
    """The checks here that this host cannot run and the merge gate runs
    (proof_stages.landing_capabilities), when a gate receipt can prove them;
    otherwise none."""
    if gate_receipt is None:
        return [name for name in _macos_only(checks) if host_route(name) != 'local']
    return [name for name in checks if host_route(name) == 'merge_gate']


def _macos_only(checks):
    """Checks only a Mac runs (a Mac host or the merge gate's macOS group).
    Only while fly_gate.MACOS_RESULTS_ADVISORY holds (off since the owner
    ruling of 2026-11-17) is their result advisory rather than blocking."""
    from .runner import fly_gate
    if not fly_gate.MACOS_RESULTS_ADVISORY:
        return []
    limits = landing_capabilities()
    return [name for name in checks
            if name in limits and set(limits[name]['hosts']) <= {'mac', 'mac_gate'}]


def gate_modules(payload) -> list[str]:
    """Modules this mission's pre-landing host proofs name that this host
    cannot run: the merge gate must execute them, or no host here can prove
    them. Mac-pinned modules off a Mac (2026-10-30), and the modules the core
    cannot run (2026-11-06)."""
    return sorted({name for row in _rows(payload) for name in host_checks(row['command'])
                   if not name.endswith('.py') and host_route(name) == 'merge_gate'})


def _rows(payload):
    return [row for row in requirements(dict(payload)) if row['stage'] == 'pre_landing']


def _prove(rows, cwd, runner, split, settle, reuse=None):
    """One result per requirement row. ``split`` names the checks this host
    leaves to another route and ``settle`` turns them, with this host's result
    for the rest, into the row's result. ``reuse`` may supply a trusted earlier
    result for the row's exact command instead of running it.

    Criteria often share one command; it runs once for all of them. Three
    criteria ran test_test_impact three times, each to its full budget
    (PR #1682, 2026-11-10)."""
    results, ran = [], {}
    for row in rows:
        checks = host_checks(row['command'])
        pinned = split(checks)
        rest = [name for name in checks if name not in pinned]
        runtime = {'interpreter': row['command'][0]} if row['command'][0].startswith('/') else {}
        key = (tuple(rest), runtime.get('interpreter'))
        reused = reuse(row) if reuse and rest else None
        if rest and reused is None and key not in ran:
            ran[key] = runner(Path(cwd), rest, **runtime)
        local = reused or (ran[key] if rest else None)
        results.append({'criterion': row['criterion'], 'command': row['command'],
                        'command_digest': content_digest(row['command']),
                        **(settle(pinned, local) if pinned else local)})
    return results


def _deferral(pinned, local):
    """A check no route here runs before landing: recorded, never a pass.
    Landing still requires it; a failing local part of the command fails."""
    failed = local is not None and local.get('passed') is not True
    return {'exit_code': local.get('exit_code') if failed else None, 'passed': False,
            'incomplete': False, 'deferred': not failed,
            'reason': 'host_proof_failed' if failed else 'host_route_deferred',
            'deferred_checks': pinned, 'routes': {name: host_route(name) for name in pinned},
            **({'local': local} if local is not None else {})}


def required(payload):
    return bool(_rows(payload))


def candidate_proofs(mission_id, payload, run_id, cwd, head, *, clean, runner=None):
    """Required host proofs on a verified candidate, before review or PR admission.

    Runs only on a clean ``head`` (``clean()`` observes it) after contained
    checks pass. A check whose route is not this host is a recorded deferral
    that landing still enforces. The summary is the landing host-proof
    contract, so landing can reuse a passing result for the same commit."""
    rows = _rows(payload)
    if not rows:
        return None
    summary = {'stage': 'candidate', 'mission_id': mission_id,
               'mission_digest': mission_digest(dict(payload)), 'run_id': run_id,
               'candidate_head': head, 'checked_head': head, 'requirements_digest': content_digest(rows)}
    reason = 'invalid_host_proof_contract' if authored_findings(payload) else None if clean() else CANDIDATE_NOT_CLEAN
    if reason:
        results = [{'criterion': row['criterion'], 'command': row['command'],
                    'command_digest': content_digest(row['command']), 'exit_code': None, 'passed': False,
                    'incomplete': False, 'deferred': True, 'reason': reason} for row in rows]
        return {**summary, 'candidate_unchanged': False, 'results': results,
                'status': 'deferred', 'passed': False, 'reason': reason}
    results = _prove(rows, cwd, runner or run_check,
                     lambda checks: [name for name in checks if host_route(name) != 'local'], _deferral)
    unchanged = clean()
    failed = not unchanged or any(row.get('passed') is not True and not row.get('deferred') for row in results)
    status = 'failed' if failed else 'deferred' if any(row.get('deferred') for row in results) else 'passed'
    return {**summary, 'candidate_unchanged': unchanged, 'results': results,
            'status': status, 'passed': status == 'passed',
            **({} if unchanged else {'reason': 'host_proof_candidate_changed'}),
            **({'recommendation': CORRECTIVE_REPLAN} if failed else {})}


def failure_text(summary):
    """The failed proofs' commands and output, and what to do next."""
    from .gate_reissue import _command, _host_tail
    rows = [row for row in summary.get('results') or []
            if row.get('passed') is not True and not row.get('deferred')]
    lines = [f'Required host proof failed on {summary.get("checked_head")}: {_command(row)}\n{_host_tail(row)}'
             for row in rows]
    if summary.get('candidate_unchanged') is not True:
        lines.append(f'Required host proofs changed the candidate worktree at {summary.get("checked_head")}; '
                     'a host proof must leave the checkout clean.')
    return '\n\n'.join([*lines, 'Recommendation: ' + CORRECTIVE_REPLAN])


def _trusted(evidence, mission, run, rows, reviewed_head, head):
    """Passing candidate results this landing may reuse, by criterion and command.

    Only Agent OS Evidence of this run reaches here. Each summary must bind
    this Mission's exact content, this run, these requirements and a clean
    checked head that is the reviewed head, and the landing commit must be
    that exact commit. Any other commit runs again, even one whose Git tree
    is identical: a commit ID, not its content, is what was checked."""
    payload = dict(mission.payload)
    bound = [(ref, summary) for ref, summary in evidence
             if isinstance(summary, dict) and summary.get('stage') == 'candidate'
             and summary.get('mission_id') == mission.id
             and summary.get('mission_digest') == mission_digest(payload)
             and summary.get('run_id') == run.id
             and summary.get('requirements_digest') == content_digest(rows)
             and summary.get('candidate_unchanged') is True
             and summary.get('checked_head') == summary.get('candidate_head') == reviewed_head]
    if not bound or not COMMIT.fullmatch(str(reviewed_head)) or head != reviewed_head:
        return {}
    expected = {(row['criterion'], content_digest(row['command'])) for row in rows}
    reusable = {}
    for ref, summary in bound:
        for row in summary.get('results') or []:
            if (isinstance(row, dict) and (row.get('criterion'), row.get('command_digest')) in expected
                    and row.get('passed') is True and type(row.get('exit_code')) is int and row['exit_code'] == 0
                    and type(row.get('tests_run')) is int and row['tests_run'] > 0
                    and not row.get('incomplete') and not row.get('deferred')
                    and not {'source', 'local', 'reused_from'} & set(row)):
                reusable[row['criterion'], row['command_digest']] = {
                    **{key: value for key, value in row.items()
                       if key not in ('criterion', 'command', 'command_digest')},
                    'reused_from': {'evidence': ref, 'checked_head': summary['checked_head']}}
    return reusable


def _gate_proved(gate_receipt, head, checks):
    """Owner ruling 2026-10-30: a Linux host cannot run Mac-only checks, so
    the canonical gate that proved this exact commit on the Mac is the host
    proof, but only for checks it executed and passed, never deferred. The
    same holds for a check the core cannot run that the Fly gate cell runs.

    Two receipt shapes reach here. The merge gate's deploy receipt lists the
    executed check names and passes only when every one of them passed; a
    landing receipt also carries per-check rows and ``covered_checks``."""
    receipt = gate_receipt if isinstance(gate_receipt, dict) else {}
    binding, result = receipt.get('binding'), receipt.get('result')
    if not (checks and isinstance(binding, dict) and isinstance(result, dict)):
        return False
    rows = {row.get('check'): row for row in receipt.get('executed_checks') or []
            if isinstance(row, dict)}
    red = {*(result.get('deferred_checks') or []), *(result.get('failed_modules') or []),
           *(result.get('wedged_modules') or [])}

    def proved(name):
        if name in red:
            return False
        if rows or 'covered_checks' in result:
            row = rows.get(name) or {}
            return (name in (result.get('covered_checks') or [])
                    and row.get('passed') is True and row.get('exit_code') == 0)
        return name in (result.get('executed_checks') or [])
    return (binding.get('head_commit') == head and result.get('passed') is True
            and all(proved(name) for name in checks))


def composition_verifier(mission, run, *, reviewed_head, preceding=None, runner=None, trusted=None):
    """``trusted`` lists (ref, summary) candidate host proofs from this run's
    own Evidence; a result passes here only after ``_trusted`` rebinds it."""
    payload = dict(mission.payload)
    rows = _rows(payload)
    if not rows:
        return preceding

    def verify(cwd, head, gate_receipt=None):
        prior = preceding(cwd, head) if preceding else {'passed': True}
        if prior.get('passed') is not True:
            return prior
        if authored_findings(payload):
            return {**prior, 'passed': False, 'reason': 'invalid_host_proof_contract'}
        def clean_head():
            actual = capture(['rev-parse', 'HEAD'], cwd=cwd, env=READ_ONLY_ENV, config=READ_ONLY_CONFIG,
                             operation='host_proof.head', stage='pre_landing')
            status = capture(['status', '--porcelain', '--untracked-files=all'], cwd=cwd,
                             env=READ_ONLY_ENV, config=READ_ONLY_CONFIG,
                             operation='host_proof.status', stage='pre_landing')
            return actual.decode().strip() == head and not status.strip()
        if not clean_head():
            return {**prior, 'passed': False, 'reason': 'host_proof_candidate_changed'}

        def settle(pinned, local):
            # A command mixing gate-only and portable modules: the gate proves
            # the first, this host runs the rest; both must pass. A macOS-only
            # check is advisory: its outcome is recorded and never blocks.
            advisory = _macos_only(pinned)
            gated = [name for name in pinned if name not in advisory]
            passed = (not gated or _gate_proved(gate_receipt, head, gated)) and (
                local is None or local.get('passed') is True)
            return {'exit_code': 0 if passed else 1, 'passed': passed, 'incomplete': False,
                    'source': 'canonical_gate', 'gate_checks': pinned,
                    **({'macos_advisory': {
                        name: 'proved' if _gate_proved(gate_receipt, head, [name]) else 'not_proved'
                        for name in advisory}} if advisory else {}),
                    **({'local': local} if local is not None else {}),
                    **({} if passed else {'reason': 'host_check_not_proved_by_gate'})}
        reusable = _trusted(trusted(), mission, run, rows, reviewed_head, head) if trusted else {}
        results = _prove(rows, cwd, runner or run_check, lambda checks: _gate_checks(checks, gate_receipt),
                         settle, lambda row: reusable.get((row['criterion'], content_digest(row['command']))))
        unchanged = clean_head()
        summary = {'mission_id': mission.id, 'mission_digest': mission_digest(payload),
                   'run_id': run.id, 'candidate_head': reviewed_head, 'checked_head': head,
                   'candidate_unchanged': unchanged,
                   'requirements_digest': content_digest(rows), 'results': results}
        return {**prior, 'passed': unchanged and all(row.get('passed') is True for row in results),
                'host_proofs': summary}
    return verify


def receipt_signals(bundle, run, obligations, binding):
    """Only native gate receipts can satisfy host-stage command requirements."""
    rows = _rows(bundle.mission.payload)
    if not rows or not run or not binding.get('candidate_head'):
        return []
    result = []
    expected = {row['criterion']: row for row in rows}
    for node in bundle.receipts:
        receipt = node.payload
        summary = (receipt.get('protected_acceptance') or {}).get('host_proofs') or {}
        if (node.provenance.get('creator') != 'agentos'
                or receipt.get('effect') != 'prospective_merge_gate'
                or receipt.get('run') != run.run.id
                or receipt.get('candidate') != binding.get('candidate_head')
                or summary.get('mission_id') != bundle.mission.id
                or summary.get('mission_digest') != mission_digest(dict(bundle.mission.payload))
                or summary.get('run_id') != run.run.id
                or summary.get('candidate_unchanged') is not True
                or summary.get('candidate_head') != receipt.get('candidate')
                or not summary.get('checked_head')
                or summary.get('checked_head') != receipt.get('prospective')
                or summary.get('requirements_digest') != content_digest(rows)):
            continue
        for observed in summary.get('results') or []:
            requirement = expected.get(observed.get('criterion'))
            if not requirement or observed.get('command_digest') != content_digest(requirement['command']):
                continue
            if observed.get('source') == 'canonical_gate':
                local = observed.get('local')
                passed = (_gate_proved(receipt.get('gate_receipt'), summary.get('checked_head'),
                                       observed.get('gate_checks') or host_checks(requirement['command']))
                          and set(observed.get('gate_checks') or host_checks(requirement['command']))
                          <= set(host_checks(requirement['command']))
                          and (local is None or (local.get('passed') is True and local.get('exit_code') == 0
                                                 and local.get('tests_run', 0) > 0 and not local.get('incomplete'))))
            else:
                passed = (observed.get('passed') is True and observed.get('exit_code') == 0
                          and observed.get('tests_run', 0) > 0 and not observed.get('incomplete'))
            result.append({'criterion': requirement['criterion'], 'proof_type': 'command',
                           'signal': 'passed' if passed else 'failed', 'binding': binding,
                           'owner': False, 'ref': node.id, 'stage': 'pre_landing', 'environment': 'host'})
    return result
