"""RepositoryRegistry identity: v1-to-canonical migration and live re-observation."""

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agentos.repositories import RepositoryError, RepositoryRegistry


class RepositoryRegistryTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_root = self.root / "state"

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def git_repository(root: Path, remote: str) -> None:
        root.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(
            ["git", "-C", str(root), "remote", "add", "origin", remote],
            check=True)


class RegistryMigrationTest(RepositoryRegistryTestCase):
    def test_legacy_v1_keys_migrate_to_canonical_identity_on_load(self):
        self.state_root.mkdir(parents=True)
        (self.state_root / "repositories.json").write_text(json.dumps({
            "version": 1,
            "repositories": {
                "Acme/Widget": {
                    "slug": "Acme/Widget",
                    "root": "/repos/acme/widget",
                    "source": "github",
                    "status": "linked",
                    "linked_at": "2026-01-01T00:00:00Z",
                    "last_used": "2026-01-02T00:00:00Z",
                    "defaults": {
                        "planning": "codex", "execution": "codex",
                        "review": "auto",
                    },
                },
                "other/repo": {
                    "slug": "other/repo",
                    "root": "/repos/other/repo",
                    "source": "github",
                    "status": "linked",
                    "linked_at": "2026-02-01T00:00:00Z",
                    "last_used": "2026-02-02T00:00:00Z",
                    "defaults": {
                        "planning": "codex", "execution": "codex",
                        "review": "auto",
                    },
                },
            },
        }), encoding="utf-8")
        registry = RepositoryRegistry(self.state_root)

        rows = registry._load()

        self.assertEqual(
            set(rows), {"github.com/acme/widget", "github.com/other/repo"})
        widget = rows["github.com/acme/widget"]
        self.assertEqual(widget["slug"], "acme/widget")
        self.assertEqual(widget["root"], "/repos/acme/widget")
        self.assertEqual(widget["status"], "linked")
        self.assertEqual(widget["linked_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(widget["last_used"], "2026-01-02T00:00:00Z")
        self.assertEqual(widget["defaults"], {
            "planning": "codex", "execution": "codex", "review": "auto",
        })
        other = rows["github.com/other/repo"]
        self.assertEqual(other["root"], "/repos/other/repo")
        self.assertEqual(other["linked_at"], "2026-02-01T00:00:00Z")

    def test_canonical_format_keys_load_without_migration(self):
        self.state_root.mkdir(parents=True)
        (self.state_root / "repositories.json").write_text(json.dumps({
            "version": 1,
            "repositories": {
                "github.com/acme/widget": {
                    "slug": "acme/widget",
                    "root": "/repos/acme/widget",
                    "source": "github",
                    "status": "linked",
                },
            },
        }), encoding="utf-8")
        registry = RepositoryRegistry(self.state_root)

        rows = registry._load()

        self.assertEqual(set(rows), {"github.com/acme/widget"})
        self.assertEqual(rows["github.com/acme/widget"]["slug"], "acme/widget")

    def test_conflicting_legacy_and_canonical_keys_for_same_slug_refuse(self):
        self.state_root.mkdir(parents=True)
        (self.state_root / "repositories.json").write_text(json.dumps({
            "version": 1,
            "repositories": {
                "acme/widget": {
                    "slug": "acme/widget", "root": "/repos/acme/widget",
                    "source": "github", "status": "linked",
                },
                "github.com/acme/widget": {
                    "slug": "acme/widget", "root": "/repos/acme/widget-2",
                    "source": "github", "status": "linked",
                },
            },
        }), encoding="utf-8")
        registry = RepositoryRegistry(self.state_root)

        with self.assertRaises(RepositoryError) as caught:
            registry._load()
        self.assertEqual(
            caught.exception.code, "repository.registry_slug_conflict")

    def test_linking_a_legacy_registry_persists_canonical_keys(self):
        destination = self.root / "clones" / "acme" / "widget"
        destination.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(destination)], check=True)
        subprocess.run([
            "git", "-C", str(destination), "remote", "add", "origin",
            "https://github.com/acme/widget.git",
        ], check=True)
        registry = RepositoryRegistry(
            self.state_root, clone_root=self.root / "clones")
        registry._save({"acme/legacy": {
            "slug": "acme/legacy", "root": str(self.root / "legacy-checkout"),
            "source": "github", "status": "linked",
        }})

        job = registry.start_link("acme/widget")
        deadline = time.monotonic() + 3
        current = None
        while time.monotonic() < deadline:
            current = registry.job(job["id"])
            if current and current["status"] not in {"queued", "cloning"}:
                break
            time.sleep(.01)
        self.assertEqual(current["status"], "linked")

        raw = json.loads(
            (self.state_root / "repositories.json").read_text())
        self.assertEqual(
            set(raw["repositories"]),
            {"github.com/acme/legacy", "github.com/acme/widget"})


