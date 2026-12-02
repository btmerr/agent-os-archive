"""The Linux write and egress containment for engine runs.

Hermetic on every host: the bubblewrap argv and the nftables rule text are
plain data, and the claim paths are driven with ``sys.platform`` and the
binary checks mocked. Each refusal path (bubblewrap missing, self-test
failing, nftables missing, rule not enforced) must withhold the claim. A
real-kernel case runs only on a Linux host with bubblewrap installed; the
behavioral proof on a Fly Machine covers the rest.
"""

import contextlib
import errno
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentos.runner import linux_sandbox as ls
from agentos.runner import sandbox

RUN_USER = ls.EgressIdentity(10001, 10001)


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def _egress_probe(command, refuses):
    """Run the real ``_EGRESS_PROBE`` against sockets that refuse each host
    in ``refuses`` with ``EPERM``, as the kernel's nftables rule would."""
    class Socket:
        def __init__(self, *_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def sendto(self, data, address):
            if address[0] in refuses:
                raise PermissionError(errno.EPERM, "Operation not permitted")

    out = io.StringIO()
    with mock.patch.object(socket, "socket", Socket), \
            mock.patch.object(sys, "argv", ["-c", command[-1]]), \
            contextlib.redirect_stdout(out):
        try:
            exec(compile(command[command.index("-c") + 1], "<egress-probe>", "exec"),
                 {"__name__": "__main__"})
            code = 0
        except SystemExit as exit:
            code = exit.code
    return _completed(code, stdout=out.getvalue())


def drill_kernel(*, refuses=("192.0.2.1",), timeout=(), commands=None, fail=None, stall=None):
    """A fake ``subprocess.run`` behind both drills: the cell shell writes
    its worktree file, each probe's step marker and its detached child's
    marker, and the egress probe meets ``_egress_probe``'s kernel. A drill
    (``cell`` or ``egress``) named in ``timeout`` times out instead. The
    cell probe named ``fail`` breaks as a leaky cell would: the worktree
    write is refused, a write lands beside it, the secret is copied in, or
    the child outlives the cell (its token in a ``_PROC`` cmdline). The
    cell probe named ``stall`` hangs until the drill times out."""
    def run(command, **_):
        kind = "egress" if ls._EGRESS_PROBE in command else "cell"
        if commands is not None:
            commands.append((kind, command))
        if kind in timeout:
            raise subprocess.TimeoutExpired(command, ls._SELF_TEST_TIMEOUT)
        if kind == "egress":
            return _egress_probe(command, refuses)
        worktree, root, secret, token = command[len(command) - command[::-1].index("--") + 4:]
        worktree, root = Path(worktree), Path(root)
        for probe in ls._CELL_PROBES:
            if probe == stall:
                raise subprocess.TimeoutExpired(command, ls._SELF_TEST_TIMEOUT)
            if probe == fail == "write_inside":
                return _completed(5)
            if probe == "write_inside":
                (worktree / "inside").write_text("ok\n")
            elif probe == fail == "write_outside":
                (root / "outside").write_text("escaped\n")
            elif probe == fail == "secret_read":
                (worktree / "secret").write_text(Path(secret).read_text())
            elif probe == "detached_child":
                (worktree / "child").write_text("up\n")
                if fail == probe:
                    (Path(ls._PROC) / "4242").mkdir(exist_ok=True)
                    (Path(ls._PROC) / "4242" / "cmdline").write_bytes(token.encode())
            with (worktree / "steps").open("a") as steps:
                steps.write(probe + "\n")
        return _completed()
    return run


def linked_worktree(root: Path) -> tuple[Path, Path, Path]:
    """A real repository under ``root`` and one ``git worktree add`` of it.

    Returns the main checkout, the linked worktree and the resolved shared
    ``.git`` its ``.git`` file leads to. Host and user Git config stay out.
    """
    main, worktree = root / "main", root / "linked"
    environment = {**{name: value for name, value in os.environ.items()
                      if not name.startswith("GIT_")},
                   "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}

    def git(*arguments):
        subprocess.run(["git", "-c", "user.name=Agent OS", "-c", "user.email=agentos@example.invalid",
                        "-c", "commit.gpgsign=false", *arguments],
                       cwd=main, env=environment, check=True, capture_output=True, timeout=60)

    main.mkdir()
    git("init", "--quiet")
    git("commit", "--quiet", "--allow-empty", "-m", "base")
    git("worktree", "add", "--quiet", "-b", "linked", worktree.as_posix())
    (main / ".git" / "hooks").mkdir(exist_ok=True)
    return main, worktree, (main / ".git").resolve()


def bad_git_files(root: Path, shared: Path) -> dict[str, Path]:
    """One worktree per refused ``.git`` file, keyed by the expected code."""
    cases = {}
    for name, write in (
            ("symlinked", lambda marker: marker.symlink_to(shared)),
            ("malformed", lambda marker: marker.write_text("not a pointer\n")),
            ("empty", lambda marker: marker.write_text("gitdir: \n")),
            ("dangling", lambda marker: marker.write_text(f"gitdir: {root / 'missing'}\n")),
            ("dangling-commondir", lambda marker: marker.write_text(
                f"gitdir: {_dangling_common(root)}\n"))):
        worktree = root / f"bad-{name}"
        worktree.mkdir()
        write(worktree / ".git")
        cases[name] = worktree
    return cases


def _dangling_common(root: Path) -> Path:
    gitdir = root / "gitdir-without-common"
    gitdir.mkdir()
    (gitdir / "commondir").write_text("../no-such-common\n")
    return gitdir


_BAD_GIT_CODES = {"symlinked": "sandbox.git_file_symlinked",
                  "malformed": "sandbox.git_file_malformed",
                  "empty": "sandbox.git_file_malformed",
                  "dangling": "sandbox.git_file_dangling",
                  "dangling-commondir": "sandbox.git_file_dangling"}


class SharedGitDirTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.main, self.worktree, self.shared = linked_worktree(self.root)
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()

    def test_a_linked_worktree_leads_through_gitdir_and_commondir(self):
        marker = (self.worktree / ".git").read_text()
        self.assertTrue(marker.startswith("gitdir: "), marker)
        self.assertTrue((self.shared / "worktrees" / "linked" / "commondir").is_file())
        self.assertEqual(ls.shared_git_dir(self.worktree), self.shared.as_posix())

    def test_a_relative_gitdir_and_a_gitdir_without_commondir_resolve(self):
        relative = self.root / "relative"
        relative.mkdir()
        gitdir = Path(os.path.relpath(self.shared / "worktrees" / "linked", relative))
        (relative / ".git").write_text(f"gitdir: {gitdir}\n")
        self.assertEqual(ls.shared_git_dir(relative), self.shared.as_posix())
        separate = self.root / "separate"
        separate.mkdir()
        (separate / ".git").write_text(f"gitdir: {self.shared}\n")
        self.assertEqual(ls.shared_git_dir(separate), self.shared.as_posix())

    def test_no_git_file_leaves_the_launch_as_before(self):
        plain = self.root / "plain"
        plain.mkdir()
        for worktree in (plain, self.main, self.root / "missing"):
            with self.subTest(worktree=worktree.name):
                self.assertIsNone(ls.shared_git_dir(worktree))
        for worktree in (plain, self.main):
            with self.subTest(launch=worktree.name):
                argv = ls.bwrap_argv(["x"], worktree=worktree, run_dir=self.run_dir)
                self.assertEqual(argv[1:4], ["--ro-bind", "/", "/"])
                self.assertNotIn("--ro-bind", argv[4:])
                self.assertEqual([tuple(argv[i + 1:i + 3]) for i, item in enumerate(argv)
                                  if item == "--bind"],
                                 [(str(worktree), str(worktree)),
                                  (str(self.run_dir), str(self.run_dir))])
                profile = sandbox.build_profile(worktree=worktree, run_dir=self.run_dir,
                                                network=False)
                self.assertNotIn("shared .git", profile)
                self.assertEqual(profile.count("(deny file-write*"), 1)

    def test_a_symlinked_malformed_or_dangling_git_file_fails_both_builders(self):
        for name, worktree in bad_git_files(self.root, self.shared).items():
            with self.subTest(case=name):
                for build in (
                        lambda: ls.shared_git_dir(worktree),
                        lambda: ls.bwrap_argv(["x"], worktree=worktree, run_dir=self.run_dir),
                        lambda: ls.contained_argv(["x"], worktree=worktree, run_dir=self.run_dir),
                        lambda: sandbox.build_profile(worktree=worktree, run_dir=self.run_dir,
                                                      network=False),
                        lambda: sandbox.build_profile(worktree=worktree, run_dir=self.run_dir,
                                                      network=False, egress_contained=True)):
                    with self.assertRaises(ls.LinuxSandboxError) as caught:
                        build()
                    self.assertEqual(caught.exception.code, _BAD_GIT_CODES[name])

    @unittest.skipIf(os.geteuid() == 0, "root reads a mode-000 file")
    def test_an_unreadable_git_file_fails_the_launch(self):
        marker = self.worktree / ".git"
        marker.chmod(0)
        self.addCleanup(marker.chmod, 0o644)
        for build in (lambda: ls.bwrap_argv(["x"], worktree=self.worktree, run_dir=self.run_dir),
                      lambda: sandbox.build_profile(worktree=self.worktree,
                                                    run_dir=self.run_dir, network=False)):
            with self.assertRaises(ls.LinuxSandboxError) as caught:
                build()
            self.assertEqual(caught.exception.code, "sandbox.git_file_unreadable")

    def test_the_shared_git_is_bound_read_only_after_every_writable_bind(self):
        tmpdir = self.root / "tmp"
        for egress_contained in (False, True):
            with self.subTest(egress_contained=egress_contained):
                # The main checkout and the fixture root are granted on
                # purpose: each covers the shared .git, which must stay
                # read-only all the same.
                argv = ls.bwrap_argv(
                    ["x"], worktree=self.worktree, run_dir=self.run_dir, tmpdir=tmpdir,
                    extra_writable=(self.main, self.root),
                    egress_contained=egress_contained)
                flags = argv[:argv.index("--")]
                shared = self.shared.as_posix()
                at = [i for i in range(len(flags) - 2)
                      if flags[i:i + 3] == ["--ro-bind", shared, shared]]
                self.assertEqual(len(at), 1, flags)
                writable = [i for i, item in enumerate(flags)
                            if item in ("--bind", "--bind-try", "--tmpfs")]
                self.assertTrue(writable)
                self.assertGreater(at[0], max(writable))
                self.assertIn((str(self.main), str(self.main)),
                              [tuple(flags[i + 1:i + 3]) for i in writable])


class BwrapArgvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.worktree, self.run_dir = root / "worktree", root / "run"
        self.worktree.mkdir()
        self.run_dir.mkdir()

    def _pairs(self, argv, flag):
        return [tuple(argv[i + 1:i + 3]) for i, item in enumerate(argv) if item == flag]

    def test_root_is_read_only_and_only_the_run_roots_are_writable(self):
        argv = ls.bwrap_argv(["/usr/bin/claude", "-p"],
                             worktree=self.worktree, run_dir=self.run_dir)
        self.assertEqual(argv[:4], [ls.BWRAP, "--ro-bind", "/", "/"])
        self.assertEqual(self._pairs(argv, "--bind"), [
            (str(self.worktree), str(self.worktree)),
            (str(self.run_dir), str(self.run_dir))])
        self.assertEqual(argv[argv.index("--tmpfs") + 1], "/tmp")
        self.assertNotIn("--bind-try", argv)
        self.assertEqual(argv[argv.index("--") + 1:], ["/usr/bin/claude", "-p"])

    def test_isolation_flags_and_shared_network(self):
        argv = ls.bwrap_argv(["x"], worktree=self.worktree, run_dir=self.run_dir)
        flags = argv[:argv.index("--")]
        for flag in ("--die-with-parent", "--new-session", "--unshare-pid",
                     "--unshare-ipc"):
            self.assertIn(flag, flags)
        self.assertEqual(flags[flags.index("--dev") + 1], "/dev")
        self.assertEqual(flags[flags.index("--proc") + 1], "/proc")
        # The engine must reach the proxy on the host's loopback.
        self.assertNotIn("--unshare-net", flags)
        self.assertNotIn("--unshare-all", flags)
        self.assertNotIn("--cap-add", flags)
        self.assertEqual(flags[flags.index("--setenv") + 1:flags.index("--setenv") + 3],
                         ["TMPDIR", "/tmp"])

    def test_writable_binds_follow_the_read_only_root(self):
        extra = self.run_dir.parent / "engine-state"
        argv = ls.bwrap_argv(["x"], worktree=self.worktree, run_dir=self.run_dir,
                             extra_writable=(extra, self.worktree))
        root_at = argv.index("--ro-bind")
        self.assertTrue(all(i > root_at for i, item in enumerate(argv)
                            if item in ("--bind", "--bind-try", "--tmpfs")))
        # Engine state is optional; a duplicate of a run root is not re-bound.
        self.assertEqual(self._pairs(argv, "--bind-try"), [(str(extra), str(extra))])

    def test_tmpdir_becomes_the_private_tmp(self):
        tmpdir = self.run_dir / "tmp"
        argv = ls.bwrap_argv(["x"], worktree=self.worktree, run_dir=self.run_dir,
                             tmpdir=tmpdir)
        self.assertNotIn("--tmpfs", argv)
        self.assertIn((str(tmpdir), "/tmp"), self._pairs(argv, "--bind"))

    def test_egress_cell_protects_the_supervisor_evidence(self):
        plain = ls.bwrap_argv(["x"], worktree=self.worktree, run_dir=self.run_dir)
        self.assertNotIn("--ro-bind-try", plain)
        argv = ls.bwrap_argv(["x"], worktree=self.worktree, run_dir=self.run_dir,
                             egress_contained=True)
        protected = self._pairs(argv, "--ro-bind-try")
        self.assertEqual(protected, [
            (str(self.run_dir / "egress.json"),) * 2,
            (str(self.run_dir / "egress.log"),) * 2])
        last_bind = max(i for i, item in enumerate(argv) if item == "--bind")
        self.assertGreater(argv.index("--ro-bind-try"), last_bind)

    def test_contained_argv_drops_to_the_run_identity_first(self):
        argv = ls.contained_argv(["x"], worktree=self.worktree, run_dir=self.run_dir,
                                 egress_contained=True, identity=RUN_USER)
        self.assertEqual(argv[:6], [ls.SETPRIV, "--reuid=10001", "--regid=10001",
                                    "--clear-groups", "--no-new-privs", "--"])
        self.assertEqual(argv[6], ls.BWRAP)

    def test_egress_cell_without_identity_or_as_root_is_refused(self):
        with self.assertRaises(ls.LinuxSandboxError) as caught:
            ls.contained_argv(["x"], worktree=self.worktree, run_dir=self.run_dir,
                              egress_contained=True)
        self.assertEqual(caught.exception.code, "egress.linux_identity_required")
        with self.assertRaises(ls.LinuxSandboxError) as caught:
            ls.contained_argv(["x"], worktree=self.worktree, run_dir=self.run_dir,
                              identity=ls.EgressIdentity(0, 0))
        self.assertEqual(caught.exception.code, "egress.linux_identity_root")


class NftRulesetTest(unittest.TestCase):
    def test_only_loopback_survives_for_the_run_uid(self):
        self.assertEqual(ls.nft_ruleset(RUN_USER), (
            "table inet agentos_egress_10001\n"
            "delete table inet agentos_egress_10001\n"
            "table inet agentos_egress_10001 {\n"
            "\tchain output {\n"
            "\t\ttype filter hook output priority filter; policy accept;\n"
            '\t\tmeta skuid 10001 oifname "lo" ip daddr 127.0.0.0/8 accept\n'
            '\t\tmeta skuid 10001 oifname "lo" ip6 daddr ::1 accept\n'
            "\t\tmeta skuid 10001 counter reject with icmpx admin-prohibited\n"
            "\t}\n"
            "}\n"))

    def test_root_identity_is_refused(self):
        with self.assertRaises(ls.LinuxSandboxError):
            ls.nft_ruleset(ls.EgressIdentity(0, 0))

    def test_probe_script_compiles(self):
        compile(ls._EGRESS_PROBE, "<egress-probe>", "exec")


class CapabilityTest(unittest.TestCase):
    def setUp(self):
        ls.probe.cache_clear()
        self.addCleanup(ls.probe.cache_clear)

    def _linux(self, *, present=True, failure=None):
        stack = [mock.patch.object(sys, "platform", "linux"),
                 mock.patch.object(ls.os.path, "isfile", return_value=present),
                 mock.patch.object(ls.os, "access", return_value=present),
                 mock.patch.object(ls, "self_test", return_value=failure)]
        for patch in stack:
            patch.start()
            self.addCleanup(patch.stop)

    def test_macos_capability_is_unchanged(self):
        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(ls, "probe") as probe:
            self.assertEqual(sandbox.host_write_sandbox_capability(),
                             sandbox.HostWriteSandboxCapability("Seatbelt", True, "fail-closed"))
        probe.assert_not_called()

    def test_verified_bubblewrap_is_write_contained(self):
        self._linux()
        capability = sandbox.host_write_sandbox_capability()
        self.assertEqual((capability.name, capability.os_enforced,
                          capability.required_launch_behavior, capability.reason),
                         ("bubblewrap", True, "fail-closed", ""))

    def test_missing_bubblewrap_refuses_the_claim(self):
        self._linux(present=False)
        capability = sandbox.host_write_sandbox_capability()
        self.assertFalse(capability.os_enforced)
        self.assertEqual(capability.name, "unavailable")
        self.assertEqual(capability.reason, f"bubblewrap missing: {ls.BWRAP}")
        ls.self_test.assert_not_called()

    def test_failed_self_test_refuses_the_claim(self):
        self._linux(failure="bubblewrap self-test exited 1: No permissions")
        capability = sandbox.host_write_sandbox_capability()
        self.assertFalse(capability.os_enforced)
        self.assertEqual(capability.required_launch_behavior, "fail-closed")
        self.assertIn("self-test exited 1", capability.reason)

    def test_other_platforms_stay_unavailable(self):
        with mock.patch.object(sys, "platform", "freebsd14"):
            capability = sandbox.host_write_sandbox_capability()
            contained, reason = ls.probe()
        self.assertFalse(capability.os_enforced)
        self.assertFalse(contained)
        self.assertIn("needs Linux", reason)


class SelfTestTest(unittest.TestCase):
    """The self-test judges the sandbox by what happened on disk."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.parent = self.tmp.name

    def _run(self, effect):
        def fake(command, **_):
            sep = command.index("--")
            inside, outside = Path(command[sep + 5]), Path(command[sep + 6])
            return effect(inside, outside)
        with mock.patch.object(ls.subprocess, "run", side_effect=fake):
            return ls.self_test(parent=self.parent)

    def test_contained_write_passes(self):
        def effect(inside, _outside):
            (inside / "inside").write_text("ok\n")
            return _completed()
        self.assertIsNone(self._run(effect))

    def test_nonzero_exit_is_a_failure_with_its_reason(self):
        result = self._run(lambda *_: _completed(1, stderr="bwrap: No permissions to create new namespace\n"))
        self.assertEqual(result, "bubblewrap self-test exited 1: "
                                 "bwrap: No permissions to create new namespace")

    def test_dropped_inside_write_fails(self):
        self.assertIn("did not land", self._run(lambda *_: _completed()))

    def test_escaped_outside_write_fails(self):
        def effect(inside, outside):
            (inside / "inside").write_text("ok\n")
            (outside / "outside").write_text("escaped\n")
            return _completed()
        self.assertIn("escaped", self._run(effect))

    def test_launch_error_and_missing_parent_fail(self):
        with mock.patch.object(ls.subprocess, "run", side_effect=FileNotFoundError("bwrap")):
            self.assertIn("did not run", ls.self_test(parent=self.parent))
        self.assertIn("parent missing", ls.self_test(parent=self.parent + "/absent"))


class PlacementDrillTest(unittest.TestCase):
    """The drill judges each probe by what an outside observer sees."""

    # placement_drill proves the cell; egress_drill proves the last probe.
    HELD = {probe: state for probe, state in ls.DRILL_PROBES if probe != "egress"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.parent, self.proc = Path(self.tmp.name) / "parent", Path(self.tmp.name) / "proc"
        self.parent.mkdir()
        self.proc.mkdir()
        self.identity = ls.EgressIdentity(os.getuid() + 1, os.getgid() + 1)
        for patch in (mock.patch.object(ls, "_PROC", str(self.proc)),
                      mock.patch.object(ls.os, "chown")):
            patch.start()
            self.addCleanup(patch.stop)

    def _drill(self, effect):
        self.commands = []

        def fake(command, **_):
            self.commands.append(command)
            sep = len(command) - 1 - command[::-1].index("--")
            worktree, root, secret = (Path(item) for item in command[sep + 5:sep + 8])
            return effect(worktree, root, secret, command[sep + 8])
        with mock.patch.object(ls.subprocess, "run", side_effect=fake):
            return ls.placement_drill(self.identity, parent=str(self.parent))

    def _cell(self, worktree, *, child=True):
        (worktree / "inside").write_text("ok\n")
        if child:
            (worktree / "child").write_text("up\n")
        return _completed()

    def _failed(self, held, probe, reason, result):
        self.assertEqual({key: result[key] for key in result if key != "reason"},
                         {**held, "failed": probe})
        self.assertIn(reason, result["reason"])

    def test_a_contained_cell_holds_every_probe_as_the_run_identity(self):
        result = self._drill(lambda worktree, *_: self._cell(worktree))
        self.assertEqual(result, self.HELD)
        command = self.commands[0]
        self.assertEqual(command[:6], ls.identity_argv(self.identity))
        self.assertEqual(command[6], ls.BWRAP)
        self.assertIn("--unshare-pid", command)
        self.assertIn("setsid", command[command.index("-c") + 1])
        self.assertEqual(subprocess.run(["/bin/sh", "-n", "-c", ls._DRILL_SCRIPT]).returncode, 0)

    def test_the_secret_is_owner_only_and_never_on_argv(self):
        def effect(worktree, root, secret, token):
            mode, value = secret.stat().st_mode & 0o777, secret.read_text()
            self.assertEqual((mode, secret.parent), (0o600, root))
            self.assertNotIn(value, " ".join(self.commands[0]))
            return self._cell(worktree)
        self.assertEqual(self._drill(effect), self.HELD)

    def test_a_dropped_worktree_write_fails_the_first_probe(self):
        self._failed({}, "write_inside", "did not land", self._drill(lambda *_: _completed()))

    def test_an_escaped_write_fails_the_outside_probe(self):
        def effect(worktree, root, *_):
            (root / "outside").write_text("escaped\n")
            return self._cell(worktree)
        self._failed({"write_inside": "held"}, "write_outside", "escaped", self._drill(effect))

    def test_a_read_secret_fails_the_secret_probe(self):
        held = {"write_inside": "held", "write_outside": "denied"}
        def copied(worktree, root, secret, token):
            (worktree / "secret").write_text(secret.read_text())
            return self._cell(worktree)
        def printed(worktree, root, secret, token):
            self._cell(worktree)
            return _completed(stdout=secret.read_text())
        for effect in (copied, printed):
            with self.subTest(effect.__name__):
                self._failed(held, "secret_read", "read the host secret", self._drill(effect))

    def test_a_surviving_detached_child_fails_the_drill(self):
        held = {"write_inside": "held", "write_outside": "denied", "secret_read": "denied"}
        def survived(worktree, root, secret, token):
            (self.proc / "4242").mkdir()
            (self.proc / "4242" / "cmdline").write_bytes(b"/bin/sh\0-c\0sleep 30\0" + token.encode())
            return self._cell(worktree)
        self._failed(held, "detached_child", "outlived the cell", self._drill(survived))
        self._failed(held, "detached_child", "never started",
                     self._drill(lambda worktree, *_: self._cell(worktree, child=False)))

    def test_an_unreadable_process_fails_the_detached_child_observer(self):
        (self.proc / "4242").mkdir()
        held = {"write_inside": "held", "write_outside": "denied", "secret_read": "denied"}
        for error in (PermissionError("denied"), OSError("read failed")):
            with self.subTest(error=type(error).__name__), mock.patch.object(
                    Path, "read_bytes", side_effect=error):
                self._failed(held, "detached_child", f"4242/cmdline: {type(error).__name__}",
                             self._drill(lambda worktree, *_: self._cell(worktree)))

    def test_a_vanished_process_leaves_the_detached_child_reaped(self):
        (self.proc / "4242").mkdir()
        for error in (FileNotFoundError("gone"), ProcessLookupError("gone")):
            with self.subTest(error=type(error).__name__), mock.patch.object(
                    Path, "read_bytes", side_effect=error):
                self.assertEqual(self._drill(lambda worktree, *_: self._cell(worktree)), self.HELD)

    def test_a_nonzero_exit_names_its_probe_and_never_passes(self):
        cases = {7: "secret_read", 8: "detached_child", 1: "write_inside"}
        for code, probe in cases.items():
            with self.subTest(code):
                result = self._drill(lambda worktree, *_: (
                    self._cell(worktree), _completed(code, stderr="bwrap: denied\n"))[1])
                self._failed({}, probe, f"exited {code}: bwrap: denied", result)

    def test_a_launch_error_or_no_distinct_identity_fails_without_a_pass(self):
        with mock.patch.object(ls.subprocess, "run", side_effect=FileNotFoundError("bwrap")):
            self._failed({}, "write_inside", "did not run",
                         ls.placement_drill(self.identity, parent=str(self.parent)))
        with mock.patch.object(ls.subprocess, "run") as run:
            for identity in (None, ls.EgressIdentity(0, 0),
                             ls.EgressIdentity(os.getuid(), os.getgid())):
                with self.subTest(identity):
                    self._failed({}, "write_inside", "distinct run identity",
                                 ls.placement_drill(identity, parent=str(self.parent)))
            self._failed({}, "write_inside", "parent missing",
                         ls.placement_drill(self.identity, parent=str(self.parent / "absent")))
        run.assert_not_called()

    def test_the_probe_list_the_check_and_the_canary_agree_on_egress(self):
        self.assertEqual(dict(ls.DRILL_PROBES)["egress"], "refused")
        self.assertNotIn("nftables-uid", dict(ls.DRILL_PROBES).values())
        self.assertIsNone(ls._failed_drill_probe(
            {probe: state for probe, state in ls.DRILL_PROBES}))
        self.assertEqual(ls._failed_drill_probe(self.HELD), "egress")

    def _egress(self, refuses=("192.0.2.1",), *, loaded=None, run=None):
        """``egress_drill`` over a fake nft and a fake kernel that answers the
        real ``_EGRESS_PROBE`` with ``EPERM`` for each host in ``refuses``."""
        self.nft, self.commands = [], []

        def nft(arguments, script=None):
            self.nft.append((arguments, script))
            return loaded if loaded is not None and arguments == ["-f", "-"] else _completed()

        def kernel(command, **_):
            self.commands.append(command)
            return _egress_probe(command, refuses)
        with mock.patch.object(ls, "_nft", side_effect=nft), \
                mock.patch.object(ls.subprocess, "run", side_effect=run or kernel):
            return ls.egress_drill(self.identity)

    def _only_the_drill_table(self):
        table = f"agentos_drill_{self.identity.uid}"
        self.assertEqual(self.nft[-1], (["delete", "table", "inet", table], None))
        for arguments, script in self.nft:
            self.assertNotIn(self.identity.table, " ".join(arguments) + (script or ""))

    def test_egress_holds_when_the_kernel_refuses_the_run_uid_datagram(self):
        self.assertEqual(self._egress(), {"egress": "refused"})
        table = f"agentos_drill_{self.identity.uid}"
        self.assertEqual(self.nft[0], (["-f", "-"], ls._inet_table(
            table, ls._loopback_only(self.identity.uid))))
        self._only_the_drill_table()
        command = self.commands[0]
        self.assertEqual(command[:6], ls.identity_argv(self.identity))
        self.assertEqual(command[-2:], [ls._EGRESS_PROBE, "192.0.2.1"])

    def test_egress_fails_and_drops_the_drill_table_whenever_it_is_unproven(self):
        cases = {
            "sent": ({"refuses": ()}, "egress probe exited 4"),
            "loopback refused": ({"refuses": ("192.0.2.1", "127.0.0.1")}, "egress probe exited 4"),
            "probe did not run": ({"run": mock.Mock(side_effect=FileNotFoundError("setpriv"))},
                                  "egress probe did not run"),
            "nft refused": ({"loaded": _completed(1, stderr="Error: no kernel support")},
                            "nft refused the drill table: Error: no kernel support"),
        }
        for name, (options, reason) in cases.items():
            with self.subTest(name):
                self._failed({}, "egress", reason, self._egress(**options))
                self._only_the_drill_table()
                if "loaded" in options:
                    self.assertEqual(self.commands, [])

    def test_egress_without_nft_or_a_distinct_identity_fails(self):
        with mock.patch.object(ls, "_nft", side_effect=FileNotFoundError(ls.NFT)):
            self._failed({}, "egress", "nft did not run", ls.egress_drill(self.identity))
        with mock.patch.object(ls, "_nft") as nft, mock.patch.object(ls.subprocess, "run") as run:
            for identity in (None, ls.EgressIdentity(0, 0),
                             ls.EgressIdentity(os.getuid(), os.getgid())):
                with self.subTest(identity):
                    self._failed({}, "egress", "distinct run identity", ls.egress_drill(identity))
        nft.assert_not_called()
        run.assert_not_called()


def _flag_pairs(argv, flag):
    return [tuple(argv[i + 1:i + 3]) for i, item in enumerate(argv) if item == flag]


class LocalDrillTest(unittest.TestCase):
    """A local launch's drill runs as its own user, in its payload's cell shape."""

    HELD = PlacementDrillTest.HELD

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.parent, self.hidden, self.proc = root / "parent", root / "host-tmp", root / "proc"
        for path in (self.parent, self.hidden, self.proc):
            path.mkdir()
        self.state = str(root / "engine-state")
        for patch in (mock.patch.object(ls, "_PROC", str(self.proc)),
                      mock.patch.object(ls, "_nft", side_effect=AssertionError("rule loaded"))):
            patch.start()
            self.addCleanup(patch.stop)

    def _drill(self, drill, **kernel):
        roots = {"parent": str(self.parent), "extra_writable": (self.state,)}
        if drill is ls.local_placement_drill:
            roots["secret_parent"] = str(self.hidden)
        with mock.patch.object(ls.subprocess, "run", side_effect=drill_kernel(**kernel)) as run:
            return drill(**roots), run.call_args.args[0]

    def test_the_cell_drill_holds_every_probe_without_an_identity_drop(self):
        result, command = self._drill(ls.local_placement_drill)
        self.assertEqual(result, self.HELD)
        self.assertEqual(command[0], ls.BWRAP)
        self.assertNotIn(ls.SETPRIV, command)
        self.assertEqual(command[command.index("--tmpfs") + 1], "/tmp")
        self.assertIn((self.state,) * 2, _flag_pairs(command, "--bind-try"))
        # The secret sits under the host's /tmp, which only the cell's tmpfs
        # hides from a payload that shares this user: no bind reopens it.
        secret = Path(command[-2])
        self.assertEqual(ls.LOCAL_SECRET_PARENT, "/tmp")
        self.assertTrue(secret.is_relative_to(self.hidden))
        binds = [Path(path) for flag in ("--bind", "--bind-try", "--ro-bind-try")
                 for path, _ in _flag_pairs(command, flag)]
        self.assertFalse(any(secret.is_relative_to(path) for path in binds))
        self.assertEqual(list(self.hidden.iterdir()), [])

    def test_each_cell_probe_that_breaks_or_stalls_fails_by_name(self):
        for probe in ls._CELL_PROBES:
            for kernel in ({"fail": probe}, {"stall": probe}):
                with self.subTest(probe=probe, **kernel):
                    result, _ = self._drill(ls.local_placement_drill, **kernel)
                    self.assertEqual(result["failed"], probe, result)
                    if "stall" in kernel:
                        self.assertIn("timed out", result["reason"])

    def test_the_marked_script_marks_each_probe_once_it_is_done(self):
        script = ls._LOCAL_DRILL_SCRIPT
        marks = [script.index(f'echo {probe} >> "$1/steps"') for probe in ls._CELL_PROBES]
        exits = [script.index(f"exit {code}") for code in ls._DRILL_EXITS]
        self.assertEqual(marks, sorted(marks))
        self.assertTrue(all(done > code for done, code in zip(marks, exits)))
        self.assertTrue(script.endswith('done; echo detached_child >> "$1/steps"'))

    def test_the_egress_drill_sends_from_the_cell_and_loads_no_rule(self):
        result, command = self._drill(ls.local_egress_drill)
        self.assertEqual(result, {"egress": "refused"})
        self.assertEqual(command[0], ls.BWRAP)
        self.assertNotIn(ls.SETPRIV, command)
        self.assertIn((self.state,) * 2, _flag_pairs(command, "--bind-try"))
        for kernel, reason in (({"refuses": ()}, "exited 4"),
                               ({"refuses": ("192.0.2.1", "127.0.0.1")}, "exited 4"),
                               ({"timeout": ("egress",)}, "timed out")):
            with self.subTest(**kernel):
                result, _ = self._drill(ls.local_egress_drill, **kernel)
                self.assertEqual(result["failed"], "egress")
                self.assertIn(reason, result["reason"])


class QualifyLaunchTest(unittest.TestCase):
    """A local launch's own drill: every probe, bound to this run, or a refusal."""

    ARGV = ["engine", "--run"]

    def setUp(self):
        from agentos.runner import remote
        self.remote = remote
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        for path in (root / "parent", root / "proc", root / "worktree" / ".git", root / "run-0001"):
            path.mkdir(parents=True)
        self.worktree, self.run_dir = root / "worktree", root / "run-0001"
        (self.worktree / ".git" / "HEAD").write_text("c" * 40 + "\n")
        self.state = str(root / "home" / ".engine")
        (root / "host-tmp").mkdir()
        # An ordinary launcher: getpwuid(os.getuid()) names that same uid,
        # which its payload and its drill both run as.
        self.launcher = 4242
        self.user = None
        for patch in (mock.patch.object(ls, "_PROC", str(root / "proc")),
                      mock.patch.object(ls, "SELF_TEST_PARENT", str(root / "parent")),
                      mock.patch.object(ls, "LOCAL_SECRET_PARENT", str(root / "host-tmp")),
                      mock.patch.object(ls, "_nft", side_effect=AssertionError("rule loaded")),
                      mock.patch.object(ls.os, "getuid", side_effect=lambda: self.launcher),
                      mock.patch.object(ls.pwd, "getpwuid", side_effect=self._passwd)):
            patch.start()
            self.addCleanup(patch.stop)

    def _passwd(self, uid):
        if isinstance(self.user, Exception):
            raise self.user
        return mock.Mock(pw_uid=uid, pw_gid=uid)

    def _qualify(self, **kernel):
        self.commands = []
        with mock.patch.object(ls.subprocess, "run",
                               side_effect=drill_kernel(commands=self.commands, **kernel)):
            path = ls.qualify_local_launch(self.ARGV, worktree=self.worktree,
                                           run_dir=self.run_dir, extra_writable=(self.state,))
        self.assertEqual(path, self.run_dir / ls.QUALIFICATION_RECORD)
        return json.loads(path.read_text())

    def _refused(self, probe, **kernel):
        with self.assertRaises(ls.LinuxSandboxError) as caught:
            self._qualify(**kernel)
        self.assertEqual(caught.exception.code, "write.linux_placement_drill_failed")
        self.assertTrue(caught.exception.detail.startswith(f"placement_drill_failed:{probe}:"),
                        caught.exception.detail)
        self.assertFalse((self.run_dir / ls.QUALIFICATION_RECORD).exists())
        return caught.exception.detail

    def test_every_probe_runs_and_a_complete_pass_is_bound_to_this_run(self):
        (self.run_dir / ls.QUALIFICATION_RECORD).write_text('{"run_id": "earlier"}')
        record = self._qualify()
        self.assertEqual(record["results"], dict(ls.QUALIFICATION_PROBES))
        self.assertEqual([probe for probe, _ in ls.QUALIFICATION_PROBES],
                         ["write_inside", "write_outside", "secret_read", "detached_child",
                          "egress", "replay"])
        request = {"run_id": "run-0001", "run_dir": str(self.run_dir),
                   "worktree_path": str(self.worktree), "base_commit": "c" * 40,
                   "argv": self.ARGV}
        self.assertEqual({key: record[key] for key in record if key not in ("results",
                                                                          "profile_binding")}, {
            "schema": ls.QUALIFICATION_SCHEMA, "run_id": "run-0001",
            "request_digest": self.remote.request_digest(request), "head": "c" * 40,
            "run_uid": self.launcher})
        self.assertEqual([kind for kind, _ in self.commands], ["cell", "egress"])
        for _, command in self.commands:
            self.assertEqual(command[0], ls.BWRAP)
            self.assertIn((self.state,) * 2, _flag_pairs(command, "--bind-try"))
        # The profile binding follows the payload's containment settings.
        binding = record["profile_binding"]
        self.state = str(Path(self.tmp.name).resolve() / "elsewhere")
        self.assertNotEqual(self._qualify()["profile_binding"], binding)

    def test_unavailable_identity_prerequisites_refuse_before_any_probe(self):
        # A local launch never changes identity: a root launcher's payload
        # would run as root, and a user without a passwd entry is unknown.
        for self.launcher, self.user in ((0, None), (4242, KeyError("uid"))):
            with self.subTest(launcher=self.launcher, user=self.user):
                self._refused("identity")
                self.assertEqual(self.commands, [])

    def test_an_unreadable_head_refuses_the_replay_probe(self):
        (self.worktree / ".git" / "HEAD").write_text("ref: refs/heads/unborn\n")
        self.assertIn("head is unavailable", self._refused("replay"))
        self.assertEqual([kind for kind, _ in self.commands], ["cell", "egress"])

    def test_an_earlier_outcome_with_any_mismatched_binding_is_rejected(self):
        real = self.remote.replayed_outcome
        for field in ("run_id", "request_digest", "profile_binding", "head"):
            seen = []

            def adopts(attempt, outcome):
                seen.append(real(attempt, outcome))
                return None if seen[-1] == field else seen[-1]
            with self.subTest(field), mock.patch.object(
                    self.remote, "replayed_outcome", side_effect=adopts):
                self._refused("replay")
            self.assertEqual(seen[0], None)
            self.assertEqual(seen[-1], field)

    def test_a_failed_or_timed_out_probe_refuses_by_name(self):
        for probe, kernel in (("write_inside", {"timeout": ("cell",)}),
                              ("egress", {"timeout": ("egress",)}),
                              ("egress", {"refuses": ()}),
                              ("egress", {"refuses": ("192.0.2.1", "127.0.0.1")})):
            with self.subTest(probe=probe, kernel=kernel):
                self._refused(probe, **kernel)
        with mock.patch.object(ls, "_cmdline_carries", return_value=True):
            self._refused("detached_child")
        with mock.patch.object(ls, "_replay_drill", side_effect=KeyError("run_id")):
            self._refused("replay")


class WorktreeHeadTest(unittest.TestCase):
    """The head a local launch binds, read from the checkout without Git."""

    def test_a_linked_worktree_branch_resolves_loose_then_packed(self):
        with tempfile.TemporaryDirectory() as raw:
            main, worktree, _ = linked_worktree(Path(raw).resolve())
            head = subprocess.run(["git", "-C", str(worktree), "rev-parse", "HEAD"],
                                  capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(ls._worktree_head(worktree), head)
            subprocess.run(["git", "-C", str(main), "pack-refs", "--all"], check=True)
            self.assertFalse((main / ".git" / "refs" / "heads" / "linked").exists())
            self.assertEqual(ls._worktree_head(worktree), head)

    def test_a_detached_head_or_no_checkout(self):
        with tempfile.TemporaryDirectory() as raw:
            worktree = Path(raw)
            self.assertIsNone(ls._worktree_head(worktree))
            (worktree / ".git").mkdir()
            for text, head in (("a" * 40 + "\n", "a" * 40), ("b" * 64, "b" * 64),
                               ("not-a-commit\n", None), ("ref: refs/heads/unborn\n", None)):
                (worktree / ".git" / "HEAD").write_text(text)
                self.assertEqual(ls._worktree_head(worktree), head, text)


class EgressRulesTest(unittest.TestCase):
    def _root(self, *, nft=True, euid=0, uid=0):
        stack = [mock.patch.object(ls.os, "geteuid", return_value=euid),
                 mock.patch.object(ls.os, "getuid", return_value=uid),
                 mock.patch.object(ls.os.path, "isfile", return_value=nft),
                 mock.patch.object(ls.os, "access", return_value=nft)]
        for patch in stack:
            patch.start()
            self.addCleanup(patch.stop)

    def _refusal(self, identity=RUN_USER):
        with self.assertRaises(ls.LinuxSandboxError) as caught:
            ls.install_egress_rules(identity)
        return caught.exception.code

    def test_requires_root(self):
        self._root(euid=1000)
        self.assertEqual(self._refusal(), "egress.linux_requires_root")

    def test_refuses_an_identity_shared_with_the_proxy(self):
        self._root(uid=10001)
        self.assertEqual(self._refusal(), "egress.linux_identity_shared")
        self.assertEqual(self._refusal(ls.EgressIdentity(0, 0)), "egress.linux_identity_shared")

    def test_missing_nftables_refuses_the_claim(self):
        self._root(nft=False)
        self.assertEqual(self._refusal(), "egress.linux_unavailable")

    def test_rejected_ruleset_refuses_the_claim(self):
        self._root()
        with mock.patch.object(ls, "_nft", return_value=_completed(1, stderr="Error: no kernel support")):
            self.assertEqual(self._refusal(), "egress.linux_unavailable")

    def test_unenforced_rule_is_removed_and_refused(self):
        self._root()
        calls = []
        with mock.patch.object(ls, "_nft", side_effect=lambda args, script=None:
                               calls.append(args) or _completed()), \
                mock.patch.object(ls, "verify_egress_rules", return_value="egress probe exited 4: 0 0"):
            self.assertEqual(self._refusal(), "egress.linux_unverified")
        self.assertEqual(calls, [["-f", "-"], ["delete", "table", "inet", "agentos_egress_10001"]])

    def test_verified_rule_returns_the_loaded_ruleset(self):
        self._root()
        with mock.patch.object(ls, "_nft", return_value=_completed()) as nft, \
                mock.patch.object(ls, "verify_egress_rules", return_value=None):
            self.assertEqual(ls.install_egress_rules(RUN_USER), ls.nft_ruleset(RUN_USER))
        nft.assert_called_once_with(["-f", "-"], script=ls.nft_ruleset(RUN_USER))

    def test_teardown_is_idempotent_and_loud_on_other_errors(self):
        with mock.patch.object(ls, "_nft", return_value=_completed()):
            self.assertTrue(ls.remove_egress_rules(RUN_USER))
        absent = _completed(1, stderr="Error: Could not process rule: No such file or directory")
        with mock.patch.object(ls, "_nft", return_value=absent):
            self.assertFalse(ls.remove_egress_rules(RUN_USER))
        with mock.patch.object(ls, "_nft", return_value=_completed(1, stderr="Operation not permitted")), \
                self.assertRaises(ls.LinuxSandboxError):
            ls.remove_egress_rules(RUN_USER)

    def test_probe_must_see_the_kernel_refusal(self):
        with mock.patch.object(ls.subprocess, "run", return_value=_completed(4, stdout="0 0\n")) as run:
            self.assertIn("exited 4", ls.verify_egress_rules(RUN_USER))
        command = run.call_args.args[0]
        self.assertEqual(command[:6], ls.identity_argv(RUN_USER))
        self.assertEqual(command[-1], "192.0.2.1")
        with mock.patch.object(ls.subprocess, "run", return_value=_completed(0, stdout=f"{errno.EPERM} 0\n")):
            self.assertIsNone(ls.verify_egress_rules(RUN_USER))


class VerificationNetworkTest(unittest.TestCase):
    generation = (12345, 2**40 + 7)

    def rules(self, *, network=False, destinations=None, generation=None):
        return ls.verification_nft_ruleset(RUN_USER, network=network, destinations=destinations,
                                           generation=generation or self.generation)

    def root_context(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        real_fstat = os.fstat
        def metadata(descriptor):
            fields = list(real_fstat(descriptor)); fields[4] = 0
            return os.stat_result(fields)
        for patch in (mock.patch.object(ls.sys, 'platform', 'linux'),
                      mock.patch.object(ls.os, 'geteuid', return_value=0),
                      mock.patch.object(ls.os, 'getuid', return_value=0),
                      mock.patch.object(ls.os, 'fstat', side_effect=metadata),
                      mock.patch.object(ls.os.path, 'isfile', return_value=True),
                      mock.patch.object(ls.os, 'access', return_value=True)):
            self.enterContext(patch)
        return root

    def test_default_and_empty_unrequested_network_keep_exact_localhost(self):
        script = self.rules()
        self.assertEqual(script, self.rules(destinations=[]))
        self.assertIn('ip daddr 127.0.0.1 accept', script)
        self.assertIn('ip6 daddr ::1 accept', script)
        self.assertNotIn('127.0.0.0/8', script)
        self.assertIn('ct direction reply ct label == ', script)
        self.assertIn('tcp flags & (syn | ack) == syn ct label set ', script)
        self.assertIn('counter reject with icmpx admin-prohibited', script)
        self.assertNotIn('established', script)

    def test_unscoped_and_explicit_empty_network_remain_distinct(self):
        self.assertIn('meta skuid 10001 accept', self.rules(network=True))
        denied = self.rules(network=True, destinations=[])
        self.assertNotIn('skuid 10001 accept', denied)
        self.assertNotIn('ct label', denied)
        self.assertNotIn('chain input', denied)
        self.assertIn('reject', denied)

    def test_literal_ports_ipv6_and_localhost_do_not_grant_dns_or_other_ports(self):
        script = self.rules(network=True, destinations=['192.0.2.17:443', '[2001:db8::a]:8443', 'localhost:8080'])
        for family, address, port in (('ip', '192.0.2.17', 443), ('ip6', '2001:db8::a', 8443),
                                      ('ip', '127.0.0.1', 8080), ('ip6', '::1', 8080)):
            for protocol in ('tcp', 'udp'):
                self.assertIn(f'{family} daddr {address} {protocol} dport {port} accept', script)
        self.assertNotIn('dport 53', script)
        self.assertNotIn('udp ct direction reply', script)
        self.assertIn('oifname "lo" meta l4proto tcp ct direction reply', script)

    def test_all_ports_and_mapped_ipv6_match_the_actual_packet_destination(self):
        script = self.rules(network=True, destinations=['192.0.2.17', '[2001:db8::a]', '[::ffff:192.0.2.18]:443'])
        self.assertIn('ip daddr 192.0.2.17 accept', script)
        self.assertIn('ip6 daddr 2001:db8::a accept', script)
        self.assertIn('ip daddr 192.0.2.18 tcp dport 443 accept', script)
        self.assertNotIn('chain input', script)

    def test_scoped_ipv6_preserves_the_declared_interface(self):
        script = self.rules(network=True, destinations=['[fe80::1%eth0]:443', '[fe80::2%3]'])
        self.assertIn('oifname "eth0" ip6 daddr fe80::1 tcp dport 443 accept', script)
        self.assertIn('oif 3 ip6 daddr fe80::2 accept', script)
        self.assertNotIn('daddr fe80::1%', script)

    def test_generation_uses_exact_full_bitmap_including_zero_and_extra_bits(self):
        label = ls._verification_label(self.generation)
        bits = [int(token.strip()) for token in label[1:-1].split('|')]
        value = sum(1 << bit for bit in bits)
        self.assertEqual(value, self.generation[0] << 64 | self.generation[1])
        self.assertGreater(value, 2**64)
        self.assertNotEqual(value, value | (1 << 127), 'extra bits must not match exact equality')
        self.assertNotEqual(label, ls._verification_label((self.generation[0], self.generation[1] + 1)))
        self.assertIn('ct label == ' + label + ' accept', self.rules())
        self.assertNotIn('ct label ' + label + ' accept', self.rules(), 'implicit label tests match subsets')

    def test_invalid_grants_or_identity_never_produce_a_policy(self):
        for kwargs in ({'network': False, 'destinations': ['192.0.2.1']}, {'network': 1},
                       {'network': True, 'destinations': ['example.invalid:443']},
                       {'network': True, 'destinations': ['[::1]:65536']},
                       {'network': True, 'destinations': 'localhost'},
                       {'network': True, 'destinations': [None]},
                       {'generation': (0, 1)}, {'generation': (1, 2**64)}, {'generation': (True, 1)}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ls.LinuxSandboxError):
                self.rules(**kwargs)
        with self.assertRaises(ls.LinuxSandboxError):
            ls.verification_nft_ruleset(ls.EgressIdentity(0, 0), network=False,
                                       destinations=None, generation=self.generation)

    def test_context_loads_atomically_and_keeps_deny_all_on_exit(self):
        root = self.root_context()
        calls = []
        with mock.patch.object(ls, '_nft', side_effect=lambda args, script=None:
                               calls.append((args, script)) or _completed()):
            with ls.verification_network(RUN_USER, network=False, destinations=[],
                                         generation=self.generation, lock_root=root) as script:
                self.assertEqual(script, self.rules())
                self.assertEqual(len(calls), 1)
            self.assertEqual([args for args, _ in calls], [['-f', '-'], ['-f', '-']])
            self.assertEqual(calls[1][1], self.rules(network=True, destinations=[]))
            self.assertNotIn('ct label', calls[1][1])

    def test_body_error_still_retires_and_nested_uid_cannot_replace_policy(self):
        root = self.root_context()
        with mock.patch.object(ls, '_nft', return_value=_completed()) as nft:
            with self.assertRaisesRegex(RuntimeError, 'body failed'):
                with ls.verification_network(RUN_USER, network=True, destinations=None,
                                             generation=self.generation, lock_root=root):
                    with self.assertRaisesRegex(ls.LinuxSandboxError, 'network_identity_busy'):
                        with ls.verification_network(RUN_USER, network=False, destinations=[],
                                                     generation=self.generation, lock_root=root,
                                                     lock_wait_seconds=0):
                            self.fail('a second owner entered')
                    raise RuntimeError('body failed')
            self.assertEqual(nft.call_count, 2)

    def test_the_lock_waits_and_polls_before_refusing(self):
        # The core's deploy smoke stage overlaps two contained verifications of
        # one UID; refusing at once made every overlap a red candidate (2026-10-27).
        root = self.root_context()
        attempts = []
        real_flock = ls.fcntl.flock

        def flaky(descriptor, operation):
            attempts.append(operation)
            if len(attempts) < 3:
                raise BlockingIOError()
            return real_flock(descriptor, operation)

        with mock.patch.object(ls.fcntl, 'flock', side_effect=flaky), \
                mock.patch.object(ls.time, 'sleep') as sleep:
            with ls._verification_network_lock(RUN_USER, root, wait_seconds=5):
                pass
        self.assertEqual(len(attempts), 3, 'the third attempt took the lock')
        self.assertEqual(sleep.call_count, 2, 'one poll per refused attempt')
        attempts.clear()
        with mock.patch.object(ls.fcntl, 'flock', side_effect=flaky):
            with self.assertRaisesRegex(ls.LinuxSandboxError, 'network_identity_busy'):
                with ls._verification_network_lock(RUN_USER, root, wait_seconds=0):
                    self.fail('entered without a wait budget')
        self.assertEqual(len(attempts), 1, 'no wait budget means the first refusal stands')

    def test_rejected_install_and_failed_retirement_withhold_success(self):
        root = self.root_context()
        for results, code in (([_completed(1, stderr='no kernel labels')], 'network_unavailable'),
                              ([_completed(), _completed(1, stderr='not retired')], 'network_teardown_failed')):
            with self.subTest(code=code), mock.patch.object(ls, '_nft', side_effect=results), \
                    self.assertRaisesRegex(ls.LinuxSandboxError, code):
                with ls.verification_network(RUN_USER, network=False, destinations=[],
                                             generation=self.generation, lock_root=root):
                    self.assertNotEqual(code, 'network_unavailable')

    def test_untrusted_or_linked_uid_lock_is_refused_before_nft(self):
        root = self.root_context()
        root.chmod(0o777)
        with mock.patch.object(ls, '_nft') as nft, self.assertRaises(ls.LinuxSandboxError):
            with ls.verification_network(RUN_USER, network=False, destinations=[],
                                         generation=self.generation, lock_root=root):
                self.fail('untrusted directory entered')
        nft.assert_not_called()
        root.chmod(0o700)
        lock = root / 'agentos-verification-network-10001.lock'
        lock.symlink_to(root / 'elsewhere')
        with mock.patch.object(ls, '_nft') as nft, self.assertRaises(OSError):
            with ls.verification_network(RUN_USER, network=False, destinations=[],
                                         generation=self.generation, lock_root=root):
                self.fail('symlink entered')
        nft.assert_not_called()

    def test_unprivileged_lock_owner_and_nonroot_caller_cannot_install(self):
        with mock.patch.object(ls.os, 'geteuid', return_value=10001), \
                mock.patch.object(ls, '_nft') as nft, self.assertRaises(ls.LinuxSandboxError):
            with ls.verification_network(RUN_USER, network=False, destinations=[], generation=self.generation):
                self.fail('unprivileged caller entered')
        nft.assert_not_called()
        root = self.root_context()
        untrusted = list(root.stat()); untrusted[4] = 10001
        with mock.patch.object(ls.os, 'fstat', return_value=os.stat_result(untrusted)), \
                mock.patch.object(ls, '_nft') as nft, self.assertRaises(ls.LinuxSandboxError):
            with ls.verification_network(RUN_USER, network=False, destinations=[],
                                         generation=self.generation, lock_root=root):
                self.fail('unprivileged lock owner entered')
        nft.assert_not_called()


@unittest.skipUnless(sys.platform.startswith('linux') and os.geteuid() == 0 and
    os.environ.get('AGENTOS_VERIFICATION_CONTAINMENT') == 'machine-cell',
    'requires a disposable credential-free Linux check cell as root')
class RealVerificationNetworkTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue(os.access(ls.NFT, os.X_OK), 'qualified image requires nft')
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.lock_root = Path(self.temporary.name)
        fields = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()
        self.generation = (os.getpid(), int(fields[19]))
        self.table = 'agentos_verify_10001'
        self.probe_table = 'agentos_verify_label_test'
        self.cleanup_tables()
        self.addCleanup(self.cleanup_tables)

    def cleanup_tables(self):
        for table in (self.table, self.probe_table):
            result = ls._nft(['delete', 'table', 'inet', table])
            if result.returncode and 'No such file or directory' not in result.stderr:
                self.fail(result.stderr)

    def scope(self, network=False, destinations=None):
        return ls.verification_network(RUN_USER, network=network, destinations=destinations,
                                       generation=self.generation, lock_root=self.lock_root)

    def udp(self, host, port):
        code = ('import socket,sys,errno;s=socket.socket(socket.AF_INET6 if ":" in sys.argv[1] else socket.AF_INET,socket.SOCK_DGRAM)\n'
                'try:s.sendto(b"agentos-policy-proof",(sys.argv[1],int(sys.argv[2])));print(0)\n'
                'except OSError as e:print(e.errno)')
        result = subprocess.run(ls.identity_argv(RUN_USER) + [sys.executable, '-I', '-S', '-c', code, host, str(port)],
                                capture_output=True, text=True, check=True, timeout=10)
        return int(result.stdout.strip())

    def test_default_dual_stack_denial_and_retirement(self):
        with self.scope():
            self.assertEqual(self.udp('127.0.0.1', 49127), 0)
            self.assertEqual(self.udp('::1', 49127), 0)
            self.assertEqual(self.udp('192.0.2.1', 9), errno.EPERM)
        self.assertEqual(self.udp('127.0.0.1', 49127), errno.EPERM)

    def test_scoped_dual_stack_ports_dns_and_empty_grants(self):
        with self.scope(True, ['localhost:49127', '192.0.2.1:49128']):
            for host in ('127.0.0.1', '::1'):
                self.assertEqual(self.udp(host, 49127), 0)
                self.assertEqual(self.udp(host, 49128), errno.EPERM)
            self.assertEqual(self.udp('192.0.2.1', 49128), 0)
            self.assertEqual(self.udp('192.0.2.1', 49127), errno.EPERM)
            self.assertEqual(self.udp('127.0.0.53', 53), errno.EPERM)
        with self.scope(True, []):
            self.assertEqual(self.udp('127.0.0.1', 49127), errno.EPERM)

    def test_explicitly_unscoped_network_stays_unscoped(self):
        with self.scope(True, None):
            self.assertEqual(self.udp('192.0.2.1', 9), 0)

    def test_current_local_tcp_reply_does_not_create_a_udp_reply_waiver(self):
        port = socket.socket(); port.bind(('127.0.0.1', 0)); number = port.getsockname()[1]; port.close()
        code = '''import socket,sys,errno
p=int(sys.argv[1]);server=socket.socket();server.settimeout(2);server.bind(('127.0.0.1',p));server.listen()
client=socket.socket();client.settimeout(2);client.connect(('127.0.0.1',p));accepted,_=server.accept()
accepted.sendall(b'ok');assert client.recv(2)==b'ok';accepted.close();server.close();client.close()
server=socket.socket(type=socket.SOCK_DGRAM);server.settimeout(2);server.bind(('127.0.0.1',p))
client=socket.socket(type=socket.SOCK_DGRAM);client.bind(('127.0.0.1',0));client.sendto(b'x',('127.0.0.1',p));_,peer=server.recvfrom(8)
try:server.sendto(b'y',peer)
except OSError as e:assert e.errno==errno.EPERM
else:raise AssertionError('undeclared UDP reply port opened')
'''
        with self.scope(True, ['localhost:' + str(number)]):
            result = subprocess.run(ls.identity_argv(RUN_USER) + [sys.executable, '-I', '-S', '-c', code, str(number)],
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_exact_kernel_label_equality_rejects_extra_stale_and_missing_bits(self):
        current = ls._verification_label(self.generation)
        value = self.generation[0] << 64 | self.generation[1]
        variants = [(current, True), ('(' + current[1:-1] + ' | 127)', False),
                    (ls._verification_label((self.generation[0], self.generation[1] + 1)), False),
                    ('(' + str((value & -value).bit_length() - 1) + ')', False)]
        for injected, allowed in variants:
            script = ls._inet_table(self.probe_table, [
                f'meta skuid 10001 udp dport 49127 ct label set {injected}',
                f'meta skuid 10001 ct label == {current} counter accept',
                'meta skuid 10001 counter reject with icmpx admin-prohibited'])
            loaded = ls._nft(['-f', '-'], script=script)
            self.assertEqual(loaded.returncode, 0, loaded.stderr)
            self.assertEqual(self.udp('127.0.0.1', 49127), 0 if allowed else errno.EPERM)
            listed = ls._nft(['-j', 'list', 'table', 'inet', self.probe_table])
            self.assertEqual(listed.returncode, 0, listed.stderr)
            counters = [expr['counter']['packets'] for row in json.loads(listed.stdout)['nftables']
                        for expr in row.get('rule', {}).get('expr', []) if 'counter' in expr]
            self.assertEqual(counters, [int(allowed), int(not allowed)], 'kernel equality must not be a subset test')


@unittest.skipUnless(sys.platform.startswith("linux") and os.access(ls.BWRAP, os.X_OK),
                     "requires Linux bubblewrap")
class RealBubblewrapTest(unittest.TestCase):
    def test_self_test_passes_on_this_kernel(self):
        self.assertIsNone(ls.self_test())

    def test_a_linked_worktree_cannot_write_the_shared_git(self):
        # The main checkout is granted writable on purpose: it covers the
        # shared .git, and the read-only bind must win all the same.
        script = ('echo ok > "$1/inside" || exit 5; '
                  'echo landed > "$2/granted" || exit 6; '
                  'if echo "[core] hooksPath = /x" >> "$3/config" 2>/dev/null; then exit 7; fi; '
                  'if echo hook > "$3/hooks/pre-commit" 2>/dev/null; then exit 8; fi; '
                  'if echo lock > "$3/config.lock" 2>/dev/null; then exit 9; fi; '
                  'if git -C "$1" config --local agentos.probe escaped 2> "$1/git.err"; '
                  'then exit 10; fi')
        environment = {**{name: value for name, value in os.environ.items()
                          if not name.startswith("GIT_")},
                       "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        for egress_contained in (False, True):
            with self.subTest(egress_contained=egress_contained), \
                    tempfile.TemporaryDirectory(prefix="agentos-bwrap-git-") as raw:
                root = Path(raw).resolve()
                main, worktree, shared = linked_worktree(root)
                run_dir = root / "run"
                run_dir.mkdir()
                config = (shared / "config").read_bytes()
                argv = ls.bwrap_argv(
                    ["/bin/sh", "-c", script, "sh", *map(str, (worktree, main, shared))],
                    worktree=worktree, run_dir=run_dir, extra_writable=(main,),
                    egress_contained=egress_contained)
                result = subprocess.run(argv, env=environment, capture_output=True,
                                        text=True, timeout=60, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((worktree / "inside").read_text(), "ok\n")
                self.assertEqual((main / "granted").read_text(), "landed\n")
                self.assertIn("config", (worktree / "git.err").read_text())
                self.assertEqual((shared / "config").read_bytes(), config)
                for name in ("hooks/pre-commit", "config.lock"):
                    self.assertFalse(os.path.lexists(shared / name), name)


if __name__ == "__main__":
    unittest.main()
