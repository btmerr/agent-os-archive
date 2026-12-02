"""Where approved criterion evidence is collected, without inventing a pass."""

import ast
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
import re
import sys


STAGES = {
    'candidate': {'contained', 'browser', 'review'},
    'pre_landing': {'host'},
    'post_deploy': {'deployed'},
    'owner_acceptance': {'owner', 'device'},
}
DEFAULTS = {'command': ('candidate', 'contained'), 'review': ('candidate', 'review'),
            'browser': ('candidate', 'browser'), 'live': ('post_deploy', 'deployed'),
            'owner': ('owner_acceptance', 'owner'), 'device': ('owner_acceptance', 'device')}

# Proofs that run a real contained verification. On Linux that needs bubblewrap,
# which the Fly gate image does not install, so at landing they stay deferred to
# the Mac deploy gate, as before landing-time Fly proofs existed (observed red on
# Fly 2026-10-09). Remove an entry once the gate image can contain verification.
CONTAINED_VERIFICATION_CHECKS = frozenset({
    "tools/postgres_acceptance_proof.py", "tools/postgres_capacity_proof.py",
    "tools/postgres_failed_pipeline_proof.py", "tools/postgres_pipeline_choices_proof.py",
    "tools/postgres_service_proof.py", "tools/postgres_unpark_proof.py"})


def host_contains_verification():
    """Whether a pre-landing host proof here can run a contained verification.

    Only a Mac can: its host proof uses Seatbelt. The Linux core verifies
    missions in a Fly check cell, which a disposable host proof never reaches,
    so a contained-verification proof there ends "verification containment
    unavailable" on every commit (#1426, 2026-11-01)."""
    return sys.platform == 'darwin'


# Where a host check can run. "core" (the Linux landing host) and "mac" (a Mac
# landing host) run a host proof themselves, and a skipped test fails it.
# "mac_gate" (tools/mac_gate.py) and "fly_gate" (agentos/runner/fly_gate.py)
# are the merge gate's macOS group and Fly cell: they run the exact composed
# commit before merge, and a skip there is a skip, except for a module that
# tests/gate_manifest.json "required_host_proofs" requires on that host: it
# fails "tests_skipped" when it runs no test or skips all it runs, and runs
# with its declared "env" switches (tools/test_gate.required_host_proofs).
# "deploy_gate" is the release gate after merge, which never proves a landing.
LANDING_HOSTS = ('core', 'mac', 'mac_gate', 'fly_gate', 'deploy_gate')

# Host proofs the core cannot run, beyond the Mac-pinned and contained
# verification classes. Four features passed planning and failed at landing
# on these (2026-11-06). Add a module here with the hosts that run it.
CORE_UNRUNNABLE_MODULES = {
    'test_fly_verify': (('fly_gate',), 'three real-cell tests need root on Linux (a privileged cell) and '
                        'skip on every landing host, which fails a host proof; the Fly gate cell reports '
                        'them as skipped'),
    'test_brain': (('mac', 'fly_gate'), 'its end-to-end Build test needs a nested containment provider, '
                   'which the core lacks, and skips without one'),
    'test_brain_autopilot': (('mac', 'fly_gate'), 'it imports the test_brain tests, which need a nested '
                             'containment provider'),
    'test_brain_product': (('mac', 'fly_gate'), 'it runs Node.js, which the core image does not install '
                           'and the Fly gate image does'),
}


#: Apple-native code: only a Mac can build or prove it. The iOS app, Apple
#: project, interface and resource files anywhere, and the macOS Seatbelt
#: sandbox profiles. A change touching any of these is still blocked by the
#: merge gate's Mac groups; any other change skips them at merge time and
#: the nightly full gate (agentos/nightly_gate.py) runs them on main.
APPLE_NATIVE_PREFIXES = ('apps/ios/', 'apps/macos/')
APPLE_NATIVE_SUFFIXES = ('.swift', '.m', '.mm', '.xcconfig', '.entitlements', '.plist', '.pbxproj',
                         '.xcscheme', '.storyboard', '.xib', '.metal')
