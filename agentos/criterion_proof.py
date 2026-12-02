"""Explain the certificate's approved proof requirements before completion."""

import json
import re
import sys
from collections.abc import Mapping

from .mission_contract import mission_contract
from .outcome import _criterion_obligations, _proof_type
from . import proof_stages


PROOFS = {
    'command': ('Test or command', 'Run the mapped checks and retain their results for the checked revision.'),
    'review': ('Independent review', 'An independent reviewer must name this criterion in its verdict.'),
    'browser': ('Browser observation', 'Agent OS runs the approved browser check when the candidate is ready. A screenshot alone does not prove the behavior.'),
    'device': ('Device observation', 'Observe the behavior on the required device and record criterion-specific evidence. A simulator is not a physical device.'),
    'owner': ('Owner confirmation', 'The owner must personally confirm this criterion. An agent cannot supply that confirmation.'),
    'live': ('Live check', 'After deployment, the approved feature probe must pass against the identified live revision.'),
}


def normalize_authored(value):
    """Decode the planner transport's JSON probe text before digest binding."""
    if not isinstance(value, list):
        return value
    result = []
    for item in value:
        row = dict(item) if isinstance(item, dict) else item
        if isinstance(row, dict) and isinstance(row.get('probe'), str):
            row['probe'] = json.loads(row['probe'])
        result.append(row)
    return result


def authored_findings(payload):
    """Refuse ambiguous requirements instead of silently falling back to review."""
    value = payload.get('criterion_obligations')
    if value is None:
        return []
    if isinstance(value, Mapping) and all(isinstance(row, Mapping) for row in value.values()):
        value = [{'criterion': criterion, **row} for criterion, row in value.items()]
    problems, seen = [], set()
    contract = mission_contract(payload)
    criteria = contract.success_criteria
    covered = {criterion for command, row in zip(contract.verification_commands, contract.criteria_coverage)
               if command for criterion in row}
    if not isinstance(value, list):
        problems.append('Criterion proof requirements must be a list or criterion mapping.')
    else:
        for row in value:
            criterion = row.get('criterion', row.get('success_criterion')) if isinstance(row, Mapping) else None
            if not isinstance(criterion, str) or criterion not in criteria or criterion in seen:
                problems.append('Each proof requirement must name one unique, exact success criterion.')
                continue
            seen.add(criterion)
            if type(row.get('required', True)) is not bool or type(row.get('advisory', False)) is not bool:
                problems.append('Required and advisory proof flags must be booleans.')
            proof = row.get('required_proof_type', row.get('proof_type'))
            if proof is not None and _proof_type(proof) not in {*PROOFS, 'diff', 'manifest'}:
                problems.append('The criterion names an unsupported proof type.')
            if (_proof_type(proof) == 'command' and criterion not in covered
                    and proof_stages.placement(row)[0] != 'pre_landing'
                    and row.get('required', not row.get('advisory', False)) is True):
                problems.append(f'Required command proof has no mapped verification command: {criterion}')
    return ([{'code': 'criterion_proof.invalid', 'severity': 'blocking', 'message': problem}
             for problem in problems] + proof_stages.authored_findings(payload))


def requirements(payload):
    """Use the same obligation resolver as the completion certificate."""
    contract = mission_contract(payload)
    rows = []
    criteria = tuple(dict.fromkeys(contract.success_criteria))
    for index, obligation in enumerate(_criterion_obligations(payload, criteria), 1):
        proof = obligation['required_proof_type']
        label, instruction = PROOFS.get(proof, (proof, 'Record the required criterion evidence.'))
        probe = obligation['probe']
        if proof == 'browser' and isinstance(probe, dict):
            instruction += (f" Open {probe.get('path', '(path missing)')}, "
                            + (f"click {probe['click']}, " if probe.get('click') else '')
                            + f"and check that visible {probe.get('selector', '(selector missing)')} "
                              f"reads {probe.get('text', '(expected text missing)')!r}.")
        commands = [list(command) for command, covered in zip(
            contract.verification_commands, contract.criteria_coverage)
            if obligation['criterion'] in covered] if proof == 'command' else []
        if proof == 'command' and not commands:
            instruction = 'No verification command is mapped to this criterion.'
        stage = obligation.get('stage')
        if stage == 'pre_landing':
            commands = [obligation['command']]
            instruction = 'The host release gate runs this required check before landing. A contained test or review cannot satisfy it.'
        rows.append({'number': index, 'criterion': obligation['criterion'],
                     'proof_type': proof, 'label': label, 'instruction': instruction,
                     'required': obligation['required'], 'commands': commands,
                     'deferred_to': obligation['deferred_to'],
                     **({'stage': stage, 'environment': obligation['environment']}
                        if stage else {})})
    return rows


