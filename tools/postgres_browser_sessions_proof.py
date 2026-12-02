"""Contained model-directed browser proof over disposable native handlers."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import unittest

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_EXTRAS = (("playwright", "browser"),)
BROWSER_ENV = "AGENTOS_GATE_BROWSER_EXECUTABLE"
SUITES = {'brain': 'tests.test_brain_browser_native', 'host': 'tests.test_browser_sessions_native'}
SECONDS = 300
CHILD_TERM_SECONDS = 8
CHILD_DRAIN_SECONDS = 10  # Leave margin before the outer release runner's 15-second grace.
SAMPLE_SECONDS = 5  # Host-load samples stay bounded: at most one per interval,
MAX_SAMPLES = 64    # and never more than this many in one proof.
BINDING_KEYS = ('candidate', 'tree', 'harness_sha256', 'browser_executable', 'browser_sha256')


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def qualified_browser():
    """Use host qualification supplied before scrubbing, or qualify now."""
    from agentos.visual_capture import _chromium_executable
    executable = os.environ.get(BROWSER_ENV)
    if executable is None:
        return _chromium_executable()
    executable = Path(executable).resolve(strict=True)
    # The same resolver's bundle shape is needed by the containment profile.
    # This is a host-selected executable, never model data or a fallback.
    for parent in executable.parents:
        if parent.name.startswith(('chromium-', 'chromium_headless_shell-')):
            return executable, parent
    raise ValueError('qualified_browser_bundle_missing')


def _since(began):
    return round(time.monotonic() - began, 3)


def _load_average():
    try:
        return round(os.getloadavg()[0], 2)
    except (AttributeError, OSError):
        return None


def _cpu_seconds():
    times = os.times()
    return times.user + times.system


def _timed(method, row, key):
    """Add a case method's own duration to its timing row, even when interrupted."""
    def timed(*args, **kwargs):
        began = time.monotonic()
        try:
            return method(*args, **kwargs)
        finally:
            row[key] = round(row[key] + time.monotonic() - began, 3)
    return timed


def _timing_row(test):
    """Start one case_timings row; setUp and doCleanups record their own share."""
    row = {'test_id': test.id(), 'status': 'interrupted', 'elapsed_seconds': None, 'setup_seconds': 0.0,
           'cleanup_seconds': 0.0, 'cpu_seconds': None, 'load_average': _load_average()}
    for method, key in (('setUp', 'setup_seconds'), ('doCleanups', 'cleanup_seconds')):
        setattr(test, method, _timed(getattr(test, method), row, key))
    return row


