"""The OS-enforced write sandbox for the claude/grok executors.

Two layers of proof: pure unit assertions on the generated SBPL text and the
wrapper argv, an adapter-declaration check, and — where the host actually has
sandbox-exec — an integration test that runs a real subprocess under the real
profile and observes allowed-inside / denied-outside behavior at the OS level.
"""

import ast
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos.runner import linux_sandbox, sandbox
from agentos.runner.adapter import RunContext, apply_write_sandbox
from agentos.runner.claude import ClaudeAdapter
from agentos.runner.codex import CodexAdapter
from agentos.runner.grok import GrokAdapter
from agentos.runner.hermes import HermesAdapter
from agentos.runner.opencode import OpenCodeAdapter
from tests.native_case import refuse_sqlite_graph
from tests.test_linux_sandbox import linked_worktree


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


# Each probe of the shared .git exits with its own code when the write lands.
SHARED_GIT_PROBE = (
    'echo ok > "$1/inside" || exit 5; '
    'if echo "[core] hooksPath = /x" >> "$2/config" 2>/dev/null; then exit 7; fi; '
    'if echo hook > "$2/hooks/pre-commit" 2>/dev/null; then exit 8; fi; '
    'if echo lock > "$2/config.lock" 2>/dev/null; then exit 9; fi')


class BuildProfileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.worktree = root / "worktree"
        self.run_dir = root / "run"
        self.worktree.mkdir()
        self.run_dir.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_contains_resolved_worktree_and_run_dir(self):
        profile = sandbox.build_profile(
            worktree=self.worktree, run_dir=self.run_dir, network=False,
        )
        self.assertIn("(allow default)", profile)
        self.assertIn("(deny file-write*)", profile)
        self.assertIn(f'(subpath "{self.worktree.resolve().as_posix()}")', profile)
        self.assertIn(f'(subpath "{self.run_dir.resolve().as_posix()}")', profile)

    def test_temp_roots_are_writable(self):
        profile = sandbox.build_profile(
            worktree=self.worktree, run_dir=self.run_dir, network=False,
        )
        self.assertIn('(subpath "/private/tmp")', profile)
        self.assertIn('(subpath "/private/var/folders")', profile)

    def test_run_scratch_is_writable_without_granting_the_live_state_root(self):
        live = Path(pwd.getpwuid(os.getuid()).pw_dir) / f"agentos-disposable-live-state-{os.getpid()}"
        worktree = live / "worktrees/project/run-id"
        run_dir = live / "runs/run-id"
        profile = sandbox.build_profile(
            worktree=worktree, run_dir=run_dir, network=False,
        )
        self.assertIn("(deny file-write*)", profile)
        roots = [Path(path) for path in re.findall(r'\(subpath "([^"]+)"\)', profile)]
        self.assertIn(run_dir.resolve(), roots)
        self.assertTrue(any(
            (run_dir / "state-root/graph.sqlite3").resolve().is_relative_to(root)
            for root in roots))
        for protected in (live, live / "graph.sqlite3", live / "runs/other-run"):
            with self.subTest(path=protected):
                self.assertFalse(any(protected.resolve().is_relative_to(root) for root in roots))

    def test_only_null_special_device_is_writable(self):
        profile = sandbox.build_profile(
            worktree=self.worktree, run_dir=self.run_dir, network=False,
        )
        self.assertIn('(allow file-write* (literal "/dev/null"))', profile)
        self.assertNotIn('(subpath "/dev")', profile)
        self.assertNotIn(f'(subpath "{Path.home().as_posix()}")', profile)

    def test_tmpdir_and_extra_writable_included(self):
        extra = self.run_dir.parent / "extra"
        extra.mkdir()
        tmpdir = self.run_dir.parent / "mytmp"
        tmpdir.mkdir()
        profile = sandbox.build_profile(
            worktree=self.worktree, run_dir=self.run_dir, network=False,
            tmpdir=tmpdir, extra_writable=(extra,),
        )
        self.assertIn(f'(subpath "{tmpdir.resolve().as_posix()}")', profile)
        self.assertIn(f'(subpath "{extra.resolve().as_posix()}")', profile)

    def test_network_deny_present_when_off(self):
        profile = sandbox.build_profile(
            worktree=self.worktree, run_dir=self.run_dir, network=False,
        )
        self.assertNotIn("(deny network*)", profile)

    def test_network_deny_absent_when_on(self):
        profile = sandbox.build_profile(
            worktree=self.worktree, run_dir=self.run_dir, network=True,
        )
        self.assertNotIn("(deny network*)", profile)

    def test_egress_cell_keeps_only_loopback_sockets(self):
        profile = sandbox.build_profile(
            worktree=self.worktree, run_dir=self.run_dir, network=False,
            egress_contained=True,
        )
        lines = profile.splitlines()
        self.assertIn("(deny network*)", lines)
        for rule in ('(allow network-bind (local ip "localhost:*"))',
                     '(allow network-inbound (local ip "localhost:*"))',
                     '(allow network-outbound (remote ip "localhost:*"))'):
            self.assertIn(rule, lines)
        run_dir = self.run_dir.resolve().as_posix()
        self.assertIn(f'(allow network-bind (local unix-socket (subpath "{run_dir}")))', lines)
        self.assertIn(f'(allow network-outbound (remote unix-socket (subpath "{run_dir}")))', lines)

    def test_a_linked_worktree_denies_its_shared_git_after_every_allow(self):
        root = self.run_dir.parent.resolve()
        main, worktree, shared = linked_worktree(root)
        deny = f'(deny file-write* (subpath "{shared.as_posix()}"))'
        for egress_contained in (False, True):
            with self.subTest(egress_contained=egress_contained):
                # The fixture root as TMPDIR and the main checkout as an extra
                # root both cover the shared .git; the deny must still win.
                profile = sandbox.build_profile(
                    worktree=worktree, run_dir=self.run_dir, network=False, tmpdir=root,
                    extra_writable=(main,), egress_contained=egress_contained)
                lines = profile.splitlines()
                self.assertEqual(lines.count(deny), 1, profile)
                allow = lines.index("(allow file-write*")
                close = lines.index(")", allow)
                self.assertIn(f'    (subpath "{root.as_posix()}")', lines[allow:close])
                self.assertIn(f'    (subpath "{main.resolve().as_posix()}")', lines[allow:close])
                self.assertGreater(lines.index(deny), close)
                self.assertFalse(any(line.startswith("(allow file-write*")
                                     for line in lines[lines.index(deny):]))
        # Denied before allowed, so the allow rules win under Seatbelt's
        # last-match-wins evaluation.
        self.assertLess(lines.index("(deny network*)"),
                        lines.index('(allow network-outbound (remote ip "localhost:*"))'))
        # Never a remote host or address: Seatbelt cannot express one.
        self.assertNotIn("mDNSResponder", profile)
        self.assertNotRegex(profile, r'remote ip "[^l*]')


