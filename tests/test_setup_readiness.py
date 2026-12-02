"""Install readiness and the disposable first verified result (roadmap E22)."""

import functools
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import setup_readiness as setup


def done(code=0, stdout=""):
    return SimpleNamespace(returncode=code, stdout=stdout, stderr="")


class ReadinessTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tools = {"git": "tool/git", "gh": "tool/gh", "postgres": "tool/postgres",
                      "claude": "tool/claude", "bwrap": "tool/bwrap"}
        self.answers = {"auth": done(0), "version": done(0, "postgres (PostgreSQL) 18.1"),
                        "claude": done(0, "Authenticated"),
                        "codex": done(0, "Logged in using ChatGPT")}
        self.calls = []

    def run_fake(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if argv[0] in setup.ENGINE_CLIS:
            answer = self.answers[argv[0]]
            if isinstance(answer, Exception):
                raise answer
            return answer
        return self.answers["auth" if argv[1:] == ["auth", "status"] else "version"]

    def rows(self, **overrides):
        options = dict(which=self.tools.get, run=self.run_fake, system="Linux",
                       state_dir=self.root / "state", port_free=lambda port: True,
                       python=(3, 14), disk_usage=lambda path: SimpleNamespace(free=50 * 1024 ** 3),
                       exists=lambda path: path == "tool/postgres", find_spec=lambda name: object())
        options.update(overrides)
        return {row["name"]: row for row in setup.checks(**options)}

    def test_a_ready_host_reports_every_check_ready(self):
        rows = self.rows()
        self.assertTrue(all(row["status"] == "ready" for row in rows.values()), rows)
        self.assertEqual(setup.summary(list(rows.values())),
                         {"ready_for_demo": True, "ready_for_builds": True, "missing": []})

    def test_each_gap_names_its_fix_in_plain_words(self):
        del self.tools["claude"], self.tools["gh"]
        self.answers["version"] = done(0, "postgres (PostgreSQL) 16.4")
        rows = self.rows(python=(3, 9), system="Windows")
        for name, words in (("Python", "Install Python"), ("GitHub CLI login", "gh auth login"),
                            ("PostgreSQL 18", "postgresql@18"), ("Coding engine CLI", "claude"),
                            ("Write containment", "not supported")):
            with self.subTest(name=name):
                self.assertEqual(rows[name]["status"], "missing")
                self.assertIn(words, rows[name]["remedy"])
        state = setup.summary(list(rows.values()))
        self.assertFalse(state["ready_for_demo"])
        out = io.StringIO()
        setup.render(list(rows.values()), out)
        self.assertIn("Not ready. Fix first: Python", out.getvalue())
        self.assertIn("Windows is not supported", out.getvalue())

    def test_logged_out_github_and_a_busy_port_are_told_apart(self):
        self.answers["auth"] = done(1)
        rows = self.rows(port_free=lambda port: False)
        self.assertEqual((rows["GitHub CLI login"]["status"], rows["GitHub CLI login"]["detail"]),
                         ("missing", "gh found, not logged in"))
        self.assertEqual(rows["Port 4747"]["status"], "warning")
        self.assertTrue(setup.summary(list(rows.values()))["ready_for_demo"])
        self.assertFalse(setup.summary(list(rows.values()))["ready_for_builds"])

    def test_each_installed_engine_has_a_bounded_login_probe(self):
        self.tools.update(codex="tool/codex", grok="tool/grok")
        rows = self.rows()
        self.assertNotIn("Coding engine CLI", rows)
        self.assertFalse(any("grok" in name for name in rows))
        probes = {tuple(argv): kwargs for argv, kwargs in self.calls
                  if argv[0] in setup.ENGINE_CLIS}
        self.assertEqual(set(probes), {("claude", "auth", "status"), ("codex", "login", "status")})
        for engine in ("claude", "codex"):
            with self.subTest(engine=engine):
                row = rows[f"Coding engine login ({engine})"]
                self.assertEqual((row["status"], row["detail"], row["remedy"]),
                                 ("ready", "logged in", None))
        for kwargs in probes.values():
            self.assertEqual(kwargs["timeout"], setup.engine_health.PROBE_TIMEOUT_SECONDS)
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertTrue(setup.summary(list(rows.values()))["ready_for_builds"])

    def test_failed_engine_probes_block_builds_but_not_the_demo(self):
        for engine in ("claude", "codex"):
            self.tools.pop("claude", None)
            self.tools.pop("codex", None)
            self.tools[engine] = f"tool/{engine}"
            for answer in (done(1, "Please log in"), done(0, "command completed"),
                           subprocess.TimeoutExpired(engine, setup.engine_health.PROBE_TIMEOUT_SECONDS),
                           FileNotFoundError(engine)):
                with self.subTest(engine=engine, answer=answer):
                    self.answers[engine] = answer
                    rows = self.rows()
                    row = rows[f"Coding engine login ({engine})"]
                    self.assertEqual(row["status"], "missing")
                    self.assertIn(f"{engine} login", row["remedy"])
                    state = setup.summary(list(rows.values()))
                    self.assertFalse(state["ready_for_builds"])
                    self.assertTrue(state["ready_for_demo"])
                    out = io.StringIO()
                    setup.render(list(rows.values()), out)
                    self.assertIn(f"{engine} login", out.getvalue())

    def test_one_logged_in_engine_is_enough_even_if_the_other_is_logged_out(self):
        self.tools["codex"] = "tool/codex"
        for ready_engine, missing_engine in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(ready_engine=ready_engine):
                self.answers[ready_engine] = done(0, "Authenticated" if ready_engine == "claude"
                                                   else "Logged in using ChatGPT")
                self.answers[missing_engine] = done(1)
                rows = self.rows()
                state = setup.summary(list(rows.values()))
                self.assertTrue(state["ready_for_builds"])
                self.assertIn(f"Coding engine login ({missing_engine})", state["missing"])
                without_driver = self.rows(find_spec=lambda name: None)
                self.assertFalse(setup.summary(list(without_driver.values()))["ready_for_builds"])

    def test_absent_engines_keep_one_install_row_without_probing(self):
        del self.tools["claude"]
        rows = self.rows()
        self.assertEqual(rows["Coding engine CLI"]["status"], "missing")
        self.assertIn("Install", rows["Coding engine CLI"]["remedy"])
        self.assertFalse(any(name in rows for name in setup.ENGINE_LOGIN_ROWS))
        self.assertFalse(any(argv[0] in setup.ENGINE_CLIS for argv, _ in self.calls))
        self.assertFalse(setup.summary(list(rows.values()))["ready_for_builds"])
        self.assertTrue(setup.summary(list(rows.values()))["ready_for_demo"])

    def test_each_detected_engine_states_its_billing_route(self):
        self.tools["codex"] = "tool/codex"
        for answer in (done(0, "Authenticated"), done(1, "Please log in")):
            with self.subTest(answer=answer):
                self.answers["claude"] = answer
                self.answers["codex"] = done(0) if answer.returncode else done(1)
                rows = self.rows()
                out = io.StringIO()
                setup.render(list(rows.values()), out)
                text = out.getvalue()
                lines = text.splitlines()
                verdict = next(i for i, line in enumerate(lines)
                               if line.startswith(("Ready", "Not ready")))
                for engine in ("claude", "codex"):
                    row = rows[f"Coding engine login ({engine})"]
                    self.assertEqual(row["route"], "provider_allowance")
                    start = lines.index(next(l for l in lines if row["name"] in l))
                    route = lines[start + 1]
                    self.assertIn("own subscription login", route)
                    self.assertIn("no API key", route)
                    self.assertLess(start + 1, verdict)
                with mock.patch.object(setup, "checks", return_value=list(rows.values())):
                    out = io.StringIO()
                    setup.cli(SimpleNamespace(setup_action="check", json=True), out)
                payload = {row["name"]: row for row in json.loads(out.getvalue())["checks"]}
                for engine in ("claude", "codex"):
                    self.assertEqual(payload[f"Coding engine login ({engine})"]["route"],
                                     "provider_allowance")

    def test_the_no_engine_row_carries_no_route(self):
        del self.tools["claude"]
        rows = self.rows()
        self.assertNotIn("route", rows["Coding engine CLI"])
        out = io.StringIO()
        setup.render(list(rows.values()), out)
        self.assertNotIn("Billing", out.getvalue())

    def test_summary_requires_engine_and_driver_observations(self):
        rows = self.rows()
        for name in ("Coding engine login (claude)", "PostgreSQL driver"):
            with self.subTest(omitted=name):
                state = setup.summary([row for key, row in rows.items() if key != name])
                self.assertFalse(state["ready_for_builds"])
                self.assertTrue(state["ready_for_demo"])

    def test_driver_detection_uses_find_spec_without_importing_psycopg(self):
        original_import = __import__

        def guarded_import(name, *args, **kwargs):
            if name == "psycopg" or name.startswith("psycopg."):
                self.fail("readiness must never import psycopg")
            return original_import(name, *args, **kwargs)

        for spec in (None, object()):
            with self.subTest(installed=spec is not None):
                find_spec = mock.Mock(return_value=spec)
                with mock.patch("builtins.__import__", side_effect=guarded_import):
                    rows = self.rows(find_spec=find_spec)
                find_spec.assert_called_once_with("psycopg")
                row = rows["PostgreSQL driver"]
                self.assertEqual(row["needed_for"], setup.BUILDS)
                self.assertEqual(row["status"], "missing" if spec is None else "ready")
                if spec is None:
                    self.assertIn("pip install -e '.[postgres]'", row["remedy"])
                state = setup.summary(list(rows.values()))
                self.assertEqual(state["ready_for_builds"], spec is not None)
                self.assertTrue(state["ready_for_demo"])

    def test_check_json_exits_zero_when_only_builds_prerequisites_are_missing(self):
        self.answers["claude"] = done(1)
        rows = list(self.rows(find_spec=lambda name: None).values())
        out = io.StringIO()
        with mock.patch.object(setup, "checks", return_value=rows):
            self.assertEqual(setup.cli(SimpleNamespace(setup_action="check", json=True), out), 0)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ready_for_builds"])
        self.assertTrue(payload["ready_for_demo"])
        self.assertIn("Coding engine login (claude)", payload["missing"])
        self.assertIn("PostgreSQL driver", payload["missing"])

    def test_postgres_18_is_found_beside_an_older_one_on_path(self):
        versions = {"tool/postgres": "16.4", "pg18/postgres": "18.1"}

        def run(argv, **_):
            return done(0, f"postgres (PostgreSQL) {versions[argv[0]]}")
        original = setup.POSTGRES_BIN_DIRS
        setup.POSTGRES_BIN_DIRS = ("pg18",)
        try:
            row = setup._postgres(self.tools.get, run, exists=lambda path: path in versions)
        finally:
            setup.POSTGRES_BIN_DIRS = original
        self.assertEqual((row["status"], row["detail"]), ("ready", "PostgreSQL 18 at pg18/postgres"))

    def test_a_full_or_unwritable_state_directory_is_missing(self):
        rows = self.rows(disk_usage=lambda path: SimpleNamespace(free=1024))
        self.assertEqual(rows["State directory"]["status"], "missing")
        self.assertIn("to move it", rows["State directory"]["remedy"])

    def test_the_python_floor_comes_from_pyproject(self):
        (self.root / "pyproject.toml").write_text('requires-python = ">=3.13"\n')
        self.assertEqual(setup.min_python(self.root), (3, 13))
        self.assertEqual(setup.min_python(self.root / "absent"), setup.DEFAULT_MIN_PYTHON)


CLAUDE_OK = done(0, "Authenticated as synthetic@example.invalid")
GH_OK = done(0, "Logged in to github.com account octo - Token: gho_synthetic_secret")


class OnboardingTest(unittest.TestCase):
    """setup resume over disposable progress files and simulated probes."""

    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory())) / "state"
        self.tools = {"gh": "tool/gh", "claude": "tool/claude"}
        self.answers = {"gh": GH_OK, "claude": CLAUDE_OK, "codex": done(1, "Not logged in")}
        self.calls = []
        self.clock = iter(f"2026-11-08T10:00:{second:02d}Z" for second in range(60))

    def run_fake(self, argv, **kwargs):
        self.calls.append(argv)
        answer = self.answers["gh" if argv[0] == "tool/gh" else argv[0]]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def resume(self, **options):
        return setup.resume(which=self.tools.get, run=self.run_fake, state_dir=self.state,
                            now=lambda: next(self.clock), **options)

    def progress(self):
        return setup.load_progress(setup.progress_path(self.state))

    def seed(self, *steps):
        setup.save_progress(setup.progress_path(self.state),
                            {step: "2026-11-01T09:00:00Z" for step in steps})

    def statuses(self, result):
        return {step["step"]: step["status"] for step in result["steps"]}

    def test_an_interrupted_run_keeps_github_and_offers_the_engine_step_next(self):
        self.answers["claude"] = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.resume()
        self.assertEqual(list(self.progress()), ["github"])
        self.calls.clear()
        self.answers["claude"] = done(1, "Please log in")
        result = self.resume()
        self.assertEqual(result["remembered"], ["github"])
        self.assertIn(["tool/gh", "auth", "status"], self.calls, "github is rechecked")
        self.assertEqual(self.statuses(result),
                         {"github": "done", "claude": "open", "codex": "open"})
        self.assertEqual(result["next"], "Run: claude login")
        self.assertFalse(result["provider_onboarding_complete"])
        self.assertEqual(list(self.progress()), ["github"])
        out = io.StringIO()
        setup.render_resume(result, out)
        text = out.getvalue()
        self.assertIn("Remembered from an earlier run: GitHub CLI login. Rechecking", text)
        self.assertIn("Next: Run: claude login", text)
        self.assertIn("never starts a login or stores credentials", text)

    def test_the_cli_says_an_interruption_kept_the_confirmed_steps(self):
        out = io.StringIO()
        with mock.patch.object(setup, "resume", side_effect=KeyboardInterrupt):
            code = setup.cli(SimpleNamespace(setup_action="resume", reset=False, json=False), out)
        self.assertEqual(code, 130)
        self.assertIn("Every step confirmed so far is saved", out.getvalue())

    def test_expired_missing_failed_and_timed_out_probes_reopen_their_step(self):
        timeout = subprocess.TimeoutExpired("probe", setup.engine_health.PROBE_TIMEOUT_SECONDS)
        cases = (("github", "gh", done(1, "You are not logged into any GitHub hosts")),
                 ("github", "gh", timeout), ("github", "gh", None),
                 ("claude", "claude", done(1, "OAuth token has expired")),
                 ("claude", "claude", done(0, "command completed")),
                 ("claude", "claude", timeout), ("claude", "claude", OSError("spawn failed")),
                 ("claude", "claude", None))
        for step, tool, answer in cases:
            with self.subTest(step=step, answer=answer):
                self.tools.update(gh="tool/gh", claude="tool/claude", codex="tool/codex")
                self.answers.update(gh=GH_OK, claude=CLAUDE_OK, codex=done(0, "Logged in using ChatGPT"))
                self.seed("github", "claude", "codex")
                if answer is None:
                    del self.tools[tool]
                else:
                    self.answers[tool] = answer
                result = self.resume()
                self.assertEqual(self.statuses(result)[step], "reopened")
                self.assertNotIn(step, self.progress())
                if step == "github":
                    self.assertFalse(result["provider_onboarding_complete"])
                    self.assertEqual(result["next"], setup.INSTALL_GITHUB if answer is None
                                     else "Run: gh auth login")
                else:
                    self.assertTrue(result["provider_onboarding_complete"], "codex still counts")
                    self.assertEqual(list(self.progress()), ["github", "codex"])
                out = io.StringIO()
                setup.render_resume(result, out)
                self.assertIn(f"REOPENED  {setup.STEP_NAMES[step]}", out.getvalue())

    def test_github_and_one_engine_complete_onboarding_without_claiming_build_readiness(self):
        for engine, answer in (("claude", CLAUDE_OK), ("codex", done(0, "Logged in using ChatGPT"))):
            with self.subTest(engine=engine):
                self.tools = {"gh": "tool/gh", engine: f"tool/{engine}"}
                self.answers[engine] = answer
                result = self.resume(reset=True)
                self.assertTrue(result["provider_onboarding_complete"])
                self.assertIsNone(result["next"])
                self.assertNotIn("ready_for_builds", result)
                self.assertEqual(list(self.progress()), ["github", engine])
                out = io.StringIO()
                setup.render_resume(result, out)
                text = out.getvalue()
                self.assertIn(f"Provider onboarding complete: GitHub and {engine} are confirmed.", text)
                self.assertIn("This is not full Build readiness. Run agentos setup check", text)
                self.assertNotIn("Ready.", text)

    def test_onboarding_needs_both_github_and_an_engine(self):
        self.tools = {"gh": "tool/gh"}
        result = self.resume()
        self.assertFalse(result["provider_onboarding_complete"])
        self.assertEqual(result["next"], setup.INSTALL_ENGINE)
        self.assertIn("npm install -g @anthropic-ai/claude-code", result["next"])
        self.tools = {"claude": "tool/claude"}
        result = self.resume()
        self.assertEqual(self.statuses(result)["github"], "reopened")
        self.assertEqual(result["next"], setup.INSTALL_GITHUB)
        self.assertEqual(list(self.progress()), ["claude"])

    def test_both_installed_but_logged_out_engines_are_offered(self):
        self.tools["codex"] = "tool/codex"
        self.answers["claude"] = done(1)
        self.assertEqual(self.resume()["next"], "Run: claude login or codex login")

    def test_each_confirmation_is_saved_atomically_with_completion_facts_only(self):
        replaced = []
        original_replace = setup.os.replace

        def recording_replace(source, target):
            replaced.append((Path(source).parent, Path(target), dict(self.progress())
                             if Path(target).exists() else {}))
            original_replace(source, target)
        with mock.patch.object(setup.os, "replace", side_effect=recording_replace):
            result = self.resume()
        path = setup.progress_path(self.state)
        self.assertTrue(result["provider_onboarding_complete"])
        self.assertEqual([(source, target) for source, target, _ in replaced],
                         [(self.state, path)] * 2, "one atomic replace per confirmation")
        self.assertEqual(replaced[1][2], {"github": "2026-11-08T10:00:00Z"})
        payload = json.loads(path.read_text())
        self.assertEqual(payload, {"schema": setup.PROGRESS_SCHEMA, "steps": {
            "github": {"confirmed_at": "2026-11-08T10:00:00Z"},
            "claude": {"confirmed_at": "2026-11-08T10:00:01Z"}}})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), [setup.PROGRESS_FILE])
        rendered = io.StringIO()
        setup.render_resume(result, rendered)
        for secret in ("gho_synthetic_secret", "synthetic@example.invalid", "octo"):
            self.assertNotIn(secret, path.read_text())
            self.assertNotIn(secret, json.dumps(result))
            self.assertNotIn(secret, rendered.getvalue())

    def test_a_failed_save_keeps_the_previous_file_and_says_how_to_recover(self):
        self.seed("github")
        path = setup.progress_path(self.state)
        before = path.read_bytes()
        with mock.patch.object(setup.os, "replace", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(setup.ProgressError) as raised:
                self.resume()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), [setup.PROGRESS_FILE])
        self.assertIn("could not be saved (Permission denied)", str(raised.exception))
        self.assertIn("AGENTOS_STATE_ROOT", str(raised.exception))

    def test_unreadable_or_malformed_progress_gives_a_recovery_message(self):
        path = setup.progress_path(self.state)
        self.state.mkdir()
        bad = {"not json": b"{not json", "a list": b"[]", "invalid utf-8": b"\xff\xfe",
               "another schema": b'{"schema": "other", "steps": {}}',
               "an unknown step": json.dumps({"schema": setup.PROGRESS_SCHEMA,
                                              "steps": {"grok": {"confirmed_at": "x"}}}).encode(),
               "an extra fact": json.dumps({"schema": setup.PROGRESS_SCHEMA, "steps": {
                   "github": {"confirmed_at": "x", "token": "gho_x"}}}).encode()}
        for label, content in bad.items():
            with self.subTest(label=label):
                path.write_bytes(content)
                self.assert_recovery(path, "malformed")
        path.unlink()
        path.mkdir()
        self.assert_recovery(path, "unreadable")
        path.rmdir()
        path.write_bytes(b"{not json")
        simulated = functools.partial(setup.resume, which=self.tools.get, run=self.run_fake,
                                      state_dir=self.state, now=lambda: next(self.clock))
        with mock.patch.object(setup, "resume", simulated):
            out = io.StringIO()
            code = setup.cli(SimpleNamespace(setup_action="resume", reset=True, json=True), out)
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out.getvalue())["provider_onboarding_complete"])
        self.assertEqual(list(self.progress()), ["github", "claude"])

    def assert_recovery(self, path, word):
        with mock.patch.object(setup.paths, "state_root", return_value=self.state):
            out = io.StringIO()
            code = setup.cli(SimpleNamespace(setup_action="resume", reset=False, json=False), out)
        self.assertEqual(code, 2)
        message = out.getvalue()
        self.assertIn(f"Setup progress at {path} is {word}", message)
        self.assertIn("agentos setup resume --reset", message)
        self.assertNotIn("Traceback", message)
        self.assertEqual(self.calls, [], "no probe runs on unusable progress")

    def test_resume_cli_on_synthetic_state(self):
        """Real `python -m agentos setup resume` against fake CLIs on PATH."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bin_dir, home = root / "bin", root / "home"
        bin_dir.mkdir()
        home.mkdir()

        def tool(name, status_args, output):
            script = bin_dir / name
            script.write_text(f'#!/bin/sh\nif [ "$*" = "{status_args}" ]; then echo "{output}"; '
                              'exit 0; fi\nexit 1\n')
            script.chmod(0o755)
        tool("gh", "auth status", "Logged in to github.com account octo - Token: gho_synthetic_secret")
        env = {"PATH": str(bin_dir), "HOME": str(home), "AGENTOS_STATE_ROOT": str(self.state),
               "PYTHONDONTWRITEBYTECODE": "1"}

        def agentos(*args):
            return subprocess.run([sys.executable, "-m", "agentos", "setup", "resume", *args],
                                  cwd=Path(__file__).resolve().parents[1], env=env,
                                  capture_output=True, text=True, timeout=60, check=False)

        first = agentos()
        self.assertEqual(first.returncode, 1, first.stderr)
        self.assertIn("done      GitHub CLI login: logged in", first.stdout)
        self.assertIn("Next: Install Claude Code (npm install -g @anthropic-ai/claude-code)",
                      first.stdout)
        self.assertEqual(list(self.progress()), ["github"])
        tool("claude", "auth status", "Authenticated as synthetic@example.invalid")
        second = agentos()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("Remembered from an earlier run: GitHub CLI login.", second.stdout)
        self.assertIn("Provider onboarding complete: GitHub and claude are confirmed.", second.stdout)
        self.assertIn("This is not full Build readiness", second.stdout)
        path = setup.progress_path(self.state)
        self.assertEqual(list(self.progress()), ["github", "claude"])
        for secret in ("gho_synthetic_secret", "synthetic@example.invalid"):
            self.assertNotIn(secret, path.read_text())
            self.assertNotIn(secret, first.stdout + second.stdout)
        path.write_text("{truncated")
        broken = agentos()
        self.assertEqual(broken.returncode, 2)
        self.assertIn("is malformed", broken.stdout)
        self.assertIn("agentos setup resume --reset", broken.stdout)
        self.assertEqual(agentos("--reset").returncode, 0)


class DemoTest(unittest.TestCase):
    def test_the_demo_fails_before_the_change_passes_after_and_records_evidence(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())) / "demo"
        directory.mkdir()
        out = io.StringIO()
        evidence = setup.demo(keep=True, out=out, directory=directory)
        self.assertTrue(evidence["verified"])
        self.assertEqual((evidence["before"]["passed"], evidence["after"]["passed"]), (False, True))
        self.assertEqual(evidence["changed_files"], ["greeting.py"])
        self.assertNotEqual(evidence["base_commit"], evidence["candidate_commit"])
        recorded = json.loads((directory / "evidence.json").read_text())
        self.assertEqual(recorded["diff_sha256"], evidence["diff_sha256"])
        text = out.getvalue()
        self.assertIn("the check catches the missing change", text)
        self.assertIn("Result   verified", text)

    def test_the_demo_removes_its_directory_unless_kept(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())) / "demo"
        directory.mkdir()
        self.assertTrue(setup.demo(out=io.StringIO(), directory=directory)["verified"])
        self.assertFalse(directory.exists())

    def test_the_cli_answers_both_actions(self):
        from agentos import cli
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(cli.main(["setup", "demo", "--json"]), 0)
        self.assertTrue(json.loads(out.getvalue())["verified"])


if __name__ == "__main__":
    unittest.main()