def _write(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    temporary.replace(path)


@contextmanager
def _cleanup_signals():
    previous = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _run_suite(suite, output, binding, *, cleanup=lambda: None, phases=None):
    """Keep partial evidence and fixture cleanups when unittest is interrupted."""
    from tools.release_gate import cancellation_signals
    report = {**binding, 'pid': os.getpid(), 'complete': False, 'passed': False, 'test_ids': [], 'case_timings': [],
              'phases': phases}
    started_tests, started = [], time.monotonic()
    result = None

    def persist():
        if result is not None:
            report.update(cases=result.testsRun, errors=len(result.errors), failures=len(result.failures),
                          skipped=len(result.skipped))
        report['elapsed_seconds'] = round(time.monotonic() - started, 3)
        _write(output / 'report.json', report)

    class RecordedResult(unittest.TextTestResult):
        def startTest(self, test):
            super().startTest(test)
            started_tests.append(test)
            report['test_ids'].append(test.id())
            self.case_started, self.cpu_started = time.monotonic(), _cpu_seconds()
            self.row = _timing_row(test)
            self.outcome = 'interrupted'
            report['active_test'] = test.id()
            persist()

        def stopTest(self, test):
            # Interrupted cases keep this row; their late doCleanups still adds cleanup_seconds.
            self.row.update(status=self.outcome, elapsed_seconds=_since(self.case_started),
                            cpu_seconds=round(_cpu_seconds() - self.cpu_started, 3))
            report['case_timings'].append(self.row)
            report['active_test'] = None
            super().stopTest(test)
            persist()

        def addSuccess(self, test):
            self.outcome = 'passed'
            super().addSuccess(test)

        def addFailure(self, test, error):
            self.outcome = 'failed'
            super().addFailure(test, error)
            persist()

        def addError(self, test, error):
            self.outcome = 'error'
            super().addError(test, error)
            persist()

        def addSkip(self, test, reason):
            self.outcome = 'skipped'
            super().addSkip(test, reason)
            persist()

        def addSubTest(self, test, subtest, error):
            if error is not None:
                self.outcome = 'failed'
            super().addSubTest(test, subtest, error)
            persist()

    output.mkdir(parents=True, exist_ok=True)
    with (output / 'proof.log').open('w') as stream:
        def retain(*args, **kwargs):
            nonlocal result
            result = RecordedResult(*args, **kwargs)
            return result
        persist()
        try:
            with cancellation_signals():
                unittest.TextTestRunner(stream=stream, verbosity=2, resultclass=retain).run(suite)
            report['complete'] = True
        except BaseException as error:
            report['interrupted'] = isinstance(error, KeyboardInterrupt)
            report['runner_error'] = type(error).__name__
            traceback.print_exc(file=stream)
        finally:
            with _cleanup_signals():
                report['cleanup_complete'] = True
                for close in [*(test.doCleanups for test in reversed(started_tests)), cleanup]:
                    try:
                        if close() is False:
                            report['cleanup_complete'] = False
                    except BaseException as error:
                        report['cleanup_complete'] = False
                        report['cleanup_error'] = type(error).__name__
                        traceback.print_exc(file=stream)
                report['passed'] = bool(report['complete'] and report['cleanup_complete'] and result
                    and result.wasSuccessful() and not result.skipped)
                persist()
    return report


def _cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _cases(item)
        else:
            yield item


def _partition(name, modules):
    # The two resident journeys dominate elapsed time. Alternating the sorted
    # native cases places one in each process; the shorter host suite shares
    # the second process. Every case still runs exactly once.
    native = sorted(_cases(unittest.defaultTestLoader.loadTestsFromModule(modules['brain'])), key=lambda case: case.id())
    selected = native[0 if name == 'brain' else 1::2]
    if name == 'host':
        selected.extend(_cases(unittest.defaultTestLoader.loadTestsFromModule(modules['host'])))
    return unittest.TestSuite(selected)


def _time_class_setup(cls, phases):
    """Time the class's own setUpClass, which starts its disposable cluster."""
    setup = cls.setUpClass.__func__
    def timed(klass):
        began = time.monotonic()
        try:
            setup(klass)
        finally:
            phases['class_setup_seconds'] = _since(began)
    cls.setUpClass = classmethod(timed)


def _child(name, output, binaries):
    import importlib
    phases = {'started_at': time.time(), 'import_seconds': None, 'qualification_seconds': None,
              'class_setup_seconds': None}
    began = time.monotonic()
    binding = json.loads((output.parent / 'binding.json').read_text())
    executable, bundle = qualified_browser()
    if digest(__file__) != binding['harness_sha256'] or digest(executable) != binding['browser_sha256']:
        raise ValueError('browser_child_binding_changed')
    phases['qualification_seconds'], began = _since(began), time.monotonic()
    from tests import native_case
    if binaries is not None:
        native_case._BINARY_CANDIDATES = (Path(binaries),)
    modules = {key: importlib.import_module(module) for key, module in SUITES.items()}
    phases['import_seconds'] = _since(began)
    classes = (modules['brain'].BrainBrowserNativeTest, modules['host'].BrowserSessionNativeTest)
    for cls, resolver in zip(classes, ('browser_resolver', 'resolver')):
        setattr(cls, resolver, staticmethod(lambda: (executable, bundle)))
        cls.artifact_root = output.parent
    _time_class_setup(classes[0], phases)
    def cleanup():
        for cls in classes:
            if hasattr(cls, '_cluster'):
                cls._cluster.close()
            cls.doClassCleanups()
    report = _run_suite(_partition(name, modules), output, binding, cleanup=cleanup, phases=phases)
    return 0 if report['passed'] else 1


def _suite_command(name, output, binaries):
    return [sys.executable, '-B', str(Path(__file__).resolve()), '--suite', name, '--output', str(output),
            *(['--postgres-bin', str(binaries)] if binaries is not None else [])]


def _signal_child(process, signum):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signum)
        except ProcessLookupError:
            pass


