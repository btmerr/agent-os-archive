"""Core and Fly worker operator commands record exactly what they would run.

A fake ``run`` stands in for ``fly``; nothing reaches the network or the core.
Local shell checks use a disposable fake psql to inspect exact arguments.
"""

import base64
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tools import operator_core


class FakeRun:
    def __init__(self, *outputs):
        self.calls = []
        self.outputs = list(outputs)

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        stdout = self.outputs.pop(0) if self.outputs else ""
        return subprocess.CompletedProcess(argv, 0, stdout, "")


def quiet(function, *args, **kwargs):
    with redirect_stdout(io.StringIO()) as out:
        code = function(*args, **kwargs)
    return code, out.getvalue()


class CoreSqlTest(unittest.TestCase):
    def captured_sql(self, sql, exit_code=0):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "readonly.dsn").write_text("fixture-dsn")
            client = root / "psql"
            client.write_text(
                f"#!{sys.executable}\nimport json,sys\n"
                "print(json.dumps(sys.argv[1:]))\n"
                f"raise SystemExit({exit_code})\n")
            client.chmod(0o700)

            def local_run(argv, **kwargs):
                return subprocess.run(shlex.split(argv[-1]), cwd=root,
                    env={**os.environ, "PATH": f"{root}:/usr/bin:/bin"}, **kwargs)

            with mock.patch.object(operator_core, "STATE", str(root)):
                code, output = quiet(operator_core.core_sql, sql, run=local_run)
            self.assertFalse((root / "escaped").exists())
            return code, json.loads(output)

    def test_sql_is_one_literal_argument_without_a_shared_script_or_startup_file(self):
        sql = "SELECT '$(touch escaped)', '`touch escaped`', '\"quoted\"';\n\\! touch escaped"
        code, argv = self.captured_sql(sql)
        self.assertEqual(code, 0)
        self.assertEqual(argv, ["-X", "-v", "ON_ERROR_STOP=1", "fixture-dsn",
                               "-At", "-F", " | ", "-c", sql])

    def test_psql_failure_is_returned_to_the_caller(self):
        code, argv = self.captured_sql("select missing_column", exit_code=7)
        self.assertEqual(code, 7)
        self.assertEqual(argv[-1], "select missing_column")

    def test_a_read_only_statement_runs_through_the_read_only_login_as_agentos(self):
        run = FakeRun("7\n")
        code, out = quiet(operator_core.core_sql, "select count(*) from agentos.missions", run=run)
        self.assertEqual((code, out), (0, "7\n"))
        argv = run.calls[0][0]
        self.assertEqual(argv[:7], ["fly", "ssh", "console", "-a", "agentos-core", "-u", "agentos"])
        self.assertIn("readonly.dsn", argv[-1])
        self.assertNotIn("admin.dsn", argv[-1])
        encoded = base64.b64encode(b"select count(*) from agentos.missions").decode()
        self.assertIn(encoded, argv[-1])

    def test_a_write_is_refused_before_anything_runs(self):
        run = FakeRun()
        for sql in ("delete from agentos.missions", "update x set y=1", "  drop table x",
                    "\\! touch escaped", "\\connect postgres"):
            with self.subTest(sql=sql):
                code, out = quiet(operator_core.core_sql, sql, run=run)
                self.assertEqual(code, 2)
                self.assertIn("refused", out)
        self.assertEqual(run.calls, [])


class StackDumpTest(unittest.TestCase):
    def test_concurrent_dumps_have_distinct_private_paths_and_cleanup(self):
        run = FakeRun("first", "second")
        quiet(operator_core.stack_dump, "worker", run=run)
        quiet(operator_core.stack_dump, "worker", run=run)
        commands = [shlex.split(argv[-1])[-1] for argv, _ in run.calls]
        self.assertNotEqual(commands[0], commands[1])
        for command in commands:
            self.assertIn("umask 077", command)
            self.assertIn("trap 'rm -f /tmp/agentos-stack-", command)
            self.assertNotIn("agentos-stacks.txt", command)

    def test_each_process_reads_its_own_pid_source(self):
        for process, needle in (("worker", "worker-heartbeat.json"), ("brain", "brain-heartbeat.json"),
                                ("serve", "--child serve")):
            with self.subTest(process=process):
                run = FakeRun("Thread 0x1 [main]\n")
                code, out = quiet(operator_core.stack_dump, process, run=run)
                self.assertEqual(code, 0)
                self.assertIn("Thread", out)
                command = run.calls[0][0][-1]
                self.assertIn(needle, command)
                self.assertIn("sys.remote_exec", command)
                self.assertIn("-u", run.calls[0][0])

    def test_an_unknown_process_is_refused(self):
        run = FakeRun()
        code, _ = quiet(operator_core.stack_dump, "postgres", run=run)
        self.assertEqual((code, run.calls), (2, []))


