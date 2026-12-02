"""Engine launches that reach the Linux sandbox (``runner/linux_sandbox.py``).

Hermetic on every host: the host capability is mocked to report bubblewrap,
and each case reads the argv or the refusal the caller produces. The macOS
branches keep their own tests (``test_adapters``, ``test_sandbox``).
"""

import contextlib
import fcntl
import getpass
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos.runner import egress, executor, linux_sandbox as ls, remote, sandbox
from agentos.runner.adapter import AdapterError, RunContext, apply_write_sandbox
from agentos.runner.remote import RemoteError, RemoteHost
from tests.test_linux_sandbox import drill_kernel

BUBBLEWRAP = sandbox.HostWriteSandboxCapability("bubblewrap", True, "fail-closed")
SEATBELT = sandbox.HostWriteSandboxCapability("Seatbelt", True, "fail-closed")
HEAD = "c" * 40
#: The fixture launcher: an ordinary non-root user whose passwd entry,
#: ``getpwuid(os.getuid())``, names that same uid. Its payload runs as it.
#: This process's own uid, or a stand-in when the tests themselves run as root.
LAUNCHER_UID = os.getuid() or 4242


def _pairs(argv, flag):
    return [tuple(argv[i + 1:i + 3]) for i, item in enumerate(argv) if item == flag]


def launcher_entry(uid):
    return SimpleNamespace(pw_uid=uid, pw_gid=uid, pw_name="launcher")


@contextlib.contextmanager
def passing_drill(root, worktree, *, commands=None, uid=LAUNCHER_UID, passwd=launcher_entry,
                  **kernel):
    """A Linux local launch whose qualification passes at its process
    boundaries, for any test that reaches the local bubblewrap adapter.

    The worktree is a checkout at ``HEAD``. This process is an ordinary
    launcher ``uid`` whose passwd entry (``passwd``, called with that uid,
    or an error to raise) names it. The drill's parent, the host ``/tmp``
    its secret hides in and ``/proc`` are disposable directories under
    ``root``. Every drill subprocess meets ``drill_kernel`` (``kernel``
    breaks one probe), and no nftables rule may load."""
    git, root = Path(worktree) / ".git", Path(root)
    git.mkdir(exist_ok=True)
    (git / "HEAD").write_text(HEAD + "\n")
    for name in ("drill-parent", "host-tmp", "proc"):
        (root / name).mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        for target in (
                mock.patch.object(sys, "platform", "linux"),
                mock.patch.object(ls, "SELF_TEST_PARENT", str(root / "drill-parent")),
                mock.patch.object(ls, "LOCAL_SECRET_PARENT", str(root / "host-tmp")),
                mock.patch.object(ls, "_PROC", str(root / "proc")),
                mock.patch.object(ls, "_nft", side_effect=AssertionError("a local drill loads no rule")),
                mock.patch.object(ls.os, "getuid", return_value=uid),
                mock.patch.object(ls.pwd, "getpwuid", side_effect=passwd),
                mock.patch.object(ls.subprocess, "run",
                                  side_effect=drill_kernel(commands=commands, **kernel))):
            stack.enter_context(target)
        yield


class LinuxCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.worktree, self.run_dir = self.root / "worktree", self.root / "run"
        self.worktree.mkdir()
        self.run_dir.mkdir()

    def capability(self, value=BUBBLEWRAP):
        patch = mock.patch.object(sandbox, "host_write_sandbox_capability", return_value=value)
        patch.start()
        self.addCleanup(patch.stop)

    def passing_drill(self, **settings):
        return passing_drill(self.root, self.worktree, **settings)


class WriteSandboxRoutingTest(LinuxCase):
    def adapter(self):
        return SimpleNamespace(engine_id="claude", egress_hosts=("api.anthropic.com:443",),
                               sandbox_extra_writable=(self.root / "state",))

    def context(self, **overrides):
        return RunContext(worktree=self.worktree, run_dir=self.run_dir,
                          prompt_path=self.run_dir / "prompt", **overrides)

    def test_bubblewrap_gets_the_same_write_roots(self):
        self.capability()
        with self.passing_drill():
            argv = apply_write_sandbox(["/usr/local/bin/claude", "-p"], adapter=self.adapter(),
                                       context=self.context(), extra_writable=(self.root / "extra",))
        self.assertEqual(argv[:4], [ls.BWRAP, "--ro-bind", "/", "/"])
        self.assertEqual(_pairs(argv, "--bind"), [(str(self.worktree),) * 2, (str(self.run_dir),) * 2])
        self.assertEqual(_pairs(argv, "--bind-try"), [(str(self.root / "state"),) * 2,
                                                      (str(self.root / "extra"),) * 2])
        # The drill's retained record is the only path the payload may not rewrite.
        self.assertEqual(_pairs(argv, "--ro-bind-try"),
                         [(str(self.run_dir / ls.QUALIFICATION_RECORD),) * 2])
        # The cleaner runs directly inside the cell, ahead of the engine.
        self.assertEqual(argv[argv.index("--") + 1:],
                         [*sandbox.cleaner_argv(), "/usr/local/bin/claude", "-p"])
        # No Seatbelt profile and no sandbox-exec on the Linux branch.
        self.assertFalse((self.run_dir / "sandbox.sbpl").exists())
        self.assertNotIn(sandbox.SANDBOX_EXEC, argv)

    def test_local_egress_cell_is_refused_not_weakened(self):
        self.capability()
        with self.assertRaises(AdapterError) as caught:
            apply_write_sandbox(["claude"], adapter=self.adapter(),
                                context=self.context(egress=egress.EgressPolicy("scoped")))
        self.assertEqual(caught.exception.code, "run.sandbox_unavailable")
        self.assertIn("dedicated run identity", caught.exception.detail)
        self.assertFalse((self.run_dir / egress.MANIFEST_NAME).exists())

    def test_unavailable_linux_host_still_fails_closed(self):
        self.capability(sandbox.HostWriteSandboxCapability(
            "unavailable", False, "fail-closed", "bubblewrap missing: /usr/bin/bwrap"))
        with self.assertRaises(AdapterError) as caught:
            apply_write_sandbox(["claude"], adapter=self.adapter(), context=self.context())
        self.assertEqual(caught.exception.code, "run.sandbox_unavailable")

    def test_inherited_containment_is_unchanged(self):
        self.capability()
        argv = apply_write_sandbox(["claude"], adapter=self.adapter(),
                                   context=self.context(inherited_write_containment=True))
        # An already-contained launch gains only the cleaner.
        self.assertEqual(argv, [*sandbox.cleaner_argv(), "claude"])


