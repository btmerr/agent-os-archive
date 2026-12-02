"""AR-9 admission adjudication, moved intact out of ``agentos.service``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
import traceback
from types import MappingProxyType
from typing import Mapping

from . import policy as policy_mod
from .errors import ServiceError
from .ids import canonical_json, content_digest, ulid, utc_now
from .projections import node_ref, wait_age_seconds

UNKNOWN = MappingProxyType({"status": "unknown"})
_MISSING = object()
ADMISSION_FINGERPRINT_FIELDS = (
    "kind", "mission_id", "run_or_attempt_id", "repository_identity",
    "requested_engine", "eligible_placements", "repository_cap",
    "engine_caps", "host_caps", "repository_occupancy",
    "engine_occupancy", "host_occupancy", "blocker_code", "ready_since",
    "policy_digest", "chosen_placement",
)


def _unknown() -> dict[str, str]:
    return dict(UNKNOWN)


def _canonical_value(value):
    if value is _MISSING or value is None:
        return _unknown()
    if isinstance(value, Mapping):
        return {
            str(key): _canonical_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        values = [_canonical_value(item) for item in value]
        return sorted(values, key=canonical_json)
    return value


def canonical_admission_payload(**fields) -> dict[str, object]:
    """The exact semantic material committed by an admission fingerprint.

    Callers may attach observation timestamps or diagnostics to an Evidence
    node, but this compact payload deliberately has no place for them. Missing
    inputs are data, not defaults: every omitted field is an explicit unknown.
    """
    return {
        name: _canonical_value(fields.get(name, _MISSING))
        for name in ADMISSION_FINGERPRINT_FIELDS
    }


def admission_fingerprint(payload: Mapping[str, object]) -> str:
    """Hash only the declared admission semantics, in canonical order."""
    return content_digest(canonical_admission_payload(**dict(payload)))


def candidate_claim_id(mission_id: str, ordinal: int) -> str:
    """Distinct claim identity for one Best-of-N candidate of `mission_id`.

    Every candidate beyond the mission's own primary slot was claimed, and is
    released, under this per-ordinal token instead of the bare mission id.
    """
    return f"{mission_id}::best_of_n::{ordinal}"


@dataclass(frozen=True)
class AdmissionAssessment:
    """One call-scoped observation used by admission and placement."""

    blocker: str | None
    running_by_host: Mapping[str, int]
    fingerprint: str | None = None
    evidence_payload: Mapping[str, object] = field(
        default_factory=lambda: MappingProxyType({}))


class AdmissionController:
    """AR-9 admission adjudication (decomposition program 01KZ50FG9Y):
    every dependency arrives through the constructor rather than a
    MissionService back-reference, so this class is self-contained and can
    relocate out of service.py with zero entanglement."""

    _require_durable_storage = False
    _launch_reservations = None
    _assessment_store = None

    #: Enforcement-layer prefixes stay serialized even under optimistic
    #: admission (AR-9): two concurrent missions editing the machinery that
    #: adjudicates missions is a risk class of its own.
    PROTECTED_ADMISSION_PREFIXES = (
        "agentos/service.py", "agentos/transitions.py", "agentos/workflow.py",
        "agentos/invariants.py", "agentos/graph.py",
    )

    #: Files outside the enforcement layer with *observed* collision
    #: history: concurrent missions editing the same one raced or clobbered
    #: each other in practice. Not a general hot-file heuristic — adding an
    #: entry here requires observed collision evidence, not just "this file
    #: changes often."
    #:
    #: ``tools/slopcheck_baselines.json`` was removed 2026-08-10: it was a
    #: fleet-throughput mutex, not a genuine collision entry — the authoring
    #: rule made every ratchet mission declare the file as writable, so any
    #: two ratchet-carrying missions serialized on it regardless of whether
    #: their measures actually overlapped. Same-measure re-record conflicts
    #: are caught at merge composition by the exact-head gate + recompose
    #: path, so serializing here bought no additional safety.
    SERIALIZE_ON_OVERLAP_FILES = (
        "AGENTS.md",
    )

    def __init__(
        self,
        *,
        graph,
        engines: dict[str, EngineAdapter],
        engine_capabilities,
        engine_health_reason,
        canonical_repository_identity,
        repository_dispatch_identity,
        mission_row,
        eligible_remote,
        engine_slots: dict | None,
        repo_slots: dict | None,
        active_states: tuple[str, ...],
        require_durable_storage: bool = False,
        launch_reservations=None,
        assessment_store=None,
        capacity_store=None,
        placement_blocker=None,
        local_platform=None,
    ) -> None:
        self.graph = graph
        self.engines = engines
        self.engine_capabilities = engine_capabilities
        self.engine_health_reason = engine_health_reason
        self.canonical_repository_identity = canonical_repository_identity
        self.repository_dispatch_identity = repository_dispatch_identity
        self.mission_row = mission_row
        self.eligible_remote = eligible_remote
        self.engine_slots = engine_slots or {}
        self.repo_slots = repo_slots or {}
        self.active_states = active_states
        self._require_durable_storage = require_durable_storage
        self._launch_reservations = launch_reservations
        self._assessment_store = assessment_store
        self._capacity_store = capacity_store
        self._placement_blocker = placement_blocker
        self.local_platform = local_platform
        # Dedup guard for _engine_slot_registry_default: records the
        # degraded fact once per distinct corrupt raw default, not once per
        # engine that happens to consult it while the registry is broken.
        self._engine_slots_degraded_raw_default: str | None = None

    def _refuse_without_native_store(self) -> None:
        """A durable controller needs its native store; a bare one admits a no-op."""
        if self._require_durable_storage:
            raise ServiceError("storage.native_admission_unavailable")

    @staticmethod
    def _paths_overlap(a: list[str], b: list[str]) -> bool:
        """Prefix overlap: docs/ vs docs/x.md collides; docs/ vs tests/ not.
        Empty writable paths mean 'anywhere' and collide with everything."""
        if not a or not b:
            return True
        for pa in a:
            for pb in b:
                na, nb = pa.rstrip("/"), pb.rstrip("/")
                if na == nb or na.startswith(nb + "/") or nb.startswith(na + "/"):
                    return True
        return False

    @classmethod
    def _listed_path_overlap(
        cls, a: list[str], b: list[str], listed_paths: tuple[str, ...],
    ) -> bool:
        """True when both scopes can write the same listed path.

        A mission that touches one protected path must not make its ordinary
        shared files protected too.  For example, two missions that share the
        slopcheck baseline but edit service.py and planner.py respectively can
        execute safely in isolated worktrees; exact-head composition owns the
        ordinary baseline conflict.
        """
        return any(
            cls._paths_overlap([listed], a)
            and cls._paths_overlap([listed], b)
            for listed in listed_paths
        )

    @classmethod
    def _hot_file_overlap(cls, a: list[str], b: list[str]) -> bool:
        """True when both writable-path sets touch the SAME listed hot
        file. Disjoint hot-file usage (one mission on ``AGENTS.md``, another
        on some unrelated path) does not serialize."""
        return cls._listed_path_overlap(
            a, b, cls.SERIALIZE_ON_OVERLAP_FILES)

    def _repo_slot_cap(
        self, repository: dict | str, *, identity: str | None = None,
    ) -> int:
        """K for one canonical repository identity.

        Admission supplies the checkout-observed identity.  Calls without one
        retain the recorded-slug behavior for compatibility with operational
        tooling that only has a payload fragment.
        """
        slots = self.repo_slots or {}
        if identity:
            exact_keys = {identity, f"origin:{identity}"}
            if identity.startswith("github.com/"):
                slug = identity.removeprefix("github.com/")
                exact_keys.update({slug, f"github:{slug}"})
            exact_caps = [
                int(value) for key, value in slots.items()
                if str(key).strip().lower()
                in {candidate.lower() for candidate in exact_keys}
            ]
            if exact_caps:
                return min(exact_caps)
            repository_name = identity.rstrip("/").rsplit("/", 1)[-1]
            legacy_caps = [
                int(value) for key, value in slots.items()
                if key != "default"
                and not str(key).startswith(("github:", "origin:"))
                and ("/" not in str(key) or Path(str(key)).is_absolute())
                and Path(str(key)).name.lower() == repository_name.lower()
            ]
            if legacy_caps:
                baseline = (
                    int(slots["default"])
                    if "default" in slots else
                    policy_mod.get_int("admission.max_concurrent_per_repo")
                )
                return min(baseline, *legacy_caps)
            if "default" in slots:
                return int(slots["default"])
            return policy_mod.get_int("admission.max_concurrent_per_repo")
        if isinstance(repository, dict):
            slug = str(repository.get("slug") or "").strip().lower()
            if slug:
                exact_keys = {f"github:{slug}", slug}
                exact_caps = [
                    int(value) for key, value in slots.items()
                    if str(key).strip().lower() in exact_keys
                ]
                if exact_caps:
                    return min(exact_caps)
                # Preserve the documented legacy basename form (for example
                # ``agent-os-v1=1``) without making the cap depend on which
                # checkout of the same GitHub repository was selected.
                repository_name = slug.rsplit("/", 1)[-1]
                legacy_caps = [
                    int(value) for key, value in slots.items()
                    if key != "default"
                    and not str(key).startswith("github:")
                    # A relative ``owner/name`` key is an unprefixed slug
                    # override for that exact slug, not a basename alias for
                    # every repository with the same final component.
                    and ("/" not in str(key)
                         or Path(str(key)).is_absolute())
                    and Path(str(key)).name.lower() == repository_name
                ]
                if legacy_caps:
                    # Legacy basename/path keys are ambiguous across owners
                    # and alternate checkouts. Preserve them only as
                    # conservative throttles; raising a GitHub repository's
                    # cap requires an exact slug key.
                    baseline = (
                        int(slots["default"])
                        if "default" in slots else
                        policy_mod.get_int("admission.max_concurrent_per_repo")
                    )
                    return min(baseline, *legacy_caps)
                if "default" in slots:
                    return int(slots["default"])
                return policy_mod.get_int("admission.max_concurrent_per_repo")
            repo_root = str(repository.get("root") or "")
        else:
            repo_root = str(repository or "")
        for key in (repo_root, Path(repo_root).name if repo_root else ""):
            if key and key in slots:
                return int(slots[key])
        if "default" in slots:
            return int(slots["default"])
        return policy_mod.get_int("admission.max_concurrent_per_repo")

    def _record_engine_slots_degraded(self, *, raw_default: str) -> None:
        """Durable fact: the ``engine.slots`` registered default failed to
        resolve to one consistent per-engine count — a packaging/registry
        defect, not an owner override (those already fail closed through
        ordinary validation in ``set_value``). Recorded, never raised, so a
        broken default degrades loudly instead of crashing admission."""
        try:
            self.graph.put_node("Event", {
                "kind": "engine_slots.degraded",
                "at": utc_now(),
                "source": "engine.slots.registry_default",
                "raw_default": raw_default,
            }, {"creator": "agentos"})
        except Exception:
            traceback.print_exc()

    def _engine_slot_registry_default(self, *, record_degradation=True) -> int:
        """Shared per-engine count embedded in the ``engine.slots``
        registered default string.

        Membership in the service's configured engines map is itself a form
        of registration: the operator or test that constructed the service
        already declared the engine. A configured engine absent from the
        live ``engine.slots`` string still deserves *a* capacity, not zero —
        read as data from the registry's own default, never duplicated as a
        literal here. If the registered default itself does not resolve to
        exactly one count — corrupt or hand-edited registry data, never
        reachable through ordinary owner overrides — that is recorded as a
        durable degraded fact and this returns the named fallback constant
        rather than raising and silently starving every configured engine.
        """
        raw_default = policy_mod.registry()["engine.slots"].default
        defaults = set(policy_mod.parse_engine_slots(raw_default).values())
        try:
            (default,) = defaults
        except ValueError:
            if record_degradation and raw_default != self._engine_slots_degraded_raw_default:
                self._engine_slots_degraded_raw_default = raw_default
                self._record_engine_slots_degraded(raw_default=raw_default)
            return policy_mod.ENGINE_SLOTS_DEGRADED_FALLBACK
        return int(default)

    def _engine_slot_cap(self, engine_id: str, *, record_degradation=True) -> int:
        """Concurrent RUNNING cap for one engine.

        A constructor-supplied ``engine_slots`` entry (seeded from
        ``AGENTOS_ENGINE_SLOTS`` at CLI bootstrap) is a deliberate override
        and always wins when present. Otherwise:

        * Not in the configured engines map at all — this service was never
          told the engine exists — fails closed to zero.
        * In the configured map and named in the live ``engine.slots``
          policy string — that count is the live, hot-reloadable authority.
        * In the configured map but not named in ``engine.slots`` (every
          canary-scheme test double, for example) — the caller already
          registered the engine by configuring it, so it gets the registry's
          own declared default rather than being fail-closed like a truly
          unknown engine.
        """
        override = (self.engine_slots or {}).get(engine_id)
        if override is not None:
            return int(override)
        if engine_id not in self.engines:
            return 0
        live = policy_mod.parse_engine_slots(policy_mod.get_string("engine.slots"))
        if engine_id in live:
            return int(live[engine_id])
        return self._engine_slot_registry_default(record_degradation=record_degradation)

    @staticmethod
    def _blocker_code(blocker: str | None):
        if blocker is None:
            return "none"
        if "disabled or unavailable" in blocker:
            return "engine_unavailable"
        if "repository identity refused" in blocker:
            return "repository_identity_refused"
        if "writable-path lease" in blocker:
            return "writable_path_lease"
        if "repo concurrency cap" in blocker:
            return "repository_capacity"
        if " at capacity" in blocker or "leased by a running" in blocker:
            return "engine_capacity"
        if "no host advertises" in blocker:
            return "platform_infrastructure_unresolved"
        if "unhealthy" in blocker:
            return "engine_unhealthy"
        if "disk below floor" in blocker:
            return "disk_floor"
        if "core release draining" in blocker:
            return "release_drain"
        return _unknown()

    @staticmethod
    def _disk_blocker() -> str | None:
        """Hold new execution while the state root sits below the disk
        floor the deploy gate already enforces. An unreadable probe never
        wedges admission; readiness reports the condition instead."""
        from .paths import state_root
        from .storage.runtime_health import execution_disk_blocker
        try:
            return execution_disk_blocker(state_root())
        except OSError:
            return None

    def _policy_digest(self):
        try:
            material = {
                "engine_slots": self.engine_slots,
                "repository_slots": self.repo_slots,
                "engine_slots_policy": policy_mod.get_string("engine.slots"),
                "repository_default_policy": policy_mod.get_int(
                    "admission.max_concurrent_per_repo"),
            }
            return content_digest(_canonical_value(material))
        except Exception:
            return _unknown()

    def _ready_since_candidate(self, mission_id: str):
        try:
            row = self.mission_row(mission_id)
            value = row.get("updated_at") if row is not None else None
            return value if value else _unknown()
        except Exception:
            return _unknown()

    def _record_assessment(
        self, *, mission_id: str, blocker: str | None,
        running_by_host: Mapping[str, int], fields: Mapping[str, object],
        persist: bool = True,
    ) -> AdmissionAssessment:
        ready_candidate = self._ready_since_candidate(mission_id)
        running_snapshot = (
            running_by_host
            if type(running_by_host) is MappingProxyType
            else MappingProxyType(dict(running_by_host))
        )
        canonical = self._assessment_payload(mission_id, ready_candidate, fields, persist=persist)
        return AdmissionAssessment(
            blocker=blocker,
            running_by_host=running_snapshot,
            fingerprint=admission_fingerprint(canonical),
            evidence_payload=MappingProxyType(canonical),
        )

    def _assessment_payload(self, mission_id, ready_candidate, fields, *, persist=True):
        if self._assessment_store is not None:
            observe = self._assessment_store.record if persist else self._assessment_store.preview
            return observe(mission_id, ready_candidate, fields)
        self._refuse_without_native_store()
        return canonical_admission_payload(
            **dict(fields), ready_since=ready_candidate)

    def _assessment(
        self, blocker: str | None, running_by_host: Mapping[str, int], *,
        mission_id: str, engine_id: str, run_or_attempt_id=_MISSING,
        repository_identity=_MISSING, eligible_placements=_MISSING,
        repository_cap=_MISSING, engine_caps=_MISSING, host_caps=_MISSING,
        repository_occupancy=_MISSING, engine_occupancy=_MISSING,
        host_occupancy=_MISSING,
        persist: bool = True,
    ) -> AdmissionAssessment:
        return self._record_assessment(
            mission_id=mission_id, blocker=blocker,
            running_by_host=running_by_host,
            persist=persist,
            fields={
                "kind": "admission.assessment",
                "mission_id": mission_id,
                "run_or_attempt_id": run_or_attempt_id,
                "repository_identity": repository_identity,
                "requested_engine": engine_id,
                "eligible_placements": eligible_placements,
                "repository_cap": repository_cap,
                "engine_caps": engine_caps,
                "host_caps": host_caps,
                "repository_occupancy": repository_occupancy,
                "engine_occupancy": engine_occupancy,
                "host_occupancy": host_occupancy,
                "blocker_code": self._blocker_code(blocker),
                "policy_digest": self._policy_digest(),
                "chosen_placement": _MISSING,
            },
        )

    @staticmethod
    def _release_drain_blocker() -> str | None:
        """Hold new execution while a gated core release waits for running
        work, so the release goes live instead of waiting for its cap."""
        from .core_release import release_draining
        from .paths import state_root
        if release_draining(state_root()):
            return "queued: core release draining (running work finishes first)"
        return None

    def _admission_assessment(
        self, mission_id: str, payload: dict, engine_id: str,
        *, run_or_attempt_id=_MISSING, persist: bool = True,
    ) -> AdmissionAssessment:
        """Observe active missions once for admission and host placement.

        AR-2 (decision 01KXYXEY7X): same-repo missions run CONCURRENTLY up
        to a per-repo cap K — every run is in an isolated worktree pinned to
        its base commit, so collisions can only exist at merge time, where
        the exact-head gate + mechanical redelivery already detect and
        recover them. Path overlap still serializes two narrow classes:
        enforcement-layer prefixes (AR-9) and empty writable_paths
        ("anywhere"). Per-engine slots reflect that subscription windows,
        not CPU, are the scarce resource.
        """
        assessment = partial(self._assessment, persist=persist)
        capability = self.engine_capabilities().get(engine_id)
        if (engine_id not in self.engines
                or capability is None
                or capability["state"] in {"disabled", "unavailable"}):
            return assessment(
                f"queued: engine {engine_id} disabled or unavailable", {},
                mission_id=mission_id, engine_id=engine_id,
                run_or_attempt_id=run_or_attempt_id,
                eligible_placements=[],
            )
        health_reason = self.engine_health_reason(
            engine_id, capability=capability)
        if health_reason:
            return assessment(
                health_reason, {}, mission_id=mission_id, engine_id=engine_id,
                run_or_attempt_id=run_or_attempt_id,
                eligible_placements=[],
            )
        if self._capacity_store is not None:
            from .storage.admission_preview import assessment as native_assessment
            return native_assessment(self, assessment, mission_id=mission_id, payload=payload,
                                     engine_id=engine_id, run_or_attempt_id=run_or_attempt_id)
        return assessment(
            "queued: native capacity admission is not configured", {},
            mission_id=mission_id, engine_id=engine_id,
            run_or_attempt_id=run_or_attempt_id, eligible_placements=[],
        )

    def _admission_blocker(
        self, mission_id: str, payload: dict, engine_id: str,
    ) -> str | None:
        """Why this APPROVED mission cannot start right now, or None."""
        return self._admission_assessment(
            mission_id, payload, engine_id).blocker

    def _repository_approved_order(self, repository: dict | str) -> list[str]:
        """The sole queue order used by previews and dispatch: all same-repo
        APPROVED missions, blocker category notwithstanding."""
        from .storage.project_graph import ProjectGraph
        if isinstance(self.graph, ProjectGraph):
            from .storage.summary_reads import approved_nodes
            nodes = approved_nodes(self.graph)
        else:
            try:
                identities = self.graph.approved_mission_ids()
            except (AttributeError, TypeError):
                # Narrow adapters in tests and integrations predate queue reads.
                return []
            nodes = (self.graph.get(identity) for identity in identities)
        authority = self.repository_dispatch_identity(repository)
        ordered = []
        for node in nodes:
            if (node and self.repository_dispatch_identity(
                    node.payload.get("repository") or {}) == authority):
                ordered.append(node.id)
        return ordered

    def _admission_projection(self, mission_id: str, payload: dict,
                              row=None, *, provisional: bool = False) -> dict:
        if row and row.get("state") in {
                "DRAFT_READY", "MERGED", "FAILED", "CANCELLED"}:
            return {
                "status": "inactive", "kind": "terminal",
                "provisional": False, "position": None, "entered_at": None,
                "wait_age_seconds": 0, "reason": None, "holder_ref": None,
            }
        repository = payload.get("repository") or {}
        repo_root = str(repository.get("root") or "")
        engine = str(payload.get("engine") or "codex")
        blocker = (
            self._admission_assessment(mission_id, payload, engine,
                                       persist=self._assessment_store is None).blocker
            if not row or row.get("state") == "APPROVED" else None)
        order = self._repository_approved_order(repository)
        if mission_id not in order:
            order.append(mission_id)
            order.sort()
        position = order.index(mission_id) + 1
        ahead = order[position - 2] if position > 1 else None
        holder_id = None
        if blocker and "held by " in blocker:
            holder_id = blocker.rsplit("held by ", 1)[-1].strip()
        # Optimistic admission admits per-mission — position is still
        # reported, but only a real blocker queues you.
        reason = blocker
        kind = "immediate"
        if reason:
            kind = ("writable_path_lease" if "writable-path lease" in reason else
                    "engine_unavailable" if " disabled or unavailable" in reason else
                    "engine_unhealthy" if " unhealthy (" in reason else
                    "repo_capacity" if "repo concurrency cap" in reason else
                    "engine_capacity" if " at capacity" in reason else
                    "repository_queue")
        holder = None
        if holder_id:
            holder_node = self.graph.get(holder_id)
            holder = node_ref(holder_id, "Mission",
                              (holder_node.payload.get("goal") if holder_node else holder_id))
        elif ahead and kind != "engine_unhealthy":
            ahead_node = self.graph.get(ahead)
            holder = node_ref(ahead, "Mission",
                              (ahead_node.payload.get("goal") if ahead_node else ahead))
        queue_row = self.graph.queue_entry(mission_id)
        entered_at = queue_row["entered_at"] if queue_row else None
        return {"status": "queued" if reason else "immediate", "kind": kind,
                "provisional": bool(provisional), "position": position if reason else None,
                "entered_at": entered_at, "wait_age_seconds": wait_age_seconds(entered_at),
                "reason": reason, "holder_ref": holder}

    def _reserve_mission_launch(
        self, mission_id: str, workflow_version: int, *, owner: str,
    ) -> tuple[dict, bool]:
        """Persist the one run identity every local launcher must reuse."""
        if self._launch_reservations is not None:
            return self._launch_reservations.reserve(mission_id, workflow_version, owner=owner)
        self._refuse_without_native_store()
        return {
            "reservation_id": "compat", "owner": owner,
            "run_id": ulid().lower(),
        }, True

    def _resolve_mission_launch(
        self, reservation_id: str, run_id: str,
        *, expected_run_id: str | None = None,
    ) -> None:
        if self._launch_reservations is not None:
            return self._launch_reservations.resolve(reservation_id, run_id, expected_run_id=expected_run_id)
        self._refuse_without_native_store()

    def _claim_launch_slot(
        self, *, mission_id: str, owner: str, engine_id: str,
        execution_host: str, engine_cap: int, repository: dict | str,
        payload: dict,
    ) -> tuple[dict | None, str | None]:
        """Native admission claims capacity through its capacity store, so a
        durable controller refuses here; a bare controller grants a no-op
        compatibility claim as ``(claim, None)``."""
        paths = list(payload.get("writable_paths") or [])
        self._refuse_without_native_store()
        return {
            "claim_id": "compat", "mission_id": mission_id, "run_id": None,
            "owner": owner, "engine_id": engine_id,
            "execution_host": execution_host,
            "repository_identity": None,
            "writable_paths": paths, "created_at": utc_now(),
            "resolved_at": None, "released_at": None,
        }, None

    def _record_launch_claim(
        self, claim: Mapping[str, object], *,
        assessment_fingerprint=_MISSING, run_or_attempt_id=_MISSING,
    ):
        """Native admission records its claim evidence in the capacity store."""
        self._refuse_without_native_store()
        return None

    def _resolve_launch_claim(self, mission_id: str, run_id: str) -> None:
        self._refuse_without_native_store()

    def _release_launch_claim(self, mission_id: str) -> None:
        self._refuse_without_native_store()

    def _release_resolved_launch_claim(
        self, mission_id: str, run_id: str,
    ) -> None:
        """Release only the resolved claim bound to one cancelled run.

        The native run-stop transition already released the capacity claim;
        its launch reservation stays resolved to the run.
        """
