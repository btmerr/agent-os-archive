"""Immutable, host-local operator candidates and conservative push recovery."""

from __future__ import annotations

import json
import platform
import subprocess
from pathlib import Path


def host() -> str:
    return platform.node()


def git(worktree: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(worktree), *args], check=True,
                          capture_output=True, text=True, timeout=30).stdout.strip()


def retain(worktree: Path, target: Path, head: str, shas: list[str]) -> dict:
    """Copy tracked objects without hardlinks, alternates, or untracked secrets."""
    if git(worktree, "status", "--porcelain"):
        raise ValueError("landing_candidate_dirty")
    if git(worktree, "rev-parse", "HEAD") != head:
        raise ValueError("landing_candidate_changed")
    base = git(worktree, "rev-parse", "origin/main")
    if git(worktree, "rev-list", "--reverse", f"{base}..{head}").split() != shas:
        raise ValueError("landing_candidate_changed")
    origin = git(worktree, "remote", "get-url", "origin")
    if git(worktree, "remote", "get-url", "--push", "--all", "origin").splitlines() != [origin]:
        raise ValueError("landing_push_destination_changed")
    subprocess.run(["git", "clone", "--quiet", "--no-local", "--no-checkout",
                    str(worktree), str(target)], check=True, capture_output=True, timeout=120)
    git(target, "checkout", "--quiet", "--detach", head)
    # The clone copies local branches only. When main moved past the commit's
    # parent, the admitted base sits on no branch and update-ref refused it
    # (2026-11-01, landing 000004/000005); fetch it from the source first.
    git(target, "fetch", "--quiet", str(worktree), f"+{base}:refs/agentos/landing-base")
    git(target, "update-ref", "-d", "refs/agentos/landing-base")
    git(target, "remote", "set-url", "origin", origin)
    # Clone's origin/main can name the source's branch, so restore the admitted base.
    git(target, "update-ref", "refs/remotes/origin/main", base)
    return {"candidate": str(target), "base": base, "origin": origin,
            "host": host(), "tree": git(target, "rev-parse", f"{head}^{{tree}}")}


def validate(request: dict) -> str | None:
    if request.get("host") != host():
        return "submission_host_required"
    worktree = Path(request.get("candidate", ""))
    try:
        if git(worktree, "rev-parse", "HEAD") != request["head"]:
            return "landing_candidate_changed"
        if git(worktree, "status", "--porcelain"):
            return "landing_candidate_dirty"
        if git(worktree, "remote", "get-url", "--all", "origin").splitlines() != [request["origin"]]:
            return "landing_fetch_destination_changed"
        if git(worktree, "remote", "get-url", "--push", "--all", "origin").splitlines() != [request["origin"]]:
            return "landing_push_destination_changed"
        if git(worktree, "rev-list", "--reverse", f"{request['base']}..HEAD").split() != request["shas"]:
            return "landing_candidate_changed"
    except (KeyError, OSError, subprocess.SubprocessError):
        return "landing_candidate_missing"
    return None


def observed_push(request: dict, state_root: Path) -> str | None:
    """Require remote ancestry, exact commit provenance, and immutable gate record.

    Absence is deliberately inconclusive: a crashed attempt must not be replayed.
    """
    worktree = Path(request["candidate"])
    try:
        git(worktree, "fetch", "--quiet", "origin", "main")
        remote = git(worktree, "rev-parse", "FETCH_HEAD")
        commits = git(worktree, "rev-list", "--reverse", f"{request['base']}..{remote}").split()
        mapped = []
        for original in request["shas"]:
            matches = [sha for sha in commits if sha == original or
                       f"(cherry picked from commit {original})" in git(worktree, "show", "-s", "--format=%B", sha)]
            if len(matches) != 1:
                return None
            if matches[0] != original and git(worktree, "diff-tree", "--root", "--binary", "--no-commit-id", "-p", original) != git(
                    worktree, "diff-tree", "--root", "--binary", "--no-commit-id", "-p", matches[0]):
                return None
            mapped.append(matches[0])
        pushed = mapped[-1]
        # Composition must contain exactly our ordered commit set above its gated base.
        record_root = state_root / "verification-evidence" / "landing" / pushed
        record = json.loads((record_root / "release-record.json").read_text())
        binding = record["binding"]
        from agentos.release_checks import landing_coverage
        if (landing_coverage(state_root, candidate=pushed, tree=binding["tree"],
                             contract_root=worktree, contract_commit=pushed) is None
                or binding["head_commit"] != pushed
                or binding["tree"] != git(worktree, "rev-parse", f"{pushed}^{{tree}}")
                or git(worktree, "rev-list", "--reverse", f"{binding['base_commit']}..{pushed}").split() != mapped):
            return None
        return pushed
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        return None