class LocalPlacementDrillTest(LinuxCase):
    """The local adapter launch qualifies its own cell before its payload."""

    def setUp(self):
        super().setUp()
        self.capability()
        self.events = []
        build = ls.contained_argv
        # The payload's argv is built only after qualification; record when.
        patch = mock.patch.object(ls, "contained_argv", side_effect=lambda argv, **roots: (
            self.events.append(("payload", argv)), build(argv, **roots))[1])
        patch.start()
        self.addCleanup(patch.stop)

    def test_an_unreadable_head_refuses_after_the_cell_and_egress_probes(self):
        commands = []
        with self.passing_drill(commands=commands):
            (self.worktree / ".git" / "HEAD").write_text("ref: refs/heads/unborn\n")
            with self.assertRaises(AdapterError) as caught:
                apply_write_sandbox(["engine"], adapter=SimpleNamespace(
                    engine_id="claude", sandbox_extra_writable=()), context=_context(self))
        self.assertTrue(caught.exception.detail.startswith(
            "placement_drill_failed:replay: the run's head is unavailable"), caught.exception.detail)
        self.assertEqual([kind for kind, _ in commands], ["cell", "egress"])
        self.assertEqual(self.events, [])

    def test_probes_run_as_the_payload_in_its_cell_shape_and_never_reenter(self):
        qualify = ls.qualify_local_launch
        adapter = SimpleNamespace(engine_id="claude", sandbox_extra_writable=(self.root / "state",))
        with mock.patch.object(ls, "qualify_local_launch", side_effect=qualify) as spy, \
                self.passing_drill(commands=self.events):
            argv = apply_write_sandbox(["engine", "--run"], adapter=adapter, context=_context(self),
                                       extra_writable=(self.root / "extra",))
        spy.assert_called_once()
        self.assertEqual([kind for kind, _ in self.events], ["cell", "egress", "payload"])
        for _, command in self.events[:2]:
            # No identity transition: each probe, like the payload, starts as
            # this user, with the payload's flags and engine state roots.
            self.assertEqual(_shape(command), _shape(argv))
            self.assertNotIn(ls.SETPRIV, command)
            self.assertNotIn("engine", command)
            self.assertNotIn(sandbox.cleaner_argv()[-1], command)
        self.assertEqual(argv[argv.index("--") + 1:], [*sandbox.cleaner_argv(), "engine", "--run"])
        record = json.loads((self.run_dir / ls.QUALIFICATION_RECORD).read_text())
        self.assertEqual(record["run_uid"], LAUNCHER_UID)


def _context(case):
    return RunContext(worktree=case.worktree, run_dir=case.run_dir,
                      prompt_path=case.run_dir / "prompt")


def _shape(argv):
    """A bubblewrap argv's containment up to its command, less the binds a
    drill makes disposable (worktree, run directory) and the payload's own
    read-only drill record."""
    head = argv[:argv.index("--")]
    dropped = {i + k for i, item in enumerate(head) if item in ("--bind", "--ro-bind-try")
               for k in range(3)}
    return [item for i, item in enumerate(head) if i not in dropped]


class LaunchEnvironmentTest(LinuxCase):
    """Execute the cleaner from each routing branch, without an OS wrapper."""

    def test_every_branch_cleans_the_engine_environment(self):
        wrapper = self.root / "sandbox-exec"
        wrapper.touch()
        adapter = SimpleNamespace(engine_id="claude", sandbox_extra_writable=())
        cleaner = sandbox.cleaner_argv()
        engine = ["engine", "--argument"]
        probe = [sys.executable, "-c",
                 "import json,os;print(json.dumps(dict(os.environ)))"]
        environment = {
            **os.environ,
            "TMPDIR": self.root.as_posix(),
            "GIT_DIR": "/poison/repository/.git",
            "GIT_CONFIG_PARAMETERS": "'core.hooksPath'='/poison/hooks'",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.fsmonitor",
            "GIT_CONFIG_VALUE_0": "/poison/fsmonitor",
            "GIT_CONFIG_GLOBAL": "/poison/gitconfig",
            "PYTHONPATH": "/poison/python",
            "PYTHONSTARTUP": "/poison/startup.py",
            "LD_PRELOAD": "/poison/preload.so",
            "DYLD_INSERT_LIBRARIES": "/usr/lib/libSystem.B.dylib",
            "PATH": "/poison/bin",
            "HOME": (self.root / "home").as_posix(),
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "CLAUDE_CODE_OAUTH_TOKEN": "synthetic-oauth-token",
        }
        for branch, platform, capability, inherited in (
                ("Seatbelt", "darwin", SEATBELT, False),
                ("bubblewrap", "linux", BUBBLEWRAP, False),
                ("inherited_write_containment", "linux", BUBBLEWRAP, True)):
            with self.subTest(branch=branch), \
                    mock.patch.object(sandbox.sys, "platform", platform), \
                    mock.patch.object(sandbox, "host_write_sandbox_capability",
                                      return_value=capability), \
                    mock.patch.object(sandbox, "SANDBOX_EXEC", str(wrapper)):
                context = RunContext(worktree=self.worktree, run_dir=self.run_dir,
                                     prompt_path=self.run_dir / "prompt",
                                     inherited_write_containment=inherited)
                with (self.passing_drill() if branch == "bubblewrap"
                      else contextlib.nullcontext()):
                    argv = apply_write_sandbox(engine, adapter=adapter, context=context)
                start = argv.index(cleaner[0])
                # The cleaner sits directly after the wrapper prefix.
                if branch == "Seatbelt":
                    self.assertEqual(argv[:start], [str(wrapper), "-f",
                                                    str(self.run_dir / "sandbox.sbpl")])
                elif branch == "bubblewrap":
                    self.assertEqual(argv[0], ls.BWRAP)
                    self.assertEqual(start, argv.index("--") + 1)
                else:
                    self.assertEqual(start, 0)
                self.assertEqual(argv[start:], [*cleaner, *engine])
                # Run only the trusted cleaner and replace the engine with a probe.
                completed = subprocess.run([*argv[start:start + len(cleaner)], *probe],
                                           env=environment, capture_output=True, text=True,
                                           timeout=60, check=False)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                seen = json.loads(completed.stdout)
                self.assertEqual([name for name in seen if name.startswith(
                    ("PYTHON", "LD_", "DYLD_"))], [])
                # Only the fixed git config remains; no poisoned value survives.
                self.assertEqual({name: value for name, value in seen.items()
                                  if name.startswith("GIT_")}, {
                    "GIT_CONFIG_COUNT": "2",
                    "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "false",
                    "GIT_CONFIG_KEY_1": "core.hooksPath", "GIT_CONFIG_VALUE_1": "/dev/null"})
                self.assertFalse(any("/poison" in value for value in seen.values()))
                # A fresh git guard directory sits ahead of the launch PATH.
                guard, _, rest = seen["PATH"].partition(":")
                self.assertEqual(rest, sandbox.LAUNCH_PATH)
                self.assertEqual(Path(guard).parent, self.root)
                self.assertEqual(os.listdir(guard), ["git"])
                self.assertEqual((Path(guard) / "git").read_text(), sandbox.git_guard_program())
                self.assertTrue(os.access(Path(guard) / "git", os.X_OK))
                for name in ("HOME", "HTTPS_PROXY", "CLAUDE_CODE_OAUTH_TOKEN"):
                    self.assertEqual(seen[name], environment[name])


