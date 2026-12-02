"""Typed owner policy registry: defaults in code, overrides on disk.

Every gate/limit/timeout that M2 will thread reads lives here as a
``Policy`` entry. Defaults are the judgment-set values from
``corpus/notes/policy-registry-plan.md``; runtime overrides persist under
the state root (``policy.json``) and hot-reload by mtime. Safety-floor
keys exist in the registry but refuse writes with a stable error.

Graph provenance is append-only: each successful ``set_value`` records an
Event of kind ``policy.changed``. No schema or node-type changes — reuse the
existing Event type.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import re
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from .ids import ulid, utc_now
from .paths import state_root
from .workflow_profiles import WORKFLOW_MODES

POLICY_FILENAME = "policy.json"
EVENT_KIND = "policy.changed"
STAGE_PREFIX = ".policy-stage-"
STAGE_SUFFIX = ".json"
_STAGING_TABLE = "policy_change_staging"
_GRAPH_UNSET = object()

logger = logging.getLogger(__name__)

# Stable error codes (match house style: dotted identifiers).
ERR_UNKNOWN_KEY = "policy.unknown_key"
ERR_SAFETY_FLOOR = "policy.safety_floor"
ERR_SAFETY_CEILING = "policy.safety_ceiling"
ERR_TYPE_MISMATCH = "policy.type_mismatch"
ERR_ENUM_VALUE = "policy.enum_value"
ERR_GLOBS_VALUE = "policy.globs_value"
ERR_TRANSACTION_FAILED = "policy.transaction_failed"
ERR_ENGINE_SLOTS_VALUE = "policy.engine_slots_value"

POLICY_TYPES = frozenset({"bool", "int", "float", "enum", "string", "globs"})

#: Per-engine slot count bounds inside an ``engine.slots`` serialized string —
#: matches the historical ``admission.engine_slots.<id>`` per-key bounds.
ENGINE_SLOTS_COUNT_BOUNDS = (0, 4)
_ENGINE_SLOTS_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")

#: Per-engine cap applied when the ``engine.slots`` registered default
#: itself fails to resolve to one consistent count (a packaging/registry
#: defect, never an owner override — those already fail closed through
#: ordinary validation). A configured engine still deserves *a* capacity,
#: not zero: named here so service.py's resolution path never embeds this
#: number as a literal of its own.
ENGINE_SLOTS_DEGRADED_FALLBACK = 1


def parse_engine_slots(value: str) -> dict[str, int]:
    """Parse and validate an ``engine.slots`` serialized string.

    Format: comma-separated ``engine=count`` pairs (the ``AGENTOS_ENGINE_
    SLOTS`` bootstrap format), for example ``"codex=1,claude=2"``. Raises
    ``PolicyError(ERR_ENGINE_SLOTS_VALUE)`` on any malformed pair, duplicate
    engine id, or out-of-bounds count. An empty (or whitespace-only) string
    is valid and parses to ``{}``.
    """
    if not isinstance(value, str):
        raise PolicyError(ERR_ENGINE_SLOTS_VALUE, "not a string")
    text = value.strip()
    if not text:
        return {}
    parsed: dict[str, int] = {}
    lo, hi = ENGINE_SLOTS_COUNT_BOUNDS
    for pair in text.split(","):
        pair = pair.strip()
        if not pair or "=" not in pair:
            raise PolicyError(ERR_ENGINE_SLOTS_VALUE, pair or "empty pair")
        engine_id, _, raw_count = pair.partition("=")
        engine_id = engine_id.strip().lower()
        raw_count = raw_count.strip()
        if not _ENGINE_SLOTS_ID_RE.match(engine_id):
            raise PolicyError(ERR_ENGINE_SLOTS_VALUE, f"bad engine id:{engine_id}")
        if engine_id in parsed:
            raise PolicyError(ERR_ENGINE_SLOTS_VALUE, f"duplicate engine:{engine_id}")
        try:
            count = int(raw_count)
        except ValueError:
            raise PolicyError(
                ERR_ENGINE_SLOTS_VALUE, f"bad count:{engine_id}={raw_count}"
            ) from None
        if not lo <= count <= hi:
            raise PolicyError(
                ERR_ENGINE_SLOTS_VALUE, f"out of bounds:{engine_id}={count}")
        parsed[engine_id] = count
    return parsed

# Conformance inventory for modules that define safety floors, approval and
# envelope enforcement, canonical repository identity, Agent API authority,
# review routing, review-binding engine mix, delivery-manifest comparison, or
# the release-gate registry.  This is deliberately not used to derive the
# runtime lane: workflow.guarded_paths remains a static policy value, while
# tests require every inventory entry to be covered by its defaults.
FLOOR_MODULES = (
    "agentos/planning_scope_narrowing.py",
    "agentos/brain_scope_narrowing.py",
    "agentos/browser_evidence.py",
    "agentos/browser_http.py",
    "agentos/browser_sessions.py",
    "agentos/brain_browser.py",
    "agentos/storage/browser_jobs.py",
    "agentos/oracle/images.py",
    "tools/release_browser_proof.py",
    "agentos/brain_landing.py",
    "agentos/storage/landing_jobs.py",
    "agentos/storage/cooccurrence_recovery.py",
    "agentos/brain_maintenance.py",
    "agentos/brain_maintenance_lineage.py",
    "agentos/brain_planning.py",
    "agentos/governance_catalog.py",
    "agentos/governance_contracts.py",
    "agentos/governance_authorization.py",
    "agentos/governance_audit.py",
    "agentos/governance_migration.py",
    "agentos/policy.py",
    "agentos/verification_preflight.py",
    "agentos/verification_readiness.py",
    "agentos/failure_cause.py",
    "agentos/overseer.py",
    "agentos/repositories.py",
    "agentos/principals.py",
    "agentos/routing.py",
    "agentos/routing_policy.json",
    "agentos/mission.py",
    "agentos/bundles.py",
    "agentos/manifest.py",
    "agentos/prepared_candidate.py",
    "agentos/remote_poll.py",
    "agentos/remote_recovery.py",
    "agentos/upstream_integration.py",
    "agentos/result_acceptance.py",
    "tools/test_gate.py",
    "tools/release_gate.py",
    "agentos/release_checks.py",
    "tests/gate_manifest.json",
)

# Conformance inventory for agent-instruction surfaces: files an agent (or a
# reviewer skimming a diff) treats as authoritative operating instructions
# rather than ordinary source. A mission that edits one of these can
# reprogram what future missions are told to do or believe is authorized,
# which is a different risk class from churn/defect history — the guard
# applies even to a file with a clean track record. Tool configuration
# (.mcp.json, .codex/) and commit/CI hooks (.githooks/, .github/workflows/)
# belong here too: they change which tools run and what runs on commit
# (owner ruling 2026-10-12, approval-laundering audit). Tests require every
# entry to be covered by workflow.guarded_paths' defaults.
AGENT_INSTRUCTION_PATHS = (
    ".claude/*",
    "AGENTS.md",
    "CLAUDE.md",
    "corpus/brain-doctrine*",
    ".mcp.json", ".codex/*", ".githooks/*", ".github/workflows/*",
)

# Multi-user identity work cannot opt out of review through the mutable fast
# lane list. The accepted identity plan requires this floor before admission.
GOVERNANCE_GUARDED_PATHS = ("agentos/governance*", "agentos/storage/governance*",
                            "tests/test_governance*", "agentos/policy.py", "agentos/service.py",
                            "agentos/workflow_profiles.py")


def governance_review_required(writable_paths):
    """Match both protected files and envelopes that can write their parents."""
    for raw in writable_paths:
        path = Path(str(raw)).as_posix().rstrip("/")
        if path == ".":
            return True
        for pattern in GOVERNANCE_GUARDED_PATHS:
            root = pattern.removesuffix("*")
            if (path == root or root.startswith(path + "/")
                    or pattern.endswith("*") and path.startswith(root)):
                return True
    return False


class PolicyError(ValueError):
    """Stable policy validation / mutation error.

    ``str(exc)`` is always a dotted code (optionally ``code:detail``);
    callers may branch on the prefix without parsing free prose.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}:{detail}" if detail else code)


@dataclass(frozen=True)
class Policy:
    """One configurable. Bounds are type-dependent:

    * bool / globs — ``None``
    * int / float — ``(min, max)`` inclusive
    * enum — ``frozenset`` of allowed string values
    """

    key: str
    type: str
    default: Any
    bounds: Any
    category: str
    description: str
    risk_note: str = ""
    requires_restart: bool = False
    safety_floor: bool = False


def _p(
    key: str,
    type: str,
    default: Any,
    bounds: Any,
    category: str,
    description: str,
    *,
    risk_note: str = "",
    requires_restart: bool = False,
    safety_floor: bool = False,
) -> Policy:
    return Policy(
        key=key, type=type, default=default, bounds=bounds,
        category=category, description=description, risk_note=risk_note,
        requires_restart=requires_restart, safety_floor=safety_floor,
    )