class RegistryHostChoicesTest(RepositoryRegistryTestCase):
    def test_host_flag_uses_git_presence_for_linked_and_discovered_roots(self):
        checkout = self.root / "local"
        self.git_repository(checkout, "https://github.com/acme/local.git")
        worktree = self.root / "worktree"
        worktree.mkdir()
        (worktree / ".git").write_text("gitdir: /elsewhere/worktrees/local\n")
        plain = self.root / "plain-directory"
        plain.mkdir()
        missing = self.root / "missing"
        registry = RepositoryRegistry(self.state_root)
        for linked in (False, True):
            with self.subTest(linked=linked):
                registry._save({
                    "acme/local": dict(slug="acme/local", root=str(checkout),
                                       source="github", status="linked"),
                    "acme/missing": dict(slug="acme/missing", root=str(missing),
                                         source="github", status="linked"),
                } if linked else {})
                listed = registry.list(discovered=[
                    {"root": str(root)}
                    for root in (checkout, worktree, plain, missing)
                ])
                flags = {row["root"]: row["on_this_host"] for row in listed}
                self.assertEqual(flags, {
                    str(checkout): True, str(worktree): True,
                    str(plain): False, str(missing): False,
                })

    def test_local_checkout_wins_over_other_host_regardless_of_order(self):
        local = self.root / "local"
        other = self.root / "other-host"
        self.git_repository(local, "https://github.com/acme/widget.git")
        registry = RepositoryRegistry(self.state_root)
        for roots in ((other, local), (local, other)):
            with self.subTest(roots=roots):
                listed = registry.list(discovered=[
                    {"root": str(root), "slug": "Acme/Widget"}
                    for root in roots
                ])
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0]["root"], str(local))
                self.assertEqual(listed[0]["aliases"], [str(other)])
                self.assertIs(listed[0]["on_this_host"], True)

    def test_linked_row_stays_canonical_even_when_other_checkout_is_local(self):
        local = self.root / "local"
        other = self.root / "other-host"
        self.git_repository(local, "https://github.com/acme/widget.git")
        registry = RepositoryRegistry(self.state_root)
        for linked, alias in ((other, local), (local, other)):
            with self.subTest(linked=linked):
                registry._save({"acme/widget": dict(
                    slug="acme/widget", root=str(linked),
                    source="github", status="linked")})
                listed = registry.list(discovered=[
                    {"root": str(alias), "slug": "acme/widget"}])
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0]["root"], str(linked))
                self.assertEqual(listed[0]["aliases"], [str(alias)])
                self.assertEqual(listed[0]["on_this_host"], linked == local)
                self.assertEqual(listed[0]["source"], "github")

    def test_reachable_remoteless_checkout_does_not_inherit_linked_identity(self):
        local = self.root / "remoteless"
        local.mkdir()
        subprocess.run(["git", "init", "-q", str(local)], check=True)
        registry = RepositoryRegistry(self.state_root)
        registry._save({"acme/widget": dict(
            slug="acme/widget", root=str(self.root / "linked"),
            source="github", status="linked")})
        listed = registry.list(discovered=[
            {"root": str(local), "slug": "acme/widget"}])
        row = next(row for row in listed if row["root"] == str(local))
        self.assertIsNone(row["slug"])
        self.assertTrue(row["on_this_host"])

    def test_node_picker_uses_registry_output_for_numbered_checkouts(self):
        numbered = [
            {"root": f"/data/agentos/repositories/{index}",
             "slug": f"acme/project-{index}"}
            for index in range(8)
        ]
        discovered = numbered + [
            {"root": "/repos/scratch"},
            {"root": "/other-host/offline", "slug": "acme/offline"},
        ]
        slugs = {row["root"]: row.get("slug") for row in discovered}
        registry = RepositoryRegistry(self.state_root)
        with mock.patch("agentos.repositories.root_is_reachable_git",
                        side_effect=lambda root: root != "/other-host/offline"), \
                mock.patch.object(registry, "_observed_github_slug",
                                  side_effect=slugs.get):
            listed = registry.list(discovered=discovered)
        fixture = self.root / "picker-rows.json"
        fixture.write_text(json.dumps(listed), encoding="utf-8")
        result = subprocess.run(
            ["node", "--test", str(Path(__file__).with_name("test_repository_picker.mjs"))],
            capture_output=True, text=True, timeout=60,
            env=dict(os.environ, REPOSITORY_PICKER_ROWS=str(fixture)))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class RemoteSpellingParityTest(RepositoryRegistryTestCase):
    def test_every_accepted_origin_spelling_resolves_the_same_linked_row(self):
        remotes = (
            "https://github.com/acme/widget.git",
            "git@github.com:acme/widget.git",
            "ssh://git@github.com/acme/widget.git",
            "https://github.com/Acme/Widget.git",
        )
        checkout = self.root / "checkout"
        self.git_repository(checkout, remotes[0])
        registry = RepositoryRegistry(self.state_root)
        registry._save({"acme/widget": {
            "slug": "acme/widget", "root": str(checkout),
            "source": "github", "status": "linked",
        }})
        for remote in remotes:
            with self.subTest(remote=remote):
                subprocess.run([
                    "git", "-C", str(checkout), "remote", "set-url",
                    "origin", remote,
                ], check=True)
                self.assertTrue(
                    registry.has_managed_planning_source(checkout))
                self.assertEqual(
                    registry.canonical_root(checkout), str(checkout))