class DependencyPreparationTest(LinuxCase):
    def preparation(self, **context):
        control = self.run_dir / "dependency-control"
        control.mkdir()
        values = {"worktree": self.worktree, "run_dir": self.run_dir, "network": False}
        values.update(context)
        with mock.patch.object(executor, "git", return_value=b"/repo/.git\n"):
            return control, executor.bubblewrap_preparation(
                ["/usr/bin/pnpm", "install"], SimpleNamespace(**values), control,
                {"PATH": "/usr/bin"})

    def test_offline_preparation_protects_control_and_git(self):
        control, argv = self.preparation()
        self.assertEqual(_pairs(argv, "--ro-bind-try"), [(str(control),) * 2, ("/repo/.git",) * 2])
        self.assertIn("--unshare-net", argv[:argv.index("--")])
        self.assertEqual(argv[argv.index("--") + 1:], ["/usr/bin/pnpm", "install"])

    def test_networked_preparation_keeps_the_namespace(self):
        _, argv = self.preparation(network=True)
        self.assertNotIn("--unshare-net", argv)

    def test_seatbelt_profile_or_egress_cell_is_refused(self):
        with self.assertRaisesRegex(ValueError, "dependency.sandbox_unavailable"):
            self.preparation(preparation_profile="(version 1)")
        with mock.patch.object(executor, "git", return_value=b"/repo/.git\n"), \
                self.assertRaisesRegex(ValueError, "dependency.sandbox_unavailable"):
            executor.bubblewrap_preparation(
                ["pnpm"], SimpleNamespace(worktree=self.worktree, run_dir=self.run_dir,
                                          network=True),
                self.run_dir, {"HTTPS_PROXY": "http://127.0.0.1:1"})

    def test_prepare_runs_the_bubblewrap_argv(self):
        self.capability()
        context = SimpleNamespace(worktree=self.worktree, run_dir=self.run_dir,
                                  dependency_projects=(("pnpm", "."),), network=False,
                                  inherited_write_containment=False)
        plan = [{"manager": "pnpm", "directory": str(self.worktree), "lock": "pnpm-lock.yaml",
                 "sha256": "0" * 64}]
        runs = []
        with mock.patch.object(executor, "plan", return_value=plan), \
                mock.patch.object(executor, "git", return_value=b"/repo/.git\n"), \
                mock.patch.object(executor, "source_state", return_value="same"), \
                mock.patch.object(executor.shutil, "which", return_value="/usr/bin/pnpm"), \
                mock.patch.object(executor.subprocess, "run", side_effect=lambda argv, **_:
                                  runs.append(argv) or subprocess.CompletedProcess(argv, 0)):
            executor.prepare(context, {"PATH": "/usr/bin"})
        self.assertEqual(runs[0][0], ls.BWRAP)
        self.assertFalse((self.run_dir / "dependency-control" / "prepare.sbpl").exists())


class HighAssuranceLaunchTest(unittest.TestCase):
    def test_only_the_seatbelt_launch_qualifies(self):
        self.assertIsNone(sandbox.high_assurance_launch_refusal([sandbox.SANDBOX_EXEC, "-f", "p"]))
        with mock.patch.object(sandbox, "host_write_sandbox_capability", return_value=BUBBLEWRAP):
            self.assertIn("bubblewrap", sandbox.high_assurance_launch_refusal([ls.BWRAP, "x"]))
        with mock.patch.object(sandbox, "host_write_sandbox_capability", return_value=SEATBELT):
            self.assertEqual(sandbox.high_assurance_launch_refusal(["claude"]),
                             "the prepared launch has no Seatbelt wrapper")


def fly_request(root, run_id="run-0001", engine="claude"):
    remote = f"{root}/.agentos-remote"
    return {"run_id": run_id, "run_dir": f"{remote}/runs/{run_id}",
            "repository_path": str(root), "worktree_path": f"{remote}/worktrees/{run_id}",
            "branch": f"agentos/{run_id}", "base_branch": "main", "base_commit": "c" * 40,
            "origin": "https://github.com/owner/repo.git", "engine": engine, "model": None,
            "network": False, "prompt": "Change one line.", "writable_paths": ["docs/"],
            "limits": {}, "timeout_seconds": 60.0}


