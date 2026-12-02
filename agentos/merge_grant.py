"""Durable merge-delegation authority: the repo-scoped auto-merge grant.

Extracted from MissionService (2026-08-27). The owner policy key
``github.automerge`` stays the global kill switch; the durable grant file
remains the narrower repository authority.
"""

from __future__ import annotations

import json
from pathlib import Path

from . import policy as policy_mod
from .ids import utc_now


class MergeGrantAuthority:
    """Reads, checks, and records the durable merge-delegation grant."""

    def __init__(self, state_root: Path, graph) -> None:
        self._path = Path(state_root) / "merge_delegation.json"
        self._graph = graph

    def current(self) -> dict | None:
        try:
            grant = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return grant if grant.get("active") else None

    @staticmethod
    def covers(grant: dict, slug: str | None) -> bool:
        """A grant only reaches repos it explicitly names. Legacy grants
        without a repos list cover nothing (fail closed) — re-grant with
        repos to reactivate auto-merge."""
        repos = grant.get("repos")
        return bool(slug) and isinstance(repos, list) and slug in repos

    def automatic(self, slug: str | None) -> dict | None:
        """Return the repo-scoped grant only when automatic merging is on.

        Explicit operator merge requests intentionally bypass this helper
        and continue through ``merge_delivered``.
        """
        if not policy_mod.get_bool("github.automerge"):
            return None
        grant = self.current()
        return grant if grant and self.covers(grant, slug) else None

    @staticmethod
    def attribution(grant: dict) -> str:
        return f"{grant.get('granted_by')} ({grant.get('scope')})"

    def set(self, *, active: bool, scope: str, granted_by: str,
            repos: list[str] | None = None) -> dict:
        grant = {"active": active, "scope": scope, "granted_by": granted_by,
                 "repos": list(repos or []), "granted_at": utc_now()}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(grant, indent=2), encoding="utf-8")
        record = self._graph.put_node(
            "Answer",
            {"choice": "merge_delegation_" + ("granted" if active else "revoked"),
             "scope": scope, "repos": list(repos or []), "approver": granted_by},
            {"creator": granted_by},
        )
        return {**grant, "record": record.id}
