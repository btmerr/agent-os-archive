"""Small durable registry for repositories Agent OS can work in.

Repository identity is operator configuration, not graph history.  The graph
still records which repository a mission used; this registry makes choosing
and linking one a first-class action without manufacturing graph nodes.
"""

from __future__ import annotations

import json
import os
import re
import fcntl
import hashlib
import shutil
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .git_inspection import trusted_git_executable
from .ids import ulid, utc_now
from .repo_identity import github_slug, root_is_reachable_git

_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_MANAGED_TEMP_COMPONENT = re.compile(
    r"^(?:agentos|agent-os)-(?:candidate|deploy|dogfood|mission|recovery|worktree)"
)


class RepositoryError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code}:{detail}" if detail else code)


class RepositoryRegistry:
    """Atomic state-file registry plus bounded background clone jobs."""

    # GitHub availability must never stall submission: every network call in
    # the submission-time refresh is bounded by this many seconds.
    _SUBMISSION_OBSERVATION_TIMEOUT = 8

    def __init__(self, state_root: Path, *, clone_root: Path | None = None, link_check=None) -> None:
        self.state_root = Path(state_root)
        self.path = self.state_root / "repositories.json"
        self.link_check = link_check
        self.clone_root = (
            Path(clone_root).expanduser()
            if clone_root is not None
            else Path.home() / "Agent OS Repositories"
        )
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _slug(value: object) -> str:
        slug = str(value or "").strip()
        if not _SLUG.fullmatch(slug) or ".." in slug:
            raise RepositoryError("repository.slug_invalid", slug)
        return slug.lower()

    @staticmethod
    def _identity_key(slug: object) -> str:
        """Canonical ``github.com/{slug}`` registry key for a bare slug."""
        text = str(slug or "").strip().lower()
        return f"github.com/{text}" if text else ""

    def _load(self) -> dict[str, dict[str, Any]]:
        """Load the registry, migrating legacy v1 bare-slug keys in memory.

        Rows may be keyed either by the legacy bare ``owner/repo`` slug or
        by the canonical ``github.com/owner/repo`` identity; both forms are
        accepted on read and always normalized to the canonical identity
        key here, without rewriting the file (the next ``_save`` -- e.g. a
        new link -- naturally persists the migrated form).
        """
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            raise RepositoryError("repository.registry_unreadable") from exc
        if not isinstance(raw, dict) or raw.get("version") != 1:
            raise RepositoryError("repository.registry_unreadable")
        rows = raw.get("repositories")
        if not isinstance(rows, dict):
            raise RepositoryError("repository.registry_unreadable")
        normalized: dict[str, dict[str, Any]] = {}
        for key, value in rows.items():
            if not isinstance(value, dict):
                raise RepositoryError("repository.registry_unreadable")
            try:
                slug = self._slug(value.get("slug"))
            except RepositoryError as exc:
                raise RepositoryError(
                    "repository.registry_unreadable", str(key)) from exc
            identity = self._identity_key(slug)
            raw_key = str(key or "").strip().lower()
            root = value.get("root")
            if (raw_key not in (slug, identity)
                    or value.get("source") != "github"
                    or value.get("status") != "linked"
                    or not isinstance(root, str)
                    or not root.strip()):
                raise RepositoryError(
                    "repository.registry_unreadable", identity)
            if identity in normalized:
                raise RepositoryError(
                    "repository.registry_slug_conflict", identity)
            normalized[identity] = {**value, "slug": slug}
        return normalized

    def _save(self, rows: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps(
            {"version": 1, "repositories": rows},
            indent=2, sort_keys=True,
        ) + "\n"
        fd, name = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=".repositories-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, self.path)
        except Exception:
            try:
                os.unlink(name)
            except OSError:
                pass
            raise

    def list(self, *, discovered: list[dict] | None = None) -> list[dict]:
        with self._lock:
            rows = self._load()
        merged = {
            self._normalized_root(row.get("root")): {
                **row, "on_this_host": root_is_reachable_git(row["root"]),
            }
            for row in rows.values()
            if row.get("root")
        }
        canonical_roots = set(merged)
        aliases: dict[str, set[str]] = {}
        observed_slugs: dict[str, str | None] = {}
        for row in discovered or []:
            root = str(row.get("root") or "")
            if not root:
                continue
            normalized = self._normalized_root(root)
            if normalized in canonical_roots:
                continue
            slug = str(row.get("slug") or "").lower()
            on_this_host = root_is_reachable_git(root)
            if normalized not in observed_slugs:
                observed_slugs[normalized] = self._observed_github_slug(root)
            observed = observed_slugs[normalized]
            # Missing roots retain their historical identity as aliases;
            # reachable checkouts still require a live origin match.
            if observed is None and not on_this_host:
                observed = slug or None
            observed_identity = self._identity_key(observed)
            if observed_identity in rows:
                canonical = rows[observed_identity]
                if normalized != self._normalized_root(
                        canonical.get("root")):
                    aliases.setdefault(observed, set()).add(root)
                continue
            if self.is_managed_root(root):
                if observed is None and self._identity_key(slug) in rows:
                    aliases.setdefault(slug, set()).add(root)
                continue
            merged.setdefault(normalized, {
                **row,
                **(
                    {"slug": observed} if observed is not None
                    else {"slug": None} if self._identity_key(slug) in rows
                    else {}
                ),
                "source": "graph", "status": "available",
                "on_this_host": on_this_host,
                "defaults": {"planning": "codex", "execution": "codex",
                             "review": "auto"},
            })
        for slug, roots in aliases.items():
            canonical = rows.get(self._identity_key(slug))
            if canonical is None:
                continue
            normalized = self._normalized_root(canonical.get("root"))
            if normalized in merged:
                merged[normalized]["aliases"] = sorted(roots)
        # Graph history can mention several ordinary checkouts of the same
        # repository. Keep one choice per GitHub identity so Work creation
        # cannot accidentally target an older checkout.
        by_slug: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for normalized, row in merged.items():
            slug = str(row.get("slug") or "").lower()
            if slug:
                by_slug.setdefault(slug, []).append((normalized, row))
        for slug, matches in by_slug.items():
            canonical = max(matches, key=lambda match: (
                match[1].get("source") == "github"
                and match[1].get("status") == "linked",
                match[1]["on_this_host"],
            ))
            canonical_root, canonical_row = canonical
            duplicate_roots = {
                str(row.get("root") or "")
                for normalized, row in matches
                if normalized != canonical_root and row.get("root")
            }
            for _normalized, row in matches:
                duplicate_roots.update(row.get("aliases") or [])
            duplicate_roots.discard(str(canonical_row.get("root") or ""))
            if duplicate_roots:
                canonical_row["aliases"] = sorted(duplicate_roots)
            for normalized, _row in matches:
                if normalized != canonical_root:
                    merged.pop(normalized, None)
        for row in merged.values():
            row["canonical"] = True
            row["path"] = str(row.get("root") or "")
        return sorted(
            merged.values(),
            key=lambda row: (
                bool(row.get("canonical")),
                row.get("source") == "github"
                and row.get("status") == "linked",
                str(row.get("last_used") or row.get("linked_at") or ""),
            ),
            reverse=True,
        )

    @staticmethod
    def _normalized_root(root: object) -> str:
        return str(Path(str(root or "")).expanduser().resolve())

    def is_managed_root(self, root: object) -> bool:
        """Whether a root is owned as disposable Agent OS runtime state."""
        value = str(root or "").strip()
        if not value:
            return False
        selected = Path(value).expanduser().resolve()
        state_root = self.state_root.expanduser().resolve()
        try:
            selected.relative_to(state_root)
            return True
        except ValueError:
            pass
        temporary_roots = {
            Path(tempfile.gettempdir()).resolve(),
            Path("/tmp").resolve(),
            Path("/private/tmp").resolve(),
        }
        for temporary in temporary_roots:
            try:
                relative = selected.relative_to(temporary)
            except ValueError:
                continue
            if any(
                    _MANAGED_TEMP_COMPONENT.match(component)
                    for component in relative.parts):
                return True
        return False

    @staticmethod
    def _observed_github_slug(root: object) -> str | None:
        selected = Path(str(root or "")).expanduser().resolve()
        try:
            observed = subprocess.run(
                [str(trusted_git_executable()), "-C", str(selected), "config", "--get",
                 "remote.origin.url"],
                capture_output=True, text=True, check=False,
            )
        except OSError:
            return None
        if observed.returncode:
            return None
        return github_slug(observed.stdout.strip())

    def canonical_root(
        self, selected_root: object, *,
        discovered: list[dict] | None = None,
    ) -> str:
        """Repair verified repository aliases to their durable linked checkout."""
        selected = str(selected_root or "")
        if not selected.strip():
            return selected
        with self._lock:
            rows = self._load()
        normalized = self._normalized_root(selected)
        registered = next((
            row for row in rows.values()
            if self._normalized_root(row.get("root")) == normalized
        ), None)
        # A registered path match only proves what this path was linked to,
        # not what it currently is: always re-observe the live origin, even
        # when the selected path is itself the registry's own root. Only a
        # POSITIVE mismatch (the live origin verifiably names a different
        # repository) is treated as divergence; an unobservable origin
        # (detached, unreadable, non-GitHub) keeps the existing trust
        # rather than refusing on absence of evidence.
        observed_slug = self._observed_github_slug(selected)
        if registered is not None:
            registered_slug = registered.get("slug")
            if observed_slug is None or observed_slug == registered_slug:
                return str(registered.get("root") or "")
            raise RepositoryError(
                "repository.registered_root_origin_diverged",
                f"canonical checkout {selected} is registered as "
                f"{registered_slug!r} but its live origin now observes as "
                f"{observed_slug!r}; refusing to inherit the stale "
                "registry entry",
            )
        managed = self.is_managed_root(selected)
        identity = self._identity_key(observed_slug)
        if identity not in rows and managed and observed_slug is None:
            observed = next((
                row for row in discovered or []
                if self._normalized_root(row.get("root")) == normalized
            ), None)
            candidate = str((observed or {}).get("slug") or "").lower()
            candidate_identity = self._identity_key(candidate)
            identity = candidate_identity if candidate_identity in rows else ""
        linked = rows.get(identity)
        if not isinstance(linked, dict):
            if not managed:
                return selected
            raise RepositoryError(
                "repository.managed_alias_unresolved", selected)
        canonical = str(linked.get("root") or "")
        if not canonical or self.is_managed_root(canonical):
            raise RepositoryError(
                "repository.managed_alias_unresolved", selected)
        return canonical

    def observe_submission_base(
        self, selected_root: object, *, allow_stale: bool = False,
    ) -> dict[str, Any]:
        """Refresh the registered canonical clone before submission observation.

        Only a checkout that matches a linked registry row is refreshed;
        foreign or unregistered roots pass through untouched, and the
        explicit override skips refresh entirely for a deliberately pinned
        older base. Otherwise a bounded ``git fetch`` of the origin default
        branch is attempted:

        * a clean fast-forward (or an already-current checkout) lets
          submission proceed on the refreshed head;
        * a fetch that succeeds but cannot fast-forward means the checkout
          has diverged from its origin default branch, which raises a typed
          refusal naming the clone path and both heads rather than silently
          stamping a stale base;
        * a fetch that fails (network or credential trouble) never blocks
          submission -- GitHub availability must never stall it -- and the
          returned observation instead records ``staleness_unknown`` so the
          caller knows freshness could not be proven;
        * LOCAL git failing is not origin trouble: when the checkout's own
          HEAD (or FETCH_HEAD after a successful fetch) cannot be read off
          local disk, nothing about the submission base is trustworthy and
          the observation refuses with ``repository.staleness_unverifiable``
          instead of silently stamping an arbitrary base (fail-open under
          host load shipped a 200 where divergence should have refused,
          2026-08-10).
        """
        if allow_stale:
            return {"refreshed": False, "staleness_unknown": False}
        selected = Path(str(selected_root or "")).expanduser().resolve()
        normalized = self._normalized_root(selected)
        with self._lock:
            rows = self._load()
        registered = any(
            self._normalized_root(row.get("root")) == normalized
            for row in rows.values()
        )
        if not registered:
            return {"refreshed": False, "staleness_unknown": False}
        return self._refresh_registered_checkout(selected)

    @staticmethod
    def _submission_probe_error(selected: Path, probe: str, detail: str) -> RepositoryError:
        return RepositoryError(
            "repository.staleness_unverifiable",
            f"canonical checkout {selected}: git {probe} failed ({detail}); "
            "repair the checkout's local Git access, then retry submission",
        )

    def _submission_probe(
        self, selected: Path, *args: str, ok_returncodes: tuple[int, ...] = (0,),
    ) -> subprocess.CompletedProcess:
        probe = " ".join(args)
        try:
            result = subprocess.run(
                [str(trusted_git_executable()), "-C", str(selected), *args],
                capture_output=True, text=True, check=False,
                timeout=self._SUBMISSION_OBSERVATION_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise self._submission_probe_error(selected, probe, str(exc)) from exc
        if result.returncode not in ok_returncodes:
            raise self._submission_probe_error(
                selected, probe, f"exit {result.returncode}: {result.stderr.strip()[:200]}")
        return result

    def _refresh_registered_checkout(self, selected: Path) -> dict[str, Any]:
        timeout = self._SUBMISSION_OBSERVATION_TIMEOUT
        # ORIGIN I/O failing keeps the recorded never-stall doctrine
        # (staleness_unknown, submission proceeds, flag surfaced). LOCAL
        # git failing is different: reading the checkout's own HEAD off
        # local disk did not work, so NOTHING about the submission base can
        # be trusted — refuse with a typed reason instead of silently
        # stamping an arbitrary base (fail-open under host load produced a
        # 200 where divergence should have refused, gate red 2026-08-10).
        local = self._submission_probe(selected, "rev-parse", "--verify", "HEAD^{commit}")
        local_head = local.stdout.strip()
        # The canonical clone is the submission base for every mission; it is
        # never a working tree. An agent that edits it, or leaves it on a
        # feature branch, parks every mission until someone notices (codex
        # left 15 uncommitted files on a branch there on 2026-09-13 and no
        # spec could be submitted for a day). Refuse loudly, naming what to fix.
        dirty = self._submission_probe(
            selected, "status", "--porcelain", "--untracked-files=no")
        dirty_files = [line[3:] for line in dirty.stdout.splitlines() if line.strip()]
        if dirty_files:
            shown = ", ".join(dirty_files[:5]) + (
                f" (+{len(dirty_files) - 5} more)" if len(dirty_files) > 5 else "")
            raise RepositoryError(
                "repository.canonical_checkout_dirty",
                f"canonical checkout {selected} has {len(dirty_files)} uncommitted "
                f"change(s): {shown}. It is the submission base for every mission "
                "and must never be used as a working tree: commit or stash that "
                "work on its own branch, then return the checkout to the origin "
                "default branch",
            )
        current_branch = self._submission_probe(
            selected, "symbolic-ref", "--short", "-q", "HEAD",
            ok_returncodes=(0, 1),
        ).stdout.strip()

        try:
            remote = subprocess.run(
                [str(trusted_git_executable()), "-C", str(selected), "ls-remote",
                 "--symref", "origin", "HEAD"],
                capture_output=True, text=True, check=False, timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {"refreshed": False, "staleness_unknown": True}
        lines = remote.stdout.splitlines()
        if (remote.returncode or len(lines) < 2
                or not lines[0].startswith("ref: refs/heads/")
                or not lines[0].endswith("\tHEAD")
                or not lines[1].endswith("\tHEAD")):
            return {"refreshed": False, "staleness_unknown": True}
        branch = lines[0][len("ref: refs/heads/"):-len("\tHEAD")]
        advertised_head = lines[1].split("\t", 1)[0]
        if not re.fullmatch(r"[0-9a-fA-F]{40,64}", advertised_head):
            return {"refreshed": False, "staleness_unknown": True}
        if current_branch and current_branch != branch:
            raise RepositoryError(
                "repository.canonical_checkout_off_branch",
                f"canonical checkout {selected} is on branch {current_branch!r}, "
                f"not the origin default branch {branch!r}; it is the submission "
                "base for every mission and must never be used as a working "
                f"tree: `git checkout {branch}` there (commit or stash any work "
                "first)",
            )
        if advertised_head == local_head:
            return {"refreshed": False, "staleness_unknown": False,
                     "head": local_head}

        try:
            fetch = subprocess.run(
                [str(trusted_git_executable()), "-C", str(selected), "fetch", "--quiet",
                 "origin", f"refs/heads/{branch}"],
                capture_output=True, text=True, check=False, timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {"refreshed": False, "staleness_unknown": True}
        if fetch.returncode:
            return {"refreshed": False, "staleness_unknown": True}
        fetched = self._submission_probe(
            selected, "rev-parse", "--verify", "FETCH_HEAD^{commit}")
        origin_head = fetched.stdout.strip()

        ancestor = self._submission_probe(
            selected, "merge-base", "--is-ancestor", local_head, origin_head,
            ok_returncodes=(0, 1))
        if ancestor.returncode:
            behind = self._submission_probe(
                selected, "merge-base", "--is-ancestor", origin_head, local_head,
                ok_returncodes=(0, 1))
            if behind.returncode == 0:
                # The checkout is strictly AHEAD of origin (local work not
                # yet pushed, origin unchanged). Ahead is fresh, not stale:
                # observe the local head and record the fact rather than
                # misreporting divergence.
                return {"refreshed": False, "staleness_unknown": False,
                        "head": local_head, "ahead_of_origin": True}
            raise RepositoryError(
                "repository.submission_base_diverged",
                f"canonical checkout {selected} has diverged from origin "
                f"default branch {branch}: local head {local_head}, origin "
                f"head {origin_head}; reconcile the canonical checkout "
                "before submitting",
            )
        try:
            forward = subprocess.run(
                [str(trusted_git_executable()), "-C", str(selected), "merge", "--ff-only",
                 "--quiet", origin_head],
                capture_output=True, text=True, check=False,
            )
        except OSError as exc:
            raise self._submission_probe_error(selected, "merge --ff-only", str(exc)) from exc
        if forward.returncode:
            # Two planning jobs refresh the same checkout at once: the loser's
            # merge fails on the winner's index lock although the checkout is
            # exactly where both wanted it (2026-10-27: two replans refused as
            # "diverged" eight seconds in). Re-read before calling it diverged.
            landed = self._submission_probe(
                selected, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
            if landed != origin_head:
                raise RepositoryError(
                    "repository.submission_base_diverged",
                    f"canonical checkout {selected} could not fast-forward to "
                    f"origin default branch {branch}: local head {local_head}, "
                    f"origin head {origin_head}",
                )
        return {"refreshed": True, "staleness_unknown": False,
                "head": origin_head}

    @staticmethod
    def _git(root: Path, *args: str, timeout: int = 120) -> str:
        # ``timeout`` is expected-duration compatibility only. Repository
        # operations wait for Git's actual exit while their job stays visible.
        proc = subprocess.run(
            [str(trusted_git_executable()), "-C", str(root), *args],
            capture_output=True, text=True, check=False,
        )
        if proc.returncode:
            raise RepositoryError(
                "repository.planning_source_git_failed",
                (proc.stderr or proc.stdout).strip()[:300],
            )
        return proc.stdout.strip()

    def has_managed_planning_source(self, selected_root: object) -> bool:
        """Whether this checkout's verified GitHub slug is locally linked.

        This is intentionally a cheap local capability check: Git config plus
        the registry file only. It never fetches, clones, or mutates either
        checkout, and linkage may belong to another root of the same slug.
        """
        selected = Path(str(selected_root or "")).expanduser().resolve()
        try:
            observed = subprocess.run(
                [str(trusted_git_executable()), "-C", str(selected), "config", "--get",
                 "remote.origin.url"],
                capture_output=True, text=True, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RepositoryError(
                "repository.planning_source_observation_failed",
                str(selected),
            ) from exc
        if observed.returncode:
            if observed.returncode == 1 and not (
                    observed.stderr.strip() or observed.stdout.strip()):
                return False
            raise RepositoryError(
                "repository.planning_source_observation_failed",
                (observed.stderr or observed.stdout).strip()[:300],
            )
        remote = observed.stdout.strip()
        slug = github_slug(remote)
        if slug is None:
            return False
        with self._lock:
            linked = self._load().get(self._identity_key(slug))
        return bool(
            isinstance(linked, dict)
            and linked.get("source") == "github"
            and linked.get("status") == "linked"
        )

    @contextmanager
    def _planning_lock(self, name: str):
        lock_root = self.state_root / "planning-snapshots" / ".locks"
        lock_root.mkdir(parents=True, exist_ok=True)
        path = lock_root / f"{hashlib.sha256(name.encode()).hexdigest()}.lock"
        with path.open("a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _validate_planning_snapshot(
        self, binding: dict[str, Any], *, selected: Path, job_id: str,
    ) -> dict[str, Any]:
        expected = {
            "version": 1, "planning_job_id": job_id,
            "canonical_root": str(selected),
        }
        if any(binding.get(key) != value for key, value in expected.items()):
            raise RepositoryError(
                "repository.planning_snapshot_binding_mismatch", job_id)
        snapshot = Path(str(binding.get("snapshot_root") or "")).resolve()
        if snapshot != (
                self.state_root / "planning-snapshots" / job_id / "worktree"
        ).resolve():
            raise RepositoryError(
                "repository.planning_snapshot_binding_mismatch", job_id)
        remote = self._git(
            selected, "config", "--get", "remote.origin.url", timeout=10)
        if (remote != binding.get("remote")
                or github_slug(remote) != binding.get("slug")):
            raise RepositoryError(
                "repository.planning_snapshot_origin_mismatch", job_id)
        selected_common = Path(
            self._git(selected, "rev-parse", "--git-common-dir"))
        snapshot_common = Path(
            self._git(snapshot, "rev-parse", "--git-common-dir"))
        if not selected_common.is_absolute():
            selected_common = selected / selected_common
        if not snapshot_common.is_absolute():
            snapshot_common = snapshot / snapshot_common
        if selected_common.resolve() != snapshot_common.resolve():
            raise RepositoryError(
                "repository.planning_snapshot_repository_mismatch", job_id)
        if (self._git(snapshot, "rev-parse", "HEAD") != binding.get("commit")
                or self._git(
                    snapshot, "status", "--porcelain",
                    "--untracked-files=all", "--ignored=matching")):
            raise RepositoryError(
                "repository.planning_snapshot_dirty_or_moved", job_id)
        return dict(binding)

    def _rollback_unmanifested_snapshot(
        self, *, selected: Path, job_root: Path,
    ) -> None:
        """Remove only this registry-owned incomplete snapshot transaction."""
        expected_parent = (self.state_root / "planning-snapshots").resolve()
        if job_root.resolve().parent != expected_parent:
            raise RepositoryError(
                "repository.planning_snapshot_rollback_unsafe", str(job_root))
        snapshot = job_root / "worktree"
        marker = snapshot / ".git"
        if marker.exists():
            selected_common = Path(
                self._git(selected, "rev-parse", "--git-common-dir"))
            snapshot_common = Path(
                self._git(snapshot, "rev-parse", "--git-common-dir"))
            if not selected_common.is_absolute():
                selected_common = selected / selected_common
            if not snapshot_common.is_absolute():
                snapshot_common = snapshot / snapshot_common
            if selected_common.resolve() != snapshot_common.resolve():
                raise RepositoryError(
                    "repository.planning_snapshot_rollback_unsafe",
                    str(snapshot))
            self._git(
                selected, "worktree", "remove", "--force", str(snapshot))
        try:
            shutil.rmtree(job_root)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise RepositoryError(
                "repository.planning_snapshot_rollback_failed",
                str(job_root)) from exc

    def prepare_planning_snapshot(
        self, selected_root: object, planning_job_id: object,
    ) -> dict[str, Any]:
        """Bind one durable job to one immutable detached remote snapshot."""
        selected = Path(str(selected_root or "")).expanduser().resolve()
        job_id = str(planning_job_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", job_id):
            raise RepositoryError("repository.planning_job_id_invalid", job_id)
        try:
            selected_remote = self._git(
                selected, "config", "--get", "remote.origin.url", timeout=10)
        except (OSError, RepositoryError) as exc:
            raise RepositoryError(
                "repository.planning_source_origin_unverified", str(selected)
            ) from exc
        slug = github_slug(selected_remote)
        with self._lock:
            linked = self._load().get(self._identity_key(slug))
        if (slug is None or not isinstance(linked, dict)
                or linked.get("source") != "github"
                or linked.get("status") != "linked"):
            raise RepositoryError(
                "repository.planning_source_not_linked", slug or str(selected))

        job_root = self.state_root / "planning-snapshots" / job_id
        manifest_path = job_root / "manifest.json"
        with self._planning_lock(f"job:{job_id}"):
            if manifest_path.exists():
                try:
                    binding = json.loads(manifest_path.read_text())
                except (OSError, json.JSONDecodeError) as exc:
                    raise RepositoryError(
                        "repository.planning_snapshot_manifest_invalid",
                        job_id) from exc
                if not isinstance(binding, dict):
                    raise RepositoryError(
                        "repository.planning_snapshot_manifest_invalid", job_id)
                try:
                    return self._validate_planning_snapshot(
                        binding, selected=selected, job_id=job_id)
                except RepositoryError as exc:
                    if exc.code != "repository.planning_snapshot_dirty_or_moved":
                        raise
                # A failed attempt left its snapshot dirty or moved, and every
                # retry failed the same way (2026-09-30, idea 01M3SVY87M). A
                # dirty snapshot is never usable: the retry gets a fresh one.
                manifest_path.unlink()
            # Serialize only remote-ref movement and worktree registration for
            # this repository. Other repositories can fetch concurrently.
            with self._planning_lock(f"repo:{slug}"):
                if job_root.exists():
                    self._rollback_unmanifested_snapshot(
                        selected=selected, job_root=job_root)
                job_root.mkdir(parents=True)
                snapshot = (job_root / "worktree").resolve()
                try:
                    remote_identity = self._git(
                        selected, "ls-remote", "--symref", "origin", "HEAD")
                    identity_lines = remote_identity.splitlines()
                    if (len(identity_lines) < 2
                            or not identity_lines[0].startswith(
                                "ref: refs/heads/")
                            or not identity_lines[0].endswith("\tHEAD")
                            or not identity_lines[1].endswith("\tHEAD")):
                        raise RepositoryError(
                            "repository.planning_source_default_branch_invalid",
                            slug)
                    branch = identity_lines[0][len("ref: refs/heads/"):
                                               -len("\tHEAD")]
                    advertised_head = identity_lines[1].split("\t", 1)[0]
                    if not re.fullmatch(r"[0-9a-f]{40,64}", advertised_head):
                        raise RepositoryError(
                            "repository.planning_source_remote_head_invalid",
                            slug)
                    self._git(
                        selected, "fetch", "--quiet", "origin",
                        f"refs/heads/{branch}")
                    fetched = self._git(
                        selected, "rev-parse", "--verify", "FETCH_HEAD^{commit}")
                    if fetched != advertised_head:
                        raise RepositoryError(
                            "repository.planning_source_remote_moved", slug)
                    self._git(
                        selected, "worktree", "add", "--quiet", "--detach",
                        str(snapshot), fetched)
                    binding = {
                        "version": 1, "planning_job_id": job_id,
                        "canonical_root": str(selected), "slug": slug,
                        "remote": selected_remote, "branch": branch,
                        "commit": fetched, "snapshot_root": str(snapshot),
                    }
                    fd, temporary = tempfile.mkstemp(
                        dir=job_root, prefix=".manifest-", suffix=".tmp")
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        json.dump(binding, handle, indent=2, sort_keys=True)
                        handle.write("\n")
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temporary, manifest_path)
                except Exception:
                    self._rollback_unmanifested_snapshot(
                        selected=selected, job_root=job_root)
                    raise
            return self._validate_planning_snapshot(
                binding, selected=selected, job_id=job_id)

    def register(self, slug: object, root: object, *, apply: bool = True) -> bool:
        """Record an already-cloned checkout as linked; True when a row is added.

        An existing row for the same repository is left untouched, whatever
        its root, so administration never silently moves a linked checkout.
        """
        slug = self._slug(slug)
        with self._lock:
            rows = self._load()
            if self._identity_key(slug) in rows:
                return False
            if apply:
                now = utc_now()
                rows[self._identity_key(slug)] = {
                    "slug": slug, "root": str(Path(root).resolve()),
                    "source": "github", "status": "linked",
                    "linked_at": now, "last_used": now,
                    "defaults": {"planning": "codex", "execution": "codex",
                                 "review": "auto"},
                }
                self._save(rows)
        return True

    def github_repositories(self, *, limit: int = 100) -> list[dict]:
        """List repositories visible to the existing authenticated gh session."""
        limit = max(1, min(int(limit), 200))
        proc = subprocess.run(
            ["gh", "repo", "list", "--limit", str(limit),
             "--json", "nameWithOwner,isPrivate,url,updatedAt"],
            capture_output=True, text=True, check=False,
        )
        if proc.returncode:
            raise RepositoryError(
                "repository.github_list_failed", proc.stderr.strip()[:300])
        try:
            rows = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise RepositoryError("repository.github_response_invalid") from exc
        return [{
            "slug": row.get("nameWithOwner"),
            "private": bool(row.get("isPrivate")),
            "url": row.get("url"),
            "updated_at": row.get("updatedAt"),
        } for row in rows if isinstance(row, dict)]

    def start_link(self, slug: object, *, defaults: dict | None = None) -> dict:
        normalized = self._slug(slug)
        job_id = ulid()
        job = {
            "id": job_id, "kind": "repository_link", "slug": normalized,
            "status": "queued", "created_at": utc_now(), "error": None,
        }
        with self._lock:
            self._jobs[job_id] = job
        thread = threading.Thread(
            target=self._link, args=(job_id, normalized, defaults or {}),
            daemon=True, name=f"repo-link-{job_id[:8]}")
        thread.start()
        return dict(job)

    def job(self, job_id: str) -> dict | None:
        with self._lock:
            row = self._jobs.get(job_id)
            return dict(row) if row else None

    def _link(self, job_id: str, slug: str, defaults: dict) -> None:
        owner, name = slug.split("/", 1)
        destination = (self.clone_root / owner / name).resolve()
        with self._lock:
            self._jobs[job_id]["status"] = "cloning"
            self._jobs[job_id]["root"] = str(destination)
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                if not (destination / ".git").exists():
                    raise RepositoryError(
                        "repository.destination_collision", str(destination))
                proc = subprocess.run(
                    [str(trusted_git_executable()), "-C", str(destination), "remote", "get-url", "origin"],
                    capture_output=True, text=True, check=False,
                )
                remote = proc.stdout.strip()
                acceptable = (
                    f"github.com/{slug}" in remote
                    or remote.rstrip("/").removesuffix(".git").endswith(slug)
                )
                if proc.returncode or not acceptable:
                    raise RepositoryError(
                        "repository.origin_mismatch", str(destination))
            else:
                proc = subprocess.run(
                    ["gh", "repo", "clone", slug, str(destination)],
                    capture_output=True, text=True, check=False,
                )
                if proc.returncode:
                    raise RepositoryError(
                        "repository.clone_failed", proc.stderr.strip()[:300])
            if self.link_check is not None:
                self.link_check(destination, slug)
            now = utc_now()
            engines = {
                phase: str(defaults.get(phase) or fallback)
                for phase, fallback in (
                    ("planning", "codex"), ("execution", "codex"),
                    ("review", "auto"))
            }
            row = {
                "slug": slug, "root": str(destination), "source": "github",
                "status": "linked", "linked_at": now, "last_used": now,
                "defaults": engines,
            }
            with self._lock:
                rows = self._load()
                rows[self._identity_key(slug)] = row
                self._save(rows)
                self._jobs[job_id].update(
                    {"status": "linked", "repository": row,
                     "completed_at": now})
        except Exception as exc:
            code = getattr(exc, "code", "repository.link_failed")
            detail = getattr(exc, "detail", str(exc))
            with self._lock:
                self._jobs[job_id].update({
                    "status": "failed", "completed_at": utc_now(),
                    "error": {"code": code, "detail": detail},
                })
