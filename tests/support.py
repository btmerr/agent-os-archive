"""Shared immutable fixtures for integration tests."""

import atexit
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
from unittest import mock

_REPOSITORY_FIXTURES = {}

#: Audit packages sign with ssh-keygen. A Fly worker image without
#: openssh-client (before fe63c53f is rolled out) cannot run these tests; the
#: release gate and core images carry it, so they still run before any merge.
requires_ssh_keygen = unittest.skipUnless(
    shutil.which("ssh-keygen"), "ssh-keygen is not installed on this host")


def use_fly_verification_boundary(test):
    """Opt disposable Fly fixtures into their real Machine boundary."""
    if sys.platform == "linux":
        test.assertTrue(Path("/.fly/api").exists(),
                        "integration requires a disposable Fly Machine")
        test.enterContext(mock.patch.dict(os.environ, {
            "AGENTOS_VERIFICATION_CONTAINMENT": "machine-cell",
        }))

# Sentinel: the default deadline is computed lazily per call via
# load_scaled, so a loaded host stretches it while a quiet one keeps
# fast failure. The old None default turned every candidate defect that
# left a condition permanently false into an ETERNAL hang: Track B.1's
# verification wedged three times (42-160 min each) inside an unbounded
# wait_until whose DRAFT_READY never came because the candidate itself
# had regressed the flow (stack-dump proof, 2026-08-11). A wall bound
# this generous only fires when the condition is truly unreachable —
# that is a test failure that must NAME itself, not a hang.
_DEFAULT_DEADLINE = object()
# Compatibility alias for Event.wait callers: None means block until set,
# with an outer watchdog owning termination. It must stay a value
# Event.wait accepts — replacing it with the wait_until sentinel object
# broke every `entered.wait(WAIT_TIMEOUT_SECONDS)` call site (gate red on
# f810ec8, test_engine_mixer). The sentinel is wait_until-internal only.
WAIT_TIMEOUT_SECONDS = None


def live_thread_stacks(*, limit_frames=6):
    """Format current stacks of every live thread for hang diagnostics."""
    frames = sys._current_frames()
    details = []
    for thread in threading.enumerate():
        frame = frames.get(thread.ident)
        stack = (
            "".join(traceback.format_stack(frame)[-limit_frames:])
            if frame else "  <no stack>\n")
        details.append(
            f"  {thread.name} ident={thread.ident} daemon={thread.daemon}\n"
            f"{stack}")
    return "live threads:\n" + "\n".join(details)


def format_wait_evidence(evidence):
    """Render caller-supplied process or state evidence for a hang diagnostic."""
    if evidence is None:
        return ""
    if callable(evidence):
        try:
            evidence = evidence()
        except Exception as exc:
            return f"evidence callable raised {type(exc).__name__}: {exc}"
    if isinstance(evidence, str):
        return evidence
    try:
        return json.dumps(evidence, default=str, sort_keys=True)
    except TypeError:
        return str(evidence)


def wait_until(predicate, *, timeout=_DEFAULT_DEADLINE, interval=0.01,
               describe=None, evidence=None):
    """Poll ``predicate`` until it returns a truthy value, then return it.

    Condition-driven with a generous load-scaled backstop: a starved
    runner that is merely slow cannot lose a race against the clock (the
    default is minutes, scaled up under host load), but a condition that
    can NEVER become true raises a named AssertionError instead of
    hanging the suite forever. The assertion names the missing signal
    (via ``describe``), appends caller-supplied process or state evidence,
    and includes live thread stacks. Callers may pass an explicit tighter
    timeout when the duration itself is under test, or ``timeout=None``
    only when an outer mechanism guarantees termination.
    """
    if timeout is _DEFAULT_DEADLINE:
        timeout = load_scaled(300.0)
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if deadline is not None and time.monotonic() >= deadline:
            if describe:
                message = describe() if callable(describe) else str(describe)
            else:
                message = (
                    "condition not met in time (wait_until default backstop: "
                    "the condition is unreachable, not slow)")
            parts = [message]
            extra = format_wait_evidence(evidence)
            if extra:
                parts.append("evidence: " + extra)
            parts.append(live_thread_stacks())
            raise AssertionError("\n".join(parts))
        time.sleep(interval)


def load_scaled(base_seconds, *, ceiling_factor=10.0):
    """A wall bound that breathes with host load.

    Every hard-coded deadline that redded the deploy gate on 2026-08-10
    failed the same way: correct on a quiet box, wrong under gate load
    (ten shards + mission verification sharing the machine). A bound
    exists only to backstop a genuinely stuck process, so scale it by the
    1-minute load average per core — quiet box keeps the tight bound and
    fast failures, loaded box gets proportional patience, and the ceiling
    keeps a runaway loadavg from disabling the backstop entirely.
    """
    try:
        per_core = os.getloadavg()[0] / max(1, os.cpu_count() or 1)
    except OSError:
        per_core = 0.0
    return base_seconds * min(ceiling_factor, max(1.0, per_core * 4.0))