class LaunchProfileTest(unittest.TestCase):
    def test_engine_state_moves_to_the_run_users_home(self):
        self.assertEqual(ls.rebase_home("/root/.claude", source_home="/root"), "/data/home/.claude")
        self.assertEqual(ls.rebase_home("/opt/state", source_home="/root"), "/opt/state")
        profile = json.loads(remote.fly_launch_profile(fly_request("/srv/repo")))
        self.assertEqual(profile["extra_writable"], ["/data/home/.claude"])
        self.assertEqual(profile["allowlist"], ["api.anthropic.com:443", "claude.ai:443",
                                                "platform.claude.com:443"])
        self.assertEqual((profile["user"], profile["home"], profile["tmpdir"]),
                         ("agentos", "/data/home", "/srv/repo/.agentos-remote/runs/run-0001/tmp"))

    def test_only_the_canonical_profile_for_this_request_is_accepted(self):
        request = fly_request("/srv/repo")
        profile = remote.fly_launch_profile(request)
        self.assertEqual(ls.parse_launch_profile(profile, request=request)["worktree"],
                         request["worktree_path"])
        spec = json.loads(profile)
        tampered = {
            "reformatted": json.dumps(spec, indent=1),
            "other worktree": ls.launch_profile(**{**self._fields(spec), "worktree": "/srv/other"}),
            "relative root": ls.launch_profile(**{**self._fields(spec), "extra_writable": ["data"]}),
            "other tmpdir": ls.launch_profile(**{**self._fields(spec), "tmpdir": "/tmp"}),
            "extra field": json.dumps({**spec, "network": "open"}, sort_keys=True,
                                      separators=(",", ":")),
            "not json": "(version 1)",
        }
        for label, text in tampered.items():
            with self.subTest(label), self.assertRaises(ls.LinuxSandboxError) as caught:
                ls.parse_launch_profile(text, request=request)
            self.assertEqual(caught.exception.code, "write.linux_profile_invalid")

    @staticmethod
    def _fields(spec):
        return {key: spec[key] for key in ("worktree", "run_dir", "tmpdir",
                                           "extra_writable", "allowlist")}

    def test_proxy_settings_pass_only_from_the_linux_launcher(self):
        environ = {"HTTPS_PROXY": "http://agentos:t@127.0.0.1:9", "NO_PROXY": "localhost",
                   "HOME": "/data/home"}
        self.assertEqual(ls.cell_environment(environ), {})
        self.assertEqual(ls.cell_environment({**environ, ls.CELL_MARKER: "1"}),
                         {"HTTPS_PROXY": "http://agentos:t@127.0.0.1:9", "NO_PROXY": "localhost"})

    def test_the_engine_gets_a_pid_namespace_apart_from_the_supervisors(self):
        # Run 01m7tekzet04k9qtey1508dtzv: the contained supervisor is pid 2 in
        # the cell, so an executor's kill(-1) or kill(2) ended it with 137.
        from agentos.runner import supervisor
        command = ["/usr/local/bin/claude", "-p"]
        nested = [ls.BWRAP, "--dev-bind", "/", "/", "--proc", "/proc", "--unshare-pid", "--"]
        for label, environ, expected in (("outside the cell", {}, command),
                                         ("inside the cell", {ls.CELL_MARKER: "1"},
                                          [*nested, *command])):
            with self.subTest(label), mock.patch.dict(os.environ, environ, clear=False), \
                    mock.patch.object(supervisor.subprocess, "Popen") as popen:
                if not environ:
                    os.environ.pop(ls.CELL_MARKER, None)
                supervisor._start_provider(command, cwd=Path("/srv/repo"), environment={"PATH": "/bin"},
                                           stdin=None, stdout=None, stderr=None,
                                           requested_resources=None)
                self.assertEqual(popen.call_args.args[0], expected)
                # The engine still leads its own group, which the supervisor kills.
                self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertNotIn("--new-session", nested)
        cell = ls.bwrap_argv(["true"], worktree="/srv/repo/wt", run_dir="/srv/repo/run")
        for flag in ("--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc"):
            self.assertIn(flag, cell)


class HandOverTest(LinuxCase):
    def test_run_user_gets_its_roots_and_nothing_else(self):
        repository = self.root / "repo"
        git_dir = repository / ".git" / "worktrees" / "run-0001"
        git_dir.mkdir(parents=True)
        (git_dir / "HEAD").write_text("ref: refs/heads/x\n")
        worktree = repository / ".agentos-remote" / "worktrees" / "run-0001"
        worktree.mkdir(parents=True)
        (worktree / ".git").write_text(f"gitdir: {git_dir}\n")
        (worktree / "README.md").write_text("base\n")
        run_dir = repository / ".agentos-remote" / "runs" / "run-0001"
        run_dir.mkdir(parents=True)
        (run_dir / "launch.json").write_text("{}")
        owned, modes = [], []
        with mock.patch.object(ls.os, "lchown", side_effect=lambda p, u, g: owned.append(
                Path(p).resolve())), \
                mock.patch.object(ls.os, "chmod", side_effect=lambda p, m: modes.append(
                    (Path(p).resolve(), m & 0o055))):
            ls.hand_over(ls.EgressIdentity(10001, 10001), repository=repository,
                         worktree=worktree, run_dir=run_dir, tmpdir=run_dir / "tmp")
        self.assertIn(worktree.resolve() / "README.md", owned)
        self.assertIn(git_dir.resolve() / "HEAD", owned)
        self.assertIn(run_dir.resolve(), owned)
        self.assertIn((run_dir / "tmp").resolve(), owned)
        self.assertNotIn(run_dir.resolve() / "launch.json", owned)
        self.assertNotIn(repository.resolve(), owned)
        self.assertEqual({path for path, _ in modes}, {
            repository.resolve() / ".agentos-remote",
            repository.resolve() / ".agentos-remote" / "worktrees",
            repository.resolve() / ".agentos-remote" / "runs"})
        self.assertTrue(all(bits == 0o055 for _, bits in modes))

    def test_a_canary_without_a_checkout_gets_an_empty_worktree(self):
        repository = self.root / "repo"
        run_dir = repository / ".agentos-remote" / "canaries" / "c1" / "run"
        run_dir.mkdir(parents=True)
        worktree = run_dir.parent / "worktree"
        with mock.patch.object(ls.os, "lchown"), mock.patch.object(ls.os, "chmod"):
            ls.hand_over(ls.EgressIdentity(10001, 10001), repository=repository,
                         worktree=worktree, run_dir=run_dir, tmpdir=run_dir / "tmp")
        self.assertTrue(worktree.is_dir())


