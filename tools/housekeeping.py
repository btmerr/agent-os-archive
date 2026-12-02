#!/usr/bin/env python3
"""Safely reclaim terminal Agent OS worktrees and completed remote branches."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any
import urllib.error
import urllib.parse
import urllib.request



TERMINAL_STATES = frozenset({"MERGED", "CANCELLED", "SUPERSEDED"})
AGENTOS_PREFIX = "agentos/"
_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class HousekeepingError(RuntimeError):
    pass


class HTTP:
    def __init__(self, api_base: str, github_base: str, token: str | None,
                 agent_token: str | None, timeout: float = 15):
        self.api_base = api_base.rstrip("/")
        self.github_base = github_base.rstrip("/")
        self.token = token
        self.agent_token = agent_token
        self.timeout = timeout

    def local(self, path: str) -> Any:
        headers = ({"Authorization": f"Bearer {self.agent_token}"}
                   if self.agent_token else {})
        return self._json(self.api_base + path, headers=headers)

    def github(self, path: str, method: str = "GET") -> Any:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return self._json(self.github_base + path, method=method, headers=headers)

    def git_remote_url(self, slug: str) -> str:
        parsed = urllib.parse.urlparse(self.github_base)
        try:
            port = parsed.port
        except ValueError as exc:
            raise HousekeepingError("GitHub API base has an invalid port") from exc
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            raise HousekeepingError("GitHub API base cannot derive a Git remote")
        host = ("github.com" if parsed.hostname.lower() == "api.github.com"
                else parsed.hostname)
        authority = f"[{host}]" if ":" in host else host
        if port is not None:
            authority += f":{port}"
        return f"{parsed.scheme}://{authority}/{slug}.git"

    def _json(self, url: str, method: str = "GET",
              headers: dict[str, str] | None = None) -> Any:
        request = urllib.request.Request(url, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except (urllib.error.URLError, OSError) as exc:
            raise HousekeepingError(f"request failed: {method} {url}: {exc}") from exc
        if method == "DELETE" and not raw:
            return None
        try:
            return json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HousekeepingError(f"invalid JSON: {method} {url}") from exc


@dataclass(frozen=True)
class Evidence:
    mission_id: str
    state: str
    repository: Path
    slug: str
    base_branch: str
    path: Path
    branch: str
    authority: str | None = None


@dataclass(frozen=True)
class OwnershipSnapshot:
    evidence: dict[Path, Evidence]
    branch_owners: dict[tuple[str, str], dict[str, str]]
    repositories: dict[Path, str]
    token: str


@dataclass
class Worktree:
    path: Path
    head: str
    branch: str | None


@dataclass(frozen=True)
class PRIdentity:
    number: int
    state: str
    head_sha: str

    def value(self) -> dict[str, Any]:
        return {
            "number": self.number, "state": self.state,
            "head_sha": self.head_sha,
        }


@dataclass(frozen=True)
class WorktreePlan:
    evidence: Evidence
    worktree: Worktree
    amount: int
    prs: tuple[PRIdentity, ...] = ()

    def identity(self) -> dict[str, Any]:
        return {
            "kind": "worktree",
            "repository": str(self.evidence.repository),
            "slug": self.evidence.slug,
            "authority": self.evidence.authority,
            "path": str(self.evidence.path),
            "branch": self.evidence.branch,
            "head": self.worktree.head,
            "owners": [{
                "mission_id": self.evidence.mission_id,
                "state": self.evidence.state,
            }],
            "pull_requests": [pr.value() for pr in self.prs],
        }


@dataclass(frozen=True)
class UnownedWorktreePlan:
    repository: Path
    slug: str
    path: Path
    worktree: Worktree
    amount: int

    def identity(self) -> dict[str, Any]:
        return {
            "kind": "unowned_worktree",
            "repository": str(self.repository),
            "slug": self.slug,
            "path": str(self.path),
            "branch": self.worktree.branch,
            "head": self.worktree.head,
        }


@dataclass(frozen=True)
class BranchPlan:
    repository: Path
    slug: str
    branch: str
    ref_sha: str
    push_url: str
    owners: tuple[tuple[str, str], ...]
    prs: tuple[PRIdentity, ...]

    def identity(self) -> dict[str, Any]:
        return {
            "kind": "remote_branch", "repository": str(self.repository),
            "slug": self.slug,
            "branch": self.branch, "ref_sha": self.ref_sha,
            "push_url": self.push_url,
            "owners": [
                {"mission_id": mission_id, "state": state}
                for mission_id, state in self.owners
            ],
            "pull_requests": [pr.value() for pr in self.prs],
        }


@dataclass
class Report:
    mode: str
    discovery_complete: bool = True
    worktrees: list[dict[str, Any]] = field(default_factory=list)
    branches: list[dict[str, Any]] = field(default_factory=list)
    potential_bytes: int = 0
    reclaimed_bytes: int = 0
    planned_worktrees: list[str] = field(default_factory=list)
    removed_worktrees: list[str] = field(default_factory=list)
    planned_branches: list[str] = field(default_factory=list)
    removed_branches: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    plan_digest: str | None = None

    def output(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "discovery_complete": self.discovery_complete,
            "worktrees": self.worktrees,
            "remote_branches": self.branches,
            "potential_reclaimable_bytes": self.potential_bytes,
            "actually_reclaimed_bytes": self.reclaimed_bytes,
            "planned_worktrees": self.planned_worktrees,
            "removed_worktrees": self.removed_worktrees,
            "planned_remote_branches": self.planned_branches,
            "removed_remote_branches": self.removed_branches,
            "plan_digest": self.plan_digest,
            "errors": self.errors,
        }


def _required_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HousekeepingError(f"{label} missing or malformed")
    return value


def _below(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return path != root
    except ValueError:
        return False


def _size(path: Path) -> int:
    total = 0
    for root, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [name for name in dirs
                   if not (Path(root) / name).is_symlink()]
        for name in files:
            try:
                total += (Path(root) / name).lstat().st_size
            except OSError:
                pass
    return total


def _git(
    repo: Path, *args: str, env: dict[str, str] | None = None,
) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
        env=env)
    if result.returncode:
        reason = result.stderr.strip()[-500:] or f"exit {result.returncode}"
        raise HousekeepingError(f"git {' '.join(args)} failed in {repo}: {reason}")
    return result.stdout


def _registered_worktrees(repo: Path) -> dict[Path, Worktree]:
    entries: dict[Path, Worktree] = {}

    def record(values: dict[str, str]) -> None:
        raw = _required_string(values.get("worktree"), "worktree path")
        path = Path(raw).resolve()
        entries[path] = Worktree(
            path, values.get("HEAD", ""),
            values.get("branch", "").removeprefix("refs/heads/") or None)

    current: dict[str, str] = {}
    text = _git(repo, "worktree", "list", "--porcelain", "-z")
    for item in text.split("\0"):
        if not item:
            if current:
                record(current)
                current = {}
            continue
        key, _, value = item.partition(" ")
        current[key] = value
    if current:
        record(current)
    return entries


def _isolated_git(
    command: list[str], env: dict[str, str], phase: str,
) -> str:
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, env=env)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise HousekeepingError(f"isolated Git {phase} failed: {exc}") from exc
    if result.returncode:
        reason = result.stderr.strip()[-500:] or f"exit {result.returncode}"
        raise HousekeepingError(f"isolated Git {phase} failed: {reason}")
    return result.stdout


def _git_http_auth(
    url: str, token: str | None,
) -> tuple[str, str] | None:
    """Return an exact-authority Git config key and a non-loggable Basic header."""
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise HousekeepingError("authenticated Git push URL is malformed") from exc
    if parsed.scheme not in {"http", "https"}:
        if token is not None:
            raise HousekeepingError("authenticated Git push URL is malformed")
        return None
    if (not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment):
        raise HousekeepingError("authenticated Git push URL is malformed")
    if (not isinstance(token, str) or not token
            or any(ord(character) < 33 or ord(character) > 126
                   for character in token)):
        raise HousekeepingError("Git smart-HTTP token is missing or unsafe")
    host = parsed.hostname
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    raw = f"x-access-token:{token}"
    encoded = base64.b64encode(raw.encode("ascii")).decode("ascii")
    return (
        f"http.{parsed.scheme}://{authority}/.extraHeader",
        f"Authorization: Basic {encoded}",
    )


def _redact_git_auth_error(error: HousekeepingError, token: str,
                           header: str) -> HousekeepingError:
    message = str(error)
    encoded = header.removeprefix("Authorization: Basic ")
    for secret in (header, encoded, f"x-access-token:{token}", token):
        message = message.replace(secret, "[REDACTED]")
    return HousekeepingError(message)


def _isolated_push(
    repo: Path, url: str, token: str | None, *args: str,
) -> str:
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL")
           if key in os.environ}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.hooksPath",
        "GIT_CONFIG_VALUE_0": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
    })
    auth = _git_http_auth(url, token)
    if auth is not None:
        key, header = auth
        env.update({
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_1": key,
            "GIT_CONFIG_VALUE_1": header,
        })
    try:
        common = Path(_git(
            repo, "rev-parse", "--git-common-dir", env=env).strip())
        common = (repo / common).resolve() if not common.is_absolute() else common
        env["GIT_OBJECT_DIRECTORY"] = str(common / "objects")
        with tempfile.TemporaryDirectory(prefix="agentos-housekeeping-git-") as raw:
            _isolated_git(["git", "init", "--bare", "-q", raw], env, "init")
            return _isolated_git(
                ["git", "--git-dir", raw, "push", "--porcelain",
                 args[0], url, *args[1:]],
                env, f"push in {repo}")
    except HousekeepingError as exc:
        if auth is None:
            raise
        raise _redact_git_auth_error(exc, token, auth[1]) from None


def _worktree_has_content(path: Path) -> bool:
    return bool(_git(
        path, "status", "--porcelain=v1", "-z", "--untracked-files=all",
        "--ignored=matching"))


def _repo_settings(values: list[str]) -> dict[Path, str]:
    result: dict[Path, str] = {}
    for value in values:
        root, sep, slug = value.partition("=")
        if not sep or not _valid_slug(slug):
            raise HousekeepingError("--repository must be PATH=OWNER/REPO")
        path = Path(root).expanduser().resolve()
        if path in result and result[path] != slug:
            raise HousekeepingError(f"conflicting repository setting: {path}")
        result[path] = slug
    return result


@dataclass(frozen=True)
class RemoteIdentity:
    host: str
    slug: str
    transport: str
    port: int | None = None

    @property
    def authority(self) -> str:
        suffix = f":{self.port}" if self.port is not None else ""
        return f"{self.transport}://{self.host}{suffix}"


def _valid_slug(value: str) -> bool:
    return (
        _SLUG.fullmatch(value) is not None
        and all(part not in {".", ".."} for part in value.split("/"))
    )


def _remote_identity(value: str) -> RemoteIdentity | None:
    """Parse a credential-free GitHub HTTP(S), SSH URL, or SCP-style URL."""
    if (not value or value != value.strip()
            or any(ord(character) < 32 or ord(character) == 127
                   for character in value)):
        return None
    if "://" not in value:
        match = re.fullmatch(
            r"(?:(?P<user>[^@/:]+)@)?(?P<host>\[[^\]]+\]|[^:/]+):"
            r"(?P<path>[^?#]+)", value)
        if not match:
            return None
        if match.group("user") not in {None, "git"}:
            return None
        host = match.group("host").removeprefix("[").removesuffix("]")
        path = match.group("path")
        transport, port = "ssh", None
    else:
        try:
            parsed = urllib.parse.urlsplit(value)
            port = parsed.port
        except ValueError:
            return None
        if (parsed.scheme not in {"http", "https", "ssh"}
                or not parsed.hostname or parsed.password is not None
                or parsed.query or parsed.fragment):
            return None
        if parsed.scheme in {"http", "https"} and parsed.username is not None:
            return None
        if parsed.scheme == "ssh" and (
                parsed.username not in {None, "git"}
                or parsed.port not in {None, 22}):
            return None
        host, path, transport = parsed.hostname, parsed.path, parsed.scheme
        if (transport, port) in {("http", 80), ("https", 443)}:
            port = None
        if (transport, port) == ("ssh", 22):
            port = None
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not _valid_slug(path):
        return None
    return RemoteIdentity(host.casefold(), path, transport, port)


def _configured_origin(repo: Path, slug: str, push_url: str) -> RemoteIdentity:
    """Prove one raw local origin maps to the configured GitHub authority/slug."""
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL")
           if key in os.environ}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "0", "GIT_TERMINAL_PROMPT": "0",
    })
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "config", "--local", "--get-all",
             "remote.origin.url"],
            capture_output=True, text=True, env=env)
    except OSError as exc:
        raise HousekeepingError(
            f"configured repository origin cannot be inspected: {repo}") from exc
    origins = result.stdout.splitlines() if result.returncode in {0, 1} else []
    if result.returncode not in {0, 1} or len(origins) != 1:
        raise HousekeepingError(
            f"configured repository origin is missing or ambiguous: {repo}")
    actual = _remote_identity(origins[0])
    expected = _remote_identity(push_url)
    if actual is None or expected is None:
        raise HousekeepingError(
            f"configured repository origin is malformed or unsafe: {repo}")
    same_authority = actual.host == expected.host
    if actual.transport in {"http", "https"}:
        same_authority = (
            same_authority and actual.transport == expected.transport
            and actual.port == expected.port)
    configured = slug.casefold()
    if (not same_authority or expected.slug.casefold() != configured
            or actual.slug.casefold() != configured):
        raise HousekeepingError(
            f"configured repository origin does not match configured repository: "
            f"{repo}")
    return expected


class Housekeeper:
    def __init__(self, http: HTTP, worktrees_root: Path,
                 repositories: dict[Path, str], execute: bool,
                 confirm_plan_digest: str | None = None):
        self.http = http
        self.root = worktrees_root.resolve()
        self.repositories = repositories
        self.execute = execute
        self.confirm_plan_digest = confirm_plan_digest
        self.report = Report("execute" if execute else "dry-run")
        self.branch_owners: dict[tuple[str, str], dict[str, str]] = {}
        self.discovered_repositories: dict[Path, str] = {}
        self.override_identities: dict[Path, RemoteIdentity] = {}
        self.discovery_snapshot_token: str | None = None

    def _validate_repository_overrides(self) -> None:
        identities: dict[Path, RemoteIdentity] = {}
        for repository, slug in sorted(self.repositories.items()):
            identities[repository] = _configured_origin(
                repository, slug, self.http.git_remote_url(slug))
        self.override_identities = identities

    def run(self) -> Report:
        try:
            self._validate_repository_overrides()
            evidence = self._discover()
            repositories = dict(self.discovered_repositories)
            repositories.update(self.repositories)
            registered = {
                repo: _registered_worktrees(repo) for repo in
                sorted(repositories)
            }
            inventory: dict[Path, tuple[Path, Worktree]] = {}
            for repo, worktrees in registered.items():
                for path, worktree in worktrees.items():
                    if not _below(path, self.root):
                        continue
                    prior = inventory.get(path)
                    if prior and prior[0] != repo:
                        raise HousekeepingError(
                            f"registered worktree has conflicting repositories: {path}")
                    inventory[path] = (repo, worktree)

            eligible: list[WorktreePlan] = []
            unowned: list[UnownedWorktreePlan] = []
            for path in sorted(set(evidence) | set(inventory), key=str):
                item = evidence.get(path)
                registration = inventory.get(path)
                if item is None:
                    if registration is None:
                        raise HousekeepingError(
                            f"worktree inventory lost during planning: {path}")
                    repo, worktree = registration
                    slug = repositories[repo]
                    row = {
                        "path": str(path), "mission_id": None, "state": None,
                        "branch": worktree.branch, "repository": str(repo),
                    }
                    reason = None
                    if not worktree.branch or not worktree.branch.startswith(
                            AGENTOS_PREFIX):
                        reason = "unowned branch is outside the Agent OS namespace"
                    elif self.branch_owners.get((slug, worktree.branch)):
                        reason = "branch has replay ownership at another path"
                    elif _worktree_has_content(path):
                        reason = "unowned worktree has tracked, untracked, or ignored content"
                    if reason is not None:
                        row.update(action="skipped", reason=reason)
                    else:
                        amount = _size(path)
                        row.update(
                            action="planned", bytes=amount, head=worktree.head,
                            reason="clean unowned worktree; local branch retained",
                        )
                        self.report.potential_bytes += amount
                        self.report.planned_worktrees.append(str(path))
                        unowned.append(UnownedWorktreePlan(
                            repo, slug, path, worktree, amount))
                    self.report.worktrees.append(row)
                    continue
                row = {"path": str(path), "mission_id": item.mission_id,
                       "state": item.state, "branch": item.branch,
                       "repository": str(item.repository)}
                worktree = registration[1] if registration else None
                reason = self._local_reason(item, worktree)
                prs: tuple[PRIdentity, ...] = ()
                if reason is None:
                    try:
                        reason, prs = self._head_proof(
                            item, worktree)  # type: ignore[arg-type]
                    except HousekeepingError as exc:
                        reason = f"head proof unavailable: {exc}"
                if reason:
                    row.update(action="skipped", reason=reason)
                else:
                    amount = _size(path)
                    row.update(
                        action="planned", bytes=amount, head=worktree.head,
                        pull_requests=[pr.value() for pr in prs])
                    self.report.potential_bytes += amount
                    self.report.planned_worktrees.append(str(path))
                    eligible.append(WorktreePlan(
                        item, worktree, amount, prs))
                self.report.worktrees.append(row)

            branch_actions = self._discover_branches(repositories)
            identities = [plan.identity() for plan in eligible]
            identities.extend(plan.identity() for plan in unowned)
            identities.extend(plan.identity() for plan in branch_actions)
            self.report.plan_digest = hashlib.sha256(
                json.dumps(
                    sorted(identities, key=lambda value: json.dumps(
                        value, sort_keys=True, separators=(",", ":"))),
                    sort_keys=True, ensure_ascii=False,
                    separators=(",", ":")).encode("utf-8")).hexdigest()
        except (HousekeepingError, OSError) as exc:
            self._abort_discovery(str(exc))
            return self.report

        if not self.execute:
            return self.report
        if not self.confirm_plan_digest:
            self.report.errors.append(
                "execution requires --confirm-plan-digest from a dry run")
            return self.report
        if self.confirm_plan_digest != self.report.plan_digest:
            self.report.errors.append(
                "plan digest mismatch; rerun --dry-run and confirm the fresh plan")
            return self.report

        try:
            self._recheck_all(eligible, unowned, branch_actions)
            self._recheck_complete_ownership(
                eligible, unowned, branch_actions)
        except HousekeepingError as exc:
            self._abort_discovery(f"identity recheck failed: {exc}")
            return self.report

        if self.report.discovery_complete:
            for plan in eligible:
                item, amount = plan.evidence, plan.amount
                try:
                    self._recheck_worktree(plan)
                except HousekeepingError as exc:
                    self.report.errors.append(str(exc))
                    self._mark(self.report.worktrees, "path", str(item.path),
                               "failed", str(exc))
                    return self.report
                try:
                    _git(item.repository, "worktree", "remove", str(item.path))
                    self.report.removed_worktrees.append(str(item.path))
                    self.report.reclaimed_bytes += amount
                    self._mark(self.report.worktrees, "path", str(item.path),
                               "removed")
                except HousekeepingError as exc:
                    self.report.errors.append(str(exc))
                    self._mark(self.report.worktrees, "path", str(item.path),
                               "failed", str(exc))
            for plan in unowned:
                try:
                    self._recheck_unowned_worktree(plan)
                except HousekeepingError as exc:
                    self.report.errors.append(str(exc))
                    self._mark(self.report.worktrees, "path", str(plan.path),
                               "failed", str(exc))
                    return self.report
                try:
                    _git(plan.repository, "worktree", "remove", str(plan.path))
                    self.report.removed_worktrees.append(str(plan.path))
                    self.report.reclaimed_bytes += plan.amount
                    self._mark(self.report.worktrees, "path", str(plan.path),
                               "removed")
                except HousekeepingError as exc:
                    self.report.errors.append(str(exc))
                    self._mark(self.report.worktrees, "path", str(plan.path),
                               "failed", str(exc))
            for plan in branch_actions:
                slug, branch = plan.slug, plan.branch
                try:
                    self._recheck_branch(plan)
                except HousekeepingError as exc:
                    self.report.errors.append(str(exc))
                    self._mark(self.report.branches, "name",
                               f"{slug}:{branch}", "failed", str(exc))
                    return self.report
                try:
                    _isolated_push(
                        plan.repository, plan.push_url, self.http.token,
                        f"--force-with-lease=refs/heads/{branch}:{plan.ref_sha}",
                        f":refs/heads/{branch}")
                    try:
                        self._recheck_branch_prs(plan)
                    except HousekeepingError as proof_exc:
                        try:
                            _isolated_push(
                                plan.repository, plan.push_url, self.http.token,
                                f"--force-with-lease=refs/heads/{branch}:",
                                f"{plan.ref_sha}:refs/heads/{branch}")
                        except HousekeepingError as restore_exc:
                            raise HousekeepingError(
                                f"{slug}:{branch}: post-delete proof changed; "
                                f"branch restoration failed: {restore_exc}"
                            ) from restore_exc
                        raise HousekeepingError(
                            f"{slug}:{branch}: post-delete proof changed; "
                            f"branch restored: {proof_exc}") from proof_exc
                    label = f"{slug}:{branch}"
                    self.report.removed_branches.append(label)
                    self._mark(self.report.branches, "name", label, "removed")
                except HousekeepingError as exc:
                    self.report.errors.append(str(exc))
                    self._mark(self.report.branches, "name",
                               f"{slug}:{branch}", "failed", str(exc))
        return self.report

    def _abort_discovery(self, reason: str) -> None:
        self.report.discovery_complete = False
        self.report.errors.append(reason)
        self.report.plan_digest = None
        self.report.potential_bytes = 0
        self.report.planned_worktrees.clear()
        self.report.planned_branches.clear()
        for row in self.report.worktrees + self.report.branches:
            if row.get("action") == "planned":
                row.update(action="skipped", reason="discovery incomplete")

    @staticmethod
    def _mark(rows: list[dict[str, Any]], key: str, value: str,
              action: str, reason: str | None = None) -> None:
        for row in rows:
            if row.get(key) == value:
                row["action"] = action
                if reason:
                    row["reason"] = reason

    def _discover(self) -> dict[Path, Evidence]:
        snapshot = self._collect_ownership()
        self.branch_owners = snapshot.branch_owners
        self.discovered_repositories = snapshot.repositories
        self.discovery_snapshot_token = snapshot.token
        return snapshot.evidence

    def _collect_ownership(self) -> OwnershipSnapshot:
        summaries: dict[str, dict[str, Any]] = {}
        cursor: str | None = None
        expected_total: int | None = None
        expected_chain: tuple[int, int] | None = None
        expected_snapshot: str | None = None
        while True:
            query = "?projection=execution&limit=100"
            if cursor:
                query += "&cursor=" + urllib.parse.quote(cursor)
            page = self.http.local("/api/agent/v1/missions" + query)
            if not isinstance(page, dict):
                raise HousekeepingError("mission page malformed")
            if page.get("projection") != "execution":
                raise HousekeepingError("mission execution projection unavailable")
            snapshot = _required_string(
                page.get("snapshot_token"), "mission snapshot token")
            expected_snapshot = (
                snapshot if expected_snapshot is None else expected_snapshot)
            if snapshot != expected_snapshot:
                raise HousekeepingError(
                    "mission ownership snapshot changed during pagination")
            integrity, pagination, rows = (
                page.get("integrity"), page.get("pagination"), page.get("missions"))
            if (not isinstance(integrity, dict)
                    or integrity.get("chain_healthy") is not True):
                raise HousekeepingError("mission collection integrity incomplete")
            checked = integrity.get("checked_count")
            grandfathered = integrity.get("grandfathered_count")
            if (not isinstance(checked, int) or checked < 0
                    or not isinstance(grandfathered, int)
                    or grandfathered < 0
                    or integrity.get("first_break") is not None):
                raise HousekeepingError("mission collection integrity malformed")
            chain = (checked, grandfathered)
            expected_chain = chain if expected_chain is None else expected_chain
            if chain != expected_chain:
                raise HousekeepingError(
                    "mission graph changed during pagination")
            if not isinstance(pagination, dict) or not isinstance(rows, list):
                raise HousekeepingError("mission pagination malformed")
            total = pagination.get("total")
            if not isinstance(total, int) or total < 0:
                raise HousekeepingError("mission pagination total malformed")
            expected_total = total if expected_total is None else expected_total
            if total != expected_total:
                raise HousekeepingError("mission collection changed during pagination")
            for row in rows:
                if not isinstance(row, dict):
                    raise HousekeepingError("mission summary malformed")
                mission_id = _required_string(row.get("mission_id"), "mission_id")
                if mission_id in summaries:
                    raise HousekeepingError(f"duplicate mission in pagination: {mission_id}")
                summaries[mission_id] = row
            more = pagination.get("has_more")
            if not isinstance(more, bool):
                raise HousekeepingError("mission pagination has_more malformed")
            if not more:
                break
            next_cursor = pagination.get("next_cursor")
            cursor = _required_string(next_cursor, "next_cursor")
        if len(summaries) != expected_total:
            raise HousekeepingError(
                f"mission pagination incomplete: got {len(summaries)} of {expected_total}")

        found: dict[Path, Evidence] = {}
        branch_owners: dict[tuple[str, str], dict[str, str]] = {}
        discovered_repositories: dict[Path, str] = {}
        for mission_id, summary in summaries.items():
            state = _required_string(
                summary.get("displayed_state"), "displayed_state")
            repository = summary.get("repository")
            if not isinstance(repository, dict):
                raise HousekeepingError(f"{mission_id}: repository evidence missing")
            repo = Path(_required_string(repository.get("root"), "repository root")).resolve()
            recorded_slug = _required_string(
                repository.get("slug"), "repository slug")
            base = _required_string(repository.get("base_branch"), "base branch")
            if self.repositories:
                if repo not in self.repositories:
                    continue
                slug = self.repositories[repo]
            else:
                slug = recorded_slug
            prior_slug = discovered_repositories.get(repo)
            if prior_slug and prior_slug != slug:
                raise HousekeepingError(
                    f"{mission_id}: repository slug conflicts")
            discovered_repositories[repo] = slug
            runs = summary.get("runs")
            if not isinstance(runs, list):
                raise HousekeepingError(
                    f"{mission_id}: execution projection incomplete")
            for run in runs:
                context = run.get("execution_context") if isinstance(run, dict) else None
                if not isinstance(context, dict):
                    raise HousekeepingError(f"{mission_id}: run context malformed")
                raw_path = _required_string(context.get("worktree_path"), "worktree path")
                branch = _required_string(context.get("branch_name"), "branch name")
                run_repo = Path(_required_string(
                    context.get("repository_root"), "run repository root")).resolve()
                path = Path(raw_path).resolve()
                if not branch.startswith(AGENTOS_PREFIX):
                    continue
                owners = branch_owners.setdefault((slug, branch), {})
                prior_state = owners.get(mission_id)
                if prior_state and prior_state != state:
                    raise HousekeepingError(
                        f"{mission_id}: branch ownership state conflicts")
                owners[mission_id] = state
                if not _below(path, self.root):
                    continue
                if run_repo != repo:
                    raise HousekeepingError(f"{mission_id}: repository identity conflicts")
                identity = self.override_identities.get(repo)
                item = Evidence(
                    mission_id, state, repo, slug, base, path, branch,
                    identity.authority if identity is not None else None)
                prior = found.get(path)
                if prior and prior != item:
                    raise HousekeepingError(f"conflicting replay ownership: {path}")
                found[path] = item
        return OwnershipSnapshot(
            evidence=found,
            branch_owners=branch_owners,
            repositories=discovered_repositories,
            token=expected_snapshot or "",
        )

    def _local_reason(self, item: Evidence, worktree: Worktree | None) -> str | None:
        if item.state not in TERMINAL_STATES:
            return f"mission state {item.state} is not terminal"
        if worktree is None:
            return "not a registered worktree of the recorded repository"
        if not item.path.exists():
            return "registered worktree path is missing"
        if worktree.branch != item.branch:
            return (f"registered branch {worktree.branch!r} does not match "
                    f"replay branch {item.branch!r}")
        if _worktree_has_content(item.path):
            return "worktree has tracked, untracked, or ignored content"
        return None

    def _prs(self, slug: str, branch: str) -> list[dict[str, Any]]:
        owner = slug.split("/", 1)[0]
        exact: list[dict[str, Any]] = []
        page = 1
        while True:
            query = urllib.parse.urlencode({
                "state": "all", "head": f"{owner}:{branch}",
                "per_page": "100", "page": str(page)})
            value = self.http.github(f"/repos/{slug}/pulls?{query}")
            if not isinstance(value, list):
                raise HousekeepingError(f"{slug}:{branch}: PR response malformed")
            for pr in value:
                head = pr.get("head") if isinstance(pr, dict) else None
                head_repo = head.get("repo") if isinstance(head, dict) else None
                if not isinstance(head, dict) or not isinstance(head_repo, dict):
                    raise HousekeepingError(f"{slug}:{branch}: PR entry malformed")
                if head.get("ref") == branch:
                    if head_repo.get("full_name") != slug:
                        raise HousekeepingError(
                            f"{slug}:{branch}: ambiguous PR repository identity")
                    exact.append(pr)
            if len(value) < 100:
                break
            page += 1
        return exact

    @staticmethod
    def _pr_identities(prs: list[dict[str, Any]]) -> tuple[PRIdentity, ...]:
        identities: list[PRIdentity] = []
        for pr in prs:
            head = pr.get("head") if isinstance(pr, dict) else None
            number = pr.get("number") if isinstance(pr, dict) else None
            state = pr.get("state") if isinstance(pr, dict) else None
            head_sha = head.get("sha") if isinstance(head, dict) else None
            if (not isinstance(number, int) or number <= 0
                    or state not in {"open", "closed"}
                    or not isinstance(head_sha, str) or not head_sha.strip()):
                raise HousekeepingError("PR identity malformed")
            identities.append(PRIdentity(number, state, head_sha))
        return tuple(sorted(
            identities, key=lambda pr: (pr.number, pr.state, pr.head_sha)))

    @classmethod
    def _pr_proof(
        cls, prs: list[dict[str, Any]], expected_head: str,
    ) -> tuple[tuple[PRIdentity, ...], str | None]:
        identities = cls._pr_identities(prs)
        if any(pr.state == "open" for pr in identities):
            return identities, "open PR exists"
        if not any(
                pr.state == "closed" and pr.head_sha == expected_head
                for pr in identities):
            return identities, "no closed PR for exact HEAD"
        return identities, None

    def _head_proof(
        self, item: Evidence, worktree: Worktree,
    ) -> tuple[str | None, tuple[PRIdentity, ...]]:
        base = urllib.parse.quote(item.base_branch, safe="")
        head = urllib.parse.quote(worktree.head, safe="")
        comparison = self.http.github(
            f"/repos/{item.slug}/compare/{base}...{head}")
        if not isinstance(comparison, dict) or comparison.get("status") not in {
                "ahead", "behind", "diverged", "identical"}:
            raise HousekeepingError(
                f"{item.slug}:{item.branch}: comparison proof malformed")
        if comparison["status"] in {"behind", "identical"}:
            return None, ()
        prs, reason = self._pr_proof(
            self._prs(item.slug, item.branch), worktree.head)
        return (
            None if reason is None
            else f"HEAD not reachable from base and {reason}",
            prs,
        )

    def _discover_branches(
        self, repositories: dict[Path, str],
    ) -> list[BranchPlan]:
        actions: list[BranchPlan] = []

        def skip(slug: str, reason: str) -> None:
            self.report.branches.append({
                "name": f"{slug}:*", "owners": [], "ref_sha": None,
                "pull_requests": [], "action": "skipped", "reason": reason,
            })

        for slug in sorted(set(repositories.values())):
            roots = sorted(
                repo for repo, configured_slug in repositories.items()
                if configured_slug == slug)
            if len(roots) != 1:
                skip(slug, "repository root identity is ambiguous")
                continue
            repository = roots[0]
            refs: list[Any] = []
            page = 1
            try:
                while True:
                    values = self.http.github(
                        f"/repos/{slug}/git/matching-refs/heads/agentos/"
                        f"?per_page=100&page={page}")
                    if not isinstance(values, list):
                        raise HousekeepingError(
                            f"{slug}: ref response malformed")
                    refs.extend(values)
                    if len(values) < 100:
                        break
                    page += 1
            except HousekeepingError as exc:
                skip(slug, f"remote ref discovery unavailable: {exc}")
                continue
            seen: set[str] = set()
            for value in refs:
                ref = value.get("ref") if isinstance(value, dict) else None
                obj = value.get("object") if isinstance(value, dict) else None
                ref_sha = obj.get("sha") if isinstance(obj, dict) else None
                if not isinstance(ref, str) or not ref.startswith(
                        "refs/heads/agentos/") or not isinstance(
                            ref_sha, str) or not ref_sha.strip():
                    raise HousekeepingError(f"{slug}: malformed matching ref")
                branch = ref.removeprefix("refs/heads/")
                if branch in seen:
                    raise HousekeepingError(
                        f"{slug}:{branch}: duplicate matching ref")
                seen.add(branch)
                name = f"{slug}:{branch}"
                owners = self.branch_owners.get((slug, branch), {})
                owner_rows = [
                    {"mission_id": mission_id, "state": state}
                    for mission_id, state in sorted(owners.items())
                ]
                reason: str | None
                if not owners:
                    reason = "no replay ownership evidence"
                elif any(state not in TERMINAL_STATES
                         for state in owners.values()):
                    reason = "not all owning missions are terminal"
                else:
                    prs, reason = self._pr_proof(
                        self._prs(slug, branch), ref_sha)
                row = {
                    "name": name, "owners": owner_rows, "ref_sha": ref_sha,
                    "pull_requests": [pr.value() for pr in prs]
                    if owners and all(state in TERMINAL_STATES
                                      for state in owners.values()) else [],
                }
                if reason is None:
                    push_url = self.http.git_remote_url(slug)
                    # Validate smart-HTTP credentials while planning, before
                    # execute mode can remove any local worktree.
                    _git_http_auth(push_url, self.http.token)
                    _git(repository, "cat-file", "-e", f"{ref_sha}^{{commit}}")
                    row["action"] = "planned"
                    self.report.planned_branches.append(name)
                    actions.append(BranchPlan(
                        repository, slug, branch, ref_sha, push_url,
                        tuple(sorted(owners.items())), prs))
                else:
                    row.update(action="skipped", reason=reason)
                self.report.branches.append(row)
        return actions

    def _mission_state(self, mission_id: str) -> str:
        value = self.http.local(
            "/api/v1/missions/" + urllib.parse.quote(mission_id, safe=""))
        if not isinstance(value, dict):
            raise HousekeepingError(f"{mission_id}: detail recheck malformed")
        return _required_string(
            value.get("displayed_state"), f"{mission_id}: displayed state")

    def _recheck_owners(
        self, owners: tuple[tuple[str, str], ...],
    ) -> None:
        actual = tuple(
            (mission_id, self._mission_state(mission_id))
            for mission_id, _ in owners)
        if actual != owners:
            raise HousekeepingError(
                f"owner states changed: expected {owners!r}, got {actual!r}")

    def _recheck_worktree(self, plan: WorktreePlan) -> None:
        if plan.evidence.repository in self.repositories:
            current = _configured_origin(
                plan.evidence.repository, plan.evidence.slug,
                self.http.git_remote_url(plan.evidence.slug))
            if current.authority != plan.evidence.authority:
                raise HousekeepingError(
                    f"configured repository authority changed: "
                    f"{plan.evidence.repository}")
        registered = _registered_worktrees(plan.evidence.repository)
        actual = registered.get(plan.evidence.path)
        if (actual is None or actual.branch != plan.worktree.branch
                or actual.head != plan.worktree.head):
            raise HousekeepingError(
                f"worktree identity changed: {plan.evidence.path}")
        if _worktree_has_content(plan.evidence.path):
            raise HousekeepingError(
                f"worktree gained tracked, untracked, or ignored content: "
                f"{plan.evidence.path}")
        self._recheck_owners(((
            plan.evidence.mission_id, plan.evidence.state),))
        reason, current = self._head_proof(plan.evidence, actual)
        if reason is not None or current != plan.prs:
            raise HousekeepingError(
                f"worktree head proof changed: {plan.evidence.path}")

    def _recheck_unowned_worktree(self, plan: UnownedWorktreePlan) -> None:
        registered = _registered_worktrees(plan.repository)
        actual = registered.get(plan.path)
        if (actual is None or actual.branch != plan.worktree.branch
                or actual.head != plan.worktree.head):
            raise HousekeepingError(
                f"unowned worktree identity changed: {plan.path}")
        if _worktree_has_content(plan.path):
            raise HousekeepingError(
                f"unowned worktree gained tracked, untracked, or ignored "
                f"content: {plan.path}")

    def _remote_ref_sha(self, slug: str, branch: str) -> str:
        ref = urllib.parse.quote(f"heads/{branch}", safe="/")
        value = self.http.github(f"/repos/{slug}/git/ref/{ref}")
        obj = value.get("object") if isinstance(value, dict) else None
        sha = obj.get("sha") if isinstance(obj, dict) else None
        if not isinstance(sha, str) or not sha.strip():
            raise HousekeepingError(f"{slug}:{branch}: ref proof malformed")
        return sha

    def _recheck_branch(self, plan: BranchPlan) -> None:
        if plan.repository in self.repositories:
            _configured_origin(
                plan.repository, plan.slug,
                self.http.git_remote_url(plan.slug))
        if self.http.git_remote_url(plan.slug) != plan.push_url:
            raise HousekeepingError(
                f"{plan.slug}:{plan.branch}: push target changed")
        _git(plan.repository, "cat-file", "-e", f"{plan.ref_sha}^{{commit}}")
        self._recheck_owners(plan.owners)
        current_sha = self._remote_ref_sha(plan.slug, plan.branch)
        if current_sha != plan.ref_sha:
            raise HousekeepingError(
                f"{plan.slug}:{plan.branch}: remote ref changed")
        self._recheck_branch_prs(plan)

    def _recheck_branch_prs(self, plan: BranchPlan) -> None:
        current, reason = self._pr_proof(
            self._prs(plan.slug, plan.branch), plan.ref_sha)
        if reason is not None or current != plan.prs:
            raise HousekeepingError(
                f"{plan.slug}:{plan.branch}: PR proof changed")

    def _recheck_all(
        self, worktrees: list[WorktreePlan],
        unowned: list[UnownedWorktreePlan],
        branches: list[BranchPlan],
    ) -> None:
        self._validate_repository_overrides()
        for plan in worktrees:
            self._recheck_worktree(plan)
        for plan in unowned:
            self._recheck_unowned_worktree(plan)
        for plan in branches:
            self._recheck_branch(plan)

    def _recheck_complete_ownership(
        self, worktrees: list[WorktreePlan],
        unowned: list[UnownedWorktreePlan],
        branches: list[BranchPlan],
    ) -> None:
        """Re-enumerate all ownership immediately before the mutation batch.

        Per-item state checks can prove that known owners did not change, but
        cannot reveal a newly attached owner. This fresh bounded traversal
        compares the complete owner set for every resource about to be
        reclaimed and fails closed on additions, removals, or changed state.
        """
        fresh = self._collect_ownership()
        for plan in worktrees:
            actual = fresh.evidence.get(plan.evidence.path)
            if actual != plan.evidence:
                raise HousekeepingError(
                    f"worktree ownership changed: {plan.evidence.path}")
            key = (plan.evidence.slug, plan.evidence.branch)
            expected_owners = self.branch_owners.get(key, {})
            actual_owners = fresh.branch_owners.get(key, {})
            if actual_owners != expected_owners:
                raise HousekeepingError(
                    f"{plan.evidence.slug}:{plan.evidence.branch}: "
                    "complete ownership changed")
        for plan in unowned:
            if fresh.evidence.get(plan.path) is not None:
                raise HousekeepingError(
                    f"unowned worktree gained ownership: {plan.path}")
            owners = fresh.branch_owners.get(
                (plan.slug, str(plan.worktree.branch)), {})
            if owners:
                raise HousekeepingError(
                    f"unowned branch gained replay ownership: "
                    f"{plan.slug}:{plan.worktree.branch}")
        for plan in branches:
            key = (plan.slug, plan.branch)
            expected_owners = dict(plan.owners)
            actual_owners = fresh.branch_owners.get(key, {})
            if actual_owners != expected_owners:
                raise HousekeepingError(
                    f"{plan.slug}:{plan.branch}: complete ownership changed")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true",
                       help="preview actions (the default)")
    modes.add_argument("--execute", action="store_true",
                       help="perform eligible removals")
    parser.add_argument("--api-base", default="http://127.0.0.1:4747")
    parser.add_argument("--github-api-base", default="https://api.github.com")
    parser.add_argument("--state-root", type=Path,
                        default=Path("~/.local/state/agent-os-v1").expanduser())
    parser.add_argument("--worktrees-root", type=Path)
    parser.add_argument("--repository", action="append", default=[],
                        metavar="PATH=OWNER/REPO")
    parser.add_argument("--timeout", type=float, default=15)
    parser.add_argument("--confirm-plan-digest",
                        help="required for --execute; copy from a fresh dry run")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        repositories = _repo_settings(args.repository)
        state_root = args.state_root.expanduser().resolve()
        root = (args.worktrees_root or state_root / "worktrees").expanduser()
        agent_token = os.environ.get("AGENTOS_AGENT_TOKEN")
        token_file = state_root / "agent-token"
        if not agent_token and token_file.is_file():
            agent_token = token_file.read_text().strip()
        http = HTTP(args.api_base, args.github_api_base,
                    os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"),
                    agent_token, args.timeout)
        report = Housekeeper(
            http, root, repositories, execute=args.execute,
            confirm_plan_digest=args.confirm_plan_digest).run()
    except (HousekeepingError, OSError) as exc:
        print(json.dumps({"mode": "execute" if args.execute else "dry-run",
                          "discovery_complete": False, "errors": [str(exc)]},
                         indent=2, sort_keys=True))
        return 1
    print(json.dumps(report.output(), indent=2, sort_keys=True))
    return 1 if (not report.discovery_complete or report.errors) else 0


if __name__ == "__main__":
    sys.exit(main())
