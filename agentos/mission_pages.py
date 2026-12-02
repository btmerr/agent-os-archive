"""Mission summary/pagination projections, moved intact out of
``agentos.service``.
"""

from __future__ import annotations

import base64
import binascii
import json
from pathlib import Path

from . import policy as policy_mod
from .claims import evidence_claim
from .projections import node_ref
from .roles import mission_execution_role
from .storage.project_graph import ProjectGraph


class MissionPageError(ValueError):
    """A malformed collection request (bad limit or opaque cursor).

    Distinct from ServiceError so the HTTP layer can map it to a stable 400
    without a route ever silently restarting pagination or dropping the page
    bound. Carries a documented, stable `code`.
    """

    def __init__(self, code: str, detail: object = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


def _resolved_execution_engine(payload: dict) -> str:
    """The engine a mission will actually execute on.

    Canonical `Mission.engine`, with the recorded mix's `execution` as the
    compatibility fallback; absence is explicit as ``unknown`` rather than
    silently becoming ``codex``. Mirrors the fleet projection's rule so the
    collection and the capacity board name the same engine.
    """
    engine = payload.get("engine")
    if not engine:
        engine = (payload.get("engine_mix") or {}).get("execution")
    return str(engine or "unknown")


class MissionSummaryPages:
    """Mission summary/pagination projections (decomposition program
    01KZ50FG9Y, census seam 3): every dependency arrives through the
    constructor rather than a MissionService back-reference, so this class
    is self-contained and can relocate out of service.py with zero
    entanglement."""

    def __init__(
        self,
        *,
        graph: ProjectGraph,
        recovery_hint,
        admission_projection,
        mission_settlement,
        known_recovery_successor,
        recovery_decision_id,
        host_context,
        mission_row,
        recovery_hint_row=None,
    ) -> None:
        self.graph = graph
        self.recovery_hint = recovery_hint
        self.recovery_hint_row = recovery_hint_row
        self.admission_projection = admission_projection
        self.mission_settlement = mission_settlement
        self.known_recovery_successor = known_recovery_successor
        self.recovery_decision_id = recovery_decision_id
        self.host_context = host_context
        self.mission_row = mission_row

    def _closed_without_merge_runs(self, rows: list[dict]) -> set[str]:
        """Find exact closure receipts for only the rows being projected."""
        run_ids = list(dict.fromkeys(
            str(row.get("run_id") or "") for row in rows
            if row.get("run_id")
        ))
        if not run_ids:
            return set()
        return self.graph.closed_without_merge_runs(run_ids)

    def _mission_summary_rows(self, rows: list[dict], *, include_closed_without_merge=True) -> list[dict]:
        closed_runs = self._closed_without_merge_runs(rows) if include_closed_without_merge else set()
        from .storage.summary_reads import facts
        batched = facts(self.graph, rows)
        return [
            self._mission_summary_row(
                row,
                closed_without_merge=bool(
                    row.get("run_id") in closed_runs
                ),
                include_closed_without_merge=include_closed_without_merge,
                facts=batched.get(row['mission_id']),
            )
            for row in rows
        ]

    def _mission_summary_row(
        self, row: dict, *, closed_without_merge: bool = False,
        include_closed_without_merge: bool = False,
        include_recovery_hint: bool = True,
        facts: dict | None = None,
    ) -> dict:
        """One bounded summary row: mission identity, state, and the small
        cockpit fields (references, admission, merged, blocked reason, delta
        ribbon) plus bounded repository and resolved-engine facts.

        Deliberately omits the full mission payload, the raw node, and every
        heavy sub-resource (packs, events, evidence, review, usage, preflight,
        replay, lineage, streams). Never calls `show()` and never verifies the
        chain, so building a page is O(rows), not O(rows x graph).
        """
        mission = facts['mission'] if facts is not None else self.graph.get(row["mission_id"])
        payload = dict(mission.payload) if mission else {}
        settlement = facts['settlement'] if facts is not None else self.mission_settlement.settlement(
            row["mission_id"], row["state"], row["run_id"])
        recovery_successor = (facts['recovery_successor'] if facts is not None
                              else self.known_recovery_successor(row["mission_id"]))
        event_count = 0
        run = None
        if facts is not None:
            run, event_count = facts['run'], facts['event_count']
        elif row["run_id"]:
            # Count in the database: a run's produced history can be long.
            from .storage.summary_reads import produced_event_count
            run = self.graph.get(row["run_id"])
            event_count = produced_event_count(self.graph, row["run_id"])
        repository = payload.get("repository") or {}
        if not isinstance(repository, dict):
            repository = {}
        root = str(repository.get("root") or "")
        slug = str(repository.get("slug") or "")
        if not slug and root:
            slug = Path(root).name
        goal = payload.get("goal") if mission else None
        summary = {
            "mission_id": row["mission_id"],
            "mission_ref": node_ref(row["mission_id"], "Mission", goal),
            "state": row["state"],
            "displayed_state": settlement.displayed_state,
            "superseded_by": settlement.superseded_by or recovery_successor,
            "merged": settlement.merged,
            "blocked_reason": row["blocked_reason"],
            "goal": goal,
            # Bounded repository facts for reference/queue rendering — never
            # the full repository object.
            "repository": {"root": root, "slug": slug},
            # The engine this mission will actually execute on.
            "engine": _resolved_execution_engine(payload) if mission else None,
            "execution_host": str(run.payload.get("execution_host") or "local")
                if run else "local",
            "host_context": self.host_context(
                str(run.payload.get("execution_host") or "local") if run else "local",
                _resolved_execution_engine(payload) if mission else "codex"),
            "execution_role": mission_execution_role(payload) if mission else None,
            "admission": self.admission_projection(
                row["mission_id"], payload, row,
                provisional=row["state"] in ("DRAFT", "PLANNING", "SPEC_READY")) if mission else None,
            # feeds the cockpit's "since you looked" delta ribbon
            "event_count": event_count,
            "updated_at": row["updated_at"],
            "decision_id": (facts['recovery_decision_id'] if facts is not None
                            else self.recovery_decision_id(row["mission_id"])),
        }
        if include_recovery_hint:
            summary["recovery_hint"] = (self.recovery_hint_row(row) if facts is not None and self.recovery_hint_row
                                        else self.recovery_hint(row["mission_id"]))
        if include_closed_without_merge:
            summary["closed_without_merge"] = bool(
                closed_without_merge
                and row["state"] in ("MERGED", "CANCELLED")
                and not settlement.merged
                and not settlement.superseded_by
            )
        return summary

    def _mission_execution_row(self, row: dict) -> dict:
        """Compact ownership evidence for execution-resource housekeeping.

        This is deliberately narrower than both ``show()`` and a replay: it
        carries only the recorded repository identity, every Run allocation,
        and the canonical/displayed state needed to decide whether an
        execution resource may be reclaimed.  The enclosing page verifies the
        complete graph chain once, so callers do not need one multi-megabyte
        replay and one full-detail projection per mission.
        """
        mission = self.graph.require(row["mission_id"])
        repository = mission.payload.get("repository") or {}
        if not isinstance(repository, dict):
            repository = {}
        settlement = self.mission_settlement.settlement(
            row["mission_id"], row["state"], row["run_id"])
        runs = sorted(
            (node for _, node in self.graph.neighbors(
                mission.id, edge_type="executed_as", direction="out")
             if node.type == "Run"),
            key=lambda node: node.id,
        )
        execution_runs = []
        for run in runs:
            allocation = run.payload.get("allocation")
            allocation = dict(allocation) if isinstance(allocation, dict) else {}
            execution_runs.append({
                "run_id": run.id,
                "execution_context": {
                    "repository_root": allocation.get("repository_root"),
                    "base_commit": allocation.get("base_commit"),
                    "branch_name": allocation.get("branch_name"),
                    "worktree_path": allocation.get("worktree_path"),
                },
            })
        return {
            "mission_id": mission.id,
            "canonical_state": row["state"],
            "displayed_state": settlement.displayed_state,
            "repository": {
                "root": repository.get("root"),
                "slug": repository.get("slug"),
                "base_branch": repository.get("base_branch"),
            },
            "runs": execution_runs,
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _resolve_page_limit(limit: object) -> int:
        """Validate the requested page size into `[1, MAX]`.

        A missing limit (`None`) takes the default. Anything present —
        including an explicitly blank `limit=` — that is not an integer in
        range is a stable client error, never a silent clamp back to the
        default or to unbounded: the whole point of the page is that it cannot
        be widened, and a supplied-but-blank value is malformed input, not an
        absent one.
        """
        page_default = policy_mod.get_int("missions.page_default")
        page_max = policy_mod.get_int("missions.page_max")
        if limit is None:
            return page_default
        try:
            value = int(limit)
        except (TypeError, ValueError):
            raise MissionPageError(
                "mission_page.limit_invalid",
                f"limit must be an integer between 1 and {page_max}")
        if value < 1 or value > page_max:
            raise MissionPageError(
                "mission_page.limit_invalid",
                f"limit must be between 1 and {page_max}")
        return value

    @staticmethod
    def _encode_mission_cursor(updated_at: str, mission_id: str) -> str:
        """An opaque keyset cursor over `(updated_at, mission_id)`."""
        raw = json.dumps({"u": updated_at, "m": mission_id},
                         separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii")

    @staticmethod
    def _decode_mission_cursor(cursor: str) -> tuple[str, str]:
        """Decode an opaque cursor, or raise a stable client error.

        A malformed cursor must never silently restart pagination from the
        top — a client that pages with a corrupted token deserves an error,
        not a duplicated first page.
        """
        try:
            raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
            data = json.loads(raw)
            updated_at = data["u"]
            mission_id = data["m"]
        except (binascii.Error, ValueError, KeyError, TypeError,
                UnicodeDecodeError, json.JSONDecodeError):
            raise MissionPageError("mission_page.cursor_invalid",
                                   "cursor is not a recognized pagination token")
        if not isinstance(updated_at, str) or not isinstance(mission_id, str):
            raise MissionPageError("mission_page.cursor_invalid",
                                   "cursor is not a recognized pagination token")
        return updated_at, mission_id

    def _mission_page(
        self, *, limit: object, cursor: object, row_builder,
        projection: str, repository_root: str | None = None,
        rows_builder=None,
    ) -> dict:
        """Build one bounded mission page with one whole-chain verification."""
        resolved_limit = self._resolve_page_limit(limit)
        scoped_root = (
            str(repository_root).strip()
            if repository_root is not None else None)
        if scoped_root == "":
            scoped_root = None
        bound = None
        # A missing cursor (`None`) starts the first page. An explicitly
        # supplied cursor — including a blank `cursor=` — is decoded and must
        # be a recognized token; a malformed one is a stable client error, not
        # a silent restart from the top.
        if cursor is not None:
            bound = self._decode_mission_cursor(str(cursor))
        from .storage.mission_pages import materialize
        try:
            total, rows, missions, chain, snapshot_token = materialize(self.graph,
                limit=resolved_limit, bound=bound, repository_root=scoped_root,
                row_builder=row_builder, rows_builder=rows_builder, projection=projection)
        except ValueError as exc:
            if str(exc) == "storage.invalid_mission_cursor":
                raise MissionPageError("mission_page.cursor_invalid") from None
            raise
        has_more, page_rows = len(rows) > resolved_limit, rows[:resolved_limit]
        next_cursor = None
        if has_more and page_rows:
            last = page_rows[-1]
            next_cursor = self._encode_mission_cursor(
                last["updated_at"], last["mission_id"])
        healthy = bool(chain.get("healthy") and chain.get('available', True) and not chain.get('stale', False))
        page = {
            "missions": missions,
            # Request-level integrity evidence: the whole collection is only
            # as trustworthy as the chain it was read from.
            "integrity": {
                "chain_healthy": healthy,
                "checked_count": chain.get("checked_count"),
                "grandfathered_count": chain.get("grandfathered_count"),
                "first_break": chain.get("first_break"),
                "evidence_claim": evidence_claim(chain_healthy=healthy),
            },
            "pagination": {
                "limit": resolved_limit,
                "returned": len(missions),
                "total": total,
                "has_more": has_more,
                "next_cursor": next_cursor,
                # This response is a bounded window over a larger collection
                # whenever it did not carry every mission.
                "truncated": len(missions) < total,
            },
        }
        if projection == 'summary':
            page['integrity'].update({key: chain.get(key) for key in (
                'available', 'stale', 'scope', 'verified_at', 'verified_token',
                'current_token', 'age_seconds', 'reason', 'observation_only')})
        if projection != "summary":
            page["projection"] = projection
            page["snapshot_token"] = snapshot_token
        return page

    def mission_summary_page(self, *, limit: object = None,
                             cursor: object = None,
                             repository_root: str | None = None,
                             include_closed_without_merge: bool = False) -> dict:
        """A bounded, cursor-paginated page of mission summaries.

        Native pages carry a background integrity observation with explicit
        coverage and age; execution reads retain exact verification. Rows
        never trigger a per-mission `show()`. Ordering is `(updated_at, mission_id)`
        descending; the opaque `next_cursor` resumes strictly after the last
        row so static data is traversed once, deterministically, with no gaps
        or repeats.
        """
        # The native read is a single scoped snapshot. A workspace-wide
        # journal cache key would churn on unrelated worker heartbeats,
        # and returning an old page would freeze integrity age metadata.
        return self._mission_page(limit=limit, cursor=cursor,
            row_builder=self._mission_summary_row, projection='summary',
            repository_root=repository_root,
            rows_builder=lambda rows: self._mission_summary_rows(rows,
                include_closed_without_merge=include_closed_without_merge))

    def mission_execution_page(self, *, limit: object = None,
                               cursor: object = None,
                               repository_root: str | None = None) -> dict:
        """Authenticated compact execution ownership, paginated like summaries."""
        return self._mission_page(
            limit=limit, cursor=cursor,
            row_builder=self._mission_execution_row, projection="execution",
            repository_root=repository_root)