def _contained_host_check(command, payload) -> bool:
    """A host-proof unittest command the executor may also run in its sandbox.

    PostgreSQL starts inside the Linux executor sandbox (observed on a Fly
    worker, 2026-11-22), so a native module there shows its failures minutes
    after the edit instead of at the host gate. Modules that write into the
    candidate, spawn supervisors or are otherwise non-hermetic stay out, and
    any doubt keeps the old instruction.
    """
    tokens = [str(token) for token in command or ()]
    try:
        flag = tokens.index('-m')
    except ValueError:
        return False
    if (not tokens or tokens[0].rsplit('/', 1)[-1] not in ('python', 'python3')
            or tokens[flag + 1:flag + 2] != ['unittest']
            or any(not token.startswith('-') for token in tokens[1:flag])):
        return False
    names = [token for token in tokens[flag + 2:] if not token.startswith('-')]
    if not names or not all(re.fullmatch(r'tests\.test_[A-Za-z0-9_]+', name) for name in names):
        return False
    try:
        from pathlib import Path
        from .verification_preflight import (
            CANDIDATE_MUTATING_MODULES, NON_HERMETIC_MODULES, _spawns_beyond_postgres,
            _test_source_classes)
        root = mission_contract(payload).repository.root
        if not root:
            return False
        # The sandbox starts PostgreSQL itself, so only spawning beyond it counts.
        tests = Path(root) / 'tests'
        spawning = {stem for stem in _test_source_classes(root)[0]
                    if _spawns_beyond_postgres(tests / f'{stem}.py')}
        excluded = CANDIDATE_MUTATING_MODULES | NON_HERMETIC_MODULES | spawning
    except Exception:
        return False
    return not any(name.split('.', 1)[1] in excluded for name in names)


def executor_checklist(payload):
    rows = requirements(payload)
    if not rows:
        return ''
    lines = ['Criterion proof checklist (requirements, not recorded passes):']
    probes = {row['criterion']: row['probe'] for row in _criterion_obligations(
        payload, [row['criterion'] for row in rows]) if row['required_proof_type'] == 'browser'}
    for row in rows:
        lines.append(f"{row['number']}. {row['criterion']} — {row['label']}. {row['instruction']}")
        if row.get('stage') == 'pre_landing':
            runnable = [command for command in row['commands'] if _contained_host_check(command, payload)]
            for command in row['commands']:
                if command in runnable:
                    lines.append(f'   Required host command (run it here first): {command!r}')
                else:
                    lines.append(f'   Required host command (do not run inside containment): {command!r}')
            if runnable:
                lines.append('   Run it in your sandbox before you finish and fix what fails: '
                             'PostgreSQL-backed tests start their own throwaway database there. '
                             'Only the host gate\'s run counts, so never report it as passed; '
                             'if it cannot start here, say so and leave it to the host gate.')
        else:
            lines.extend(f'   Command: {command!r}' for command in row['commands'])
        if row['proof_type'] == 'browser':
            lines.append('   Approved browser probe: ' + json.dumps(probes[row['criterion']], sort_keys=True))
            lines.append('   Provide the approved .agentos/visual-capture.json target. The harness runs '
                         'the browser outside the executor sandbox; do not launch it yourself or claim a browser pass.')
        if row['deferred_to']:
            lines.append(f"   Deferred to: {row['deferred_to']}")
    if probes:
        lines += ['Capture configuration shape: {"contract_version":1,"server":{"command":["python3","-B","-m","http.server","{port}","--bind","127.0.0.1"]},"targets":[{"id":"preview","path":"/","viewport":{"width":1440,"height":900},"wait_for":"body"}]}.',
                  'Use the approved target id, path, viewport and wait selector, and a server appropriate '
                  'for this repository. The example values are not overrides. Do not add aliases such '
                  'as top-level server_command or target-level width/height. The target id is required.']
    lines += ['Before submitting the result, account for each criterion: identify the checked revision, '
              'the actual evidence, and any proof still missing. Report unavailable browser/device '
              'observations and pending review, live checks, or owner confirmation explicitly.',
              'Pending harness browser checks, independent review, post-deployment checks, and owner '
              'confirmation are later workflow stages. Distinguish them from unimplemented code; '
              'do not report the implementation incomplete merely because those stages have not run yet.',
              'Passing unrelated tests, a screenshot alone, and a completion message do not satisfy '
              'every criterion. Do not invent observations or claim another actor has approved the result.']
    return '\n'.join(lines)


