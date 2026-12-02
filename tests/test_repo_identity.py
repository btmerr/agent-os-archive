"""Canonical repository identity for admission across checkout paths."""

import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentos.repo_identity import (
    RepositoryIdentityError, load_alias_map, normalize_origin,
    resolve_repository_identity,
)
from agentos.repositories import RepositoryRegistry
from agentos.server import make_handler
from agentos.service import MissionService
from agentos.storage.project_graph import ProjectGraph
from agentos.workflow import WorkflowCommand
from agentos.storage.service_jobs import ServiceJobs

from support import copy_repository_fixture
from test_service_loop import GOOD_SCRIPT, StubEngine
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["/usr/bin/git", "-C", str(root), *args],
        capture_output=True, text=True, check=True,
        env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
             "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_COUNT": "0"},
    ).stdout.strip()


class RepositoryIdentityTest(NativeGraphCase):
    """Admission and submission identity on the PostgreSQL project graph."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.addClassCleanup(refuse_sqlite_graph())

    def setUp(self):
        super().setUp()
        # Resolved: macOS temporary directories sit behind the /var link.
        self.root = self.root.resolve()
        self.state_root = self.root / "state"
        self.first = self.root / "checkout-one"
        self.second = self.root / "checkout-two"
        # observe_submission_base's git refresh (agentos/repositories.py)
        # shells out without an explicit env=, so it inherits whatever
        # HOME/global config this process happens to have -- the real
        # machine's ~/.gitconfig, or residue any other module in the shard
        # left behind. Pin both to a per-test sandbox so the submission
        # tests below stay hermetic regardless of shard order or host.
        home = self.root / "home"
        home.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "0",
        }))
        # A loaded gate host can stretch even local git past the 8s
        # production bound, and a timeout here changes the OBSERVED
        # behavior (unverifiable-refusal or unknown-staleness instead of
        # the path under test). These tests exercise local file remotes
        # only, so a generous bound removes load as a variable
        # (gate red on 3dbf1fe, 2026-08-10: 200 != 400 under load,
        # green 5/5 in isolation).
        self.enterContext(mock.patch.object(
            RepositoryRegistry, "_SUBMISSION_OBSERVATION_TIMEOUT", 120))
        copy_repository_fixture(self.first, origin=True)
        copy_repository_fixture(self.second, origin=True)
        self.service = self.make_service(
            engines={"stub": StubEngine(GOOD_SCRIPT)},
            repo_slots={"default": 1}, engine_slots={"stub": 4},
        )
        self._bound = set()

    def _bind(self, root: Path, *, service=None) -> None:
        """Bind a checkout to a service's project and host (this fixture's
        by default), as the native store requires before it admits or
        accepts work there. The bound project is the native repository
        identity."""
        root = root.as_posix()
        if root not in self._bound:
            service = service or self.service
            self.identities.bind_checkout(
                self.scope.workspace, service.registry.host, root, service.graph.project)
            self._bound.add(root)

    def _active(self, root: Path, paths=("src/a.py",)) -> str:
        """An active Mission that holds the repository's cap and leases.
        It holds them from VERIFYING: a native RUNNING Mission also needs a
        registered process, which no admission question here is about."""
        self._bind(root)
        self._actives = getattr(self, "_actives", 0) + 1
        mission = self.mission(
            f"active-{self._actives}", goal="active identity holder",
            payload={"engine": "stub",
                     "repository": {"root": root.as_posix(), "slug": None},
                     "writable_paths": list(paths)})
        self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"),
                     ("VERIFYING", "verify_begin"))
        return mission.id

    def _admit(self, mission_id: str, payload: dict, engine_id: str, *, service=None):
        """The admission verdict for an APPROVED candidate Mission; the
        native controller reads the candidate's own row. A blocker names
        the Mission that holds the cap or lease."""
        service = service or self.service
        self._bind(Path(payload["repository"]["root"]), service=service)
        self.mission(mission_id, goal="candidate", payload=payload, graph=service.graph)
        self.advance(mission_id, ("APPROVED", "approve"), graph=service.graph)
        return service._admission_blocker(mission_id, payload, engine_id)

    def _cancel(self, mission_id: str) -> None:
        """Take an active Mission out of the active set by command."""
        version = int(self.graph.mission_rows(mission_id=mission_id, limit=1)[0]["workflow_version"])
        self.workflow.apply(self.scope, self.project, WorkflowCommand(
            mission_id=mission_id, to_state="CANCELLED", trigger="cancel",
            expected_version=version), key=f"{mission_id}:cancel")

    @staticmethod
    def _candidate(root: Path, paths=("docs/out.md",)) -> dict:
        return {
            "engine": "stub",
            "repository": {"root": root.as_posix(), "slug": None},
            "writable_paths": list(paths),
        }

    def _submission_checkout(
        self, *, stale: bool,
    ) -> tuple[Path, Path, Path, str, str]:
        remote = self.root / "submission-remote.git"
        publisher = self.root / "submission-publisher"
        canonical = self.root / "submission-canonical"
        alias = self.root / "submission-alias"
        subprocess.run(
            ["/usr/bin/git", "init", "--bare", "-q", str(remote)],
            check=True, capture_output=True, text=True)
        copy_repository_fixture(publisher, origin=True)
        _git(publisher, "remote", "set-url", "origin", str(remote))
        _git(publisher, "push", "-q", "origin", "HEAD:refs/heads/main")
        _git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
        stale_base = _git(publisher, "rev-parse", "HEAD")
        if stale:
            subprocess.run(
                ["/usr/bin/git", "clone", "-q", str(remote), str(canonical)],
                check=True, capture_output=True, text=True)

        (publisher / "newer.txt").write_text("newer\n", encoding="utf-8")
        _git(publisher, "add", "newer.txt")
        _git(
            publisher, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "newer remote default branch")
        newer = _git(publisher, "rev-parse", "HEAD")
        _git(publisher, "push", "-q", "origin", "HEAD:refs/heads/main")
        if not stale:
            subprocess.run(
                ["/usr/bin/git", "clone", "-q", str(remote), str(canonical)],
                check=True, capture_output=True, text=True)
        alias.symlink_to(canonical, target_is_directory=True)
        self._bind(canonical)
        RepositoryRegistry(self.state_root)._save({
            "acme/widget": {
                "slug": "acme/widget", "root": str(canonical),
                "source": "github", "status": "linked",
            },
        })
        return canonical, alias, remote, stale_base, newer

    def _submit_spec(
        self, repo_root: Path, *, allow_stale_base: object = None,
    ) -> tuple[int, dict, mock.Mock]:
        from agentos.storage.bearer import CredentialAdmin, PostgresPrincipalStore
        from agentos.storage.replay import RequestReplay

        # The agent bearer is an explicitly enrolled owner of this project.
        workspace = self.scope.workspace
        agent = self.identities.principal(
            workspace, self.identities.person(workspace, "agent"),
            provider="legacy-agent-api", subject="repo-identity-agent")
        self.identities.membership(workspace, self.project, agent, "owner")
        # A token hash is unique across workspaces.
        token = f"repo-identity-submission-token-{workspace}"
        issuer = CredentialAdmin(self.admin, workspace)
        issuer.enroll("repo-identity-agent", token)
        issuer.set_owner("repo-identity-agent", True)
        replay = RequestReplay(self.database, lambda subject: self.database.resolve_verified_identity(
            workspace, provider="legacy-agent-api", subject=subject))
        jobs = ServiceJobs(self.service)
        handler = make_handler(
            self.service, jobs, ts_identity=None,
            principal_store=PostgresPrincipalStore(self.database, workspace),
            request_replay=replay)
        self.addCleanup(handler.close_contexts)
        body = {"spec": {"goal": "identity submission"},
                "repo_root": str(repo_root)}
        if allow_stale_base is not None:
            body["allow_stale_base"] = allow_stale_base
        encoded = json.dumps(body).encode()
        request = handler.__new__(handler)
        request.path = "/api/agent/v1/specs"
        request.command = "POST"
        request.request_version = "HTTP/1.1"
        request.requestline = "POST /api/agent/v1/specs HTTP/1.1"
        request.client_address = ("127.0.0.1", 12345)
        request.headers = {
            "Authorization": f"Bearer {token}",
            "Content-Length": str(len(encoded)),
            "Content-Type": "application/json",
        }
        request.rfile = io.BytesIO(encoded)
        request.wfile = io.BytesIO()
        request.close_connection = True
        submitted = mock.Mock(return_value={"submitted": True})
        try:
            # On the class: a native request serves through a service of its
            # own. The engine mix is not under test; this fixture configures
            # no planning engine, which the route checks before submitting.
            with mock.patch.object(
                    MissionService, "submit_spec", submitted), mock.patch.object(
                    MissionService, "check_engine_mix", return_value={}):
                request.do_POST()
            raw = request.wfile.getvalue()
        finally:
            jobs.close()
        head, _, payload = raw.partition(b"\r\n\r\n")
        status = int(head.split(b"\r\n", 1)[0].split()[1])
        return status, json.loads(payload), submitted

    def test_origin_normalization_table(self):
        cases = {
            "https://GitHub.COM/Btmerr/Agent-OS-v1.git":
                "github.com/btmerr/agent-os-v1",
            "git@github.com:btmerr/agent-os-v1.git":
                "github.com/btmerr/agent-os-v1",
            "ssh://git@GITHUB.com/btmerr/agent-os-v1/":
                "github.com/btmerr/agent-os-v1",
            "git://Example.COM/Group/Widget.git":
                "example.com/Group/Widget",
            "ssh://git@example.com:2222/Group/Widget.git":
                "example.com:2222/Group/Widget",
        }
        for remote, expected in cases.items():
            with self.subTest(remote=remote):
                self.assertEqual(normalize_origin(remote), expected)
        self.assertIsNone(normalize_origin("/srv/local/widget.git"))
        self.assertIsNone(normalize_origin("file:///srv/local/widget.git"))

    def test_same_origin_checkouts_share_cap_and_protected_lease(self):
        holder = self._active(self.first)
        self.assertEqual(
            resolve_repository_identity(self.first),
            resolve_repository_identity(self.second),
        )
        capped = self._admit(
            "candidate-cap", self._candidate(self.second), "stub")
        self.assertEqual(
            capped, f"queued: repo concurrency cap (1) held by {holder}")

        # The first holder leaves the active set.
        self._cancel(holder)
        protected_holder = self._active(
            self.first, paths=("agentos/service.py",))
        leased = self._admit(
            "candidate-lease",
            self._candidate(self.second, paths=("agentos/service.py",)),
            "stub",
        )
        self.assertEqual(
            leased,
            f"queued: writable-path lease held by {protected_holder}",
        )
        # The lease is the protected holder's: it frees when that holder ends.
        self._cancel(protected_holder)
        self.assertIsNone(self._admit(
            "candidate-free",
            self._candidate(self.second, paths=("agentos/service.py",)),
            "stub",
        ))

    def test_distinct_origins_keep_independent_cap_and_lease_space(self):
        self._active(self.first, paths=("agentos/service.py",))
        distinct = self.root / "checkout-distinct"
        copy_repository_fixture(distinct, origin=True)
        _git(distinct, "remote", "set-url", "origin",
             "https://github.com/t/distinct.git")
        self.assertNotEqual(resolve_repository_identity(distinct),
                            resolve_repository_identity(self.first))
        # A distinct repository is a distinct native project.
        graph, self.graph = self.graph, ProjectGraph(self.database, self.scope, self.private)
        try:
            other = self.make_service(
                engines={"stub": StubEngine(GOOD_SCRIPT)},
                repo_slots={"default": 1}, engine_slots={"stub": 4},
            )
        finally:
            self.graph = graph
        self.assertIsNone(self._admit(
            "candidate-distinct",
            self._candidate(distinct, paths=("agentos/service.py",)),
            "stub", service=other,
        ))

    def test_alias_map_is_validated_and_malformed_map_refuses_admission(self):
        alias_path = self.state_root / "repository-aliases.json"
        alias_path.parent.mkdir(parents=True, exist_ok=True)
        alias_path.write_text(json.dumps({
            self.first.as_posix(): ["not", "an", "identity"],
        }), encoding="utf-8")
        with self.assertRaises(RepositoryIdentityError) as caught:
            load_alias_map(alias_path)
        self.assertEqual(
            caught.exception.code, "repository_identity.alias_map_invalid")
        self.assertEqual(
            self._admit(
                "candidate-invalid-alias",
                self._candidate(self.first), "stub"),
            "queued: native capacity admission is not configured "
            "(repository_identity.alias_map_invalid)",
        )

    def test_remoteless_aliases_and_absolute_path_fallback(self):
        local_one = self.root / "local-one"
        local_two = self.root / "local-two"
        copy_repository_fixture(local_one)
        copy_repository_fixture(local_two)
        alias_path = self.state_root / "repository-aliases.json"
        alias_path.parent.mkdir(parents=True, exist_ok=True)
        alias_path.write_text(json.dumps({
            "aliases": {
                local_one.as_posix(): "local:shared-widget",
                local_two.as_posix(): "local:shared-widget",
            },
        }), encoding="utf-8")
        self.assertEqual(
            resolve_repository_identity(
                local_one, alias_map_path=alias_path),
            "local:shared-widget",
        )
        self.assertEqual(
            resolve_repository_identity(
                local_two, alias_map_path=alias_path),
            "local:shared-widget",
        )
        holder = self._active(local_one)
        self.assertEqual(
            self._admit(
                "candidate-local-alias", self._candidate(local_two), "stub"),
            f"queued: repo concurrency cap (1) held by {holder}",
        )
        alias_path.unlink()
        expected = local_one.resolve().as_posix()
        self.assertEqual(resolve_repository_identity(local_one), expected)
        self.assertEqual(
            resolve_repository_identity(local_one / ".." / "local-one"),
            expected,
        )

    def test_dirty_canonical_checkout_refuses_submission_naming_files(self):
        # The managed clone is the submission base, never a working tree
        # (2026-09-14: a codex session left 15 dirty files there and every
        # mission failed with submission_base_diverged).
        canonical, alias, _, _, _ = self._submission_checkout(stale=False)
        (canonical / "README.md").write_text("edited in place\n", encoding="utf-8")

        status, result, submitted = self._submit_spec(alias)

        self.assertEqual(status, 400)
        self.assertEqual(result["error"], "repository.canonical_checkout_dirty")
        self.assertIn("README.md", result["detail"])
        self.assertIn(str(canonical), result["detail"])
        submitted.assert_not_called()
        self.assertEqual(_git(canonical, "status", "--porcelain").strip(), "M README.md")

    def test_off_branch_canonical_checkout_refuses_submission_naming_branch(self):
        canonical, alias, _, _, newer = self._submission_checkout(stale=False)
        _git(canonical, "checkout", "-q", "-b", "codex/experiment")

        status, result, submitted = self._submit_spec(alias)

        self.assertEqual(status, 400)
        self.assertEqual(result["error"], "repository.canonical_checkout_off_branch")
        self.assertIn("codex/experiment", result["detail"])
        self.assertIn("main", result["detail"])
        submitted.assert_not_called()
        self.assertEqual(_git(canonical, "symbolic-ref", "--short", "HEAD"), "codex/experiment")
        self.assertEqual(_git(canonical, "rev-parse", "HEAD"), newer)

    def test_diverged_canonical_checkout_refuses_direct_spec_submission(self):
        # "Stale but cleanly fast-forwardable" is no longer a refusal case
        # (see test_current_canonical_checkout_submits_normally's sibling,
        # test_explicit_opt_in_allows_deliberate_older_base: the registry
        # auto-refreshes a merely-behind checkout). Only genuine divergence
        # — local commits the origin default branch never saw — refuses.
        canonical, alias, _, stale_base, newer = self._submission_checkout(
            stale=True)
        (canonical / "local-only.txt").write_text(
            "local\n", encoding="utf-8")
        _git(canonical, "add", "local-only.txt")
        _git(canonical, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "local-only divergence")
        diverged_local_head = _git(canonical, "rev-parse", "HEAD")
        # show-ref is deliberately excluded from this snapshot: detecting
        # divergence requires a bounded `git fetch` first, which legitimately
        # advances the local remote-tracking refs even though the refusal
        # that follows never touches the local branch itself.
        before = (_git(canonical, "rev-parse", "HEAD"),
                  _git(canonical, "status", "--porcelain"),
                  _git(canonical, "show-ref", "--heads"))

        status, result, submitted = self._submit_spec(alias)

        self.assertEqual(status, 400)
        self.assertEqual(result["error"],
                         "repository.submission_base_diverged")
        self.assertEqual(result["service_code"],
                         "repository.submission_base_diverged")
        self.assertIn(str(canonical), result["detail"])
        self.assertIn(diverged_local_head, result["detail"])
        self.assertIn(newer, result["detail"])
        submitted.assert_not_called()
        self.assertEqual(
            (_git(canonical, "rev-parse", "HEAD"),
             _git(canonical, "status", "--porcelain"),
             _git(canonical, "show-ref", "--heads")),
            before,
        )

    def _selective_git_failure(self, marker: str):
        """subprocess.run wrapper that times out any git call whose argv
        mentions ``marker`` and runs everything else for real."""
        real = subprocess.run

        def wrapper(argv, **kwargs):
            if any(marker in str(part) for part in argv):
                raise subprocess.TimeoutExpired(argv, 1)
            return real(argv, **kwargs)

        return wrapper

    def test_local_git_failure_refuses_as_unverifiable(self):
        # LOCAL git failing is not origin trouble: reading the checkout's
        # own HEAD off disk failed, so nothing about the base is
        # trustworthy. Fail-open here shipped a 200 where divergence
        # should have refused (gate red 2026-08-10).
        _, alias, _, _, _ = self._submission_checkout(stale=True)

        with mock.patch(
                "agentos.repositories.subprocess.run",
                side_effect=self._selective_git_failure("rev-parse")):
            status, result, submitted = self._submit_spec(alias)

        self.assertEqual(status, 400)
        self.assertEqual(result["error"], "repository.staleness_unverifiable")
        self.assertEqual(result["service_code"],
                         "repository.staleness_unverifiable")
        submitted.assert_not_called()

    def test_origin_unreachable_keeps_never_stall_doctrine(self):
        # Recorded design: GitHub availability must never stall
        # submission. Origin I/O failing proceeds with staleness_unknown
        # surfaced — pinned so the local-failure refusal above can never
        # creep into the origin path.
        _, alias, _, _, _ = self._submission_checkout(stale=True)

        with mock.patch(
                "agentos.repositories.subprocess.run",
                side_effect=self._selective_git_failure("ls-remote")):
            status, result, submitted = self._submit_spec(alias)

        self.assertEqual(status, 200)
        self.assertTrue(result["staleness_unknown"])
        submitted.assert_called_once()

    def test_current_canonical_checkout_submits_normally(self):
        canonical, alias, _, _, newer = self._submission_checkout(stale=False)

        status, result, submitted = self._submit_spec(alias)

        self.assertEqual((status, result), (200, {"submitted": True}))
        self.assertEqual(_git(canonical, "rev-parse", "HEAD"), newer)
        submitted.assert_called_once()
        self.assertEqual(
            submitted.call_args.kwargs["repo_root"], str(canonical))

    def test_explicit_opt_in_allows_deliberate_older_base(self):
        canonical, alias, _, stale_base, _ = self._submission_checkout(
            stale=True)

        status, result, submitted = self._submit_spec(
            alias, allow_stale_base=True)

        self.assertEqual((status, result), (200, {"submitted": True}))
        self.assertEqual(_git(canonical, "rev-parse", "HEAD"), stale_base)
        submitted.assert_called_once()
        self.assertEqual(
            submitted.call_args.kwargs["repo_root"], str(canonical))

    def test_unreachable_remote_does_not_refuse_submission(self):
        canonical, alias, remote, _, _ = self._submission_checkout(stale=False)
        remote.rename(self.root / "submission-remote-unreachable.git")

        status, result, submitted = self._submit_spec(alias)

        self.assertEqual(
            (status, result),
            (200, {"submitted": True, "staleness_unknown": True}))
        submitted.assert_called_once()
        self.assertEqual(
            submitted.call_args.kwargs["repo_root"], str(canonical))


class WedgedFilesystemProbeTest(unittest.TestCase):
    """A hanging filesystem must produce a fast typed refusal, never a hang.

    2026-08-20: a wedged ~/Documents blocked open()/stat() forever; the
    serve hung before binding its port because identity resolution and the
    repository sweep touched a recorded root on that filesystem unbounded.
    """

    def setUp(self):
        from agentos import repo_identity
        self.repo_identity = repo_identity
        # Isolate the process-lifetime unreachable cache per test.
        self._saved = set(repo_identity._UNREACHABLE_ROOTS)
        repo_identity._UNREACHABLE_ROOTS.clear()

    def tearDown(self):
        self.repo_identity._UNREACHABLE_ROOTS.clear()
        self.repo_identity._UNREACHABLE_ROOTS.update(self._saved)

    def test_hanging_probe_times_out_typed_and_caches(self):
        import threading, time
        ri = self.repo_identity
        release = threading.Event()

        def hang():
            release.wait(30)

        started = time.monotonic()
        with mock.patch.object(ri, "PROBE_TIMEOUT_SECONDS", 0.2):
            with self.assertRaises(ri.RepositoryIdentityError) as caught:
                ri._bounded_probe("/wedged/root", hang, timeout=0.2)
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual(
            caught.exception.code, "repository_identity.unreachable")
        # Second probe refuses INSTANTLY from the cache without running work.
        ran = []
        with self.assertRaises(ri.RepositoryIdentityError):
            ri._bounded_probe("/wedged/root", lambda: ran.append(1))
        self.assertEqual(ran, [])
        release.set()

    def test_resolve_repository_identity_bounds_the_filesystem(self):
        import threading
        ri = self.repo_identity
        release = threading.Event()

        def hang(_root):
            release.wait(30)

        with mock.patch.object(ri, "_origin_for_checkout", hang):
            with mock.patch.object(ri, "PROBE_TIMEOUT_SECONDS", 0.2):
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(ri.RepositoryIdentityError) as c:
                        ri.resolve_repository_identity(tmp)
        self.assertEqual(c.exception.code, "repository_identity.unreachable")
        release.set()

    def test_root_is_reachable_git_false_on_timeout_and_missing(self):
        ri = self.repo_identity
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(ri.root_is_reachable_git(tmp))  # no .git
            subprocess.run(["/usr/bin/git", "-C", tmp, "init", "-q"],
                           check=True)
            self.assertTrue(ri.root_is_reachable_git(tmp))
        # A cached-unreachable root answers False, fast, without touching it.
        ri._UNREACHABLE_ROOTS.add("/wedged/other")
        self.assertFalse(ri.root_is_reachable_git("/wedged/other"))

    def test_bounded_resolve_returns_raw_on_timeout(self):
        import threading, time
        ri = self.repo_identity
        release = threading.Event()

        real_resolve = None

        def hang():
            release.wait(30)

        started = time.monotonic()
        with mock.patch.object(ri, "PROBE_TIMEOUT_SECONDS", 0.2):
            # Route the probe body into a hang regardless of platform stat
            # behavior by pre-marking nothing and patching the work through
            # _bounded_probe's public seam: a wedged path IS the work
            # hanging, so simulate with a probe that hangs.
            with self.assertRaises(ri.RepositoryIdentityError):
                ri._bounded_probe("/wedged/resolve", hang, timeout=0.2)
        # Now the root is cached unreachable: bounded_resolve degrades to
        # the raw string instantly instead of touching the filesystem.
        self.assertEqual(ri.bounded_resolve("/wedged/resolve"),
                         "/wedged/resolve")
        self.assertLess(time.monotonic() - started, 5.0)
        release.set()

    def test_bounded_resolve_healthy_path_resolves(self):
        ri = self.repo_identity
        with tempfile.TemporaryDirectory() as tmp:
            resolved = ri.bounded_resolve(tmp)
            self.assertEqual(resolved, str(Path(tmp).resolve().as_posix()))

    def test_healthy_probe_result_passes_through(self):
        ri = self.repo_identity
        self.assertEqual(ri._bounded_probe("/fine", lambda: "value"), "value")
        with self.assertRaises(KeyError):
            ri._bounded_probe("/fine", lambda: {}["missing"])



if __name__ == "__main__":
    unittest.main()