def adopt_mission(graph, service, mission_id, state="APPROVED"):
    """Give a bare Mission node the projection row + reducer authority that
    the mandatory-revision workflow contract (PR #655) requires before any
    ``_observe``/``_launch_engine`` call can compute a cursor for it."""
    from agentos.ids import utc_now
    with graph.lock, graph.operational() as conn:
        conn.execute(
            "INSERT INTO missions VALUES(?,?,?,?,?,?,?)",
            (mission_id, state, None, None, None, None, utc_now()))
    service.reducer.adopt(mission_id, state)


def install_thread_leak_check(test, *, join_seconds=5.0):
    """Fail ``test`` loudly if it leaks a background thread.

    Call at the TOP of setUp, before anything that can start a thread.
    Cleanups run after tearDown in reverse order, so registering first
    means the check runs last — after the test's own teardown has stopped
    its workers. Any thread born during the test that survives a bounded
    (load-scaled) join fails the test by NAME with that thread's current
    stack, instead of parking in the process to wedge a later test in the
    same gate shard (the 2026-08-10 shard-5 deadlock class).
    """
    baseline = set(threading.enumerate())

    def check():
        deadline = time.monotonic() + load_scaled(join_seconds)
        while True:
            leaked = [thread for thread in threading.enumerate()
                      if thread not in baseline and thread.is_alive()]
            if not leaked:
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        frames = sys._current_frames()
        details = []
        for thread in leaked:
            frame = frames.get(thread.ident)
            stack = "".join(traceback.format_stack(frame)[-4:]) if frame else ""
            details.append(
                f"  {thread.name} (daemon={thread.daemon})\n{stack}")
        test.fail(
            "test leaked background threads that outlived a bounded join "
            "— stop them in tearDown, or a later test in this gate shard "
            "inherits them:\n" + "\n".join(details))

    test.addCleanup(check)


def git(cwd, *args):
    return subprocess.run(
        ["/usr/bin/git", *args], cwd=cwd, capture_output=True, text=True,
        check=True, env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
                         "HOME": str(cwd),
                         # Nested /usr/bin/git shims must keep the harness's
                         # toolchain selection inside the verification sandbox.
                         **({"DEVELOPER_DIR": os.environ["DEVELOPER_DIR"]}
                            if os.environ.get("DEVELOPER_DIR") else {})},
    ).stdout.strip()


#: The canonical verification command of the ``green_test`` fixture.
GREEN_TEST_COMMAND = "python3 -B -m unittest discover -s tests"


def copy_repository_fixture(destination: Path, *, green_test: bool = False,
                            origin: bool = False) -> None:
    """Copy an immutable real-Git repository, retaining per-test isolation."""
    key = (green_test, origin)
    if key not in _REPOSITORY_FIXTURES:
        fixture = Path(tempfile.mkdtemp(prefix="agentos-git-fixture-"))
        atexit.register(shutil.rmtree, fixture, ignore_errors=True)
        git(fixture, "init", "-b", "main")
        (fixture / "README.md").write_text("hi\n")
        if green_test:
            tests = fixture / "tests"
            tests.mkdir()
            (tests / "test_green.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n"
                " def test_green(self): self.assertTrue(True)\n")
            # No `make`: the Linux gate image does not install it.
            (fixture / "AGENTS.md").write_text(
                "Canonical verification command: "
                f"`{GREEN_TEST_COMMAND}`\n")
        git(fixture, "add", "-A")
        git(fixture, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "init")
        if origin:
            git(fixture, "remote", "add", "origin",
                "https://github.com/t/t.git")
        _REPOSITORY_FIXTURES[key] = fixture
    _clone_or_copytree(_REPOSITORY_FIXTURES[key], destination)


def _clone_or_copytree(template: Path, destination: Path) -> None:
    """Materialize ``template`` at ``destination``.

    ``cp -c`` is an APFS metadata-only clonefile: near-free versus a
    byte-for-byte shutil.copytree repeated ~180 times per gate cycle.
    Falls back to copytree unchanged on any filesystem that rejects
    clonefile (non-APFS, cross-volume).
    """
    try:
        subprocess.run(
            ["/bin/cp", "-c", "-R", str(template), str(destination)],
            capture_output=True, check=True)
    except (subprocess.CalledProcessError, OSError):
        shutil.copytree(template, destination)


#: Shared fixture matrix for agentos.static_facts's three advisory files --
#: the simulator-proof manifest, the slopcheck baselines, and the gate
#: registry/manifest -- so tests/test_verification_preflight.py and
#: tests/test_spec_gate.py exercise verification_preflight and spec_gate
#: against the byte-identical repository state each `write_*_fixture` below
#: produces, instead of each hand-rolling its own near-clone setUp.
PROOF_MANIFEST_PATH = "docs/design/ios-proof/current/manifest.json"
SLOPCHECK_BASELINES_PATH = "tools/slopcheck_baselines.json"
GATE_REGISTRY_PATH = "tools/test_gate.py"
GATE_MANIFEST_PATH = "tests/gate_manifest.json"