class CodexLoginTest(unittest.TestCase):
    def test_cancelled_busy_waiter_acknowledges_without_acquiring_later(self):
        from agentos.runner import host_lease
        lease = mock.Mock()
        lease.acquire.return_value = False
        with tempfile.TemporaryDirectory() as temporary:
            marker = Path(temporary) / "done"
            with mock.patch.object(host_lease, "HostLease", return_value=lease), \
                    mock.patch.object(sys, "argv", ["hold", "fixture", str(marker)]), \
                    mock.patch("time.sleep", side_effect=lambda _: marker.touch()):
                exec(operator_core.HOLD_PROGRAM, {})
            self.assertTrue(Path(str(marker) + ".released").exists())
        lease.acquire.assert_called_once_with(0)
        lease.release.assert_not_called()

    def test_hold_start_login_release_and_requalify_in_order(self):
        run = FakeRun("held fly-codex\n")
        requalified = []
        code, out = quiet(operator_core.codex_login, "fly-codex", app="agentos-exec-codex",
                          machine="00000000000003", run=run,
                          requalify_pool=lambda host, engine: requalified.append((host, engine)) or {"released": True})
        self.assertEqual(code, 0)
        steps = [argv for argv, _ in run.calls]
        self.assertIn(".py fly-codex /tmp/agentos-login-", steps[0][-1])
        self.assertEqual(steps[1], ["fly", "machine", "start", "00000000000003", "-a", "agentos-exec-codex"])
        self.assertIn("--pty", steps[2])
        self.assertIn("codex login --device-auth", steps[2][-1])
        self.assertIn("touch /tmp/agentos-login-", steps[3][-1])
        self.assertIn(".released", steps[3][-1])
        self.assertEqual(requalified, [("fly-codex", "codex")])
        self.assertIn("auth.openai.com/codex/device", out)

    def test_a_busy_host_is_refused_before_the_machine_starts(self):
        run = FakeRun("")
        code, out = quiet(operator_core.codex_login, "fly-codex", app="a", machine="m", run=run,
                          requalify_pool=lambda *_: self.fail("must not requalify"))
        self.assertEqual(code, 3)
        self.assertEqual(len(run.calls), 2)
        self.assertIn("touch /tmp/agentos-login-", run.calls[1][0][-1])
        self.assertIn("could not hold", out)

    def test_host_is_one_quoted_argument_and_never_part_of_a_remote_path(self):
        host = "fly-codex; touch injected"
        run = FakeRun("")
        quiet(operator_core.codex_login, host, app="a", machine="m", run=run)
        command = shlex.split(run.calls[0][0][-1])[-1]
        self.assertIn(shlex.quote(host), command)
        self.assertNotIn("done-" + host, command)
        self.assertNotIn("hold-" + host, command)

    def test_an_unconfirmed_release_prevents_requalification(self):
        run = FakeRun("held fly-codex\n")
        def failed_release(argv, **kwargs):
            result = run(argv, **kwargs)
            return subprocess.CompletedProcess(argv, 7, "", "fixture") if len(run.calls) == 4 else result
        code, out = quiet(operator_core.codex_login, "fly-codex", app="a", machine="m", run=failed_release,
                          requalify_pool=lambda *_: self.fail("must not requalify"))
        self.assertEqual(code, 7)
        self.assertIn("lease release was not confirmed", out)

    def test_failed_cleanup_is_reported_after_busy_hold_or_failed_machine_start(self):
        for busy in (True, False):
            with self.subTest(busy=busy):
                calls = []
                def run(argv, **kwargs):
                    calls.append(argv)
                    command = argv[-1]
                    if "touch /tmp/agentos-login-" in command:
                        return subprocess.CompletedProcess(argv, 7, "", "cleanup failed")
                    if argv[1:3] == ["machine", "start"]:
                        return subprocess.CompletedProcess(argv, 9, "", "start failed")
                    return subprocess.CompletedProcess(argv, 0, "" if busy else "held fly-codex\n", "")
                code, output = quiet(operator_core.codex_login, "fly-codex", app="a", machine="m", run=run,
                                     requalify_pool=lambda *_: self.fail("must not requalify"))
                self.assertEqual(code, 7)
                self.assertIn("lease release was not confirmed", output)
                self.assertFalse(any("--pty" in argv for argv in calls))


if __name__ == "__main__":
    unittest.main()