# -- Mechanical criterion proof ---------------------------------------------
# A trusted executor, not a model, decides whether an explicitly mechanical
# criterion's exact declared check ran on the bound candidate and passed.
# Only fixed, reviewed checks qualify: named unittest modules that already
# exist on the reviewed base and that the candidate did not change. Every
# other criterion stays with the reviewer. A passing test never proves good
# UX, complete intent, security, or broad correctness.

MECHANICAL_SCHEMA = 'mechanical-criterion-proof.v1'
_RECEIPT_SCHEMAS = frozenset({'verification-receipt.v3', 'verification-receipt.v4'})


def fixed_check(command):
    """Repository files of a fixed unittest check, or () for anything else.

    Shell, Python snippets, scripts, options and discovery are never fixed
    checks, so a model-authored command cannot become acceptance proof."""
    names = proof_stages.host_checks(command)
    if not names or not all(re.fullmatch(r'test_[A-Za-z0-9_]+', name) for name in names):
        return ()
    return tuple(f'tests/{name}.py' for name in names)


def _check_changed(files, manifest):
    """Why the candidate may have altered the check or its runner, or None."""
    entries = manifest.get('entries') if isinstance(manifest, Mapping) else None
    if not isinstance(entries, list):
        return 'missing_evidence'
    # `python3 -m unittest` puts the checkout first on sys.path, so a
    # candidate file named like a standard module could replace the runner.
    shadowing = set(sys.stdlib_module_names) | {'sitecustomize', 'usercustomize', 'tests'}
    for entry in entries:
        for path in {entry.get('old_path'), entry.get('new_path')} - {None}:
            path = str(path)
            new_module = (entry.get('change_kind') == 'added'
                          and re.fullmatch(r'tests/test_[A-Za-z0-9_]+\.py', path))
            if path in files:
                return 'check_changed'
            if path.endswith('.pth') or (path.split('/', 1)[0].removesuffix('.py') in shadowing
                                         and not path.startswith('tests/')):
                return 'runner_shadowed'
            if path.startswith('tests/') and not new_module:
                return 'check_support_changed'
    return None


def _observation_status(command, observations, binding):
    """One declared command against its harness observation and receipt."""
    rows = [row for row in observations
            if isinstance(row, Mapping) and row.get('argv') == command]
    if not rows:
        return 'missing_evidence'
    row = rows[-1]
    if any(row.get(key) != value for key, value in binding.items()):
        return 'wrong_candidate'
    if row.get('timed_out') is not False or row.get('exit_code') != 0:
        return 'check_failed'
    receipt = row.get('receipt') if isinstance(row.get('receipt'), Mapping) else {}
    bound = receipt.get('binding') if isinstance(receipt.get('binding'), Mapping) else {}
    result = receipt.get('result') if isinstance(receipt.get('result'), Mapping) else {}
    if (receipt.get('schema') not in _RECEIPT_SCHEMAS or bound.get('argv') != command
            or bound.get('head_commit') != binding['head_commit']
            or bound.get('base_commit') != binding['base_commit']
            or result.get('passed') is not True or result.get('exit_code') != 0
            or result.get('timed_out') is not False):
        return 'untrusted_observation'
    output = f"{row.get('stdout_tail') or ''}\n{row.get('stderr_tail') or ''}"
    ran = re.findall(r'^Ran (\d+) tests? in ', output, re.MULTILINE)
    # Unittest prints "OK (skipped=N)" when tests were skipped: partial coverage.
    if not ran or int(ran[-1]) < 1 or not re.search(r'^OK\s*$', output, re.MULTILINE):
        return 'tests_skipped'
    return 'passed'