# Full inventory from corpus/notes/policy-registry-plan.md § "The configurables"
# plus the safety-floor entries declared in the Architecture section.
_ENTRIES: tuple[Policy, ...] = (
    # Accounting is always on; selection remains opt-in until evaluated.
    _p("context.selection_mode", "enum", "observe",
       frozenset({"observe", "selective"}), "scope",
       "Observe supplied context, or omit optional repository excerpts within "
       "the phase byte budget. Required instructions and evidence are preserved."),
    _p("context.optional_repository_documents", "globs", [], None, "scope",
       "Repository document paths explicitly classified as optional background. "
       "Empty preserves every excerpt. Planning currently supports README "
       "excerpts only; never classify applicable instructions as optional."),
    _p("context.planning_bytes", "int", 131072, (1024, 4194304), "scope",
       "Planning context byte budget. Required context may exceed it; the "
       "Context Bill reports the excess and recovery direction."),
    _p("context.execution_bytes", "int", 131072, (1024, 4194304), "scope",
       "Execution context byte budget for accounting. Approved mission "
       "requirements and execution instructions are never truncated."),
    _p("context.review_bytes", "int", 262144, (1024, 4194304), "scope",
       "Review context byte budget for accounting. Required review evidence "
       "is preserved; existing diff excerpt limits remain explicit."),
    # -- Throughput mode --------------------------------------------------
    _p("workflow.mode", "enum", "guarded",
       frozenset(WORKFLOW_MODES), "throughput",
       "Mission assurance mode. Fast keeps contained execution, "
       "append-only history, approval preflight, and delivery, but skips "
       "mission verification, review/re-review, and envelope amendments "
       "only when the Mission writable paths do not match "
       "workflow.guarded_paths. Matching paths still take the full guarded "
       "lane. High assurance always takes the guarded lane and also requires "
       "owner-controlled protected acceptance, scoped executor egress, a "
       "different-provider binding reviewer with no same-provider fallback, "
       "local contained execution, and manual merge. The continuous-deploy "
       "gate always runs regardless of mode; "
       "deployment uses focused checks and product smoke independently of "
       "this review policy. Missing required proof blocks with a named "
       "reason and never selects the full suite."),
    _p("workflow.guarded_paths", "globs",
       ["agentos/governance*", "agentos/storage/governance*", "tests/test_governance*",
        "agentos/planning_scope_narrowing.py", "agentos/brain_scope_narrowing.py",
        "agentos/browser_*.py", "agentos/brain_browser.py", "agentos/storage/browser_jobs.py", "agentos/oracle/images.py", "tools/release_browser_proof.py",
        "agentos/brain_maintenance.py", "agentos/brain_maintenance_lineage.py", "agentos/brain_planning.py",
        "agentos/brain_landing.py", "agentos/storage/landing_jobs.py",
        "agentos/storage/cooccurrence_recovery.py",
        "agentos/web/*", "agentos/service.py", "agentos/transitions.py",
        "agentos/workflow.py", "agentos/invariants.py", "agentos/graph.py",
        # The native graph store is the append-only writer (INV-008, INV-009).
        "agentos/storage/graph.py", "agentos/admission.py",
        "agentos/runner/*", "agentos/deploy.py", "agentos/server.py",
        "agentos/policy.py", "agentos/verification_preflight.py",
        "agentos/verification_readiness.py", "agentos/failure_cause.py",
        "agentos/spec_gate.py",
        # The planning gate's correction rules decide what an automatic
        # correction may change; a change to them needs independent review.
        "agentos/planning_consistency.py", "agentos/oracle/planner.py",
        "agentos/test_impact.py", "agentos/repository_index.py",
        "agentos/architecture_contract.py", "agentos/git_inspection.py",
        "agentos/overseer.py", "agentos/repositories.py",
        "agentos/principals.py", "agentos/routing.py",
        "agentos/routing_policy.json", "agentos/routing_ledger.py",
        "agentos/mission.py", "agentos/bundles.py", "agentos/manifest.py",
        "agentos/prepared_candidate.py", "agentos/remote_poll.py",
        "agentos/remote_recovery.py", "agentos/upstream_integration.py",
        "agentos/result_acceptance.py",
        "tools/test_gate.py", "tools/release_gate.py", "agentos/release_checks.py",
        "tools/slopcheck.py",
        "tests/gate_manifest.json",
        "agentos/storage/writer_fence.py",
        # The native merge records the INV-007 merge receipt.
        "agentos/storage/delivery_execution.py",
        ".claude/*", "AGENTS.md", "CLAUDE.md",
        "corpus/brain-doctrine*",
        ".mcp.json", ".codex/*", ".githooks/*", ".github/workflows/*"], None,
       "throughput",
       "Writable-path patterns that take the full guarded lane — "
       "verification and independent review — even while workflow.mode is "
       "fast. Owner decision 2026-07-30: fast-mode UI missions repeatedly "
       "shipped defects no test caught (one silently blanked creator "
       "drafts) and an enforcement merge carried a live race; the deploy "
       "gate runs tests but reads no code. The static defaults are runtime "
       "truth; conformance tests require them to cover both FLOOR_MODULES "
       "and PROTECTED_ADMISSION_PREFIXES. An empty list restores "
       "fast mode except for mandatory GOVERNANCE_GUARDED_PATHS. "
       "AGENT_INSTRUCTION_PATHS (.claude/*, AGENTS.md, "
       "CLAUDE.md, corpus/brain-doctrine*, .mcp.json, .codex/*, "
       ".githooks/*, .github/workflows/*) is also covered: these agent-"
       "instruction files are guarded "
       "for authority-reprogramming risk, not churn or defect history — a "
       "mission that edits what an agent is told to do can widen its own "
       "authority, so it always takes the full lane regardless of that "
       "file's track record. The two routing authority surfaces are "
       "guarded for the same reason: agentos/mission.py validates the "
       "Mission payload and holds the one-digest authority model, and "
       "agentos/routing_ledger.py holds the deterministic mission "
       "classifier whose class and precedence order decide how routing "
       "resolves. A fast-lane edit to either could widen what a Mission "
       "may claim or move it into a cheaper lane without any reader.",
       risk_note="engine_health.py remains unguarded because it is "
                 "observational; oracle/* remains unguarded because planner "
                 "output is owner-approved under a digest and the prompt "
                 "surface is high-churn and low-authority; cli.py remains "
                 "unguarded while its slot/environment authority moves into "
                 "the policy registry "
                 "under arch-fix S1 (01KZ2DKYC8W60TX41D5TT9HX4T); guard it "
                 "afterward if any load-bearing authority remains. "
                 ".claude/*, AGENTS.md, and CLAUDE.md are guarded here as "
                 "the same authority-reprogramming risk as FLOOR_MODULES; "
                 "whether they should also join AdmissionController."
                 "PROTECTED_ADMISSION_PREFIXES for full admission-time "
                 "serialization is an open question, recorded in "
                 "corpus/notes/2026-08-07-agent-instruction-guarded-paths.md, "
                 "not resolved here."),
    _p("autonomy.low_risk_spec_auto_approval", "bool", False, None,
       "throughput",
       "Automatically approve a newly opened Mission approval Decision only "
       "when its writable paths are unguarded, canonical preflight is clean, "
       "every declared verification module is registered and proven hermetic "
       "alongside git diff --check, the digest-bound base is the locally "
       "observed origin/main commit, risk is low, and no authority-envelope "
       "exception is requested. The policy is hot-reloaded and fails closed "
       "when any required observation is unavailable or ambiguous."),

    # -- Verification & gate -----------------------------------------------
    _p("gate.load_scaling", "bool", False, None, "verification",
       "Keep host-load scaling out of the canonical gate verdict.",
       safety_floor=True,
       risk_note="Host load is recorded diagnostically; it never changes "
                 "the fixed release SLO."),
    _p("fly_gate.pool_size", "int", 0, (0, 16), "verification",
       "Bounded pool of STOPPED Fly gate Machines kept in the gate app and "
       "reused across candidates. The gate starts a resting pool member with "
       "the candidate's exact image and command, lets it stop, and leaves it "
       "for the next cycle; a member that fails health is destroyed and the "
       "pool never exceeds this bound. 0 keeps create-and-destroy per shard.",
       risk_note="Pool members persist between cycles. The post-run census "
                 "still fails the gate while any gate Machine is running."),
    _p("fly_gate.sweep_stale_hours", "int", 24, (1, 720), "verification",
       "Age after which a STOPPED gate Machine outside the pool bound is "
       "destroyed by the bounded post-run sweep (at most 16 per run). Each "
       "destroyed id is recorded in the gate's census evidence."),
    _p("verify.scope", "enum", "full", frozenset({"full", "relevant"}),
       "verification",
       "Verification scope: full suite, or only tests relevant to the diff."),
    _p("verify.base_failure_diffing", "bool", True, None, "verification",
       "Classify pre-existing base-branch failures as infrastructure, not mission."),
    _p("verify.rlimit_address_bytes", "int", 4_398_046_511_104,
       (1_099_511_627_776, 70_368_744_177_664), "verification",
       "Address-space ceiling for each contained verification process tree. "
       "The 1 TiB floor preserves macOS's large shared-cache address map; "
       "mapped allocations above that floor remain kernel-bounded.",
       risk_note="Lower values can reject memory-intensive compilers or test "
                 "runtimes because the requested address space is unavailable."),
    _p("verify.rlimit_nproc", "int", 1024, (64, 4096), "verification",
       "Per-user process ceiling inherited by contained verification. The "
       "64-process floor preserves ordinary compiler and test-runner fan-out.",
       risk_note="RLIMIT_NPROC is per real user, so a low ceiling also accounts "
                 "for the owner's other processes on the verification host."),

    # -- Admission & concurrency -------------------------------------------
    _p("admission.max_concurrent_per_repo", "int", 3, (1, 32), "admission",
       "Optimistic concurrency cap K for same-repo missions."),
    _p("admission.review_capacity", "int", 0, (0, 500), "admission",
       "Most open BLOCKED and NEEDS-YOU decision cards before a new approved "
       "Build that will need review waits in the queue. 0 is off. Builds that "
       "merge automatically, and Builds a queued Idea waits on, still launch."),
    _p("engine.slots", "string",
       "claude=2,codex=2,grok=1,kimi=1,opencode=1,muse=1",
       None, "admission",
       "Concurrent RUNNING cap per engine; subscription-window headroom, "
       "not CPU, is the scarce resource. Serialized engine=count pairs "
       "(the AGENTOS_ENGINE_SLOTS bootstrap format) — a configured engine "
       "absent from this string uses the registry-defined fallback."),
    _p("background.write_budget_mb_per_minute", "int", 300, (10, 5000), "admission",
       "Most a background job (an infra-watchdog snapshot, a report export) "
       "may write per minute in one process before its next unit is skipped "
       "with background.write_budget_exceeded (Linux; the core)."),
    _p("driver.poll_seconds", "float", 5.0, (0.5, 300.0), "admission",
       "Server Driver poll interval for RUNNING / DRAFT_READY missions."),
    _p("driver.pipeline_concurrency", "int", 1, (1, 4), "admission",
       "How many RUNNING Builds the server Driver advances at once. One "
       "advance can run a Build's whole post-run work (collection, "
       "verification, review, delivery gate) for 20 to 40 minutes; at 1 a "
       "finished run waits behind every Build ahead of it. Merge gates stay "
       "one at a time through the candidate-gate lock.",
       risk_note="Above 1, Builds' verification, review and delivery run at "
                 "the same time in the worker: more database connections and "
                 "Git activity on the core's checkout, and a second merge gate "
                 "waits up to five minutes for the first."),
    _p("brain.driver_interval_seconds", "float", 45.0, (5.0, 600.0), "admission",
       "Operator Brain driver tick interval when AGENTOS_BRAIN is on."),
    _p("fly_exec.enabled", "bool", False, None, "admission",
       "Allow new mission placement on hosts.json hosts of kind fly (one Fly "
       "app per engine, started on demand and stopped when idle). Off until "
       "the owner's credential revocation tests pass; while off, a fly host "
       "refuses placement with fly_exec.disabled and work runs elsewhere.",
       risk_note="Turning this on lets Linux-clean missions run on Fly "
                 "Machines that hold an engine login on their own volume."),
    _p("fly_exec.daily_machine_minutes", "int", 120, (0, 8640), "admission",
       "Ceiling on Fly execution Machine-minutes per UTC day, summed over "
       "every fly host. At the ceiling, new Fly placement is refused with "
       "fly_exec.cost_ceiling and work runs elsewhere; running work is not "
       "stopped. 0 refuses all new Fly placement."),

    # -- Scope enforcement -------------------------------------------------
    _p("claude.tool_interrupt_mode", "enum", "off",
       frozenset({"off", "shadow", "enforce"}), "scope",
       "Local Claude mission tool approvals: off preserves ordinary execution, "
       "shadow records calls without holding them, enforce requires durable approval."),
    _p("codex.tool_interrupt_mode", "enum", "off",
       frozenset({"off", "shadow", "enforce"}), "scope",
       "Codex tool approval mode: off preserves ordinary execution, "
       "shadow records calls without holding them, enforce requires durable approval."),
    _p("scope.tool_pollution_ignore", "globs",
       ["uv.lock", ".DS_Store", "*.lock"], None, "scope",
       "Closed built-in list of known tool-pollution artifacts.",
       safety_floor=True,
       risk_note="Arbitrary ignore globs can defeat writable-path containment."),
    _p("scope.writable_path_enforcement", "bool", True, None, "scope",
       "Enforce mission writable_paths bounds at the harness.",
       safety_floor=True,
       risk_note="Turning off removes scope containment for executors."),
    _p("scope.executor_egress", "enum", "open", frozenset({"open", "scoped"}),
       "scope",
       "Executor egress cell. 'scoped' runs every write-sandboxed engine, and "
       "codex, behind a loopback-only Seatbelt profile with a per-run "
       "allow-list proxy that admits only the engine's own API hosts and the "
       "mission's declared destinations; egress.json and egress.log in the "
       "run directory record the allow-list and every CONNECT decision. "
       "'open' keeps each engine's own network posture.",
       risk_note="A wrong engine host list strands runs at their first API "
                 "call. Engine canaries launch under the same cell, so flip "
                 "this and read the canaries before missions run."),

    # -- Review ------------------------------------------------------------
    _p("review.cross_vendor_required", "bool", True, None, "review",
       "Require independent-vendor review; same-vendor only through the "
       "recorded last-resort path.",
       safety_floor=True,
       risk_note="Ordinary settings cannot waive independent review."),
    _p("checkpoint.mid_run_reviews", "bool", False, None, "review",
       "Raise mid-run judgment checkpoint Decisions at size thresholds. "
       "Off by default: advisory noise that never changed an outcome."),
    _p("review.effort_tier", "enum", "medium",
       frozenset({"low", "medium", "high"}), "review",
       "Default review effort tier when the mission does not set one."),
    _p("review.verdict_mode", "enum", "scorer_derived",
       frozenset({"scorer_derived", "model_authored"}), "review",
       "How the binding verdict is produced. scorer_derived (the reviewed "
       "design): the reviewer writes analysis and the configured logprob "
       "scorer derives approve/block mechanically; an absent scorer blocks "
       "every review. model_authored (owner override, 2026-08-24): the "
       "reviewer's own structured verdict binds, no scorer required — "
       "Anthropic's API exposes no logprobs, so a Claude-only review setup "
       "cannot use the scorer path.",
       risk_note="model_authored returns verdict authority to the reviewing "
                 "model, the surface the scorer cutover was built to remove."),
    _p("review.preferred_engine", "enum", "auto",
       frozenset({"auto", "claude", "codex"}), "review",
       "Reviewer tried first when the mission does not request one. auto "
       "keeps configured cross-vendor ordering; a named engine goes first "
       "with the others behind it as recorded infrastructure fallbacks."),
    _p("review.mechanical_criteria", "bool", False, None, "review",
       "Let the trusted executor confirm a success criterion the approved "
       "mission marks mechanical, when its exact fixed unittest check, "
       "unchanged by the candidate, passed on the reviewed candidate with a "
       "valid receipt. The reviewer is then not asked to restate it. Every "
       "other criterion, the rubric scores, and the reviewer's findings still "
       "decide the verdict. Off: the comparison is recorded beside each "
       "review and changes nothing.",
       risk_note="A passing test proves only what it checks. Mark a criterion "
                 "mechanical only when the named test is the whole claim."),

    # -- Delivery & GitHub -------------------------------------------------
    _p("deploy.target", "enum", "jammy", frozenset({"jammy", "fly-core"}),
       "delivery",
       "Where the gate host's continuous-deploy driver releases a gated "
       "candidate. jammy activates it in the local deployment checkout and "
       "restarts serve there. fly-core builds the exact gated candidate's "
       "image, moves the one existing agentos-core Machine to that immutable "
       "digest with immediate deployment, records it only after tailnet "
       "readiness, and restores the previous image when readiness fails; "
       "the gate host's own serve is never stopped, restarted, or healed.",
       risk_note="Changing the target moves where new commits go live; the "
                 "other target keeps serving its last deployed commit."),
    _p("deploy.nightly_full_gate_utc_hour", "int", 9, (-1, 23), "delivery",
       "UTC hour at which the core runs the full test gate on the tip of "
       "main once per day (agentos/nightly_gate.py). The verdict lands under "
       "verification-evidence/deploy/diagnostics and is never release proof; "
       "a red gate raises one attention card per commit with the failing "
       "modules. The run is skipped for the day when the tip already has a "
       "diagnostics verdict or when fly_exec.daily_machine_minutes could not "
       "cover it. -1 disables the job."),
    _p("deploy.core_auto_release", "bool", False, None, "delivery",
       "Let the hosted core's own deploy driver release origin/main to the "
       "agentos-core Machine: the same focused gate as a merge, a remote "
       "image build of the gated commit, and a release watcher Machine in "
       "the gate app that updates the core, observes Fly's readiness check "
       "and restores the previous image on failure (agentos/core_release.py). "
       "Off, the core's deploy tick only reports that it is disabled.",
       risk_note="On, every green commit on main restarts the core within "
                 "minutes of landing; a rolled-back candidate parks until a "
                 "new commit lands."),
    _p("deploy.core_auto_release_min_interval_seconds", "int", 1800, (0, 86400), "delivery",
       "Seconds after the hosted core's last self-release before its deploy "
       "tick releases a newer origin/main commit. A merge that lands inside "
       "the window joins the next release, so a batch of merges restarts the "
       "core once; meanwhile the tick reports deferred/release_interval. "
       "0 releases every green commit at once.",
       risk_note="A fix on main waits up to the window before it is live."),
    _p("deploy.core_release_drain_after_seconds", "int", 3600, (0, 86400), "delivery",
       "Seconds a gated core release may wait for running work before the "
       "Brain holds new planning, approvals and repair launches until the "
       "release is live. 0 disables the drain.",
       risk_note="New work waits while existing work finishes and the core "
                 "release goes live; a stalled release can extend this wait."),
    _p("deploy.core_release_worker_images", "bool", False, None, "delivery",
       "Let the core's self-release rebuild the Fly worker image from the "
       "candidate when the pinned worker images are out of date, smoke it, "
       "and move each idle worker host to it, one canary host first "
       "(agentos/worker_release.py). Off, such a candidate parks with "
       "'worker image refused' until an operator rebuilds the workers.",
       risk_note="On, a release updates the agentos-exec-* Machines' images and "
                 "hosts.json; a busy host keeps its image and the release waits, "
                 "bounded."),
    _p("github.quota_deferrals", "bool", True, None, "delivery",
       "Pause GitHub work when the secondary rate limit is engaged. The "
       "watchdog opens one Resume once / Keep paused Decision after the "
       "recorded capacity window; it never replays the action automatically."),
    _p("autonomy.ceremony_auto_answers", "bool", True, None, "delivery",
       "Answer the three purely ceremonial decision kinds automatically "
       "during recurring housekeeping when their mechanical condition "
       "verifiably holds: merged_head_mismatch (supersede, once the "
       "mission's own recorded pull request is observed MERGED on GitHub), "
       "delivery_recovery (resume, once that pull request is observed "
       "MERGED or mergeable with no conflict — the block reason is gone), "
       "and auto_merge_blocked (acknowledge — it is informational). Every "
       "auto-answer records a normal durable Answer with actor "
       "\"agentos-policy\" through the same answer path an operator uses, "
       "so the audit trail is identical to an operator answer. No other "
       "decision kind is ever auto-answered; a failed GitHub observation "
       "skips until the next sweep."),
    _p("github.automerge", "bool", True, None, "delivery",
       "Allow automatic merges when a recorded repo-scoped grant also covers "
       "the repository. Explicit operator merges remain available when off.",
       risk_note="With a matching delegation, turning this on may merge an "
       "already-delivered eligible PR on the next Driver pass."),
    _p("github.automerge_rearm_limit", "int", 3, (0, 10), "delivery",
       "How many times a grant-authorized automatic merge that a red "
       "composition gate blocked may re-arm when main moves to a base it "
       "was not tried on (owner ruling 2026-10-12). Each re-arm is one "
       "more gate-checked attempt under the same grant; 0 keeps the "
       "one-shot rule. A red lane that names a module the candidate's own "
       "files impact never re-arms.",
       risk_note="Each re-arm runs the full prospective gate again and, "
       "when green, merges without an owner touch."),
    _p("github.automerge_rearm_delay_seconds", "int", 900, (60, 7200), "delivery",
       "Seconds after an operational gate failure (never a red test) blocked "
       "a grant-authorized automatic merge before it re-arms without waiting "
       "for main to move, counted against github.automerge_rearm_limit."),
    _p("cards.reraise_blocked", "bool", False, None, "delivery",
       "Re-raise a blocked decision card for the same PR. Off by default to "
       "kill inbox spam; auto-withdraw on PR/mission close remains."),
    _p("delivery.supersession_closes_pr", "bool", True, None, "delivery",
       "Close the superseded PR when a revised-spec supersession lands."),
    _p("notify.digest_max_count", "int", 5, (1, 100), "delivery",
       "Flush a routine notification digest after this many pending events."),
    _p("notify.digest_max_age_seconds", "int", 600, (0, 86400), "delivery",
       "Flush a routine notification digest after this many seconds."),
    _p("notify.quiet_hours", "string", "", None, "delivery",
       "Quiet window in HH:MM-HH:MM (24-hour time); empty disables it. "
       "Defers NEEDS-YOU pushes and routine digests until the window ends."),
    _p("notify.quiet_hours_timezone", "string", "UTC", None, "delivery",
       "Zoneinfo timezone for notification quiet hours, such as America/New_York."),
    _p("notify.needs_you_hold_down_seconds", "int", 180, (120, 300), "delivery",
       "Hold-down before a NEEDS-YOU Decision push fires. At fire time the "
       "Decision is re-checked for an answers edge; answered decisions never "
       "push. BLOCKED recovery decisions use a zero hold-down."),
    _p("notify.safe_notification_actions", "bool", False, None, "delivery",
       "Include choice-specific POST /act/<nonce> capability URLs on eligible "
       "recovery Decision notifications (APNs capability metadata), so a safe defer/keep-paused/read-only-resume choice can be "
       "answered from the notification without opening the app. Off by "
       "default: no capability is minted or accepted while disabled."),

    # -- Surfaces ----------------------------------------------------------
    _p("jobs.history_retention_days", "int", 7, (1, 365), "surfaces",
       "Planning panel history retention before prune/collapse."),
    _p("queue.auto_groom", "bool", True, None, "surfaces",
       "Automatically retire actionable queued Ideas whose lifecycle matcher "
       "finds complete merge-Receipt evidence during Driver housekeeping."),
    _p("planning.dependency_breaker", "bool", True, None, "surfaces",
       "Stop the Brain launching new planning on an engine whose last three "
       "planning jobs all failed for transient reasons within 30 minutes "
       "(agentos/planning_breaker.py). The transient sweep retries one job "
       "per sweep as the probe, and the next success closes the breaker. "
       "It only withholds launches."),
    _p("planning.brand_design_parked", "bool", True, None, "surfaces",
       "Park every plan about brand or visual design. Owner ruling (Brian, "
       "2026-10-31, restated 2026-11-04): no brand or design work until he "
       "says so. Readiness blocks such a plan with the ruling as its remedy "
       "(agentos/spec_gate.py:_brand_design_parked). Only the owner turns "
       "this off."),
    _p("planning.auto_retry_attempts", "int", 1, (0, 2), "surfaces",
       "Automatic retries a planning job may take, per job, without owner "
       "action. Only typed INFRA-SHAPED failures (transport timeout/5xx/"
       "stream-truncation classes) and, at most once per job, "
       "oracle.empty_proposal qualify; the empty-proposal retry escalates "
       "reasoning effort one step. Content errors (validation problems on a "
       "real proposal, e.g. oracle.proposal_incomplete) never auto-retry, "
       "and the engine never changes — the owner chose the engine mix at "
       "submission. Owner-tightening reconciliation: commit 5416524 removed "
       "brain autonomy over POST-APPROVAL mission retries; a planning retry "
       "is pre-approval, pre-spend, and still terminates at the owner's "
       "digest gate, and this key keeps the retry dial in the owner's hand. "
       "Zero disables auto-retry entirely."),
    _p("routing.exploration_interval", "int", 5, (0, 1000), "surfaces",
       "Route every Nth low-risk, non-owner-directed auto-routing decision "
       "in a mission class to a deterministic cold-start engine: the "
       "eligible engine with the fewest class Missions among engines still "
       "below the five-merged-Mission ledger qualification threshold, tie-"
       "broken by engine id. The decision number and engine sample counts "
       "are rebuilt from current-epoch Mission graph records on every "
       "decision — never a mutable counter. Runs ahead of the qualified-"
       "ledger rule so an under-sampled engine can earn the merge evidence "
       "the ledger later ranks on; owner-directed and high-risk routing are "
       "never affected. Zero disables exploration entirely."),
    _p("routing.reroute_decision_after_seconds", "int", 1800,
       (0, 86400), "surfaces",
       "After an approved Mission has remained blocked by its selected "
       "engine's health for this many seconds, offer the owner the next "
       "currently eligible execution engine or the choice to keep waiting. "
       "Agent OS never changes engines without that answer; zero disables "
       "the offer."),
    _p("routing.paid_route_switch_limit_usd", "float", 0.0,
       (0.0, sys.float_info.max), "surfaces",
       "Maximum additional spending in USD allowed for a paid route switch. "
       "0 means never; the default remains 0 until explicitly changed."),
    _p("missions.page_default", "int", 50, (1, 500), "surfaces",
       "Default page size for the public mission collection."),
    _p("missions.page_max", "int", 100, (1, 1000), "surfaces",
       "Maximum page size a mission-collection request may request."),
    _p("graph.window_default", "int", 1500, (1, 100000), "surfaces",
       "Default node window for graph listing endpoints."),
    _p("graph.window_max", "int", 4000, (1, 100000), "surfaces",
       "Maximum node window for graph listing endpoints."),

    # -- Storage budgets ---------------------------------------------------
    # One statement budget served every caller until 2026-09-16: under a
    # full deploy gate, planning and reply jobs died on the 5 s bound and
    # delivery ticks cancelled. Each transaction now names its caller class.
    _p("database.budget.interactive_statement_ms", "int", 5000, (100, 5000),
       "storage",
       "Statement timeout for the interactive class: routes, ticks and "
       "projections, and the default for every native transaction. The "
       "lock timeout stays 500 ms below it so contention surfaces as a "
       "lock wait, never as a cancelled query."),
    _p("database.budget.job_statement_ms", "int", 30000, (1000, 300000),
       "storage",
       "Statement timeout for the job class: planning jobs and Brain turns, "
       "which may wait for the workspace commit-order lock."),
    _p("database.budget.job_lock_ms", "int", 20000, (500, 300000), "storage",
       "Lock timeout for the job class. It is clamped to 500 ms below the "
       "job statement timeout at runtime."),
    _p("database.budget.commit_order_lock_ms", "int", 15000, (1000, 60000),
       "storage",
       "How long any writer may wait for the workspace commit-order lock "
       "(the journal_heads row) before failing, when that is longer than "
       "its class lock timeout. Only the wait for that one row is widened; "
       "the rest of the transaction keeps its class budget. Postgres logged "
       "33,830 waits and 276 over 3 s for this row between 2026-09-13 and "
       "2026-10-07; at the interactive 4.5 s bound each became a failed "
       "request, planning turn, or gate instead of a short wait."),
    _p("database.budget.report_statement_ms", "int", 60000, (1000, 600000),
       "storage",
       "Statement timeout for the report class: harvests and scoreboards. "
       "Report transactions are snapshot reads only; a writer cannot use "
       "this budget."),
    _p("storage.integrity_background_refresh", "bool", True, None, "storage",
       "Let the serve process run the background integrity observation "
       "(hourly full hash walk of every node and edge in the workspace, then "
       "incremental folds) for advisory product reads. The retained resume "
       "state of a 155k-node workspace held gigabytes in the hosted core's "
       "serve process (2026-10-13 outage). Off: product reads report the "
       "observation as unavailable and no walk runs."),
    _p("scoreboard.background_refresh", "bool", True, None, "storage",
       "Let the serve process compute the scoreboard report in a background "
       "thread (warmed at start, refreshed after a stale read). The report "
       "walks every mission bundle of the project; on the hosted core the "
       "btmerr/agent-os-v1 walk grew the serve process past 9 GB and starved "
       "every HTTP thread of the GIL (2026-10-13 outage). Off: the scoreboard "
       "route answers 503 scoreboard_pending with observation state "
       "'disabled' and no background walk runs."),
    _p("database.cost.calls_per_hour", "int", 2_000_000, (10_000, 1_000_000_000),
       "storage",
       "Daily database cost check: raise one owner card when the database "
       "runs more statements per hour than this (pg_stat_statements, per-hour "
       "rate since the previous daily check). 2026-10-08 ran about 4.0 M per "
       "hour; the database-cost sweep targets well under 2 M."),
    _p("database.cost.exec_seconds_per_hour", "int", 300, (1, 360_000),
       "storage",
       "Daily database cost check: raise one owner card when statement "
       "execution time exceeds this many seconds per hour. 2026-10-08 used "
       "about 540 s per hour (journal_heads lock waits, whole-graph report "
       "exports, per-node reads in loops)."),
    _p("database.cost.top_statement_share_percent", "int", 20, (1, 100),
       "storage",
       "Daily database cost check: raise one owner card when one statement "
       "uses more than this percent of all execution time, and at least 30 s "
       "per hour. 2026-10-08: the journal_heads commit-order lock took 26%."),
    _p("storage.heap_exit_mb", "int", 0, (0, 65536), "storage",
       "Resident-set ceiling for the serve and worker processes. Above it the "
       "process writes its heap report and exits with status 3 so the core "
       "supervisor respawns it, instead of taking the whole Machine down "
       "(the hosted core reached 41 MB free twice on 2026-10-13). 0 disables "
       "the ceiling; the hosted core sets 6144."),
    _p("storage.heap_report_threshold_mb", "int", 1500, (256, 65536),
       "storage",
       "Resident memory, in MB, above which a serve, worker, or brain "
       "process writes one heap report (tracemalloc top 30 allocation sites "
       "plus the sizes of its known caches) to logs/heap-report.json and "
       "records a process.heap_report Event, at most once per 30 minutes. "
       "Two serve freezes (2026-10-06/07) sat in a full garbage collection "
       "over a multi-GB heap while every HTTP thread waited for the GIL."),
    _p("checkpoint.upload_after_export", "bool", False, None, "storage",
       "Follow each sealed recovery checkpoint export with a client-side "
       "encrypted upload to the S3-compatible destination postgres.json "
       "names under checkpoint_upload (owner decision 2026-09-30: Backblaze "
       "B2, bucket-scoped keys in offline escrow, 30-minute RPO). Off by "
       "default: no destination exists until the owner escrows the keys.",
       risk_note="A failed upload does not undo the local export; the "
                 "receipt in checkpoint-upload.json shows protection age."),

    # -- Brain -------------------------------------------------------------
    _p("brain.autonomy", "enum", "ask_all",
       frozenset({"ask_all", "light_auto", "standard_auto"}), "brain",
       "Operator Brain presentation preference. Authorization is exclusively "
       "derived from the durable repository/action-class trust ledger; this "
       "legacy-facing preference grants no action authority."),
    _p("brain.trust.required_ratifications", "int", 3, (1, 100), "brain",
       "Consecutive successful, explicit ratifications required before one "
       "eligible repository/action class may use do-and-report mode."),
    _p("brain.trust.auto_ratify_window_seconds", "int", 0,
       (0, 2_592_000), "brain",
       "Window bound to each newly completed eligible do-and-report action. "
       "Zero disables policy-attributed automatic ratification."),
    _p("brain.autopilot_adopts_machine_queued", "bool", False, None, "brain",
       "When the owner next enables the repository autopilot, ask for the "
       "wider grant (scope repository_all_queued): every Idea queued in the "
       "repository, including Ideas queued by agents, coordinators and "
       "earlier Brain runs on the owner's behalf. The card names this; an "
       "already answered card keeps its own scope. Off: autopilot adopts only "
       "Ideas whose family root the grant's owner wrote (owner ruling "
       "2026-10-13, after the Fly core cutover left an agent-queued backlog)."),
    _p("brain.autopilot_includes_protected_paths", "bool", False, None, "brain",
       "When the owner next enables the repository autopilot, ask for a grant "
       "that also covers work on Agent OS's own protected files (the "
       "enforcement floor): the Brain may plan, answer, correct, retry and "
       "approve it, and the guarded lane still verifies and independently "
       "reviews it. The card names this; an already answered card keeps its "
       "own scope (owner ruling 2026-11-04: trust the Brain)."),
    _p("brain.decision_mode", "enum", "autonomous",
       frozenset({"autonomous", "supervised", "manual"}), "brain",
       "How much the Operator Brain decides without asking you. Autonomous: "
       "it approves, plans, retries, corrects, cancels replaced Builds and "
       "lands its goal's Builds (the merge gate still decides every merge), "
       "and findings and notices it follows up are recorded instead of paged. "
       "Supervised: it lands, retries delivery and corrects gate-blocked "
       "Builds only after you answer a card. Manual: every action asks. The "
       "next /autopilot card records the mode, and only your answer widens "
       "what the Brain may do; this setting can only narrow an answered card "
       "(owner direction 2026-11-05)."),
    _p("brain.always_ask", "globs", [], None, "brain",
       "Categories that ask you whatever the decision mode: any of "
       "approvals, planning, retries, corrections, cancels, landing. Empty "
       "asks only for what the mode and the answered grant exclude."),
    _p("brain.enabled", "bool", False, None, "brain",
       "Run the Brain team. It is opt-in and changes apply without restarting "
       "Agent OS."),
    _p("brain.mode", "enum", "interactive",
       frozenset({"interactive", "monitor"}), "brain",
       "Interactive responds only to owner turns; monitor also watches system changes."),
    _p("brain.transport", "enum", "claude",
       frozenset({"codex", "claude", "grok", "kimi", "opencode", "muse"}),
       "brain", "Provider used for new Brain turns. The default is the "
       "subscription Claude CLI (owner vendor order, 2026-10-07)."),
    _p("brain.transport_pinned", "bool", False, None, "brain",
       "Pin the Brain driver to brain.transport; automatic failover to a "
       "healthy alternate transport is disabled. The attention surface "
       "still raises on repeated non-reasoning turn failures either way."),
    _p("brain.model", "string", "", None, "brain",
       "Optional provider model identifier. Blank uses the transport default."),
    _p("brain.conversation_model", "string", "claude-fable-5-1", None, "brain",
       "Model for Assistant turns; the default is the Brain conversation "
       "voice on the Claude transport. Blank falls back to brain.model, "
       "then the transport default."),
    _p("brain.monitor_model", "string", "claude-opus-5-5", None, "brain",
       "Model for Operator turns, including interactive follow-ups and "
       "autonomous monitoring. Blank falls back to brain.model, then the "
       "transport default."),
    _p("brain.effort", "enum", "medium",
       frozenset({"low", "medium", "high"}), "brain",
       "Reasoning effort used for new Brain turns."),

    # -- Protected paths ---------------------------------------------------
    _p("protected_paths.enforced", "bool", True, None, "protected_paths",
       "Treat enforcement-layer path edits as high-risk / protected.",
       safety_floor=True,
       risk_note="Direct enforcement-file edits may skip cross-review when off."),

    # -- Deslop emitter (deslop plan L3) ------------------------------------
    _p("deslop.emit_enabled", "bool", False, None, "deslop",
       "Run the bounded recurring deslop-idea emitter (agentos/deslop.py) "
       "on the existing housekeeping cadence. Off by default; the owner "
       "turns it on deliberately."),
    _p("deslop.max_open_ideas", "int", 3, (0, 25), "deslop",
       "Rate limit: the emitter never leaves more than this many "
       "currently-queued deslop-tagged Ideas outstanding at once."),

    # -- Safety floor (registry present, never writable) -------------------
    _p("safety.kernel_sandbox", "bool", True, None, "safety",
       "Kernel sandbox / write containment for executor runs.",
       safety_floor=True,
       risk_note="Product identity — not a preference. Not toggleable."),
    _p("safety.digest_bound_approval", "bool", True, None, "safety",
       "One-digest approval binds mission content and base commit.",
       safety_floor=True,
       risk_note="Product identity — not a preference. Not toggleable."),
    _p("approval.card_ttl_hours", "int", 72, (1, 720), "safety",
       "Hours an approval card and the answer it records stay valid. Every "
       "card that authorizes an action (mission approval, merge, Brain "
       "ratification and delegation) carries the digest of that exact "
       "action, this expiry, and the policy version it was issued under; "
       "the action is refused with a named reason (approval.expired, "
       "approval.digest_mismatch, approval.policy_moved, "
       "approval.authority_revoked) when any of them no longer holds at "
       "the moment it runs.",
       risk_note="A longer window keeps stale decisions executable."),
    _p("safety.append_only_graph", "bool", True, None, "safety",
       "Artifact graph is append-only; corrections supersede.",
       safety_floor=True,
       risk_note="Product identity — not a preference. Not toggleable."),
    _p("safety.csrf_auth", "bool", True, None, "safety",
       "CSRF double-submit and session auth on mutating web routes.",
       safety_floor=True,
       risk_note="Product identity — not a preference. Not toggleable."),
    _p("safety.agent_token", "bool", True, None, "safety",
       "Bearer agent token required for the agent API surface.",
       safety_floor=True,
       risk_note="Product identity — not a preference. Not toggleable."),
)