#: The proof manifest fixture's pinned source, one of them provenance-bound
#: to the fixture capture below (same shape used across both consumers'
#: pre-existing proof-digest/ios-pins unit tests).
PROOF_MANIFEST_FIXTURE = {
    "source_files": ["agentos/server.py",
                     "apps/ios/AgentOS/App/RootTabView.swift"],
    "source_digest": "0" * 64,
    "captures": [{
        "file": "iphone-work.png",
        "source_commit": "a" * 40,
        "source_files": ["apps/ios/AgentOS/App/RootTabView.swift"],
    }],
}

#: The slopcheck baselines fixture's one tracked hotspot.
SLOPCHECK_BASELINES_FIXTURE = {
    "update_rule": "shrink-and-record, never grow",
    "ceilings": {
        "hotspots": {
            "agentos/service.py": {
                "loc": 100, "high_cc_functions": 1, "high_cc_mass": 10.0,
            },
        },
        "near_clone_lines": 50,
    },
}

#: The gate registry/manifest fixture's registered modules.
GATE_REGISTRY_MODULES = ["test_alpha", "test_beta"]


def write_proof_manifest_fixture(repo: Path, state: str = "present") -> None:
    """Write PROOF_MANIFEST_PATH at `repo` in `state`.

    `state` is "absent" (no file), "corrupt" (unparseable JSON), or
    "present" (PROOF_MANIFEST_FIXTURE).
    """
    path = repo / PROOF_MANIFEST_PATH
    if state == "absent":
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken" if state == "corrupt"
                    else json.dumps(PROOF_MANIFEST_FIXTURE))


def write_slopcheck_baselines_fixture(repo: Path, state: str = "present") -> None:
    """Write SLOPCHECK_BASELINES_PATH at `repo` in `state`.

    `state` is "absent", "corrupt", or "present"
    (SLOPCHECK_BASELINES_FIXTURE).
    """
    path = repo / SLOPCHECK_BASELINES_PATH
    if state == "absent":
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken" if state == "corrupt"
                    else json.dumps(SLOPCHECK_BASELINES_FIXTURE))


def write_gate_registry_fixture(
    repo: Path, state: str = "present", *, via: str = "both",
) -> None:
    """Write the gate registry/manifest at `repo` in `state`.

    `state` is "absent", "corrupt", or "present" (GATE_REGISTRY_MODULES,
    registered flat -- both the manifest's canonical_lanes and the
    registry's CANONICAL_LANES literal accept a flat list of modules or a
    nested list of lanes). `via` selects which file(s) carry the "present"/
    "corrupt" content: "registry" (tools/test_gate.py only), "manifest"
    (tests/gate_manifest.json only), or "both" (byte-consistent, the real
    repository's steady state).
    """
    if state == "absent":
        return
    if via in ("registry", "both"):
        registry_path = repo / GATE_REGISTRY_PATH
        registry_path.parent.mkdir(parents=True, exist_ok=True)
        registry_path.write_text(
            "CANONICAL_LANES = (\n" if state == "corrupt"
            else f"CANONICAL_LANES = {GATE_REGISTRY_MODULES!r}\n")
    if via in ("manifest", "both"):
        manifest_path = repo / GATE_MANIFEST_PATH
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            "{broken" if state == "corrupt"
            else json.dumps({"canonical_lanes": [GATE_REGISTRY_MODULES],
                             "hermetic_modules": []}))


class RepositoryFixtureCloneTest(unittest.TestCase):
    """cp -c clone vs. shutil.copytree must be byte-identical, with fallback."""

    def _walk(self, root):
        return {
            str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob("*") if path.is_file()
        }

    def test_clone_matches_copytree_byte_for_byte(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_repository_fixture(root / "cloned", green_test=True,
                                    origin=True)
            template = _REPOSITORY_FIXTURES[(True, True)]
            shutil.copytree(template, root / "copied")

            cloned_files = self._walk(root / "cloned")
            copied_files = self._walk(root / "copied")
            self.assertEqual(set(cloned_files), set(copied_files))
            for relpath, data in copied_files.items():
                self.assertEqual(cloned_files[relpath], data, relpath)

    def test_clone_produces_a_working_git_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            copy_repository_fixture(repo)
            self.assertEqual(git(repo, "status", "--porcelain"), "")
            self.assertIn("init", git(repo, "log", "--oneline"))
            (repo / "README.md").write_text("hi\nchanged\n")
            git(repo, "add", "-A")
            git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "second")
            self.assertEqual(
                len(git(repo, "log", "--oneline").splitlines()), 2)

    def test_cp_failure_falls_back_to_copytree(self):
        copy_repository_fixture(
            Path(tempfile.mkdtemp(prefix="agentos-fixture-warm-")))
        template = _REPOSITORY_FIXTURES[(False, False)]
        failures = (
            OSError("no clonefile here"),
            subprocess.CalledProcessError(1, ["/bin/cp", "-c", "-R"]),
        )
        for error in failures:
            with self.subTest(error=type(error).__name__):
                with tempfile.TemporaryDirectory() as tmp:
                    destination = Path(tmp) / "fallback"
                    with mock.patch.object(subprocess, "run",
                                           side_effect=error):
                        _clone_or_copytree(template, destination)
                    self.assertEqual(
                        self._walk(destination), self._walk(template))