def _mechanical_reason(obligation, commands, observations, manifest, binding):
    if obligation['required_proof_type'] != 'command':
        return 'not_command_proof'
    if obligation.get('stage') not in (None, 'candidate') or obligation['deferred_to']:
        return 'later_stage'
    if not commands:
        return 'no_mapped_check'
    fixed = [fixed_check(command) for command in commands]
    if not all(fixed):
        return 'partial_coverage' if any(fixed) else 'not_fixed_check'
    files = {path for paths in fixed for path in paths}
    statuses = [_observation_status(command, observations, binding) for command in commands]
    return _check_changed(files, manifest) or next(
        (status for status in statuses if status != 'passed'), None)


def mechanical_proof(payload, observations, *, manifest, base_commit, head_commit, manifest_digest):
    """Per success criterion: the trusted executor's verdict, never a model's.

    ``verdict`` is ``proven`` (every mapped fixed check passed on this exact
    candidate), ``failed`` (a fixed check ran on it and failed), or
    ``declined`` (left to the reviewer, with ``reason``). ``explicit`` is
    true only for an approved obligation marked ``mechanical: true``; only
    explicit proven rows may ever be admitted."""
    contract = mission_contract(payload)
    criteria = tuple(dict.fromkeys(contract.success_criteria))
    marked = {row.get('criterion') for row in proof_stages.authored_rows(payload)
              if row.get('mechanical') is True}
    binding = {'base_commit': base_commit, 'head_commit': head_commit,
               'manifest_digest': manifest_digest}
    rows = []
    for obligation in _criterion_obligations(payload, criteria):
        criterion = obligation['criterion']
        commands = [list(command) for command, covered in zip(
            contract.verification_commands, contract.criteria_coverage)
            if criterion in covered and command]
        reason = _mechanical_reason(obligation, commands, observations, manifest, binding)
        verdict = ('proven' if reason is None
                   else 'failed' if reason == 'check_failed' else 'declined')
        rows.append({'criterion': criterion, 'explicit': criterion in marked,
                     'verdict': verdict, 'reason': reason or 'passed', 'commands': commands})
    return rows


def admitted(rows):
    """Explicitly mechanical criteria the trusted executor proved."""
    return [row['criterion'] for row in rows if row['explicit'] and row['verdict'] == 'proven']


def citation(row, head_commit):
    commands = '; '.join(' '.join(command) for command in row['commands'])
    return f'mechanical proof: {commands} passed on {head_commit[:12]}'


def shadow_record(rows, reviewer_confirmed, *, enabled):
    """Compare the mechanical verdict with the reviewer's own confirmations.

    Agreement counts decided rows only: proven with a reviewer confirmation,
    or failed without one. Declined rows stay with the reviewer. This is
    recorded evidence; it changes acceptance only through ``admitted``."""
    confirmed = {' '.join(str(item).split()).casefold() for item in reviewer_confirmed}
    criteria, decided, agreed = [], 0, 0
    for row in rows:
        reviewer = ' '.join(row['criterion'].split()).casefold() in confirmed
        agrees = None
        if row['verdict'] != 'declined':
            agrees = reviewer == (row['verdict'] == 'proven')
            decided, agreed = decided + 1, agreed + agrees
        criteria.append({**{key: row[key] for key in ('criterion', 'explicit', 'verdict', 'reason')},
                         'reviewer_confirmed': reviewer, 'agrees': agrees})
    return {'schema': MECHANICAL_SCHEMA, 'admission_enabled': enabled,
            'admitted': admitted(rows) if enabled else [], 'criteria': criteria,
            'decided': decided, 'agreed': agreed}
