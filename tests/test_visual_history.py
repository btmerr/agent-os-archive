"""Visual Time Machine graph, artifact, restore, and browser API contracts."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import threading
from types import SimpleNamespace
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agentos.server import TS_LOGIN_HEADER, make_handler
from agentos.service import MissionService
from agentos.storage.runtime import http_authority
from agentos.storage.service_jobs import ServiceJobs
from agentos.visual_history import VisualHistory, VisualHistoryError
from agentos.visual_capture import (
    VisualCaptureError, capture_build_visuals, load_capture_manifest,
)
from agentos.work_product import WorkProduct
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
JPEG = b"\xff\xd8\xff\xe0contained-browser-capture"


def git(root: Path, *args: str) -> str:
    environment = {
        "PATH": "/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "HOME": str(root),
        "GIT_AUTHOR_NAME": "Visual History Test",
        "GIT_AUTHOR_EMAIL": "visual@example.test",
        "GIT_COMMITTER_NAME": "Visual History Test",
        "GIT_COMMITTER_EMAIL": "visual@example.test",
    }
    return subprocess.run(
        ["/usr/bin/git", *args], cwd=root, capture_output=True, text=True,
        check=True, env=environment,
    ).stdout.strip()


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class VisualHistoryFixture(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "main")
        (self.repo / "README.md").write_text("known visual\n")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-m", "known visual")
        self.commit = git(self.repo, "rev-parse", "HEAD")
        # Owner-spec planning only needs an engine inventory; restore never
        # invokes an adapter before the separately digest-bound approval.
        # NativeGraphCase.make_service roots the service at self.root / "state".
        self.state_root = self.root / "state"
        self.state_root.mkdir()
        self.service = self.make_service(
            oracle_transports={"codex": object(), "claude": object()},
            engines={"codex": object(), "claude": object()},
            engine_inventory={"codex", "claude"},
        )
        self.work = WorkProduct(self.service).create(
            text="Polish the visual Canvas", repo_root=str(self.repo),
            actor="brian",
        )
        self.history = VisualHistory(self.service)

    def capture(self, *, commit: str | None = None, runtime: bool = False,
                title: str = "Saved direction") -> dict:
        return self.history.capture(
            self.work["work_id"], title=title,
            summary="Captured after visual review.",
            source={
                "repository_root": str(self.repo),
                "commit": commit,
                "paths": ["README.md"] if commit else [],
            },
            view={
                "route": "/work", "viewport": {"width": 1440, "height": 900},
            },
            preview={
                "mime_type": "image/png",
                "base64": base64.b64encode(PNG).decode(),
            },
            runtime={
                "replay_commands": [["python3", "-m", "http.server"]],
                "verification_commands": [["git", "diff", "--check"]],
            } if runtime else {},
            attribution={
                "basis": "exact",
                "summary": "The prompt and source identity match.",
                "steps": [{
                    "kind": "execution", "label": "Recorded change",
                    "detail": "Updated the accepted visual direction.",
                    "source_refs": [self.work["revision"]["id"]],
                }],
            },
            actor="brian",
        )


class VisualHistoryTest(VisualHistoryFixture):
    def test_capture_reuses_existing_taxonomy_and_content_addressed_preview(self):
        captured = self.capture(commit=self.commit)
        self.assertEqual(captured["replay"]["key"], "code_restorable")
        self.assertTrue(captured["is_current"])
        self.assertEqual(captured["number"], 1)

        evidence = self.graph.require(captured["id"])
        self.assertEqual((evidence.type, evidence.payload["kind"]),
                         ("Evidence", "visual_version"))
        lineage = self.graph.neighbors(
            evidence.id, edge_type="derived_from", direction="out")
        self.assertEqual([node.id for _, node in lineage],
                         [self.work["revision"]["id"]])
        body, mime = self.history.artifact(captured["preview"]["digest"])
        self.assertEqual((body, mime), (PNG, "image/png"))

    def test_runtime_recipe_strengthens_but_missing_source_degrades_truthfully(self):
        visual_only = self.capture(title="Visual only")
        replayable = self.capture(
            commit=self.commit, runtime=True, title="Runtime replay")
        page = self.history.list(self.work["work_id"])
        self.assertEqual(
            [row["replay"]["key"] for row in page["versions"]],
            ["visual_reference", "runtime_replayable"],
        )
        self.assertFalse(visual_only["actions"]["restore"])
        self.assertTrue(replayable["actions"]["restore"])

    def test_code_restorable_claim_requires_commit_and_paths_to_exist(self):
        with self.assertRaisesRegex(
                VisualHistoryError, "visual_history.source_unavailable"):
            self.history.capture(
                self.work["work_id"], title="False source claim",
                source={
                    "repository_root": str(self.repo),
                    "commit": self.commit,
                    "paths": ["missing-at-this-commit.txt"],
                },
                actor="brian",
            )
        self.assertEqual(self.history.list(self.work["work_id"])["versions"], [])

    def test_known_good_changes_by_superseding_receipt_without_mutation(self):
        first = self.capture(commit=self.commit, title="First")
        second = self.capture(commit=self.commit, title="Second")
        first_digest = self.graph.require(first["id"]).digest
        self.history.mark_known_good(
            self.work["work_id"], first["id"], actor="brian")
        page = self.history.mark_known_good(
            self.work["work_id"], second["id"], actor="brian")
        self.assertEqual(page["known_good_version_id"], second["id"])
        self.assertEqual(self.graph.require(first["id"]).digest, first_digest)

        markers = [
            node for node in self.graph.nodes_of_type("Receipt", limit=50)
            if node.payload.get("effect") == "visual_version_known_good"
        ]
        self.assertEqual(len(markers), 2)
        newest = max(markers, key=lambda node: node.id)
        predecessor = self.graph.neighbors(
            newest.id, edge_type="supersedes", direction="out")
        self.assertEqual([node.id for _, node in predecessor],
                         [min(markers, key=lambda node: node.id).id])

    def test_visual_reference_refuses_restore_without_creating_a_mission(self):
        version = self.capture()
        before = len(self.graph.nodes_of_type("Mission", limit=100))
        with self.assertRaisesRegex(
                VisualHistoryError, "visual_history.not_code_restorable"):
            self.history.restore(
                self.work["work_id"], version["id"],
                restore_token="visual-only-restore", actor="brian")
        self.assertEqual(
            len(self.graph.nodes_of_type("Mission", limit=100)), before)

    def test_restore_creates_real_spec_ready_build_and_is_idempotent(self):
        version = self.capture(commit=self.commit, runtime=True)
        with mock.patch.object(
                self.service, "check_engine_mix", return_value={}), \
                mock.patch.object(
                    self.service, "_planning_execution_engines",
                    return_value={
                        "codex", "claude", "grok", "kimi", "opencode",
                        "hermes",
                    }):
            first = self.history.restore(
                self.work["work_id"], version["id"],
                restore_token="restore-version-one", actor="brian")
        mission_id = first["build"]["id"]
        self.assertEqual(first["status"], "build_created")
        self.assertEqual(self.service.show(mission_id)["state"], "SPEC_READY")
        mission = self.graph.require(mission_id)
        self.assertIn(self.commit, mission.payload["outcome"])
        self.assertEqual(mission.payload["writable_paths"], ["README.md"])
        self.assertIn("No reset", " ".join(mission.payload["excluded_scope"]))

        second = self.history.restore(
            self.work["work_id"], version["id"],
            restore_token="restore-version-one", actor="brian")
        self.assertTrue(second["idempotent"])
        self.assertEqual(second["build"]["id"], mission_id)
        self.assertEqual(len([
            node for node in self.graph.nodes_of_type("Mission", limit=100)
            if node.id == mission_id
        ]), 1)

    def test_concurrent_restore_retry_token_creates_at_most_one_build(self):
        version = self.capture(commit=self.commit, runtime=True)
        barrier = threading.Barrier(2)
        results: list[dict] = []
        errors: list[Exception] = []

        def restore_once() -> None:
            try:
                results.append(self.history.restore(
                    self.work["work_id"], version["id"],
                    restore_token="concurrent-restore", actor="brian"))
            except Exception as exc:  # one in-flight retry may fail closed
                errors.append(exc)

        with mock.patch.object(
                self.service, "check_engine_mix", return_value={}), \
                mock.patch.object(
                    self.service, "_planning_execution_engines",
                    return_value={
                        "codex", "claude", "grok", "kimi", "opencode",
                        "hermes",
                    }), \
                mock.patch.object(
                    self.history, "_require_commit",
                    side_effect=lambda *_: barrier.wait(timeout=5)), \
                mock.patch.object(
                    self.service, "submit_spec",
                    wraps=self.service.submit_spec) as submit:
            threads = [threading.Thread(target=restore_once) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=8)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(submit.call_count, 1)
        self.assertGreaterEqual(len(results), 1)
        self.assertTrue(all(
            isinstance(error, VisualHistoryError)
            and error.code == "visual_history.restore_already_recorded"
            for error in errors
        ))
        restores = [
            node for node in self.graph.nodes_of_type("Mission", limit=100)
            if node.payload.get("goal", "").startswith("Restore ")
        ]
        self.assertEqual(len(restores), 1)

    def test_unavailable_commit_preserves_visual_evidence_and_records_no_build(self):
        missing = "f" * 40
        # Simulate a commit that was available on the capture host but is no
        # longer present when restore runs (for example after shallow clone
        # replacement or remote-host retirement).
        with mock.patch.object(
                self.history, "_require_commit", return_value=None), \
                mock.patch.object(
                    self.history, "_require_paths_at_commit",
                    return_value=None):
            version = self.capture(commit=missing)
        with self.assertRaisesRegex(
                VisualHistoryError, "visual_history.source_unavailable"):
            self.history.restore(
                self.work["work_id"], version["id"],
                restore_token="missing-source", actor="brian")
        page = self.history.list(self.work["work_id"])
        self.assertEqual(page["versions"][0]["id"], version["id"])

    def test_automatic_capture_is_idempotent_and_stores_redacted_structure(self):
        mission = self.graph.put_node(
            "Mission", {"goal": "Render the accepted screen"},
            {"creator": "test"})
        run = self.graph.put_node(
            "Run", {"mission_id": mission.id}, {"creator": "test"})
        identity = {
            "key": "sha256:" + "a" * 64,
            "mission_id": mission.id, "run_id": run.id,
            "target_id": "desktop", "head_commit": self.commit,
        }
        capture = {
            "title": "Reviewed desktop",
            "source": {"repository_root": str(self.repo),
                       "commit": self.commit, "paths": ["README.md"]},
            "preview": {"mime_type": "image/png",
                        "base64": base64.b64encode(PNG).decode()},
            "structure": {
                "dom": "<main>ghp_abcdefghijklmnopqrstuvwxyz123456</main>",
                "accessibility": "- main: Product",
                "console": [{"type": "warning", "text": "bounded"}],
            },
        }
        first = self.history.capture_automatic(
            self.work["work_id"], capture_identity=identity, **capture)
        second = self.history.capture_automatic(
            self.work["work_id"], capture_identity=identity, **capture)
        self.assertFalse(first["idempotent"])
        self.assertTrue(second["idempotent"])
        self.assertEqual(first["id"], second["id"])
        node = self.graph.require(first["id"])
        descriptor = node.payload["structure"]["dom"]
        structure_path = (
            self.state_root / "artifacts" / "visual-versions" / "structure"
            / descriptor["digest"][7:9]
            / f"{descriptor['digest'][7:]}.zlib")
        import zlib
        stored = zlib.decompress(structure_path.read_bytes()).decode()
        self.assertIn("[REDACTED]", stored)
        self.assertNotIn("ghp_", stored)
        causal = self.graph.neighbors(
            node.id, edge_type="derived_from", direction="out")
        self.assertTrue({mission.id, run.id}.issubset(
            {related.id for _, related in causal}))


class VisualCaptureTest(VisualHistoryFixture):
    def test_candidate_scratch_results_and_changed_artifacts_are_refused(self):
        from agentos.visual_capture import BrowserCaptureAdapter
        manifest = self._manifest()
        for mode in ('scratch_only', 'artifact_changed'):
            class Runner:
                def __init__(inner, *, output_root):
                    inner.root = output_root
                def run(inner, **request):
                    self.assertIn('-I', request['argv'])
                    scratch = inner.root / 'scratch'
                    scratch.mkdir(exist_ok=True)
                    values = {'screenshot': JPEG, 'dom': b'<main>Observed</main>',
                              'accessibility': b'Observed', 'console': b'[]'}
                    for name, value in values.items():
                        (scratch / name).write_bytes(value)
                    row = {'target_id': 'desktop-home', **{name: name for name in values},
                           'sha256': {name: hashlib.sha256(value).hexdigest() for name, value in values.items()}}
                    packet = json.dumps({'ok': True, 'captures': [row]})
                    (scratch / 'visual-capture-result.json').write_text(packet)
                    stdout = inner.root / 'stdout'
                    stdout.write_text('' if mode == 'scratch_only' else 'AGENTOS_BROWSER_CAPTURE=' + packet)
                    if mode == 'artifact_changed':
                        (scratch / 'screenshot').write_bytes(JPEG + b'changed')
                    return SimpleNamespace(ok=True, stdout_path=str(stdout),
                                           containment={'scratch_root': str(scratch)})
            with self.subTest(mode=mode), self.assertRaisesRegex(VisualCaptureError, 'visual_capture.output_invalid'):
                BrowserCaptureAdapter(self.root / mode, runner_factory=Runner,
                    browser_resolver=lambda: (Path('/usr/bin/true'), Path('/usr/bin'))).capture(
                        repository_root=self.repo, base_commit=self.commit,
                        head_commit=self.commit, manifest=manifest)

    def _manifest(self) -> dict:
        manifest = {
            "contract_version": 1,
            "server": {
                "command": ["python3", "-m", "http.server", "{port}",
                            "--bind", "127.0.0.1"],
                "ready_path": "/", "timeout_seconds": 10,
            },
            "targets": [{
                "id": "desktop-home", "title": "Desktop home", "path": "/",
                "viewport": {"width": 1280, "height": 800},
            }],
        }
        config = self.repo / ".agentos"
        config.mkdir(exist_ok=True)
        (config / "visual-capture.json").write_text(json.dumps(manifest))
        return load_capture_manifest(self.repo)

    def test_manifest_is_strict_bounded_and_local(self):
        manifest = self._manifest()
        self.assertEqual(manifest["targets"][0]["wait_for"], "body")
        raw = json.loads((self.repo / ".agentos/visual-capture.json").read_text())
        raw["targets"][0]["path"] = "https://example.com/escape"
        (self.repo / ".agentos/visual-capture.json").write_text(json.dumps(raw))
        with self.assertRaisesRegex(
                VisualCaptureError, "visual_capture.manifest_invalid"):
            load_capture_manifest(self.repo)

    def test_build_boundary_appends_exact_visual_version_and_receipt_once(self):
        manifest = self._manifest()
        git(self.repo, "add", ".agentos/visual-capture.json")
        git(self.repo, "commit", "-m", "capture declaration")
        base = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "README.md").write_text("reviewed visual\n")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-m", "reviewed visual")
        head = git(self.repo, "rev-parse", "HEAD")
        mission = self.graph.put_node("Mission", {
            "goal": "Polish the rendered home",
            "repository": {"root": str(self.repo)},
            "work_binding": {"work_id": self.work["work_id"]},
            "verification_commands": [["git", "diff", "--check"]],
        }, {"creator": "test"})
        run = self.graph.put_node(
            "Run", {"mission_id": mission.id}, {"creator": "test"})
        review = self.graph.put_node("Review", {
            "approve": True, "shadow": False,
            "manifest": {"entries": [{
                "new_path": "README.md",
                "after": {"present": True, "path": "README.md"},
            }]},
        }, {"creator": "test"})
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        allocation = SimpleNamespace(
            worktree_path=self.repo, base_commit=base)

        class FakeAdapter:
            def capture(inner, **kwargs):
                self.assertEqual(kwargs["manifest"], manifest)
                self.assertEqual(kwargs["head_commit"], head)
                return {
                    "manifest_digest": "sha256:" + "b" * 64,
                    "browser": "chromium", "browser_version": "test",
                    "containment": {"applied": True,
                                    "network": "denied"},
                    "captures": [{
                        "target": manifest["targets"][0], "preview": JPEG,
                        "dom": "<main>Reviewed</main>",
                        "accessibility": "- main: Reviewed", "console": "[]",
                    }],
                }

        first = capture_build_visuals(
            self.service, mission_id=mission.id, run=run,
            allocation=allocation, head_commit=head,
            mission_payload=mission.payload, adapter=FakeAdapter())
        second = capture_build_visuals(
            self.service, mission_id=mission.id, run=run,
            allocation=allocation, head_commit=head,
            mission_payload=mission.payload, adapter=FakeAdapter())
        self.assertEqual(first["status"], "captured")
        self.assertEqual(second["version_ids"], first["version_ids"])
        versions = self.history.list(self.work["work_id"])["versions"]
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["source"]["commit"], head)
        self.assertEqual(versions[0]["source"]["paths"], ["README.md"])
        self.assertEqual(versions[0]["capture"]["mission_id"], mission.id)
        receipts = [node for node in self.graph.nodes_of_type(
            "Receipt", limit=100)
            if node.payload.get("effect") == "visual_capture_completed"]
        self.assertEqual(len(receipts), 1)

    def test_capture_failure_is_degraded_evidence_not_an_exception(self):
        self._manifest()
        mission = self.graph.put_node("Mission", {
            "repository": {"root": str(self.repo)},
            "work_binding": {"work_id": self.work["work_id"]},
        }, {"creator": "test"})
        run = self.graph.put_node("Run", {}, {"creator": "test"})

        class FailingAdapter:
            def capture(inner, **_kwargs):
                raise VisualCaptureError(
                    "visual_capture.runtime_failed", "preview refused")

        result = capture_build_visuals(
            self.service, mission_id=mission.id, run=run,
            allocation=SimpleNamespace(
                worktree_path=self.repo, base_commit=self.commit),
            head_commit=self.commit, mission_payload=mission.payload,
            adapter=FailingAdapter())
        self.assertEqual(result, {
            "status": "degraded", "error": "visual_capture.runtime_failed"})
        self.assertEqual(self.history.list(
            self.work["work_id"])["versions"], [])
        failures = [node for node in self.graph.nodes_of_type(
            "Receipt", limit=100)
            if node.payload.get("effect") == "visual_capture_failed"]
        self.assertEqual(len(failures), 1)


BROWSER_LOGIN = "fixture-owner@example.test"


class VisualHistoryHTTPTest(VisualHistoryFixture):
    def setUp(self):
        super().setUp()
        # A native request runs on a service bound to its own transaction,
        # so these are replaced on the class.
        self.mix = mock.patch.object(
            MissionService, "check_engine_mix", return_value={})
        self.planning_engines = mock.patch.object(
            MissionService, "_planning_execution_engines",
            return_value={
                "codex", "claude", "grok", "kimi", "opencode", "hermes",
            })
        self.mix.start()
        self.planning_engines.start()
        self.addCleanup(self.mix.stop)
        self.addCleanup(self.planning_engines.stop)
        self.jobs = ServiceJobs(self.service)
        self.addCleanup(self.jobs.close)
        # The native browser owner is the one login the host links explicitly.
        self.graph.runtime_config = {"browser_login": BROWSER_LOGIN}
        handler = make_handler(
            self.service, self.jobs, ts_identity=BROWSER_LOGIN, _build_identity={
                "commit": "a" * 40, "tree": "b" * 40, "exact": True,
                "expected_match": True, "reason": None}, **http_authority(self.graph))
        self.addCleanup(handler.close_contexts)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._close_server)
        status, headers, _ = self.request("/work-preview", raw=True)
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.csrf = {
            "Cookie": cookie,
            "X-Agentos-Csrf": cookie.split("=", 1)[1],
            "Content-Type": "application/json",
        }

    def _close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, path, *, method="GET", body=None, headers=None,
                raw=False):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{path}",
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={TS_LOGIN_HEADER: BROWSER_LOGIN, **(headers or {})},
        )
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                data = response.read()
                content_type = response.headers.get("Content-Type", "")
                payload = (data if raw or "application/json" not in content_type
                           else json.loads(data))
                return response.status, dict(response.headers), payload
        except urllib.error.HTTPError as error:
            with error:
                return error.code, dict(error.headers), json.loads(error.read())

    def test_http_capture_list_artifact_known_good_and_restore(self):
        work_id = self.work["work_id"]
        route = f"/api/v1/work/{work_id}/visual-versions"
        payload = {
            "title": "HTTP Version",
            "source": {
                "repository_root": str(self.repo),
                "commit": self.commit,
                "paths": ["README.md"],
            },
            "view": {
                "route": "/work",
                "viewport": {"width": 390, "height": 844},
            },
            "preview": {
                "mime_type": "image/png",
                "base64": base64.b64encode(PNG).decode(),
            },
            "attribution": {"basis": "unknown", "steps": []},
        }
        denied, _, error = self.request(route, method="POST", body=payload)
        self.assertEqual((denied, error["error"]), (403, "csrf_required"))
        status, _, version = self.request(
            route, method="POST", body=payload, headers=self.csrf)
        self.assertEqual((status, version["label"]), (201, "Version 1"))

        status, _, page = self.request(route)
        self.assertEqual((status, page["mode"], len(page["versions"])),
                         (200, "live", 1))
        status, headers, artifact = self.request(
            version["preview"]["url"], raw=True)
        self.assertEqual((status, headers["Content-Type"], artifact),
                         (200, "image/png", PNG))
        self.assertIn("immutable", headers["Cache-Control"])

        status, _, marked = self.request(
            f"{route}/{version['id']}/known-good", method="POST", body={},
            headers=self.csrf)
        self.assertEqual((status, marked["known_good_version_id"]),
                         (201, version["id"]))
        status, _, restored = self.request(
            f"{route}/{version['id']}/restore", method="POST",
            body={"restore_token": "http-restore-one"}, headers=self.csrf)
        self.assertEqual((status, restored["status"], restored["build"]["state"]),
                         (201, "build_created", "Needs you"))

    def test_http_missing_records_and_invalid_restore_are_typed(self):
        status, _, missing = self.request(
            f"/api/v1/work/{self.work['work_id']}/visual-versions/missing/restore",
            method="POST", body={"restore_token": "typed-missing"},
            headers=self.csrf)
        self.assertEqual((status, missing["error"]),
                         (404, "visual_history.version_not_found"))


if __name__ == "__main__":
    unittest.main()