def _drain_children(children):
    """Signal both owned groups together, then escalate and reap within one grace."""
    started = time.monotonic()
    for process in children.values():
        _signal_child(process, signal.SIGTERM)
    while any(process.poll() is None for process in children.values()):
        remaining = started + CHILD_TERM_SECONDS - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(.05, remaining))
    forced = {name for name, process in children.items() if process.poll() is None}
    for name in forced:
        _signal_child(children[name], signal.SIGKILL)
    outcomes = {}
    for name, process in children.items():
        try:
            process.wait(timeout=max(0, started + CHILD_DRAIN_SECONDS - time.monotonic()))
            reaped = True
        except subprocess.TimeoutExpired:
            reaped = False
        outcomes[name] = {'forced_termination': name in forced, 'process_reaped': reaped}
    return outcomes


def _active_test(path):
    try:
        return json.loads(path.read_text()).get('active_test')
    except (OSError, ValueError, AttributeError):
        return None


class _Sampler:
    """Bounded host-load samples taken from inside the parent's poll loop."""
    def __init__(self, output, clock=time.monotonic):
        self.output, self.clock, self.samples = output, clock, []
        self.started = self.due = clock()
        self.host = {'cpu_count': os.cpu_count(), 'platform': sys.platform, 'load_average_start': _load_average()}

    def __call__(self, children):
        now = self.clock()
        if now < self.due or len(self.samples) >= MAX_SAMPLES:
            return
        self.due = now + SAMPLE_SECONDS
        self.samples.append({'elapsed_seconds': round(now - self.started, 3), 'load_average': _load_average(),
            'active': {name: _active_test(self.output / name / 'report.json') for name in children}})


class _ChildResults(list):
    """Child results plus the parent's host block and samples, which _aggregate copies."""
    host, samples = None, ()


def _child_result(output, name, process, binding, cleanup):
    path = output / name / 'report.json'
    try:
        result = json.loads(path.read_text())
        if not isinstance(result, dict):
            raise ValueError('child_report_invalid')
    except (OSError, ValueError):
        result = {'complete': False, 'passed': False, 'runner_error': 'child_report_unavailable'}
    result.update(cleanup)
    if result['forced_termination'] or not result['process_reaped']:
        result.update(complete=False, passed=False, cleanup_complete=False)
    valid = all(result.get(key) == binding[key] for key in BINDING_KEYS)
    return {**result, 'suite': name, 'exit_code': process.returncode,
            'binding_valid': valid, 'passed': result.get('passed') is True and valid
            and result.get('complete') is True and result.get('cleanup_complete') is True
            and process.returncode == 0}