class WrapArgvTest(unittest.TestCase):
    def test_shape(self):
        wrapped = sandbox.wrap_argv(
            ["/bin/echo", "hi"], profile_path="/runs/x/sandbox.sbpl",
        )
        self.assertEqual(
            wrapped,
            ["/usr/bin/sandbox-exec", "-f", "/runs/x/sandbox.sbpl",
             "/bin/echo", "hi"],
        )

    def test_original_argv_preserved_after_flags(self):
        original = ["/usr/bin/claude", "-p", "--verbose"]
        wrapped = sandbox.wrap_argv(original, profile_path="/p.sbpl")
        self.assertEqual(wrapped[:3], ["/usr/bin/sandbox-exec", "-f", "/p.sbpl"])
        self.assertEqual(wrapped[3:], original)


PRINT_ENVIRONMENT = [sys.executable, "-c",
                     "import json,os;print(json.dumps(dict(os.environ)))"]
POISONED = ("GIT_DIR", "PYTHONPATH", "PYTHONSTARTUP", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES")
REAL_GIT = shutil.which("git", path=sandbox.LAUNCH_PATH)
GIT_MARKERS = ("fsmonitor", "pre-commit", "clean")
# git status, git add and git commit, each of which config could hook.
GIT_COMMANDS = ('"$0" status --porcelain >/dev/null && "$0" -C "$PWD" add -A'
                ' && "$0" commit -q -m fixture')


def host_git_environment(root):
    return {**{name: value for name, value in os.environ.items()
               if not name.startswith("GIT_")}, "HOME": (root / "home").as_posix(),
            "PATH": sandbox.LAUNCH_PATH}  # The unguarded fixture/control must use host git.


def git_fixture(root, name):
    """A nested repository whose fsmonitor, pre-commit hook and clean filter
    (selected by .gitattributes) each append to their own marker file."""
    repository, markers = root / "worktree" / name, root / f"markers-{name}"
    markers.mkdir(parents=True)
    scripts = {kind: markers / f"{kind}.sh" for kind in GIT_MARKERS}
    for kind, path in scripts.items():
        tail = "exec cat" if kind == "clean" else "exit 1" if kind == "fsmonitor" else "exit 0"
        path.write_text(f'#!/bin/sh\necho ran >> "{markers / kind}"\n{tail}\n')
        path.chmod(0o755)
    environment = host_git_environment(root)
    subprocess.run([REAL_GIT, "init", "-q", str(repository)], env=environment, check=True)
    for key, value in (("user.name", "Fixture"), ("user.email", "fixture@example.invalid"),
                       ("filter.agentos.marker.clean", str(scripts["clean"])),
                       ("core.fsmonitor", str(scripts["fsmonitor"]))):
        subprocess.run([REAL_GIT, "-C", str(repository), "config", key, value],
                       env=environment, check=True)
    hook = repository / ".git/hooks/pre-commit"
    hook.write_text(f'#!/bin/sh\nexec "{scripts["pre-commit"]}"\n')
    hook.chmod(0o755)
    (repository / ".gitattributes").write_text("*.txt filter=agentos.marker\n")
    (repository / "file.txt").write_text("content\n")
    return repository, markers


def ran_markers(markers):
    return [kind for kind in GIT_MARKERS if (markers / kind).exists()]


def committed(repository, root):
    return subprocess.run(
        [REAL_GIT, "-c", "core.fsmonitor=false", "-C", str(repository), "rev-parse", "HEAD"],
        env=host_git_environment(root), capture_output=True, check=False).returncode == 0


def shell_tool_environment(argv):
    """The environment a codex shell tool receives from the set overrides."""
    prefix = "shell_environment_policy.set"
    literal = next(arg for arg in argv if arg.startswith(prefix + "="))
    environment = dict(tomllib.loads("set = " + literal[len(prefix) + 1:])["set"])
    for arg in argv:
        if arg.startswith(prefix + "."):
            key, _, value = arg[len(prefix) + 1:].partition("=")
            environment[key] = json.loads(value)
    return environment


class CleanerTest(unittest.TestCase):
    """The launch cleaner, run for real through pass-through wrappers.

    Each case builds the launch with ``apply_write_sandbox`` on one branch
    (Seatbelt, bubblewrap, already contained), swaps the real wrapper for a
    script that only skips to the wrapped command, and runs it under a
    poisoned environment.
    """

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.worktree, self.run_dir = self.root / "worktree", self.root / "run"
        self.worktree.mkdir()
        self.run_dir.mkdir()
        # A poisoned PATH entry shadows `true`; a poisoned PYTHONPATH carries
        # a sitecustomize that would leave a marker in any Python that loads it.
        self.poison = self.root / "poison"
        self.poison.mkdir()
        self.marker = self.root / "sitecustomize-ran"
        (self.poison / "sitecustomize.py").write_text(
            f"open({self.marker.as_posix()!r}, 'a').write('ran')\n", encoding="utf-8")
        self.script("true", "raise SystemExit(42)")
        self.environment = {
            **os.environ,
            "HOME": (self.root / "home").as_posix(),
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "CLAUDE_CODE_OAUTH_TOKEN": "synthetic-oauth-token",
            "GIT_DIR": (self.root / "elsewhere/.git").as_posix(),
            "PYTHONPATH": self.poison.as_posix(),
            "PYTHONSTARTUP": (self.poison / "sitecustomize.py").as_posix(),
            "LD_PRELOAD": (self.poison / "preload.so").as_posix(),
            # Inserted libraries must load or dyld stops every Python before
            # the cleaner runs; libSystem is already in every process.
            "DYLD_INSERT_LIBRARIES": "/usr/lib/libSystem.B.dylib",
            "PATH": f"{self.poison.as_posix()}:{os.environ.get('PATH', '')}",
            # Each launch writes its git guard here, inside the fixture.
            "TMPDIR": self.root.as_posix(),
        }

    def script(self, name, body):
        path = self.poison / name
        path.write_text(f"#!{sys.executable} -I\nimport os, sys\n{body}\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def launch(self, capability, command, **overrides):
        adapter = SimpleNamespace(engine_id="claude", egress_hosts=("api.anthropic.com:443",),
                                  sandbox_extra_writable=())
        context = RunContext(worktree=self.worktree, run_dir=self.run_dir,
                             prompt_path=self.run_dir / "prompt", **overrides)
        seatbelt = self.script("sandbox-exec", "os.execv(sys.argv[3], sys.argv[3:])")
        with mock.patch.object(sandbox, "host_write_sandbox_capability",
                               return_value=sandbox.HostWriteSandboxCapability(
                                   capability, True, "fail-closed")), \
                mock.patch.object(sandbox, "SANDBOX_EXEC", seatbelt.as_posix()):
            return apply_write_sandbox(list(command), adapter=adapter, context=context)

    def run_launch(self, argv, cwd=None, environment=None):
        if argv[0] == linux_sandbox.BWRAP:
            bwrap = self.script("bwrap", "rest = sys.argv[sys.argv.index('--') + 1:]\n"
                                         "os.execv(rest[0], rest)")
            argv = [bwrap.as_posix(), *argv[1:]]
        return subprocess.run(argv, env=environment or self.environment, capture_output=True,
                              text=True, timeout=60, check=False, cwd=cwd)

    def prepare_hermes(self, capability, body, *, worktree=None):
        adapter = HermesAdapter(executable=self.script("hermes", body))
        context = RunContext(worktree=worktree or self.worktree, run_dir=self.run_dir,
                             prompt_path=self.run_dir / "prompt")
        context.prompt_path.write_text("fixture prompt")
        seatbelt = self.script("sandbox-exec", "os.execv(sys.argv[3], sys.argv[3:])")
        with mock.patch.object(sandbox, "host_write_sandbox_capability",
                               return_value=sandbox.HostWriteSandboxCapability(
                                   capability, True, "fail-closed")), \
                mock.patch.object(sandbox, "SANDBOX_EXEC", str(seatbelt)), \
                mock.patch.dict(os.environ, self.environment, clear=True):
            return adapter.prepare_run(context)

    def test_hermes_launches_through_the_cleaner(self):
        for capability in ("Seatbelt", "bubblewrap"):
            with self.subTest(capability=capability):
                prepared = self.prepare_hermes(capability,
                    "import json\nassert sys.argv[1:] == ['--oneshot', 'fixture prompt']\n"
                    "print(json.dumps(dict(os.environ)))")
                start = 3 if capability == "Seatbelt" else prepared.argv.index("--") + 1
                self.assertEqual(prepared.argv[start:start + 5], tuple(sandbox.cleaner_argv()))
                result = self.run_launch(prepared.argv, environment=dict(prepared.environment))
                self.assertEqual(result.returncode, 0, result.stderr)
                seen = json.loads(result.stdout)
                for name in POISONED:
                    self.assertNotIn(name, seen)
                self.assert_guarded_path(seen["PATH"])
                self.assertNotIn(str(self.poison), seen["PATH"])
                self.assertEqual(seen["AGENTOS_STATE_ROOT"], str(self.run_dir / "state-root"))
                self.assertFalse(self.marker.exists())

    @unittest.skipUnless(REAL_GIT, "requires git on the launch PATH")
    def test_hermes_repository_config_runs_no_command(self):
        for capability in ("Seatbelt", "bubblewrap"):
            with self.subTest(capability=capability):
                repository, markers = git_fixture(self.root, f"hermes-{capability}")
                prepared = self.prepare_hermes(capability,
                    f"os.execv('/bin/sh', ['/bin/sh', '-c', {GIT_COMMANDS!r}, 'git'])")
                result = self.run_launch(prepared.argv, cwd=repository,
                                         environment=dict(prepared.environment))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(ran_markers(markers), [])
                self.assertTrue(committed(repository, self.root))

    def test_hermes_linked_worktree_protects_shared_git(self):
        _, worktree, shared = linked_worktree(self.root)
        extra = (Path.home() / ".hermes").resolve().as_posix()
        for capability in ("Seatbelt", "bubblewrap"):
            with self.subTest(capability=capability):
                prepared = self.prepare_hermes(capability, "pass", worktree=worktree)
                if capability == "Seatbelt":
                    profile = (self.run_dir / "sandbox.sbpl").read_text()
                    deny = f'(deny file-write* (subpath "{shared.as_posix()}"))'
                    self.assertEqual(profile.count(deny), 1)
                    allow_end = profile.index("\n)", profile.rindex("(allow file-write*")) + 2
                    self.assertGreater(profile.index(deny), allow_end)
                    self.assertNotIn("(allow", profile[profile.index(deny):])
                    self.assertIn(f'(subpath "{extra}")', profile)
                else:
                    argv = prepared.argv[:prepared.argv.index("--")]
                    protected = argv.index(str(shared)) - 1
                    self.assertEqual(argv[protected:protected + 3],
                                     ("--ro-bind", str(shared), str(shared)))
                    self.assertGreater(protected, max(i for i, arg in enumerate(argv)
                                                     if arg in ("--bind", "--bind-try")))
                    extras = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--bind-try"]
                    self.assertEqual(extras, [extra])
                result = self.run_launch(prepared.argv, environment=dict(prepared.environment))
                self.assertEqual(result.returncode, 0, result.stderr)

    def assert_guarded_path(self, path):
        guard, _, rest = path.partition(":")
        self.assertEqual(rest, sandbox.LAUNCH_PATH)
        self.assertEqual(Path(guard).parent, self.root)
        self.assertEqual((Path(guard) / "git").read_text(), sandbox.git_guard_program())

    def test_every_branch_launches_through_the_cleaner(self):
        # Control: without the cleaner the poison reaches a Python command.
        control = self.run_launch(PRINT_ENVIRONMENT)
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertEqual(json.loads(control.stdout)["PYTHONPATH"], self.poison.as_posix())
        self.assertTrue(self.marker.exists())
        self.marker.unlink()

        cleaner = sandbox.cleaner_argv()
        for branch, capability, overrides in (
                ("Seatbelt", "Seatbelt", {}), ("bubblewrap", "bubblewrap", {}),
                ("contained", "bubblewrap", {"inherited_write_containment": True})):
            with self.subTest(branch=branch):
                argv = self.launch(capability, PRINT_ENVIRONMENT, **overrides)
                # Directly inside the wrapper, or first when already contained.
                start = (3 if branch == "Seatbelt" else
                         argv.index("--") + 1 if branch == "bubblewrap" else 0)
                self.assertEqual(argv[start:], [*cleaner, *PRINT_ENVIRONMENT])
                result = self.run_launch(argv)
                self.assertEqual(result.returncode, 0, result.stderr)
                seen = json.loads(result.stdout)
                for name in POISONED:
                    self.assertNotIn(name, seen)
                self.assert_guarded_path(seen["PATH"])
                for name in ("HOME", "HTTPS_PROXY", "CLAUDE_CODE_OAUTH_TOKEN"):
                    self.assertEqual(seen[name], self.environment[name])
                self.assertFalse(self.marker.exists())

    def test_every_poisoned_prefix_is_dropped(self):
        self.environment.update({"GIT_CONFIG_GLOBAL": "/x", "PYTHONHOME": "/x",
                                 "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.pager",
                                 "GIT_CONFIG_VALUE_0": "/x",
                                 "LD_LIBRARY_PATH": "/x", "DYLD_LIBRARY_PATH": "/x",
                                 "GITHUB_TOKEN": "kept", "MY_GIT_DIR": "kept"})
        result = self.run_launch([*sandbox.cleaner_argv(), *PRINT_ENVIRONMENT])
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = json.loads(result.stdout)
        # Only the fixed git config survives under a poisoned prefix.
        self.assertEqual({name: seen[name] for name in seen
                          if name.startswith(sandbox.POISONED_PREFIXES)},
                         sandbox.git_config_environment())
        self.assertEqual(sandbox.git_config_environment(), {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "false",
            "GIT_CONFIG_KEY_1": "core.hooksPath", "GIT_CONFIG_VALUE_1": "/dev/null"})
        self.assertEqual((seen["GITHUB_TOKEN"], seen["MY_GIT_DIR"]), ("kept", "kept"))

    def test_a_bare_command_resolves_on_the_launch_path(self):
        self.assertEqual(subprocess.run([self.poison / "true"], check=False).returncode, 42)
        result = self.run_launch([*sandbox.cleaner_argv(), "true"])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_cleaner_is_isolated_and_self_contained(self):
        argv = sandbox.cleaner_argv()
        self.assertEqual(argv[:4], [sys.executable, "-I", "-B", "-c"])
        self.assertEqual(len(argv), 5)
        self.assertEqual(sandbox.cleaner_argv(), argv)
        imports = [alias.name for node in ast.walk(ast.parse(argv[4]))
                   if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names]
        self.assertEqual(imports, ["os", "sys"])
        self.assertIn(repr(sandbox.LAUNCH_PATH), argv[4])
        self.assertIn(repr(sandbox.git_guard_program()), argv[4])
        self.assertIn("os.execvpe(", argv[4])
        self.assertEqual(sandbox.POISONED_PREFIXES, ("GIT_", "PYTHON", "LD_", "DYLD_"))
        self.assertTrue(sandbox.git_guard_program().startswith(f"#!{sys.executable} -IB\n"))

    @unittest.skipUnless(REAL_GIT, "requires git on the launch PATH")
    def test_repository_config_runs_no_command_in_any_branch(self):
        # Control: outside the launch every configured command runs.
        repository, markers = git_fixture(self.root, "control")
        control = subprocess.run(["/bin/sh", "-c", GIT_COMMANDS, "git"], cwd=repository,
                                 env=host_git_environment(self.root), capture_output=True,
                                 text=True, timeout=60, check=False)
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertEqual(ran_markers(markers), list(GIT_MARKERS))
        for branch, capability, overrides in (
                ("Seatbelt", "Seatbelt", {}), ("bubblewrap", "bubblewrap", {}),
                ("contained", "bubblewrap", {"inherited_write_containment": True})):
            with self.subTest(branch=branch):
                repository, markers = git_fixture(self.root, branch)
                argv = self.launch(capability, ["/bin/sh", "-c", GIT_COMMANDS, "git"],
                                   **overrides)
                result = self.run_launch(argv, cwd=repository)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(ran_markers(markers), [])
                self.assertTrue(committed(repository, self.root))

    @unittest.skipUnless(REAL_GIT, "requires git on the launch PATH")
    def test_git_by_absolute_path_runs_no_fsmonitor_or_hook(self):
        repository, markers = git_fixture(self.root, "absolute")
        argv = self.launch("bubblewrap", ["/bin/sh", "-c", GIT_COMMANDS, REAL_GIT])
        result = self.run_launch(argv, cwd=repository)
        self.assertEqual(result.returncode, 0, result.stderr)
        # Only the guard on PATH turns filters off; the fixed config covers the rest.
        self.assertNotIn("fsmonitor", ran_markers(markers))
        self.assertNotIn("pre-commit", ran_markers(markers))
        self.assertTrue(committed(repository, self.root))


@unittest.skipUnless(REAL_GIT, "requires git on the launch PATH")
class GitGuardTest(unittest.TestCase):
    """The guard Codex runs reach git through, and its refusal."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        (self.root / "worktree").mkdir()

    def run_git(self, repository, environment, command=GIT_COMMANDS):
        return subprocess.run(["/bin/sh", "-c", command, "git"], cwd=repository,
                              env=environment, capture_output=True, text=True,
                              timeout=60, check=False)

    def test_codex_process_and_shell_tools_reach_git_through_the_guard(self):
        from agentos.runner.codex import SAFE_TOOL_PATH
        adapter = CodexAdapter(executable=Path("/tmp/fake/codex"))
        guard = (self.run_dir / "git-guard").as_posix()
        for mode, session in (("fresh", {}), ("resumed", {
                "session_id": "session-00001111",
                "codex_session_home": self.root / "prior" / "codex-home"})):
            with self.subTest(mode=mode):
                prepared = adapter.prepare_run(RunContext(
                    worktree=self.root / "worktree", run_dir=self.run_dir,
                    prompt_path=self.run_dir / "prompt", execution_mode=mode, **session))
                self.assertEqual(prepared.setup_artifacts[-1], "git-guard")
                self.assertIn(
                    "shell_environment_policy.set="
                    f'{{PATH="{SAFE_TOOL_PATH}",PYTHONDONTWRITEBYTECODE="1"}}',
                    prepared.argv)
                for source, environment in (
                        ("process", dict(prepared.environment)),
                        ("shell", shell_tool_environment(prepared.argv))):
                    with self.subTest(source=source):
                        self.assertEqual(environment["PATH"], f"{guard}:{SAFE_TOOL_PATH}")
                        self.assertEqual({key: value for key, value in environment.items()
                                          if key.startswith("GIT_")},
                                         sandbox.git_config_environment())
                        repository, markers = git_fixture(self.root, f"{mode}-{source}")
                        result = self.run_git(repository, environment)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(ran_markers(markers), [])
                        self.assertTrue(committed(repository, self.root))

    def test_a_config_the_guard_cannot_list_runs_nothing(self):
        guard = sandbox.write_git_guard(self.root / "guard")
        repository, markers = git_fixture(self.root, "unlistable")
        with (repository / ".git/config").open("a") as config:
            config.write('[filter "broken\n')
        result = self.run_git(repository, {
            "PATH": f"{guard}:{sandbox.LAUNCH_PATH}", "HOME": (self.root / "home").as_posix()},
            command='"$0" add -A')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("agentos git guard: cannot list the repository config", result.stderr)
        self.assertIn("bad config", result.stderr)
        self.assertEqual(ran_markers(markers), [])


class AdapterDeclarationTest(unittest.TestCase):
    def test_claude_and_grok_declare_sandbox(self):
        self.assertTrue(getattr(ClaudeAdapter, "needs_write_sandbox", False))
        self.assertTrue(getattr(GrokAdapter, "needs_write_sandbox", False))

    def test_codex_does_not_declare_a_host_sandbox(self):
        self.assertFalse(getattr(CodexAdapter, "needs_write_sandbox", False))

    def test_hermes_declares_sandbox_and_only_its_home(self):
        self.assertTrue(HermesAdapter.needs_write_sandbox)
        self.assertEqual(HermesAdapter.sandbox_extra_writable, (Path.home() / ".hermes",))

    def test_every_cell_engine_declares_its_api_hosts(self):
        from agentos.runner import egress
        from agentos.runner.kimi import KimiAdapter
        from agentos.runner.muse import MuseAdapter
        for adapter in (ClaudeAdapter, CodexAdapter, GrokAdapter, KimiAdapter,
                        MuseAdapter, OpenCodeAdapter):
            with self.subTest(engine=adapter.engine_id):
                hosts = adapter.egress_hosts
                self.assertTrue(hosts)
                self.assertEqual(list(hosts), [egress.normalize_target(h) for h in hosts])
                self.assertFalse(any(egress.is_loopback_target(h) for h in hosts))
        self.assertEqual(getattr(HermesAdapter, "egress_hosts", ()), ())

    def test_opencode_declares_sandbox_and_housekeeping_only(self):
        self.assertTrue(OpenCodeAdapter.needs_write_sandbox)
        paths = {path.as_posix() for path in OpenCodeAdapter.sandbox_extra_writable}
        self.assertIn((Path.home() / ".local/share/opencode").as_posix(), paths)
        self.assertIn((Path.home() / ".cache/opencode").as_posix(), paths)
        self.assertNotIn(
            (Path.home() / ".local/state/agent-os-v1").as_posix(), paths)


class CodexLinkedWorktreeTest(unittest.TestCase):
    """Codex's own sandbox, and the cell's Seatbelt profile, for a linked worktree."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.main, self.worktree, self.shared = linked_worktree(self.root)
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.adapter = CodexAdapter(executable=Path("/tmp/fake/codex"))

    def context(self, **overrides):
        return RunContext(worktree=self.worktree, run_dir=self.run_dir,
                          prompt_path=self.run_dir / "prompt", execution_mode="fresh",
                          **overrides)

    def test_workspace_write_grants_no_root_containing_the_shared_git(self):
        argv = list(self.adapter.prepare_run(self.context()).argv)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "workspace-write")
        self.assertEqual(argv.count("--sandbox"), 1)
        # Codex writes its working directory (the worktree) and each --add-dir.
        roots = [self.worktree, *(Path(argv[i + 1]) for i, item in enumerate(argv)
                                  if item == "--add-dir")]
        self.assertEqual(roots[1:], [self.run_dir])
        for root in roots:
            with self.subTest(root=root):
                self.assertFalse(self.shared.is_relative_to(root.resolve()))
        self.assertFalse(any("writable_roots" in item for item in argv))

    def test_the_egress_cell_profile_denies_the_shared_git(self):
        from agentos.runner import egress
        with mock.patch.object(sandbox, "host_write_sandbox_capability",
                               return_value=sandbox.HostWriteSandboxCapability(
                                   "Seatbelt", True, "fail-closed")), \
                mock.patch.object(sandbox, "SANDBOX_EXEC", sys.executable):
            argv = self.adapter.prepare_run(
                self.context(egress=egress.EgressPolicy("scoped"))).argv
        self.assertEqual(argv[:3], (sys.executable, "-f", str(self.run_dir / "sandbox.sbpl")))
        profile = (self.run_dir / "sandbox.sbpl").read_text().splitlines()
        self.assertIn("(deny network*)", profile)
        self.assertIn(f'(deny file-write* (subpath "{self.shared.as_posix()}"))', profile)


@unittest.skipUnless(
    sys.platform == "darwin" and os.path.exists(sandbox.SANDBOX_EXEC),
    "requires macOS sandbox-exec",
)
class SandboxExecLinkedWorktreeTest(unittest.TestCase):
    """A real linked worktree under the real profile, inside a temp root.

    The fixture lives under the macOS temp roots the profile allows, so only
    the shared .git deny stands between the engine and its config and hooks.
    """

    def setUp(self):
        probe = subprocess.run(
            [sandbox.SANDBOX_EXEC, "-p", "(version 1)(allow default)",
             "/usr/bin/true"], capture_output=True, text=True,
        )
        if probe.returncode == 71 and "sandbox_apply: Operation not permitted" in probe.stderr:
            self.skipTest("outer sandbox forbids nested sandbox-exec")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.main, self.worktree, self.shared = linked_worktree(self.root)
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()

    def test_shared_git_writes_leave_no_file_while_worktree_writes_land(self):
        config = (self.shared / "config").read_bytes()
        for egress_contained in (False, True):
            with self.subTest(egress_contained=egress_contained):
                profile = self.run_dir / f"sandbox-{egress_contained}.sbpl"
                profile.write_text(sandbox.build_profile(
                    worktree=self.worktree, run_dir=self.run_dir, network=False,
                    tmpdir=self.root, egress_contained=egress_contained), encoding="utf-8")
                (self.worktree / "inside").unlink(missing_ok=True)
                result = subprocess.run(sandbox.wrap_argv(
                    ["/bin/sh", "-c", SHARED_GIT_PROBE, "sh", str(self.worktree),
                     str(self.shared)], profile_path=profile),
                    capture_output=True, text=True, timeout=60, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((self.worktree / "inside").read_text(), "ok\n")
                self.assertEqual((self.shared / "config").read_bytes(), config)
                for name in ("hooks/pre-commit", "config.lock"):
                    self.assertFalse(os.path.lexists(self.shared / name), name)


@unittest.skipUnless(
    sys.platform == "darwin" and os.path.exists(sandbox.SANDBOX_EXEC),
    "requires macOS sandbox-exec",
)
class SandboxExecIntegrationTest(unittest.TestCase):
    """Actually exercise /usr/bin/sandbox-exec around a real subprocess."""

    def setUp(self):
        probe = subprocess.run(
            [sandbox.SANDBOX_EXEC, "-p", "(version 1)(allow default)",
             "/usr/bin/true"], capture_output=True, text=True,
        )
        if probe.returncode == 71 and "sandbox_apply: Operation not permitted" in probe.stderr:
            self.skipTest("outer sandbox forbids nested sandbox-exec")
        # Root the workspace outside $TMPDIR: the macOS temp roots
        # (/private/var/folders) are blanket-writable in the profile, so a
        # tempdir there would make even the "outside" target legitimately
        # writable and prove nothing. Landing clones themselves live in /tmp;
        # use a private, automatically removed fixture under the OS user's
        # home in that case. A scrubbed HOME can also point into /tmp.
        parent = Path.cwd().resolve()
        temporary_roots = (Path('/private/var/folders'), Path('/private/tmp'))
        if any(parent.is_relative_to(path) for path in temporary_roots):
            parent = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        self.assertFalse(any(parent.is_relative_to(path) for path in temporary_roots),
                         'no directory outside the profile temp allowances is available')
        self.tmp = tempfile.TemporaryDirectory(prefix='.agentos-sandbox-proof-', dir=parent)
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.worktree = root / "worktree"
        self.run_dir = root / "run"
        self.outside = root / "outside"
        self.worktree.mkdir()
        self.run_dir.mkdir()
        self.outside.mkdir()
        self.profile = self.run_dir / "sandbox.sbpl"
        self.profile.write_text(
            sandbox.build_profile(
                worktree=self.worktree, run_dir=self.run_dir, network=False,
            ),
            encoding="utf-8",
        )

    def _touch(self, target: Path) -> subprocess.CompletedProcess:
        argv = sandbox.wrap_argv(
            ["/usr/bin/touch", target.as_posix()], profile_path=self.profile,
        )
        return subprocess.run(argv, capture_output=True, text=True)

    def _create_scratch(self, target: Path) -> subprocess.CompletedProcess:
        # Import and call the real helper inside the enforced subprocess.
        # All target paths belong to this disposable fixture.
        script = (
            "from agentos.paths import ensure_state_root, StatePermissionsError\n"
            "try:\n"
            "    root = ensure_state_root()\n"
            "    (root / 'scratch.json').write_text('{}')\n"
            "except PermissionError:\n"
            "    raise SystemExit(73)\n"
            "except StatePermissionsError as error:\n"
            "    if isinstance(error.__cause__, PermissionError):\n"
            "        raise SystemExit(73)\n"
            "    raise\n"
        )
        argv = sandbox.wrap_argv(
            [sys.executable, "-B", "-c", script], profile_path=self.profile,
        )
        return subprocess.run(
            argv, cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "AGENTOS_STATE_ROOT": str(target)},
            capture_output=True, text=True, timeout=15,
        )

    def test_write_inside_worktree_succeeds(self):
        target = self.worktree / "made.txt"
        result = self._touch(target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(target.exists())

    def test_write_inside_run_dir_succeeds(self):
        target = self.run_dir / "made.txt"
        result = self._touch(target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(target.exists())

    def test_write_inside_scratch_state_root_succeeds(self):
        scratch = self.run_dir / "state-root"
        self.assertFalse(scratch.exists())
        result = self._create_scratch(scratch)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((scratch / "scratch.json").read_text(), "{}")
        self.assertEqual(scratch.stat().st_mode & 0o777, 0o700)

    def test_scratch_write_succeeds_while_live_state_standin_is_denied(self):
        scratch = self.run_dir / "state-root"
        live = self.outside / "live-state"
        live.mkdir()
        sentinel = live / "existing.json"
        sentinel.write_text("preserve")
        allowed = self._create_scratch(scratch)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        other_run = self.run_dir.parent / "other-run"
        other_run.mkdir()
        for protected in (live, live / "missing", other_run / "state-root"):
            with self.subTest(path=protected):
                denied = self._create_scratch(protected)
                self.assertEqual(denied.returncode, 73, denied.stderr)
                self.assertFalse((protected / "scratch.json").exists())
        self.assertFalse((live / "missing").exists())
        self.assertFalse((other_run / "state-root").exists())
        self.assertEqual(sentinel.read_text(), "preserve")

    def test_write_outside_is_denied(self):
        target = self.outside / "escaped.txt"
        result = self._touch(target)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(target.exists())

    def test_subprocess_can_use_dev_null(self):
        argv = sandbox.wrap_argv(
            ["/bin/sh", "-c",
             "/usr/bin/true </dev/null >/dev/null 2>&1 & wait"],
            profile_path=self.profile,
        )
        result = subprocess.run(argv, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_write_under_home_is_denied(self):
        target = Path(pwd.getpwuid(os.getuid()).pw_dir) / f"agentos-sandbox-probe-{os.getpid()}.txt"
        self.addCleanup(target.unlink, missing_ok=True)
        self.assertFalse(target.exists())
        result = self._touch(target)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(target.exists())

    def test_read_outside_still_works(self):
        secret = self.outside / "config"
        secret.write_text("token", encoding="utf-8")
        argv = sandbox.wrap_argv(
            ["/bin/cat", secret.as_posix()], profile_path=self.profile,
        )
        result = subprocess.run(argv, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "token")


if __name__ == "__main__":
    unittest.main()