from .limit_policy import entries as _limit_entries

_ENTRIES += _limit_entries(_p)
REGISTRY: dict[str, Policy] = {entry.key: entry for entry in _ENTRIES}
POSTURE_KEYS = (
    "workflow.mode",
    "github.automerge",
)


def registry() -> Mapping[str, Policy]:
    """Read-only view of every declared policy entry."""
    return REGISTRY


def policy_path(root: Path | None = None) -> Path:
    """Absolute path of the override store under the (optional) state root."""
    base = root if root is not None else state_root()
    return Path(base) / POLICY_FILENAME


def posture_values(root: Path | None = None) -> dict[str, dict[str, Any]]:
    """Return registry defaults and disk-backed effective posture values.

    This intentionally constructs only ``PolicyStore`` so posture checks do
    not need to import the serve stack.
    """
    store = PolicyStore(policy_path(root))
    overrides = store.overrides()
    return {
        key: {
            "default": REGISTRY[key].default,
            "override": overrides.get(key),
            "effective": store.get_raw(key),
        }
        for key in POSTURE_KEYS
    }


def _require(key: str) -> Policy:
    entry = REGISTRY.get(key)
    if entry is None:
        raise PolicyError(ERR_UNKNOWN_KEY, key)
    return entry


def _clamp_numeric(value: float | int, bounds: tuple) -> float | int:
    lo, hi = bounds
    if value < lo:
        return lo
    if value > hi:
        return hi
    return value