def _run_children(output, binding, binaries, deadline):
    """Two owned processes, one deadline; keep completed and interrupted results."""
    from tools.release_gate import cancellation_signals
    children, interrupted = {}, False
    sample = _Sampler(output)
    _write(output / 'binding.json', binding)
    with tempfile.TemporaryDirectory(prefix='aos-browser-proof-') as temporary:
        try:
            with cancellation_signals():
                for name in SUITES:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('browser_proof_deadline')
                    directory = output / name; directory.mkdir()
                    private = Path(temporary) / name; private.mkdir()
                    environment = {**os.environ, 'HOME': str(private), 'TMPDIR': str(private),
                        'AGENTOS_STATE_ROOT': str(private / 'state'), BROWSER_ENV: binding['browser_executable']}
                    stream = (directory / 'worker.log').open('w')
                    try:
                        process = subprocess.Popen(_suite_command(name, directory, binaries), cwd=ROOT,
                            env=environment, stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
                    finally:
                        stream.close()
                    children[name] = process
                while any(process.poll() is None for process in children.values()):
                    sample(children)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('browser_proof_deadline')
                    time.sleep(min(.1, remaining))
        except (KeyboardInterrupt, TimeoutError):
            interrupted = True
        finally:
            with _cleanup_signals():
                cleanup = _drain_children(children)
    results = _ChildResults(_child_result(output, name, process, binding, cleanup[name])
                            for name, process in children.items())
    results.host, results.samples = sample.host, sample.samples
    return results, interrupted


def _flatten(children, key):
    return [item for child in children for item in child.get(key, [])]


def _aggregate(report, children, interrupted):
    report.update(children=children, interrupted=interrupted,
        unstarted_suites=sorted(set(SUITES) - {child['suite'] for child in children}),
        test_ids=_flatten(children, 'test_ids'), case_timings=_flatten(children, 'case_timings'),
        host=getattr(children, 'host', None), samples=list(getattr(children, 'samples', ())))
    for key in ('cases', 'failures', 'errors', 'skipped'):
        report[key] = sum(child.get(key, 0) for child in children)
    report['passed'] = (not interrupted and len(children) == len(SUITES)
                        and all(child.get('passed') is True for child in children))


def prove(binaries=None, *, output=None, candidate_root=ROOT):
    started = time.monotonic()
    selected = Path(candidate_root).resolve()
    if selected != ROOT:
        raise ValueError('browser_candidate_import_mismatch')
    executable, bundle = qualified_browser()
    output = Path(output or os.environ['AGENTOS_GATE_ARTIFACT_DIR']).resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError('Browser proof output must be fresh')
    (output / 'harness.py').write_bytes(Path(__file__).read_bytes())
    def git(*args):
        return subprocess.check_output(['git', '--no-optional-locks', *args], cwd=selected, text=True).strip()
    candidate, tree, status = git('rev-parse', 'HEAD'), git('rev-parse', 'HEAD^{tree}'), git('status', '--porcelain')
    report = {'schema': 'agentos.browser-sessions-proof.v1', 'candidate': candidate, 'tree': tree,
        'candidate_clean': not status, 'harness_sha256': digest(__file__),
        'browser_executable': str(executable), 'browser_sha256': digest(executable),
        'browser_version': subprocess.check_output([str(executable), '--version'], text=True, timeout=20).strip(),
        'production_connected': False, 'providers_invoked': False, 'user_browser_profile_used': False,
        'claim': 'Model-directed contained Chromium and actual disposable native handlers; not deployed C02 acceptance.',
        'passed': False}
    try:
        children, interrupted = _run_children(output, report, binaries, started + SECONDS)
        _aggregate(report, children, interrupted)
        with (output / 'proof.log').open('w') as stream:
            for name in SUITES:
                for log in ('proof.log', 'worker.log'):
                    path = output / name / log
                    if path.is_file():
                        stream.write(f'\n{name}/{log}\n' + path.read_text(errors='replace'))
        if not report['passed']:
            raise AssertionError('Native browser proof failed or interrupted; see proof.log and child reports')
        if (candidate, tree, status) != (git('rev-parse', 'HEAD'), git('rev-parse', 'HEAD^{tree}'), git('status', '--porcelain')):
            raise AssertionError('Candidate changed during browser proof')
        if time.monotonic() - started > SECONDS:
            raise AssertionError('Browser proof exceeded the existing 300 second host budget')
        report['passed'] = True
    except BaseException as error:
        report['passed'] = False
        report['runner_error'] = type(error).__name__
        raise
    finally:
        report['elapsed_seconds'] = round(time.monotonic() - started, 3)
        report['artifacts'] = [{'name': path.name, 'sha256': digest(path), 'bytes': path.stat().st_size}
            for path in sorted(output.glob('*.png'))]
        if report['elapsed_seconds'] > SECONDS:
            report['passed'] = False
        _write(output / 'report.json', report)
    return report


if __name__ == '__main__':
    sys.path.insert(0, str(ROOT))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--postgres-bin', type=Path)
    parser.add_argument('--candidate-root', type=Path, default=ROOT)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--suite', choices=tuple(SUITES))
    args = parser.parse_args()
    if args.suite:
        raise SystemExit(_child(args.suite, args.output, args.postgres_bin))
    print(json.dumps(prove(args.postgres_bin, output=args.output, candidate_root=args.candidate_root), indent=2))