APPLE_NATIVE_PARTS = ('.xcodeproj/', '.xcassets/', '.xcworkspace/')
APPLE_NATIVE_FILES = frozenset({'agentos/runner/sandbox.py'})


def apple_native(paths):
    """Whether a change touches Apple-native code. Unknown paths count as native."""
    if paths is None:
        return True
    return any(path.startswith(APPLE_NATIVE_PREFIXES) or path.endswith(APPLE_NATIVE_SUFFIXES)
               or any(part in path for part in APPLE_NATIVE_PARTS) or path in APPLE_NATIVE_FILES
               for path in map(str, paths))


#: Registered browser proof scripts (tools/release_browser_proof.py CHECKS).
BROWSER_PROOF_CHECKS = ('tools/postgres_pipeline_recovery_browser_proof.py',
                        'tools/postgres_browser_sessions_proof.py')


NODE_REASON = 'it runs Node.js, which the core image does not install and the Fly gate image does'
#: An argv starting with node, or a lookup of it: the source shows which test
#: modules need Node (2026-11-08: a test_report_walks host proof failed on the
#: core). A module that only names node in data costs one merge-gate run.
_NODE_LAUNCH = re.compile(r"""\[\s*["']node["']\s*,|which\(\s*["']node["']\s*\)""")


@lru_cache(maxsize=4)
def node_test_modules(root=None):
    """Test modules whose source starts Node.js."""
    tests = Path(root) if root else Path(__file__).resolve().parents[1] / 'tests'
    found = set()
    for path in sorted(tests.glob('test_*.py')):
        try:
            if _NODE_LAUNCH.search(path.read_text(encoding='utf-8')):
                found.add(path.stem)
        except (OSError, UnicodeDecodeError):
            continue
    return frozenset(found)


def _macos_skip(decorator):
    if not isinstance(decorator, ast.Call) or not decorator.args:
        return False
    name = decorator.func
    name = name.attr if isinstance(name, ast.Attribute) else getattr(name, 'id', '')
    if name not in {'skipUnless', 'skipIf'}:
        return False
    condition = decorator.args[0]
    if isinstance(condition, ast.Compare) and len(condition.ops) == 1:
        operator = ast.Eq if name == 'skipUnless' else ast.NotEq
        operands = [ast.unparse(condition.left), ast.unparse(condition.comparators[0])]
        return isinstance(condition.ops[0], operator) and operands in (
            ['sys.platform', "'darwin'"], ["'darwin'", 'sys.platform'])
    if name == 'skipUnless' and isinstance(condition, (ast.Name, ast.Attribute, ast.Call)):
        return any((isinstance(node, ast.Name) and node.id in {'DARWIN_CONTAINMENT', 'SANDBOX_EXEC'})
                   or (isinstance(node, ast.Attribute) and node.attr == 'SANDBOX_EXEC')
                   for node in ast.walk(condition))
    return False


def _macos_guarded_tests(body, prefix='', guarded=False):
    found = set()
    for node in body:
        if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        name = prefix + node.name
        own_guard = any(_macos_skip(decorator) for decorator in node.decorator_list)
        if own_guard or guarded and node.name.startswith('test_'):
            found.add(name)
        if isinstance(node, ast.ClassDef):
            found.update(_macos_guarded_tests(node.body, name + '.', guarded or own_guard))
    return found


@lru_cache(maxsize=4)
def macos_test_modules(root=None):
    """Modules with macOS-only skip decorators, and their guarded test names."""
    tests = Path(root) if root else Path(__file__).resolve().parents[1] / 'tests'
    found = {}
    for path in sorted(tests.glob('test_*.py')):
        try:
            guarded = _macos_guarded_tests(ast.parse(path.read_text(encoding='utf-8')).body)
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        if guarded:
            found[path.stem] = tuple(sorted(guarded))
    return found


