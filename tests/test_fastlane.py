"""Canonical-checkout synchronization for the fast-lane driver."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load_tool():
    spec = importlib.util.spec_from_file_location(
        "fastlane_canonical_test", ROOT / "tools/fastlane.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CanonicalRepositorySyncTest(unittest.TestCase):
    """The ff-forward itself stays client-side, but WHICH checkout it runs
    on is server truth: the repositories API's canonical path and recorded
    aliases decide, and only an unreachable server falls back to the
    caller's path — loudly, because silently syncing the wrong checkout is
    the divergence that produced stale-base missions."""

    def setUp(self):
        self.tool = load_tool()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.remote = self.root / "origin.git"
        self.seed = self.root / "seed"
        self.caller = self.root / "caller"
        self.canonical = self.root / "canonical"

        self.git("init", "--bare", "-q", str(self.remote))
        self.git("init", "-q", "-b", "main", str(self.seed))
        (self.seed / "tracked.txt").write_text("initial\n")
        self.git("-C", str(self.seed), "add", "tracked.txt")
        self.commit(self.seed, "initial")
        self.git("-C", str(self.seed), "remote", "add", "origin",
                 str(self.remote))
        self.git("-C", str(self.seed), "push", "-q", "-u", "origin",
                 "main")
        for checkout in (self.caller, self.canonical):
            self.git("clone", "-q", "-b", "main", str(self.remote),
                     str(checkout))

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], check=True, capture_output=True, text=True,
        ).stdout.strip()

    def commit(self, repo: Path, message: str) -> None:
        self.git("-C", str(repo), "-c", "user.name=Fastlane Test",
                 "-c", "user.email=fastlane@example.invalid", "commit",
                 "-q", "-m", message)

    def server_rows(self, *rows: dict) -> list[dict]:
        return list(rows)

    def canonical_row(self, *aliases: str) -> dict:
        row = {
            "slug": "acme/widget", "path": str(self.canonical),
            "root": str(self.canonical),
            "source": "github", "status": "linked", "canonical": True,
        }
        if aliases:
            row["aliases"] = list(aliases)
        return row

    def advance_remote(self, name: str) -> str:
        (self.seed / f"{name}.txt").write_text(f"{name}\n")
        self.git("-C", str(self.seed), "add", f"{name}.txt")
        self.commit(self.seed, name)
        self.git("-C", str(self.seed), "push", "-q", "origin", "main")
        return self.git("-C", str(self.seed), "rev-parse", "HEAD")

    def test_canonical_root_comes_from_the_server_when_reachable(self):
        with mock.patch.object(
                self.tool, "_server_repositories",
                return_value=self.server_rows(
                    self.canonical_row(str(self.caller)))):
            resolved = self.tool._canonical_submission_root(str(self.caller))
        self.assertEqual(resolved, str(self.canonical))

    def test_server_alias_matching_normalizes_paths(self):
        aliased = str(self.caller) + "/"
        with mock.patch.object(
                self.tool, "_server_repositories",
                return_value=self.server_rows(
                    self.canonical_row(aliased))):
            resolved = self.tool._canonical_submission_root(str(self.caller))
        self.assertEqual(resolved, str(self.canonical))

    def test_unregistered_checkout_resolves_to_itself_quietly(self):
        output = io.StringIO()
        with mock.patch.object(
                self.tool, "_server_repositories",
                return_value=self.server_rows(self.canonical_row())), \
                contextlib.redirect_stdout(output):
            resolved = self.tool._canonical_submission_root(str(self.caller))
        self.assertEqual(resolved, str(self.caller))
        self.assertNotIn("WARN", output.getvalue())

    def test_unreachable_server_falls_back_to_caller_path_loudly(self):
        output = io.StringIO()
        with mock.patch.object(
                self.tool, "_server_repositories", return_value=None), \
                contextlib.redirect_stdout(output):
            resolved = self.tool._canonical_submission_root(str(self.caller))
        self.assertEqual(resolved, str(self.caller))
        warning = output.getvalue()
        self.assertIn("WARN", warning)
        self.assertIn("unreachable", warning)
        self.assertIn(str(self.caller), warning)

    def test_sync_prefers_registered_root_over_caller_checkout(self):
        before = self.git("-C", str(self.caller), "rev-parse", "HEAD")
        expected = self.advance_remote("new-remote")

        with mock.patch.object(
                self.tool, "_server_repositories",
                return_value=self.server_rows(
                    self.canonical_row(str(self.caller)))):
            self.tool._sync_repo(str(self.caller))

        self.assertEqual(
            self.git("-C", str(self.canonical), "rev-parse", "HEAD"),
            expected)
        self.assertEqual(
            self.git("-C", str(self.caller), "rev-parse", "HEAD"), before)

    def test_sync_with_unreachable_server_syncs_the_caller_loudly(self):
        expected = self.advance_remote("fallback-remote")

        output = io.StringIO()
        with mock.patch.object(
                self.tool, "_server_repositories", return_value=None), \
                contextlib.redirect_stdout(output):
            self.tool._sync_repo(str(self.caller))

        self.assertEqual(
            self.git("-C", str(self.caller), "rev-parse", "HEAD"), expected)
        self.assertIn("WARN", output.getvalue())

    def test_diverged_warning_names_canonical_checkout(self):
        (self.canonical / "local.txt").write_text("local\n")
        self.git("-C", str(self.canonical), "add", "local.txt")
        self.commit(self.canonical, "local divergence")
        self.advance_remote("diverged-remote")

        output = io.StringIO()
        with mock.patch.object(
                self.tool, "_server_repositories",
                return_value=self.server_rows(
                    self.canonical_row(str(self.caller)))), \
                contextlib.redirect_stdout(output):
            self.tool._sync_repo(str(self.caller))

        warning = output.getvalue()
        self.assertIn(f"({self.canonical})", warning)
        self.assertNotIn(f"({self.caller})", warning)


class ServerRepositoriesTest(unittest.TestCase):
    """The registry answer comes from the Agent API; transport failures are
    a clean None so the resolver can fall back loudly."""

    def setUp(self):
        self.tool = load_tool()

    def test_reads_bearer_token_like_mcpcall(self):
        with mock.patch.dict(
                self.tool.os.environ,
                {"AGENTOS_AGENT_TOKEN": "  token-from-env  "}):
            self.assertEqual(self.tool._agent_token(), "token-from-env")

    def test_http_failure_is_none_not_an_exception(self):
        with mock.patch.object(
                self.tool, "_agent_token", return_value="token"), \
                mock.patch("urllib.request.urlopen",
                           side_effect=OSError("connection refused")):
            self.assertIsNone(self.tool._server_repositories())

    def test_non_list_answer_is_none(self):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b'{"error": "unauthorized"}'

        with mock.patch.object(
                self.tool, "_agent_token", return_value="token"), \
                mock.patch("urllib.request.urlopen",
                           return_value=FakeResponse()):
            self.assertIsNone(self.tool._server_repositories())


class SubmissionRoutingTest(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()

    @staticmethod
    def request(**spec_overrides):
        return {
            "repo_root": "/repo",
            "execution_engine": "claude",
            "spec": {"goal": "route this mission", **spec_overrides},
        }

    def test_executor_omission_preserves_automatic_selection(self):
        submitted = self.tool._submission_request(self.request())

        self.assertNotIn("execution_engine", submitted)
        self.assertNotIn("executor", submitted["spec"])

    def test_explicit_executor_without_nonempty_reason_is_refused(self):
        for reason in (None, "", " \t"):
            with self.subTest(reason=reason), self.assertRaisesRegex(
                    SystemExit, "codex.*non-empty executor_reason"):
                self.tool._submission_request(
                    self.request(executor="codex", executor_reason=reason))

    def test_explicit_executor_and_reason_remain_in_submitted_spec(self):
        request = self.request(
            executor="codex",
            executor_reason="Codex owns this bounded enforcement change.",
        )

        submitted = self.tool._submission_request(request)

        self.assertNotIn("execution_engine", submitted)
        self.assertEqual(submitted["spec"]["executor"], "codex")
        self.assertEqual(
            submitted["spec"]["executor_reason"],
            "Codex owns this bounded enforcement change.",
        )


class ReadinessFailureReasonTest(unittest.TestCase):
    """A failed readiness sample keeps a bounded label: error class plus a
    short sanitized detail — HTTP status, URLError reason, or timeout."""

    def setUp(self):
        self.tool = load_tool()

    def test_http_error_carries_its_status(self):
        exc = urllib.error.HTTPError(
            "http://127.0.0.1:4747/api/v1/readiness", 503,
            "Service Unavailable", {}, None)
        self.assertEqual(
            self.tool._readiness_failure_reason(exc), "HTTPError status=503")

    def test_url_error_carries_class_and_reason(self):
        exc = urllib.error.URLError("[Errno 61] Connection refused")
        label = self.tool._readiness_failure_reason(exc)
        self.assertIn("URLError", label)
        self.assertIn("Connection refused", label)

    def test_timeout_carries_class_and_message(self):
        label = self.tool._readiness_failure_reason(TimeoutError("timed out"))
        self.assertIn("TimeoutError", label)
        self.assertIn("timed out", label)


class DeployedReadinessWatchTest(unittest.TestCase):
    """The release watch re-probes a failed readiness sample once: a
    transient failure logs a transient-observation note with its bounded
    reason and never reads as `unreachable`; only consecutive failed
    samples surface the strong label, and a reachable not-ready payload is
    reported with its own status. Hermetic: injected readiness callable,
    no sockets, no live service, no real sleeps."""

    def setUp(self):
        self.tool = load_tool()

    def run_watch(self, samples, gateblocks, target="abcdef12"):
        # Samples are (commit, status) tuples or exceptions; the last one
        # repeats once the list is drained so a loop can be sustained.
        pending = list(samples)
        final = samples[-1]

        def readiness():
            item = pending.pop(0) if pending else final
            if isinstance(item, BaseException):
                raise item
            return item

        output = io.StringIO()
        with mock.patch.object(
                self.tool, "gateblock", side_effect=list(gateblocks)), \
                contextlib.redirect_stdout(output):
            rc = self.tool.deployed(
                target, poll_seconds=0.01, observation_seconds=0.0,
                readiness=readiness, sleep=lambda _seconds: None)
        return rc, output.getvalue()

    def test_transient_failure_recovers_without_the_unreachable_label(self):
        rc, output = self.run_watch(
            [urllib.error.URLError("[Errno 61] Connection refused"),
             ("abcdef12", "ready")],
            gateblocks=[""])
        self.assertEqual(rc, 0)
        self.assertIn("DEPLOYED abcdef12", output)
        self.assertNotIn("unreachable", output)
        self.assertIn("transient readiness observation", output)
        self.assertIn("Connection refused", output)

    def test_sustained_failures_report_unreachable_with_the_reason(self):
        rc, output = self.run_watch(
            [urllib.error.URLError("[Errno 61] Connection refused")],
            gateblocks=["", "gate red detail"])
        self.assertEqual(rc, 2)
        self.assertIn("unreachable", output)
        self.assertIn("URLError", output)
        self.assertIn("Connection refused", output)
        self.assertNotIn("transient readiness observation", output)

    def test_not_ready_payload_is_reported_truthfully_not_unreachable(self):
        rc, output = self.run_watch(
            [("abcdef12", "verifying")],
            gateblocks=["", "gate red detail"])
        self.assertEqual(rc, 2)
        self.assertNotIn("unreachable", output)
        self.assertIn("live=abcdef12 verifying", output)


if __name__ == "__main__":
    unittest.main()