def _coerce(entry: Policy, value: Any) -> Any:
    """Coerce and clamp a raw value to the entry's type/bounds."""
    if entry.type == "bool":
        if isinstance(value, bool):
            return value
        raise PolicyError(ERR_TYPE_MISMATCH, entry.key)
    if entry.type == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            # bool is a subclass of int — reject it; floats must be explicit ints.
            if (isinstance(value, float) and math.isfinite(value)
                    and value == int(value)):
                value = int(value)
            else:
                raise PolicyError(ERR_TYPE_MISMATCH, entry.key)
        if entry.bounds is not None:
            return int(_clamp_numeric(value, entry.bounds))
        return value
    if entry.type == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PolicyError(ERR_TYPE_MISMATCH, entry.key)
        number = float(value)
        if not math.isfinite(number):
            raise PolicyError(ERR_TYPE_MISMATCH, entry.key)
        if entry.key == "routing.paid_route_switch_limit_usd" and number < 0:
            raise PolicyError(ERR_TYPE_MISMATCH, entry.key)
        if entry.bounds is not None:
            number = float(_clamp_numeric(number, entry.bounds))
        return number
    if entry.type == "enum":
        if not isinstance(value, str):
            raise PolicyError(ERR_TYPE_MISMATCH, entry.key)
        allowed = entry.bounds
        if allowed is not None and value not in allowed:
            raise PolicyError(ERR_ENUM_VALUE, f"{entry.key}:{value}")
        return value
    if entry.type == "string":
        if not isinstance(value, str):
            raise PolicyError(ERR_TYPE_MISMATCH, entry.key)
        stripped = value.strip()
        if entry.key == "engine.slots":
            parse_engine_slots(stripped)
        if entry.key in {"notify.quiet_hours", "notify.quiet_hours_timezone"}:
            from .notification_decision import parse_quiet_hours
            try:
                if entry.key == "notify.quiet_hours":
                    parse_quiet_hours(stripped)
                else:
                    ZoneInfo(stripped)
            except (ValueError, KeyError):
                raise PolicyError("policy.quiet_hours_value", entry.key) from None
        return stripped
    if entry.type == "globs":
        if isinstance(value, str):
            parts = [part.strip() for part in value.split(",")]
            items = [part for part in parts if part]
        elif isinstance(value, (list, tuple)):
            if not all(isinstance(item, str) for item in value):
                raise PolicyError(ERR_GLOBS_VALUE, entry.key)
            items = list(value)
        else:
            raise PolicyError(ERR_TYPE_MISMATCH, entry.key)
        if entry.key == "brain.always_ask":
            from .brain_delegation import ASK_CATEGORIES
            if any(item not in ASK_CATEGORIES for item in items):
                raise PolicyError(ERR_ENUM_VALUE, entry.key)
        return items
    raise PolicyError(ERR_TYPE_MISMATCH, entry.key)