class RunContainedTest(LinuxCase):
    def setUp(self):
        super().setUp()
        self.repository = self.root / "repo"
        self.request = fly_request(self.repository)
        self.run_dir = Path(self.request["run_dir"])
        self.run_dir.mkdir(parents=True)
        self.request_path = self.run_dir / "launch.json"
        self.request_path.write_text(json.dumps(self.request))
        self.events = []
        user = SimpleNamespace(pw_uid=10001, pw_gid=10001, pw_dir="/data/home")
        for target, kwargs in (
                (mock.patch.object(ls.pwd, "getpwnam", return_value=user), None),
                (mock.patch.object(ls, "probe", return_value=(True, "")), None),
                (mock.patch.object(ls.os, "lchown"), None),
                (mock.patch.object(ls.os, "fchown"), None),
                (mock.patch.object(ls.os, "chmod"), None),
                (mock.patch.object(ls, "install_egress_rules", side_effect=lambda identity:
                                   self.events.append(("install", identity.uid))), None),
                (mock.patch.object(ls, "remove_egress_rules", side_effect=lambda identity:
                                   self.events.append(("remove", identity.uid))), None)):
            target.start()
            self.addCleanup(target.stop)

    def run_contained(self, runner, profile=None):
        return ls.run_contained(
            remote._supervisor_argv, request=self.request, request_path=self.request_path,
            profile=profile or remote.fly_launch_profile(self.request), engine="claude",
            runner=runner)

    def test_supervisor_runs_as_the_run_user_inside_both_cells(self):
        seen = {}

        def runner(argv, **kwargs):
            seen.update(argv=argv, **kwargs)
            self.events.append(("run",))
            return subprocess.CompletedProcess(argv, 0)

        self.assertEqual(self.run_contained(runner), (0, 10001))
        self.assertEqual(self.events, [("install", 10001), ("run",), ("remove", 10001)])
        argv, environment = seen["argv"], seen["env"]
        self.assertEqual(argv[:6], ls.identity_argv(ls.EgressIdentity(10001, 10001)))
        self.assertEqual(argv[6:10], [ls.BWRAP, "--ro-bind", "/", "/"])
        own = self.run_dir / "launch.contained.json"
        command = argv[len(argv) - argv[::-1].index("--"):]
        self.assertEqual(command[4:], [
            "agentos.runner.remote", "supervise", str(own), "--contained", "--defer-outcome"])
        self.assertEqual(json.loads(own.read_text()), self.request)
        binds = _pairs(argv, "--bind")
        self.assertIn((str(self.run_dir / "tmp"), "/tmp"), binds)
        self.assertIn(("/data/home/.claude",) * 2, _pairs(argv, "--bind-try"))
        self.assertIn((str(self.run_dir / egress.MANIFEST_NAME),) * 2,
                      _pairs(argv, "--ro-bind-try"))
        self.assertEqual((environment["HOME"], environment["USER"], environment[ls.CELL_MARKER]),
                         ("/data/home", "agentos", "1"))
        self.assertTrue(environment["HTTPS_PROXY"].startswith("http://agentos:"))
        self.assertEqual(seen["cwd"], str(self.repository))
        manifest = json.loads((self.run_dir / egress.MANIFEST_NAME).read_text())
        self.assertEqual(manifest["allowlist"], ["api.anthropic.com:443", "claude.ai:443",
                                                 "platform.claude.com:443"])

    def test_the_egress_rule_is_removed_when_the_launch_fails(self):
        def runner(argv, **kwargs):
            raise OSError("exec failed")

        with self.assertRaises(OSError):
            self.run_contained(runner)
        self.assertEqual(self.events, [("install", 10001), ("remove", 10001)])

    def test_refusals_happen_before_any_rule_or_launch(self):
        never = mock.Mock(side_effect=AssertionError("launched"))
        with mock.patch.object(ls, "probe", return_value=(False, "bubblewrap missing")), \
                self.assertRaises(ls.LinuxSandboxError) as caught:
            self.run_contained(never)
        self.assertEqual(caught.exception.code, "write.linux_unavailable")
        other = SimpleNamespace(pw_uid=10001, pw_gid=10001, pw_dir="/home/agentos")
        with mock.patch.object(ls.pwd, "getpwnam", return_value=other), \
                self.assertRaises(ls.LinuxSandboxError) as caught:
            self.run_contained(never)
        self.assertEqual(caught.exception.code, "write.linux_user_mismatch")
        with self.assertRaises(ls.LinuxSandboxError) as caught:
            self.run_contained(never, profile=remote.fly_launch_profile(
                fly_request(self.repository, run_id="run-other")))
        self.assertEqual(caught.exception.code, "write.linux_profile_invalid")
        self.assertEqual(self.events, [])

    def test_a_second_run_for_the_same_uid_is_refused(self):
        lock = self.repository / ".agentos-remote" / "run-uid-10001.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # The lock waits a bounded time for the previous run (2026-10-13);
        # here the holder never lets go, so the wait is shortened.
        with mock.patch.object(ls, "RUN_LOCK_WAIT_SECONDS", 0.2), \
                mock.patch.object(ls, "RUN_LOCK_POLL_SECONDS", 0.05), \
                self.assertRaises(ls.LinuxSandboxError) as caught:
            self.run_contained(mock.Mock())
        self.assertEqual(caught.exception.code, "egress.linux_identity_busy")
        self.assertEqual(self.events, [])

    def test_the_remote_launch_never_runs_the_placement_drill(self):
        drill = mock.Mock(side_effect=AssertionError("placement drill invoked"))
        seen = []
        with mock.patch.object(ls, "placement_drill", drill), \
                mock.patch.object(ls, "egress_drill", drill), \
                mock.patch.object(ls, "local_placement_drill", drill), \
                mock.patch.object(ls, "local_egress_drill", drill), \
                mock.patch.object(ls, "qualify_launch", drill), \
                mock.patch.object(ls, "qualify_local_launch", drill):
            self.assertEqual(self.run_contained(lambda argv, **_: (
                seen.append(argv), subprocess.CompletedProcess(argv, 0))[1]), (0, 10001))
        drill.assert_not_called()
        self.assertEqual(self.events, [("install", 10001), ("remove", 10001)])
        self.assertFalse((self.run_dir / ls.QUALIFICATION_RECORD).exists())
        self.assertEqual(_pairs(seen[0], "--ro-bind-try"), [
            (str(self.run_dir / egress.MANIFEST_NAME),) * 2, (str(self.run_dir / egress.LOG_NAME),) * 2])


