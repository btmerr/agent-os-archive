import contextlib
import copy
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile, unittest
from unittest import mock
import urllib.parse

from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


SPEC = importlib.util.spec_from_file_location(
    "housekeeping", Path(__file__).parents[1] / "tools" / "housekeeping.py")
housekeeping = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
sys.modules[SPEC.name] = housekeeping
SPEC.loader.exec_module(housekeeping)


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class FakeHTTP:
    def __init__(self, pages, details, replays, github=None):
        self._initial_pages = copy.deepcopy(pages)
        self.pages = copy.deepcopy(pages)
        self.details = copy.deepcopy(details)
        self.replays = copy.deepcopy(replays)
        self.github_values = copy.deepcopy(github or {})
        self.local_calls = []
        self.github_calls = []
        self.git_remote = None
        self.token = None

    def reset(self):
        self.pages = copy.deepcopy(self._initial_pages)
        self.local_calls.clear()
        self.github_calls.clear()

    def local(self, path):
        self.local_calls.append(path)
        if path.startswith("/api/agent/v1/missions?"):
            if not self.pages:
                # Execute mode performs one fresh complete ownership traversal
                # immediately before mutation. A static fake server returns
                # the same bounded page sequence for that second traversal.
                self.pages = copy.deepcopy(self._initial_pages)
            return self.pages.pop(0)
        mission_id = path.split("/")[-1]
        if path.startswith("/api/agent/"):
            mission_id = path.split("/")[-2]
            value = self.replays.get(mission_id)
        else:
            value = self.details.get(mission_id)
        if isinstance(value, ResponseSequence):
            value = value.next()
        if isinstance(value, Exception):
            raise value
        return value

    def github(self, path, method="GET"):
        self.github_calls.append((method, path))
        value = self.github_values.get((method, path),
                                       self.github_values.get(path))
        if isinstance(value, ResponseSequence):
            value = value.next()
        if isinstance(value, Exception):
            raise value
        if value is None and method != "DELETE":
            raise housekeeping.HousekeepingError("unconfigured REST request " + path)
        return value

    def git_remote_url(self, slug):
        value = self.git_remote
        if isinstance(value, ResponseSequence):
            value = value.next()
        if not value:
            raise housekeeping.HousekeepingError("test Git remote unconfigured")
        return str(value)


class ResponseSequence:
    def __init__(self, *values):
        self.values = list(values)

    def next(self):
        if not self.values:
            raise housekeeping.HousekeepingError("response sequence exhausted")
        return self.values.pop(0)

    def __deepcopy__(self, memo):
        return self


def page(rows, *, more=False, cursor=None, total=None, healthy=True,
         checked=10, grandfathered=0, snapshot="sha256:snapshot"):
    return {
        "projection": "execution",
        "snapshot_token": snapshot,
        "missions": rows,
        "integrity": {
            "chain_healthy": healthy,
            "checked_count": checked,
            "grandfathered_count": grandfathered,
            "first_break": None,
        },
        "pagination": {
            "total": len(rows) if total is None else total,
            "has_more": more,
            "next_cursor": cursor,
        },
    }


def detail(mid, state, repo, slug="acme/widget", base="main"):
    return {
        "mission_id": mid,
        "displayed_state": state,
        "mission": {"repository": {
            "root": str(repo), "slug": slug, "base_branch": base}},
    }


def replay(mid, repo, worktree, branch="agentos/run"):
    return {
        "mission_id": mid,
        "runs": [{"execution_context": {
            "repository_root": str(repo),
            "worktree_path": str(worktree),
            "branch_name": branch,
            "base_commit": "a" * 40,
        }}],
        "integrity": {"graph_chain": {"healthy": True}},
    }


def execution_row(mid, state, repo, worktree, branch="agentos/run",
                  slug="acme/widget", base="main"):
    return {
        "mission_id": mid,
        "canonical_state": state,
        "displayed_state": state,
        "repository": {
            "root": str(repo), "slug": slug, "base_branch": base,
        },
        "runs": replay(mid, repo, worktree, branch)["runs"],
        "updated_at": "2026-01-01T00:00:00Z",
    }


def pr(branch, state="closed", merged=False, slug="acme/widget",
       head=None, number=7):
    return {
        "number": number, "state": state,
        "merged_at": "2026-01-01T00:00:00Z" if merged else None,
        "head": {"ref": branch, "sha": head,
                 "repo": {"full_name": slug}},
    }


class HousekeepingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.worktrees = self.root / "state" / "worktrees"
        self.worktrees.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main", self.repo],
                       check=True)
        subprocess.run(["git", "-C", self.repo, "config", "user.email",
                        "test@example.com"], check=True)
        subprocess.run(["git", "-C", self.repo, "config", "user.name", "Test"],
                       check=True)
        (self.repo / "seed").write_text("seed")
        subprocess.run(["git", "-C", self.repo, "add", "seed"], check=True)
        subprocess.run(["git", "-C", self.repo, "commit", "-qm", "seed"],
                       check=True)
        self.remote = self.root / "remote.git"
        subprocess.run(["git", "init", "--bare", "-q", self.remote], check=True)
        subprocess.run(["git", "-C", self.repo, "remote", "add", "origin",
                        str(self.remote)], check=True)
        subprocess.run(["git", "-C", self.repo, "push", "-q", "-u", "origin",
                        "main"], check=True)

    def tearDown(self):
        self.temp.cleanup()

    def add_worktree(self, name="run", branch=None):
        path = self.worktrees / name
        branch = branch or f"agentos/{name}"
        subprocess.run(["git", "-C", self.repo, "worktree", "add", "-qb",
                        branch, path], check=True)
        return path, branch

    @staticmethod
    def bind_prs(values, head):
        if isinstance(values, ResponseSequence):
            return ResponseSequence(*[
                HousekeepingTests.bind_prs(value, head)
                if isinstance(value, list) else value
                for value in values.values
            ])
        bound = copy.deepcopy(values or [])
        for value in bound:
            pr_head = value.get("head") if isinstance(value, dict) else None
            if isinstance(pr_head, dict) and pr_head.get("sha") is None:
                pr_head["sha"] = head
        return bound

    def execute_confirmed(self, http):
        dry_run = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        self.assertTrue(dry_run.discovery_complete)
        self.assertIsNotNone(dry_run.plan_digest)
        http.reset()
        return housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=True,
            confirm_plan_digest=dry_run.plan_digest).run()

    def rewrite_env(self, target):
        source = self.remote
        return {"GIT_CONFIG_PARAMETERS": (
            f"'url.{target}.insteadOf'='{source}' "
            f"'url.{target}.pushInsteadOf'='{source}'")}

    def set_origin_urls(self, *values):
        subprocess.run(
            ["git", "-C", self.repo, "config", "--local", "--unset-all",
             "remote.origin.url"], capture_output=True)
        for value in values:
            subprocess.run(
                ["git", "-C", self.repo, "config", "--local", "--add",
                 "remote.origin.url", value], check=True)

    def fixture(self, states=("MERGED",), compare="identical", prs=None,
                refs=()):
        details, replays, rows = {}, {}, []
        paths, heads = [], {}
        github = {}
        for index, state in enumerate(states):
            path, branch = self.add_worktree(str(index))
            mid = f"M{index}"
            rows.append(execution_row(
                mid, state, self.repo, path, branch))
            details[mid] = detail(mid, state, self.repo)
            replays[mid] = replay(mid, self.repo, path, branch)
            head = subprocess.check_output(
                ["git", "-C", path, "rev-parse", "HEAD"], text=True).strip()
            github[f"/repos/acme/widget/compare/main...{head}"] = {
                "status": compare}
            query = "state=all&head=acme%3A" + branch.replace("/", "%2F") + \
                    "&per_page=100&page=1"
            github[f"/repos/acme/widget/pulls?{query}"] = (
                self.bind_prs(prs, head) if prs is not None else [])
            paths.append((path, branch))
            heads[branch] = head
        default_head = subprocess.check_output(
            ["git", "-C", self.repo, "rev-parse", "HEAD"],
            text=True).strip()
        github["/repos/acme/widget/git/matching-refs/heads/agentos/?per_page=100&page=1"] = [
            {"ref": "refs/heads/" + ref,
             "object": {"sha": heads.get(ref, default_head)}} for ref in refs]
        for branch in refs:
            ref_head = heads.get(branch, default_head)
            subprocess.run(
                ["git", "-C", self.repo, "push", "-q", "--force", "origin",
                 f"{ref_head}:refs/heads/{branch}"], check=True)
            query = "state=all&head=acme%3A" + branch.replace("/", "%2F") + \
                    "&per_page=100&page=1"
            github[f"/repos/acme/widget/pulls?{query}"] = (
                self.bind_prs(prs, ref_head) if prs is not None else [])
            ref = urllib.parse.quote(f"heads/{branch}", safe="/")
            github[f"/repos/acme/widget/git/ref/{ref}"] = {
                "object": {"sha": ref_head}}
        http = FakeHTTP([page(rows)], details, replays, github)
        http.git_remote = self.remote
        return http, paths

    def test_all_terminal_states_are_planned_and_nonterminal_is_refused(self):
        http, paths = self.fixture(
            ("MERGED", "CANCELLED", "SUPERSEDED", "RUNNING"))
        report = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        self.assertEqual(len(report.planned_worktrees), 3)
        self.assertIn("not terminal", report.worktrees[3]["reason"])
        self.assertTrue(all(path.exists() for path, _ in paths))

    def test_one_unavailable_head_proof_does_not_block_safe_candidates(self):
        http, paths = self.fixture(("MERGED", "MERGED"))
        keeper = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False)
        real = keeper._head_proof

        def prove(item, worktree):
            if item.mission_id == "M0":
                raise housekeeping.HousekeepingError("remote head missing")
            return real(item, worktree)

        with mock.patch.object(keeper, "_head_proof", side_effect=prove):
            report = keeper.run()

        self.assertTrue(report.discovery_complete)
        self.assertEqual(report.planned_worktrees, [str(paths[1][0].resolve())])
        self.assertIn("head proof unavailable", report.worktrees[0]["reason"])

    def test_ambiguous_local_roots_skip_remote_branches_only(self):
        http = FakeHTTP([], {}, {})
        keeper = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False)

        plans = keeper._discover_branches({
            self.repo: "acme/widget",
            self.root / "second-clone": "acme/widget",
        })

        self.assertEqual(plans, [])
        self.assertEqual(http.github_calls, [])
        self.assertEqual(keeper.report.branches[0]["action"], "skipped")
        self.assertIn("ambiguous", keeper.report.branches[0]["reason"])

    def test_unavailable_remote_ref_listing_skips_remote_branches_only(self):
        http = FakeHTTP([], {}, {})
        keeper = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False)

        plans = keeper._discover_branches({self.repo: "acme/widget"})

        self.assertEqual(plans, [])
        self.assertEqual(keeper.report.branches[0]["action"], "skipped")
        self.assertIn(
            "remote ref discovery unavailable",
            keeper.report.branches[0]["reason"],
        )

    def test_explicit_repository_proves_rename_and_uses_current_identity(self):
        branch = "agentos/0"
        http, paths = self.fixture(
            compare="ahead", prs=[pr(branch)], refs=(branch,))
        http.details["M0"] = detail(
            "M0", "MERGED", self.repo, slug="acme/legacy-widget")
        http.pages[0]["missions"][0]["repository"]["slug"] = (
            "acme/legacy-widget")
        current = "https://github.com/acme/widget.git"
        self.set_origin_urls(current)
        http.git_remote = current
        http.token = "secret"

        keeper = housekeeping.Housekeeper(
            http, self.worktrees, {self.repo.resolve(): "acme/widget"},
            execute=False)
        report = keeper.run()

        self.assertTrue(report.discovery_complete, report.errors)
        self.assertEqual(report.planned_worktrees, [str(paths[0][0].resolve())])
        self.assertEqual(report.planned_branches, [f"acme/widget:{branch}"])
        self.assertEqual(
            keeper.discovered_repositories, {self.repo.resolve(): "acme/widget"})
        self.assertIn(("acme/widget", branch), keeper.branch_owners)
        called = [path for _, path in http.github_calls]
        self.assertTrue(any(path.startswith("/repos/acme/widget/compare/")
                            for path in called))
        self.assertTrue(any(path.startswith("/repos/acme/widget/pulls?")
                            for path in called))
        self.assertFalse(any("legacy-widget" in path for path in called))

    def test_without_override_recorded_slug_conflict_still_fails_closed(self):
        http, _ = self.fixture(("MERGED", "MERGED"))
        http.details["M0"] = detail(
            "M0", "MERGED", self.repo, slug="acme/legacy-widget")
        http.pages[0]["missions"][0]["repository"]["slug"] = (
            "acme/legacy-widget")
        report = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        self.assertFalse(report.discovery_complete)
        self.assertIn("repository slug conflicts", report.errors[0])
        self.assertEqual(report.planned_worktrees, [])

    def test_repository_override_origin_mismatch_never_leaks_credentials(self):
        http, _ = self.fixture()
        http.git_remote = "https://github.com/acme/widget.git"
        cases = {
            "mismatch": ("https://github.com/acme/other.git",),
            "unsafe": ("https://secret-token@github.com/acme/widget.git",),
            "unsafe_ssh_user": (
                "ssh://secret-token@github.com/acme/widget.git",),
            "unexpected_ssh_port": (
                "ssh://git@github.com:2222/acme/widget.git",),
            "dot_segment": ("https://github.com/../widget.git",),
            "leading_space": (" https://github.com/acme/widget.git",),
            "missing": (),
            "ambiguous": (
                "https://github.com/acme/widget.git",
                "git@github.com:acme/widget.git",
            ),
        }
        for label, origins in cases.items():
            with self.subTest(label=label):
                self.set_origin_urls(*origins)
                http.reset()
                report = housekeeping.Housekeeper(
                    http, self.worktrees,
                    {self.repo.resolve(): "acme/widget"},
                    execute=False).run()
                self.assertFalse(report.discovery_complete)
                self.assertEqual(report.planned_worktrees, [])
                self.assertNotIn("secret-token", " ".join(report.errors))
                self.assertEqual(http.local_calls, [])
                self.assertEqual(http.github_calls, [])
        with self.assertRaisesRegex(
                housekeeping.HousekeepingError, "PATH=OWNER/REPO"):
            housekeeping._repo_settings([f"{self.repo}=../widget"])

    def test_same_slug_override_accepts_https_and_ssh_origins(self):
        http, paths = self.fixture()
        http.git_remote = "https://github.com/acme/widget.git"
        origins = (
            "https://github.com/acme/widget.git",
            "https://github.com:443/acme/widget.git",
            "git@github.com:acme/widget.git",
            "ssh://git@github.com/acme/widget.git",
            "ssh://git@github.com:22/acme/widget.git",
        )
        for origin in origins:
            with self.subTest(origin=origin.split("@")[-1]):
                self.set_origin_urls(origin)
                http.reset()
                report = housekeeping.Housekeeper(
                    http, self.worktrees,
                    {self.repo.resolve(): "acme/widget"},
                    execute=False).run()
                self.assertTrue(report.discovery_complete, report.errors)
                self.assertEqual(
                    report.planned_worktrees, [str(paths[0][0].resolve())])

    def test_override_authority_is_bound_into_plan_digest(self):
        http, paths = self.fixture()
        first = "https://github.com/acme/widget.git"
        second = "https://ghe.example/acme/widget.git"
        self.set_origin_urls(first)
        http.git_remote = first
        dry_run = housekeeping.Housekeeper(
            http, self.worktrees, {self.repo.resolve(): "acme/widget"},
            execute=False).run()
        self.assertTrue(dry_run.discovery_complete, dry_run.errors)

        self.set_origin_urls(second)
        http.git_remote = second
        http.reset()
        execute = housekeeping.Housekeeper(
            http, self.worktrees, {self.repo.resolve(): "acme/widget"},
            execute=True, confirm_plan_digest=dry_run.plan_digest).run()

        self.assertTrue(execute.discovery_complete)
        self.assertNotEqual(execute.plan_digest, dry_run.plan_digest)
        self.assertIn("plan digest mismatch", execute.errors[0])
        self.assertEqual(execute.removed_worktrees, [])
        self.assertTrue(paths[0][0].exists())

    def test_closed_unmerged_and_merged_pr_prove_head_when_ancestry_does_not(self):
        for index, merged in enumerate((False, True)):
            with self.subTest(merged=merged):
                path, branch = self.add_worktree(
                    f"proof-{index}", f"agentos/proof-{index}")
                mid = f"P{index}"
                head = subprocess.check_output(
                    ["git", "-C", path, "rev-parse", "HEAD"],
                    text=True).strip()
                query = ("state=all&head=acme%3Aagentos%2Fproof-"
                         f"{index}&per_page=100&page=1")
                http = FakeHTTP([page([execution_row(
                    mid, "MERGED", self.repo, path, branch)])], {
                    mid: detail(mid, "MERGED", self.repo)
                }, {
                    mid: replay(mid, self.repo, path, branch)
                }, {
                    f"/repos/acme/widget/compare/main...{head}":
                        {"status": "ahead"},
                    f"/repos/acme/widget/pulls?{query}":
                        [pr(branch, merged=merged, head=head)],
                    "/repos/acme/widget/git/matching-refs/heads/agentos/"
                    "?per_page=100&page=1": [],
                })
                report = housekeeping.Housekeeper(
                    http, self.worktrees, {}, execute=False).run()
                self.assertEqual(report.planned_worktrees, [str(path.resolve())])
                subprocess.run(["git", "-C", self.repo, "worktree", "remove",
                                "--force", path], check=True)
                subprocess.run(["git", "-C", self.repo, "branch", "-D",
                                branch], capture_output=True)

    def test_open_absent_and_ambiguous_prs_are_refused(self):
        cases = (
            ([pr("agentos/0", "open")], "open PR"),
            ([], "no closed PR for exact HEAD"),
            ([{"number": 9, "state": "mystery", "head": {
                                             "sha": "a" * 40, "ref": "agentos/0",
                                             "repo": {"full_name": "acme/widget"}}}],
             "PR identity malformed"),
        )
        for prs, reason in cases:
            with self.subTest(reason=reason):
                http, paths = self.fixture(compare="ahead", prs=prs)
                report = housekeeping.Housekeeper(
                    http, self.worktrees, {}, execute=False).run()
                if reason == "PR identity malformed":
                    self.assertTrue(report.discovery_complete)
                    self.assertIn(reason, report.worktrees[0]["reason"])
                else:
                    self.assertIn(reason, report.worktrees[0]["reason"])
                subprocess.run(["git", "-C", self.repo, "worktree", "remove",
                                "--force", paths[0][0]], check=True)
                subprocess.run(["git", "-C", self.repo, "branch", "-D",
                                paths[0][1]], capture_output=True)

    def test_untracked_worktree_is_refused_without_data_loss(self):
        http, paths = self.fixture()
        path = paths[0][0]
        (path / "dirty").write_bytes(b"x" * 37)
        report = self.execute_confirmed(http)
        self.assertTrue(path.exists())
        self.assertEqual(report.reclaimed_bytes, 0)
        self.assertEqual(report.removed_worktrees, [])
        self.assertIn("tracked, untracked, or ignored", report.worktrees[0]["reason"])

    def test_ignored_secret_is_refused_without_data_loss(self):
        http, paths = self.fixture()
        path = paths[0][0]
        (self.repo / ".git/info/exclude").write_text("secret\n")
        (path / "secret").write_text("must survive")
        report = self.execute_confirmed(http)
        self.assertTrue(path.exists())
        self.assertEqual(report.removed_worktrees, [])
        self.assertEqual((path / "secret").read_text(), "must survive")
        self.assertIn("tracked, untracked, or ignored", report.worktrees[0]["reason"])

    def test_api_port_and_isolated_auth_scope_are_preserved(self):
        client = housekeeping.HTTP(
            "http://agent", "https://ghe.example:8443/api/v3", None, None)
        url = client.git_remote_url("acme/widget")
        self.assertEqual(url, "https://ghe.example:8443/acme/widget.git")
        calls = []
        poison = {"GIT_CONFIG_PARAMETERS": "malicious", "GIT_DIR": "/wrong",
                  "HTTPS_PROXY": "http://wrong"}
        with mock.patch.dict(housekeeping.os.environ, poison), \
             mock.patch.object(
                 housekeeping, "_isolated_git",
                 side_effect=lambda command, env, phase:
                 calls.append((list(command), env.copy())) or ""):
            housekeeping._isolated_push(
                self.repo, url, "secret", "--dry-run", "HEAD")
        command, env = calls[-1]
        self.assertEqual(env["GIT_CONFIG_KEY_1"],
                         "http.https://ghe.example:8443/.extraHeader")
        header = env["GIT_CONFIG_VALUE_1"]
        expected = housekeeping.base64.b64encode(
            b"x-access-token:secret").decode("ascii")
        self.assertEqual(header, "Authorization: Basic " + expected)
        self.assertNotIn("Bearer", header)
        self.assertNotIn("secret", " ".join(command))
        self.assertNotIn(expected, " ".join(command))
        self.assertFalse(poison.keys() & env.keys())

        api = housekeeping.HTTP(
            "http://agent", "https://api.github.com", "api-secret", None)
        with mock.patch.object(api, "_json", return_value={}) as request:
            api.github("/repos/acme/widget")
        self.assertEqual(
            request.call_args.kwargs["headers"]["Authorization"],
            "Bearer api-secret")

    def test_smart_http_auth_rejects_unsafe_tokens_without_leaks(self):
        url = "https://github.com/acme/widget.git"
        invalid = (None, "", "space token", "line\rbreak", "line\nbreak",
                   "nul\0byte", "delete\x7fbyte", "nonascii-\N{SNOWMAN}")
        for token in invalid:
            with self.subTest(kind=repr(token)[:12]), \
                 mock.patch.object(housekeeping, "_isolated_git") as isolated:
                with self.assertRaises(housekeeping.HousekeepingError) as caught:
                    housekeeping._isolated_push(
                        self.repo, url, token, "--dry-run", "HEAD")
                isolated.assert_not_called()
                message = str(caught.exception)
                if token:
                    self.assertNotIn(token, message)
                self.assertNotIn("Authorization", message)

        with self.assertRaises(housekeeping.HousekeepingError) as caught:
            housekeeping._isolated_push(
                self.repo, "https://url-secret@github.com/acme/widget.git",
                "token-secret", "--dry-run", "HEAD")
        self.assertNotIn("url-secret", str(caught.exception))
        self.assertNotIn("token-secret", str(caught.exception))

    def test_smart_http_push_failure_redacts_plain_and_basic_credentials(self):
        url = "https://github.com/acme/widget.git"
        token = "super-secret-token"
        _, header = housekeeping._git_http_auth(url, token)
        encoded = header.removeprefix("Authorization: Basic ")
        leaked = f"failure {token} x-access-token:{token} {encoded} {header}"
        with mock.patch.object(
                housekeeping, "_isolated_git",
                side_effect=housekeeping.HousekeepingError(leaked)):
            with self.assertRaises(housekeeping.HousekeepingError) as caught:
                housekeeping._isolated_push(
                    self.repo, url, token, "--dry-run", "HEAD")
        message = str(caught.exception)
        self.assertIn("[REDACTED]", message)
        for secret in (token, f"x-access-token:{token}", encoded, header):
            self.assertNotIn(secret, message)

    def test_missing_smart_http_token_aborts_plan_before_local_removal(self):
        branch = "agentos/0"
        http, paths = self.fixture(
            refs=(branch,), prs=[pr(branch, state="closed")])
        http.git_remote = "https://github.com/acme/widget.git"
        http.token = ""
        report = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        self.assertFalse(report.discovery_complete)
        self.assertEqual(report.planned_worktrees, [])
        self.assertEqual(report.planned_branches, [])
        self.assertTrue(paths[0][0].exists())
        self.assertIn("token is missing or unsafe", report.errors[0])

    def test_dry_run_default_cli_never_mutates(self):
        fake_report = housekeeping.Report("dry-run")
        fake_report.planned_worktrees = ["/candidate"]
        with mock.patch.object(housekeeping, "Housekeeper") as keeper:
            keeper.return_value.run.return_value = fake_report
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = housekeeping.main([
                    "--state-root", str(self.root / "state")])
        self.assertEqual(code, 0)
        self.assertFalse(keeper.call_args.kwargs["execute"])
        self.assertEqual(json.loads(output.getvalue())["mode"], "dry-run")

    def test_execute_cli_selects_execute_mode(self):
        fake_report = housekeeping.Report("execute")
        with mock.patch.object(housekeeping, "Housekeeper") as keeper:
            keeper.return_value.run.return_value = fake_report
            with contextlib.redirect_stdout(io.StringIO()):
                code = housekeeping.main(["--execute", "--state-root",
                                           str(self.root / "state"),
                                           "--confirm-plan-digest", "abc"])
        self.assertEqual(code, 0)
        self.assertTrue(keeper.call_args.kwargs["execute"])
        self.assertEqual(
            keeper.call_args.kwargs["confirm_plan_digest"], "abc")

    def test_retired_process_compaction_flag_is_refused(self):
        # Terminal process compaction read the retired SQLite graph. The flag
        # is gone, so the parser refuses it before any cleanup starts.
        with mock.patch.object(housekeeping, 'Housekeeper',
                               side_effect=AssertionError('cleanup started')), \
                contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as raised:
            housekeeping.main(['--state-root', str(self.root / 'state'),
                               '--process-before', '2026-01-03T00:00:00Z'])
        self.assertEqual(raised.exception.code, 2)

    def test_pagination_maps_every_historical_run(self):
        first_path, first_branch = self.add_worktree("first")
        second_path, second_branch = self.add_worktree("second")
        rows1 = [execution_row(
            "M1", "MERGED", self.repo, first_path, first_branch)]
        rows2 = [execution_row(
            "M2", "CANCELLED", self.repo, second_path, second_branch)]
        details = {
            "M1": detail("M1", "MERGED", self.repo),
            "M2": detail("M2", "CANCELLED", self.repo),
        }
        replays = {
            "M1": replay("M1", self.repo, first_path, first_branch),
            "M2": replay("M2", self.repo, second_path, second_branch),
        }
        http = FakeHTTP([
            page(rows1, more=True, cursor="older", total=2),
            page(rows2, total=2),
        ], details, replays)
        keeper = housekeeping.Housekeeper(http, self.worktrees, {}, False)
        found = keeper._discover()
        self.assertEqual(set(found), {first_path.resolve(), second_path.resolve()})
        self.assertIn("cursor=older", http.local_calls[1])
        self.assertEqual(len(http.local_calls), 2)
        self.assertTrue(all(
            call.startswith(
                "/api/agent/v1/missions?projection=execution&limit=100")
            for call in http.local_calls))

    def test_pagination_rejects_a_changed_graph_snapshot(self):
        first_path, first_branch = self.add_worktree("snapshot-first")
        second_path, second_branch = self.add_worktree("snapshot-second")
        http = FakeHTTP([
            page([execution_row(
                "M1", "MERGED", self.repo, first_path, first_branch)],
                more=True, cursor="older", total=2, checked=10),
            page([execution_row(
                "M2", "MERGED", self.repo, second_path, second_branch)],
                total=2, checked=11),
        ], {
            "M1": detail("M1", "MERGED", self.repo),
            "M2": detail("M2", "MERGED", self.repo),
        }, {})

        report = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()

        self.assertFalse(report.discovery_complete)
        self.assertIn("graph changed during pagination", report.errors[0])
        self.assertEqual(report.planned_worktrees, [])

    def test_unverified_or_observation_only_chain_is_refused(self):
        path, branch = self.add_worktree("unverified")
        rows = [execution_row("M1", "CANCELLED", self.repo, path, branch)]
        # A native page whose proof is only a background observation reports
        # null counts and an unhealthy chain; a delete tool must not act on it.
        observed = page(rows, healthy=False, checked=None, grandfathered=None)
        observed["integrity"]["observation_only"] = True
        with self.assertRaisesRegex(
                housekeeping.HousekeepingError, "integrity incomplete"):
            housekeeping.Housekeeper(
                FakeHTTP([observed], {}, {}), self.worktrees, {},
                execute=False)._discover()
        # A healthy verdict without integer coverage is still not evidence.
        with self.assertRaisesRegex(
                housekeeping.HousekeepingError, "integrity malformed"):
            housekeeping.Housekeeper(
                FakeHTTP([page(rows, checked=None)], {}, {}), self.worktrees,
                {}, execute=False)._discover()

    def test_outside_path_and_unregistered_directory_are_ignored_or_skipped(self):
        outside = self.root / "outside"
        subprocess.run(["git", "-C", self.repo, "worktree", "add", "-qb",
                        "agentos/outside", outside], check=True)
        arbitrary = self.worktrees / "arbitrary"
        arbitrary.mkdir()
        rows = [
            execution_row(
                "OUT", "MERGED", self.repo, outside, "agentos/outside"),
            execution_row(
                "ARB", "MERGED", self.repo, arbitrary, "agentos/arbitrary"),
        ]
        http = FakeHTTP([page(rows)], {
            mid: detail(mid, "MERGED", self.repo) for mid in ("OUT", "ARB")
        }, {
            "OUT": replay("OUT", self.repo, outside, "agentos/outside"),
            "ARB": replay("ARB", self.repo, arbitrary, "agentos/arbitrary"),
        }, {"/repos/acme/widget/git/matching-refs/heads/agentos/"
            "?per_page=100&page=1": []})
        report = housekeeping.Housekeeper(http, self.worktrees, {}, False).run()
        self.assertEqual(len(report.worktrees), 1)
        self.assertIn("not a registered", report.worktrees[0]["reason"])
        self.assertTrue(outside.exists())
        self.assertTrue(arbitrary.exists())

    def test_remote_run_root_does_not_block_local_cleanup_discovery(self):
        path, branch = self.add_worktree("local")
        remote = self.root / "remote-host" / "repo"
        rows = [
            execution_row("LOCAL", "MERGED", self.repo, path, branch),
            execution_row(
                "REMOTE", "MERGED", self.repo, remote,
                "agentos/remote"),
        ]
        rows[1]["runs"][0]["execution_context"]["repository_root"] = str(remote)
        http = FakeHTTP([page(rows)], {
            "LOCAL": detail("LOCAL", "MERGED", self.repo),
            "REMOTE": detail("REMOTE", "MERGED", self.repo),
        }, {})

        keeper = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False)
        found = keeper._discover()

        self.assertEqual(set(found), {path.resolve()})
        self.assertEqual(
            keeper.branch_owners[("acme/widget", "agentos/remote")],
            {"REMOTE": "MERGED"},
        )

    def test_incomplete_api_evidence_aborts_execute_before_git_mutation(self):
        path, branch = self.add_worktree()
        row = {"mission_id": "M", "displayed_state": "MERGED"}
        http = FakeHTTP([page([row], healthy=False)], {}, {})
        with mock.patch.object(housekeeping, "_git") as git:
            report = housekeeping.Housekeeper(
                http, self.worktrees, {}, execute=True).run()
        self.assertFalse(report.discovery_complete)
        git.assert_not_called()
        self.assertTrue(path.exists())

    def test_conflicting_replay_ownership_aborts_discovery(self):
        path, branch = self.add_worktree()
        rows = [
            execution_row("M1", "MERGED", self.repo, path, branch),
            execution_row(
                "M2", "MERGED", self.repo, path, "agentos/different"),
        ]
        http = FakeHTTP([page(rows)], {
            mid: detail(mid, "MERGED", self.repo) for mid in ("M1", "M2")
        }, {
            "M1": replay("M1", self.repo, path, branch),
            "M2": replay("M2", self.repo, path, "agentos/different"),
        })
        report = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=True).run()
        self.assertFalse(report.discovery_complete)
        self.assertTrue(path.exists())

    def test_remote_ref_delete_uses_exact_sha_force_with_lease(self):
        branch = "agentos/0"
        http, paths = self.fixture(
            refs=(branch,), prs=[pr(branch, state="closed")])
        malicious = self.root / "malicious.git"
        subprocess.run(["git", "init", "--bare", "-q", malicious], check=True)
        subprocess.run(
            ["git", "-C", self.repo, "push", "-q", malicious,
             f"HEAD:refs/heads/{branch}"], check=True)
        subprocess.run(
            ["git", "-C", self.repo, "remote", "set-url", "origin",
             str(malicious)], check=True)
        report = self.execute_confirmed(http)
        label = "acme/widget:" + branch
        self.assertEqual(report.removed_branches, [label])
        exists = subprocess.run(
            ["git", "--git-dir", self.remote, "rev-parse", "--verify",
             f"refs/heads/{branch}"], capture_output=True)
        self.assertNotEqual(exists.returncode, 0)
        self.assertFalse(any(
            method == "DELETE" for method, _ in http.github_calls))
        malicious_ref = subprocess.run(
            ["git", "--git-dir", malicious, "rev-parse", "--verify",
             f"refs/heads/{branch}"], capture_output=True)
        self.assertEqual(malicious_ref.returncode, 0)
        self.assertTrue(all("graphql" not in path.lower()
                            for _, path in http.github_calls))

    def test_open_pr_keeps_remote_ref(self):
        branch = "agentos/0"
        http, _ = self.fixture(refs=(branch,), prs=[pr(branch, state="open")])
        report = self.execute_confirmed(http)
        self.assertEqual(report.removed_branches, [])
        self.assertFalse(any(method == "DELETE"
                             for method, _ in http.github_calls))

    def test_closed_pr_without_replay_owner_keeps_remote_ref(self):
        branch = "agentos/unowned"
        http, _ = self.fixture(
            refs=(branch,), prs=[pr(branch, state="closed")])
        report = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        row = next(item for item in report.branches
                   if item["name"].endswith(branch))
        self.assertEqual(row["action"], "skipped")
        self.assertEqual(row["owners"], [])
        self.assertIn("no replay ownership", row["reason"])
        self.assertFalse(any("/pulls?" in path and "unowned" in path
                             for _, path in http.github_calls))

    def test_remote_ref_requires_every_replay_owner_to_be_terminal(self):
        path, branch = self.add_worktree("shared")
        outside = self.root / "outside"
        rows = [
            execution_row("DONE", "MERGED", self.repo, path, branch),
            execution_row("LIVE", "RUNNING", self.repo, outside, branch),
        ]
        details = {
            "DONE": detail("DONE", "MERGED", self.repo),
            "LIVE": detail("LIVE", "RUNNING", self.repo),
        }
        replays = {
            "DONE": replay("DONE", self.repo, path, branch),
            "LIVE": replay("LIVE", self.repo, outside, branch),
        }
        head = subprocess.check_output(
            ["git", "-C", path, "rev-parse", "HEAD"], text=True).strip()
        refs_path = ("/repos/acme/widget/git/matching-refs/heads/agentos/"
                     "?per_page=100&page=1")
        http = FakeHTTP(
            [page(rows)], details, replays,
            {
                f"/repos/acme/widget/compare/main...{head}": {
                    "status": "identical"},
                refs_path: [{"ref": "refs/heads/" + branch,
                             "object": {"sha": head}}],
            })
        report = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        self.assertTrue(report.discovery_complete)
        self.assertEqual(report.branches[0]["action"], "skipped")
        self.assertIn("not all owning missions", report.branches[0]["reason"])
        self.assertEqual(
            {row["state"] for row in report.branches[0]["owners"]},
            {"MERGED", "RUNNING"})

    def test_registered_in_root_worktree_without_replay_is_visible(self):
        http, paths = self.fixture()
        orphan, orphan_branch = self.add_worktree("orphan")
        report = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        row = next(item for item in report.worktrees
                   if item["path"] == str(orphan.resolve()))
        self.assertEqual(row["branch"], orphan_branch)
        self.assertEqual(row["action"], "planned")
        self.assertIn("local branch retained", row["reason"])
        self.assertEqual(
            set(report.planned_worktrees),
            {str(paths[0][0].resolve()), str(orphan.resolve())},
        )

    def test_remote_enumeration_error_skips_remote_and_keeps_local_cleanup(self):
        http, paths = self.fixture()
        refs_path = ("/repos/acme/widget/git/matching-refs/heads/agentos/"
                     "?per_page=100&page=1")
        http.github_values[refs_path] = housekeeping.HousekeepingError(
            "ref enumeration unavailable")
        dry = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        http.reset()
        report = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=True,
            confirm_plan_digest=dry.plan_digest).run()
        self.assertTrue(report.discovery_complete)
        self.assertEqual(report.errors, [])
        self.assertFalse(paths[0][0].exists())
        self.assertFalse(any(method == "DELETE"
                             for method, _ in http.github_calls))

    def test_clean_unowned_worktree_is_removed_but_branch_is_retained(self):
        http, _ = self.fixture()
        orphan, branch = self.add_worktree("orphan")

        report = self.execute_confirmed(http)

        self.assertFalse(orphan.exists())
        self.assertIn(str(orphan.resolve()), report.removed_worktrees)
        retained = subprocess.run(
            ["git", "-C", self.repo, "rev-parse", "--verify", branch],
            capture_output=True,
        )
        self.assertEqual(retained.returncode, 0)

    def test_execute_requires_matching_fresh_plan_digest(self):
        for confirmation in (None, "stale"):
            with self.subTest(confirmation=confirmation):
                http, paths = self.fixture()
                report = housekeeping.Housekeeper(
                    http, self.worktrees, {}, execute=True,
                    confirm_plan_digest=confirmation).run()
                self.assertTrue(paths[0][0].exists())
                self.assertEqual(report.removed_worktrees, [])
                self.assertTrue(report.errors)
                subprocess.run(
                    ["git", "-C", self.repo, "worktree", "remove", "--force",
                     paths[0][0]], check=True)
                subprocess.run(
                    ["git", "-C", self.repo, "branch", "-D", paths[0][1]],
                    capture_output=True)

    def test_plan_digest_binds_worktree_head_and_pr_identity(self):
        http, paths = self.fixture(
            compare="ahead", prs=[pr("agentos/0", state="closed")])
        first = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        pulls_path = next(
            key for key in http.github_values if "/pulls?" in key)
        http.github_values[pulls_path][0]["number"] = 8
        http.reset()
        second = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        self.assertNotEqual(first.plan_digest, second.plan_digest)
        (paths[0][0] / "advance").write_text("advance")
        subprocess.run(["git", "-C", paths[0][0], "add", "advance"], check=True)
        subprocess.run(["git", "-C", paths[0][0], "commit", "-qm", "advance"],
                       check=True)
        advanced = subprocess.check_output(
            ["git", "-C", paths[0][0], "rev-parse", "HEAD"],
            text=True).strip()
        http.github_values[f"/repos/acme/widget/compare/main...{advanced}"] = {
            "status": "identical"}
        http.reset()
        report = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=True,
            confirm_plan_digest=second.plan_digest).run()
        self.assertIn("plan digest mismatch", report.errors[0])
        self.assertTrue(paths[0][0].exists())

    def test_closed_pr_must_prove_the_expected_exact_head(self):
        http, paths = self.fixture(
            compare="ahead",
            prs=[pr("agentos/0", state="closed", head="f" * 40)])
        report = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        self.assertIn(
            "no closed PR for exact HEAD", report.worktrees[0]["reason"])
        self.assertTrue(paths[0][0].exists())

    def test_owner_state_change_aborts_globally_before_mutation(self):
        http, paths = self.fixture()
        dry = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        http.reset()
        http.details["M0"] = detail("M0", "RUNNING", self.repo)
        report = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=True,
            confirm_plan_digest=dry.plan_digest).run()
        self.assertFalse(report.discovery_complete)
        self.assertIn("owner states changed", report.errors[0])
        self.assertTrue(paths[0][0].exists())

    def test_new_owner_in_fresh_predelete_enumeration_aborts(self):
        http, paths = self.fixture()
        dry = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        http.reset()
        keeper = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=True,
            confirm_plan_digest=dry.plan_digest)
        collect = keeper._collect_ownership
        calls = 0

        def changing_ownership():
            nonlocal calls
            snapshot = collect()
            calls += 1
            if calls != 2:
                return snapshot
            owners = copy.deepcopy(snapshot.branch_owners)
            owners[("acme/widget", "agentos/0")]["LIVE"] = "RUNNING"
            return housekeeping.OwnershipSnapshot(
                snapshot.evidence, owners, snapshot.repositories,
                "sha256:new-owner")

        with mock.patch.object(
                keeper, "_collect_ownership",
                side_effect=changing_ownership):
            report = keeper.run()

        self.assertFalse(report.discovery_complete)
        self.assertIn("complete ownership changed", report.errors[0])
        self.assertEqual(report.removed_worktrees, [])
        self.assertTrue(paths[0][0].exists())

    def test_advanced_remote_ref_aborts_globally_before_mutation(self):
        branch = "agentos/0"
        http, paths = self.fixture(
            refs=(branch,), prs=[pr(branch, state="closed")])
        dry = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        http.reset()
        ref = urllib.parse.quote(f"heads/{branch}", safe="/")
        http.github_values[
            f"/repos/acme/widget/git/ref/{ref}"] = {
                "object": {"sha": "f" * 40}}
        report = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=True,
            confirm_plan_digest=dry.plan_digest).run()
        self.assertFalse(report.discovery_complete)
        self.assertIn("remote ref changed", report.errors[0])
        self.assertTrue(paths[0][0].exists())
        self.assertFalse(any(
            method == "DELETE" for method, _ in http.github_calls))
    def test_changed_bound_push_url_aborts_before_mutation(self):
        branch = "agentos/0"
        http, paths = self.fixture(
            refs=(branch,), prs=[pr(branch, state="closed")])
        dry = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        http.reset()
        http.git_remote = ResponseSequence(
            self.remote, self.root / "different.git")
        report = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=True,
            confirm_plan_digest=dry.plan_digest).run()
        self.assertFalse(report.discovery_complete)
        self.assertIn("push target changed", report.errors[0])
        self.assertTrue(paths[0][0].exists())
    def test_inherited_git_rewrites_cannot_redirect_delete(self):
        branch = "agentos/0"
        http, paths = self.fixture(refs=(branch,), prs=[pr(branch, state="closed")])
        dry = housekeeping.Housekeeper(http, self.worktrees, {}, False).run()
        malicious = self.root / "rewrite-target.git"
        subprocess.run(["git", "init", "--bare", "-q", malicious], check=True)
        subprocess.run(["git", "-C", self.repo, "push", "-q", malicious,
                        f"HEAD:refs/heads/{branch}"], check=True)
        http.reset()
        with mock.patch.dict(
                housekeeping.os.environ, self.rewrite_env(malicious)):
            report = housekeeping.Housekeeper(
                http, self.worktrees, {}, execute=True,
                confirm_plan_digest=dry.plan_digest).run()
        self.assertEqual(report.removed_branches, ["acme/widget:" + branch])
        correct = subprocess.run(["git", "--git-dir", self.remote, "rev-parse",
            "--verify", f"refs/heads/{branch}"], capture_output=True)
        malicious_ref = subprocess.run(
            ["git", "--git-dir", malicious, "rev-parse", "--verify",
             f"refs/heads/{branch}"], capture_output=True)
        self.assertNotEqual(correct.returncode, 0)
        self.assertEqual(malicious_ref.returncode, 0)
    def test_force_with_lease_preserves_ref_advanced_at_delete_boundary(self):
        branch = "agentos/0"
        http, paths = self.fixture(
            refs=(branch,), prs=[pr(branch, state="closed")])
        dry = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        http.reset()
        subprocess.run(
            ["git", "-C", self.repo, "commit", "--allow-empty", "-qm",
             "advanced remote candidate"], check=True)
        advanced = subprocess.check_output(
            ["git", "-C", self.repo, "rev-parse", "HEAD"],
            text=True).strip()
        subprocess.run(
            ["git", "-C", self.repo, "push", "-q", "origin", "main"],
            check=True)
        real_push = housekeeping._isolated_push
        raced = False
        def advance_before_delete(repo, url, token, *args):
            nonlocal raced
            if not raced:
                raced = True
                subprocess.run(
                    ["git", "--git-dir", self.remote, "update-ref",
                     f"refs/heads/{branch}", advanced], check=True)
            return real_push(repo, url, token, *args)
        with mock.patch.object(
                housekeeping, "_isolated_push",
                side_effect=advance_before_delete):
            report = housekeeping.Housekeeper(
                http, self.worktrees, {}, execute=True,
                confirm_plan_digest=dry.plan_digest).run()
        live = subprocess.check_output(
            ["git", "--git-dir", self.remote, "rev-parse",
             f"refs/heads/{branch}"], text=True).strip()
        self.assertEqual(live, advanced)
        self.assertEqual(report.removed_branches, [])
        self.assertTrue(report.errors)
    def test_reopened_pr_at_delete_boundary_restores_exact_branch(self):
        branch = "agentos/0"
        http, paths = self.fixture(
            refs=(branch,), prs=[pr(branch, state="closed")])
        dry = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        http.reset()
        pulls_path = next(
            key for key in http.github_values if "/pulls?" in key)
        planned = subprocess.check_output(
            ["git", "--git-dir", self.remote, "rev-parse",
             f"refs/heads/{branch}"], text=True).strip()
        real_push = housekeeping._isolated_push
        malicious = self.root / "restore-rewrite.git"
        subprocess.run(["git", "init", "--bare", "-q", malicious], check=True)
        raced = False
        def reopen_before_delete(repo, url, token, *args):
            nonlocal raced
            deleting = (
                args[-1] == f":refs/heads/{branch}")
            if deleting and not raced:
                raced = True
                http.github_values[pulls_path] = [
                    pr(branch, state="open", head=planned)]
            return real_push(repo, url, token, *args)
        with mock.patch.dict(
                housekeeping.os.environ, self.rewrite_env(malicious)), \
             mock.patch.object(housekeeping, "_isolated_push",
                               side_effect=reopen_before_delete):
            report = housekeeping.Housekeeper(
                http, self.worktrees, {}, execute=True,
                confirm_plan_digest=dry.plan_digest).run()
        restored = subprocess.check_output(
            ["git", "--git-dir", self.remote, "rev-parse",
             f"refs/heads/{branch}"], text=True).strip()
        self.assertEqual(restored, planned)
        redirected = subprocess.run(
            ["git", "--git-dir", malicious, "rev-parse", "--verify",
             f"refs/heads/{branch}"], capture_output=True)
        self.assertNotEqual(redirected.returncode, 0)
        self.assertEqual(report.removed_branches, [])
        self.assertIn("branch restored", report.errors[0])

    def test_restore_init_failure_returns_a_structured_report(self):
        branch = "agentos/0"
        http, _ = self.fixture(
            refs=(branch,), prs=[pr(branch, state="closed")])
        dry = housekeeping.Housekeeper(http, self.worktrees, {}, False).run()
        http.reset()
        real_run = housekeeping.subprocess.run
        init_count = 0

        def fail_second_init(command, *args, **kwargs):
            nonlocal init_count
            if command[:3] == ["git", "init", "--bare"]:
                init_count += 1
                if init_count == 2:
                    raise subprocess.CalledProcessError(128, command)
            return real_run(command, *args, **kwargs)

        changed = housekeeping.HousekeepingError("post-delete proof changed")
        with mock.patch.object(
                housekeeping.Housekeeper, "_recheck_branch_prs",
                side_effect=[None, None, changed]), \
             mock.patch.object(
                 housekeeping.subprocess, "run", side_effect=fail_second_init):
            report = housekeeping.Housekeeper(
                http, self.worktrees, {}, True, dry.plan_digest).run()
        self.assertIn(
            "branch restoration failed: isolated Git init failed",
            report.errors[0])
        self.assertEqual(report.removed_branches, [])
    def test_immediate_worktree_recheck_stops_race_before_remove(self):
        http, paths = self.fixture()
        dry = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        http.reset()
        real = housekeeping._registered_worktrees
        calls = 0

        def advance_on_immediate(repo):
            nonlocal calls
            calls += 1
            values = real(repo)
            if calls == 3:
                target = paths[0][0].resolve()
                values[target] = housekeeping.Worktree(
                    target, "f" * 40, paths[0][1])
            return values

        with mock.patch.object(
                housekeeping, "_registered_worktrees",
                side_effect=advance_on_immediate):
            report = housekeeping.Housekeeper(
                http, self.worktrees, {}, execute=True,
                confirm_plan_digest=dry.plan_digest).run()
        self.assertTrue(paths[0][0].exists())
        self.assertEqual(report.removed_worktrees, [])
        self.assertIn("worktree identity changed", report.errors[0])
    def test_reopened_pr_is_rechecked_and_remote_delete_is_skipped(self):
        branch = "agentos/0"
        http, paths = self.fixture(
            refs=(branch,), prs=[pr(branch, state="closed")])
        dry = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=False).run()
        http.reset()
        pulls_path = next(key for key in http.github_values if "/pulls?" in key)
        closed = copy.deepcopy(http.github_values[pulls_path])
        opened = copy.deepcopy(closed)
        opened[0]["state"] = "open"
        http.github_values[pulls_path] = ResponseSequence(
            closed, opened)
        report = housekeeping.Housekeeper(
            http, self.worktrees, {}, execute=True,
            confirm_plan_digest=dry.plan_digest).run()
        self.assertFalse(report.discovery_complete)
        self.assertEqual(report.removed_branches, [])
        self.assertFalse(any(method == "DELETE"
                             for method, _ in http.github_calls))
        row = next(item for item in report.branches
                   if item["name"].endswith(branch))
        self.assertEqual(row["reason"], "discovery incomplete")

    def test_partial_git_failure_returns_error_and_does_not_claim_reclaimed(self):
        http, paths = self.fixture()
        real_git = housekeeping._git

        def fail_remove(repo, *args):
            if args[:2] == ("worktree", "remove"):
                raise housekeeping.HousekeepingError("simulated remove failure")
            return real_git(repo, *args)

        with mock.patch.object(housekeeping, "_git", side_effect=fail_remove):
            report = self.execute_confirmed(http)
        self.assertTrue(report.errors)
        self.assertEqual(report.reclaimed_bytes, 0)
        self.assertTrue(paths[0][0].exists())

    def test_main_returns_nonzero_for_partial_failure(self):
        failed = housekeeping.Report("execute")
        failed.errors.append("partial failure")
        with mock.patch.object(housekeeping, "Housekeeper") as keeper:
            keeper.return_value.run.return_value = failed
            with contextlib.redirect_stdout(io.StringIO()):
                code = housekeeping.main(["--execute", "--state-root",
                                           str(self.root / "state"),
                                           "--confirm-plan-digest", "abc"])
        self.assertEqual(code, 1)