def landing_capabilities():
    """Each host check that some landing host cannot run: its hosts and why.

    A check not listed runs on every landing host. The Mac-pinned modules and
    the contained-verification proofs come from their existing lists."""
    from .runner.fly_gate import MACOS_PINNED_MODULES
    limits = {name: {'hosts': ['mac', 'mac_gate'],
                     'reason': 'it is Linux-red by design (Seatbelt containment, MACOS_PINNED_MODULES)'}
              for name in MACOS_PINNED_MODULES}
    limits.update({name: {'hosts': ['mac', 'deploy_gate'],
                          'reason': 'it drives a real contained verification, which needs a local '
                                    'verification boundary (a Mac); off a Mac only the deploy gate '
                                    'runs it, on a configured Mac, after merge'}
                   for name in CONTAINED_VERIFICATION_CHECKS})
    limits.update({name: {'hosts': ['mac'],
                          'reason': f'its macOS-only tests require a Mac: {", ".join(tests)}'}
                   for name, tests in macos_test_modules().items() if name not in limits})
    limits.update({name: {'hosts': ['mac', 'fly_gate'], 'reason': NODE_REASON}
                   for name in node_test_modules() if name not in limits})
    # Merge-gate shards drop these and the deploy-time browser proof runs them
    # (2026-11-22: a core host proof of test_brain_browser_native failed with
    # "Chromium is not installed", failing an otherwise green Build).
    from .runner.fly_gate import BROWSER_PROOF_MODULES
    limits.update({name: {'hosts': ['mac', 'deploy_gate'],
                          'reason': 'it drives a headless Chromium, which the core image lacks; merge-gate '
                                    'shards drop it and the deploy-time browser proof runs it'}
                   for name in BROWSER_PROOF_MODULES if name not in limits})
    # The registered browser proof scripts need Chromium too (2026-11-25: two
    # merge-retry Builds failed their core host proof of the recovery browser
    # proof, which passes on a Mac with Chrome).
    limits.update({name: {'hosts': ['mac', 'deploy_gate'],
                          'reason': 'it drives a headless Chromium, which the core image lacks; the '
                                    'deploy-time browser proof runs it'}
                   for name in BROWSER_PROOF_CHECKS if name not in limits})
    limits.update({name: {'hosts': list(hosts), 'reason': reason}
                   for name, (hosts, reason) in CORE_UNRUNNABLE_MODULES.items()})
    return limits


def host_route(check, limits=None):
    """How a landing here proves one host check: 'local', 'merge_gate', or None.

    'merge_gate' means this host cannot run it but the merge gate runs it on
    the exact commit, and that receipt is the proof (owner ruling 2026-10-30).
    None means no landing host can, so approval refuses it."""
    limit = (landing_capabilities() if limits is None else limits).get(check)
    if limit is None or ('mac' if host_contains_verification() else 'core') in limit['hosts']:
        return 'local'
    return 'merge_gate' if {'mac_gate', 'fly_gate'} & set(limit['hosts']) else None


def _unrunnable_message(names, limits):
    reasons = '; '.join(f'{name}: {limits[name]["reason"]}' for name in names)
    return (f'Host proof {", ".join(names)} cannot run on this landing host or in the merge gate ({reasons}). '
            'Replace the command with a named unittest module that proves the criterion: this host runs '
            'it, or the merge gate runs it on the exact commit when this host cannot.')


def placement(row):
    proof = row.get('required_proof_type', row.get('proof_type', 'review'))
    stage, environment = DEFAULTS.get(proof if isinstance(proof, str) else '', ('candidate', 'contained'))
    return row.get('stage') or stage, row.get('environment') or environment


def authored_rows(payload):
    value = payload.get('criterion_obligations')
    if isinstance(value, Mapping):
        return [{'criterion': key, **row} for key, row in value.items() if isinstance(row, Mapping)]
    return [row for row in value if isinstance(row, Mapping)] if isinstance(value, list) else []