class RemoteLauncherBranchTest(unittest.TestCase):
    def test_trusted_launcher_replaces_worker_attempt_stamp_on_every_outcome(self):
        with tempfile.TemporaryDirectory() as raw:
            request = fly_request(raw)
            run_dir = Path(request['run_dir'])
            run_dir.mkdir(parents=True)
            path = run_dir / 'launch.json'
            remote._write_outcome_atomic(path, request)
            profile = remote.fly_launch_profile(request)
            expected = {'run_id': request['run_id'], 'request_digest': remote.request_digest(request),
                        'profile_binding': remote.profile_binding_digest(
                            profile, run_dir=str(run_dir), worktree_path=request['worktree_path'])}
            for status in ('succeeded', 'provider_failed', 'canary_succeeded', 'controller_failed'):
                remote._write_outcome_atomic(run_dir / 'execution-outcome', {
                    'status': status, 'run_id': 'earlier', 'attempt': {'request_digest': 'forged'}})
                with self.subTest(status=status), \
                        mock.patch.object(remote, '_candidate_git', return_value=(None, None)), \
                        mock.patch.object(remote, '_finalize_candidate', return_value={
                            'base_commit': request['base_commit']}), \
                        mock.patch.object(remote, '_contained_supervisor', return_value=(0, os.getuid()),
                                          side_effect=ValueError('failed') if status == 'controller_failed' else None):
                    self.assertEqual(remote.launch(path, profile), 0)
                final = json.loads((run_dir / 'outcome').read_text())
                self.assertEqual(final['attempt'], expected)
                self.assertEqual(final['run_id'], request['run_id'])
                self.assertEqual(final['status'], 'lost' if status == 'controller_failed' else status)

    def test_linux_uses_the_bubblewrap_cell_and_macos_keeps_seatbelt(self):
        request = fly_request("/srv/repo")
        with mock.patch.object(remote.sys, "platform", "linux"), \
                mock.patch("agentos.runner.linux_sandbox.run_contained",
                           return_value=(0, 10001)) as contained:
            self.assertEqual(remote._contained_supervisor(request, Path("/r/launch.json"), "p"),
                             (0, 10001))
        self.assertEqual(contained.call_args.kwargs["engine"], "claude")
        with mock.patch.object(remote.sys, "platform", "darwin"), \
                mock.patch.object(remote.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 3)) as run:
            self.assertEqual(remote._contained_supervisor(request, Path("/r/launch.json"), "p"),
                             (3, os.getuid()))
        self.assertEqual(run.call_args.args[0], [
            "/usr/bin/sandbox-exec", "-p", "p", remote.sys.executable, "-I", "-B", "-m",
            "agentos.runner.remote", "supervise", "/r/launch.json", "--contained",
            "--defer-outcome"])
        self.assertEqual(run.call_args.kwargs, {"cwd": "/srv/repo", "check": False})

    def test_outcome_owner_is_checked_against_the_run_uid(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "execution-outcome"
            path.write_text("{}")
            path.chmod(0o600)
            directory = os.open(raw, os.O_RDONLY | os.O_DIRECTORY)
            self.addCleanup(os.close, directory)
            self.assertEqual(remote._read_control_file(directory, path.name), "{}")
            with self.assertRaisesRegex(ValueError, "control_file_invalid"):
                remote._read_control_file(directory, path.name, owner=os.getuid() + 1)


def fly_host(repository="/srv/repo"):
    from tests.test_fly_exec import fly_entry
    return RemoteHost.from_dict(fly_entry(repository))


class WorkerFacts:
    """A transport whose worker answers the containment probe with ``facts``."""

    def __init__(self, **overrides):
        self.overrides = overrides
        self.commands = []

    def run(self, host, argv, *, timeout=30, leg="transfer"):
        self.commands.append(list(argv))
        if "error" in self.overrides:
            raise self.overrides["error"]
        profile = argv[-1]
        facts = {"host": "e2865d9c", "digest": hashlib.sha256(profile.encode()).hexdigest(),
                 "write": True, "reason": "", "nft": True, "uid": 10001, "home": "/data/home",
                 "drill": dict(ls.DRILL_PROBES)}
        facts.update(self.overrides)
        return {"exit_code": 0, "stdout": json.dumps(facts), "stderr": ""}


class EstablishFlyContainmentTest(unittest.TestCase):
    def test_a_proven_worker_returns_the_profile_and_its_binding(self):
        transport, request = WorkerFacts(), fly_request("/srv/repo")
        contained = ls.establish_fly_containment(transport, fly_host(), request)
        profile = remote.fly_launch_profile(request)
        self.assertEqual(contained["profile"], profile)
        self.assertEqual(contained["attestation"], {
            "mode": "fly", "host_identity": "e2865d9c",
            "profile_digest": "sha256:" + hashlib.sha256(profile.encode()).hexdigest(),
            "write": "bubblewrap", "run_uid": 10001,
            "drill": {"write_inside": "held", "write_outside": "denied",
                      "secret_read": "denied", "detached_child": "reaped",
                      "egress": "refused", "replay": "refused"}})
        self.assertNotIn("nftables-uid", json.dumps(contained["attestation"]))
        self.assertEqual(contained["profile_binding"], remote.profile_binding_digest(
            profile, run_dir=request["run_dir"], worktree_path=request["worktree_path"]))
        self.assertEqual(transport.commands[0][:4], ["python3", "-I", "-B", "-c"])
        compile(transport.commands[0][4], "<probe>", "exec")
        self.assertIn("ls.placement_drill(identity)", transport.commands[0][4])
        self.assertIn("ls.egress_drill(identity)", transport.commands[0][4])
        self.assertIn("'drill':drill", transport.commands[0][4])

    def test_replay_probe_checks_own_outcome_then_each_field_after_worker(self):
        transport = WorkerFacts()
        def check(attempt, outcome):
            self.assertEqual(len(transport.commands), 1, 'worker probe must precede replay probe')
            for field in ('request_digest', 'profile_binding'):
                self.assertRegex(outcome['attempt'][field], r'^[0-9a-f]{64}$')
            self.assertRegex(outcome['handoff']['base_commit'], r'^[0-9a-f]{40}$')
            return remote_check(attempt, outcome)
        remote_check = remote.replayed_outcome
        with mock.patch.object(remote, 'replayed_outcome', side_effect=check) as checked:
            ls.establish_fly_containment(transport, fly_host(), fly_request('/srv/repo'))
        self.assertEqual([remote_check(*call.args) for call in checked.call_args_list],
                         [None, 'run_id', 'request_digest', 'profile_binding', 'head'])

    def test_a_broken_outcome_check_refuses_before_the_launch_command(self):
        from agentos.runner.fly_exec import FlyExecTransport
        for bad_field in (None, 'run_id', 'request_digest', 'profile_binding', 'head'):
            transport = WorkerFacts()
            remote_check = remote.replayed_outcome
            def broken(attempt, outcome):
                result = remote_check(attempt, outcome)
                return 'run_id' if bad_field is None else None if result == bad_field else result
            lane = FlyExecTransport.__new__(FlyExecTransport)
            lane.ensure_started = mock.Mock(return_value='machine')
            lane._ensure_repository = mock.Mock()
            lane._containment = lambda *args: ls.establish_fly_containment(transport, *args[1:])
            lane._exec = mock.Mock(side_effect=AssertionError('payload reached worker'))
            with self.subTest(bad_field=bad_field), \
                    mock.patch.object(remote, 'replayed_outcome', side_effect=broken), \
                    self.assertRaises(RemoteError) as caught:
                lane._launch_leased(fly_host(), fly_request('/srv/repo'), 'claude', mock.Mock())
            self.assertEqual((caught.exception.code, caught.exception.failure.detail),
                             (remote.CONTAINMENT_UNPROVEN, 'placement_drill_failed:replay'))
            lane._exec.assert_not_called()

    def test_an_unproven_worker_never_reaches_the_replay_probe(self):
        with mock.patch.object(remote, 'replayed_outcome') as checked, self.assertRaises(RemoteError):
            ls.establish_fly_containment(WorkerFacts(write=False), fly_host(), fly_request('/srv/repo'))
        checked.assert_not_called()

    def test_request_digest_is_canonical_and_shared_with_effort_binding(self):
        request = {**fly_request('/srv/repo', engine='codex'), 'execution_effort': 'high', 'prompt': 'café'}
        expected = hashlib.sha256(json.dumps(
            request, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
        self.assertEqual(remote.request_digest(dict(reversed(list(request.items())))), expected)
        self.assertEqual(remote.execution_effort_binding(request)['request_digest'], expected)

    def test_outcome_check_returns_the_first_mismatch_and_rejects_missing_evidence(self):
        stamp = {'run_id': 'current', 'request_digest': 'digest', 'profile_binding': 'binding'}
        attempt = {**stamp, 'head': 'a' * 40}
        outcome = {'run_id': 'current', 'attempt': stamp, 'handoff': {'base_commit': attempt['head']}}
        self.assertIsNone(remote.replayed_outcome(attempt, outcome))
        for field in stamp:
            for value in (None, 'earlier'):
                with self.subTest(field=field, value=value):
                    self.assertEqual(remote.replayed_outcome(attempt, {
                        **outcome, 'attempt': {**stamp, field: value}}), field)
        for handoff in (None, {}, {'base_commit': 'b' * 40}):
            self.assertEqual(remote.replayed_outcome(attempt, {**outcome, 'handoff': handoff}), 'head')
        self.assertEqual(remote.replayed_outcome(attempt, {**outcome, 'attempt': None}), 'run_id')
        self.assertEqual(remote.replayed_outcome(attempt, {**outcome, 'attempt': {}}), 'run_id')
        self.assertEqual(remote.replayed_outcome(attempt, {**outcome, 'run_id': 'earlier',
            'attempt': {**stamp, 'request_digest': 'earlier'}}), 'run_id')
        self.assertEqual(remote.replayed_outcome(attempt, {**outcome, 'attempt': {
            **stamp, 'request_digest': 'earlier', 'profile_binding': 'earlier'}}), 'request_digest')

    def test_ssh_and_fly_locations_record_the_canonical_request_digest(self):
        from agentos.runner.fly_exec import FlyExecTransport
        request = {**fly_request('/srv/repo'), 'prompt': 'café'}
        ssh = remote.SSHTransport()
        with mock.patch.object(remote, 'establish_remote_containment', return_value={}), \
                mock.patch.object(ssh, '_local', return_value=subprocess.CompletedProcess([], 0, '7', '')):
            ssh_location = ssh.launch(fly_host(), request)
        fly = FlyExecTransport.__new__(FlyExecTransport)
        fly.ensure_started = mock.Mock(return_value='machine')
        fly._ensure_repository = mock.Mock()
        fly._containment = lambda *args: ls.establish_fly_containment(WorkerFacts(), *args[1:])
        fly._exec = mock.Mock(return_value={'exit_code': 0, 'stdout': '7', 'stderr': ''})
        fly._leases_lock, fly._run_leases, fly._run_lease_pids = mock.MagicMock(), {}, {}
        fly_location = fly._launch_leased(fly_host(), request, 'claude', mock.Mock())
        for location in (ssh_location, fly_location):
            self.assertEqual(location['request_digest'], remote.request_digest(request))

    def test_an_engine_without_an_adapter_is_refused_before_the_worker(self):
        transport = WorkerFacts()
        with self.assertRaises(RemoteError) as caught:
            ls.establish_fly_containment(transport, fly_host(),
                                         {**fly_request("/srv/repo"), "engine": "nonesuch"})
        self.assertEqual(caught.exception.code, "remote.engine_unsupported")
        self.assertEqual(transport.commands, [])

    def test_a_drill_probe_missing_or_not_held_refuses(self):
        held = dict(ls.DRILL_PROBES)
        cases = {
            "write_inside": [None, "held", {}, {"failed": "elsewhere", **held}],
            "write_outside": [{"write_inside": "held", "failed": "write_outside", "reason": "x"},
                              {**held, "write_outside": "escaped"}],
            "secret_read": [{**held, "secret_read": "read"}],
            "detached_child": [{key: held[key] for key in held if key != "detached_child"},
                               {**held, "failed": "detached_child"}],
            "egress": [{key: held[key] for key in held if key != "egress"},
                       {**held, "egress": "nftables-uid"},
                       {key: held[key] for key in held if key != "egress"}
                       | {"failed": "egress", "reason": "egress probe exited 4: 0 0"}],
        }
        for probe, drills in cases.items():
            for drill in drills:
                with self.subTest(probe=probe, drill=drill), self.assertRaises(RemoteError) as caught:
                    ls.establish_fly_containment(WorkerFacts(drill=drill), fly_host(),
                                                 fly_request("/srv/repo"))
                self.assertEqual((caught.exception.code, caught.exception.leg,
                                  caught.exception.failure.detail),
                                 (remote.CONTAINMENT_UNPROVEN, "containment_establishment",
                                  f"placement_drill_failed:{probe}"))

    def test_the_probe_reports_the_egress_drill_after_the_cell_drill(self):
        import agentos.runner
        cell = {key: state for key, state in ls.DRILL_PROBES if key != "egress"}
        unproven = {"failed": "egress", "reason": "egress probe exited 4: 0 0"}
        cases = [(cell, {"egress": "refused"}, None), (cell, unproven, "egress"),
                 ({"failed": "write_outside", "reason": "x"}, unproven, "write_outside")]
        for placement, egress_result, failed in cases:
            stub = SimpleNamespace(EgressIdentity=lambda uid, gid: (uid, gid), NFT="/bin/true",
                                   probe=lambda identity: (True, ""),
                                   placement_drill=lambda identity: dict(placement),
                                   egress_drill=lambda identity: dict(egress_result))
            out = io.StringIO()
            with self.subTest(failed=failed), mock.patch.object(agentos.runner, "linux_sandbox", stub), \
                    mock.patch("sys.argv", ["probe", json.dumps({"user": getpass.getuser()})]), \
                    contextlib.redirect_stdout(out):
                exec(compile(ls._CONTAINMENT_PROBE, "<probe>", "exec"), {"__name__": "__main__"})
            self.assertEqual(ls._failed_drill_probe(json.loads(out.getvalue())["drill"]), failed)

    def test_every_unproven_fact_refuses(self):
        cases = {
            "profile_digest_mismatch": {"digest": "0" * 64},
            "writable_root_confinement_failed:bubblewrap self-test exited 1": {
                "write": False, "reason": "bubblewrap self-test exited 1"},
            "egress_rule_unavailable": {"nft": False},
            "run_user_mismatch": {"home": "/root"},
            "linux_cell_probe:ambiguous_response": {"host": None},
            "linux_cell_probe:fly_exec.api_failed": {"error": RemoteError(
                remote.TransportFailure.refused(code="fly_exec.api_failed", host="fly-claude",
                                                leg="transfer"))},
        }
        for detail, overrides in cases.items():
            with self.subTest(detail), self.assertRaises(RemoteError) as caught:
                ls.establish_fly_containment(WorkerFacts(**overrides), fly_host(),
                                             fly_request("/srv/repo"))
            self.assertEqual((caught.exception.code, caught.exception.leg),
                             (remote.CONTAINMENT_UNPROVEN, "containment_establishment"))
            self.assertEqual(caught.exception.failure.detail, detail)


class FlyCanaryBindingTest(unittest.TestCase):
    """The canary binds the Linux profile, so the real launch reproduces it."""

    def test_canary_and_real_launch_bind_the_same_grants(self):
        host = fly_host()

        class Transport(WorkerFacts):
            def launch(self, host, request):
                self.request = request
                contained = ls.establish_fly_containment(self, host, request)
                return {"supervisor_pid": 7, "run_dir": request["run_dir"],
                        "profile_binding": contained["profile_binding"]}

            def poll(self, host, location):
                return {"status": "canary_succeeded", "legs": ["supervisor_boot"]}

            def sync_artifacts(self, host, remote_dir, local_dir, **kwargs):
                (local_dir / "outcome").write_text(json.dumps(
                    {"run_id": self.request["run_id"], "status": "canary_succeeded"}))

            def reclaim(self, host, worktree, run_dir):
                return {}

        result = remote.run_launch_canary(Transport(), host, "claude", base_commit="a" * 40)
        real = ls.establish_fly_containment(WorkerFacts(), host, fly_request("/srv/repo"))
        self.assertEqual(result.profile_binding, real["profile_binding"])
        seatbelt = remote.profile_binding_digest(
            remote.remote_launch_profile(fly_request("/srv/repo")),
            run_dir=fly_request("/srv/repo")["run_dir"],
            worktree_path=fly_request("/srv/repo")["worktree_path"])
        self.assertNotEqual(result.profile_binding, seatbelt)


if __name__ == "__main__":
    unittest.main()
