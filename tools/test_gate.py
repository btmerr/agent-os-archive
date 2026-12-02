#!/usr/bin/env python3
"""Portable, fail-closed process-sharded runner for the complete test suite.

Socket-free inventory: --collection-inventory [test_brain test_brain_autopilot].
With no modules, inventory uses all discovered modules in discovery order.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import math
import os
import platform
import unittest
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from types import MappingProxyType
from typing import Mapping, NamedTuple


ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
GATE_MANIFEST = TESTS / "gate_manifest.json"


# The standalone copied-gate mode has no agentos package. It retains the
# original unittest command and reports unavailable telemetry.
sys.path.insert(0, str(ROOT))
try:
    from agentos.runner.fly_gate import (
        TIMING_SCHEMA, TIMING_MAX_BYTES, FLY_REPORT_MAX_BYTES,
        unknown_timing, validate_timing,
    )
except ModuleNotFoundError as exc:
    if exc.name not in ("agentos", "agentos.runner", "agentos.runner.fly_gate"):
        raise
    TIMING_AVAILABLE = False
else:
    TIMING_AVAILABLE = True


def timing_identity(modules, source):
    def git_value(*args):
        result = _identity_git(*args)
        return result.stdout.strip() if result and result.returncode == 0 else None

    try:
        manifest = hashlib.sha256(GATE_MANIFEST.read_bytes()).hexdigest()
    except OSError:
        manifest = None
    # Fly's Git HEAD is synthetic; the dispatch supplies the candidate binding.
    candidate = (os.environ.get("AGENTOS_CANDIDATE_COMMIT") if source == "fly"
                 else git_value("rev-parse", "HEAD"))
    tree = (os.environ.get("AGENTOS_CANDIDATE_TREE") if source == "fly"
            else git_value("rev-parse", "HEAD^{tree}"))
    return {"candidate": candidate, "tree": tree, "manifest_digest": manifest,
            "requested_modules": list(modules), "source": source,
            "platform": sys.platform,
            "python": {"implementation": platform.python_implementation(),
                       "version": platform.python_version()},
            "hardware": {"machine": platform.machine() or None,
                         "cpu_count": os.cpu_count()}}


class UnittestTiming:
    """Observe the existing loader/runner; never split or rebuild its suite.

    Wrappers delegate exactly once and charge only the innermost interval.
    Suite transition helpers include class/module cleanups even on setup error.
    The previous fixture owns teardown, including teardown during a transition
    to another collecting module. TestCase.__call__ includes per-test cleanups.
    Unrecognized/custom suite work remains exclusive unattributed overhead.
    The observed interval starts after process bootstrap/identity acquisition
    and ends after unittest's runner returns (or unwinds on interruption).
    """

    def __init__(self, identity, clock=time.monotonic):
        self.identity, self.clock = identity, clock
        self.rows = {}
        self.owner = None
        self.started = self.last = clock()
        self.overhead = 0.0
        self.complete = False
        self.limited = False

    def charge(self):
        now = self.clock()
        elapsed = now - self.last
        if self.owner is None:
            self.overhead += elapsed
        else:
            module, phase = self.owner
            row = self.rows.setdefault(module, {"module": module,
                "loading_seconds": 0.0, "execution_seconds": 0.0})
            row[phase + "_seconds"] += elapsed
        self.last = now

    @contextmanager
    def interval(self, module, phase):
        self.charge()
        previous = self.owner
        self.owner = (module, phase) if module else None
        try:
            yield
        finally:
            self.charge()
            self.owner = previous

    @contextmanager
    def instrument(self, loader):
        """Wrap only instances owned by this loader, restoring them on unwind.

        Read the standard suite's stored children, never iterate a custom suite
        an extra time. Opaque/dynamic suites keep their exact execution behavior
        and leave their work unattributed. No unittest class is patched.
        """
        restorations, seen = [], set()
        self.limited = False

        def install(obj, name, replacement):
            namespace = getattr(obj, "__dict__", None)
            if namespace is None:
                self.limited = True
                return
            old = namespace.get(name)
            present = name in namespace
            try:
                setattr(obj, name, replacement)
            except (AttributeError, TypeError):
                self.limited = True
                return
            restorations.append((obj, name, present, old))

        def previous_module(result):
            previous = getattr(result, "_previousTestClass", None)
            return previous.__module__ if previous else None

        def wrap(obj, name, owner, phase):
            original = getattr(obj, name, None)
            if not callable(original):
                self.limited = True
                return
            def measured(*args, **kwargs):
                with self.interval(owner(*args, **kwargs), phase):
                    return original(*args, **kwargs)
            install(obj, name, measured)

        def prepare(test):
            if id(test) in seen:
                return
            seen.add(id(test))
            if isinstance(test, unittest.TestCase):
                if type(test).__call__ is not unittest.TestCase.__call__:
                    self.limited = True
                wrap(test, "run", lambda *a, **kw: type(test).__module__, "execution")
                return
            if not isinstance(test, unittest.TestSuite):
                self.limited = True
                return
            if (type(test).run is not unittest.TestSuite.run
                    or type(test).__iter__ is not unittest.TestSuite.__iter__):
                self.limited = True
            for name, owner in (
                ("_handleClassSetUp", lambda case, result: type(case).__module__),
                ("_tearDownPreviousClass", lambda case, result: previous_module(result)),
                ("_handleModuleFixture", lambda case, result: type(case).__module__),
                ("_handleModuleTearDown", previous_module),
            ):
                wrap(test, name, owner, "execution")
            children = getattr(test, "_tests", None)
            if type(children) in (list, tuple):
                for child in children:
                    prepare(child)
            else:
                self.limited = True

        original = loader.loadTestsFromName
        def load(name, module=None):
            with self.interval(name, "loading"):
                suite = original(name, module)
            prepare(suite)
            return suite
        install(loader, "loadTestsFromName", load)
        original_names = loader.loadTestsFromNames
        def load_names(*args, **kwargs):
            suite = original_names(*args, **kwargs)
            prepare(suite)
            return suite
        install(loader, "loadTestsFromNames", load_names)
        try:
            yield
        finally:
            for obj, name, present, old in reversed(restorations):
                if present:
                    setattr(obj, name, old)
                else:
                    delattr(obj, name)

    def snapshot(self):
        self.charge()
        reason = ("interrupted" if not self.complete else
                  "limited_instrumentation" if self.limited else
                  "missing_identity" if any(not self.identity.get(key) for key in
                      ("candidate", "tree", "manifest_digest")) else None)
        value = {"schema": TIMING_SCHEMA, "identity": self.identity,
                 "complete": reason is None, "reason": reason,
                 "elapsed_seconds": self.last - self.started,
                 "overhead_seconds": self.overhead,
                 "modules": list(self.rows.values())}
        if len(json.dumps(value).encode()) > TIMING_MAX_BYTES:
            return unknown_timing("oversized")
        return value


#: The landing host each measured group source runs as (agentos/proof_stages.py LANDING_HOSTS).
GATE_HOSTS = {"fly": "fly_gate", "local_fallback": "fly_gate",
              "local_macos": "mac_gate", "remote_macos": "mac_gate"}
#: A declared host proof may switch on only its own opt-in proof flag.
_PROOF_SWITCH = re.compile(r"AGENTOS_[A-Z0-9_]+_PROOF")


def required_host_proofs(manifest_path, host):
    """Modules tests/gate_manifest.json "required_host_proofs" requires on
    ``host``, each with the declared switches that enable it. Optional and
    other-host entries are absent, so their skips stay skips."""
    try:
        payload = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    declared = payload.get("required_host_proofs") if isinstance(payload, dict) else None
    found = {}
    for name, row in (declared.items() if isinstance(declared, dict) else ()):
        if (isinstance(row, dict) and row.get("required") is True
                and isinstance(row.get("hosts"), list) and host in row["hosts"]):
            env = row.get("env") if isinstance(row.get("env"), dict) else {}
            found[name] = {key: value for key, value in env.items()
                           if isinstance(key, str) and _PROOF_SWITCH.fullmatch(key) and value == "1"}
    return found


def _required_proof_runner(required):
    """A runner that fails each required module that ran no test or skipped
    every test it ran: a required host proof must prove something."""
    counts = {}

    class Result(unittest.TextTestResult):
        def startTest(self, test):
            super().startTest(test)
            counts.setdefault(type(test).__module__, [0, 0])[0] += 1

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            counts.setdefault(type(test).__module__, [0, 0])[1] += 1

        def stopTestRun(self):
            for name in sorted(required):
                ran, skipped = counts.get("tests." + name, (0, 0))
                if skipped >= ran:
                    self.failures.append((unittest.suite._ErrorHolder(f"required_host_proof (tests.{name})"),
                        f"tests_skipped: required host proof tests.{name} ran {ran} test(s) and "
                        f"skipped {skipped}; it must run at least one test here"))
            super().stopTestRun()

    return type("RequiredProofRunner", (unittest.TextTestRunner,), {"resultclass": Result})


def measured_unittest(path, source, modules):
    argv = [os.path.basename(sys.executable) + " -m unittest", *(f"tests/{module}.py" for module in modules)]
    if not TIMING_AVAILABLE:
        unittest.main(module=None, argv=argv)
    measurement = UnittestTiming(timing_identity(modules, source))
    loader = unittest.TestLoader()
    selected = {module.split(".")[0] for module in modules}
    required = {name: env for name, env in required_host_proofs(
        GATE_MANIFEST, GATE_HOSTS.get(source)).items() if name in selected}
    for env in required.values():
        os.environ.update(env)
    options = {"testRunner": _required_proof_runner(required)} if required else {}

    class Program(unittest.TestProgram):
        def runTests(self):
            try:
                super().runTests()
            finally:
                # TestProgram owns exit handling, including no-tests exit 5.
                # An interrupted runner never assigns its terminal result.
                measurement.complete = getattr(self, "result", None) is not None

    original_argv, sys.argv = sys.argv, argv
    try:
        with measurement.instrument(loader):
            Program(module=None, argv=argv, testLoader=loader, **options)
    finally:
        sys.argv = original_argv
        # Optional persistence must never replace SystemExit or interruption.
        try:
            Path(path).write_text(json.dumps(measurement.snapshot()) + "\n")
        except Exception:
            pass


def _measurement_command(python, path, source, modules):
    if not TIMING_AVAILABLE:
        return [python, "-B", "-m", "unittest", *(f"tests/{m}.py" for m in modules)]
    # The script explicitly inserts its checkout root before importing agentos;
    # shard_environment also retains root/tests resolution for test helpers.
    return [python, "-B", "-P", str(Path(__file__).resolve()), "--measure-worker",
            str(path), source, *modules]


def _read_measurement(path, modules, source):
    if not TIMING_AVAILABLE:
        return None
    try:
        if Path(path).stat().st_size > TIMING_MAX_BYTES:
            return unknown_timing("oversized")
        value = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return unknown_timing()
    identity = timing_identity(modules, source)
    if any(identity[key] is None for key in ("candidate", "tree", "manifest_digest")):
        return unknown_timing("missing_expected_identity")
    return validate_timing(value, modules=modules, source=source,
        candidate=identity["candidate"], tree=identity["tree"],
        manifest_digest=identity["manifest_digest"])


def collection_inventory(modules):
    """Load only: retain ordered occurrences, including imported concrete cases."""
    cases, seen, source_seen = [], {}, {}

    def origin(cls, name):
        owner = next((base for base in cls.__mro__ if name in base.__dict__), None)
        if owner is None:
            return None
        method = inspect.unwrap(getattr(owner, name))
        # The declaring class is authoritative for inheritance. Callable
        # metadata also preserves explicit aliases such as setUp = Base.setUp;
        # decorators without wraps must not relabel a test as their wrapper.
        if getattr(method, "__name__", None) == name:
            return f"{method.__module__}.{method.__qualname__}"
        return f"{owner.__module__}.{owner.__qualname__}.{name}"

    def visit(suite, collecting):
        for test in suite:
            if isinstance(test, unittest.TestSuite):
                visit(test, collecting)
                continue
            cls = type(test)
            concrete = f"{cls.__module__}.{cls.__qualname__}"
            key = (concrete, test.id())
            previous = seen.setdefault(key, len(cases))
            method = inspect.unwrap(getattr(cls, test._testMethodName, None))
            code = getattr(method, "__code__", None)
            alias = None
            if code is not None:
                # A second import name can create a distinct class from the
                # same source. Keep it separate from repeated concrete cases
                # and from inherited methods on differently named subclasses.
                source_key = (code.co_filename, code.co_firstlineno,
                              cls.__qualname__, test._testMethodName)
                first = source_seen.setdefault(source_key, len(cases))
                if first != len(cases) and cases[first]["concrete_class"] != concrete:
                    alias = first
            module = sys.modules.get(cls.__module__)
            cases.append({"occurrence": len(cases), "collecting_module": collecting,
                "test_id": test.id(), "concrete_class": concrete,
                "defining_module": cls.__module__,
                "inheritance": [f"{b.__module__}.{b.__qualname__}" for b in cls.__mro__[1:]],
                "method_origin": origin(cls, test._testMethodName),
                "fixture_origins": {**{name: origin(cls, name) for name in (
                    "setUp", "tearDown", "setUpClass", "tearDownClass")},
                    **{name: f"{getattr(module, name).__module__}.{getattr(module, name).__qualname__}"
                       if hasattr(module, name) else None
                       for name in ("setUpModule", "tearDownModule")}},
                "suspected_duplicate_of": previous if previous != len(cases) else None,
                "suspected_import_alias_of": alias})

    loader = unittest.TestLoader()
    for module in modules:
        visit(loader.loadTestsFromName("tests." + module), module)
    return {"schema": "agentos.collection-inventory.v1", "modules": list(modules),
            "cases": cases, "loader_errors": list(loader.errors)}


def _fallback_lane_pythonpath_entries(worktree: Path) -> tuple[str, str]:
    """Copied-gate fallback for the canonical lane-env contract.

    Legal only because tests/test_continuous_deploy.py's
    LaneEnvContractPinTest pins this byte-equal to
    ``agentos.runner.verify.lane_pythonpath_entries``: any drift between
    the two goes red mechanically. This file is copied standalone (no
    agentos/ package alongside it) by
    test_copied_gate_does_not_infer_identity_from_test_name and by real
    release environments that ship only tools/ and tests/, so a narrow
    ModuleNotFoundError fallback is the copied-gate mode's real, exercised
    behavior -- not dead code.
    """
    root = Path(worktree)
    return (root.as_posix(), (root / "tests").as_posix())


try:
    sys.path.insert(0, str(ROOT))
    from agentos.runner.verify import lane_pythonpath_entries
except ModuleNotFoundError:
    lane_pythonpath_entries = _fallback_lane_pythonpath_entries

# Measured workers run as `python -P tools/test_gate.py --measure-worker ...`:
# `-P` deliberately suppresses the interpreter's automatic script-directory
# sys.path insertion, so repository-root and tests/-relative imports (a
# sibling test module imported bare, e.g. `import test_service_loop`) must be
# established here explicitly rather than left to an ambient PYTHONPATH the
# caller may or may not repair. shard_environment's PYTHONPATH still applies
# on top of this in every real invocation; this is a self-sufficient floor.
for _entry in reversed(lane_pythonpath_entries(ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)


def shard_environment(
    ambient: dict[str, str], root: Path = ROOT,
) -> dict[str, str]:
    """The EXACT environment gate shards receive.

    This is the gate's half of the lane-env-contract drift gate: the
    tri-env identity test in tests/test_verification_policy_bridge.py
    inspects this function's output, so the gate cannot silently stop
    consuming the shared contract or alter its final PYTHONPATH assembly
    without that test going red. Ambient PYTHONPATH is appended AFTER the
    contract entries so contract resolution always wins.
    """
    env = dict(ambient)
    import_paths = list(lane_pythonpath_entries(root))
    if env.get("PYTHONPATH"):
        import_paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(import_paths)
    # Armed so the watchdog's SIGABRT on a wedged shard makes CPython dump
    # every thread's stack into the captured stderr — a wedge becomes a
    # self-diagnosing red naming the exact test and lock instead of a
    # silent kill (the 2026-08-10 trickle-CPU deadlocks each cost a
    # manual process autopsy).
    env["PYTHONFAULTHANDLER"] = "1"
    # The outer environment scrub removes ambient overrides. Re-establish
    # this gate-owned setting for disposable shard state, never the service.
    env["AGENTOS_DISK_FLOOR_BYTES"] = "0"
    return env


SHARD_COUNT = 10
DEADLINE_SECONDS = 0.0
WATCHDOG_POLL_SECONDS = 1.0
WATCHDOG_REPORT_SECONDS = 60.0
# Consecutive WATCHDOG_REPORT_SECONDS-long windows a shard must show zero
# output growth before the watchdog treats it as wedged and kills it. CPU
# activity is diagnostic only: a deadlocked process can keep consuming CPU
# through leaked or polling threads while producing no evidence of progress.
# Any output growth resets the counter. Live gate history shows healthy
# disk- and Git-heavy phases can stay quiet for about six windows. Eight
# windows preserves a margin above that observed work while still bounding a
# shard that will never exit.
WATCHDOG_WEDGE_WINDOWS = 8
GATE_VERDICT_SCHEMA = "agentos.gate-verdict.v1"
FLY_SHARD_REPORT_SCHEMA = "agentos.fly-shard-report.v1"
FLY_REPORT_PREFIX = "AGENTOS_FLY_SHARD_REPORT="
# Fly's per-Machine log stream is a bounded diagnostic channel. A noisy test
# shard must not push its terminal report out of that channel before the
# coordinator observes it. Keep the useful tail, where unittest writes its
# failure summaries, and always emit the report as the final flushed line.
FLY_DIAGNOSTIC_OUTPUT_CHARS = 4_000
FLY_DIAGNOSTIC_OUTPUT_LINES = 40
# The complete shard output goes back over the Fly private network instead:
# the worker uploads this many trailing bytes at most to the URL the
# coordinator placed in its environment, before it prints the report.
FLY_SHARD_OUTPUT_MAX_BYTES = 2 * 1024 * 1024
FLY_OUTPUT_URL_VAR = "AGENTOS_FLY_OUTPUT_URL"

# scrub_ambient_agentos_env() strips every ambient AGENTOS_* variable from
# this process's own environment at startup except the names listed here.
# Self-scrubbing (rather than depending on agentos/deploy.py's own
# GATE_ENV_PIN strip having already run in some launching driver) is what
# keeps a clean-shell gate run identical to the deploy gate even when this
# file is invoked directly, or by a deploy driver that predates this scrub.
# Empty: no shard currently requires an ambient AGENTOS_* variable;
# AGENTOS_STATE_ROOT is set explicitly per shard below instead of being read
# from ambient.
SHARD_ENV_PIN = frozenset({
})

# Opts out of the startup scrub for local reproduction of an env-sensitive
# bug. Announces itself loudly: the resulting verdict is env-tainted, not
# the deterministic candidate-gate verdict.
GATE_KEEP_ENV_VAR = "AGENTOS_GATE_KEEP_ENV"

AGENTOS_ORIGIN = re.compile(
    r"^(?:(?:https?|ssh|git)://(?:[^@/]+@)?github\.com/"
    r"|(?:[^@/:]+@)?github\.com:)"
    r"btmerr/agent-os-v1(?:\.git)?/?$", re.IGNORECASE)

class GateRegistry(NamedTuple):
    """The runtime-resolved lane map and hermetic allowlist for one run."""

    canonical_lanes: tuple[tuple[str, ...], ...]
    hermetic_modules: tuple[str, ...]
    fly_module_weights: Mapping[str, float] = MappingProxyType({})


def _validate_gate_manifest(payload: object, path: Path) -> GateRegistry:
    if not isinstance(payload, dict):
        raise RuntimeError(f"malformed gate manifest {path}: not a JSON object")
    lanes_raw = payload.get("canonical_lanes")
    hermetic_raw = payload.get("hermetic_modules")
    if not isinstance(lanes_raw, list) or not lanes_raw:
        raise RuntimeError(
            f"malformed gate manifest {path}: canonical_lanes missing or empty")
    lanes = []
    for lane in lanes_raw:
        if not isinstance(lane, list) or any(
                not isinstance(module, str) or not module for module in lane):
            raise RuntimeError(
                f"malformed gate manifest {path}: canonical_lanes entries "
                "must be lists of non-empty strings")
        lanes.append(tuple(lane))
    if not isinstance(hermetic_raw, list) or any(
            not isinstance(module, str) or not module for module in hermetic_raw):
        raise RuntimeError(
            f"malformed gate manifest {path}: hermetic_modules must be a "
            "list of non-empty strings")
    weights_raw = payload.get("fly_module_weights_seconds", {})
    if not isinstance(weights_raw, dict) or any(
            not isinstance(module, str) or not module
            or type(seconds) not in (int, float)
            or not math.isfinite(seconds) or seconds <= 0
            for module, seconds in weights_raw.items()):
        raise RuntimeError(
            f"malformed gate manifest {path}: fly_module_weights_seconds must "
            "map module names to positive seconds")
    return GateRegistry(
        tuple(lanes), tuple(hermetic_raw), MappingProxyType(dict(weights_raw)))


def load_gate_registry(manifest_path: Path = GATE_MANIFEST) -> GateRegistry:
    """Runtime source of truth for gate lanes and hermetic modules.

    Reads and validates `manifest_path` (tests/gate_manifest.json) at call
    time -- not at import time -- so every real gate run re-reads the
    committed manifest instead of trusting a value cached at process
    startup. tests/gate_manifest.json is the sole authority: a missing
    manifest fails closed with a cause-naming RuntimeError instead of
    falling back to any built-in default, matching this gate's fail-closed
    posture everywhere else.
    """
    try:
        raw = manifest_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(
            f"gate manifest missing: {manifest_path} does not exist -- "
            "no fallback lane/hermetic-module data is available"
        ) from exc
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"malformed gate manifest {manifest_path}: {exc}") from exc
    return _validate_gate_manifest(payload, manifest_path)


def discover_modules(tests_dir: Path = TESTS) -> list[str]:
    """Return the same top-level test modules canonical discovery considers."""
    return [path.stem for path in sorted(tests_dir.glob("test_*.py"))]


def native_test_modules(tests_dir: Path = TESTS) -> frozenset[str]:
    """Modules that use tests/native_case.py NativeCase (private PostgreSQL)."""
    found = set()
    for path in sorted(tests_dir.glob("test_*.py")):
        try:
            if "NativeCase" in path.read_text(encoding="utf-8"):
                found.add(path.stem)
        except (OSError, UnicodeDecodeError):
            continue
    return frozenset(found)


def _stable_lane(module: str, shard_count: int) -> int:
    """Assign an uncalibrated module without moving any existing module."""
    digest = hashlib.sha256(module.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % shard_count


def _identity_git(*args: str) -> subprocess.CompletedProcess[str] | None:
    """Read non-candidate Git identity with inherited config injection removed."""
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL")
           if key in os.environ}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "0", "GIT_TERMINAL_PROMPT": "0",
    })
    try:
        return subprocess.run(
            ["git", "-C", str(ROOT), *args], capture_output=True, text=True,
            timeout=2, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None


def requires_calibration() -> bool:
    """Default closed; portable only when Git proves a non-Agent-OS origin."""
    result = _identity_git("config", "--get", "remote.origin.url")
    if result is None or result.returncode or not result.stdout.strip():
        return True
    origin = result.stdout.strip()
    if AGENTOS_ORIGIN.search(origin):
        return True
    base = _identity_git(
        "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
    if base is None or base.returncode or not base.stdout.strip():
        return True
    markers = ("agentos/invariants.py", "docs/CLAIM_LEXICON.md")
    tree = _identity_git(
        "ls-tree", "-r", "--name-only", base.stdout.strip(), "--", *markers)
    if tree is None or tree.returncode:
        return True
    return any(path in set(tree.stdout.splitlines()) for path in markers)


def partition_modules(
    modules: list[str],
    shard_count: int,
    *,
    lane_map: tuple[tuple[str, ...], ...] | None = None,
    require_calibration: bool = True,
) -> list[list[str]]:
    """Apply exact calibrated lanes, or portable name-hash lanes elsewhere."""
    if shard_count < 1:
        raise ValueError("shard count must be positive")
    lanes = (
        load_gate_registry().canonical_lanes if lane_map is None else lane_map)
    if len(lanes) != shard_count:
        raise RuntimeError("canonical lane count does not match shard count")
    if (len(modules) != len(set(modules))
            or any(not isinstance(module, str) or not module for module in modules)):
        raise RuntimeError("incomplete or duplicate test module assignment")
    mapped = [module for lane in lanes for module in lane]
    if len(mapped) != len(set(mapped)):
        raise RuntimeError("duplicate module in canonical lane map")
    discovered = set(modules)
    missing = sorted(set(mapped) - discovered)
    uncalibrated = sorted(discovered - set(mapped))
    problems = []
    if missing:
        problems.append(
            "remove missing modules from the canonical lane map: "
            + ",".join(missing))
    if uncalibrated:
        problems.append(
            "add discovered modules to the canonical lane map: "
            + ",".join(uncalibrated))
    if require_calibration and problems:
        raise RuntimeError("; ".join(problems))
    shards = ([list(lane) for lane in lanes] if require_calibration
              else [[] for _ in range(shard_count)])
    if not require_calibration:
        for module in sorted(discovered):
            shards[_stable_lane(module, shard_count)].append(module)
    assigned = [module for shard in shards for module in shard]
    if len(assigned) != len(modules) or sorted(assigned) != sorted(modules):
        raise RuntimeError("incomplete or duplicate test module assignment")
    return shards


def partial_lane_map(
    modules: list[str], registry: GateRegistry,
) -> tuple[tuple[str, ...], ...]:
    """Filter canonical lanes to one explicit, registered module set."""
    if not modules or len(modules) != len(set(modules)):
        raise RuntimeError("partial gate modules must be nonempty and unique")
    registered = {
        module for lane in registry.canonical_lanes for module in lane
    }
    unknown = sorted(set(modules) - registered)
    if unknown:
        raise RuntimeError(
            "partial gate requested unregistered modules: "
            + ",".join(unknown))
    selected = set(modules)
    return tuple(
        tuple(module for module in lane if module in selected)
        for lane in registry.canonical_lanes
    )


def _terminate_and_reap(processes: list[subprocess.Popen]) -> None:
    for process in processes:
        if process.poll() is None:
            process.terminate()
    deadline = time.monotonic() + 2.0
    for process in processes:
        try:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _env_truthy(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    text = raw.strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return None


def scrub_ambient_agentos_env(pin: frozenset[str] = SHARD_ENV_PIN) -> None:
    """Strip ambient AGENTOS_* variables from this process before startup.

    Makes the gate self-scrubbing regardless of which driver -- or none --
    launched it, so a candidate gated by any deploy driver, including one
    that predates this scrub, still judges itself in a deterministic
    environment. AGENTOS_GATE_KEEP_ENV=1 opts out for local reproduction of
    an env-sensitive bug.
    """
    if _env_truthy(GATE_KEEP_ENV_VAR):
        print(
            f"gate: {GATE_KEEP_ENV_VAR}=1 set -- running WITHOUT scrubbing "
            "ambient AGENTOS_* environment variables; this verdict is "
            "env-tainted, not the deterministic candidate-gate verdict",
            file=sys.stderr, flush=True,
        )
        return
    for name in [key for key in os.environ if key.startswith("AGENTOS_")]:
        if name not in pin:
            del os.environ[name]


def base_timeout(cli_timeout: float | None = None) -> float:
    """Compatibility probe: release gates never have a time deadline."""
    return 0.0


def load_scaling_enabled() -> bool:
    """Deprecated compatibility probe; the binding gate never calls it.

    Env ``AGENTOS_GATE_LOAD_SCALING`` wins (CI); else policy; else ON.
    """
    env = _env_truthy("AGENTOS_GATE_LOAD_SCALING")
    if env is not None:
        return env
    try:
        sys.path.insert(0, str(ROOT))
        from agentos.policy import get_bool  # type: ignore
        return bool(get_bool("gate.load_scaling"))
    except Exception:
        return True


def load_scale_factor() -> float:
    """Deprecated diagnostic helper; the binding gate never calls it."""
    try:
        load1 = os.getloadavg()[0]
    except (OSError, AttributeError):
        return 1.0
    cores = os.cpu_count() or 1
    return max(1.0, float(load1) / float(cores))


def resolve_timeout(cli_timeout: float | None = None) -> float:
    """Compatibility probe: load and elapsed time never change the verdict."""
    return 0.0


def _read_output(output_file) -> str:
    output_file.flush()
    output_file.seek(0)
    value = output_file.read()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _test_count(output: str) -> str:
    matches = re.findall(r"Ran\s+(\d+)\s+tests?", output)
    return matches[-1] if matches else "?"


def _test_duration(output: str) -> str:
    matches = re.findall(
        r"Ran\s+\d+\s+tests?\s+in\s+([0-9.]+)s",
        output,
    )
    return f"{float(matches[-1]):.2f}s" if matches else "unknown"


def _legacy_override_notice(shard_count: int, timeout: float | None) -> None:
    overridden = shard_count != SHARD_COUNT
    env_shards = os.environ.get("AGENTOS_TEST_SHARDS")
    env_scaling = os.environ.get("AGENTOS_GATE_LOAD_SCALING")
    overridden = overridden or (
        env_shards is not None
        and env_shards.strip() not in ("", str(SHARD_COUNT))
    )
    overridden = overridden or env_scaling is not None or timeout not in (None, 0)
    if overridden:
        print(
            "gate: ignored legacy shard/load override; "
            f"proof remains {SHARD_COUNT} shards"
        )


def _load_diagnostic() -> str:
    cores = os.cpu_count() or 1
    try:
        load = float(os.getloadavg()[0])
    except (OSError, AttributeError):
        return f"cpu={cores} load=unavailable"
    return f"cpu={cores} load1={load:.2f} load/cpu={load / cores:.2f}"


def _parse_ps_cpu_time(value: str) -> float | None:
    """Parse a `ps -o time=` value ('0:00.42', '01:23:45', '1-02:03:04')."""
    day_part, sep, clock = value.partition("-")
    if not sep:
        clock = day_part
        day_part = "0"
    try:
        days = int(day_part)
        fields = [float(field) for field in clock.split(":")]
    except ValueError:
        return None
    if not fields:
        return None
    seconds = 0.0
    for field in fields:
        seconds = seconds * 60 + field
    return days * 86400 + seconds


def _read_process_tree_cpu_seconds(pid: int) -> float | None:
    """Sum accumulated CPU time for a shard's whole process group.

    Shells out to `ps` rather than psutil, which is not an installed
    dependency. Shards are launched with start_new_session=True, so the
    shard's pid doubles as its process group id and this single snapshot
    captures the leader plus any live grandchildren the unittest process
    spawned. Returns None on any sampling or parse failure so a transient
    `ps` hiccup reads as inconclusive, never as evidence of a flatline.
    """
    try:
        result = subprocess.run(
            ["ps", "-A", "-o", "pid=,pgid=,time="],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    total = 0.0
    matched = False
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        _pid, pgid, cpu_time = parts
        try:
            if int(pgid) != pid:
                continue
        except ValueError:
            continue
        seconds = _parse_ps_cpu_time(cpu_time)
        if seconds is None:
            continue
        matched = True
        total += seconds
    return total if matched else None


def _kill_process_tree(process: subprocess.Popen) -> None:
    """Kill a shard's full process tree, not just the top-level Popen.

    process.kill() alone only signals the launched `python -m unittest`
    process; SIGKILL to the whole process group (the shard's own pid, since
    it was started with start_new_session=True) also reaches any live
    children that process spawned.
    """
    pid = getattr(process, "pid", None)
    if pid is not None:
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        process.kill()
    except OSError:
        pass


def _watch_shards(processes, output_files, stop: threading.Event, *,
                  shards: list[list[str]] | None = None,
                  wedged: set[int] | None = None,
                  cpu_time_reader=_read_process_tree_cpu_seconds,
                  kill_tree=_kill_process_tree) -> None:
    """Report progress; never terminate a sibling over another's failure.

    Every launched shard runs to its own terminal outcome so a red gate
    reports the COMPLETE failure set. The old first-red fail-fast censored
    the red list: a 2026-08-06 outage handoff said 3 regressions when
    reality was 5, and the 2026-08-11 wedge investigation got one shard's
    evidence per cycle. Elapsed time still never changes any verdict.

    Also detects a wedged shard: WATCHDOG_WEDGE_WINDOWS consecutive report
    windows in which one shard's output bytes fail to advance, regardless of
    its process-tree CPU activity. Only that shard's process tree is killed
    and treated as a definitive failure, same as a real non-zero exit, so the
    gate never blocks forever on a shard that will never call sys.exit.
    """
    if wedged is None:
        wedged = set()
    observed_exits: set[int] = set()
    previous_bytes = [0] * len(processes)
    previous_cpu = [0.0] * len(processes)
    sampled_before = [False] * len(processes)
    silent_windows = [0] * len(processes)
    next_report = time.monotonic() + WATCHDOG_REPORT_SECONDS
    while not stop.wait(WATCHDOG_POLL_SECONDS):
        for index, process in enumerate(processes):
            returncode = process.poll()
            if returncode is None or index in observed_exits:
                continue
            observed_exits.add(index)
            if returncode != 0:
                print(
                    f"gate watchdog: shard {index + 1} exited "
                    f"{returncode}; siblings continue to their own verdicts",
                    flush=True,
                )
        now = time.monotonic()
        if now < next_report:
            continue
        alive = sum(process.poll() is None for process in processes)
        print(
            f"gate watchdog: alive={alive}/{len(processes)} verdict=unchanged",
            flush=True,
        )
        for index, process in enumerate(processes):
            if process.poll() is not None or index in observed_exits:
                continue
            try:
                current_bytes = os.fstat(
                    output_files[index].fileno()).st_size
            except (IndexError, OSError, ValueError):
                output_delta = None
            else:
                output_delta = max(0, current_bytes - previous_bytes[index])
                previous_bytes[index] = current_bytes

            try:
                cpu_seconds = cpu_time_reader(process.pid)
            except Exception:
                cpu_seconds = None
            if cpu_seconds is None or not sampled_before[index]:
                cpu_delta = None
            else:
                cpu_delta = max(0.0, cpu_seconds - previous_cpu[index])
            if cpu_seconds is not None:
                previous_cpu[index] = cpu_seconds
                sampled_before[index] = True

            cpu_text = f"{cpu_delta:.2f}s" if cpu_delta is not None else "unknown"
            output_text = (
                "unknown" if output_delta is None else str(output_delta))
            print(
                f"gate watchdog: shard {index + 1} "
                f"cpu_time_delta={cpu_text} output_delta_bytes={output_text} "
                f"silent_windows={silent_windows[index]}/"
                f"{WATCHDOG_WEDGE_WINDOWS}",
                flush=True,
            )
            if output_delta is None:
                silent_windows[index] = 0
                continue
            if output_delta == 0:
                silent_windows[index] += 1
            else:
                silent_windows[index] = 0
            if silent_windows[index] < WATCHDOG_WEDGE_WINDOWS:
                continue
            modules = shards[index] if shards is not None else []
            print(
                f"gate watchdog: shard {index + 1} wedged "
                f"(cause=wedged_shard "
                f"modules={','.join(modules) or '(empty)'}); "
                "dumping thread stacks (SIGABRT) and reaping only this "
                "shard; siblings continue to their own verdicts",
                flush=True,
            )
            # SIGABRT first: PYTHONFAULTHANDLER (shard_environment) makes
            # the dying shard print every thread's Python stack into its
            # captured stderr, so the red names the deadlocked test and
            # lock. Escalate to the tree kill only if the abort does not
            # take the process down.
            try:
                process.send_signal(signal.SIGABRT)
                process.wait(timeout=5.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
            if process.poll() is None:
                kill_tree(process)
                try:
                    process.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            wedged.add(index)
            observed_exits.add(index)
        next_report = now + WATCHDOG_REPORT_SECONDS


def _failing_test_ids(output: str) -> list[str]:
    """Return unittest ids from FAIL:/ERROR: result header lines."""
    failing = []
    for line in output.splitlines():
        match = re.match(r"^(?:FAIL|ERROR):\s+(\S+)(?:\s+\(([^)]+)\))?", line)
        if not match:
            continue
        failing.append(match.group(2) or match.group(1))
    return failing


def _failure_evidence(output: str, modules: list[str]) -> list[dict[str, str]]:
    """Project each unittest failure with enough bounded evidence to repair it."""
    # Fly logs wrap every line, including tracebacks, in a colored transport
    # prefix. Remove only that framing before applying the shared parser.
    output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    output = re.sub(r"(?m)^\d{4}-\d{2}-\d{2}T[0-9:.+Z-]+ "
                    r"app\[[A-Za-z0-9]+\] [a-z0-9-]+ \[(?:info|warn|error|debug)\]", "", output)
    matches = list(re.finditer(
        r"^(?:FAIL|ERROR):\s+(\S+)(?:\s+\(([^)]+)\))?[^\n]*$",
        output, re.MULTILINE))
    records = []
    for index, match in enumerate(matches):
        test_id = match.group(2) or match.group(1)
        module = _module_for_test(test_id, modules)
        if module is None:
            # Tests may intentionally print failure-shaped provider or
            # validator output.  It is evidence only when its unittest id
            # belongs to a module assigned to this shard.
            continue
        end = matches[index + 1].start() if index + 1 < len(matches) else len(output)
        boundary = re.search(
            r"^(?:Ran\s+\d+\s+tests?\b|FAILED\s+\(|OK\s*$)",
            output[match.end():end], re.MULTILINE)
        if boundary:
            end = match.end() + boundary.start()
        evidence = output[match.start():end].strip()
        records.append({
            "module": module,
            "test": test_id,
            "evidence": evidence,
        })
    return records


def _module_for_test(test_id: str, modules: list[str]) -> str | None:
    """Match an ordinary unittest id or a module/class fixture-error id.

    setUpClass/tearDownClass errors report "tests.<module>.<Class>", already
    covered by the dotted-prefix checks. setUpModule/tearDownModule errors
    report the bare module id "tests.<module>" (or "<module>" for a
    same-directory invocation) with no trailing separator, which needs its
    own exact-match check.
    """
    for module in modules:
        if (test_id == module or test_id == f"tests.{module}"
                or test_id.startswith(f"{module}.")
                or test_id.startswith(f"tests.{module}.")):
            return module
    return None


def _attribute_group_failures(
    evidence: list[str], modules: list[str],
) -> tuple[set[str], dict[str, str]]:
    """One conservative attribution rule shared by local and offloaded runs.

    Resolve every evidence id in a red execution group against ``modules``.
    When every id resolves, only the modules those ids actually name are
    implicated. When any id cannot be resolved -- an unrecognized fixture-
    error form, or (for locally captured combined stdout/stderr) an id this
    parser cannot place at all -- the whole group is implicated instead of
    guessing a first module or dropping the unexplained id's module signal.

    Returns ``(implicated_modules, matched)`` where ``matched`` maps each
    evidence id to its resolved module, or ``None`` when this parser could
    not place it in any of ``modules`` -- distinct from an actual module
    name even when the group implicated as a fallback has only one member.
    Callers that must not surface raw unresolved text as a test id (locally
    parsed output can contain non-test FAIL:/ERROR:-shaped noise) should
    keep only entries whose matched value is not ``None``.
    """
    matched = {test_id: _module_for_test(test_id, modules) for test_id in evidence}
    if not matched or any(module is None for module in matched.values()):
        return set(modules), matched
    return set(matched.values()), matched


def _write_gate_verdict(path: Path, *, passed: bool,
                        failed_modules: list[str],
                        wedged_modules: list[str],
                        failing_tests: list[str],
                        failures: list[dict[str, str]],
                        shard_status: list[dict[str, object]],
                        timing=None, infrastructure_blockers=(), fly_reconciliation_complete=None,
                        macos_advisory=()) -> None:
    # Detailed worker rows are stored once, adjacent to the operator artifact.
    # Transport output belongs to diagnostics, never to this 64 KiB reader.
    groups = (timing.get("attempts", []) if timing else [
        {k: item.get(k) for k in ("group_id", "attempt", "modules", "timing",
                                 "local_scheduling_wait_seconds")}
        for item in shard_status])
    detail = {"schema": "agentos.gate-timing.v1",
              "relationship": "concurrent_groups_do_not_sum", "groups": groups}
    if timing:
        detail["reconciliation"] = timing.get("reconciliation", [])
        detail["census"] = timing.get("census")
    detail_path = path.with_suffix(path.suffix + ".timing.json")
    detail_bytes = (json.dumps(detail, sort_keys=True) + "\n").encode()
    sidecars = [(detail_path, detail_bytes)]
    summaries = []
    for group in groups:
        sample = group.get("timing") or {}
        identity = sample.get("identity") or {}
        summaries.append({
            "group_id": group.get("group_id"), "attempt": group.get("attempt"),
            "source": group.get("source") or identity.get("source"),
            "candidate": group.get("candidate") or identity.get("candidate"),
            "tree": group.get("tree") or identity.get("tree"),
            "manifest_digest": group.get("manifest_digest") or identity.get("manifest_digest"),
            "complete": sample.get("complete") is True,
            "elapsed_seconds": sample.get("elapsed_seconds"),
        })
    verdict = {
        "schema": GATE_VERDICT_SCHEMA, "passed": passed,
        "infrastructure_blockers": list(infrastructure_blockers),
        "fly_reconciliation_complete": fly_reconciliation_complete,
        **({"macos_advisory": list(macos_advisory)} if macos_advisory else {}),
        "complete": True, "total_failing_count": len(failing_tests),
        "failed_modules": failed_modules, "wedged_modules": wedged_modules,
        "failing_tests": failing_tests, "failures": [dict(f) for f in failures],
        "shard_status": [{k: v for k, v in item.items() if k != "timing"}
                         for item in shard_status],
        "timing": {"schema": "agentos.gate-timing.v1", "groups": summaries,
                   "relationship": "concurrent_groups_do_not_sum",
                   "artifact": str(detail_path.resolve()),
                   "sha256": hashlib.sha256(detail_bytes).hexdigest()},
    }
    def encoded():
        return (json.dumps(verdict, sort_keys=True, separators=(",", ":")) + "\n").encode()
    # Select the entire representation in memory before publishing any artifact.
    # JSON escaping (especially emoji) makes character counts an unsafe budget.
    if len(encoded()) > 64 * 1024:
        diagnostics = path.with_suffix(path.suffix + ".diagnostics.json")
        diagnostics_bytes = (json.dumps({
            "schema": "agentos.gate-diagnostics.v1",
            "failing_tests": failing_tests, "failures": failures,
            "shard_status": shard_status, "timing": verdict["timing"],
        }, sort_keys=True) + "\n").encode()
        sidecars.append((diagnostics, diagnostics_bytes))
        verdict["diagnostics_artifact"] = str(diagnostics.resolve())
        verdict["diagnostics_sha256"] = hashlib.sha256(diagnostics_bytes).hexdigest()
        for failure in verdict["failures"]:
            failure["evidence"] = "See diagnostics_artifact"
        for item in verdict["shard_status"]:
            for key in ("output", "stdout", "stderr", "detail", "evidence"):
                if key in item:
                    item[key] = "See diagnostics_artifact"
            if ":fallback=" in str(item.get("status", "")):
                item["status"] = item["status"].split(":fallback=", 1)[0] + ":fallback=see_diagnostics"
            if "proofs" in item:
                item["proofs"] = [{**proof, "failures": [{**failure, "detail": "See diagnostics_artifact"}
                                                         for failure in proof.get("failures") or []]}
                                  for proof in item["proofs"]]
    selected = verdict["failing_tests"], verdict["failures"]
    verdict["failing_tests"], verdict["failures"] = [], []
    # Probe the smallest failure selection, including its incomplete marker.
    probe = {**verdict, "complete": False, "incomplete_reason": "inline_failure_evidence_overflow"}
    if len((json.dumps(probe, sort_keys=True, separators=(",", ":")) + "\n").encode()) > 64 * 1024:
        # Many groups (each release proof runs as its own group) overflow even
        # with no inline failures. Complete rows stay in the diagnostics and
        # timing artifacts; inline rows keep what readers judge a shard by.
        verdict["shard_status"] = [{key: item[key] for key in ("shard", "status", "modules") if key in item}
                                   for item in verdict["shard_status"]]
        verdict["shard_status_compacted"] = True
        if len(encoded()) > 64 * 1024:
            verdict["timing"]["groups_omitted"] = len(verdict["timing"]["groups"])
            verdict["timing"]["groups"] = []
    verdict["failing_tests"], verdict["failures"] = selected
    if len(encoded()) > 64 * 1024:
        # Keep compatible rows and whole IDs together. Shortest bundles first
        # retain the most IDs; publish those selected in their original order.
        # This flag describes inline coverage only. Older readers do not yet
        # resolve the complete diagnostics artifact. Selection budgets for the
        # incomplete marker; a selection that keeps every ID removes it.
        verdict["complete"] = False
        verdict["incomplete_reason"] = "inline_failure_evidence_overflow"
        rows = verdict["failures"]
        verdict["failing_tests"], verdict["failures"] = [], []
        bundles = {test: [row for row in rows if row["test"] == test]
                   for test in failing_tests}
        def bundle_size(test):
            return len(json.dumps([test, bundles[test]],
                                  separators=(",", ":")).encode())
        retained = set()
        for test in sorted(failing_tests, key=bundle_size):
            verdict["failing_tests"].append(test)
            verdict["failures"].extend(bundles[test])
            if len(encoded()) <= 64 * 1024:
                retained.add(test)
            else:
                verdict["failing_tests"].pop()
                if bundles[test]:
                    del verdict["failures"][-len(bundles[test]):]
        verdict["failing_tests"] = [test for test in failing_tests if test in retained]
        verdict["failures"] = [row for row in rows if row["test"] in retained]
        if len(retained) == len(failing_tests):
            verdict["complete"] = True
            del verdict["incomplete_reason"]
    payload = encoded()
    if len(payload) > 64 * 1024:
        raise ValueError("gate verdict metadata exceeds 65536 bytes")
    # A rejected representation must leave all existing artifacts untouched.
    # Sidecars become available before the final verdict's atomic replacement.
    path.parent.mkdir(parents=True, exist_ok=True)
    for sidecar, contents in sidecars:
        temporary = sidecar.with_suffix(sidecar.suffix + ".tmp")
        temporary.write_bytes(contents)
        os.replace(temporary, sidecar)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(payload)
    os.replace(temporary, path)


def _write_rejected_gate_verdict(
    verdict_path: Path | str | None, modules: list[str],
) -> None:
    if verdict_path is None:
        return
    _write_gate_verdict(
        Path(verdict_path), passed=False, failed_modules=sorted(modules),
        wedged_modules=[], failing_tests=[], failures=[], shard_status=[])


#: Blocker reason when macOS-parity groups have no Mac that can run them.
MAC_GATE_UNAVAILABLE = "mac_gate_unavailable"


def _mac_gate_blocked(verdict_path, requests, reason: str, *, retryable: bool) -> int:
    """Fail closed when parity groups cannot reach a Mac: no verdict row is
    green, every parity module is wedged by name, and the exit code is the
    infrastructure code (75) so the deploy driver defers instead of passing."""
    modules = sorted({name for request in requests for name in request.modules})
    blockers = [{"shard": request.shard, "modules": list(request.modules),
                 "reason": MAC_GATE_UNAVAILABLE, "detail": reason[:400],
                 "retryable": retryable} for request in requests]
    print(f"test gate blocked: {MAC_GATE_UNAVAILABLE}: {reason}; "
          f"parity modules={','.join(modules)}", file=sys.stderr, flush=True)
    if verdict_path is not None:
        _write_gate_verdict(
            Path(verdict_path), passed=False, failed_modules=[],
            wedged_modules=modules, failing_tests=[], failures=[], shard_status=[],
            infrastructure_blockers=blockers, fly_reconciliation_complete=True)
    return 75


#: Advisory reason when a merge gate skips its Mac groups for a change that is
#: not Apple-native (agentos/proof_stages.apple_native).
MACOS_SKIPPED = "macos_skipped_not_apple_native"


def _macos_unavailable(shards, requests, reason: str, code: str = MAC_GATE_UNAVAILABLE):
    """Owner ruling 2026-11-16: a Mac that cannot run its groups is advisory.
    Drop those modules from this run and record them; Linux shards decide."""
    names = {name for request in requests for name in request.modules}
    print(f"gate: macOS advisory (does not block): {code}: {reason}; "
          f"modules={','.join(sorted(names))}", flush=True)
    return ([[name for name in shard if name not in names] for shard in shards],
            [{"shard": request.shard, "modules": list(request.modules),
              "reason": code, "detail": reason[:400]} for request in requests])


def _execute_module_group(
    modules: tuple[str, ...], *, python: str, shard: int, source: str, bounded_release=False,
    budget_seconds: int | tuple[int, ...] | None = None,
):
    """Execute one local/fallback group with the gate's sealed environment.

    A bounded release group runs the release gate's own worker pool; its
    structured per-check rows return as the verdict's proof results.
    """
    from agentos.runner.fly_gate import ShardVerdict, proof_results

    with tempfile.TemporaryDirectory(prefix="ag-local-") as sandbox:
        state_root = Path(sandbox) / "s"
        shard_tmp = state_root / "t"
        shard_tmp.mkdir(parents=True)
        env = shard_environment(os.environ.copy())
        env["AGENTOS_STATE_ROOT"] = str(state_root)
        env["TMPDIR"] = str(shard_tmp)
        measurement_path = Path(sandbox) / "timing.json"
        result_path = Path(sandbox) / "release-results.json"
        command = ([python, "-B", "-P", str(Path(__file__).resolve()), "--release-worker",
                    "--result-path", str(result_path),
                    *(["--budget-seconds", _budget_text(budget_seconds)] if budget_seconds is not None else []),
                    *modules]
                   if bounded_release else _measurement_command(python, measurement_path, source, modules))
        completed = subprocess.run(
            command,
            cwd=str(ROOT), text=True, capture_output=True, check=False, env=env,
        )
        timing = _read_measurement(measurement_path, modules, source)
        try:
            rows = json.loads(result_path.read_text()) if bounded_release else []
        except (OSError, ValueError):
            rows = []  # Missing results stay missing; the coordinator refuses them.
    output = (completed.stdout or "") + (completed.stderr or "")
    return ShardVerdict(
        shard=shard,
        modules=modules,
        passed=completed.returncode == 0,
        source=source,
        output=output,
        evidence=tuple(_failing_test_ids(output)),
        timing=timing, exit_code=completed.returncode,
        proofs=tuple(proof_results(rows if isinstance(rows, list) else [])),
    )


def _run_offloaded_gate(
    *, config, token: str, shards: list[list[str]], python: str,
    verdict_path: Path | str | None, mac_config=None, hold_path=None, bounded_release=False,
    max_machines: int | None = None, skip_macos: bool = False,
) -> int:
    from agentos.runner import fly_gate
    from agentos.runner.fly_gate import (
        TERMINAL_CLEANUP_RESULTS, FlyCliTransport, LocalExecutionRequest,
        dispatch_plan, macos_advisory, record_machine_in_hold, run_fly_gate,
    )

    receiver = _shard_output_receiver()
    transport = FlyCliTransport(
        app=config.app, region=config.region, token=token,
        pool_size=config.pool_size, sweep_stale_hours=config.sweep_stale_hours,
        output_receiver=receiver)
    if bounded_release:
        create = transport.create
        def create_bounded(dispatch):
            config = dispatch.machine_config
            return create(replace(dispatch, machine_config={**config,
                "init": {**config["init"], "cmd": [*config["init"]["cmd"], "--release-bounded"]}}))
        transport.create = create_bounded
    # Each created Machine id lands in the deploy driver's hold at once, so a
    # gate killed mid-run leaves exact ids for reconciliation.
    on_machine = (None if hold_path is None
                  else lambda machine_id: record_machine_in_hold(hold_path, machine_id))
    remote = None
    assigned = frozenset()
    advisory: list[dict[str, object]] = []

    def execute_local(request: LocalExecutionRequest):
        if remote is not None and request.shard in assigned and request.reason == "macos_parity_module":
            return remote.execute_native_group(request)
        source = (
            "local_macos" if request.reason == "macos_parity_module"
            else "local_fallback")
        return _execute_module_group(request.modules, python=python, shard=request.shard, source=source,
                                     **({"bounded_release": True} if bounded_release else {}))

    with ExitStack() as cleanup:
        if receiver is not None:
            cleanup.enter_context(receiver)
        from tools.mac_gate import MacGateError, RemoteMac, remote_shards
        _, requests = dispatch_plan(config, shards)
        parity = [request for request in requests if request.reason == "macos_parity_module"]
        if parity and skip_macos:
            # A merge gate for a change that is not Apple-native: the Mac
            # groups neither run nor block; the nightly full gate runs them.
            shards, advisory = _macos_unavailable(
                shards, parity, "merge gate for a change that is not Apple-native", MACOS_SKIPPED)
            parity, mac_config = [], None
        if parity and platform.system() != "Darwin" and mac_config is None:
            # A host without a macOS runtime cannot stand in for the Mac:
            # running a parity group here would measure Linux skips as
            # green. Block by name instead (fail closed), unless macOS
            # results are advisory: then skip them and record why.
            if not fly_gate.MACOS_RESULTS_ADVISORY:
                return _mac_gate_blocked(verdict_path, parity, "no Mac gate configuration",
                                         retryable=False)
            shards, advisory = _macos_unavailable(shards, parity, "no Mac gate configuration")
        if mac_config is not None:
            assigned = remote_shards(requests)
            if assigned:
                try:
                    remote = cleanup.enter_context(
                        RemoteMac(mac_config, ROOT, config.candidate).prepared())
                except (MacGateError, OSError, ValueError, subprocess.SubprocessError) as exc:
                    reason = f"Mac gate on {mac_config['host']} unavailable: {exc}"
                    unreached = [request for request in parity if request.shard in assigned]
                    if not fly_gate.MACOS_RESULTS_ADVISORY:
                        return _mac_gate_blocked(verdict_path, unreached, reason, retryable=True)
                    shards, advisory = _macos_unavailable(shards, unreached, reason)
                    assigned = frozenset()
        if not any(shards):
            if verdict_path is not None:
                _write_gate_verdict(Path(verdict_path), passed=True, failed_modules=[],
                    wedged_modules=[], failing_tests=[], failures=[], shard_status=[],
                    fly_reconciliation_complete=True, macos_advisory=advisory)
            print("gate: PASS modules=0 (macOS advisory only)")
            return 0
        result = run_fly_gate(
            config, shards, transport=transport, local_execute=execute_local,
            secret=token, on_machine=on_machine, max_machines=max_machines)
    # Attribution uses the shared conservative rule (_attribute_group_failures):
    # if every failing id in a group resolves to one of its own modules, only
    # those modules are implicated. If any id in the group cannot be
    # attributed, the whole group is implicated -- never invented from an
    # unrelated group's first module, and never silently dropped.
    failed_module_set: set[str] = set()
    test_attribution: dict[str, str] = {}
    resolved_evidence: dict[str, str] = {}
    artifacts = _write_shard_outputs(verdict_path, config.candidate, result.verdicts)
    blocked_groups = {(item["shard"], tuple(item["modules"]))
                      for item in result.infrastructure_blockers}
    advisory += [{"shard": item.shard, "modules": list(item.modules), "reason": "macos_failed",
                  "source": item.source, "failing_tests": list(item.evidence)[:20]}
                 for item in result.verdicts if macos_advisory(item)]
    for item in result.verdicts:
        if item.passed or (item.shard, item.modules) in blocked_groups or macos_advisory(item):
            continue
        implicated, matched = _attribute_group_failures(
            list(item.evidence), list(item.modules))
        failed_module_set.update(implicated)
        group_label = "+".join(sorted(item.modules))
        for row in _failure_evidence(item.output, list(item.modules)):
            resolved_evidence.setdefault(row["test"], row["evidence"])
        for test, module in matched.items():
            test_attribution.setdefault(test, module or group_label)
    failed_modules = sorted(failed_module_set)
    failing_tests = sorted({
        test for item in result.verdicts if not item.passed and not macos_advisory(item)
        for test in item.evidence
    })
    failures = [
        {"module": test_attribution[test],
         "test": test, "evidence": resolved_evidence.get(test, "Fly/local aggregate failure")}
        for test in failing_tests
    ]
    fallback_by_shard = {
        item.shard: item.reason for item in result.fallbacks
    }
    shard_status = [
        {
            "shard": item.shard,
            "modules": list(item.modules),
            "timing": item.timing,
            "group_id": item.group_id, "attempt": item.attempt,
            "output_channel": item.output_channel,
            "output_artifact": artifacts.get(id(item)),
            **({"proofs": list(item.proofs)} if item.proofs else {}),
            "status": (
                ("BLOCKED" if (item.shard, item.modules) in blocked_groups
                 else "PASS" if item.passed else "ADVISORY_FAIL" if macos_advisory(item)
                 else "FAIL") + f":{item.source}"
                + (f":fallback={fallback_by_shard[item.shard]}"
                   if item.shard in fallback_by_shard else "")
            ),
        }
        for item in result.verdicts
    ]
    if verdict_path is not None:
        _write_gate_verdict(
            Path(verdict_path), passed=result.passed,
            failed_modules=failed_modules, wedged_modules=[],
            failing_tests=failing_tests, failures=failures,
            shard_status=shard_status, timing=result.receipt(config.candidate),
            infrastructure_blockers=result.infrastructure_blockers,
            fly_reconciliation_complete=all(item.get("retryable") is True
                for item in result.infrastructure_blockers) and all(
                record.cleanup_result in TERMINAL_CLEANUP_RESULTS
                for record in result.reconciliations), macos_advisory=advisory)
    census = result.census
    if census is None:
        print("gate: fly census unavailable", flush=True)
    else:
        print("gate: fly census running="
              + ",".join(str(row.get("id")) for row in census.get("running") or []) + " swept="
              + ",".join(str(row.get("id")) for row in census.get("swept") or [])
              + f" pool={json.dumps(census.get('pool'), sort_keys=True)}", flush=True)
    for item in result.verdicts:
        print(
            f"shard {item.shard}/{SHARD_COUNT} "
            f"{'PASS' if item.passed else 'ADVISORY_FAIL' if macos_advisory(item) else 'FAIL'} "
            f"source={item.source} "
            f"modules={len(item.modules)}")
        if not item.passed and item.output:
            print(item.output, file=sys.stderr)
    for row in advisory:
        print(f"gate: macOS advisory (does not block): shard {row['shard']} {row['reason']} "
              f"modules={','.join(row['modules'])}", flush=True)
    if result.passed:
        print(
            f"gate: PASS modules={sum(len(s) for s in shards)} "
            f"shards={SHARD_COUNT} fly_offload=true")
        return 0
    print("test gate failed: Fly/local aggregate is red", file=sys.stderr)
    return 75 if result.infrastructure_blockers and not failed_modules else 1


def _shard_output_receiver():
    """A private-network receiver for complete shard output, or None off Fly."""
    address = os.environ.get("FLY_PRIVATE_IP", "").strip()
    if not address:
        return None
    from agentos.runner.fly_gate import ShardOutputReceiver
    return ShardOutputReceiver(address)


def _bounded_output_tail(text: str) -> bytes:
    data = text.encode("utf-8", "replace")
    if len(data) > FLY_SHARD_OUTPUT_MAX_BYTES:
        marker = f"[... {len(data) - FLY_SHARD_OUTPUT_MAX_BYTES} leading output bytes omitted ...]\n".encode()
        data = marker + data[-(FLY_SHARD_OUTPUT_MAX_BYTES - len(marker)):]
    return data


def _write_shard_outputs(verdict_path, candidate: str, verdicts) -> dict[int, str]:
    """Keep every group's output under <evidence>/<candidate>.shards/<shard>.log.

    Returns ``id(verdict) -> path``; the verdict's shard_status rows and the
    failure evidence (parsed from the same output) refer to these files. The directory is cleared first so a
    rerun of the same candidate never shows a stale shard log. Writing is
    best effort: an unwritable evidence root leaves the verdict unchanged.
    """
    if verdict_path is None:
        return {}
    directory = Path(verdict_path).parent / f"{candidate}.shards"
    paths: dict[int, str] = {}
    try:
        directory.mkdir(parents=True, exist_ok=True)
        for stale in directory.glob("*.log"):
            stale.unlink()
        for item in verdicts:
            if not item.output:
                continue
            name = f"{item.shard}.log"
            if (directory / name).exists():
                name = f"{item.shard}.{item.source}.{item.attempt}.log"
            path = directory / name
            path.write_bytes(_bounded_output_tail(item.output))
            paths[id(item)] = str(path.resolve())
    except OSError as exc:
        print(f"gate: shard output artifacts unavailable: {exc}", file=sys.stderr, flush=True)
    return paths


def _upload_shard_output(url: str | None, output: str) -> str:
    """Send the bounded complete output to the coordinator; report the outcome."""
    if not url:
        return "fly worker: shard output upload not requested"
    import urllib.request

    data = _bounded_output_tail(output)
    request = urllib.request.Request(url, data=data, method="PUT", headers={
        "Content-Type": "text/plain; charset=utf-8", "Content-Length": str(len(data))})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=60) as response:
            status = response.status
    except Exception as exc:  # The Machine log remains the fallback channel.
        return f"fly worker: shard output upload failed: {type(exc).__name__}: {exc}"[:400]
    return f"fly worker: shard output uploaded bytes={len(data)} status={status}"


def _first_failure_diagnostic(output: str, modules: list[str]) -> str | None:
    failures = _failure_evidence(output, modules)
    if not failures:
        return None
    text = failures[0]["evidence"]
    marker = "[... first failure excerpt truncated ...]"
    limit = FLY_DIAGNOSTIC_OUTPUT_CHARS
    if len(text) > limit:
        remaining = limit - len(marker) - 2
        head = remaining // 2
        text = text[:head] + "\n" + marker + "\n" + text[-(remaining - head):]
    lines = text.splitlines()
    if len(lines) > FLY_DIAGNOSTIC_OUTPUT_LINES:
        head = FLY_DIAGNOSTIC_OUTPUT_LINES // 2
        lines = lines[:head] + [marker] + lines[-(FLY_DIAGNOSTIC_OUTPUT_LINES - head - 1):]
    return "\n".join(lines)[:limit]


def _budget_text(budget_seconds) -> str:
    """One proof budget, or one per packed proof in order, as the worker reads them."""
    if isinstance(budget_seconds, (tuple, list)):
        return ",".join(str(int(seconds)) for seconds in budget_seconds)
    return str(int(budget_seconds))


def _budgets(text: str, count: int) -> tuple[int, ...] | int:
    """Parse ``_budget_text``: an int for one proof, a tuple for several."""
    values = tuple(int(part) for part in str(text).split(","))
    if len(values) != count or any(seconds < 1 for seconds in values):
        raise SystemExit(f"--budget-seconds names {len(values)} budgets for {count} proofs")
    return values[0] if count == 1 else values


def pack_proofs(names, budgets, machines: int) -> list[list[str]]:
    """Command proofs in at most ``machines`` groups, longest budget first.

    Each group runs on one Machine, its proofs one after another, so the
    groups are balanced by total budget. Input order is kept within a group.
    """
    groups: list[list[str]] = [[] for _ in range(max(1, min(machines, len(names))))]
    totals = [0] * len(groups)
    for name in sorted(names, key=lambda item: (-budgets[item], names.index(item))):
        index = totals.index(min(totals))
        groups[index].append(name)
        totals[index] += budgets[name]
    order = {name: position for position, name in enumerate(names)}
    return [sorted(group, key=order.__getitem__) for group in groups if group]


def run_fly_worker(*, modules: list[str], python: str = sys.executable, bounded_release=False,
                   output_url: str | None = None, budget_seconds: int | tuple[int, ...] | None = None) -> int:
    """Container entrypoint: emit one machine-readable terminal report.

    A budgeted command proof runs within its dispatched budget and reports
    its structured result beside the verdict.
    """
    if not modules:
        report = {
            "schema": FLY_SHARD_REPORT_SCHEMA,
            "passed": False,
            "evidence": ["empty Fly shard"],
        }
        print(FLY_REPORT_PREFIX + json.dumps(report, sort_keys=True), flush=True)
        return 1
    verdict = _execute_module_group(
        tuple(modules), python=python, shard=1, source="fly",
        **({"bounded_release": True} if bounded_release or budget_seconds is not None else {}),
        **({"budget_seconds": budget_seconds} if budget_seconds is not None else {}))
    report = {
        "schema": FLY_SHARD_REPORT_SCHEMA,
        "passed": verdict.passed,
        "evidence": list(verdict.evidence),
        "timing": validate_timing(verdict.timing, modules=modules, source="fly"),
    }
    if budget_seconds is not None:
        report["proofs"] = list(getattr(verdict, "proofs", ()))
    from agentos.runner.fly_gate import serialize_shard_report
    report_lines = serialize_shard_report(report)
    # The complete output goes back over the private network before the
    # report is printed, so the coordinator can read every failure; the log
    # lines below stay bounded.
    upload = _upload_shard_output(output_url, verdict.output)
    # Each transport unit is byte bounded; repeat the lossless sequence after
    # the optional diagnostic tail to tolerate the existing log polling path.
    print("\n".join(report_lines), flush=True)
    if output_url:
        print(upload, flush=True)
    if verdict.output:
        # Later thread dumps or cleanup noise must not erase the first
        # assertion. Test IDs remain lossless in the terminal report.
        diagnostic = (_first_failure_diagnostic(verdict.output, modules)
                      if not verdict.passed else None) or verdict.output
        if len(diagnostic) > FLY_DIAGNOSTIC_OUTPUT_CHARS:
            omitted = len(diagnostic) - FLY_DIAGNOSTIC_OUTPUT_CHARS
            diagnostic = (
                f"[... {omitted} leading diagnostic characters omitted ...]\n"
                + diagnostic[-FLY_DIAGNOSTIC_OUTPUT_CHARS:]
            )
        diagnostic = "\n".join(diagnostic.splitlines()[-FLY_DIAGNOSTIC_OUTPUT_LINES:])
        print(diagnostic)
    print("\n".join(report_lines), flush=True)
    # The measured child retains unittest's exit code (including no-case 5).
    # The Machine wrapper's established contract is boolean: any red shard is 1.
    return 0 if verdict.passed else 1


def run_gate(*, python: str = sys.executable, shard_count: int = SHARD_COUNT,
             timeout: float | None = None, modules: list[str] | None = None,
             partial_gate: bool = False,
             popen=subprocess.Popen, monotonic=time.monotonic,
             cpu_time_reader=_read_process_tree_cpu_seconds,
             kill_tree=_kill_process_tree,
             verdict_path: Path | str | None = None,
             lane_map: tuple[tuple[str, ...], ...] | None = None,
             manifest_path: Path = GATE_MANIFEST,
             fly_config=None, fly_token: str = "", mac_config=None,
             fly_hold_path=None, skip_macos: bool = False) -> int:
    """Run the full proof with watchdog observation and no time deadline.

    Shard children inherit this process's own environment, which main()
    already scrubbed of ambient AGENTOS_* variables (see
    scrub_ambient_agentos_env) before calling here, so this never has to
    filter it again.

    Shard partitioning is manifest-authoritative: unless `lane_map` is
    given explicitly (a direct override for callers/tests that want exact
    control), the lanes come from `load_gate_registry(manifest_path)`,
    which reads and validates tests/gate_manifest.json at call time and
    raises if that file is absent.
    """
    modules = discover_modules() if modules is None else list(modules)
    if not modules:
        print("test gate failed: no test modules discovered", file=sys.stderr)
        if verdict_path is not None:
            _write_gate_verdict(
                Path(verdict_path), passed=False, failed_modules=[],
                wedged_modules=[], failing_tests=[], failures=[],
                shard_status=[])
        return 1
    try:
        registry = None
        resolved_lanes = lane_map
        if resolved_lanes is None:
            registry = load_gate_registry(manifest_path)
            resolved_lanes = registry.canonical_lanes
        if partial_gate:
            if lane_map is not None:
                raise RuntimeError(
                    "partial gate cannot override the canonical lane map")
            missing_files = sorted(
                module for module in modules
                if not (manifest_path.parent / f"{module}.py").is_file())
            if missing_files:
                raise RuntimeError(
                    "partial gate requested missing modules: "
                    + ",".join(missing_files))
            assert registry is not None
            resolved_lanes = partial_lane_map(modules, registry)
        shards = partition_modules(
            modules, SHARD_COUNT, lane_map=resolved_lanes,
            require_calibration=requires_calibration())
        if fly_config is not None:
            # Fly shards are packed by estimated seconds (fly_gate.pack_shards).
            weights = (registry or load_gate_registry(manifest_path)).fly_module_weights
            fly_config = replace(
                fly_config, module_weights=weights,
                native_modules=native_test_modules(manifest_path.parent))
    except (ValueError, RuntimeError) as exc:
        print(f"test gate failed: {exc}", file=sys.stderr)
        _write_rejected_gate_verdict(verdict_path, modules)
        return 1

    _legacy_override_notice(shard_count, timeout)
    if partial_gate:
        print(
            "gate: impacted scope modules=" + ",".join(modules),
            flush=True,
        )
    if fly_config is not None:
        if not fly_token:
            print("test gate failed: Fly offload token is absent", file=sys.stderr)
            _write_rejected_gate_verdict(verdict_path, modules)
            return 1
        return _run_offloaded_gate(
            config=fly_config, token=fly_token, shards=shards, python=python,
            verdict_path=verdict_path, mac_config=mac_config, hold_path=fly_hold_path,
            **({"skip_macos": True} if skip_macos else {}))
    print(
        f"gate: {SHARD_COUNT} shards, no wall-clock deadline "
        f"({_load_diagnostic()})",
        flush=True,
    )

    processes: list[subprocess.Popen] = []
    run_id = uuid.uuid4().hex
    scheduling_waits = []
    output_files = []
    # Deliberately terse names: the sandbox also hosts each shard's TMPDIR
    # (below), and tests bind AF_UNIX sockets under their TMPDIR — macOS
    # caps sun_path at 104 bytes, and the old verbose prefix left NEGATIVE
    # headroom (a 122-char socket path red the containment socket probe in
    # adversarial review, 2026-08-11). "ag-" + /s<N>/t keeps the shard tmp
    # base near 63 chars, ~19 bytes of headroom for test-created nesting.
    state_sandbox = tempfile.TemporaryDirectory(prefix="ag-")
    started = monotonic()
    env = shard_environment(os.environ.copy())
    launch_error: Exception | None = None
    finished_at = started
    watchdog_stop = threading.Event()
    watchdog_thread: threading.Thread | None = None
    wedged: set[int] = set()
    try:
        for index, shard in enumerate(shards):
            # All groups became eligible at started; this is observable local
            # launch-queue wait, nested in the gate's wall time, not worker work.
            scheduling_waits.append(monotonic() - started)
            command = (
                _measurement_command(python,
                    Path(state_sandbox.name) / f"timing-{index}.json", "local", shard)
                if shard
                else [python, "-c", "pass"]
            )
            output_file = tempfile.TemporaryFile(mode="w+b")
            output_files.append(output_file)
            shard_env = env.copy()
            shard_state = Path(state_sandbox.name) / f"s{index}"
            shard_state.mkdir()
            shard_env["AGENTOS_STATE_ROOT"] = str(shard_state)
            # TMPDIR points inside the same sandbox so every tempfile the
            # shard's tests create — unprefixed state roots, git fixture
            # templates — is swept by this driver's finally even when the
            # shard is SIGABRTed (a killed process never runs atexit; the
            # ambient TMPDIR had accumulated 4,985 leaked test state roots
            # and 3,044 fixture templates, 3.7 GB, by 2026-08-11). Name is
            # one letter for AF_UNIX sun_path headroom — see the sandbox
            # prefix comment above.
            shard_tmp = shard_state / "t"
            shard_tmp.mkdir()
            shard_env["TMPDIR"] = str(shard_tmp)
            process = popen(
                command, cwd=str(ROOT),
                stdout=output_file, stderr=subprocess.STDOUT,
                env=shard_env, start_new_session=True,
            )
            processes.append(process)
        watchdog_thread = threading.Thread(
            target=_watch_shards,
            args=(processes, output_files, watchdog_stop),
            kwargs={
                "shards": shards, "wedged": wedged,
                "cpu_time_reader": cpu_time_reader, "kill_tree": kill_tree,
            },
            name="agentos-gate-watchdog",
            daemon=True,
        )
        watchdog_thread.start()
        while any(process.poll() is None for process in processes):
            time.sleep(WATCHDOG_POLL_SECONDS)
        finished_at = monotonic()
    except (OSError, ValueError) as exc:
        launch_error = exc
        finished_at = monotonic()
    finally:
        watchdog_stop.set()
        if watchdog_thread is not None:
            watchdog_thread.join(timeout=2)
        _terminate_and_reap(processes)
        outputs = [_read_output(output_file) for output_file in output_files]
        for output_file in output_files:
            output_file.close()
        measurements = [_read_measurement(
            Path(state_sandbox.name) / f"timing-{index}.json", shard, "local")
            for index, shard in enumerate(shards)]
        state_sandbox.cleanup()

    elapsed = finished_at - started
    returncodes = [process.returncode for process in processes]
    failed = [
        index for index, returncode in enumerate(returncodes)
        if returncode != 0
    ]
    shard_status = []
    for index, shard in enumerate(shards):
        if index >= len(processes):
            status = "NOT_STARTED"
        elif index in wedged:
            status = f"exit={returncodes[index]}(cause=wedged_shard)"
        else:
            status = f"exit={returncodes[index]}"
        shard_status.append({
            "shard": index + 1,
            "modules": list(shard),
            "status": status,
            "timing": measurements[index],
            "group_id": f"{run_id}:local:{index + 1}", "attempt": 1,
            "local_scheduling_wait_seconds": (
                scheduling_waits[index] if index < len(scheduling_waits) else None),
        })

    if (
        launch_error is not None
        or failed
        or len(processes) != SHARD_COUNT
    ):
        statuses = []
        for item in shard_status:
            names = ",".join(item["modules"]) or "(empty)"
            statuses.append(
                f"{item['shard']}:{item['status']}[{names}]")
        print("gate shard status: " + " ".join(statuses), file=sys.stderr)
        for index, output in enumerate(outputs):
            if output and (
                launch_error is not None
                or index in failed
            ):
                print(
                    f"\n=== shard {index + 1}/{SHARD_COUNT} full output ===",
                    file=sys.stderr,
                )
                print(output, end="" if output.endswith("\n") else "\n",
                      file=sys.stderr)
        if launch_error is not None:
            print(f"test gate failed: shard launch/crash error: {launch_error}",
                  file=sys.stderr)
        elif len(processes) != SHARD_COUNT:
            print(
                f"test gate failed: not all {SHARD_COUNT} shards launched",
                file=sys.stderr,
            )
        elif wedged:
            wedge_detail = "; ".join(
                f"shard {index + 1} modules=[{','.join(shards[index])}]"
                for index in sorted(wedged)
            )
            print(
                f"test gate failed: cause=wedged_shard {wedge_detail}",
                file=sys.stderr,
            )
        else:
            print("test gate failed: one or more shards failed", file=sys.stderr)
        if verdict_path is not None:
            failing_tests = []
            failed_modules = set()
            # Same representation _run_offloaded_gate uses: every evidence id
            # from a red group is retained, resolved or not. An id that
            # cannot be placed in any of this shard's modules (an
            # unrecognized fixture-error form, or a validator's own
            # FAIL:/ERROR:-shaped diagnostic prose) is never invented as a
            # second failure of a real test and never silently dropped --
            # it is attributed to the shard's own group label, the same
            # conservative fallback _attribute_group_failures already uses
            # to decide which modules stay implicated.
            test_attribution: dict[str, str] = {}
            resolved_evidence: dict[str, str] = {}
            for index in failed:
                ids = _failing_test_ids(outputs[index])
                implicated, matched = _attribute_group_failures(
                    ids, shards[index])
                group_label = "+".join(sorted(shards[index])) or "(empty)"
                for row in _failure_evidence(outputs[index], shards[index]):
                    resolved_evidence.setdefault(row["test"], row["evidence"])
                for test_id in ids:
                    failing_tests.append(test_id)
                    test_attribution.setdefault(
                        test_id, matched.get(test_id) or group_label)
                failed_modules.update(implicated)
            for index in range(len(processes), len(shards)):
                failed_modules.update(shards[index])
            failing_tests = sorted(set(failing_tests))
            failures = [
                {
                    "module": test_attribution[test],
                    "test": test,
                    "evidence": resolved_evidence.get(
                        test, "unresolved local shard evidence"),
                }
                for test in failing_tests
            ]
            _write_gate_verdict(
                Path(verdict_path), passed=False,
                failed_modules=sorted(failed_modules),
                wedged_modules=sorted({
                    module for index in wedged for module in shards[index]
                }),
                failing_tests=failing_tests,
                failures=failures,
                shard_status=shard_status,
            )
        return 1

    total_tests = 0
    unknown_count = False
    for index, (shard, output) in enumerate(zip(shards, outputs)):
        count = _test_count(output)
        if count == "?":
            unknown_count = True
        else:
            total_tests += int(count)
        print(
            f"shard {index + 1}/{SHARD_COUNT} PASS "
            f"tests={count} modules={len(shard)} "
            f"test_time={_test_duration(output)}"
        )
    aggregate_tests = "?" if unknown_count else str(total_tests)
    print(
        f"gate: PASS tests={aggregate_tests} modules={len(modules)} "
        f"shards={SHARD_COUNT} elapsed={elapsed:.2f}s"
    )
    if verdict_path is not None:
        _write_gate_verdict(
            Path(verdict_path), passed=True, failed_modules=[],
            wedged_modules=[], failing_tests=[], failures=[],
            shard_status=shard_status)
    return 0


def _fly_configuration_blocked(args, reason):
    print("Fly gate deferred: " + reason, file=sys.stderr, flush=True)
    if args.verdict_path is not None:
        _write_gate_verdict(args.verdict_path, passed=False, failed_modules=[],
            wedged_modules=[], failing_tests=[], failures=[], shard_status=[],
            infrastructure_blockers=[{"reason": "fly_configuration_invalid",
                                      "detail": reason, "retryable": True}],
            fly_reconciliation_complete=True)
    return 75


def repair_root_only_bytecode(prefix: Path | None = None, *, euid: int | None = None,
                              platform: str | None = None) -> list[str]:
    """Make root-only compiled bytecode under the interpreter's library readable.

    A root Python run on the core that imports ``agentos`` (an operator's
    ``fly ssh`` inspection) sets the service umask 077, and its children
    write ``__pycache__`` files only root can read. The gate's contained
    verifications then fail as the run user with
    ``Permission denied: .../__pycache__/linecache...pyc`` and every
    candidate parks until root makes the files readable (2026-10-27: four
    candidates). Public library bytecode is not a secret, so a gate that
    runs as root repairs it before any shard runs; the core's gate runs as
    ``agentos`` and cannot, which is why the core image entrypoint repairs
    the files at container start and operators inspect the core as
    ``--user agentos``. Only regular files under the library tree are
    touched; symlinks are skipped.
    """
    if (platform or sys.platform) != "linux" or (os.geteuid() if euid is None else euid) != 0:
        return []
    root = Path(prefix) if prefix is not None else Path(sys.base_prefix) / "lib"
    repaired: list[str] = []
    for library in sorted(root.glob("python3*")):
        if not library.is_dir() or library.is_symlink():
            continue
        for path in library.rglob("*.pyc"):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                mode = stat.S_IMODE(path.lstat().st_mode)
                if mode & 0o004:
                    continue
                os.chmod(path, mode | 0o444)
            except OSError:
                continue
            repaired.append(path.as_posix())
    return repaired


def main(argv: list[str] | None = None) -> int:
    worker_args = sys.argv[1:] if argv is None else argv
    repaired = repair_root_only_bytecode()
    if repaired:
        print(f"gate: made {len(repaired)} root-only bytecode file(s) readable under "
              f"{Path(sys.base_prefix) / 'lib'}", flush=True)
    if worker_args and worker_args[0] == "--release-worker":
        from tools.release_gate import budgeted_check, focused_checks
        worker = argparse.ArgumentParser(prog="test_gate.py --release-worker")
        worker.add_argument("--result-path", type=Path)
        worker.add_argument("--budget-seconds")
        worker.add_argument("checks", nargs="+")
        options = worker.parse_args(worker_args[1:])
        # A budgeted proof keeps exactly the budget its dispatch carried.
        # Proofs packed on one Machine run one after another, each isolated
        # with its own budget, home, temporary and state folders.
        if options.budget_seconds is not None:
            budgets = _budgets(options.budget_seconds, len(options.checks))
            budgets = budgets if isinstance(budgets, tuple) else (budgets,)
            rows = [budgeted_check([name], seconds) for name, seconds in zip(options.checks, budgets)]
        else:
            rows = focused_checks(options.checks)
        if options.result_path is not None:
            options.result_path.write_text(json.dumps(rows, sort_keys=True, default=str))
        print(json.dumps(rows, sort_keys=True), flush=True)
        for row in rows:
            if row["exit_code"] != 0:
                for name in row["checks"]:
                    print("FAIL: " + name, flush=True)
        return 0 if rows and all(row["exit_code"] == 0 for row in rows) else 1
    if worker_args and worker_args[0] == "--measure-worker":
        return measured_unittest(worker_args[1], worker_args[2], worker_args[3:])
    if worker_args and worker_args[0] == "--mac-worker":
        from tools.mac_gate import worker
        return worker(worker_args[1:], sys.modules[__name__])
    if worker_args and worker_args[0] == "--collection-inventory":
        modules = worker_args[1:] or discover_modules()
        print(json.dumps(collection_inventory(modules), indent=2))
        return 0
    fly_identity = {key: os.environ.get(key) for key in (
        "AGENTOS_CANDIDATE_COMMIT", "AGENTOS_CANDIDATE_TREE")}
    fly_output_url = os.environ.get(FLY_OUTPUT_URL_VAR) or None
    scrub_ambient_agentos_env()
    # Never let an ambient transport credential reach local test children.
    # Keep one private in-process copy in case exact-candidate offload is armed.
    supplied_fly_token = os.environ.pop("FLY_API_TOKEN", "")
    parser = argparse.ArgumentParser()
    parser.add_argument("--shards", type=int, default=SHARD_COUNT)
    parser.add_argument("--verdict-path", type=Path)
    parser.add_argument("--fly-candidate")
    parser.add_argument("--fly-image")
    parser.add_argument("--fly-app")
    parser.add_argument("--fly-region")
    parser.add_argument("--fly-allow-local-fallback", action="store_true")
    parser.add_argument("--fly-pool-size", type=int, default=0)
    parser.add_argument("--fly-sweep-stale-hours", type=int, default=24)
    parser.add_argument("--fly-hold-path", type=Path)
    parser.add_argument("--mac-config", type=Path,
                        default=Path.home() / ".config/agentos/mac-gate.json")
    parser.add_argument("--gate-module", action="append")
    parser.add_argument("--release-check", action="append")
    parser.add_argument("--fly-required", action="store_true")
    parser.add_argument("--release-bounded", action="store_true")
    parser.add_argument("--release-budget")
    parser.add_argument("--fly-worker", action="store_true")
    parser.add_argument("--fly-shard", type=int)
    parser.add_argument("--fly-modules", nargs="+")
    parser.add_argument("--skip-macos", action="store_true",
                        help="merge gate for a change that is not Apple-native: Mac groups neither run nor block")
    args = parser.parse_args(argv)
    if args.fly_worker:
        os.environ.update({k: v for k, v in fly_identity.items() if v})
        return run_fly_worker(modules=args.fly_modules or [], output_url=fly_output_url,
                              **({"bounded_release": True} if args.release_bounded else {}),
                              **({"budget_seconds": _budgets(args.release_budget, len(args.fly_modules or []))}
                                 if args.release_budget is not None else {}))
    fly_values = (
        args.fly_candidate, args.fly_image, args.fly_app, args.fly_region)
    fly_config = None
    fly_token = ""
    if any(fly_values):
        if not all(fly_values):
            return _fly_configuration_blocked(args, "all Fly offload options must be supplied together")
        from agentos.runner.fly_gate import FlyGateConfig
        try:
            fly_config = FlyGateConfig(
                candidate=args.fly_candidate, image=args.fly_image,
                app=args.fly_app, region=args.fly_region,
                allow_local_fallback=args.fly_allow_local_fallback,
                pool_size=args.fly_pool_size,
                sweep_stale_hours=args.fly_sweep_stale_hours,
                tree=timing_identity([], "local")["tree"],
                manifest_digest=timing_identity([], "local")["manifest_digest"])
        except ValueError as exc:
            if not args.fly_allow_local_fallback:
                return _fly_configuration_blocked(args, str(exc))
            print(f"fly offload disabled ({exc}); running the local gate",
                  flush=True)
            fly_config = None
        # Remove before any local child environment is assembled.  The token
        # belongs solely to FlyCliTransport's private process environment.
        fly_token = supplied_fly_token
        if fly_config is not None and not fly_token:
            if not args.fly_allow_local_fallback:
                return _fly_configuration_blocked(args, "token unavailable")
            print("fly offload disabled (token unavailable); running the local gate", flush=True)
            fly_config = None
    mac_config = None
    if args.fly_required and (fly_config is None or fly_config.allow_local_fallback):
        return _fly_configuration_blocked(args, "whole native modules require Fly without local fallback")
    if args.release_check:
        from agentos.test_impact import disposable_command_proofs
        from agentos.verification_preflight import landing_hazard_modules
        checks = args.release_check
        registered = disposable_command_proofs(ROOT)
        hazards = landing_hazard_modules(str(ROOT))
        if (fly_config is None or fly_config.allow_local_fallback or args.gate_module
                or any(name not in registered
                    and name.split(".")[0] not in hazards for name in checks)):
            return _fly_configuration_blocked(args, "native release checks require exact Fly transport without local fallback")
        from tools.mac_gate import load_config
        from tools.release_gate import POOL_WORKERS, item_budget
        # Registered command proofs, each with its own item budget, packed on
        # at most the local pool's worker count of Machines and run there one
        # after another: one Machine per proof spent about 22 s of image pull
        # and boot on each of 73 proofs (2026-11-26).
        proofs = [name for name in checks if name in registered]
        batched = [name for name in checks if name not in registered]
        budgets = {name: item_budget([name]) for name in proofs}
        fly_config = replace(fly_config, proof_budgets=budgets)
        mac_config = load_config(args.mac_config)
        return _run_offloaded_gate(config=fly_config, token=fly_token,
            shards=[*([batched] if batched else []), *pack_proofs(proofs, budgets, POOL_WORKERS)],
            python=sys.executable, verdict_path=args.verdict_path, hold_path=args.fly_hold_path,
            mac_config=mac_config, bounded_release=True, max_machines=POOL_WORKERS,
            **({"skip_macos": True} if args.skip_macos else {}))
    if fly_config is not None:
        from tools.mac_gate import load_config
        mac_config = load_config(args.mac_config)
    return run_gate(
        shard_count=args.shards, timeout=None,
        modules=args.gate_module,
        partial_gate=args.gate_module is not None,
        verdict_path=args.verdict_path, fly_config=fly_config,
        fly_token=fly_token, mac_config=mac_config,
        fly_hold_path=args.fly_hold_path,
        **({"skip_macos": True} if args.skip_macos else {}))


if __name__ == "__main__":
    raise SystemExit(main())