def host_checks(command):
    """Accept only named unittest modules or a registered disposable proof path.

    Registration is checked against the checkout at execution. Never execute
    arbitrary shell, Python snippets, interpreter switches or command options.
    """
    import re
    if not isinstance(command, list) or not all(isinstance(x, str) for x in command):
        return []
    argv = list(command)
    if not argv or argv.pop(0) not in {'python3', 'python', '/usr/bin/python3', sys.executable}:
        return []
    if argv[:1] == ['-B']:
        argv.pop(0)
    if argv[:2] == ['-m', 'unittest']:
        names = argv[2:]
        if names[-1:] == ['-v']:
            names.pop()
        if names and all(re.fullmatch(r'tests\.test_[A-Za-z0-9_]+', x) for x in names):
            return [x.removeprefix('tests.') for x in names]
    if len(argv) == 1 and re.fullmatch(r'tools/postgres_[A-Za-z0-9_]+_proof\.py', argv[0]):
        return argv
    return []


def authored_findings(payload):
    findings = []
    limits = landing_capabilities()
    for row in authored_rows(payload):
        if not any(row.get(key) is not None for key in ('stage', 'environment', 'command')):
            continue
        stage, environment = placement(row)
        proof = row.get('required_proof_type', row.get('proof_type', 'review'))
        typed = all(row.get(key) is None or isinstance(row[key], str) and bool(row[key])
                    for key in ('stage', 'environment'))
        allowed = (typed and isinstance(stage, str) and isinstance(environment, str)
                   and isinstance(proof, str)
                   and stage in STAGES and environment in STAGES[stage]
                   and ((stage == 'pre_landing' and proof == 'command')
                        or DEFAULTS.get(proof) == (stage, environment)))
        error = None
        if not allowed:
            error = 'Proof stage, environment, and proof type must describe the same supported check.'
        elif stage == 'pre_landing' and not host_checks(row.get('command')):
            error = 'Host proof needs an exact named unittest-module command or registered disposable proof script.'
        elif stage == 'pre_landing' and (unrunnable := [
                name for name in host_checks(row.get('command')) if host_route(name, limits) is None]):
            findings.append({'code': 'criterion_proof.host_unrunnable', 'severity': 'blocking',
                             'criterion': row.get('criterion'),
                             'message': _unrunnable_message(unrunnable, limits)})
        elif stage != 'pre_landing' and row.get('command') is not None:
            error = 'Only pre-landing host proof carries a separate command; candidate commands use criteria_coverage.'
        if error:
            findings.append({'code': 'criterion_proof.stage_invalid', 'severity': 'blocking',
                             'message': error, 'criterion': row.get('criterion')})
    return findings


def requirements(payload):
    return [dict(row, stage=placement(row)[0], environment=placement(row)[1])
            for row in authored_rows(payload)]


def candidate_criteria(payload):
    from .mission_contract import mission_contract
    later = {row.get('criterion') for row in authored_rows(payload)
             if placement(row)[0] != 'candidate' and row.get('stage') is not None}
    return [criterion for criterion in mission_contract(payload).success_criteria if criterion not in later]


def criterion_enforcement(payload, criterion, covered):
    """The digested executable contract agrees with explicit later placement."""
    for row in authored_rows(payload):
        if row.get('criterion') != criterion or row.get('stage') is None:
            continue
        stage = placement(row)[0]
        if stage == 'pre_landing':
            return 'verification', 'host_command_result'
        if stage == 'post_deploy':
            return 'verification', 'live_probe_result'
        if stage == 'owner_acceptance':
            return 'owner_observed', 'owner_or_device_observation'
    return ('verification', 'command_result') if covered else ('review', 'binding_review_verdict')


def review_payload(payload):
    """Keep later obligations visible, without asking review to fabricate them."""
    later = [row for row in requirements(payload) if row.get('stage') != 'candidate'
             and row.get('criterion') not in candidate_criteria(payload)]
    if not later:
        return payload, ''
    import json
    view = {**payload, 'success_criteria': candidate_criteria(payload)}
    explanation = ('\n\nRequired later proof (still mandatory; not observed by this review):\n'
                   + json.dumps(later, sort_keys=True)
                   + '\nReview the implementation and preservation of these checks. Do not claim '
                     'that future host, deployed, or owner observations have already passed. '
                     'Their results are absent here by design: a later gate runs them and blocks '
                     'delivery if they fail. Do not lower any score or block this candidate only '
                     'because these later results are not in this review.')
    return view, explanation