class CanonicalRootReobservationTest(RepositoryRegistryTestCase):
    def test_changed_origin_reobserves_and_refuses_stale_inheritance(self):
        remote_a = "ssh://git@github.com/acme/anchor-a.git"
        remote_b = "ssh://git@github.com/acme/anchor-b.git"
        primary = self.root / "primary"
        second = self.root / "second"
        self.git_repository(primary, remote_a)
        self.git_repository(second, remote_b)
        registry = RepositoryRegistry(self.state_root)
        registry._save({
            "acme/anchor-a": {
                "slug": "acme/anchor-a", "root": str(primary),
                "source": "github", "status": "linked",
            },
            "acme/anchor-b": {
                "slug": "acme/anchor-b", "root": str(second),
                "source": "github", "status": "linked",
            },
        })
        self.assertEqual(registry.canonical_root(primary), str(primary))

        subprocess.run([
            "git", "-C", str(primary), "remote", "set-url", "origin",
            remote_b,
        ], check=True)
        with mock.patch.object(
                registry, "_observed_github_slug",
                wraps=registry._observed_github_slug) as observed:
            with self.assertRaises(RepositoryError) as caught:
                registry.canonical_root(primary)
        observed.assert_called()
        self.assertEqual(
            caught.exception.code,
            "repository.registered_root_origin_diverged")

    def test_unobservable_origin_keeps_trusting_the_registered_path(self):
        remote = "ssh://git@github.com/acme/widget.git"
        canonical = self.root / "canonical"
        self.git_repository(canonical, remote)
        registry = RepositoryRegistry(self.state_root)
        registry._save({"acme/widget": {
            "slug": "acme/widget", "root": str(canonical),
            "source": "github", "status": "linked",
        }})
        subprocess.run(
            ["git", "-C", str(canonical), "remote", "remove", "origin"],
            check=True)

        with mock.patch.object(
                registry, "_observed_github_slug",
                wraps=registry._observed_github_slug) as observed:
            self.assertEqual(
                registry.canonical_root(canonical), str(canonical))
        observed.assert_called()


class ForgedIdentityClaimTest(RepositoryRegistryTestCase):
    def test_forged_discovered_slug_is_ignored_when_live_origin_disagrees(self):
        remote_registered = "ssh://git@github.com/acme/widget.git"
        remote_real = "ssh://git@github.com/acme/other.git"
        widget_root = self.root / "widget-canonical"
        self.git_repository(widget_root, remote_registered)
        registry = RepositoryRegistry(self.state_root)
        registry._save({"acme/widget": {
            "slug": "acme/widget", "root": str(widget_root),
            "source": "github", "status": "linked",
        }})
        managed_root = (
            self.state_root / "planning-snapshots" / "job" / "worktree")
        self.git_repository(managed_root, remote_real)
        self.assertTrue(registry.is_managed_root(managed_root))
        forged_discovered = [
            {"root": str(managed_root), "slug": "acme/widget"}]

        with self.assertRaises(RepositoryError) as caught:
            registry.canonical_root(managed_root, discovered=forged_discovered)

        self.assertEqual(
            caught.exception.code, "repository.managed_alias_unresolved")

    def test_forged_slug_field_mismatched_with_registry_key_refuses_to_load(self):
        self.state_root.mkdir(parents=True)
        (self.state_root / "repositories.json").write_text(json.dumps({
            "version": 1,
            "repositories": {
                "acme/widget": {
                    "slug": "other/widget", "root": "/repos/acme/widget",
                    "source": "github", "status": "linked",
                },
            },
        }), encoding="utf-8")
        registry = RepositoryRegistry(self.state_root)

        with self.assertRaises(RepositoryError) as caught:
            registry._load()
        self.assertEqual(
            caught.exception.code, "repository.registry_unreadable")


if __name__ == "__main__":
    unittest.main()