class ExecutionSnapshotTests(NativeGraphCase):
    """The paginated execution snapshot on the native store."""

    def setUp(self):
        super().setUp()
        # Resolved: a macOS temporary directory sits behind the /var link.
        self.repo = self.root.resolve() / "repo"
        self.repo.mkdir()
        self.worktrees = self.root.resolve() / "state" / "worktrees"
        self.worktrees.mkdir(parents=True)

    def test_edge_only_ownership_change_invalidates_paginated_snapshot(self):
        service = self.make_service()
        missions = []
        for index in range(2):
            mission = self.mission(f"snapshot-{index}", goal=f"snapshot {index}", payload={
                "repository": {
                    "root": str(self.repo), "slug": "acme/widget",
                    "base_branch": "main", "base_commit": "a" * 40,
                },
            })
            run = self.graph.put_node("Run", {"allocation": {
                "repository_root": str(self.repo),
                "base_commit": "a" * 40,
                "branch_name": f"agentos/snapshot-{index}",
                "worktree_path": str(self.worktrees / f"snapshot-{index}"),
            }}, {"creator": "test"})
            self.graph.put_edge(mission.id, run.id, "executed_as")
            self.advance(mission.id, ("CANCELLED", "cancel"))
            missions.append(mission)
        detached = self.graph.put_node("Run", {"allocation": {
            "repository_root": str(self.repo),
            "base_commit": "a" * 40,
            "branch_name": "agentos/shared",
            "worktree_path": str(self.worktrees / "shared"),
        }}, {"creator": "test"})
        first = service.mission_execution_page(limit=1)
        checked = first["integrity"]["checked_count"]
        # Edge insertion is intentionally the only mutation: both endpoint
        # nodes already existed, so the node-chain count cannot detect it.
        self.graph.put_edge(missions[0].id, detached.id, "executed_as")
        second = service.mission_execution_page(
            limit=1, cursor=first["pagination"]["next_cursor"])
        self.assertEqual(second["integrity"]["checked_count"], checked)
        self.assertNotEqual(first["snapshot_token"], second["snapshot_token"])

        http = FakeHTTP([first, second], {}, {})
        with self.assertRaisesRegex(
                housekeeping.HousekeepingError,
                "ownership snapshot changed"):
            housekeeping.Housekeeper(
                http, self.worktrees, {}, execute=False)._discover()


if __name__ == "__main__":
    unittest.main()