def _values_equal(a: Any, b: Any) -> bool:
    if isinstance(a, list) and isinstance(b, list):
        return a == b
    return a == b


class PolicyStore:
    """Override store backed by a JSON file, hot-reloaded when the file changes.

    A change is detected by modification time, size and inode together: writes
    replace the file atomically (new inode), and Linux file times can be too
    coarse to tell two quick writes apart (2026-11-16: a malformed write within
    the same clock tick went unseen and a fail-closed check approved).
    """

    def __init__(
        self, path: Path | None = None, *, graph: Any | None = None,
    ) -> None:
        self.path = Path(path) if path is not None else policy_path()
        self._graph = graph
        self._lock = threading.RLock()
        self._mtime_ns: tuple[int, int, int] | None = None
        self._overrides: dict[str, Any] = {}
        self._diagnostics: dict[str, dict[str, str]] = {}
        self._load_error: str | None = None
        self._event_id: str | None = None
        self._load(force=True)

    # -- load / persist ----------------------------------------------------
    def _load(self, *, force: bool = False) -> None:
        if force:
            self._recover_staged_changes(self._graph)
        path = self.path
        try:
            st = path.stat()
            mtime_ns = (st.st_mtime_ns, st.st_size, st.st_ino)
        except FileNotFoundError:
            if force or self._mtime_ns is not None:
                self._overrides = {}
                self._diagnostics = {}
                self._mtime_ns = None
                self._event_id = None
            self._load_error = None
            return
        except OSError as exc:
            self._load_error = f"{type(exc).__name__}: {exc}"[:400]
            return
        if not force and mtime_ns == self._mtime_ns:
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            # Corrupt / unreadable: keep last good overrides; force-empty only
            # when we never successfully loaded anything for this path.
            if force and self._mtime_ns is None:
                self._overrides = {}
            self._load_error = f"{type(exc).__name__}: {exc}"[:400]
            return
        if not isinstance(raw, dict):
            if force:
                self._overrides = {}
            self._load_error = "policy document is not a JSON object"
            return
        # Accept either a flat map or {"values": {...}} for forward-compat.
        values = raw.get("values") if "values" in raw else raw
        if not isinstance(values, dict):
            if force:
                self._overrides = {}
            self._load_error = "policy values is not a JSON object"
            return
        cleaned: dict[str, Any] = {}
        diagnostics: dict[str, dict[str, str]] = {}
        for key, value in values.items():
            if not isinstance(key, str) or key not in REGISTRY:
                continue
            entry = REGISTRY[key]
            if entry.safety_floor:
                diagnostics[key] = {
                    "code": ERR_SAFETY_FLOOR,
                    "detail": key,
                }
                continue
            try:
                cleaned[key] = _coerce(entry, value)
            except PolicyError as exc:
                diagnostics[key] = {
                    "code": exc.code,
                    "detail": exc.detail or key,
                }
                continue
        self._overrides = cleaned
        self._diagnostics = diagnostics
        self._mtime_ns = mtime_ns
        self._load_error = None
        event_id = raw.get("event_id")
        self._event_id = event_id if isinstance(event_id, str) else None

    def _reload_if_stale(self) -> None:
        self._load(force=False)

    @staticmethod
    def _atomic_write(path: Path, text: str, *, prefix: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=prefix, suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _persist_values(
        self, values: Mapping[str, Any], *, event_id: str,
    ) -> None:
        path = self.path
        payload = {
            "version": 1,
            "event_id": event_id,
            "values": dict(values),
        }
        text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        self._atomic_write(path, text, prefix=".policy-")
        try:
            st = path.stat()
            self._mtime_ns = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            self._mtime_ns = None
        self._event_id = event_id
        # Persisted values come only from validated candidates. Rejected
        # values from the prior file are gone, so their diagnostics are no
        # longer active either.
        self._diagnostics = {}

    def _stage_path(self, event_id: str) -> Path:
        return self.path.parent / f"{STAGE_PREFIX}{event_id}{STAGE_SUFFIX}"

    def _write_stage(
        self, *, event_id: str, values: Mapping[str, Any], key: str,
        actor: str,
    ) -> Path:
        try:
            before = self.path.read_bytes()
            before_exists = True
        except FileNotFoundError:
            before = b""
            before_exists = False
        stage_path = self._stage_path(event_id)
        stage = {
            "version": 1,
            "event_id": event_id,
            "policy_path": str(self.path.resolve()),
            "key": key,
            "actor": actor,
            "before_exists": before_exists,
            "before_base64": base64.b64encode(before).decode("ascii"),
            "after": {
                "version": 1,
                "event_id": event_id,
                "values": dict(values),
            },
        }
        self._atomic_write(
            stage_path,
            json.dumps(stage, indent=2, sort_keys=True) + "\n",
            prefix=f"{STAGE_PREFIX}{event_id}-",
        )
        return stage_path

    @staticmethod
    def _ensure_staging_table(transaction: Any) -> None:
        transaction.execute(
            f"CREATE TABLE IF NOT EXISTS {_STAGING_TABLE} ("
            "event_id TEXT PRIMARY KEY, policy_path TEXT NOT NULL, "
            "stage_path TEXT NOT NULL, created_at TEXT NOT NULL)"
        )

    def _finish_stage(self, graph: Any, event_id: str, stage_path: Path) -> None:
        try:
            if not hasattr(graph, 'database'):
                with graph.transaction() as transaction:
                    self._ensure_staging_table(transaction)
                    transaction.execute(
                        f"DELETE FROM {_STAGING_TABLE} WHERE event_id = ?",
                        (event_id,),
                    )
        except Exception:
            # The file already names its committed authority. Leaving the
            # marker is safe: the next load verifies and clears it.
            logger.exception(
                "policy recovery marker cleanup deferred for event %s",
                event_id,
            )
            return
        try:
            stage_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.exception(
                "policy recovery stage cleanup deferred for event %s",
                event_id,
            )

    def _recover_staged_changes(self, graph: Any | None) -> None:
        stages = sorted(self.path.parent.glob(
            f"{STAGE_PREFIX}*{STAGE_SUFFIX}"))
        if not stages:
            return
        if graph is None:
            from .storage.runtime import open_graph, selected_config
            if selected_config(self.path.parent) is None:
                logger.error(
                    "policy reconciliation deferred: %d staged change(s) "
                    "require graph",
                    len(stages),
                )
                return
            owned_graph = open_graph(self.path.parent)
            try:
                self._recover_staged_changes(owned_graph)
            finally:
                owned_graph.close()
            return
        for stage_path in stages:
            try:
                stage = json.loads(stage_path.read_text(encoding="utf-8"))
                event_id = str(stage["event_id"])
                if stage.get("policy_path") != str(self.path.resolve()):
                    logger.warning(
                        "policy reconciliation ignored foreign stage %s",
                        stage_path,
                    )
                    continue
                event = graph.get(event_id)
                committed = bool(
                    event is not None
                    and event.type == "Event"
                    and event.payload.get("kind") == EVENT_KIND
                    and event.payload.get("key") == stage.get("key")
                )
                if committed:
                    after = stage.get("after")
                    if not isinstance(after, dict):
                        raise ValueError("stage after payload is invalid")
                    self._atomic_write(
                        self.path,
                        json.dumps(after, indent=2, sort_keys=True) + "\n",
                        prefix=".policy-",
                    )
                    action = "completed"
                else:
                    before = base64.b64decode(
                        str(stage.get("before_base64", "")), validate=True)
                    if stage.get("before_exists"):
                        self._atomic_write(
                            self.path, before.decode("utf-8"), prefix=".policy-",
                        )
                    else:
                        try:
                            self.path.unlink()
                        except FileNotFoundError:
                            pass
                    action = "rolled back"
                self._finish_stage(graph, event_id, stage_path)
                logger.warning(
                    "policy reconciliation %s staged change %s",
                    action, event_id,
                )
            except Exception:
                logger.exception(
                    "policy reconciliation failed for stage %s", stage_path,
                )

    # -- read --------------------------------------------------------------
    def get_raw(self, key: str) -> Any:
        """Effective value for ``key`` (default if no override), untyped."""
        entry = _require(key)
        with self._lock:
            self._reload_if_stale()
            if key in self._overrides:
                return self._overrides[key]
            # Return a copy of list defaults so callers cannot mutate REGISTRY.
            default = entry.default
            return list(default) if isinstance(default, list) else default

    def get_bool(self, key: str) -> bool:
        entry = _require(key)
        if entry.type != "bool":
            raise PolicyError(ERR_TYPE_MISMATCH, key)
        value = self.get_raw(key)
        return bool(value)

    def observe_bool(self, key: str) -> dict[str, Any]:
        """Return a strict boolean observation for fail-closed automation.

        Ordinary policy reads intentionally retain the last good value while
        an override file is being repaired. Automatic approval has the
        opposite requirement: ambiguity must disable the action until the
        file is valid again, without changing the behavior of other readers.
        """
        entry = _require(key)
        if entry.type != "bool":
            raise PolicyError(ERR_TYPE_MISMATCH, key)
        with self._lock:
            self._reload_if_stale()
            diagnostic = self._diagnostics.get(key)
            if self._load_error is not None or diagnostic is not None:
                return {
                    "observable": False,
                    "value": False,
                    "error": self._load_error or dict(diagnostic or {}),
                }
            value = self._overrides.get(key, entry.default)
            return {"observable": True, "value": bool(value)}

    def get_int(self, key: str) -> int:
        entry = _require(key)
        if entry.type != "int":
            raise PolicyError(ERR_TYPE_MISMATCH, key)
        value = self.get_raw(key)
        if entry.bounds is not None:
            value = _clamp_numeric(int(value), entry.bounds)
        return int(value)

    def get_float(self, key: str) -> float:
        entry = _require(key)
        if entry.type != "float":
            raise PolicyError(ERR_TYPE_MISMATCH, key)
        value = self.get_raw(key)
        number = float(value)
        if entry.bounds is not None:
            number = float(_clamp_numeric(number, entry.bounds))
        return number

    def get_enum(self, key: str) -> str:
        entry = _require(key)
        if entry.type != "enum":
            raise PolicyError(ERR_TYPE_MISMATCH, key)
        value = self.get_raw(key)
        if entry.bounds is not None and value not in entry.bounds:
            return str(entry.default)
        return str(value)

    def get_string(self, key: str) -> str:
        entry = _require(key)
        if entry.type != "string":
            raise PolicyError(ERR_TYPE_MISMATCH, key)
        return str(self.get_raw(key))

    def get_globs(self, key: str) -> list[str]:
        entry = _require(key)
        if entry.type != "globs":
            raise PolicyError(ERR_TYPE_MISMATCH, key)
        value = self.get_raw(key)
        if not isinstance(value, list):
            return list(entry.default)
        return list(value)

    def overrides(self) -> dict[str, Any]:
        """Copy of currently loaded overrides (empty when all-default)."""
        with self._lock:
            self._reload_if_stale()
            return {
                key: (list(val) if isinstance(val, list) else val)
                for key, val in self._overrides.items()
            }

    def version(self) -> dict[str, str]:
        """The policy version an approval is issued under.

        ``event_id`` is the override Event that last wrote the policy file
        (empty when every value is a default). ``digest`` covers the
        authorizing keys (see ``authorizing_key``) whose effective value
        differs from the default, so a value set and then restored is the
        same version again, a cosmetic key never strands an approval, and a
        release that adds a key at its default does not void every open card
        (2026-11-14: E19's new admission key did exactly that).
        """
        with self._lock:
            self._reload_if_stale()
            from .ids import content_digest
            effective = {}
            for key, entry in sorted(REGISTRY.items()):
                if not authorizing_key(key):
                    continue
                value = self._overrides.get(key, entry.default)
                if value == entry.default:
                    continue
                effective[key] = list(value) if isinstance(value, (list, tuple)) else value
            return {"event_id": self._event_id or "",
                    "digest": content_digest(effective)}

    def diagnostics(self) -> dict[str, dict[str, str]]:
        """Rejected constitutional overrides from the current policy file."""
        with self._lock:
            self._reload_if_stale()
            return {
                key: dict(diagnostic)
                for key, diagnostic in self._diagnostics.items()
            }

    # -- write -------------------------------------------------------------
    def set_value(
        self,
        key: str,
        value: Any,
        actor: str,
        *,
        graph: Any = _GRAPH_UNSET,
    ) -> Any:
        """Atomically authorize and persist a ``policy.changed`` override.

        Returns the effective (clamped) new value. Rejects safety-floor keys
        and unknown keys with stable ``PolicyError`` codes.
        """
        entry = _require(key)
        if entry.safety_floor:
            raise PolicyError(ERR_SAFETY_FLOOR, key)
        if not isinstance(actor, str) or not actor.strip():
            raise PolicyError(ERR_TYPE_MISMATCH, "actor")
        actor = actor.strip()
        new_value = _coerce(entry, value)
        if graph is _GRAPH_UNSET:
            if self._graph is not None:
                graph = self._graph
            else:
                # Compatibility for legacy direct PolicyStore callers: graph
                # authority remains mandatory, but is resolved from the same
                # state root instead of permitting a file-only write.
                from .storage.runtime import open_graph, selected_config
                if selected_config(self.path.parent) is None:
                    # The retired SQLite graph is never a write authority.
                    raise PolicyError("policy.graph_required: no native graph is configured")
                owned_graph = open_graph(self.path.parent)
                try:
                    return self.set_value(
                        key, value, actor, graph=owned_graph)
                finally:
                    owned_graph.close()
        with self._lock:
            self._recover_staged_changes(graph)
            self._reload_if_stale()
            old_value = (
                self._overrides[key] if key in self._overrides
                else (list(entry.default) if isinstance(entry.default, list)
                      else entry.default)
            )
            candidate = dict(self._overrides)
            # Always write so an explicit set to default is still provenance.
            candidate[key] = (
                list(new_value) if isinstance(new_value, list) else new_value
            )
            event_id = ulid()
            stage_path: Path | None = None
            try:
                with graph.transaction() as transaction:
                    stage_path = self._write_stage(
                        event_id=event_id, values=candidate,
                        key=key, actor=actor,
                    )
                    transaction.put_node(
                        "Event",
                        {
                            "kind": EVENT_KIND,
                            "key": key,
                            "old": old_value,
                            "new": new_value,
                            "actor": actor,
                        },
                        {"creator": actor},
                        node_id=event_id,
                    )
                    # The private stage file is written before either graph
                    # commit. Recovery decides from that graph Event, never
                    # from the legacy SQLite marker table. Native journal
                    # history remains append-only after the file is applied.
                    if not hasattr(graph, 'database'):
                        self._ensure_staging_table(transaction)
                        transaction.execute(
                            f"INSERT INTO {_STAGING_TABLE}("
                            "event_id,policy_path,stage_path,created_at) "
                            "VALUES(?,?,?,?)",
                            (event_id, str(self.path.resolve()),
                             str(stage_path.resolve()), utc_now()),
                        )
            except Exception as exc:
                if stage_path is not None:
                    try:
                        stage_path.unlink()
                    except OSError:
                        pass
                raise PolicyError(
                    ERR_TRANSACTION_FAILED, type(exc).__name__,
                ) from exc
            try:
                self._persist_values(candidate, event_id=event_id)
            except Exception as exc:
                # The graph commit is authority. Recovery must complete the
                # corresponding file before this process reports the error.
                self._recover_staged_changes(graph)
                try:
                    current = json.loads(self.path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    current = {}
                if current.get("event_id") != event_id:
                    raise PolicyError(
                        ERR_TRANSACTION_FAILED, type(exc).__name__,
                    ) from exc
            self._overrides = candidate
            self._finish_stage(graph, event_id, stage_path)
        return new_value


# -- process-default store (state root; tests override AGENTOS_STATE_ROOT) -
_default_lock = threading.Lock()
_default_store: PolicyStore | None = None
_default_store_path: Path | None = None


def _store() -> PolicyStore:
    global _default_store, _default_store_path
    path = policy_path()
    with _default_lock:
        if _default_store is None or _default_store_path != path:
            _default_store = PolicyStore(path)
            _default_store_path = path
        return _default_store


def reset_store() -> None:
    """Drop the process-default store (tests only)."""
    global _default_store, _default_store_path
    with _default_lock:
        _default_store = None
        _default_store_path = None


def get_bool(key: str) -> bool:
    return _store().get_bool(key)


def observe_bool(key: str) -> dict[str, Any]:
    return _store().observe_bool(key)


def get_int(key: str) -> int:
    return _store().get_int(key)


def get_float(key: str) -> float:
    return _store().get_float(key)


def get_enum(key: str) -> str:
    return _store().get_enum(key)


def get_string(key: str) -> str:
    return _store().get_string(key)


def get_globs(key: str) -> list[str]:
    return _store().get_globs(key)


def fast_path_enabled() -> bool:
    """Whether the owner selected the reduced-ceremony product path."""
    return get_enum("workflow.mode") == "fast"


AUTHORIZING_CATEGORIES = frozenset({"safety", "delivery", "review", "admission"})
AUTHORIZING_PREFIXES = ("workflow.",)


def authorizing_key(key: str) -> bool:
    """Whether a change to this key moves the policy an approval was issued under.

    Safety, delivery, review and admission keys, and the workflow mode
    keys, decide what an approval lets run. Every other key is cosmetic
    or operational for the purpose of an existing approval.
    """
    entry = REGISTRY.get(key)
    return (key.startswith(AUTHORIZING_PREFIXES)
            or (entry is not None and entry.category in AUTHORIZING_CATEGORIES))


def version() -> dict[str, str]:
    """Current policy version: the last override event id and the authorizing-overrides digest."""
    return _store().version()


def workflow_mode() -> str:
    """The owner-selected mode for approvals created now."""
    return get_enum("workflow.mode")


def set_value(
    key: str,
    value: Any,
    actor: str,
    *,
    graph: Any = _GRAPH_UNSET,
) -> Any:
    return _store().set_value(key, value, actor, graph=graph)
